#!/usr/bin/env python3
"""Checks for the SolidCraft parts index.

    python3 scripts/check.py manifests [--network] [PATH ...]   # check manifests (default: all)
    python3 scripts/check.py pr --base SHA --head SHA --author LOGIN [--network]
    python3 scripts/check.py resolve --resolved FILE [--failures FILE]   # pin tracking libraries

`manifests` checks each manifest on its own and the index as a whole: the schema, the path,
the id, unique ids, the licence. With --network it also looks up the repository, the release
and its asset on GitHub, downloads the asset and checks its SHA-256 and its file list.

`pr` checks a pull request: which files it may change, the tier and example rules, then the
`manifests` checks for every manifest it adds or changes (with --network for the release).

`resolve` pins the libraries whose manifest tracks the latest release (repositories in
.github/tracking.txt only): for each, the newest published non-pre-release release is checked
exactly as a pinned release is (repository, release, asset size, download, file list), its
SHA-256 and commit are recorded, and the pin is written to FILE (the `resolved` branch's
releases.json). A release that fails leaves the last good pin in place and is written to the
failures file. A tracking manifest may also carry a fallback pin (tag, asset, sha256), listed until
the resolver writes one. With --network, `manifests` and `pr` check a tracking library's current
pin (the resolved one, else the fallback). A latest tag that doesn't read as a version (v1.2.3) is
refused, so the index can never move back to an older release.

Nothing from a library's repository is ever run. The asset is downloaded, hashed and its zip
directory read; it is never unpacked. A card picture (release.artwork) is downloaded, hashed and
its PNG header read; it is never decoded. Needs Python 3.10+ and the `jsonschema` package.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

# The checks' own files (schema, licence list, maintainers) come from the checkout this script is
# in; the manifests come from TREE, which CI sets with --tree to the pull request's checkout, so
# a pull request can't loosen the checks it is checked by.
ROOT = Path(__file__).resolve().parent.parent
TREE = ROOT
LIBRARIES = "libraries"
SCHEMA = ROOT / "schema" / "library.schema.json"
SPDX = ROOT / "schema" / "spdx.json"
MAINTAINERS = ROOT / ".github" / "maintainers.txt"
# Repositories whose manifest may track the latest release instead of pinning one.
TRACKING = ROOT / ".github" / "tracking.txt"

# The largest asset CI downloads (GitHub's own limit for a release asset is 2 GiB).
MAX_ASSET = 2 * 1024**3
# A card picture (release.artwork): a PNG of at most 256 KiB, 64 to 1024 pixels a side.
MAX_ARTWORK = 256 * 1024
ARTWORK_PX = (64, 1024)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# File types the Parts Library panel shows.
PART_EXTS = {".sc", ".solidcraft", ".step", ".stp", ".stl", ".3mf", ".obj", ".glb", ".gltf"}
# Files that may sit beside the parts: pictures, notes, licences, glTF buffers.
SIDE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".svg", ".md", ".txt", ".pdf", ".json", ".bin", ".mtl"}
SIDE_NAMES = {"license", "licence", "copying", "notice", "readme", "authors", "changelog"}
# Programs and scripts have no place in a parts library.
BANNED_EXTS = {
    ".exe", ".dll", ".so", ".dylib", ".msi", ".app", ".bat", ".cmd", ".com", ".ps1", ".sh", ".bash",
    ".py", ".pyc", ".js", ".mjs", ".cjs", ".vbs", ".jar", ".wasm", ".scr", ".lnk", ".deb", ".rpm",
    ".appimage", ".dmg", ".pkg",
}
MANIFEST_RE = re.compile(r"^libraries/([^/]+)/([^/]+)\.json$")


class Report:
    def __init__(self) -> None:
        self.errors = 0
        self.warnings = 0
        self.lines: list[str] = []

    def _emit(self, kind: str, path: str | None, msg: str) -> None:
        where = f" file={path}" if path else ""
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::{kind}{where}::{msg}")
        else:
            print(f"{kind.upper()}: {path + ': ' if path else ''}{msg}")
        self.lines.append(f"- **{kind}** {('`' + path + '`: ') if path else ''}{msg}")

    def error(self, path: str | None, msg: str) -> None:
        self.errors += 1
        self._emit("error", path, msg)

    def warn(self, path: str | None, msg: str) -> None:
        self.warnings += 1
        self._emit("warning", path, msg)

    def ok(self, msg: str) -> None:
        print(msg)
        self.lines.append(f"- {msg}")

    def summary(self, title: str) -> None:
        out = os.environ.get("GITHUB_STEP_SUMMARY")
        if out:
            with open(out, "a", encoding="utf-8") as f:
                f.write(f"## {title}\n\n" + "\n".join(self.lines) + "\n\n")
                f.write(f"{self.errors} error(s), {self.warnings} warning(s)\n")


# ---------------------------------------------------------------- licences

def _spdx() -> dict:
    return json.loads(SPDX.read_text(encoding="utf-8"))


def check_license(expr: str, spdx: dict) -> tuple[list[str], list[str]]:
    """Errors and warnings for an SPDX licence expression (ids joined by AND, OR, WITH, brackets)."""
    licenses = {x.lower(): x for x in spdx["licenses"]}
    deprecated = {x.lower(): x for x in spdx["deprecated_licenses"]}
    exceptions = {x.lower(): x for x in spdx["exceptions"]}
    errors: list[str] = []
    warnings: list[str] = []
    tokens = re.findall(r"\(|\)|[^\s()]+", expr)
    depth = 0
    expect_id = True
    after_with = False
    for tok in tokens:
        up = tok.upper()
        if tok == "(":
            if not expect_id:
                errors.append(f"unexpected '(' in licence {expr!r}")
            depth += 1
        elif tok == ")":
            depth -= 1
            if depth < 0 or expect_id:
                errors.append(f"unbalanced ')' in licence {expr!r}")
                depth = max(depth, 0)
        elif up in ("AND", "OR", "WITH"):
            if expect_id:
                errors.append(f"'{tok}' without a licence before it in {expr!r}")
            if tok != up:
                errors.append(f"SPDX operators are upper case: write {up}, not {tok}")
            expect_id = True
            after_with = up == "WITH"
            continue
        else:
            if not expect_id:
                errors.append(f"two licences without AND/OR between them in {expr!r}")
            base = tok[:-1] if tok.endswith("+") else tok
            if after_with:
                if base.lower() not in exceptions:
                    errors.append(f"{tok!r} is not an SPDX licence exception id")
                elif exceptions[base.lower()] != base:
                    errors.append(f"write the exception as {exceptions[base.lower()]!r}, not {tok!r}")
            elif base.lower() in licenses:
                if licenses[base.lower()] != base:
                    errors.append(f"write the licence as {licenses[base.lower()]!r}, not {tok!r}")
            elif base.lower() in deprecated:
                warnings.append(f"{tok!r} is a deprecated SPDX id; use its current id")
            elif base.startswith("LicenseRef-"):
                errors.append(f"{tok!r}: use a licence from the SPDX list (https://spdx.org/licenses/)")
            else:
                errors.append(f"{tok!r} is not an SPDX licence id (see https://spdx.org/licenses/)")
            expect_id = False
        after_with = False
    if depth != 0:
        errors.append(f"unbalanced brackets in licence {expr!r}")
    if expect_id and tokens:
        errors.append(f"licence {expr!r} ends with an operator")
    if not tokens:
        errors.append("the licence is empty")
    return errors, warnings


# ---------------------------------------------------------------- manifests

def load_validator():
    try:
        import jsonschema  # noqa: PLC0415
    except ImportError:
        sys.exit("the jsonschema package is needed: pip install jsonschema")
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    cls = jsonschema.validators.validator_for(schema)
    cls.check_schema(schema)
    return cls(schema)


def all_manifests() -> list[str]:
    return sorted(p.relative_to(TREE).as_posix() for p in (TREE / LIBRARIES).glob("*/*.json"))


def read_manifest(rel: str, rep: Report) -> dict | None:
    try:
        raw = (TREE / rel).read_bytes()
    except OSError as e:
        rep.error(rel, f"can't be read: {e}")
        return None
    if raw.startswith(b"\xef\xbb\xbf"):
        rep.error(rel, "remove the byte-order mark; manifests are plain UTF-8")
        raw = raw[3:]
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        rep.error(rel, f"is not valid JSON: {e}")
        return None
    if not isinstance(data, dict):
        rep.error(rel, "must be a JSON object")
        return None
    return data


def check_manifest(rel: str, data: dict, validator, spdx: dict, rep: Report) -> bool:
    """The checks that need nothing but the manifest and its path. True when it passed."""
    before = rep.errors
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path)):
        at = "/".join(str(p) for p in err.absolute_path) or "(top level)"
        rep.error(rel, f"schema: {at}: {err.message}")
    m = MANIFEST_RE.match(rel)
    if not m:
        rep.error(rel, "manifests go at libraries/<publisher>/<library>.json")
        return False
    folder, stem = m.groups()
    if folder != folder.lower() or stem != stem.lower():
        rep.error(rel, "folder and file names are lower case")
    publisher = data.get("publisher")
    if isinstance(publisher, str) and publisher != folder:
        rep.error(rel, f"publisher is {publisher!r} but the file is in the {folder!r} folder")
    want_id = f"{folder}.{stem}"
    if isinstance(data.get("id"), str) and data["id"] != want_id:
        rep.error(rel, f"id is {data['id']!r}; for this path it must be {want_id!r}")
    repo = data.get("repo")
    if isinstance(repo, str) and "/" in repo and isinstance(publisher, str):
        owner = repo.split("/", 1)[0]
        if owner.lower() != publisher:
            rep.error(rel, f"repo {repo!r} is owned by {owner!r}, not the publisher {publisher!r}")
    if tracks(data) and isinstance(repo, str) and not may_track(repo):
        rep.error(rel, f"only repositories listed in .github/tracking.txt may track the latest release; pin a release "
                       f"(tag, asset, sha256) for {repo}")
    if tracks(data):
        given = [k for k in ("tag", "asset", "sha256") if k in data["release"]]
        if given and len(given) < 3:
            rep.error(rel, f"a fallback pin needs tag, asset and sha256 together; this one has only {', '.join(given)}")
    fb = fallback_pin(data)
    if fb and isinstance(data["release"].get("asset_glob"), str):
        import fnmatch  # noqa: PLC0415
        if not fnmatch.fnmatchcase(fb["asset"], data["release"]["asset_glob"]):
            rep.error(rel, f"the fallback pin's asset {fb['asset']!r} does not match asset_glob {data['release']['asset_glob']!r}")
    lic = data.get("license")
    if isinstance(lic, str):
        errs, warns = check_license(lic, spdx)
        for e in errs:
            rep.error(rel, f"license: {e}")
        for w in warns:
            rep.warn(rel, f"license: {w}")
    return rep.errors == before


def tracks(data: dict) -> bool:
    """True for a manifest whose release tracks the latest release instead of pinning one."""
    return isinstance(data.get("release"), dict) and data["release"].get("track") == "latest"


def trusted_trackers() -> list[str]:
    """.github/tracking.txt: one `owner/*` or `owner/repo` per line, read from the checks' own checkout."""
    if not TRACKING.exists():
        return []
    out = []
    for line in TRACKING.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip().lower()
        if line:
            out.append(line)
    return out


