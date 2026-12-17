#!/usr/bin/env bash
# End-to-end test on throwaway Azure VMs: create a Gen2 (GPT) and a Gen1 (MBR) Windows VM, shrink C: inside
# Windows with run-command, deallocate, run azdisk-shrink --swap, boot, and check the disk from inside Windows.
# Everything goes in its own resource group, deleted at the end unless KEEP=1.
#
# Usage: bash tests/e2e_azure.sh [location, default eastus]       (costs about US$1; takes 30-45 minutes)
# Env:   RG (default rg-azdisk-shrink-e2e), SIZES (VM sizes to try in order), ZONE (default 1, empty for none),
#        KEEP=1 to keep the group
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONWARNINGS=ignore

[ "${1:-}" = "--one" ] || LOC="${1:-eastus}"   # per-VM processes get LOC from the environment
RG="${RG:-rg-azdisk-shrink-e2e}"
SIZES="${SIZES:-Standard_D2s_v4 Standard_D2s_v5 Standard_B2ms}"
ZONE="${ZONE-1}"   # set ZONE= (empty) for a non-zonal test

retry() {  # retry a command while Azure still says a just-created resource is not found
  local i out
  for i in 1 2 3 4 5 6 7 8; do
    if out=$("$@" 2>&1); then echo "$out"; return 0; fi
    echo "$out" | grep -q "ResourceNotFound" || { echo "$out" >&2; return 1; }
    sleep 15
  done
  echo "$out" >&2; return 1
}

ps() {  # run PowerShell on a VM, print its output
  retry az vm run-command invoke -g "$RG" -n "$1" --command-id RunPowerShellScript --scripts "$2" \
    --query "value[].message" -o tsv
}

SHRINK_PS='
$p = Get-Partition -DriveLetter C
$targetEnd = [int64](63.5 * 1GB)
$shrinkMiB = [math]::Ceiling(($p.Offset + $p.Size - $targetEnd) / 1MB)
"C: ends at {0:n2} GiB; shrinking by {1} MiB" -f (($p.Offset + $p.Size)/1GB), $shrinkMiB
Set-Content $env:TEMP\s.txt "select volume c`r`nshrink desired=$shrinkMiB minimum=$shrinkMiB" -Encoding ascii
diskpart /s $env:TEMP\s.txt | Select-String "shrunk|rror"
$p = Get-Partition -DriveLetter C
"C: now ends at {0:n2} GiB" -f (($p.Offset + $p.Size)/1GB)'

CHECK_PS='
$d = Get-Disk -Number 0
"disk: {0:n2} GiB {1}, health {2}, status {3}" -f ($d.Size/1GB), $d.PartitionStyle, $d.HealthStatus, $d.OperationalStatus
Get-Partition -DiskNumber 0 | % { "  partition {0}: {1:n2} to {2:n2} GiB {3}" -f $_.PartitionNumber, ($_.Offset/1GB), (($_.Offset+$_.Size)/1GB), $_.Type }
chkdsk C: /scan | Select-String "found no problems|problems|corrupt" | % { $_.Line.Trim() }
$ev = Get-WinEvent -FilterHashtable @{LogName="System"; StartTime=(Get-Date).AddMinutes(-20); Level=1,2,3} -EA SilentlyContinue |
  ? { $_.ProviderName -match "^(disk|Ntfs|partmgr|volmgr|stor)" -and $_.Id -ne 46 }
"disk-related warnings since boot: {0}" -f @($ev).Count
$ev | Select -First 5 | % { "  {0} {1}: {2}" -f $_.ProviderName, $_.Id, ($_.Message -split "`n")[0] }'

one() {  # name image  (runs in its own process; any failure exits non-zero)
  local vm=$1 image=$2 created=""
  echo "== $vm ($image)"
  for size in $SIZES; do
    if az vm create -g "$RG" -n "$vm" -l "$LOC" --image "$image" --size "$size" ${ZONE:+--zone "$ZONE"} --security-type Standard \
        --admin-username azshrink --admin-password "$PW" --public-ip-address "" --nsg "" \
        --storage-sku StandardSSD_LRS --os-disk-name "$vm-os" -o none 2>"$vm.create.err"; then created=$size; break; fi
    # the create can report an error and still succeed: wait and look before trying another size
    sleep 30
    if [ "$(az vm show -g "$RG" -n "$vm" --query provisioningState -o tsv 2>/dev/null)" = Succeeded ]; then
      created=$size; echo "-- $size reported an error but the VM was created"; break; fi
    echo "-- $size failed: $(grep -m1 "(SkuNotAvailable)\|(QuotaExceeded)\|Code:\|ERROR" "$vm.create.err" | cut -c1-200)"
    az vm delete -g "$RG" -n "$vm" --yes -o none 2>/dev/null || true
    az disk delete -g "$RG" -n "$vm-os" --yes -o none 2>/dev/null || true
  done
  rm -f "$vm.create.err"
  [ -n "$created" ] || { echo "no VM size available"; exit 1; }
  echo "-- created on $created; disk $(az disk show -g "$RG" -n "$vm-os" --query diskSizeGB -o tsv) GiB"
  out=$(ps "$vm" "$SHRINK_PS"); echo "$out"
  echo "$out" | grep -q "now ends at 63\." || { echo "C: was not shrunk"; exit 1; }
  retry az vm deallocate -g "$RG" -n "$vm" -o none
  echo "-- deallocated; running azdisk-shrink"
  python3 -m azdisk_shrink -g "$RG" -d "$vm-os" -s 64 --swap --yes
  retry az vm start -g "$RG" -n "$vm" -o none
  echo "-- booted from $(az vm show -g "$RG" -n "$vm" --query storageProfile.osDisk.name -o tsv)"
  out=$(ps "$vm" "$CHECK_PS"); echo "$out"
  echo "$out" | grep -q "found no problems" || { echo "chkdsk did not report a clean disk"; exit 1; }
  echo "$out" | grep -q "^disk: 64.00 GiB" || { echo "disk is not 64 GiB"; exit 1; }
  echo "== $vm PASSED"
}

if [ "${1:-}" = "--one" ]; then one "$2" "$3"; exit; fi

LOGDIR="$(mktemp -d)"
echo "logs in $LOGDIR"
# Random admin password, never printed: nobody signs in to these VMs.
export PW="$(python3 -c 'import secrets,string; a=string.ascii_letters+string.digits; print("Aa1!"+"".join(secrets.choice(a) for _ in range(24)))')"
export LOC RG SIZES ZONE

cleanup() {
  if [ "${KEEP:-}" = 1 ]; then echo "KEEP=1: leaving $RG"; else
    echo "deleting resource group $RG (in the background)"; az group delete -n "$RG" --yes --no-wait -o none || true; fi
}
trap cleanup EXIT
az group create -n "$RG" -l "$LOC" --tags purpose=azdisk-shrink-e2e -o none

bash "$0" --one e2e-gen2 MicrosoftWindowsServer:WindowsServer:2025-datacenter-g2:latest > "$LOGDIR/gen2.log" 2>&1 & p2=$!
bash "$0" --one e2e-gen1 MicrosoftWindowsServer:WindowsServer:2025-datacenter:latest > "$LOGDIR/gen1.log" 2>&1 & p1=$!
rc=0; wait $p2 || rc=1; wait $p1 || rc=1
cat "$LOGDIR/gen2.log" "$LOGDIR/gen1.log"
[ $rc = 0 ] && echo "ALL PASSED" || echo "FAILED"
exit $rc
