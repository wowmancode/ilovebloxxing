#!/usr/bin/env python3
"""Patch an apktool-decoded Roblox tree for in-process Gadget injection.

Responsibilities:

  * validate package com.roblox.client and reject still-split manifests;
  * add INTERNET and SYSTEM_ALERT_WINDOW permissions;
  * force android:extractNativeLibs="true" (and optionally android:debuggable);
  * locate the Application class across every smali* directory (multi-dex);
  * inject System.loadLibrary("<gadget>") into Application <clinit>, creating
    <clinit> if absent, or synthesizing a fallback Application class when the
    manifest relies on the framework default;
  * force .so entries to be stored uncompressed so zipalign -P 16 can align
    each native library at a 16 KiB boundary;
  * render overlay.js with payload_example.js embedded as the default text;
  * validate and render the Gadget configuration for the chosen library name.

This script operates only inside --decoded-dir and the explicit output paths.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


ANDROID_NS = "http://schemas.android.com/apk/res/android"
ANDROID_ATTR_NAME = f"{{{ANDROID_NS}}}name"
ANDROID_ATTR_LABEL = f"{{{ANDROID_NS}}}label"
ANDROID_ATTR_EXTRACT = f"{{{ANDROID_NS}}}extractNativeLibs"
ANDROID_ATTR_DEBUGGABLE = f"{{{ANDROID_NS}}}debuggable"
ANDROID_ATTR_SPLIT = f"{{{ANDROID_NS}}}split"
ANDROID_ATTR_IS_SPLIT_REQUIRED = f"{{{ANDROID_NS}}}isSplitRequired"
ANDROID_ATTR_REQUIRED_SPLIT_TYPES = f"{{{ANDROID_NS}}}requiredSplitTypes"
ANDROID_ATTR_SPLIT_TYPES = f"{{{ANDROID_NS}}}splitTypes"

EXPECTED_PACKAGE = "com.roblox.client"
WRAPPER_APPLICATION = "com.roblox.client.BloxxyApplication"
OVERLAY_PLACEHOLDER = '"__BLOXXY_DEFAULT_PAYLOAD_UNSET__"'
DIAGNOSTIC_PLACEHOLDER = '"__BLOXXY_DIAGNOSTIC_MODE__"'
FORCE_IN_APP_PLACEHOLDER = '"__BLOXXY_FORCE_IN_APP__"'
BOOTSTRAP_CLASS = "com.roblox.client.BloxxyBootstrap"
BOOTSTRAP_DESCRIPTOR = "Lcom/roblox/client/BloxxyBootstrap;"
ABSOLUTE_OVERLAY_DIR = "/data/user/0/com.roblox.client/files"
ABSOLUTE_OVERLAY_PATH = ABSOLUTE_OVERLAY_DIR + "/bloxxy_overlay.js"
PATCH_MARKER = "BLOXXY_INJECT_LOAD_LIBRARY"
GADGET_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]*$")


class PrepareError(RuntimeError):
    """Raised when the decoded APK does not satisfy pipeline invariants."""


def log(message: str) -> None:
    print(f"[prepare] {message}", file=sys.stderr)


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def find_application(manifest_root: ET.Element) -> ET.Element:
    for child in list(manifest_root):
        if local_name(child.tag) == "application":
            return child
    raise PrepareError("AndroidManifest.xml has no <application> element")


def register_manifest_namespaces(manifest_text: str) -> None:
    """Preserve the original namespace prefixes when ElementTree rewrites XML."""
    for prefix, uri in re.findall(
        r'xmlns:([A-Za-z_][A-Za-z0-9_.-]*)="([^"]+)"', manifest_text
    ):
        if prefix == "xml":
            continue
        try:
            ET.register_namespace(prefix, uri)
        except ValueError:
            # Ignore reserved/invalid prefixes; apktool output uses valid ones.
            pass
    # Guarantee the Android namespace always keeps its canonical prefix even if
    # the decoded manifest declared it through a nonstandard alias.
    ET.register_namespace("android", ANDROID_NS)


def patch_manifest(
    decoded_dir: Path,
    gadget_name: str,
    debuggable: bool,
    merged_splits: bool,
    diagnostic: bool = False,
) -> dict[str, Any]:
    manifest_path = decoded_dir / "AndroidManifest.xml"
    if not manifest_path.is_file():
        raise PrepareError(f"Decoded APK has no AndroidManifest.xml: {manifest_path}")

    manifest_text = manifest_path.read_text(encoding="utf-8")
    register_manifest_namespaces(manifest_text)
    try:
        tree = ET.ElementTree(ET.fromstring(manifest_text))
    except ET.ParseError as exc:
        raise PrepareError(f"Could not parse decoded AndroidManifest.xml: {exc}") from exc

    root = tree.getroot()
    package = root.get("package", "")
    if package != EXPECTED_PACKAGE:
        raise PrepareError(
            f"Expected package {EXPECTED_PACKAGE!r}, found {package!r}. "
            "This pipeline only targets com.roblox.client."
        )

    # A non-empty android:split means the input is a single split APK, not a
    # merged standalone APK. Installing it as a base APK will fail with
    # INSTALL_FAILED_MISSING_SPLIT; hard-fail instead of producing a bad build.
    split_value = root.get(ANDROID_ATTR_SPLIT)
    if split_value:
        raise PrepareError(
            f"Input is still an unmerged split APK (android:split={split_value!r}). "
            "Run APKEditor on the base and all split_config.*.apk files first, or "
            "pass the original .apkm bundle to build_apk.sh."
        )

    split_metadata_attrs = [
        ANDROID_ATTR_IS_SPLIT_REQUIRED,
        ANDROID_ATTR_REQUIRED_SPLIT_TYPES,
        ANDROID_ATTR_SPLIT_TYPES,
    ]
    present_split_metadata: list[str] = []
    if root.get(ANDROID_ATTR_IS_SPLIT_REQUIRED) == "true":
        present_split_metadata.append("isSplitRequired")
    if root.get(ANDROID_ATTR_REQUIRED_SPLIT_TYPES):
        present_split_metadata.append("requiredSplitTypes")
    if root.get(ANDROID_ATTR_SPLIT_TYPES):
        present_split_metadata.append("splitTypes")
    if present_split_metadata and not merged_splits:
        raise PrepareError(
            "Input declares split requirements ("
            + ", ".join(present_split_metadata)
            + ") but this build was not produced by merging the split set. "
            "Pass the original .apkm so APKEditor can merge base + config splits, "
            "or supply an already merged APK with split metadata removed."
        )

    # APKEditor normally strips split metadata. If remnants survive a merge,
    # remove them after verification that no android:split attribute remains;
    # otherwise Android refuses to install the standalone APK.
    if merged_splits:
        for attr in split_metadata_attrs:
            if attr in root.attrib:
                del root.attrib[attr]
                log(
                    "Removed residual split manifest attribute after APKEditor merge: "
                    + attr.rsplit("}", 1)[-1]
                )

    application = find_application(root)
    application.set(ANDROID_ATTR_EXTRACT, "true")
    if debuggable:
        application.set(ANDROID_ATTR_DEBUGGABLE, "true")
    if diagnostic:
        # Make the installed diagnostic build visually distinguishable from
        # the Play Store Roblox app without requiring ADB or app inspection.
        application.set(ANDROID_ATTR_LABEL, "Bloxxy Roblox")

    # Add required normal/special permissions before <application>. Duplicates
    # are avoided by comparing android:name values exactly.
    required_permissions = [
        "android.permission.INTERNET",
        "android.permission.SYSTEM_ALERT_WINDOW",
    ]
    existing_permissions: set[str] = set()
    for child in list(root):
        if local_name(child.tag) == "uses-permission":
            permission_name = child.get(ANDROID_ATTR_NAME)
            if permission_name:
                existing_permissions.add(permission_name)

    for permission in required_permissions:
        if permission in existing_permissions:
            continue
        permission_element = ET.Element(
            "uses-permission", {ANDROID_ATTR_NAME: permission}
        )
        app_index = list(root).index(application)
        root.insert(app_index, permission_element)
        existing_permissions.add(permission)

    raw_application_name = application.get(ANDROID_ATTR_NAME)
    create_wrapper = False
    if not raw_application_name:
        application_class = WRAPPER_APPLICATION
        application.set(ANDROID_ATTR_NAME, application_class)
        create_wrapper = True
    else:
        if raw_application_name.startswith("."):
            application_class = package + raw_application_name
        elif "." not in raw_application_name:
            application_class = package + "." + raw_application_name
        else:
            application_class = raw_application_name

        if application_class == "android.app.Application":
            application_class = WRAPPER_APPLICATION
            application.set(ANDROID_ATTR_NAME, application_class)
            create_wrapper = True
        elif not re.fullmatch(
            r"[A-Za-z_$][A-Za-z0-9_$]*(\.[A-Za-z_$][A-Za-z0-9_$]*)*",
            application_class,
        ):
            raise PrepareError(
                f"Application class name is not a valid Java class name: {application_class!r}"
            )

    # Register any remaining namespace declarations that exist only on child
    # elements so ElementTree does not invent ns0/ns1 prefixes.
    tree.write(manifest_path, encoding="utf-8", xml_declaration=True)

    return {
        "package": package,
        "application": application,
        "application_class": application_class,
        "create_wrapper": create_wrapper,
        "permissions": sorted(existing_permissions),
        "debuggable": application.get(ANDROID_ATTR_DEBUGGABLE) == "true",
        "extract_native_libs": application.get(ANDROID_ATTR_EXTRACT) == "true",
        "application_label": application.get(ANDROID_ATTR_LABEL),
    }


def smali_directory_sort_key(path: Path) -> tuple[int, str]:
    if path.name == "smali":
        return (1, path.name)
    match = re.fullmatch(r"smali_classes(\d+)", path.name)
    if match:
        return (int(match.group(1)) + 1, path.name)
    return (10_000, path.name)


def smali_directories(decoded_dir: Path) -> list[Path]:
    dirs = []
    for candidate in decoded_dir.iterdir():
        if not candidate.is_dir():
            continue
        if candidate.name == "smali" or re.fullmatch(r"smali_classes\d+", candidate.name):
            dirs.append(candidate)
    return sorted(dirs, key=smali_directory_sort_key)


def descriptor_for_class(class_name: str) -> str:
    return "L" + class_name.replace(".", "/") + ";"


def escape_smali_string(value: str) -> str:
    """Encode text as a safe single-line smali string literal body."""
    out: list[str] = []
    for char in value:
        code = ord(char)
        if char == "\\":
            out.append("\\\\")
        elif char == '"':
            out.append('\\"')
        elif char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04x}")
        elif code <= 0xFFFF:
            out.append(char if code <= 0x7E else f"\\u{code:04x}")
        else:
            code -= 0x10000
            high = 0xD800 + (code >> 10)
            low = 0xDC00 + (code & 0x3FF)
            out.append(f"\\u{high:04x}\\u{low:04x}")
    return "".join(out)


def create_overlay_writer_class(smali_dir: Path, overlay_text: str) -> Path:
    """Emit a helper class that writes the rendered overlay before Gadget loads.

    Gadget config files cannot interpolate the per-install native library path.
    This helper writes the overlay to the primary user's app-private files
    directory and the config uses that absolute path, removing any dependency
    on Gadget's relative script-path resolution.
    """
    relative_path = Path(*BOOTSTRAP_CLASS.split(".")).with_suffix(".smali")
    target = smali_dir / relative_path
    if target.exists():
        raise PrepareError(
            f"Cannot create overlay bootstrap class {BOOTSTRAP_CLASS}: "
            f"class already exists at {target}"
        )

    escaped_overlay = escape_smali_string(overlay_text)
    escaped_dir = escape_smali_string(ABSOLUTE_OVERLAY_DIR)
    escaped_path = escape_smali_string(ABSOLUTE_OVERLAY_PATH)
    smali = f"""\