def may_track(repo: str) -> bool:
    repo = repo.lower()
    owner = repo.split("/", 1)[0]
    return any(t == repo or t == f"{owner}/*" for t in trusted_trackers())


def load_resolved(path: str | None) -> dict:
    """The resolved pins: {"resolved_version": 1, "libraries": {id: release}}; empty when there is no file yet."""
    if not path or not Path(path).exists() or not Path(path).read_text(encoding="utf-8").strip():
        return {"resolved_version": 1, "libraries": {}}
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    doc.setdefault("libraries", {})
    return doc


PIN_KEYS = ("tag", "asset", "sha256", "commit", "size", "artwork")


def fallback_pin(data: dict) -> dict | None:
    """A tracking manifest's own pin (tag, asset, sha256 and maybe size, commit), listed until the resolver writes one."""
    rel = data.get("release") or {}
    if not tracks(data) or not all(k in rel for k in ("tag", "asset", "sha256")):
        return None
    return {k: rel[k] for k in PIN_KEYS if k in rel}


def current_pin(data: dict, resolved: dict) -> dict | None:
    """The pin clients see for a tracking manifest: the resolver's, else the manifest's fallback pin, else None."""
    return resolved.get("libraries", {}).get(data.get("id")) or fallback_pin(data)


def pinned(data: dict, resolved: dict) -> dict | None:
    """The manifest as clients see it: a tracking manifest with its current pin in place, or None when it has none."""
    if not tracks(data):
        return data
    pin = current_pin(data, resolved)
    if not pin:
        return None
    return {**data, "release": {k: v for k, v in pin.items() if k in PIN_KEYS}}


