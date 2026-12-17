"""Disk layout logic: read the partition table, check it fits a smaller size, and compute the sector writes that
make a truncated copy a valid smaller disk.

Everything here works on a `read(offset, length) -> bytes` function, so it runs the same against an Azure blob or
an in-memory test image. Nothing here talks to Azure.
"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field

SECTOR = 512
GPT_SIGNATURE = b"EFI PART"
VHD_COOKIE = b"conectix"
VHD_FIXED = 2
MBR_EXTENDED_TYPES = {0x05, 0x0F, 0x85}


class LayoutError(Exception):
    """The disk can't be shrunk safely as it is."""


@dataclass
class Partition:
    number: int
    first_byte: int
    end_byte: int          # exclusive
    type_id: str


@dataclass
class Layout:
    scheme: str            # "gpt" or "mbr"
    partitions: list[Partition] = field(default_factory=list)
    gpt_header: bytes = b""
    gpt_entries: bytes = b""

    @property
    def data_end(self) -> int:
        """Byte offset where the last partition ends."""
        return max((p.end_byte for p in self.partitions), default=0)


def _crc(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def _header_crc(header: bytes, size: int) -> int:
    h = bytearray(header[:size])
    struct.pack_into("<I", h, 16, 0)
    return _crc(bytes(h))


def _entries_sectors(count: int, entry_size: int) -> int:
    return -(-(count * entry_size) // SECTOR)


def read_layout(read) -> Layout:
    """Parse the partition table from the start of the disk. GPT is checked against its CRCs."""
    mbr = read(0, SECTOR)
    if mbr[510:512] != b"\x55\xaa":
        raise LayoutError("no partition table found (sector 0 has no boot signature)")

    types = [mbr[446 + 16 * i + 4] for i in range(4)]
    if 0xEE in types:
        if any(t not in (0, 0xEE) for t in types):
            raise LayoutError("hybrid MBR/GPT disk: not supported")
        return _read_gpt(read)

    if any(t in MBR_EXTENDED_TYPES for t in types):
        raise LayoutError("MBR disk with an extended partition: not supported")
    layout = Layout("mbr")
    for i in range(4):
        e = mbr[446 + 16 * i: 446 + 16 * (i + 1)]
        ptype = e[4]
        start, count = struct.unpack_from("<II", e, 8)
        if ptype == 0 or count == 0:
            continue
        layout.partitions.append(Partition(i + 1, start * SECTOR, (start + count) * SECTOR, f"0x{ptype:02x}"))
    return layout


def _read_gpt(read) -> Layout:
    header = read(SECTOR, SECTOR)
    if header[:8] != GPT_SIGNATURE:
        raise LayoutError("protective MBR found but no GPT header at sector 1")
    size, crc = struct.unpack_from("<II", header, 12)
    if not 92 <= size <= SECTOR or _header_crc(header, size) != crc:
        raise LayoutError("GPT header CRC is wrong: the partition table is damaged")
    entries_lba, count, entry_size, entries_crc = struct.unpack_from("<QIII", header, 72)
    if entry_size < 128 or count == 0 or count > 4096:
        raise LayoutError("unexpected GPT entry layout")
    entries = read(entries_lba * SECTOR, _entries_sectors(count, entry_size) * SECTOR)
    if _crc(entries[:count * entry_size]) != entries_crc:
        raise LayoutError("GPT entries CRC is wrong: the partition table is damaged")

    layout = Layout("gpt", gpt_header=header, gpt_entries=entries[:count * entry_size])
    for i in range(count):
        e = entries[i * entry_size:(i + 1) * entry_size]
        if e[:16] == b"\0" * 16:
            continue
        first, last = struct.unpack_from("<QQ", e, 32)
        layout.partitions.append(Partition(i + 1, first * SECTOR, (last + 1) * SECTOR, _guid(e[:16])))
    return layout


def _guid(b: bytes) -> str:
    a, b2, c = struct.unpack_from("<IHH", b, 0)
    return f"{a:08x}-{b2:04x}-{c:04x}-{b[8:10].hex()}-{b[10:16].hex()}"


def check_fits(layout: Layout, new_size: int) -> None:
    """Raise unless every partition ends inside the new disk, with room for the GPT backup if there is one."""
    if new_size % (1024 * 1024):
        raise LayoutError("the new size must be a whole number of MiB")
    limit = new_size
    if layout.scheme == "gpt":
        count, entry_size = struct.unpack_from("<II", layout.gpt_header, 80)
        limit = new_size - (1 + _entries_sectors(count, entry_size)) * SECTOR
    for p in layout.partitions:
        if p.end_byte > limit:
            raise LayoutError(
                f"partition {p.number} ends at {p.end_byte / 2**30:.2f} GiB, past the usable end of the new disk "
                f"({limit / 2**30:.2f} GiB). Shrink the volume inside the OS first.")


def fixup_writes(layout: Layout, mbr: bytes, new_size: int) -> list[tuple[int, bytes]]:
    """The sector writes that turn a truncated copy into a valid disk of new_size bytes (excluding the VHD footer).

    GPT: primary header points at the new end, backup entries and backup header written there, protective MBR
    resized. MBR: nothing to change (it has no backup and no size field covering the whole disk).
    """
    if layout.scheme == "mbr":
        return []

    n = new_size // SECTOR
    header = layout.gpt_header
    size, = struct.unpack_from("<I", header, 12)
    count, entry_size = struct.unpack_from("<II", header, 80)
    ent_sectors = _entries_sectors(count, entry_size)
    backup_entries_lba = n - 1 - ent_sectors
    last_usable = backup_entries_lba - 1

    primary = bytearray(header)
    struct.pack_into("<Q", primary, 32, n - 1)            # AlternateLBA
    struct.pack_into("<Q", primary, 48, last_usable)      # LastUsableLBA
    struct.pack_into("<I", primary, 16, _header_crc(primary, size))

    backup = bytearray(primary)
    struct.pack_into("<QQ", backup, 24, n - 1, 1)         # MyLBA, AlternateLBA
    struct.pack_into("<Q", backup, 72, backup_entries_lba)
    struct.pack_into("<I", backup, 16, _header_crc(backup, size))

    entries = layout.gpt_entries + b"\0" * (ent_sectors * SECTOR - len(layout.gpt_entries))

    pmbr = bytearray(mbr)
    struct.pack_into("<I", pmbr, 446 + 12, min(n - 1, 0xFFFFFFFF))

    return [
        (0, bytes(pmbr)),
        (SECTOR, bytes(primary)),
        (backup_entries_lba * SECTOR, entries),
        ((n - 1) * SECTOR, bytes(backup)),
    ]


def vhd_geometry(size: int) -> tuple[int, int, int]:
    """CHS geometry for a fixed VHD, per the VHD specification's algorithm."""
    total = min(size // SECTOR, 65535 * 16 * 255)
    if total >= 65535 * 16 * 63:
        spt, heads = 255, 16
        cth = total // spt
    else:
        spt = 17
        cth = total // spt
        heads = max((cth + 1023) // 1024, 4)
        if cth >= heads * 1024 or heads > 16:
            spt, heads = 31, 16
            cth = total // spt
        if cth >= heads * 1024:
            spt, heads = 63, 16
            cth = total // spt
    return cth // heads, heads, spt


def vhd_checksum(footer: bytes) -> int:
    f = bytearray(footer)
    struct.pack_into(">I", f, 64, 0)
    return (~sum(f)) & 0xFFFFFFFF


def vhd_footer(old_footer: bytes, new_size: int) -> bytes:
    """The source disk's fixed-VHD footer with sizes, geometry and checksum set for new_size."""
    if len(old_footer) != SECTOR or old_footer[:8] != VHD_COOKIE:
        raise LayoutError("the source has no VHD footer")
    if struct.unpack_from(">I", old_footer, 60)[0] != VHD_FIXED:
        raise LayoutError("the source VHD is not a fixed VHD")
    if struct.unpack_from(">I", old_footer, 64)[0] != vhd_checksum(old_footer):
        raise LayoutError("the source VHD footer checksum is wrong")
    f = bytearray(old_footer)
    c, h, s = vhd_geometry(new_size)
    struct.pack_into(">QQHBB", f, 40, new_size, new_size, c, h, s)
    struct.pack_into(">I", f, 64, vhd_checksum(f))
    return bytes(f)


def verify(read, new_size: int, original: Layout) -> None:
    """Re-read the new disk and check its partition table is valid, complete and matches the original."""
    layout = read_layout(read)
    if [(p.first_byte, p.end_byte, p.type_id) for p in layout.partitions] != \
       [(p.first_byte, p.end_byte, p.type_id) for p in original.partitions]:
        raise LayoutError("partitions on the new disk differ from the original")
    if layout.scheme == "gpt":
        n = new_size // SECTOR
        backup = read((n - 1) * SECTOR, SECTOR)
        size, crc = struct.unpack_from("<II", backup, 12)
        if backup[:8] != GPT_SIGNATURE or _header_crc(backup, size) != crc:
            raise LayoutError("backup GPT header on the new disk is not valid")
        my_lba, alt_lba = struct.unpack_from("<QQ", backup, 24)
        entries_lba, count, entry_size, entries_crc = struct.unpack_from("<QIII", backup, 72)
        if my_lba != n - 1 or alt_lba != 1:
            raise LayoutError("backup GPT header points to the wrong places")
        entries = read(entries_lba * SECTOR, _entries_sectors(count, entry_size) * SECTOR)
        if _crc(entries[:count * entry_size]) != entries_crc:
            raise LayoutError("backup GPT entries on the new disk are not valid")
    footer = read(new_size, SECTOR)
    if footer[:8] != VHD_COOKIE or struct.unpack_from(">Q", footer, 48)[0] != new_size \
       or struct.unpack_from(">I", footer, 64)[0] != vhd_checksum(footer):
        raise LayoutError("VHD footer on the new disk is not valid")
