"""Unit tests for the disk layout logic, on sparse in-memory disks. Run: python3 -m unittest discover tests"""
import struct
import unittest
import uuid
import zlib

from azdisk_shrink.layout import (SECTOR, LayoutError, check_fits, fixup_writes, read_layout, verify,
                                  vhd_checksum, vhd_footer, vhd_geometry)

GIB = 1024 ** 3
MIB = 1024 ** 2
BASIC_DATA = uuid.UUID("ebd0a0a2-b9e5-4433-87c0-68b6b72699c7").bytes_le
ESP = uuid.UUID("c12a7328-f81f-11d2-ba4b-00a0c93ec93b").bytes_le
MSR = uuid.UUID("e3c9e316-0b5c-4db8-817d-f92df00215ae").bytes_le


class SparseDisk:
    """A disk image that stores only the sectors written to it."""

    def __init__(self, size):
        self.size, self.sectors = size, {}

    def write(self, off, data):
        assert off % SECTOR == 0 and len(data) % SECTOR == 0
        for i in range(0, len(data), SECTOR):
            self.sectors[(off + i) // SECTOR] = data[i:i + SECTOR]

    def read(self, off, n):
        assert off + n <= self.size, "read past the end of the disk"
        out = bytearray()
        for lba in range(off // SECTOR, -(-(off + n) // SECTOR)):
            out += self.sectors.get(lba, b"\0" * SECTOR)
        start = off % SECTOR
        return bytes(out[start:start + n])

    def truncated(self, new_size):
        d = SparseDisk(new_size + SECTOR)
        d.sectors = {k: v for k, v in self.sectors.items() if k < new_size // SECTOR}
        return d


def crc(b):
    return zlib.crc32(b) & 0xFFFFFFFF


def make_gpt(size, parts):
    """parts: list of (type_guid_bytes, first_lba, last_lba). Writes PMBR, both GPTs and a VHD footer."""
    disk = SparseDisk(size + SECTOR)
    n = size // SECTOR
    mbr = bytearray(SECTOR)
    mbr[446 + 4] = 0xEE
    struct.pack_into("<II", mbr, 446 + 8, 1, min(n - 1, 0xFFFFFFFF))
    mbr[510:512] = b"\x55\xaa"
    disk.write(0, bytes(mbr))

    entries = bytearray(128 * 128)
    for i, (t, first, last) in enumerate(parts):
        e = 128 * i
        entries[e:e + 16] = t
        entries[e + 16:e + 32] = uuid.uuid4().bytes_le
        struct.pack_into("<QQ", entries, e + 32, first, last)

    def header(my, alt, entries_lba):
        h = bytearray(SECTOR)
        h[:8] = b"EFI PART"
        struct.pack_into("<IIII", h, 8, 0x10000, 92, 0, 0)
        struct.pack_into("<QQQQ", h, 24, my, alt, 34, n - 34)
        h[56:72] = uuid.uuid4().bytes_le
        struct.pack_into("<QIII", h, 72, entries_lba, 128, 128, crc(bytes(entries)))
        struct.pack_into("<I", h, 16, crc(bytes(h[:92])))
        return bytes(h)

    prim = header(1, n - 1, 2)
    back = bytearray(prim)
    struct.pack_into("<QQ", back, 24, n - 1, 1)
    struct.pack_into("<Q", back, 72, n - 33)
    struct.pack_into("<I", back, 16, 0)
    struct.pack_into("<I", back, 16, crc(bytes(back[:92])))
    disk.write(SECTOR, prim)
    disk.write(2 * SECTOR, bytes(entries))
    disk.write((n - 33) * SECTOR, bytes(entries))
    disk.write((n - 1) * SECTOR, bytes(back))
    disk.write(size, make_footer(size))
    return disk


def make_footer(size):
    f = bytearray(SECTOR)
    f[:8] = b"conectix"
    struct.pack_into(">IIQ", f, 8, 2, 0x10000, 0xFFFFFFFFFFFFFFFF)
    f[28:32] = b"win "
    c, h, s = vhd_geometry(size)
    struct.pack_into(">QQHBBI", f, 40, size, size, c, h, s, 2)
    f[68:84] = uuid.uuid4().bytes
    struct.pack_into(">I", f, 64, vhd_checksum(f))
    return bytes(f)


def shrink(disk, new_size):
    layout = read_layout(disk.read)
    check_fits(layout, new_size)
    footer = vhd_footer(disk.read(disk.size - SECTOR, SECTOR), new_size)
    out = disk.truncated(new_size)
    for off, data in fixup_writes(layout, out.read(0, SECTOR), new_size):
        out.write(off, data)
    out.write(new_size, footer)
    verify(out.read, new_size, layout)
    return out, layout


class WindowsGen2(unittest.TestCase):
    """The real layout this tool was first used on: Azure Windows Server 2025 Gen2, 128 GiB, C: shrunk."""

    def setUp(self):
        self.disk = make_gpt(128 * GIB, [(MSR, 2048, 34815), (ESP, 34816, 237567), (BASIC_DATA, 237568, 133359514)])

    def test_shrinks_to_64(self):
        out, layout = shrink(self.disk, 64 * GIB)
        self.assertEqual(len(layout.partitions), 3)
        n = 64 * GIB // SECTOR
        prim = out.read(SECTOR, SECTOR)
        alt, = struct.unpack_from("<Q", prim, 32)
        last_usable, = struct.unpack_from("<Q", prim, 48)
        self.assertEqual(alt, n - 1)
        self.assertEqual(last_usable, n - 34)
        pmbr_size, = struct.unpack_from("<I", out.read(0, SECTOR), 446 + 12)
        self.assertEqual(pmbr_size, n - 1)

    def test_partitions_and_data_kept(self):
        self.disk.write(200000 * SECTOR, b"\xab" * SECTOR)
        out, _ = shrink(self.disk, 64 * GIB)
        self.assertEqual(out.read(200000 * SECTOR, SECTOR), b"\xab" * SECTOR)

    def test_refuses_when_partition_too_big(self):
        with self.assertRaises(LayoutError):
            shrink(self.disk, 63 * GIB)

    def test_refuses_when_backup_gpt_would_overlap(self):
        # partition ends 10 sectors before the new end: data fits, the 33-sector backup GPT doesn't
        n = 64 * GIB // SECTOR
        disk = make_gpt(128 * GIB, [(BASIC_DATA, 2048, n - 11)])
        with self.assertRaises(LayoutError):
            shrink(disk, 64 * GIB)

    def test_damaged_gpt_refused(self):
        self.disk.write(SECTOR, b"EFI PART" + b"\x01" * (SECTOR - 8))
        with self.assertRaises(LayoutError):
            read_layout(self.disk.read)

    def test_size_must_be_whole_mib(self):
        with self.assertRaises(LayoutError):
            shrink(self.disk, 64 * GIB + SECTOR)


class WindowsGen1Mbr(unittest.TestCase):
    def make(self, size, parts):
        disk = SparseDisk(size + SECTOR)
        mbr = bytearray(SECTOR)
        for i, (ptype, start, count) in enumerate(parts):
            mbr[446 + 16 * i + 4] = ptype
            struct.pack_into("<II", mbr, 446 + 16 * i + 8, start, count)
        mbr[510:512] = b"\x55\xaa"
        disk.write(0, bytes(mbr))
        disk.write(size, make_footer(size))
        return disk

    def test_shrinks(self):
        disk = self.make(128 * GIB, [(0x07, 2048, 1024000), (0x07, 1026048, 60 * GIB // SECTOR)])
        out, layout = shrink(disk, 64 * GIB)
        self.assertEqual(layout.scheme, "mbr")
        self.assertEqual(out.read(0, SECTOR), disk.read(0, SECTOR))

    def test_refuses_extended(self):
        disk = self.make(128 * GIB, [(0x07, 2048, 1000), (0x0F, 4096, 1000)])
        with self.assertRaises(LayoutError):
            read_layout(disk.read)

    def test_refuses_too_big(self):
        disk = self.make(128 * GIB, [(0x07, 2048, 100 * GIB // SECTOR)])
        with self.assertRaises(LayoutError):
            shrink(disk, 64 * GIB)


class VhdFooter(unittest.TestCase):
    def test_geometry_matches_azure_accepted_64gib(self):
        # Azure created a 64 GiB disk from a VHD with this geometry
        self.assertEqual(vhd_geometry(64 * GIB), (32896, 16, 255))

    def test_geometry_small_disk(self):
        c, h, s = vhd_geometry(127 * MIB)
        self.assertLessEqual(c * h * s * SECTOR, 127 * MIB)
        self.assertEqual(s, 17)

    def test_footer_fields(self):
        f = vhd_footer(make_footer(128 * GIB), 64 * GIB)
        self.assertEqual(struct.unpack_from(">QQ", f, 40), (64 * GIB, 64 * GIB))
        self.assertEqual(struct.unpack_from(">I", f, 64)[0], vhd_checksum(f))

    def test_rejects_dynamic_vhd(self):
        f = bytearray(make_footer(GIB))
        struct.pack_into(">I", f, 60, 3)
        struct.pack_into(">I", f, 64, vhd_checksum(f))
        with self.assertRaises(LayoutError):
            vhd_footer(bytes(f), GIB // 2)


if __name__ == "__main__":
    unittest.main()
