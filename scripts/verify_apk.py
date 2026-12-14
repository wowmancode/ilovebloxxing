#!/usr/bin/env python3
"""Verify (or strip signatures from) a rebuilt Roblox instrumentation APK.

The verifier is intentionally independent from apktool: it reads the final
signed APK directly and checks all of the properties that can silently break a
non-root instrumentation build:

  * gadget, config, and overlay entries exist for every required ABI;
  * gadget ELF is the right architecture and its PT_LOAD segments satisfy the
    16 KiB page-size requirement on arm64-v8a (4 KiB minimum on armv7);
  * config JSON uses the Frida 17 schema (runtime = "qjs"), avoids unsupported
    legacy keys, and has the right interaction mode;
  * the embedded overlay contains the payload executor and expected features;
  * the Application class's <clinit> in the correct classes*.dex contains
    const-string("<gadget>") immediately followed by
    System.loadLibrary(String) -- verified by parsing DEX structures, not by
    substring-searching the whole APK;
  * every stored .so is aligned to 16 KiB and zipalign -c -P 16 4 passes;
  * APK Signature Scheme v2 and v3 both verify through apksigner;
  * the binary manifest declares the expected package, permissions, and
    extractNativeLibs=true (and optional debuggable=true) using aapt2.

The separate "strip-signatures" subcommand removes original v1 signature
entries from apktool's unsigned output before zipalign and re-signing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, BinaryIO


EXPECTED_PACKAGE = "com.roblox.client"
ALIGNMENT_16K = 16 * 1024
ALIGNMENT_4K = 4 * 1024
REQUIRED_ELF_MACHINE = {
    "arm64-v8a": (2, 183),       # ELFCLASS64, EM_AARCH64
    "armeabi-v7a": (1, 40),      # ELFCLASS32, EM_ARM
    "x86_64": (2, 62),           # ELFCLASS64, EM_X86_64
    "x86": (1, 3),               # ELFCLASS32, EM_386
}
REQUIRED_ELF_ALIGN = {
    "arm64-v8a": ALIGNMENT_16K,
    "armeabi-v7a": ALIGNMENT_4K,
    "x86_64": ALIGNMENT_16K,
    "x86": ALIGNMENT_4K,
}


class VerifyError(RuntimeError):
    """Raised for a hard verification failure."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_signature_member(name: str) -> bool:
    upper = name.upper()
    if not upper.startswith("META-INF/"):
        return False
    base = upper.rsplit("/", 1)[-1]
    if base == "MANIFEST.MF":
        return True
    return base.endswith((".SF", ".RSA", ".DSA", ".EC"))


