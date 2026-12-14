#!/usr/bin/env python3
"""Stage and classify a Roblox APK or APKM bundle without modifying it.

The target release is an APKMirror .apkm archive containing a base APK and
split APKs (ABI, density, language, and so on). This helper:

  * recognizes a standalone APK (a ZIP with AndroidManifest.xml);
  * safely extracts only nested .apk members from an APKM/XAPK archive;
  * identifies base.apk plus split_*.apk files;
  * refuses to continue when a split set has no unambiguous base APK;
  * copies the split set into a clean directory containing only APK files so
    APKEditor can merge it deterministically.

The script never downloads anything and never writes outside --work-dir.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any


class InputError(RuntimeError):
    """Raised when the supplied APK/APKM cannot be safely staged."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_valid_apk(path: Path) -> bool:
    """Return True if path is a standalone APK (manifest + at least one dex)."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
    except (OSError, zipfile.BadZipFile):
        return False
    return "AndroidManifest.xml" in names and has_dex(names)


def has_dex(names: set[str]) -> bool:
    return any(re.fullmatch(r"classes\d*\.dex", name) for name in names)


def validate_apk(path: Path, require_dex: bool = False) -> None:
    if not path.is_file():
        raise InputError(f"APK does not exist or is not a regular file: {path}")
    if path.stat().st_size == 0:
        raise InputError(f"APK is empty: {path}")
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
    except zipfile.BadZipFile as exc:
        raise InputError(f"Not a valid APK/ZIP archive: {path}") from exc
    if "AndroidManifest.xml" not in names:
        raise InputError(f"APK has no AndroidManifest.xml: {path}")
    if require_dex and not has_dex(names):
        raise InputError(
            f"APK has no classes*.dex and looks like a split config APK, not a "
            f"standalone APK: {path}"
        )


def extract_nested_apks(bundle_path: Path, destination: Path) -> list[Path]:
    """Extract only nested .apk entries into destination, flat and safely."""
    destination.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    seen_names: set[str] = set()

    try:
        with zipfile.ZipFile(bundle_path) as archive:
            infos = archive.infolist()
            names = {info.filename for info in infos}
            if "AndroidManifest.xml" in names:
                if has_dex(names):
                    raise InputError(
                        f"{bundle_path} is a standalone APK, not an APKM bundle"
                    )
                raise InputError(
                    f"{bundle_path} looks like an individual split APK (manifest "
                    "present, no classes*.dex). Pass the original .apkm bundle so "
                    "APKEditor can merge base + all split configs."
                )
            apk_infos = [
                info
                for info in infos
                if not info.is_dir() and info.filename.lower().endswith(".apk")
            ]
            if not apk_infos:
                raise InputError(
                    f"{bundle_path} contains no nested .apk members; pass a valid "
                    ".apkm bundle or a standalone .apk"
                )

            for info in apk_infos:
                # Path.member basename removes any archive directory prefix and
                # prevents traversal such as ../../base.apk from escaping.
                normalized = info.filename.replace("\\", "/")
                basename = Path(normalized).name
                if not basename or basename in {".", ".."}:
                    raise InputError(f"Invalid nested APK name: {info.filename!r}")
                if basename in seen_names:
                    raise InputError(
                        f"Bundle contains duplicate APK basenames: {basename!r}"
                    )
                seen_names.add(basename)

                target = destination / basename
                with archive.open(info) as source, target.open("wb") as sink:
                    shutil.copyfileobj(source, sink)
                # Split config APKs (ABI, density, language) legitimately have a
                # manifest but no classes*.dex. Only require the manifest here;
                # base.apk's dex requirement is enforced during classification.
                validate_apk(target, require_dex=False)
                extracted.append(target)
    except zipfile.BadZipFile as exc:
        raise InputError(
            f"Input is not a valid APK or APKM ZIP archive: {bundle_path}"
        ) from exc

    return extracted


def collect_from_directory(directory: Path, work_dir: Path) -> tuple[list[Path], Path | None]:
    """Collect APKs directly inside a directory, or one bundle inside it."""
    direct_apks = sorted(
        path
        for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() == ".apk"
    )
    if direct_apks:
        for apk in direct_apks:
            validate_apk(apk, require_dex=False)
        return direct_apks, None

    bundles = sorted(
        path
        for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() in {".apkm", ".xapk"}
    )
    if len(bundles) == 1:
        split_dir = work_dir / "splits"
        extracted = extract_nested_apks(bundles[0], split_dir)
        return extracted, split_dir
    if len(bundles) > 1:
        raise InputError(
            f"Directory contains multiple APKM/XAPK bundles: {directory}; pass one file"
        )
    raise InputError(
        f"Directory contains neither .apk files nor an .apkm bundle: {directory}"
    )


def classify_apks(apks: list[Path], clean_split_dir: Path) -> tuple[str, Path | None, Path | None, list[Path]]:
    """Classify APK files as a single APK or as base + splits."""
    if len(apks) == 1:
        validate_apk(apks[0], require_dex=True)
        # Return order is (mode, base_apk, single_apk, splits).
        return "single", None, apks[0], []

    bases = [apk for apk in apks if apk.name.lower() == "base.apk"]
    if not bases:
        bases = [
            apk
            for apk in apks
            if not apk.name.lower().startswith(("split_", "config."))
        ]
    if len(bases) != 1:
        names = ", ".join(apk.name for apk in apks)
        raise InputError(
            "Could not identify exactly one base APK in the split set "
            f"({names}). Merge the splits with APKEditor first or pass a "
            "standalone/merged APK."
        )

    base = bases[0]
    validate_apk(base, require_dex=True)
    splits = [apk for apk in apks if apk != base]
    unexpected = [
        apk.name
        for apk in splits
        if not apk.name.lower().startswith(("split_", "config."))
    ]
    if unexpected:
        raise InputError(
            "Unexpected non-split APK members alongside base.apk: "
            + ", ".join(unexpected)
            + ". Provide a clean APKM bundle or a merged APK."
        )

    # Build a clean directory containing only APKs. APKEditor's directory mode
    # is sensitive to unrelated metadata such as info.json.
    clean_split_dir.mkdir(parents=True, exist_ok=True)
    staged: list[Path] = []
    for apk in [base, *splits]:
        destination = clean_split_dir / apk.name
        if apk.resolve() != destination.resolve():
            shutil.copy2(apk, destination)
        staged.append(destination)

    staged_base = clean_split_dir / base.name
    staged_splits = sorted(
        path for path in staged if path.name != base.name
    )
    return "split", staged_base, None, staged_splits


def stage_input(input_path: Path, work_dir: Path) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    input_path = input_path.expanduser().resolve()
    if not input_path.exists():
        raise InputError(f"Input does not exist: {input_path}")

    source_sha256: str | None = None
    bundle_split_dir: Path | None = None

    if input_path.is_dir():
        apks, bundle_split_dir = collect_from_directory(input_path, work_dir)
    else:
        if input_path.stat().st_size == 0:
            raise InputError(f"Input file is empty: {input_path}")
        source_sha256 = sha256_file(input_path)
        if is_valid_apk(input_path):
            apks = [input_path]
        else:
            bundle_split_dir = work_dir / "splits"
            apks = extract_nested_apks(input_path, bundle_split_dir)

    if not apks:
        raise InputError(f"No APK files found in {input_path}")

    # For an already-extracted bundle, reuse its clean split directory; for any
    # other multi-APK input, stage into work_dir/splits.
    clean_dir = bundle_split_dir if bundle_split_dir is not None and all(
        apk.parent == bundle_split_dir for apk in apks
    ) else work_dir / "splits"

    mode, base_apk, single_apk, splits = classify_apks(apks, clean_dir)

    all_apk_rows = []
    apks_for_report = (
        [single_apk]
        if single_apk is not None
        else [*([base_apk] if base_apk else []), *splits]
    )
    for apk in sorted(apks_for_report, key=lambda p: p.name):
        all_apk_rows.append(
            {
                "name": apk.name,
                "path": str(apk),
                "sha256": sha256_file(apk),
                "size": apk.stat().st_size,
            }
        )

    result: dict[str, Any] = {
        "mode": mode,
        "source": str(input_path),
        "source_sha256": source_sha256,
        "single_apk": str(single_apk) if single_apk is not None else None,
        "base_apk": str(base_apk) if base_apk is not None else None,
        "splits": [str(path) for path in splits],
        "splits_dir": str(clean_dir) if mode == "split" else None,
        "apks": all_apk_rows,
    }
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Inspect and stage a Roblox APK or APKM bundle."
    )
    parser.add_argument("--input", required=True, help="APK, APKM, or directory")
    parser.add_argument(
        "--work-dir",
        required=True,
        help="Scratch directory inside which split staging is created",
    )
    parser.add_argument(
        "--output-json",
        help="Write the inspection result here instead of printing to stdout",
    )
    args = parser.parse_args()

    try:
        result = stage_input(Path(args.input), Path(args.work_dir))
    except (InputError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    payload = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output_json:
        output_path = Path(args.output_json)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(payload, encoding="utf-8")
    else:
        sys.stdout.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