def check_unique(manifests: dict[str, dict], rep: Report) -> None:
    seen: dict[str, str] = {}
    for rel, data in sorted(manifests.items()):
        mid = data.get("id")
        if not isinstance(mid, str):
            continue
        key = mid.lower()
        if key in seen:
            rep.error(rel, f"id {mid!r} is already used by {seen[key]}")
        else:
            seen[key] = rel


# ---------------------------------------------------------------- GitHub

def _get(url: str, token: str | None, accept: str = "application/vnd.github+json") -> tuple[int, dict | None]:
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "solidcraft-parts-check"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read()
            return r.status, (json.loads(body) if body else None)
    except urllib.error.HTTPError as e:
        return e.code, None


def _q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


def human_size(n: int) -> str:
    """A byte limit as people read it: MiB from 1 MiB up, else KiB, else bytes (never "0 MiB")."""
    if n >= 1024**2:
        return f"{n / 1024**2:g} MiB"
    if n >= 1024:
        return f"{n / 1024:g} KiB"
    return f"{n} bytes"


def download_and_hash(url: str, limit: int, dest: Path) -> tuple[str, int]:
    """Stream `url` to `dest` (no token sent), returning its SHA-256 and size."""
    req = urllib.request.Request(url, headers={"User-Agent": "solidcraft-parts-check", "Accept": "application/octet-stream"})
    h = hashlib.sha256()
    size = 0
    with urllib.request.urlopen(req, timeout=300) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                raise ValueError(f"the asset is larger than {human_size(limit)}")
            h.update(chunk)
            f.write(chunk)
    return h.hexdigest(), size