def strip_signatures(source_path: Path, output_path: Path) -> int:
    """Rewrite an APK without old META-INF signature entries."""
    if not source_path.is_file():
        raise VerifyError(f"Input APK does not exist: {source_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    removed = 0

    with zipfile.ZipFile(source_path, "r") as source, zipfile.ZipFile(
        output_path, "w"
    ) as destination:
        for info in source.infolist():
            if is_signature_member(info.filename):
                removed += 1
                continue

            new_info = zipfile.ZipInfo(
                filename=info.filename,
                date_time=info.date_time,
            )
            is_native_library = info.filename.startswith("lib/") and info.filename.endswith(".so")
            # Store native libraries uncompressed so zipalign -P 16 can align
            # each one at a 16 KiB boundary regardless of apktool packaging.
            new_info.compress_type = (
                zipfile.ZIP_STORED if is_native_library else info.compress_type
            )
            new_info.external_attr = info.external_attr
            new_info.internal_attr = info.internal_attr
            new_info.create_system = info.create_system
            new_info.comment = info.comment

            if info.is_dir():
                destination.writestr(new_info, b"")
                continue

            with source.open(info, "r") as reader, destination.open(
                new_info, "w"
            ) as writer:
                shutil.copyfileobj(reader, writer, length=1024 * 1024)

    if removed == 0:
        print("[verify] No old META-INF signature entries found", file=sys.stderr)
    else:
        print(
            f"[verify] Removed {removed} old META-INF signature entries",
            file=sys.stderr,
        )
    return 0


def local_data_offset(apk_path: Path, info: zipfile.ZipInfo) -> int:
    """Compute the file offset of a ZIP entry's data using its local header."""
    with apk_path.open("rb") as handle:
        handle.seek(info.header_offset)
        header = handle.read(30)
    if len(header) != 30:
        raise VerifyError(f"Truncated local header for {info.filename}")
    fields = struct.unpack("<4sHHHHHIIIHH", header)
    signature = fields[0]
    if signature != b"PK\x03\x04":
        raise VerifyError(f"Bad local header signature for {info.filename}")
    filename_len = fields[-2]
    extra_len = fields[-1]
    return info.header_offset + 30 + filename_len + extra_len


def read_elf_alignment(stream: BinaryIO, abi: str) -> dict[str, Any]:
    """Parse an ELF header and program headers from a ZIP stream."""
    if abi not in REQUIRED_ELF_MACHINE:
        raise VerifyError(f"Unsupported ABI requested for verification: {abi}")

    ident = stream.read(16)
    if len(ident) != 16 or ident[:4] != b"\x7fELF":
        raise VerifyError("Gadget is not an ELF binary")
    elf_class = ident[4]
    elf_data = ident[5]
    if elf_data != 1:
        raise VerifyError("Gadget ELF is not little-endian")

    expected_class, expected_machine = REQUIRED_ELF_MACHINE[abi]
    if elf_class != expected_class:
        raise VerifyError(
            f"Gadget ELF class {elf_class} does not match {abi} (expected {expected_class})"
        )

    if elf_class == 2:
        rest = stream.read(48)
        if len(rest) != 48:
            raise VerifyError("Truncated ELF64 header")
        header = ident + rest
        e_machine = struct.unpack_from("<H", header, 18)[0]
        e_phoff = struct.unpack_from("<Q", header, 32)[0]
        e_phentsize = struct.unpack_from("<H", header, 54)[0]
        e_phnum = struct.unpack_from("<H", header, 56)[0]
        min_phentsize = 56
        header_size = 64
        p_align_offset = 48
        p_align_fmt = "<Q"
    else:
        rest = stream.read(36)
        if len(rest) != 36:
            raise VerifyError("Truncated ELF32 header")
        header = ident + rest
        e_machine = struct.unpack_from("<H", header, 18)[0]
        e_phoff = struct.unpack_from("<I", header, 28)[0]
        e_phentsize = struct.unpack_from("<H", header, 42)[0]
        e_phnum = struct.unpack_from("<H", header, 44)[0]
        min_phentsize = 32
        header_size = 52
        p_align_offset = 28
        p_align_fmt = "<I"

    if e_machine != expected_machine:
        raise VerifyError(
            f"Gadget ELF machine {e_machine} does not match {abi} (expected {expected_machine})"
        )
    if e_phnum == 0 or e_phnum == 0xFFFF:
        raise VerifyError("Gadget ELF has no directly addressable program header table")
    if e_phentsize < min_phentsize:
        raise VerifyError("Gadget ELF program header entry is too small")
    if e_phoff < header_size:
        raise VerifyError("Gadget ELF program header table overlaps the ELF header")

    skip = e_phoff - header_size
    while skip > 0:
        chunk = stream.read(min(skip, 65536))
        if not chunk:
            raise VerifyError("Unexpected EOF before ELF program header table")
        skip -= len(chunk)

    table_size = e_phentsize * e_phnum
    table = stream.read(table_size)
    if len(table) != table_size:
        raise VerifyError("Truncated ELF program header table")

    load_alignments: list[int] = []
    for index in range(e_phnum):
        program_header = table[
            index * e_phentsize : (index + 1) * e_phentsize
        ]
        p_type = struct.unpack_from("<I", program_header, 0)[0]
        if p_type == 1:  # PT_LOAD
            align = struct.unpack_from(p_align_fmt, program_header, p_align_offset)[0]
            load_alignments.append(align)

    if not load_alignments:
        raise VerifyError("Gadget ELF has no PT_LOAD segments")

    max_align = max(load_alignments)
    required_align = REQUIRED_ELF_ALIGN[abi]
    if max_align < required_align:
        raise VerifyError(
            f"Gadget ELF for {abi} has max PT_LOAD p_align=0x{max_align:x}; "
            f"requires at least 0x{required_align:x}. Use Frida >= 16.5 (17.x preferred)."
        )
    if max_align % 0x1000 != 0:
        raise VerifyError(
            f"Gadget ELF for {abi} has non-page-aligned PT_LOAD p_align=0x{max_align:x}"
        )

    return {
        "elf_class": elf_class,
        "e_machine": e_machine,
        "pt_load_alignments": [f"0x{value:x}" for value in load_alignments],
        "max_pt_load_align": f"0x{max_align:x}",
        "max_pt_load_align_bytes": max_align,
        "required_align_bytes": required_align,
        "sixteen_kb_aligned": max_align >= ALIGNMENT_16K,
    }


def read_uleb128(data: bytes, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if offset >= len(data):
            raise VerifyError("Truncated ULEB128 in DEX")
        byte = data[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return result, offset
        shift += 7
        if shift > 35:
            raise VerifyError("Invalid ULEB128 in DEX")


class DexFile:
    """Minimal read-only DEX parser for class/method verification."""

    def __init__(self, name: str, data: bytes):
        self.name = name
        self.data = data
        if len(data) < 0x70:
            raise VerifyError(f"{name}: file is too small to be a DEX")
        if data[:4] != b"dex\n" or data[7] != 0:
            raise VerifyError(f"{name}: invalid DEX magic")
        endian_tag = struct.unpack_from("<I", data, 0x28)[0]
        if endian_tag != 0x12345678:
            raise VerifyError(f"{name}: unexpected DEX endian tag")

        (
            self.string_ids_size,
            self.string_ids_off,
        ) = struct.unpack_from("<II", data, 0x38)
        (
            self.type_ids_size,
            self.type_ids_off,
        ) = struct.unpack_from("<II", data, 0x40)
        (
            self.proto_ids_size,
            self.proto_ids_off,
        ) = struct.unpack_from("<II", data, 0x48)
        (
            self.method_ids_size,
            self.method_ids_off,
        ) = struct.unpack_from("<II", data, 0x58)
        (
            self.class_defs_size,
            self.class_defs_off,
        ) = struct.unpack_from("<II", data, 0x60)

    def _check_range(self, offset: int, size: int, label: str) -> None:
        if offset < 0 or size < 0 or offset + size > len(self.data):
            raise VerifyError(f"{self.name}: out-of-range {label}")

    def get_string(self, index: int) -> str:
        if index < 0 or index >= self.string_ids_size:
            raise VerifyError(f"{self.name}: string index {index} out of range")
        self._check_range(self.string_ids_off + index * 4, 4, "string_ids")
        data_offset = struct.unpack_from(
            "<I", self.data, self.string_ids_off + index * 4
        )[0]
        self._check_range(data_offset, 1, "string_data")
        _, position = read_uleb128(self.data, data_offset)
        end = self.data.find(b"\x00", position)
        if end == -1:
            raise VerifyError(f"{self.name}: unterminated string data")
        return self.data[position:end].decode("utf-8", errors="replace")

    def get_type(self, index: int) -> str:
        if index < 0 or index >= self.type_ids_size:
            raise VerifyError(f"{self.name}: type index {index} out of range")
        self._check_range(self.type_ids_off + index * 4, 4, "type_ids")
        descriptor_idx = struct.unpack_from(
            "<I", self.data, self.type_ids_off + index * 4
        )[0]
        return self.get_string(descriptor_idx)

    def get_proto(self, index: int) -> str:
        if index < 0 or index >= self.proto_ids_size:
            raise VerifyError(f"{self.name}: proto index {index} out of range")
        self._check_range(self.proto_ids_off + index * 12, 12, "proto_ids")
        _, return_type_idx, parameters_off = struct.unpack_from(
            "<III", self.data, self.proto_ids_off + index * 12
        )
        parameters: list[str] = []
        if parameters_off != 0:
            self._check_range(parameters_off, 4, "type_list")
            size = struct.unpack_from("<I", self.data, parameters_off)[0]
            self._check_range(parameters_off + 4, size * 2, "type_list items")
            for item_index in range(size):
                type_idx = struct.unpack_from(
                    "<H", self.data, parameters_off + 4 + item_index * 2
                )[0]
                parameters.append(self.get_type(type_idx))
        return "(" + "".join(parameters) + ")" + self.get_type(return_type_idx)

    def get_method(self, index: int) -> tuple[str, str, str]:
        if index < 0 or index >= self.method_ids_size:
            raise VerifyError(f"{self.name}: method index {index} out of range")
        self._check_range(self.method_ids_off + index * 8, 8, "method_ids")
        class_idx, proto_idx = struct.unpack_from(
            "<HH", self.data, self.method_ids_off + index * 8
        )
        name_idx = struct.unpack_from(
            "<I", self.data, self.method_ids_off + index * 8 + 4
        )[0]
        return self.get_type(class_idx), self.get_string(name_idx), self.get_proto(proto_idx)

    def find_clinit(self, class_descriptor: str) -> tuple[int, int] | None:
        for class_def_index in range(self.class_defs_size):
            class_def_offset = self.class_defs_off + class_def_index * 32
            self._check_range(class_def_offset, 32, "class_def")
            class_idx = struct.unpack_from("<I", self.data, class_def_offset)[0]
            if self.get_type(class_idx) != class_descriptor:
                continue

            class_data_off = struct.unpack_from(
                "<I", self.data, class_def_offset + 24
            )[0]
            if class_data_off == 0:
                return None
            self._check_range(class_data_off, 4, "class_data_item")
            position = class_data_off
            static_fields_size, position = read_uleb128(self.data, position)
            instance_fields_size, position = read_uleb128(self.data, position)
            direct_methods_size, position = read_uleb128(self.data, position)
            _, position = read_uleb128(self.data, position)  # virtual methods

            for _ in range(static_fields_size + instance_fields_size):
                _, position = read_uleb128(self.data, position)
                _, position = read_uleb128(self.data, position)

            method_idx = 0
            for _ in range(direct_methods_size):
                method_idx_diff, position = read_uleb128(self.data, position)
                method_idx += method_idx_diff
                _, position = read_uleb128(self.data, position)  # access flags
                code_off, position = read_uleb128(self.data, position)
                _, name, _ = self.get_method(method_idx)
                if name == "<clinit>":
                    return code_off, method_idx
            return None
        return None

    def class_has_method(self, class_descriptor: str, method_name: str) -> bool:
        for class_def_index in range(self.class_defs_size):
            class_def_offset = self.class_defs_off + class_def_index * 32
            self._check_range(class_def_offset, 32, "class_def")
            class_idx = struct.unpack_from("<I", self.data, class_def_offset)[0]
            if self.get_type(class_idx) != class_descriptor:
                continue

            class_data_off = struct.unpack_from(
                "<I", self.data, class_def_offset + 24
            )[0]
            if class_data_off == 0:
                return False
            self._check_range(class_data_off, 4, "class_data_item")
            position = class_data_off
            static_fields_size, position = read_uleb128(self.data, position)
            instance_fields_size, position = read_uleb128(self.data, position)
            direct_methods_size, position = read_uleb128(self.data, position)
            virtual_methods_size, position = read_uleb128(self.data, position)

            for _ in range(static_fields_size + instance_fields_size):
                _, position = read_uleb128(self.data, position)
                _, position = read_uleb128(self.data, position)

            for method_count in (direct_methods_size, virtual_methods_size):
                method_idx = 0
                for _ in range(method_count):
                    method_idx_diff, position = read_uleb128(self.data, position)
                    method_idx += method_idx_diff
                    _, position = read_uleb128(self.data, position)  # access flags
                    _, position = read_uleb128(self.data, position)  # code_off
                    _, name, _ = self.get_method(method_idx)
                    if name == method_name:
                        return True
            return False
        return False

    def code_references_method(
        self,
        code_off: int,
        class_descriptor: str,
        method_name: str,
    ) -> bool:
        if code_off == 0:
            return False
        self._check_range(code_off, 16, "code_item")
        insns_size = struct.unpack_from("<I", self.data, code_off + 12)[0]
        insns_offset = code_off + 16
        self._check_range(insns_offset, insns_size * 2, "code_item instructions")
        units = struct.unpack_from(f"<{insns_size}H", self.data, insns_offset)

        for index in range(len(units) - 1):
            opcode = units[index] & 0xFF
            if opcode not in (0x71, 0x77):  # invoke-static[/range]
                continue
            method_idx = units[index + 1]
            if method_idx >= self.method_ids_size:
                continue
            method_class, name, _ = self.get_method(method_idx)
            if method_class == class_descriptor and name == method_name:
                return True
        return False

    def clinit_calls_load_library(self, code_off: int, gadget_name: str) -> bool:
        if code_off == 0:
            return False
        self._check_range(code_off, 16, "code_item")
        insns_size = struct.unpack_from("<I", self.data, code_off + 12)[0]
        insns_offset = code_off + 16
        self._check_range(insns_offset, insns_size * 2, "code_item instructions")
        units = struct.unpack_from(f"<{insns_size}H", self.data, insns_offset)

        def resolve_const_string(index: int) -> tuple[int, int] | None:
            opcode = units[index] & 0xFF
            if opcode == 0x1A and index + 1 < len(units):
                return units[index + 1], index + 2
            if opcode == 0x1B and index + 2 < len(units):
                string_idx = units[index + 1] | (units[index + 2] << 16)
                return string_idx, index + 3
            return None

        for index in range(len(units)):
            resolved = resolve_const_string(index)
            if resolved is None:
                continue
            string_idx, invoke_index = resolved
            if self.get_string(string_idx) != gadget_name:
                continue
            if invoke_index + 1 >= len(units):
                continue
            invoke_opcode = units[invoke_index] & 0xFF
            if invoke_opcode not in (0x71, 0x77):  # invoke-static[/range]
                continue
            method_idx = units[invoke_index + 1]
            if method_idx >= self.method_ids_size:
                continue
            class_desc, method_name, proto = self.get_method(method_idx)
            if (
                class_desc == "Ljava/lang/System;"
                and method_name == "loadLibrary"
                and proto == "(Ljava/lang/String;)V"
            ):
                return True
        return False


class Verifier:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.apk_path = Path(args.apk).resolve()
        self.failures: list[str] = []
        self.report: dict[str, Any] = {
            "ok": False,
            "apk": str(self.apk_path),
            "sha256": None,
            "size": None,
            "abis": list(args.abi),
            "gadget_name": args.gadget_name,
            "application_class": args.application_class,
            "config_mode": args.config_mode,
            "absolute_overlay": bool(getattr(args, "absolute_overlay", False)),
            "checks": {},
            "failures": [],
        }
        self.zip_info: dict[str, zipfile.ZipInfo] = {}
        self.apk_path_str = str(self.apk_path)

    def fail(self, message: str) -> None:
        print(f"[verify][FAIL] {message}", file=sys.stderr)
        self.failures.append(message)

    def note(self, message: str) -> None:
        print(f"[verify] {message}", file=sys.stderr)

    def run(self) -> int:
        if not self.apk_path.is_file() or self.apk_path.stat().st_size == 0:
            self.fail(f"APK does not exist or is empty: {self.apk_path}")
            return self.finish()

        self.report["size"] = self.apk_path.stat().st_size
        self.report["sha256"] = sha256_file(self.apk_path)

        try:
            with zipfile.ZipFile(self.apk_path, "r") as archive:
                bad = archive.testzip()
                if bad is not None:
                    self.fail(f"APK ZIP is corrupt at member {bad!r}")
                self.zip_info = {
                    info.filename: info for info in archive.infolist()
                }
        except (OSError, zipfile.BadZipFile) as exc:
            self.fail(f"APK is not a readable ZIP: {exc}")
            return self.finish()

        try:
            self.check_embedded_files()
        except Exception as exc:  # keep verifying independent sections
            self.fail(f"Embedded-file verification raised: {exc}")
        try:
            self.check_dex_clinit()
        except Exception as exc:
            self.fail(f"DEX verification raised: {exc}")
        try:
            self.check_manifest()
        except Exception as exc:
            self.fail(f"Manifest verification raised: {exc}")
        try:
            self.check_alignment()
        except Exception as exc:
            self.fail(f"Alignment verification raised: {exc}")
        try:
            self.check_signature()
        except Exception as exc:
            self.fail(f"Signature verification raised: {exc}")

        return self.finish()

    def finish(self) -> int:
        self.report["ok"] = len(self.failures) == 0
        self.report["failures"] = list(self.failures)
        if self.args.report:
            report_path = Path(self.args.report)
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(
                json.dumps(self.report, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        if self.failures:
            print(
                f"[verify] FAILED with {len(self.failures)} issue(s)",
                file=sys.stderr,
            )
            return 1
        self.note("All checks passed")
        return 0

    def check_embedded_files(self) -> None:
        gadget_name = self.args.gadget_name
        gadget_filename = f"lib{gadget_name}.so"
        config_filename = f"lib{gadget_name}.config.so"
        overlay_filename = f"lib{gadget_name}.overlay.so"

        self.report["checks"]["embedded"] = {}
        abi_report: dict[str, Any] = {}

        with zipfile.ZipFile(self.apk_path, "r") as archive:
            for abi in self.args.abi:
                abi_result: dict[str, Any] = {}
                base = f"lib/{abi}"
                required_entries = {
                    "gadget": f"{base}/{gadget_filename}",
                    "config": f"{base}/{config_filename}",
                    "overlay": f"{base}/{overlay_filename}",
                }

                for kind, entry_name in required_entries.items():
                    info = self.zip_info.get(entry_name)
                    if info is None:
                        self.fail(f"Missing APK entry: {entry_name}")
                        abi_result[kind] = {"entry": entry_name, "present": False}
                        continue
                    if info.compress_type != zipfile.ZIP_STORED:
                        self.fail(
                            f"{entry_name} is compressed; zipalign -P 16 requires "
                            "uncompressed .so entries"
                        )
                    abi_result[kind] = {
                        "entry": entry_name,
                        "present": True,
                        "size": info.file_size,
                        "compressed": info.compress_type != zipfile.ZIP_STORED,
                    }

                gadget_info = self.zip_info.get(required_entries["gadget"])
                if gadget_info is not None:
                    try:
                        with archive.open(gadget_info, "r") as stream:
                            elf_info = read_elf_alignment(stream, abi)
                        abi_result["gadget"].update(elf_info)
                        if abi in {"arm64-v8a", "x86_64"}:
                            abi_result["gadget"]["sixteen_kb_required"] = True
                        else:
                            abi_result["gadget"]["sixteen_kb_required"] = False
                    except VerifyError as exc:
                        self.fail(f"{required_entries['gadget']}: {exc}")
                        abi_result["gadget"]["error"] = str(exc)

                config_info = self.zip_info.get(required_entries["config"])
                if config_info is not None:
                    try:
                        config = json.loads(archive.read(config_info).decode("utf-8"))
                        self.verify_config_object(config, f"{abi} config")
                        abi_result["config"].update(
                            {
                                "interaction_type": config.get("interaction", {}).get("type"),
                                "runtime": config.get("runtime"),
                            }
                        )
                    except Exception as exc:
                        self.fail(f"{required_entries['config']}: {exc}")
                        abi_result["config"]["error"] = str(exc)

                overlay_info = self.zip_info.get(required_entries["overlay"])
                if overlay_info is not None:
                    try:
                        overlay_text = archive.read(overlay_info).decode("utf-8")
                        required_fragments = [
                            "new Function",
                            "TYPE_APPLICATION_OVERLAY",
                            "FLAG_NOT_FOCUSABLE",
                            "BLOXXY_OVERLAY",
                            "Run File",
                            "Eval Text",
                            "Grant Permission",
                            "Reload",
                        ]
                        missing_fragments = [
                            fragment
                            for fragment in required_fragments
                            if fragment not in overlay_text
                        ]
                        if missing_fragments:
                            self.fail(
                                f"{required_entries['overlay']} is missing expected "
                                f"fragments: {', '.join(missing_fragments)}"
                            )
                        if self.args.payload:
                            payload_text = Path(self.args.payload).read_text(
                                encoding="utf-8"
                            )
                            encoded_payload = json.dumps(
                                payload_text, ensure_ascii=False
                            ).replace("\u2028", "\\u2028").replace(
                                "\u2029", "\\u2029"
                            )
                            if encoded_payload not in overlay_text:
                                self.fail(
                                    f"{required_entries['overlay']} does not contain "
                                    "the build-time JSON-embedded payload from "
                                    f"{self.args.payload}"
                                )
                        abi_result["overlay"]["features_checked"] = True
                    except Exception as exc:
                        self.fail(f"{required_entries['overlay']}: {exc}")
                        abi_result["overlay"]["error"] = str(exc)

                abi_report[abi] = abi_result

        self.report["checks"]["embedded"] = abi_report

    def verify_config_object(self, config: dict[str, Any], label: str) -> None:
        if config.get("runtime") != "qjs":
            self.fail(f"{label}: runtime must be the Frida enum string 'qjs'")
        for unsupported in ("java", "log"):
            if unsupported in config:
                self.fail(
                    f"{label}: Frida 17 Gadget Config does not define {unsupported!r}"
                )

        interaction = config.get("interaction", {})
        if self.args.config_mode == "script":
            if interaction.get("type") != "script":
                self.fail(f"{label}: interaction.type must be 'script'")
            expected_path = (
                "/data/user/0/com.roblox.client/files/bloxxy_overlay.js"
                if getattr(self.args, "absolute_overlay", False)
                else f"lib{self.args.gadget_name}.overlay.so"
            )
            if interaction.get("path") != expected_path:
                self.fail(
                    f"{label}: interaction.path must be {expected_path!r}, "
                    f"found {interaction.get('path')!r}"
                )
            if interaction.get("on_change") != "reload":
                self.fail(f"{label}: interaction.on_change must be 'reload'")
        elif self.args.config_mode == "listen":
            if interaction.get("type") != "listen":
                self.fail(f"{label}: interaction.type must be 'listen'")
            if interaction.get("address") not in {"127.0.0.1", "localhost", "::1"}:
                self.fail(
                    f"{label}: listen address must be loopback, found "
                    f"{interaction.get('address')!r}"
                )
            if interaction.get("port") == 27042:
                self.fail(f"{label}: listen port must not be the default 27042")
        else:
            self.fail(f"{label}: unsupported verification config mode")

    def check_dex_clinit(self) -> None:
        target_descriptor = "L" + self.args.application_class.replace(".", "/") + ";"
        bootstrap_descriptor = "Lcom/roblox/client/BloxxyBootstrap;"
        absolute_overlay = bool(getattr(self.args, "absolute_overlay", False))
        dex_names = sorted(
            (
                name
                for name in self.zip_info
                if re.fullmatch(r"classes\d*\.dex", name)
            ),
            key=lambda name: (0 if name == "classes.dex" else 1, name),
        )
        if not dex_names:
            self.fail("APK contains no classes*.dex")
            return

        matches: list[dict[str, Any]] = []
        bootstrap_matches: list[str] = []
        with zipfile.ZipFile(self.apk_path, "r") as archive:
            for dex_name in dex_names:
                data = archive.read(dex_name)
                dex = DexFile(dex_name, data)
                if absolute_overlay and dex.class_has_method(
                    bootstrap_descriptor, "prepareOverlay"
                ):
                    bootstrap_matches.append(dex_name)
                clinit = dex.find_clinit(target_descriptor)
                if clinit is None:
                    continue
                code_off, method_idx = clinit
                loaded = dex.clinit_calls_load_library(code_off, self.args.gadget_name)
                bootstrap_called = (
                    dex.code_references_method(
                        code_off, bootstrap_descriptor, "prepareOverlay"
                    )
                    if absolute_overlay
                    else not absolute_overlay
                )
                matches.append(
                    {
                        "dex": dex_name,
                        "class": self.args.application_class,
                        "class_descriptor": target_descriptor,
                        "clinit_method_idx": method_idx,
                        "clinit_code_off": code_off,
                        "load_library_verified": loaded,
                        "overlay_bootstrap_verified": bootstrap_called,
                    }
                )

        if not matches:
            self.fail(
                f"Application class {target_descriptor} or its <clinit> was not found "
                "in any classes*.dex"
            )
        elif len(matches) > 1:
            locations = ", ".join(match["dex"] for match in matches)
            self.fail(
                f"Application class {target_descriptor} appears in multiple dex files: "
                f"{locations}"
            )
        else:
            match = matches[0]
            if not match["load_library_verified"]:
                self.fail(
                    f"{match['dex']}: {target_descriptor}-><clinit>()V does not contain "
                    f'const-string "{self.args.gadget_name}" followed by '
                    "Ljava/lang/System;->loadLibrary(Ljava/lang/String;)V"
                )
            else:
                self.note(
                    f"loadLibrary verified in {match['dex']} "
                    f"{target_descriptor}-><clinit>()V"
                )
            if absolute_overlay and not match["overlay_bootstrap_verified"]:
                self.fail(
                    f"{match['dex']}: {target_descriptor}-><clinit>()V does not call "
                    f"{bootstrap_descriptor}->prepareOverlay()V before loading Gadget"
                )

        if absolute_overlay:
            if not bootstrap_matches:
                self.fail(
                    f"Overlay bootstrap helper {bootstrap_descriptor}->prepareOverlay()V "
                    "was not found in any classes*.dex"
                )
            else:
                self.note(
                    "Overlay bootstrap helper verified in "
                    + ", ".join(bootstrap_matches)
                )

        self.report["checks"]["dex"] = {
            "target_descriptor": target_descriptor,
            "matches": matches,
            "bootstrap": {
                "descriptor": bootstrap_descriptor,
                "method": "prepareOverlay",
                "matches": bootstrap_matches,
            },
        }

    def check_manifest(self) -> None:
        aapt2 = self.args.aapt2
        if not aapt2:
            self.fail("--aapt2 is required to verify the compiled binary manifest")
            return

        command = [
            str(aapt2),
            "dump",
            "xmltree",
            "--file",
            "AndroidManifest.xml",
            str(self.apk_path),
        ]
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            self.fail(
                f"aapt2 dump xmltree failed ({proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
            return
        dump = proc.stdout
        checks: dict[str, Any] = {}

        package_ok = f'package="{EXPECTED_PACKAGE}"' in dump
        checks["package"] = {"expected": EXPECTED_PACKAGE, "ok": package_ok}
        if not package_ok:
            self.fail(f"Manifest package is not {EXPECTED_PACKAGE!r}")

        for permission in (
            "android.permission.INTERNET",
            "android.permission.SYSTEM_ALERT_WINDOW",
        ):
            present = permission in dump
            checks.setdefault("permissions", {})[permission] = present
            if not present:
                self.fail(f"Manifest does not declare {permission}")

        extract_match = re.search(
            r"extractNativeLibs[^\n]*=\s*(?:true|\(type 0x12\)0xffffffff)", dump
        )
        extract_ok = extract_match is not None
        checks["extractNativeLibs"] = extract_ok
        if not extract_ok:
            self.fail("Manifest does not set android:extractNativeLibs=true")

        if self.args.debuggable:
            debuggable_match = re.search(
                r"debuggable[^\n]*=\s*(?:true|\(type 0x12\)0xffffffff)", dump
            )
            checks["debuggable"] = debuggable_match is not None
            if debuggable_match is None:
                self.fail("Manifest does not set android:debuggable=true as requested")
        else:
            checks["debuggable_required"] = False

        self.report["checks"]["manifest"] = checks

    def check_alignment(self) -> None:
        alignment_report: dict[str, Any] = {
            "stored_so_entries": [],
            "misaligned": [],
        }

        with zipfile.ZipFile(self.apk_path, "r") as archive:
            for info in archive.infolist():
                if not info.filename.startswith("lib/") or not info.filename.endswith(".so"):
                    continue
                if info.compress_type != zipfile.ZIP_STORED:
                    self.fail(
                        f"Native entry is compressed and cannot be 16 KiB zip-aligned: "
                        f"{info.filename}"
                    )
                    continue
                data_offset = local_data_offset(self.apk_path, info)
                aligned = (data_offset % ALIGNMENT_16K) == 0
                row = {
                    "entry": info.filename,
                    "data_offset": data_offset,
                    "aligned_16k": aligned,
                }
                alignment_report["stored_so_entries"].append(row)
                if not aligned:
                    alignment_report["misaligned"].append(row)

        if alignment_report["misaligned"]:
            for row in alignment_report["misaligned"]:
                self.fail(
                    f"{row['entry']} data offset 0x{row['data_offset']:x} is not "
                    "16 KiB aligned"
                )
        if not alignment_report["stored_so_entries"]:
            self.fail("APK has no stored lib/*.so entries to verify")

        if self.args.zipalign:
            command = [
                str(self.args.zipalign),
                "-c",
                "-P",
                "16",
                "4",
                str(self.apk_path),
            ]
            proc = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            alignment_report["zipalign_command"] = " ".join(command)
            alignment_report["zipalign_returncode"] = proc.returncode
            alignment_report["zipalign_output"] = (
                proc.stdout.strip() + "\n" + proc.stderr.strip()
            ).strip()
            if proc.returncode != 0:
                self.fail(
                    f"zipalign -c -P 16 4 failed: "
                    f"{alignment_report['zipalign_output']}"
                )
        else:
            self.fail("--zipalign is required for final alignment verification")

        self.report["checks"]["alignment"] = alignment_report

    def check_signature(self) -> None:
        if not self.args.apksigner:
            self.fail("--apksigner is required for signature verification")
            return

        command = [
            str(self.args.apksigner),
            "verify",
            "--verbose",
            "--print-certs",
            str(self.apk_path),
        ]
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        output = (proc.stdout + "\n" + proc.stderr).strip()
        signature_report: dict[str, Any] = {
            "apksigner_returncode": proc.returncode,
            "v1": bool(re.search(r"Verified using v1 scheme.*:\s*true", output)),
            "v2": bool(re.search(r"Verified using v2 scheme.*:\s*true", output)),
            "v3": bool(re.search(r"Verified using v3 scheme.*:\s*true", output)),
            "v3_1": bool(re.search(r"Verified using v3\.1 scheme.*:\s*true", output)),
            "v4": bool(re.search(r"Verified using v4 scheme.*:\s*true", output)),
            "signer_digests": re.findall(
                r"Signer #\d+ certificate SHA-256 digest:\s*([0-9a-fA-F]+)", output
            ),
        }
        signature_report["output"] = output[-4000:]

        if proc.returncode != 0:
            self.fail(f"apksigner verify failed ({proc.returncode}): {output[-1000:]}")
        if not signature_report["v2"]:
            self.fail("APK Signature Scheme v2 is not present or did not verify")
        if not signature_report["v3"]:
            self.fail("APK Signature Scheme v3 is not present or did not verify")
        if not signature_report["signer_digests"]:
            self.fail("apksigner reported no signer certificate SHA-256 digest")
        if proc.returncode == 0 and signature_report["v2"] and signature_report["v3"]:
            self.note("APK Signature Scheme v2 and v3 verified")

        self.report["checks"]["signature"] = signature_report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify or signature-strip the rebuilt Roblox APK."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    strip = subparsers.add_parser(
        "strip-signatures",
        help="Remove old META-INF signature files before zipalign/signing",
    )
    strip.add_argument("input", help="Unsigned APK produced by apktool")
    strip.add_argument("output", help="APK to write without old signatures")

    verify = subparsers.add_parser("verify", help="Run all final APK checks")
    verify.add_argument("--apk", required=True)
    verify.add_argument("--gadget-name", required=True)
    verify.add_argument(
        "--abi",
        action="append",
        required=True,
        dest="abi",
        help="Required ABI; repeat for arm64-v8a and armeabi-v7a",
    )
    verify.add_argument("--application-class", required=True)
    verify.add_argument(
        "--config-mode",
        choices=("script", "listen"),
        required=True,
    )
    verify.add_argument(
        "--absolute-overlay",
        action="store_true",
        help="Require interaction.path to use the app-private overlay written by BloxxyBootstrap",
    )
    verify.add_argument("--payload", help="payload_example.js path to compare")
    verify.add_argument("--report", help="Write JSON verification report here")
    verify.add_argument("--apksigner", help="apksigner executable")
    verify.add_argument("--zipalign", help="zipalign executable (Build-Tools >= 35)")
    verify.add_argument("--aapt2", help="aapt2 executable for binary manifest dump")
    verify.add_argument(
        "--debuggable",
        action="store_true",
        help="Require android:debuggable=true in the compiled manifest",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "strip-signatures":
        try:
            return strip_signatures(Path(args.input), Path(args.output))
        except (OSError, VerifyError, zipfile.BadZipFile) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    if args.command == "verify":
        return Verifier(args).run()

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