.class public final {BOOTSTRAP_DESCRIPTOR}
.super Ljava/lang/Object;
.source "BloxxyBootstrap.java"

.method public static prepareOverlay()V
    .locals 5
    .prologue
    :try_start_0
    new-instance v0, Ljava/io/File;
    const-string v1, "{escaped_dir}"
    invoke-direct {{v0, v1}}, Ljava/io/File;-><init>(Ljava/lang/String;)V
    invoke-virtual {{v0}}, Ljava/io/File;->exists()Z
    move-result v2
    if-nez v2, :cond_0
    invoke-virtual {{v0}}, Ljava/io/File;->mkdirs()Z
    :cond_0
    new-instance v0, Ljava/io/File;
    const-string v1, "{escaped_path}"
    invoke-direct {{v0, v1}}, Ljava/io/File;-><init>(Ljava/lang/String;)V
    new-instance v2, Ljava/io/FileOutputStream;
    invoke-direct {{v2, v0}}, Ljava/io/FileOutputStream;-><init>(Ljava/io/File;)V
    const-string v1, "{escaped_overlay}"
    const-string v3, "UTF-8"
    invoke-virtual {{v1, v3}}, Ljava/lang/String;->getBytes(Ljava/lang/String;)[B
    move-result-object v1
    invoke-virtual {{v2, v1}}, Ljava/io/FileOutputStream;->write([B)V
    invoke-virtual {{v2}}, Ljava/io/FileOutputStream;->flush()V
    invoke-virtual {{v2}}, Ljava/io/FileOutputStream;->close()V
    :try_end_0
    .catch Ljava/lang/Throwable; {{:try_start_0 .. :try_end_0}} :catch_0
    return-void
    :catch_0
    move-exception v0
    return-void
.end method
"""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(smali, encoding="utf-8")
    return target


def create_wrapper_application(
    decoded_dir: Path,
    class_name: str,
    gadget_name: str,
    bootstrap_descriptor: str | None = None,
) -> tuple[Path, str]:
    smali_dirs = smali_directories(decoded_dir)
    if not smali_dirs:
        raise PrepareError(
            "Decoded APK has no smali directory; cannot synthesize an Application class"
        )

    relative_path = Path(*class_name.split(".")).with_suffix(".smali")
    existing = [directory / relative_path for directory in smali_dirs if (directory / relative_path).exists()]
    if existing:
        raise PrepareError(
            f"Cannot create fallback Application class {class_name}: "
            f"class already exists at {existing[0]}"
        )

    target = smali_dirs[0] / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor = descriptor_for_class(class_name)
    helper_call = (
        f"    invoke-static {{}}, {bootstrap_descriptor}->prepareOverlay()V\n"
        if bootstrap_descriptor
        else ""
    )
    smali = f"""\
.class public {descriptor}
.super Landroid/app/Application;
.source "BloxxyApplication.java"

.method public constructor <init>()V
    .locals 0
    invoke-direct {{p0}}, Landroid/app/Application;-><init>()V
    return-void
.end method

.method static constructor <clinit>()V
    .locals 1
{helper_call}\
    # {PATCH_MARKER}
    const-string v0, "{gadget_name}"
    invoke-static {{v0}}, Ljava/lang/System;->loadLibrary(Ljava/lang/String;)V
    return-void
.end method
"""
    target.write_text(smali, encoding="utf-8")
    return target, smali_dirs[0].name


def find_application_smali(
    decoded_dir: Path, class_name: str
) -> tuple[Path, Path]:
    relative_path = Path(*class_name.split(".")).with_suffix(".smali")
    matches = [
        (directory, directory / relative_path)
        for directory in smali_directories(decoded_dir)
        if (directory / relative_path).is_file()
    ]
    if not matches:
        searched = ", ".join(p.name for p in smali_directories(decoded_dir)) or "(none)"
        raise PrepareError(
            f"Could not locate Application class {class_name} in decoded smali "
            f"directories [{searched}]. The manifest names a class absent from "
            "all classes*.dex files."
        )
    if len(matches) > 1:
        locations = ", ".join(str(path) for _, path in matches)
        raise PrepareError(
            f"Application class {class_name} appears in multiple dex directories: {locations}"
        )
    return matches[0]


def _first_instruction_index(
    lines: list[str], start: int, method_end: int
) -> int:
    """March past method metadata and return the first bytecode line index."""
    index = start
    while index < method_end:
        stripped = lines[index].strip()
        if stripped.startswith(".annotation"):
            index += 1
            while index < method_end and lines[index].strip() != ".end annotation":
                index += 1
            if index < method_end:
                index += 1
            continue
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        if stripped.startswith((".prologue", ".line ", ".local ", ".end local", ".param", ".end param", ".restart")):
            index += 1
            continue
        break
    return index


def patch_application_smali(
    smali_path: Path,
    gadget_name: str,
    bootstrap_descriptor: str | None = None,
) -> dict[str, Any]:
    source = smali_path.read_text(encoding="utf-8")
    if PATCH_MARKER in source:
        raise PrepareError(
            f"{smali_path} is already instrumented ({PATCH_MARKER} present). "
            "Use a clean Roblox APK so the build is deterministic."
        )

    lines = source.splitlines()
    clinit_header_re = re.compile(
        r"^\s*\.method\b.*\bstatic\s+constructor\s+<clinit>\(\)V\s*$"
    )
    header_indices = [
        index for index, line in enumerate(lines) if clinit_header_re.match(line)
    ]
    if len(header_indices) > 1:
        raise PrepareError(
            f"{smali_path} contains multiple <clinit> declarations; refusing to guess"
        )

    injection: list[str] = []
    if bootstrap_descriptor:
        injection.append(
            f"    invoke-static {{}}, {bootstrap_descriptor}->prepareOverlay()V"
        )
    injection.extend(
        [
            f"    # {PATCH_MARKER}",
            f'    const-string v0, "{gadget_name}"',
            "    invoke-static {v0}, Ljava/lang/System;->loadLibrary(Ljava/lang/String;)V",
        ]
    )
    clinit_created = False

    if header_indices:
        method_start = header_indices[0]
        method_end = None
        for index in range(method_start + 1, len(lines)):
            if lines[index].strip() == ".end method":
                method_end = index
                break
        if method_end is None:
            raise PrepareError(f"Unterminated <clinit> in {smali_path}")

        register_line_index = None
        register_re = re.compile(r"^(\s*)\.(locals|registers)\s+(\d+)\s*$")
        for index in range(method_start + 1, method_end):
            match = register_re.match(lines[index])
            if match:
                register_line_index = index
                indent, directive, count_text = match.groups()
                if int(count_text) < 1:
                    # <clinit> is static with zero parameters, so v0 is a valid
                    # scratch local after reserving one register.
                    lines[index] = f"{indent}.{directive} 1"
                break
        if register_line_index is None:
            raise PrepareError(
                f"<clinit> in {smali_path} has no .locals or .registers directive"
            )

        insert_index = _first_instruction_index(
            lines, register_line_index + 1, method_end
        )
        if insert_index >= method_end:
            # A syntactically valid <clinit> normally has at least return-void,
            # but handle an empty body defensively rather than creating invalid
            # smali with no terminator.
            lines[method_end:method_end] = injection + ["    return-void"]
        else:
            lines[insert_index:insert_index] = injection
    else:
        # Prefer inserting a newly-created static constructor before the first
        # existing method; fall back to the end of the class when no methods
        # exist yet.
        first_method = None
        for index, line in enumerate(lines):
            if re.match(r"^\s*\.method\b", line):
                first_method = index
                break
        new_method = [
            ".method static constructor <clinit>()V",
            "    .locals 1",
            *injection,
            "    return-void",
            ".end method",
            "",
        ]
        insert_index = first_method if first_method is not None else len(lines)
        if insert_index == len(lines) and lines and lines[-1].strip():
            new_method = [""] + new_method
        lines[insert_index:insert_index] = new_method
        clinit_created = True

    patched = "\n".join(lines) + "\n"
    if PATCH_MARKER not in patched:
        raise PrepareError(f"Internal error: injection marker missing from {smali_path}")
    if "Ljava/lang/System;->loadLibrary(Ljava/lang/String;)V" not in patched:
        raise PrepareError(f"Internal error: loadLibrary call missing from {smali_path}")
    if f'const-string v0, "{gadget_name}"' not in patched:
        raise PrepareError(
            f"Internal error: gadget name {gadget_name!r} missing from {smali_path}"
        )
    if bootstrap_descriptor and (
        f"{bootstrap_descriptor}->prepareOverlay()V" not in patched
    ):
        raise PrepareError(
            f"Internal error: overlay bootstrap call missing from {smali_path}"
        )

    smali_path.write_text(patched, encoding="utf-8")
    return {
        "path": str(smali_path),
        "clinit_created": clinit_created,
    }


def ensure_do_not_compress_so(apktool_yml_path: Path) -> bool:
    """Ensure apktool.yml lists 'so' in doNotCompress.

    Stored .so entries are required for zipalign -P 16 to place each native
    library at a 16 KiB file offset. With extractNativeLibs=true the platform
    still extracts them, but the stronger alignment check remains meaningful.
    """
    if not apktool_yml_path.is_file():
        raise PrepareError(
            f"Missing apktool.yml at {apktool_yml_path}; cannot force stored .so entries"
        )

    lines = apktool_yml_path.read_text(encoding="utf-8").splitlines()
    header_index = None
    for index, line in enumerate(lines):
        if re.match(r"^doNotCompress:\s*$", line):
            header_index = index
            break
        inline = re.match(r"^doNotCompress:\s*(\[.*\]|\S.*)$", line)
        if inline:
            raw = inline.group(1).strip()
            if raw.lower() in {"null", "~"}:
                values = []
            elif raw.startswith("[") and raw.endswith("]"):
                values = [
                    item.strip().strip("'\"")
                    for item in raw[1:-1].split(",")
                    if item.strip()
                ]
            else:
                values = [item.strip().strip("'\"") for item in raw.split(",") if item.strip()]
            if "so" in values:
                return False
            replacement = ["doNotCompress:"] + [f"- {item}" for item in [*values, "so"]]
            lines[index : index + 1] = replacement
            apktool_yml_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return True

    if header_index is not None:
        index = header_index + 1
        existing_items: list[str] = []
        while index < len(lines):
            stripped = lines[index].strip()
            if not stripped.startswith("-"):
                break
            existing_items.append(stripped[1:].strip().strip("'\""))
            index += 1
        if "so" in existing_items:
            return False
        indent_match = re.match(r"^(\s*)", lines[header_index])
        indent = indent_match.group(1) if indent_match else ""
        lines.insert(header_index + 1, f"{indent}- so")
        apktool_yml_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return True

    # No doNotCompress section exists yet.
    if lines and lines[-1].strip():
        lines.append("")
    lines.extend(["doNotCompress:", "- so"])
    apktool_yml_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def render_overlay(
    overlay_path: Path,
    payload_path: Path,
    output_path: Path,
    diagnostic: bool = False,
    in_app_overlay: bool = False,
) -> tuple[int, int, str]:
    overlay_text = overlay_path.read_text(encoding="utf-8")
    payload_text = payload_path.read_text(encoding="utf-8")
    if OVERLAY_PLACEHOLDER not in overlay_text:
        raise PrepareError(
            f"overlay template {overlay_path} does not contain {OVERLAY_PLACEHOLDER!r}"
        )

    # JSON string encoding preserves newlines and quotes inside the JS string
    # literal. Escape JS line separators for older QJS versions.
    encoded_payload = json.dumps(payload_text, ensure_ascii=False)
    encoded_payload = encoded_payload.replace("\u2028", "\\u2028").replace(
        "\u2029", "\\u2029"
    )
    placeholder_index = overlay_text.find(OVERLAY_PLACEHOLDER)
    if placeholder_index < 0:
        raise PrepareError("overlay.js placeholder index was not found")
    rendered = (
        overlay_text[:placeholder_index]
        + encoded_payload
        + overlay_text[placeholder_index + len(OVERLAY_PLACEHOLDER) :]
    )
    if (
        rendered[placeholder_index : placeholder_index + len(encoded_payload)]
        != encoded_payload
    ):
        raise PrepareError("Failed to embed payload_example.js into overlay.js")

    switch_values = [
        (
            DIAGNOSTIC_PLACEHOLDER,
            json.dumps("true" if diagnostic else "false"),
            "diagnostic mode",
        ),
        (
            FORCE_IN_APP_PLACEHOLDER,
            json.dumps("true" if in_app_overlay else "false"),
            "in-app overlay mode",
        ),
    ]
    for placeholder, replacement, label in switch_values:
        switch_index = rendered.find(placeholder)
        if switch_index < 0:
            raise PrepareError(
                f"overlay template {overlay_path} does not contain {placeholder!r} "
                f"for {label}"
            )
        rendered = (
            rendered[:switch_index]
            + replacement
            + rendered[switch_index + len(placeholder) :]
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(rendered, encoding="utf-8")
    return (
        len(rendered.encode("utf-8")),
        len(payload_text.encode("utf-8")),
        rendered,
    )


def render_gadget_config(
    config_path: Path,
    output_path: Path,
    gadget_name: str,
    absolute_overlay: bool = False,
) -> dict[str, Any]:
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PrepareError(f"Could not parse Gadget config {config_path}: {exc}") from exc
    if not isinstance(config, dict):
        raise PrepareError("Gadget config root must be a JSON object")

    runtime = config.get("runtime")
    if runtime is None:
        config["runtime"] = "qjs"
    elif isinstance(runtime, str):
        if runtime != "qjs":
            raise PrepareError(
                f"Gadget config runtime must be 'qjs', found {runtime!r}"
            )
    elif isinstance(runtime, dict):
        runtime_type = runtime.get("type")
        if runtime_type != "qjs":
            raise PrepareError(
                f"Gadget config runtime.type must be 'qjs', found {runtime_type!r}"
            )
        # Frida 17 Config.runtime is a ScriptRuntime enum serialized as a
        # string nick. Normalize the legacy object form to "qjs".
        config["runtime"] = "qjs"
        log("Normalized legacy runtime object to Frida 17 enum string 'qjs'")
    else:
        raise PrepareError("Gadget config 'runtime' must be 'qjs'")

    # Frida 17.31.1 Gadget Config defines only interaction, teardown, runtime,
    # and code_signing. The Android Java bridge is provided by the runtime when
    # Java.perform is used; there is no java/log config object.
    if "java" in config:
        java_config = config.pop("java")
        if isinstance(java_config, dict) and java_config.get("enabled") is False:
            raise PrepareError(
                "Frida 17 Android Gadget has no java.enabled switch; Java is "
                "provided automatically by the runtime"
            )
        log("Removed legacy 'java' key unsupported by Frida 17 Gadget config")
    if "log" in config:
        config.pop("log")
        log("Removed legacy 'log' key unsupported by Frida 17 Gadget config")

    interaction = config.get("interaction")
    if not isinstance(interaction, dict):
        raise PrepareError("Gadget config must contain an 'interaction' object")
    interaction_type = interaction.get("type")
    if interaction_type == "script":
        interaction["path"] = (
            ABSOLUTE_OVERLAY_PATH
            if absolute_overlay
            else f"lib{gadget_name}.overlay.so"
        )
        interaction["on_change"] = "reload"
    elif interaction_type == "listen":
        address = interaction.get("address")
        port = interaction.get("port")
        if address not in {"127.0.0.1", "localhost", "::1"}:
            raise PrepareError(
                "Listen-mode Gadget must bind to loopback (127.0.0.1/localhost/::1), "
                f"found {address!r}"
            )
        if port == 27042:
            raise PrepareError(
                "Listen-mode Gadget is configured for the default 27042 port; "
                "choose a different local port (the shipped variant uses 27183)."
            )
    else:
        raise PrepareError(
            f"Unsupported Gadget interaction.type {interaction_type!r}; expected script or listen"
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return config


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Patch decoded Roblox smali/manifest and render Gadget assets."
    )
    parser.add_argument("--decoded-dir", required=True)
    parser.add_argument("--gadget-name", required=True)
    parser.add_argument("--config", required=True)
    parser.add_argument("--overlay", required=True)
    parser.add_argument("--payload", required=True)
    parser.add_argument("--overlay-out", required=True)
    parser.add_argument("--config-out", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument("--merged-splits", action="store_true")
    parser.add_argument("--debuggable", action="store_true")
    parser.add_argument("--diagnostic", action="store_true")
    parser.add_argument("--in-app-overlay", action="store_true")
    parser.add_argument("--absolute-overlay", action="store_true")
    args = parser.parse_args()

    try:
        if not GADGET_NAME_RE.fullmatch(args.gadget_name):
            raise PrepareError(
                f"Invalid gadget library name {args.gadget_name!r}; use letters, digits, "
                "hyphens, underscores, or dots starting with a letter"
            )

        decoded_dir = Path(args.decoded_dir)
        manifest_info = patch_manifest(
            decoded_dir,
            args.gadget_name,
            args.debuggable,
            args.merged_splits,
            args.diagnostic,
        )
        application_class = manifest_info["application_class"]

        overlay_bytes, payload_bytes, rendered_overlay_text = render_overlay(
            Path(args.overlay),
            Path(args.payload),
            Path(args.overlay_out),
            args.diagnostic,
            args.in_app_overlay,
        )
        rendered_config = render_gadget_config(
            Path(args.config),
            Path(args.config_out),
            args.gadget_name,
            args.absolute_overlay,
        )
        config_type = rendered_config["interaction"]["type"]
        use_absolute_overlay = args.absolute_overlay and config_type == "script"
        bootstrap_descriptor = BOOTSTRAP_DESCRIPTOR if use_absolute_overlay else None
        bootstrap_smali: Path | None = None

        if manifest_info["create_wrapper"]:
            smali_dirs = smali_directories(decoded_dir)
            if not smali_dirs:
                raise PrepareError(
                    "Decoded APK has no smali directory; cannot synthesize an Application class"
                )
            if use_absolute_overlay:
                bootstrap_smali = create_overlay_writer_class(
                    smali_dirs[0], rendered_overlay_text
                )
            smali_path, dex_dir = create_wrapper_application(
                decoded_dir,
                application_class,
                args.gadget_name,
                bootstrap_descriptor,
            )
            smali_patch = {"path": str(smali_path), "clinit_created": True}
            application_class_created = True
        else:
            smali_dir, smali_path = find_application_smali(decoded_dir, application_class)
            dex_dir = smali_dir.name
            if use_absolute_overlay:
                bootstrap_smali = create_overlay_writer_class(
                    smali_dir, rendered_overlay_text
                )
            smali_patch = patch_application_smali(
                smali_path, args.gadget_name, bootstrap_descriptor
            )
            application_class_created = False

        do_not_compress_added = ensure_do_not_compress_so(decoded_dir / "apktool.yml")

        report = {
            "ok": True,
            "package": manifest_info["package"],
            "application_class": application_class,
            "application_descriptor": descriptor_for_class(application_class),
            "application_smali": smali_patch["path"],
            "dex_dir": dex_dir,
            "clinit_created": smali_patch["clinit_created"],
            "application_class_created": application_class_created,
            "gadget_name": args.gadget_name,
            "config_interaction_type": rendered_config["interaction"]["type"],
            "config_interaction": rendered_config["interaction"],
            "overlay_mode": (
                "absolute_internal" if use_absolute_overlay else "relative_bundled"
            ),
            "overlay_path": rendered_config["interaction"].get("path"),
            "diagnostic": args.diagnostic,
            "force_in_app": args.in_app_overlay,
            "bootstrap_class": BOOTSTRAP_CLASS if use_absolute_overlay else None,
            "bootstrap_smali": (
                str(bootstrap_smali) if bootstrap_smali is not None else None
            ),
            "permissions": manifest_info["permissions"],
            "extract_native_libs": manifest_info["extract_native_libs"],
            "debuggable": manifest_info["debuggable"],
            "application_label": manifest_info["application_label"],
            "merged_splits": args.merged_splits,
            "do_not_compress_so_added": do_not_compress_added,
            "overlay_bytes": overlay_bytes,
            "payload_bytes": payload_bytes,
        }

        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        log(
            f"Patched {application_class} in {dex_dir}; "
            f"clinit_created={smali_patch['clinit_created']}; "
            f"interaction={rendered_config['interaction']['type']}"
        )
        return 0
    except (PrepareError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