def png_size(path: Path) -> tuple[int, int]:
    """(width, height) from a PNG's IHDR chunk; ValueError when the file is not a PNG."""
    with open(path, "rb") as f:
        head = f.read(24)
    if len(head) < 24 or head[:8] != PNG_SIGNATURE or head[12:16] != b"IHDR":
        raise ValueError("it is not a PNG file")
    if int.from_bytes(head[8:12], "big") != 13:
        raise ValueError("its PNG header (IHDR) is not 13 bytes long")
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")


def check_artwork(rel: str, repo: str, tag: str, assets: list, art: dict, rep: Report, workdir: Path,
                  fill: bool = False) -> None:
    """Check a release's card picture: a PNG asset of the same release, its SHA-256, size and pixel size.
    With fill (the resolver), sha256, size, width and height are recorded into `art` instead of compared."""
    name = art["asset"]
    asset = next((a for a in assets if a.get("name") == name), None)
    if asset is None:
        rep.error(rel, f"release {tag} has no artwork asset named {name!r}")
        return
    if asset.get("state") != "uploaded":
        rep.error(rel, f"artwork {name} is not fully uploaded")
        return
    if asset.get("size", 0) > MAX_ARTWORK:
        rep.error(rel, f"artwork {name} is {asset.get('size')} bytes; at most {MAX_ARTWORK} ({human_size(MAX_ARTWORK)}) are allowed")
        return
    dest = workdir / "artwork.png"
    try:
        digest, size = download_and_hash(asset["browser_download_url"], MAX_ARTWORK, dest)
        width, height = png_size(dest)
    except (urllib.error.URLError, ValueError, OSError) as e:
        rep.error(rel, f"artwork {name}: {e}")
        return
    dest.unlink(missing_ok=True)
    lo, hi = ARTWORK_PX
    if not (lo <= width <= hi and lo <= height <= hi):
        rep.error(rel, f"artwork {name} is {width}x{height} pixels; each side must be {lo} to {hi}")
        return
    if fill:
        art.update(sha256=digest, size=size, width=width, height=height)
        rep.ok(f"{rel}: artwork {repo}@{tag}/{name} has SHA-256 {digest} ({size} bytes, {width}x{height})")
        return
    bad = [f"{k} is {got}, the manifest says {art[k]}" for k, got in
           (("sha256", digest), ("size", size), ("width", width), ("height", height)) if k in art and art[k] != got]
    for b in bad:
        rep.error(rel, f"artwork {name}: {b}")
    if not bad:
        rep.ok(f"{rel}: artwork {repo}@{tag}/{name} matches its SHA-256 ({size} bytes, {width}x{height})")


