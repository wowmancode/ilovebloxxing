#!/usr/bin/env python3
"""Resolve and download one asset from a GitHub release inside CI.

Examples:

  # Latest Frida 17.x release containing the arm64 Gadget archive
  get_release_asset.py --repo frida/frida --version latest-major:17 \
      --asset '^frida-gadget-\\d+\\.\\d+\\.\\d+-android-arm64\\.so\\.xz$' \
      --output /tmp/frida-arm64.so.xz --print-version

  # Exact Apktool version, accepting v/V/no-prefix release tags
  get_release_asset.py --repo iBotPeaches/Apktool --version 2.11.1 \
      --asset '^apktool_.*\\.jar$' --output /tmp/apktool.jar

The download is written atomically to a .part file and renamed only after it
completes. This helper is used by .github/workflows/build-apk.yml so the build
runs entirely on GitHub-hosted runners and never downloads to a developer host.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


API_BASE = "https://api.github.com"
USER_AGENT = "bloxxy-apk-pipeline/1.0"


class FetchError(RuntimeError):
    """Raised when a release or asset cannot be resolved or downloaded."""


def log(message: str) -> None:
    print(f"[fetch] {message}", file=sys.stderr)


def github_json(url: str, token: str | None) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise FetchError(
            f"GitHub API returned HTTP {exc.code} for {url}: {body[:500]}"
        ) from exc
    except urllib.error.URLError as exc:
        raise FetchError(f"GitHub API request failed for {url}: {exc.reason}") from exc


def parse_semver(tag_name: str) -> tuple[int, int, int] | None:
    match = re.search(r"(?<!\d)(\d+)\.(\d+)\.(\d+)(?!\d)", tag_name)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def normalized_version(tag_name: str) -> str | None:
    parts = parse_semver(tag_name)
    if parts is None:
        return None
    return ".".join(str(part) for part in parts)


def is_prerelease(release: dict[str, Any]) -> bool:
    if release.get("draft") or release.get("prerelease"):
        return True
    semver = parse_semver(str(release.get("tag_name", "")))
    # GitHub may not flag a numeric release as prerelease if the author forgot;
    # still exclude obvious pre-release suffixes in the tag itself.
    tag_lower = str(release.get("tag_name", "")).lower()
    if semver is not None:
        suffix = tag_lower.split(".".join(map(str, semver)), 1)[-1]
        if re.search(r"(alpha|beta|rc|pre|dev)", suffix):
            return True
    return False


def find_matching_asset(
    release: dict[str, Any], asset_pattern: re.Pattern[str]
) -> dict[str, Any] | None:
    for asset in release.get("assets", []):
        name = str(asset.get("name", ""))
        if asset_pattern.search(name) and asset.get("browser_download_url"):
            return asset
    return None


def resolve_release(
    repo: str,
    version_spec: str,
    asset_pattern: re.Pattern[str],
    token: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if version_spec.startswith("latest-major:"):
        major_text = version_spec.split(":", 1)[1]
        if not major_text.isdigit():
            raise FetchError(
                f"Invalid latest-major spec {version_spec!r}; expected latest-major:<int>"
            )
        major = int(major_text)
        url = f"{API_BASE}/repos/{repo}/releases?per_page=100"
        releases = github_json(url, token)
        candidates = []
        for release in releases:
            if is_prerelease(release):
                continue
            semver = parse_semver(str(release.get("tag_name", "")))
            if semver is None or semver[0] != major:
                continue
            if find_matching_asset(release, asset_pattern) is None:
                continue
            candidates.append((semver, release))
        if not candidates:
            raise FetchError(
                f"No non-prerelease {repo} release with major {major} and an asset "
                f"matching {asset_pattern.pattern!r}"
            )
        candidates.sort(key=lambda item: item[0], reverse=True)
        release = candidates[0][1]
        asset = find_matching_asset(release, asset_pattern)
        assert asset is not None
        return release, asset

    if version_spec == "latest":
        url = f"{API_BASE}/repos/{repo}/releases?per_page=100"
        releases = github_json(url, token)
        for release in releases:
            if is_prerelease(release):
                continue
            asset = find_matching_asset(release, asset_pattern)
            if asset is not None:
                return release, asset
        raise FetchError(
            f"No non-prerelease {repo} release has an asset matching {asset_pattern.pattern!r}"
        )

    # Exact version: try the common tag spellings first, then scan the release
    # list by normalized semver. This handles v2.11.1, V1.4.6, and 17.2.17 tags.
    candidates = [version_spec]
    if not version_spec.startswith(("v", "V")):
        candidates.extend([f"v{version_spec}", f"V{version_spec}"])
    for tag in candidates:
        try:
            release = github_json(
                f"{API_BASE}/repos/{repo}/releases/tags/{urllib.parse.quote(tag, safe='')}",
                token,
            )
        except FetchError:
            continue
        asset = find_matching_asset(release, asset_pattern)
        if asset is not None:
            return release, asset

    releases = github_json(f"{API_BASE}/repos/{repo}/releases?per_page=100", token)
    normalized_target = normalized_version(version_spec)
    for release in releases:
        if is_prerelease(release):
            continue
        if normalized_version(str(release.get("tag_name", ""))) != normalized_target:
            continue
        asset = find_matching_asset(release, asset_pattern)
        if asset is not None:
            return release, asset

    raise FetchError(
        f"No {repo} release matching version {version_spec!r} has an asset "
        f"matching {asset_pattern.pattern!r}"
    )


def download_public_asset(url: str, output_path: Path) -> None:
    """Download a public GitHub release asset with redirect support."""
    # Tool releases (Frida, Apktool, APKEditor) are public. Omitting the API
    # token on the cross-host redirect avoids an AWS signed-URL signature clash.
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/octet-stream",
            "User-Agent": USER_AGENT,
        },
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = output_path.with_name(output_path.name + ".part")
    try:
        with urllib.request.urlopen(request, timeout=180) as response, part_path.open(
            "wb"
        ) as sink:
            total = 0
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                sink.write(chunk)
                total += len(chunk)
        if part_path.stat().st_size == 0:
            raise FetchError(f"Downloaded asset is empty: {url}")
        os.replace(part_path, output_path)
    except Exception:
        try:
            part_path.unlink()
        except FileNotFoundError:
            pass
        raise


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download a release asset from GitHub for CI builds."
    )
    parser.add_argument("--repo", required=True, help="OWNER/REPO")
    parser.add_argument(
        "--version",
        required=True,
        help="Exact version, 'latest', or 'latest-major:<N>'",
    )
    parser.add_argument(
        "--asset",
        required=True,
        help="Python regular expression matched against release asset names",
    )
    parser.add_argument("--output", required=True, help="Destination file")
    parser.add_argument(
        "--token",
        default=os.environ.get("GITHUB_TOKEN", ""),
        help="GitHub API token (defaults to GITHUB_TOKEN)",
    )
    parser.add_argument(
        "--print-version",
        action="store_true",
        help="Print the resolved normalized version to stdout",
    )
    args = parser.parse_args()

    try:
        asset_pattern = re.compile(args.asset)
    except re.error as exc:
        print(f"error: invalid --asset regex: {exc}", file=sys.stderr)
        return 2

    try:
        release, asset = resolve_release(
            args.repo,
            args.version,
            asset_pattern,
            args.token or None,
        )
        tag_name = str(release.get("tag_name", ""))
        resolved_version = normalized_version(tag_name) or tag_name
        log(
            f"{args.repo} {args.version} -> {tag_name} "
            f"(asset {asset['name']})"
        )
        download_public_asset(str(asset["browser_download_url"]), Path(args.output))
        log(f"Saved {args.output} ({Path(args.output).stat().st_size} bytes)")
    except (FetchError, urllib.error.URLError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.print_version:
        print(resolved_version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

