"""azdisk-shrink: make a smaller copy of an Azure managed OS disk, after the volume was shrunk inside the OS.

The source disk is only ever read. A new disk is created next to it; with --swap it becomes the VM's OS disk.
The old disk is never deleted.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from . import __version__
from .layout import SECTOR, LayoutError, check_fits, fixup_writes, read_layout, verify, vhd_footer

GIB = 1024 ** 3
API = "2021-08-06"
SUPPORTED_SKUS = {"Standard_LRS", "StandardSSD_LRS", "Premium_LRS", "StandardSSD_ZRS", "Premium_ZRS"}
_t0 = time.time()


class Abort(Exception):
    pass


def log(msg: str) -> None:
    print(f"[{int(time.time() - _t0):>4}s] {msg}", flush=True)


# ---------- az CLI ----------

def az(*args: str, sub: str | None = None, check: bool = True, settle: bool = True):
    """Run an az command and return its JSON output.

    settle: Azure sometimes reports a resource as not found for a while right after it was created or changed.
    Retry "not found" for up to two minutes. Pass settle=False where "not found" is a real answer.
    """
    cmd = ["az", *args, "--only-show-errors", "-o", "json"]
    if sub and args[0] != "ad":
        cmd += ["--subscription", sub]
    env = dict(os.environ, PYTHONWARNINGS="ignore")
    for attempt in range(9 if settle and check else 1):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, env=env)
        except FileNotFoundError:
            raise Abort("the Azure CLI (az) is not installed or not on PATH")
        if r.returncode == 0 or "ResourceNotFound" not in r.stderr:
            break
        time.sleep(15)
    if r.returncode != 0:
        if not check:
            return None
        raise Abort(f"az {' '.join(args[:3])} failed: {r.stderr.strip()[:600]}")
    out = r.stdout.strip()
    return json.loads(out) if out else None


# ---------- blob data plane over SAS ----------

def http(method: str, url: str, headers: dict | None = None, data: bytes | None = None,
         rng: tuple[int, int] | None = None):
    h = {"x-ms-version": API, **(headers or {})}
    if rng:
        h["x-ms-range"] = f"bytes={rng[0]}-{rng[1]}"
    for attempt in range(6):
        try:
            req = urllib.request.Request(url, data=data, method=method, headers=h)
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.read(), resp.headers
        except urllib.error.HTTPError as e:
            if e.code in (500, 503) and attempt < 5:
                time.sleep(2 ** attempt)
                continue
            raise Abort(f"storage {method} failed with HTTP {e.code}: {e.read()[:300]!r}")
        except urllib.error.URLError:
            if attempt < 5:
                time.sleep(2 ** attempt)
                continue
            raise


def reader(url: str):
    return lambda off, n: http("GET", url, rng=(off, off + n - 1))[0]


def write_pages(url: str, off: int, data: bytes) -> None:
    assert off % SECTOR == 0 and len(data) % SECTOR == 0
    http("PUT", url + "&comp=page", {"x-ms-page-write": "update"}, data=data, rng=(off, off + len(data) - 1))


# ---------- steps ----------

def preflight(a, sub):
    disk = az("disk", "show", "-g", a.resource_group, "-n", a.disk, sub=sub, settle=False)
    new_size = a.size_gb * GIB
    cur_gb = disk.get("diskSizeGB") or disk["diskSizeBytes"] // GIB

    if disk.get("osType") != "Windows" and not a.allow_untested_os:
        raise Abort(f"disk OS type is {disk.get('osType')!r}. Only Windows OS disks are tested; "
                    "pass --allow-untested-os to try anyway.")
    sec = (disk.get("securityProfile") or {}).get("securityType")
    if sec not in (None, "Standard"):
        raise Abort(f"security type {sec} (Trusted Launch / confidential) is not supported yet")
    enc = disk.get("encryption") or {}
    if enc.get("type") not in (None, "EncryptionAtRestWithPlatformKey"):
        raise Abort(f"encryption type {enc.get('type')} (customer-managed keys) is not supported yet")
    if (disk.get("encryptionSettingsCollection") or {}).get("enabled"):
        raise Abort("Azure Disk Encryption (BitLocker/dm-crypt via ADE) is enabled: not supported")
    sku = disk["sku"]["name"]
    if sku not in SUPPORTED_SKUS:
        raise Abort(f"disk SKU {sku} is not supported")
    if a.size_gb >= cur_gb:
        raise Abort(f"new size {a.size_gb} GiB is not smaller than the current {cur_gb} GiB")
    if disk.get("diskState") not in ("Unattached", "Reserved"):
        raise Abort(f"disk state is {disk.get('diskState')}: deallocate the VM first (stopping from inside "
                    "Windows is not enough)")

    vm = None
    if disk.get("managedBy"):
        vm_id = disk["managedBy"]
        vm = az("vm", "get-instance-view", "--ids", vm_id, sub=sub)
        power = next((s["displayStatus"] for s in vm["instanceView"]["statuses"]
                      if s["code"].startswith("PowerState/")), "unknown")
        if power != "VM deallocated":
            raise Abort(f"VM {vm['name']} is '{power}': deallocate it first")
        if vm["storageProfile"]["osDisk"].get("managedDisk", {}).get("id", "").lower() != disk["id"].lower():
            raise Abort("this disk is attached as a data disk; only OS disks are supported")
    elif a.swap:
        raise Abort("--swap needs the disk to be attached to a VM")

    if az("disk", "show", "-g", a.resource_group, "-n", a.new_disk_name, sub=sub, check=False):
        raise Abort(f"a disk named {a.new_disk_name} already exists")
    return disk, vm, new_size


def grant_read(a, sub) -> str:
    r = az("disk", "grant-access", "-g", a.resource_group, "-n", a.disk, "--access-level", "Read",
           "--duration-in-seconds", "14400", sub=sub)
    sas = r.get("accessSAS") or r.get("accessSas")
    if not sas:
        raise Abort("could not get read access to the disk")
    return sas


def signed_in_principal() -> tuple[str, str]:
    """(object id, principal type) of whoever az is signed in as."""
    me = az("ad", "signed-in-user", "show", check=False)
    if me:
        return me["id"], "User"
    acct = az("account", "show")
    sp = az("ad", "sp", "show", "--id", acct["user"]["name"])
    return sp["id"], "ServicePrincipal"


def setup_storage(a, disk, sub):
    """Return (account name, account id, container, cleanup info)."""
    container = "azdisk-shrink-" + secrets.token_hex(4)
    created = None
    if a.storage_account:
        acct = az("storage", "account", "show", "-n", a.storage_account, sub=sub)
        if acct["location"] != disk["location"]:
            raise Abort(f"storage account is in {acct['location']}, the disk is in {disk['location']}")
        name, acct_id = acct["name"], acct["id"]
    else:
        name = "azshrink" + secrets.token_hex(5)
        log(f"creating temporary storage account {name}")
        acct = az("storage", "account", "create", "-g", a.resource_group, "-n", name, "-l", disk["location"],
                  "--sku", "Standard_LRS", "--kind", "StorageV2", "--allow-shared-key-access", "false",
                  "--allow-blob-public-access", "false", "--min-tls-version", "TLS1_2",
                  "--tags", "purpose=azdisk-shrink-temp", sub=sub)
        acct_id = acct["id"]
        created = {"name": name, "role": None}

    try:
        if created:
            oid, ptype = signed_in_principal()
            ra = az("role", "assignment", "create", "--assignee-object-id", oid, "--assignee-principal-type",
                    ptype, "--role", "Storage Blob Data Contributor", "--scope", acct_id, sub=sub)
            created["role"] = ra["id"]
            log("granted you Storage Blob Data Contributor on it (waiting for that to take effect)")
        deadline = time.time() + 600
        while True:
            if az("storage", "container", "create", "--account-name", name, "-n", container, "--auth-mode",
                  "login", sub=sub, check=False) is not None:
                break
            if time.time() > deadline:
                raise Abort(f"could not create a container in {name}: you need Storage Blob Data Contributor on it")
            time.sleep(15)
    except BaseException:
        cleanup_storage(a, name, None, created, sub)
        raise
    return name, acct_id, container, created


def cleanup_storage(a, name, container, created, sub):
    if created:
        if created.get("role"):
            az("role", "assignment", "delete", "--ids", created["role"], sub=sub, check=False)
        az("storage", "account", "delete", "-g", a.resource_group, "-n", created["name"], "--yes", sub=sub,
           check=False)
        log(f"deleted temporary storage account {created['name']}")
    elif container:
        az("storage", "container", "delete", "--account-name", name, "-n", container, "--auth-mode", "login",
           sub=sub, check=False)
        log(f"deleted temporary container {container}")


def export_disk(name, container, blob, src_sas, sub):
    az("storage", "blob", "copy", "start", "--account-name", name, "-c", container, "-b", blob,
       "--auth-mode", "login", "--source-uri", src_sas, sub=sub)
    last = -1
    while True:
        p = az("storage", "blob", "show", "--account-name", name, "-c", container, "-n", blob,
               "--auth-mode", "login", sub=sub)["properties"]["copy"]
        status = p.get("status")
        if status == "success":
            return
        if status in ("failed", "aborted"):
            raise Abort(f"export {status}: {p.get('statusDescription')}")
        done, total = (int(x) for x in (p.get("progress") or "0/1").split("/"))
        pct = int(100 * done / max(total, 1))
        if pct // 10 != last // 10:
            log(f"  export {pct}%")
            last = pct
        time.sleep(15)


def blob_sas(name, container, blob, sub) -> str:
    exp = (datetime.now(timezone.utc) + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%MZ")
    return az("storage", "blob", "generate-sas", "--account-name", name, "-c", container, "-n", blob,
              "--as-user", "--auth-mode", "login", "--permissions", "rw", "--expiry", exp, "--https-only",
              "--full-uri", sub=sub)


def create_disk(a, disk, acct_id, blob_url, sub):
    args = ["disk", "create", "-g", a.resource_group, "-n", a.new_disk_name, "-l", disk["location"],
            "--sku", disk["sku"]["name"], "--source", blob_url, "--source-storage-account-id", acct_id]
    if disk.get("osType"):
        args += ["--os-type", disk["osType"]]
    if disk.get("hyperVGeneration"):
        args += ["--hyper-v-generation", disk["hyperVGeneration"]]
    if disk.get("zones"):
        args += ["--zone", *disk["zones"]]
    arch = (disk.get("supportedCapabilities") or {}).get("architecture")
    if arch:
        args += ["--architecture", arch]
    if disk.get("tags"):
        args += ["--tags", *[f"{k}={v}" for k, v in disk["tags"].items()]]
    return az(*args, sub=sub)


def run(a) -> int:
    sub = a.subscription
    acct = az("account", "show", sub=sub)
    log(f"subscription {acct['name']} ({acct['id']})")

    disk, vm, new_size = preflight(a, sub)
    log(f"disk {disk['name']}: {disk['sku']['name']}, {disk.get('diskSizeGB')} GiB, "
        f"{disk.get('osType')}, gen {disk.get('hyperVGeneration') or 'V1'}, "
        f"zone {','.join(disk.get('zones') or []) or 'none'}"
        + (f", OS disk of {vm['name']} (deallocated)" if vm else ", unattached"))

    src_sas = None
    storage = None
    try:
        src_sas = grant_read(a, sub)
        src = reader(src_sas)
        layout = read_layout(src)
        log(f"partition table: {layout.scheme.upper()}")
        for p in layout.partitions:
            log(f"  partition {p.number}: {p.first_byte / GIB:7.2f} to {p.end_byte / GIB:7.2f} GiB  {p.type_id}")
        check_fits(layout, new_size)
        src_len = int(http("HEAD", src_sas)[1]["Content-Length"])
        footer = vhd_footer(src(src_len - SECTOR, SECTOR), new_size)
        log(f"everything fits in {a.size_gb} GiB")

        if a.dry_run:
            log("dry run: nothing created")
            return 0
        if not a.yes:
            print(f"\nThis creates a new {a.size_gb} GiB disk '{a.new_disk_name}' from '{a.disk}'"
                  + (f" and makes it the OS disk of {vm['name']}" if a.swap else "")
                  + ". The original disk is not changed or deleted.")
            if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
                log("cancelled")
                return 1

        name, acct_id, container, created = setup_storage(a, disk, sub)
        storage = (name, container, created)
        blob = f"{a.new_disk_name}.vhd"
        log(f"exporting the disk to {name}/{container} (server side; usually 5 to 15 minutes)")
        export_disk(name, container, blob, src_sas, sub)
        az("disk", "revoke-access", "-g", a.resource_group, "-n", a.disk, sub=sub)
        src_sas = None
        log("export done; read access to the original disk closed")

        url = blob_sas(name, container, blob, sub)
        http("PUT", url + "&comp=properties", {"x-ms-blob-content-length": str(new_size + SECTOR)}, data=b"")
        dst = reader(url)
        for off, data in fixup_writes(layout, dst(0, SECTOR), new_size):
            write_pages(url, off, data)
        write_pages(url, new_size, footer)
        verify(dst, new_size, layout)
        log(f"trimmed to {a.size_gb} GiB; partition table and VHD footer rewritten and verified")

        blob_url = url.split("?", 1)[0]
        new = create_disk(a, disk, acct_id, blob_url, sub)
        if new.get("diskSizeBytes") != new_size:
            raise Abort(f"new disk is {new.get('diskSizeBytes')} bytes, expected {new_size}")
        log(f"created disk {new['name']} ({a.size_gb} GiB)")

        if a.swap:
            az("vm", "update", "--ids", vm["id"], "--os-disk", new["id"], sub=sub)
            log(f"{vm['name']} now boots from {new['name']}; {disk['name']} is detached and unchanged")

        print("\nNext:")
        if a.swap:
            print(f"  1. Start {vm['name']} and check it boots, then run `chkdsk C: /scan` inside Windows.")
            print(f"  2. Roll back if needed: az vm update -g {a.resource_group} -n {vm['name']} "
                  f"--os-disk {disk['name']}   (with the VM deallocated)")
            print(f"  3. When you're happy, delete the old disk yourself: "
                  f"az disk delete -g {a.resource_group} -n {disk['name']}")
        else:
            print(f"  Attach {new['name']} as the OS disk (az vm update --os-disk), boot, and check it.")
            print("  Never attach the old and new disks to the same VM: they share disk and partition IDs.")
        return 0
    finally:
        if src_sas:
            az("disk", "revoke-access", "-g", a.resource_group, "-n", a.disk, sub=sub, check=False)
        if storage and not a.keep_temp:
            cleanup_storage(a, *storage, sub=sub)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(
        prog="azdisk-shrink",
        description="Make a smaller copy of an Azure managed OS disk. Shrink the volume inside the OS first; "
                    "the original disk is only read and never deleted.")
    p.add_argument("-g", "--resource-group", required=True)
    p.add_argument("-d", "--disk", required=True, help="name of the managed disk to shrink")
    p.add_argument("-s", "--size-gb", required=True, type=int, help="new size in GiB")
    p.add_argument("--new-disk-name", help="default: <disk>-<size>g")
    p.add_argument("--swap", action="store_true", help="make the new disk the OS disk of the VM it came from")
    p.add_argument("--storage-account", help="existing account in the disk's region to stage the copy in "
                                             "(default: create a temporary one and delete it after)")
    p.add_argument("--subscription")
    p.add_argument("--dry-run", action="store_true", help="check everything, create nothing")
    p.add_argument("--keep-temp", action="store_true", help="keep the staged VHD (for debugging)")
    p.add_argument("--allow-untested-os", action="store_true", help="allow non-Windows disks (untested)")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    a = p.parse_args(argv)
    a.new_disk_name = a.new_disk_name or f"{a.disk}-{a.size_gb}g"
    try:
        sys.exit(run(a))
    except (Abort, LayoutError) as e:
        log(f"stopped: {e}")
        sys.exit(2)
    except KeyboardInterrupt:
        log("interrupted")
        sys.exit(130)