def check_zip(rel: str, path: Path, rep: Report) -> None:
    """Read the zip's directory (never unpack it) and check what it holds."""
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        rep.error(rel, "the release asset is not a zip file")
        return
    parts = 0
    other: list[str] = []
    with zf:
        for info in zf.infolist():
            name = info.filename
            if name.startswith("/") or "\\" in name or re.match(r"^[A-Za-z]:", name) or ".." in name.split("/"):
                rep.error(rel, f"the zip holds an unsafe path: {name!r}")
                continue
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                rep.error(rel, f"the zip holds a symbolic link: {name!r}")
                continue
            if info.is_dir():
                continue
            leaf = name.rsplit("/", 1)[-1]
            ext = os.path.splitext(leaf)[1].lower()
            if ext in BANNED_EXTS:
                rep.error(rel, f"programs and scripts don't belong in a parts library: {name!r}")
            elif ext in PART_EXTS:
                parts += 1
            elif leaf.startswith(".") or leaf.startswith("~") or ext in SIDE_EXTS or os.path.splitext(leaf)[0].lower() in SIDE_NAMES:
                pass
            else:
                other.append(name)
    if parts == 0:
        rep.error(rel, "the zip holds no parts (.sc, .step, .stp, .stl, .3mf, .obj, .glb or .gltf files)")
    else:
        rep.ok(f"{rel}: the zip holds {parts} part file(s)")
    if other:
        shown = ", ".join(repr(x) for x in other[:5]) + (" and more" if len(other) > 5 else "")
        rep.warn(rel, f"{len(other)} file(s) the Parts Library panel doesn't show: {shown}")


def check_release(rel: str, data: dict, rep: Report, token: str | None, workdir: Path, fill: bool = False) -> None:
    """Check the release a manifest pins. With fill (the resolver), the asset's SHA-256, size and the tag's commit are
    recorded into data["release"] instead of compared; every other check is the same."""
    repo = data["repo"]
    release = data["release"]
    api = "https://api.github.com"
    status, info = _get(f"{api}/repos/{repo}", token)
    if status != 200 or not info:
        rep.error(rel, f"repository {repo} was not found (or is not public)")
        return
    if info.get("private"):
        rep.error(rel, f"repository {repo} is private; it must be public")
        return
    if info.get("full_name", "").lower() != repo.lower():
        rep.error(rel, f"repository {repo} has moved to {info.get('full_name')}; use the new name")
    owner = info.get("owner", {}).get("login", "")
    if owner.lower() != data["publisher"]:
        rep.error(rel, f"repository {repo} is owned by {owner}, not the publisher {data['publisher']}")
    if info.get("archived"):
        rep.warn(rel, f"repository {repo} is archived")
    gh_license = (info.get("license") or {}).get("spdx_id")
    if gh_license and gh_license not in ("NOASSERTION", "OTHER") and gh_license not in data["license"]:
        rep.warn(rel, f"GitHub reads the repository's licence as {gh_license}; the manifest says {data['license']}")

    tag = release["tag"]
    status, rinfo = _get(f"{api}/repos/{repo}/releases/tags/{_q(tag)}", token)
    if status != 200 or not rinfo:
        rep.error(rel, f"{repo} has no published release with the tag {tag!r}")
        return
    if rinfo.get("prerelease"):
        rep.warn(rel, f"release {tag} is marked as a pre-release")
    if "commit" in release or fill:
        status, cinfo = _get(f"{api}/repos/{repo}/commits/{_q(tag)}", token)
        if status != 200 or not cinfo:
            rep.error(rel, f"tag {tag!r} could not be resolved to a commit")
        elif fill:
            release["commit"] = cinfo.get("sha")
        elif cinfo.get("sha") != release["commit"]:
            rep.error(rel, f"tag {tag!r} points to {cinfo.get('sha')}, not {release['commit']}")
    asset = next((a for a in rinfo.get("assets", []) if a.get("name") == release["asset"]), None)
    if asset is None:
        names = ", ".join(a.get("name", "?") for a in rinfo.get("assets", [])) or "none"
        rep.error(rel, f"release {tag} has no asset named {release['asset']!r} (it has: {names})")
        return
    if asset.get("state") != "uploaded":
        rep.error(rel, f"asset {release['asset']} is not fully uploaded")
        return
    if asset.get("size", 0) > MAX_ASSET:
        rep.error(rel, f"asset {release['asset']} is larger than {human_size(MAX_ASSET)}")
        return
    if "size" in release and asset.get("size") != release["size"]:
        rep.error(rel, f"asset size is {asset.get('size')} bytes, the manifest says {release['size']}")
    url = asset.get("browser_download_url", "")
    if not url.lower().startswith(f"https://github.com/{repo.lower()}/releases/download/"):
        rep.error(rel, f"asset {release['asset']} downloads from {url!r}, not from {repo}'s releases")
        return
    dest = workdir / "asset.zip"
    try:
        digest, size = download_and_hash(url, MAX_ASSET, dest)
    except (urllib.error.URLError, ValueError, OSError) as e:
        rep.error(rel, f"downloading {release['asset']} failed: {e}")
        return
    gh_digest = asset.get("digest") or ""
    if gh_digest.startswith("sha256:") and gh_digest[7:].lower() != digest:
        rep.error(rel, f"asset SHA-256 is {digest}, but GitHub reports {gh_digest[7:]} for it")
    if fill:
        release["sha256"], release["size"] = digest, size
        rep.ok(f"{rel}: {repo}@{tag}/{release['asset']} has SHA-256 {digest} ({size} bytes)")
    elif digest != release["sha256"]:
        rep.error(rel, f"asset SHA-256 is {digest}, the manifest says {release['sha256']}")
    else:
        rep.ok(f"{rel}: {repo}@{tag}/{release['asset']} matches its SHA-256 ({size} bytes)")
    check_zip(rel, dest, rep)
    dest.unlink(missing_ok=True)
    if "artwork" in release:
        check_artwork(rel, repo, tag, rinfo.get("assets", []), release["artwork"], rep, workdir, fill)


