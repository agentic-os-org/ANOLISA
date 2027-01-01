"""Regression tests for header validation in cosh-ng verify-binaries.py."""

from __future__ import annotations

import importlib.util
import struct
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

_COMPONENT = Path(__file__).resolve().parents[1]
_SCRIPT = _COMPONENT / "packaging" / "raw" / "verify-binaries.py"
_ELF_MACHINES = {"x86_64": 62, "aarch64": 183}
_MACHO_CPUS = {"x86_64": 0x01000007, "aarch64": 0x0100000C}


def _load() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("cosh_verify_binaries", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _write(tmp_path: Path, name: str, blob: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(blob)
    return path


def _elf_header(
    arch: str = "x86_64", *, phoff: int = 0, phentsize: int = 0, phnum: int = 0
) -> bytearray:
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    struct.pack_into("<H", header, 16, 2)
    struct.pack_into("<H", header, 18, _ELF_MACHINES[arch])
    struct.pack_into("<I", header, 20, 1)
    struct.pack_into("<H", header, 52, 64)
    struct.pack_into("<Q", header, 32, phoff)
    struct.pack_into("<HH", header, 54, phentsize, phnum)
    return header


def _phdr(p_type: int, p_offset: int, p_vaddr: int, p_filesz: int) -> bytes:
    return struct.pack(
        "<II6Q", p_type, 4, p_offset, p_vaddr, p_vaddr, p_filesz, p_filesz, 8
    )


def _dynamic_elf(
    strings: bytes,
    dynamic: bytes,
    *,
    load_filesz: int | None = None,
    dynamic_first: bool = False,
) -> bytes:
    strtab_offset = 0x200
    dynamic_offset = strtab_offset + len(strings)
    header = _elf_header("x86_64", phoff=64, phentsize=56, phnum=2)
    load = _phdr(
        1,
        strtab_offset,
        0x1000,
        len(strings) if load_filesz is None else load_filesz,
    )
    dynamic_header = _phdr(2, dynamic_offset, 0x2000, len(dynamic))
    phdrs = dynamic_header + load if dynamic_first else load + dynamic_header
    blob = bytearray(header + phdrs)
    blob.extend(b"\0" * (strtab_offset - len(blob)))
    blob.extend(strings)
    blob.extend(dynamic)
    return bytes(blob)


def _valid_dynamic(strings_size: int) -> bytes:
    return struct.pack(
        "<qQqQqQqQ", 1, 1, 5, 0x1000, 10, strings_size, 0, 0
    )


def _macho(arch: str = "x86_64", *, little: bool = True) -> bytes:
    cpu = _MACHO_CPUS[arch]
    prefix = "<" if little else ">"
    return struct.pack(
        f"{prefix}IiiIIIII", 0xFEEDFACF, cpu, 0, 2, 0, 0, 0, 0
    )


class VerifyBinariesHeaderTests(unittest.TestCase):
    def test_verify_elf_accepts_complete_header_without_dynamic(self) -> None:
        module = _load()
        header = _elf_header("x86_64", phoff=64, phentsize=56, phnum=1)
        blob = bytes(header) + _phdr(1, 64, 0x400000, 56)
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "static", blob)
            module.verify_elf(path, "x86_64")
            self.assertEqual(module.elf_needed(blob), [])

    def test_verify_elf_accepts_zero_program_headers(self) -> None:
        module = _load()
        blob = bytes(_elf_header("x86_64"))
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "zero-phdr", blob)
            module.verify_elf(path, "x86_64")
            self.assertEqual(module.elf_needed(blob), [])

    def test_verify_elf_accepts_valid_needed_name(self) -> None:
        module = _load()
        strings = b"\0libc.so.6\0"
        blob = _dynamic_elf(strings, _valid_dynamic(len(strings)))
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "dynamic", blob)
            module.verify_elf(path, "x86_64")
            self.assertEqual(module.elf_needed(blob), ["libc.so.6"])

    def test_verify_elf_accepts_dynamic_before_load(self) -> None:
        module = _load()
        strings = b"\0libc.so.6\0"
        blob = _dynamic_elf(
            strings, _valid_dynamic(len(strings)), dynamic_first=True
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "dynamic-first", blob)
            module.verify_elf(path, "x86_64")
            self.assertEqual(module.elf_needed(blob), ["libc.so.6"])

    def test_verify_elf_rejects_duplicate_dynamic_segments(self) -> None:
        module = _load()
        strings = b"\0libssl.so.3\0"
        dynamic_offset = 0x220
        second_offset = 0x260
        header = _elf_header("x86_64", phoff=64, phentsize=56, phnum=3)
        load = _phdr(1, 0x200, 0x1000, len(strings))
        clean_dynamic = _phdr(2, dynamic_offset, 0x2000, 16)
        openssl = _valid_dynamic(len(strings))
        openssl_dynamic = _phdr(2, second_offset, 0x3000, len(openssl))
        blob = bytearray(header + load + clean_dynamic + openssl_dynamic)
        blob.extend(b"\0" * (0x200 - len(blob)))
        blob.extend(strings)
        blob.extend(b"\0" * (dynamic_offset - len(blob)))
        blob.extend(b"\0" * 16)
        blob.extend(b"\0" * (second_offset - len(blob)))
        blob.extend(openssl)
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "duplicate-dynamic", bytes(blob))
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn(
                "multiple PT_DYNAMIC segments", str(error.exception)
            )

    def test_verify_elf_rejects_truncated_header(self) -> None:
        module = _load()
        with tempfile.TemporaryDirectory() as tmp:
            for size in (20, 63):
                with self.subTest(size=size):
                    path = _write(
                        Path(tmp), f"truncated-{size}", bytes(_elf_header()[:size])
                    )
                    with self.assertRaises(ValueError) as error:
                        module.verify_elf(path, "x86_64")
                    self.assertIn("ELF header is truncated", str(error.exception))

    def test_elf_needed_rejects_short_blob(self) -> None:
        module = _load()
        with self.assertRaises(ValueError) as error:
            module.elf_needed(bytes(_elf_header()[:63]))
        self.assertIn("ELF header is truncated", str(error.exception))

    def test_verify_elf_rejects_invalid_program_header_entry_size(self) -> None:
        module = _load()
        with tempfile.TemporaryDirectory() as tmp:
            for phentsize in (32, 57):
                with self.subTest(phentsize=phentsize):
                    header = _elf_header(
                        "x86_64", phoff=64, phentsize=phentsize, phnum=1
                    )
                    blob = bytes(header) + b"\0" * phentsize
                    path = _write(
                        Path(tmp), f"bad-phentsize-{phentsize}", blob
                    )
                    with self.assertRaises(ValueError) as error:
                        module.verify_elf(path, "x86_64")
                    self.assertIn(
                        "invalid program header entry size", str(error.exception)
                    )

    def test_verify_elf_rejects_program_header_overlap(self) -> None:
        module = _load()
        header = _elf_header("x86_64", phoff=0, phentsize=56, phnum=1)
        blob = bytes(header) + b"\0" * 56
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "overlap", blob)
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn(
                "program header table overlaps ELF header", str(error.exception)
            )

    def test_verify_elf_rejects_missing_program_header_table(self) -> None:
        module = _load()
        header = _elf_header("x86_64", phoff=64, phentsize=56, phnum=0)
        blob = bytes(header) + b"\0" * 56
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "missing-phdr", blob)
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn(
                "program header table is missing", str(error.exception)
            )

    def test_verify_elf_rejects_truncated_program_header_table(self) -> None:
        module = _load()
        header = _elf_header("x86_64", phoff=64, phentsize=56, phnum=2)
        blob = bytes(header) + _phdr(1, 64, 0x400000, 56)
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "bad-phnum", blob)
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn("program header table is truncated", str(error.exception))

    def test_verify_elf_rejects_non_multiple_dynamic_size(self) -> None:
        module = _load()
        blob = _dynamic_elf(b"\0libc.so.6\0", b"\0" * 17)
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "odd-dynamic", blob)
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn(
                "dynamic segment size is not a multiple of 16",
                str(error.exception),
            )

    def test_verify_elf_rejects_truncated_dynamic_segment(self) -> None:
        module = _load()
        header = _elf_header("x86_64", phoff=64, phentsize=56, phnum=1)
        blob = bytes(header) + _phdr(2, 0x1000, 0x2000, 16)
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "truncated-dynamic", blob)
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn("dynamic segment is truncated", str(error.exception))

    def test_verify_elf_rejects_missing_dynamic_terminator(self) -> None:
        module = _load()
        dynamic = struct.pack("<qQqQ", 1, 1, 5, 0x1000)
        blob = _dynamic_elf(b"\0libc.so.6\0", dynamic)
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "unterminated-dynamic", blob)
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn("dynamic segment is missing DT_NULL", str(error.exception))

    def test_verify_elf_rejects_missing_string_table_size(self) -> None:
        module = _load()
        dynamic = struct.pack("<qQqQqQ", 1, 1, 5, 0x1000, 0, 0)
        blob = _dynamic_elf(b"\0libc.so.6\0", dynamic)
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "missing-strsz", blob)
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn(
                "without a string table size", str(error.exception)
            )

    def test_verify_elf_rejects_name_outside_dt_strsz(self) -> None:
        module = _load()
        blob = _dynamic_elf(b"\0libc.so.6\0", _valid_dynamic(4))
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "short-strsz", blob)
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn(
                "DT_NEEDED name is outside", str(error.exception)
            )

    def test_verify_elf_rejects_needed_offset_past_strtab(self) -> None:
        module = _load()
        strings = b"\0libc.so.6\0" + b"\0" * 64
        dynamic = struct.pack(
            "<qQqQqQqQ", 1, 50, 5, 0x1000, 10, 4, 0, 0
        )
        blob = _dynamic_elf(strings, dynamic)
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "past-strtab", blob)
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn(
                "DT_NEEDED name is outside", str(error.exception)
            )

    def test_verify_elf_rejects_truncated_strtab_load_segment(self) -> None:
        module = _load()
        strings = b"\0libc.so.6\0"
        blob = _dynamic_elf(
            strings, _valid_dynamic(len(strings)), load_filesz=0x1000
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "truncated-load", blob)
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn(
                "loadable segment containing DT_STRTAB is truncated",
                str(error.exception),
            )

    def test_verify_elf_rejects_string_table_outside_load_segment(self) -> None:
        module = _load()
        strings = b"\0libc.so.6\0"
        dynamic = _valid_dynamic(len(strings) + 8)
        blob = _dynamic_elf(strings, dynamic)
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "strtab-bounds", blob)
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn(
                "string table extends outside loadable segment",
                str(error.exception),
            )

    def test_verify_elf_rejects_openssl_linkage(self) -> None:
        module = _load()
        strings = b"\0libssl.so.3\0"
        blob = _dynamic_elf(strings, _valid_dynamic(len(strings)))
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "openssl", blob)
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn("dynamically links OpenSSL", str(error.exception))

    def test_verify_elf_rejects_machine_mismatch(self) -> None:
        module = _load()
        header = _elf_header("aarch64", phoff=64, phentsize=56, phnum=1)
        blob = bytes(header) + _phdr(1, 64, 0x400000, 56)
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "wrong-machine", blob)
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn("ELF machine", str(error.exception))

    def test_verify_elf_rejects_non_executable_type(self) -> None:
        module = _load()
        blob = _elf_header()
        struct.pack_into("<H", blob, 16, 1)
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "relocatable", bytes(blob))
            with self.assertRaises(ValueError) as error:
                module.verify_elf(path, "x86_64")
            self.assertIn("not an executable ELF type", str(error.exception))

    def test_verify_elf_rejects_bad_header_identity(self) -> None:
        module = _load()
        for offset, value, message in (
            (6, 0, "identification version"),
            (20, 2, "header version"),
            (52, 32, "header version"),
        ):
            blob = _elf_header()
            if offset in (6, 52):
                struct.pack_into("<H", blob, offset, value)
            else:
                struct.pack_into("<I", blob, offset, value)
            with self.subTest(offset=offset), tempfile.TemporaryDirectory() as tmp:
                path = _write(Path(tmp), "bad-header", bytes(blob))
                with self.assertRaises(ValueError) as error:
                    module.verify_elf(path, "x86_64")
                self.assertIn(message, str(error.exception))

    def test_verify_macho_accepts_thin_64_bit_headers(self) -> None:
        module = _load()
        with tempfile.TemporaryDirectory() as tmp:
            for arch, little in (
                ("x86_64", True),
                ("aarch64", True),
                ("x86_64", False),
            ):
                with self.subTest(arch=arch, little=little):
                    path = _write(
                        Path(tmp), f"{arch}-{little}", _macho(arch, little=little)
                    )
                    module.verify_macho(path, arch)

    def test_verify_macho_rejects_truncated_header(self) -> None:
        module = _load()
        with tempfile.TemporaryDirectory() as tmp:
            for size in (0, 3, 8, 31):
                with self.subTest(size=size):
                    path = _write(
                        Path(tmp), f"macho-{size}", _macho()[:size]
                    )
                    with self.assertRaises(ValueError) as error:
                        module.verify_macho(path, "x86_64")
                    self.assertIn("Mach-O header is truncated", str(error.exception))

    def test_verify_macho_rejects_wrong_format_and_cpu(self) -> None:
        module = _load()
        with tempfile.TemporaryDirectory() as tmp:
            elf_path = _write(Path(tmp), "elf", bytes(_elf_header()))
            with self.assertRaises(ValueError) as error:
                module.verify_macho(elf_path, "x86_64")
            self.assertIn("not a thin 64-bit Mach-O binary", str(error.exception))
            arm_path = _write(Path(tmp), "arm", _macho("aarch64"))
            with self.assertRaises(ValueError) as error:
                module.verify_macho(arm_path, "x86_64")
            self.assertIn("Mach-O CPU", str(error.exception))


if __name__ == "__main__":
    unittest.main()
