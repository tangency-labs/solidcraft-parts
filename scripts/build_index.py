#!/usr/bin/env python3
"""Build index.json from the manifests in libraries/.

    python3 scripts/build_index.py [--out DIR] [--include-examples] [--resolved FILE]

The index is what SolidCraft and workshop.solidcraft.io read. Its layout is described in
docs/index-format.md. Example entries are left out unless --include-examples is given.
The output is the same for the same commit: entries are sorted by id and the time stamp is the
commit's.

A manifest that tracks the latest release is listed with the release the resolver last pinned
(--resolved: releases.json from the `resolved` branch), so every entry clients read is pinned
to a tag, an asset and its SHA-256. Until the resolver has pinned one, the manifest's own fallback
pin is listed; a tracking library with neither is left out.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX_VERSION = 1
REPO = "tangency-labs/solidcraft-parts"
# Manifest fields copied into each index entry, in this order.
FIELDS = ["id", "name", "publisher", "repo", "release", "format", "format_version", "min_solidcraft",
          "license", "description", "tags", "homepage", "tier"]


def git(*args: str) -> str:
    env = {**os.environ, "TZ": "UTC"}
    try:
        return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return ""


def entry(rel: str, data: dict, pin: dict | None = None) -> dict:
    tracking = data["release"].get("track") == "latest"
    if tracking:
        data = {**data, "release": {k: v for k, v in pin.items() if k in ("tag", "asset", "sha256", "commit", "size", "artwork")}}
    out = {k: data[k] for k in FIELDS if k in data}
    art = out.get("release", {}).get("artwork")
    if "release" in out:
        out["release"] = {k: v for k, v in out["release"].items() if k != "artwork"}
    out.setdefault("tags", [])
    out.setdefault("homepage", f"https://github.com/{data['repo']}")
    rel_ = data["release"]
    out["download_url"] = f"https://github.com/{data['repo']}/releases/download/{rel_['tag']}/{rel_['asset']}"
    out["manifest"] = rel
    if art:
        out["artwork"] = {"url": f"https://github.com/{data['repo']}/releases/download/{rel_['tag']}/{art['asset']}",
                          **{k: art[k] for k in ("sha256", "size", "width", "height") if k in art}}
    if tracking:
        out["release_track"] = "latest"
    if data.get("example"):
        out["example"] = True
    return out


def build(include_examples: bool, resolved: dict) -> dict:
    libraries = []
    for path in sorted((ROOT / "libraries").glob("*/*.json")):
        rel = path.relative_to(ROOT).as_posix()
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("example") and not include_examples:
            continue
        pin = resolved.get("libraries", {}).get(data.get("id"))
        if data["release"].get("track") == "latest" and not pin:
            pin = {k: data["release"][k] for k in ("tag", "asset", "sha256", "commit", "size") if k in data["release"]}
            if not all(k in pin for k in ("tag", "asset", "sha256")):
                print(f"{rel}: tracks the latest release; left out until the resolver pins one")
                continue
            print(f"{rel}: not resolved yet; listing its fallback pin {pin['tag']}")
        libraries.append(entry(rel, data, pin))
    libraries.sort(key=lambda e: e["id"])
    return {
        "index_version": INDEX_VERSION,
        "generated_at": git("log", "-1", "--date=format-local:%Y-%m-%dT%H:%M:%SZ", "--format=%cd") or None,
        "source": {"repo": REPO, "commit": git("rev-parse", "HEAD") or None,
                   **({"resolved": resolved["commit"]} if resolved.get("commit") else {})},
        "libraries": libraries,
    }


def write(path: Path, doc: dict) -> None:
    raw = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    path.write_bytes(raw)
    (path.parent / (path.name + ".sha256")).write_text(f"{hashlib.sha256(raw).hexdigest()}  {path.name}\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="site", help="output folder (default: site)")
    ap.add_argument("--include-examples", action="store_true", help="also write index-with-examples.json")
    ap.add_argument("--resolved", default=None, help="releases.json from the resolved branch (tracking libraries' pins)")
    ap.add_argument("--resolved-commit", default=None, help="the resolved branch's commit, recorded in source")
    args = ap.parse_args()
    resolved = json.loads(Path(args.resolved).read_text(encoding="utf-8")) if args.resolved and Path(args.resolved).exists() \
        and Path(args.resolved).read_text(encoding="utf-8").strip() else {}
    if args.resolved_commit:
        resolved["commit"] = args.resolved_commit
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    doc = build(False, resolved)
    write(out / "index.json", doc)
    print(f"index.json: {len(doc['libraries'])} libraries")
    if args.include_examples:
        ex = build(True, resolved)
        write(out / "index-with-examples.json", ex)
        print(f"index-with-examples.json: {len(ex['libraries'])} libraries")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