# ---------------------------------------------------------------- pull requests

def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(TREE), *args], check=True, capture_output=True, text=True).stdout


def base_manifest(base: str, rel: str) -> dict | None:
    try:
        return json.loads(git("show", f"{base}:{rel}"))
    except (subprocess.CalledProcessError, json.JSONDecodeError):
        return None


def maintainers() -> set[str]:
    if not MAINTAINERS.exists():
        return set()
    out = set()
    for line in MAINTAINERS.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip().lstrip("@").lower()
        if line:
            out.add(line)
    return out


def may_publish(author: str, publisher: str, token: str | None, cache: dict) -> bool:
    """The author may publish for their own account, or for an organisation they publicly belong to."""
    if author == publisher:
        return True
    if publisher not in cache:
        status, _ = _get(f"https://api.github.com/orgs/{_q(publisher)}/public_members/{_q(author)}", token)
        cache[publisher] = status == 204
    return cache[publisher]


def cmd_pr(args, rep: Report) -> None:
    author = args.author.lower()
    is_maintainer = author in maintainers()
    token = os.environ.get("GITHUB_TOKEN")
    rep.ok(f"Pull request by **{args.author}**{' (maintainer)' if is_maintainer else ''}")
    changes = []
    for line in git("diff", "--name-status", "--no-renames", f"{args.base}...{args.head}").splitlines():
        status, path = line.split("\t", 1)
        changes.append((status[0], path))
    if not changes:
        rep.ok("No files changed.")
        return
    orgs: dict[str, bool] = {}
    touched: list[str] = []
    for status, path in changes:
        m = MANIFEST_RE.match(path)
        if not is_maintainer:
            if not m:
                rep.error(path, "only maintainers change files outside libraries/<publisher>/<library>.json")
                continue
            folder = m.group(1)
            if not may_publish(author, folder.lower(), token, orgs):
                rep.error(path, f"{args.author} may only add or change libraries in libraries/{author}/ "
                                f"(or the folder of an organisation they are a public member of)")
                continue
        if m and status != "D":
            touched.append(path)
        elif m and status == "D":
            rep.ok(f"{path}: removed")
        elif not m and status != "D" and path.startswith(f"{LIBRARIES}/"):
            rep.error(path, "only manifests (libraries/<publisher>/<library>.json) go in libraries/")

    validator = load_validator()
    spdx = _spdx()
    for rel in touched:
        data = read_manifest(rel, rep)
        if data is None:
            continue
        before = base_manifest(args.base, rel)
        if not is_maintainer:
            tier = data.get("tier")
            allowed = {"unverified"} | ({before.get("tier")} if before else set())
            if tier not in allowed:
                rep.error(rel, f"tier must be \"unverified\"; maintainers set {tier!r}")
            if data.get("example") and not (before and before.get("example")):
                rep.error(rel, "only maintainers add example entries")
            if before and before.get("id") != data.get("id"):
                rep.error(rel, "a listed library keeps its id")
        if check_manifest(rel, data, validator, spdx, rep):
            if args.network:
                network_check(rel, data, rep, token, load_resolved(args.resolved))
            else:
                rep.ok(f"{rel}: ok (release not checked without --network)")
    # Ids stay unique across the whole index, including entries this PR didn't touch.
    everything = {}
    for rel in all_manifests():
        d = read_manifest(rel, Report())
        if d is not None:
            everything[rel] = d
    check_unique(everything, rep)


