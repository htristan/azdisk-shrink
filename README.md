# azdisk-shrink

Shrink an Azure managed OS disk to a smaller size, so you pay for a smaller disk tier.

Azure lets you grow a managed disk but not shrink one. If you created a VM with a 128 GiB OS disk and only use 35 GB, you keep paying for 128 GiB. Microsoft's answer is to build a new VM. This tool makes a smaller copy of the disk instead, after you've shrunk the volume inside Windows.

> **Not supported by Microsoft.** This works with standard Azure operations (disk export, page blob edits, disk import), but the overall procedure isn't something Azure supports. The original disk is only read and never deleted, so you can always go back. Keep it until you've checked the new one.

## What it does

1. Checks the VM is deallocated and every partition fits inside the new size. It refuses to continue otherwise.
2. Exports the disk to a temporary storage account, server side.
3. Cuts the copy down to the new size and fixes what the cut breaks:
   - **GPT disks (Gen2 VMs):** writes the backup partition table at the new end of the disk, points the primary table at it, and updates the protective MBR.
   - **MBR disks (Gen1 VMs):** nothing to fix in the partition table.
   - Writes a new VHD footer for the new size.
4. Re-reads the result and verifies it, then imports it as a new managed disk with the same SKU, zone, generation and tags.
5. With `--swap`, makes the new disk the VM's OS disk. The old disk is left detached and unchanged.
6. Deletes the temporary storage.

Other scripts that do this write the VHD footer over the last sector of the disk. On a Gen2 VM, that sector holds the backup GPT header, so the result is a disk with a broken partition table that usually still boots. This tool keeps the partition table valid.

## Requirements

- Python 3.9 or newer. No packages to install.
- [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli), signed in with `az login`.
- Permissions on the resource group: create and read disks, update the VM, create a storage account, and create role assignments (Owner, or Contributor plus User Access Administrator). If you can't create role assignments, pass `--storage-account` with an existing account where you already have Storage Blob Data Contributor.

Storage account keys aren't used, so it works where shared key access is turned off.

## Usage

### 1. Shrink the volume inside Windows

Leave room for growth. The partition must end before the new disk size, with a little space after it for the backup partition table. For example, for a 64 GiB disk, shrink C: so it ends below about 63.5 GiB.

In an admin PowerShell:

```powershell
# how far can C: shrink?
"select volume c`nshrink querymax" | Out-File -Encoding ascii $env:TEMP\q.txt; diskpart /s $env:TEMP\q.txt

# shrink C: by N MiB (current size minus the size you want)
"select volume c`nshrink desired=N minimum=N" | Out-File -Encoding ascii $env:TEMP\s.txt; diskpart /s $env:TEMP\s.txt
```

Or use Disk Management: right-click C:, then **Shrink Volume**. Windows sometimes can't shrink past an unmovable file (the pagefile, hibernation file or System Restore points). Turn those off or move them, then try again.

### 2. Deallocate the VM

Shutting down from inside Windows isn't enough. Stop it in the portal, or:

```bash
az vm deallocate -g my-rg -n my-vm
```

### 3. Run it

Check first. This creates nothing:

```bash
python3 -m azdisk_shrink -g my-rg -d my-vm-osdisk -s 64 --dry-run
```

Then for real:

```bash
python3 -m azdisk_shrink -g my-rg -d my-vm-osdisk -s 64 --swap
```

Or install it as a command with `pipx install .`, then run `azdisk-shrink ...`.

It takes about 10 to 15 minutes for a typical Windows disk, almost all of it the server-side export.

### 4. Check, then clean up

Start the VM, sign in, and run `chkdsk C: /scan`. If anything's wrong, deallocate the VM and swap the old disk back:

```bash
az vm update -g my-rg -n my-vm --os-disk my-vm-osdisk
```

When you're happy, delete the old disk yourself. The tool never does that.

## Options

| Option | |
|---|---|
| `-g`, `--resource-group` | Resource group of the disk |
| `-d`, `--disk` | Disk to shrink |
| `-s`, `--size-gb` | New size in GiB |
| `--new-disk-name` | Name for the new disk (default `<disk>-<size>g`) |
| `--swap` | Make the new disk the OS disk of the VM it came from |
| `--storage-account` | Use an existing storage account in the same region instead of creating a temporary one |
| `--subscription` | Subscription, if not your default |
| `--dry-run` | Check everything, create nothing |
| `--keep-temp` | Keep the staged VHD (for debugging) |
| `--allow-untested-os` | Allow non-Windows disks |
| `-y`, `--yes` | Don't ask for confirmation |

## What's tested

- **Tested end to end** (`tests/e2e_azure.sh`, which creates throwaway VMs, shrinks C: with run-command, runs the tool with `--swap`, boots, and runs `chkdsk`):
  - Windows Server 2025 on a Gen2 VM (GPT)
  - Windows Server 2025 on a Gen1 VM (MBR)
  - Standard SSD disks in an availability zone, temporary storage with shared key access off, Entra ID sign-in
  - Also used on a real Gen2 gaming VM (Windows Server 2025, 128 to 64 GiB)
- **Should work, untested:** Linux OS disks (pass `--allow-untested-os`). The partition table handling doesn't depend on the OS, but you'd shrink the filesystem and partition with Linux tools first. Premium SSD, ZRS and non-zonal disks.
- **Not supported:** Trusted Launch and confidential VMs, customer-managed keys, Azure Disk Encryption, data disks, Ultra and Premium SSD v2 disks.

## Good to know

- **Never attach the old and new disks to the same VM at the same time.** They're copies, with the same disk and partition IDs.
- **Disks are billed by tier, not by size.** Standard SSD E10 is 128 GiB and E6 is 64 GiB, so shrinking 128 to 100 GiB saves nothing. Pick a size at a tier boundary: 4, 8, 16, 32, 64, 128, 256, 512.
- **The copy runs inside Azure.** Your machine only sends instructions and a few sectors, so a slow connection doesn't matter.

## License

MIT
