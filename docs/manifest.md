# Library manifest

One JSON file per library at `libraries/<publisher>/<library>.json`, checked against
[schema/library.schema.json](../schema/library.schema.json). Names are lower case: letters,
digits and hyphens.

```json
{
  "$schema": "../../schema/library.schema.json",
  "manifest_version": 1,
  "id": "jane-doe.aluminium-extrusions",
  "name": "Aluminium extrusions",
  "publisher": "jane-doe",
  "repo": "jane-doe/solidcraft-extrusions",
  "release": {
    "tag": "v1.2.0",
    "asset": "aluminium-extrusions-1.2.0.zip",
    "sha256": "<64 hex digits>"
  },
  "format": "folder",
  "format_version": 1,
  "min_solidcraft": "0.49.1",
  "license": "CC-BY-4.0",
  "description": "20 and 30 series T-slot profiles, brackets and nuts, modelled from published dimensions.",
  "tags": ["extrusions", "t-slot"],
  "homepage": "https://github.com/jane-doe/solidcraft-extrusions",
  "tier": "unverified"
}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `$schema` | no | Lets editors check the file as you type. |
| `manifest_version` | yes | Always `1`. |
| `id` | yes | `<publisher>.<library>`: the folder name, a dot, the file name without `.json`. Never changes once listed. |
| `name` | yes | Shown in SolidCraft and on the workshop, 2 to 80 characters. |
| `publisher` | yes | The GitHub account (user or organisation) that owns `repo`, lower case. Same as the folder. |
| `repo` | yes | The library's public GitHub repository, `owner/name`. |
| `release.tag` | yes | The tag of a published release in `repo`. |
| `release.track` | tracking only | `"latest"`, in place of `tag`, `asset` and `sha256`: see [Tracking the latest release](#tracking-the-latest-release). |
| `release.asset_glob` | tracking only | Which asset of the latest release is the library, such as `part-generators-*.zip`: exactly one asset must match. |
| `release.tag`, `asset`, `sha256` (tracking) | no | A fallback pin, all three together (`size` and `commit` optional): listed until the resolver has written a pin, checked like any pinned release. |
| `release.asset` | yes | The `.zip` attached to that release. |
| `release.sha256` | yes | The asset's SHA-256, lower-case hex. Clients refuse a download that doesn't match it. |
| `release.commit` | no | The full commit SHA the tag points to. When given, CI checks the tag hasn't moved. |
| `release.size` | no | The asset's size in bytes. When given, CI checks it. |
| `release.artwork` | no | A card picture for the library: see [Card picture](#card-picture). |
| `release.artwork_glob` | no, tracking only | Which asset of the latest release is the card picture, such as `part-generators-card-*.png`: exactly one asset must match. |
| `format` | yes | What the asset holds. `folder` is the only format so far: see [library-format.md](library-format.md). |
| `format_version` | yes | `1`. |
| `min_solidcraft` | yes | The oldest SolidCraft release the library works in, `major.minor.patch`. The Parts Library panel first shipped in 0.49.1. |
| `license` | yes | An [SPDX licence id](https://spdx.org/licenses/) or expression, such as `MIT`, `CC-BY-4.0` or `CC-BY-SA-4.0 OR MIT`. |
| `description` | yes | One or two sentences, 10 to 500 characters. |
| `tags` | no | Up to 12 lower-case tags. |
| `homepage` | no | An `https` page about the library. Defaults to the repository. |
| `tier` | yes | `unverified` in every pull request. Maintainers set `community` or `official`. |
| `example` | no | Only on the example manifest. Example entries are left out of `index.json`. |

## Why a release is pinned

A manifest names one release by its tag, its asset and the asset's SHA-256, and clients refuse a
download that doesn't match that hash. A library's files can therefore change only through a
pull request a maintainer reviewed: retagging a release, replacing its asset or pushing a new one
changes nothing anyone downloads until the manifest here changes too. That is why pins are the
default, and the only choice for most libraries.

## Tracking the latest release

A repository listed in [.github/tracking.txt](../.github/tracking.txt) (maintainers choose it, by
name, and only repositories of the tangency-labs organisation) may track its latest release instead of pinning
one, so each new release is listed without a pull request:

```json
"release": { "track": "latest", "asset_glob": "part-generators-*.zip" }
```

Clients still only ever see a pin. The [Resolve workflow](../.github/workflows/resolve.yml) runs
every hour, on a `repository_dispatch` of type `library-released`, and after a manifest change.
For each tracking library it:

1. takes the repository's newest published release that is not a pre-release (never an older
   one than is listed; a tag that doesn't read as a version such as `v1.2.3` is refused, since
   the resolver could not tell);
2. picks the one asset matching `asset_glob` (and, with `artwork_glob`, the one card picture
   matching it);
3. runs the same checks a pinned release gets in `scripts/check.py`: a public repository owned by
   the publisher, a published release, the asset's size, a download, its file list (parts only,
   no programs or scripts, no symbolic links, no unsafe paths), the card picture's checks (see
   [Card picture](#card-picture)), and the manifest schema;
4. records the asset's SHA-256, its size and the commit the tag points to (and the card
   picture's SHA-256, size and pixel size) in `releases.json` on the `resolved` branch, whose
   history keeps every pin;
5. rebuilds `index.json`, which lists the library with that pinned `release` (tag, asset, sha256,
   size, commit) and `"release_track": "latest"`.

A release that fails any check is not listed: the last good pin stays and the workflow opens an
issue. The daily index run downloads every pinned asset again, tracking or not, so an asset that
changes after it was pinned shows up as a failed check.

Until the resolver has written its first pin, the index lists the manifest's own fallback pin
(`tag`, `asset` and `sha256` next to `track`), checked like any pinned release, so a library that
switches to tracking never drops out of the index. A tracking library with neither is left out
until its first release passes.

So tracking keeps the guarantee that matters to clients (what they download is what the index
checked, byte for byte), and trades only the review of each new version, which is why it is
limited to repositories the maintainers trust.

## Card picture

SolidCraft's library cards show a picture when the manifest gives one. It is a PNG attached to
the same release as the library's zip, and it is pinned the same way:

```json
"release": {
  "tag": "v1.2.0", "asset": "aluminium-extrusions-1.2.0.zip", "sha256": "…",
  "artwork": { "asset": "aluminium-extrusions-card-1.2.0.png", "sha256": "…", "size": 48213, "width": 512, "height": 256 }
}
```

- `asset`, `sha256`, `size`, `width` and `height` are all required (SolidCraft checks the
  downloaded length against `size`).
- PNG only, at most 256 KiB (262144 bytes), 64 to 1024 pixels a side. About 2:1 suits the card
  (512x256); clients scale it to fit and never crop.
- CI downloads it, checks its SHA-256 and size, and reads the width and height from the PNG
  header; it is never decoded or run.
- Your own picture of your own parts: no logos, photos or artwork you may not publish.

A tracking manifest names it with `artwork_glob` instead (`"artwork_glob":
"part-generators-card-*.png"`), and the resolver pins it with each release. A release with no
matching picture is still listed, without one (the resolver logs a warning), since a missing card
must not hold back parts. A release with more than one matching picture, or whose picture fails a
check, is not listed, like any other failed check.

`index.json` carries it as a top-level `artwork` with a `url`; see
[index-format.md](index-format.md).