def network_check(rel: str, data: dict, rep: Report, token: str | None, resolved: dict) -> None:
    """The release checks for a pinned manifest, or for a tracking manifest's current pin."""
    pin = pinned(data, resolved)
    if pin is None:
        rep.ok(f"{rel}: tracks the latest release; not resolved yet and no fallback pin")
        return
    with tempfile.TemporaryDirectory() as d:
        check_release(rel, pin, rep, token, Path(d))


def vtuple(tag: str) -> tuple:
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", tag or "")
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def resolve_one(rel: str, data: dict, current: dict | None, token: str | None,
                force: bool) -> tuple[dict | None, list[str], str, list[str]]:
    """(new pin or None, error messages, note, warnings) for one tracking manifest."""
    import fnmatch  # noqa: PLC0415
    repo, glob = data["repo"], data["release"]["asset_glob"]
    status, latest = _get(f"https://api.github.com/repos/{repo}/releases/latest", token)
    if status != 200 or not latest:
        return None, [f"{repo} has no published release (GitHub's latest release: HTTP {status})"], "", []
    tag = latest.get("tag_name", "")
    art_glob = data["release"].get("artwork_glob")
    art_now = (current or {}).get("artwork", {}).get("asset")
    arts = [a.get("name", "") for a in latest.get("assets", []) if art_glob and fnmatch.fnmatchcase(a.get("name", ""), art_glob)]
    # Unchanged: the same picture as pinned, or still no picture to pin.
    art_same = (not art_glob and not art_now) or (art_glob and art_now and fnmatch.fnmatchcase(art_now, art_glob)) \
        or (art_glob and not art_now and not arts)
    if current and current.get("tag") == tag and art_same and not force:
        return None, [], f"{rel}: still {tag}", []
    if current:
        new_v, old_v = vtuple(tag), vtuple(current.get("tag", ""))
        if not new_v or not old_v:
            bad = tag if not new_v else current.get("tag", "")
            return None, [f"{repo}'s tag {bad!r} is not a version like v1.2.3, so the resolver cannot tell whether {tag} "
                          f"is newer than the listed {current.get('tag')}; the index keeps its pin"], "", []
        if new_v < old_v:
            return None, [f"{repo}'s latest release {tag} is older than the listed {current['tag']}; the index never moves back"], "", []
    names = [a.get("name", "") for a in latest.get("assets", []) if fnmatch.fnmatchcase(a.get("name", ""), glob)]
    if len(names) != 1:
        return None, [f"release {tag} of {repo} has {len(names)} assets matching {glob!r} (needs exactly one): {names}"], "", []
    cand = {**data, "release": {"tag": tag, "asset": names[0]}}
    warnings = []
    if art_glob:
        # A missing card picture never holds back the parts: the zip is pinned without one. Two
        # candidates, or a picture that fails its checks, still hold the release back.
        if len(arts) > 1:
            return None, [f"release {tag} of {repo} has {len(arts)} assets matching {art_glob!r} (needs at most one): {arts}"], "", []
        if arts:
            cand["release"]["artwork"] = {"asset": arts[0]}
        else:
            warnings.append(f"release {tag} of {repo} has no asset matching {art_glob!r}; pinned without a card picture")
    sub = Report()
    with tempfile.TemporaryDirectory() as d:
        check_release(rel, cand, sub, token, Path(d), fill=True)
    # The pinned manifest clients will see must pass the same manifest checks as any pinned one.
    if not sub.errors:
        check_manifest(rel, cand, load_validator(), _spdx(), sub)
    errors = [ln for ln in sub.lines if ln.startswith("- **error**")]
    if errors:
        return None, errors, "", []
    pin = {k: cand["release"][k] for k in PIN_KEYS if k in cand["release"]}
    pin["published_at"] = latest.get("published_at")
    return pin, [], f"{rel}: {current.get('tag') if current else 'nothing'} -> {tag}", warnings


