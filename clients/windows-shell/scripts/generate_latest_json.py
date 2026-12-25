#!/usr/bin/env python3
"""Generate a LocalGravity-compatible `latest.json` manifest for GitHub Releases."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def main() -> int:
    p = argparse.ArgumentParser(description="Build latest.json release manifest with SHA-256 checksums")
    p.add_argument("--version", required=True, help="Release tag or semver (e.g. v0.3.0)")
    p.add_argument("--repo", required=True, help="GitHub owner/repo (e.g. williamcboehmjr/freefall)")
    p.add_argument("--notes", default="", help="Release notes text")
    p.add_argument("--windows-zip", default="", help="Path to Freefall_<ver>_windows_x64.zip")
    p.add_argument("--macos-dmg", default="", help="Path to Freefall_<ver>_macos_arm64.dmg")
    p.add_argument("--out", default="latest.json", help="Output manifest path")
    args = p.parse_args()

    tag = args.version if args.version.startswith("v") else f"v{args.version}"
    base = f"https://github.com/{args.repo.strip('/')}/releases/download/{tag}"
    platforms: dict[str, dict[str, str]] = {}

    if args.windows_zip:
        wp = Path(args.windows_zip)
        if wp.is_file():
            platforms["windows-x86_64"] = {
                "url": f"{base}/{wp.name}",
                "sha256": sha256_file(wp),
            }
    if args.macos_dmg:
        mp = Path(args.macos_dmg)
        if mp.is_file():
            platforms["darwin-aarch64"] = {
                "url": f"{base}/{mp.name}",
                "sha256": sha256_file(mp),
            }

    manifest = {
        "version": tag,
        "notes": args.notes.strip() or f"Freefall Desktop Shell {tag}",
        "pub_date": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "platforms": platforms,
    }
    out = Path(args.out)
    out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {out} ({len(platforms)} platform(s))")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