def cmd_resolve(args, rep: Report) -> None:
    token = os.environ.get("GITHUB_TOKEN")
    resolved = load_resolved(args.resolved)
    validator, spdx = load_validator(), _spdx()
    failures = []
    for rel in all_manifests():
        data = read_manifest(rel, rep)
        if data is None or not tracks(data) or data.get("example"):
            continue
        if not check_manifest(rel, data, validator, spdx, rep):
            continue
        lid = data["id"]
        # Until the resolver has written its own pin, a fallback pin is checked again and written, so
        # the resolved branch takes over from the manifest even when there is no newer release.
        first = lid not in resolved["libraries"]
        pin, errors, note, warnings = resolve_one(rel, data, current_pin(data, resolved), token, args.force or first)
        for w in warnings:
            rep.warn(rel, w)
        if pin:
            resolved["libraries"][lid] = pin
        if note:
            rep.ok(note)
        if errors:
            failures.append({"id": lid, "repo": data["repo"], "manifest": rel, "errors": errors,
                             "kept": (current_pin(data, resolved) or {}).get("tag")})
            for e in errors:
                rep.warn(rel, f"not listed, kept {failures[-1]['kept'] or 'nothing'}: {e}")
    # Drop pins of libraries that no longer track (or are gone), so the file never lists more than the manifests do.
    live = {d["id"] for d in (read_manifest(r, Report()) for r in all_manifests()) if d and tracks(d) and "id" in d}
    resolved["libraries"] = {k: v for k, v in sorted(resolved["libraries"].items()) if k in live}
    resolved["resolved_version"] = 1
    Path(args.resolved).write_text(json.dumps(resolved, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.failures:
        Path(args.failures).write_text(json.dumps(failures, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def cmd_manifests(args, rep: Report) -> None:
    validator = load_validator()
    spdx = _spdx()
    paths = args.paths or all_manifests()
    token = os.environ.get("GITHUB_TOKEN")
    resolved = load_resolved(args.resolved)
    loaded: dict[str, dict] = {}
    for rel in paths:
        rel = Path(rel).resolve().relative_to(TREE).as_posix() if Path(rel).is_absolute() else Path(rel).as_posix()
        data = read_manifest(rel, rep)
        if data is None:
            continue
        loaded[rel] = data
        if check_manifest(rel, data, validator, spdx, rep):
            if args.network:
                network_check(rel, data, rep, token, resolved)
            else:
                rep.ok(f"{rel}: ok")
    for rel in all_manifests():
        if rel not in loaded:
            d = read_manifest(rel, Report())
            if d is not None:
                loaded[rel] = d
    check_unique(loaded, rep)
    stray = [p.relative_to(TREE).as_posix() for p in (TREE / LIBRARIES).rglob("*")
             if p.is_file() and p.name != ".gitkeep" and not MANIFEST_RE.match(p.relative_to(TREE).as_posix())]
    for s in stray:
        rep.error(s, "only manifests (libraries/<publisher>/<library>.json) go in libraries/")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("manifests", help="check manifests (default: all of them)")
    m.add_argument("--network", action="store_true", help="also check the repository, release and asset hash")
    m.add_argument("paths", nargs="*")
    p = sub.add_parser("pr", help="check a pull request's changes")
    p.add_argument("--base", required=True)
    p.add_argument("--head", required=True)
    p.add_argument("--author", required=True)
    p.add_argument("--network", action="store_true")
    r = sub.add_parser("resolve", help="pin the libraries that track their latest release")
    r.add_argument("--failures", default=None, help="write the releases that failed their checks here (JSON)")
    r.add_argument("--force", action="store_true", help="check the latest release again even when it is already pinned")
    for sp in (m, p, r):
        sp.add_argument("--tree", default=None, help="the checkout holding libraries/ (default: this one)")
        sp.add_argument("--resolved", default=None, required=sp is r,
                        help="the resolved pins of tracking libraries (releases.json from the resolved branch)")
    args = ap.parse_args()
    global TREE
    if args.tree:
        TREE = Path(args.tree).resolve()
    rep = Report()
    if args.cmd == "pr":
        cmd_pr(args, rep)
        title = "Pull request checks"
    elif args.cmd == "resolve":
        cmd_resolve(args, rep)
        title = "Tracking releases"
    else:
        cmd_manifests(args, rep)
        title = "Manifest checks"
    rep.summary(title)
    print(f"\n{rep.errors} error(s), {rep.warnings} warning(s)")
    return 1 if rep.errors else 0


if __name__ == "__main__":
    sys.exit(main())
