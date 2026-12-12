#!/usr/bin/env python3
"""Sync ci-speedup's pattern → company mapping from the StarSling CI Playbooks.

The CI Playbooks at https://starsling.dev/ci-playbooks translate what named
engineering teams shipped in CI into techniques, and each technique names the
ci-speedup patterns (OPT ids) it is an instance of. The site publishes that
mapping as one JSON file. This script copies it into the skill, byte for byte,
and regenerates the README section built from it:

  skills/ci-speedup/references/pattern-companies.json   the copied mapping, read by
                                                        scripts/pattern_companies.py
  README.md                                             the playbook-teams section
  docs/assets/playbook-logos/<slug>-{light,dark}.svg    the README logos

Run it when a website pull request's "ci-speedup company map" comment says the
skill needs an update, once that pull request is live on starsling.dev.

    python3 maintainers/scripts/sync_pattern_companies.py               # fetch the live JSON
    python3 maintainers/scripts/sync_pattern_companies.py --from FILE   # a local copy
    python3 maintainers/scripts/sync_pattern_companies.py --check       # CI: diff only, no network

Nothing here is hand-edited. `--check` regenerates the README section from the
committed JSON and exits 1 when README.md or a logo differs. Logos are checked
through docs/assets/playbook-logos/manifest.json, which sync writes: for each
file, the logo URL and metrics it was drawn from and the file's own sha256. A
logo file swapped by hand, or a JSON whose logo moved without a re-sync, fails.

Logo sizing: every logo is drawn as a one-colour silhouette with its viewBox
cropped to the ink box, at a height that gives each the same visual weight
(half ink area, half bounding-box area), with the median logo at 22px. Two
logos read large at equal weight and carry a by-eye factor (OPTICAL).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
import sys
import urllib.request
import xml.dom.minidom
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SKILL = REPO / "skills" / "ci-speedup"
DATA = SKILL / "references" / "pattern-companies.json"
PATTERNS = SKILL / "references" / "patterns"
README = REPO / "README.md"
LOGOS = REPO / "docs" / "assets" / "playbook-logos"
LOGO_MANIFEST = LOGOS / "manifest.json"

SITE = "https://starsling.dev"
SOURCE = f"{SITE}/ci-playbooks"
URL = f"{SOURCE}/pattern-companies.json"
LOGO_PREFIX = f"{SITE}/images/ci-playbooks/logos/"
TECHNIQUE_PREFIX = f"{SOURCE}/techniques/"

# Evidence tiers whose result text is shown as a result. Every other tier
# (documented practice, estimates, single runs) is named without a number.
RESULT_TIERS = (
    "Source PR/commit evidence",
    "Company-reported result or observation",
    "StarSling-measured workflow cohort result",
)

README_START = "<!-- playbook-teams:start"
README_END = "<!-- playbook-teams:end -->"
LOGO_MEDIAN_PX = 22
OPTICAL = {"uber": 0.90, "stripe": 0.90}
INK_LIGHT, INK_DARK = "#1f2328", "#ffffff"

_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_OPT = re.compile(r"^OPT[1-9]\d*$")
_URL = re.compile(r"^https://[^\s()<>\[\]]+$")
_TEXT_BANNED = re.compile(r"[<>|\n\r`]")


class SyncError(Exception):
    """The mapping is malformed, or a committed file does not match it."""


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

def pattern_ids() -> set[str]:
    return {m.group(1).upper() for p in PATTERNS.glob("opt*.md")
            if (m := re.match(r"(opt\d+)-", p.name))}


def _text(where: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip() or _TEXT_BANNED.search(value):
        raise SyncError(f"{where}: expected one line of plain text, got {value!r}")
    return value


def _url(where: str, value: object, prefix: str = "https://") -> str:
    if not isinstance(value, str) or not _URL.match(value) or not value.startswith(prefix):
        raise SyncError(f"{where}: expected a URL starting {prefix}, got {value!r}")
    return value


def validate(data: object, known: set[str] | None = None) -> dict:
    """The mapping, checked field by field. Raises SyncError on the first problem."""
    known = pattern_ids() if known is None else known
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise SyncError("expected a JSON object with schema 1")
    if data.get("source") != SOURCE:
        raise SyncError(f"source must be {SOURCE}")
    playbooks = data.get("playbooks")
    if not isinstance(playbooks, list) or not playbooks:
        raise SyncError("playbooks must be a non-empty list")
    by_slug: dict[str, dict] = {}
    for i, pb in enumerate(playbooks):
        where = f"playbooks[{i}]"
        slug = pb.get("slug") if isinstance(pb, dict) else None
        if not isinstance(slug, str) or not _SLUG.match(slug) or slug in by_slug:
            raise SyncError(f"{where}: bad or duplicate slug {slug!r}")
        _text(f"{where}.company", pb.get("company"))
        if pb.get("playbook") != f"{SOURCE}/{slug}":
            raise SyncError(f"{where}.playbook must be {SOURCE}/{slug}")
        _text(f"{where}.technique", pb.get("technique"))
        head = pb.get("headline")
        if not isinstance(head, dict):
            raise SyncError(f"{where}.headline must be an object")
        for key in ("multiple", "detail", "scope"):
            _text(f"{where}.headline.{key}", head.get(key))
        pats = pb.get("patterns")
        if not isinstance(pats, list) or any(p not in known for p in pats):
            raise SyncError(f"{where}.patterns names an id with no pattern file: "
                            f"{sorted(set(pats or []) - known)}")
        logo = pb.get("logo")
        if logo is not None:
            _url(f"{where}.logo.url", logo.get("url"), LOGO_PREFIX)
            m = logo.get("metrics")
            keys = ("aspect", "inkLeft", "inkRight", "inkTop", "inkBottom", "coverage")
            if not isinstance(m, dict) or any(not isinstance(m.get(k), (int, float)) for k in keys):
                raise SyncError(f"{where}.logo.metrics must carry {keys}")
            if not (m["inkRight"] > m["inkLeft"] and m["inkBottom"] > m["inkTop"] and m["aspect"] > 0):
                raise SyncError(f"{where}.logo.metrics: empty ink box")
        by_slug[slug] = pb
    rows_by_pattern = data.get("patterns")
    if not isinstance(rows_by_pattern, dict):
        raise SyncError("patterns must be an object keyed by OPT id")
    for pid, rows in rows_by_pattern.items():
        if not _OPT.match(pid) or pid not in known:
            raise SyncError(f"patterns.{pid}: no such ci-speedup pattern")
        if not isinstance(rows, list) or not rows:
            raise SyncError(f"patterns.{pid}: expected a non-empty list")
        for j, row in enumerate(rows):
            where = f"patterns.{pid}[{j}]"
            pb = by_slug.get(row.get("slug"))
            if pb is None:
                raise SyncError(f"{where}: slug {row.get('slug')!r} is not a playbook")
            if row.get("company") != pb["company"] or row.get("playbook") != pb["playbook"]:
                raise SyncError(f"{where}: company/playbook disagree with playbook {pb['slug']}")
            if pid not in pb["patterns"]:
                raise SyncError(f"{where}: playbook {pb['slug']} does not list {pid}")
            _text(f"{where}.title", row.get("title"))
            _url(f"{where}.technique", row.get("technique"), TECHNIQUE_PREFIX)
            _text(f"{where}.evidenceTier", row.get("evidenceTier"))
            if "result" in row:
                if row["evidenceTier"] not in RESULT_TIERS:
                    raise SyncError(f"{where}: a {row['evidenceTier']!r} row carries a result")
                _text(f"{where}.result", row["result"])
            if "source" in row:
                _url(f"{where}.source", row["source"])
                if re.match(r"https://(?:www\.)?github\.com/", row["source"], re.I):
                    # This repository is public, and its privacy gate refuses links to
                    # other GitHub repositories; the technique page links the PR.
                    raise SyncError(f"{where}.source links a GitHub repository")
    for pb in playbooks:
        for pid in pb["patterns"]:
            if not any(r["slug"] == pb["slug"] for r in rows_by_pattern.get(pid, [])):
                raise SyncError(f"playbook {pb['slug']} lists {pid} but no row maps it")
    return data


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def _md(text: str) -> str:
    """Escape the inline-Markdown characters that could open a link or emphasis."""
    return re.sub(r"([\\\[\]*])", r"\\\1", text)


def _possessive(name: str) -> str:
    return f"{name}’" if name.endswith("s") else f"{name}’s"


def logo_heights(playbooks: list[dict]) -> dict[str, int]:
    """Pixel height per slug that gives every logo the same visual weight."""
    weight = {}
    for pb in playbooks:
        if not pb.get("logo"):
            continue
        m = pb["logo"]["metrics"]
        dw, dh = m["inkRight"] - m["inkLeft"], m["inkBottom"] - m["inkTop"]
        # Area per px² of height: half the ink, half the cropped bounding box.
        weight[pb["slug"]] = 0.5 * m["coverage"] * m["aspect"] / dh ** 2 + 0.5 * m["aspect"] * dw / dh
    if not weight:
        return {}
    target = statistics.median(w * LOGO_MEDIAN_PX ** 2 for w in weight.values())
    return {s: round(math.sqrt(target / w) * OPTICAL.get(s, 1.0)) for s, w in weight.items()}


def readme_section(data: dict) -> str:
    digest = hashlib.sha256(DATA.read_bytes()).hexdigest() if DATA.exists() else ""
    return _readme_section(data, digest)


def _readme_section(data: dict, digest: str) -> str:
    playbooks = sorted(data["playbooks"], key=lambda p: p["company"].casefold())
    heights = logo_heights(playbooks)
    rows = []
    for pb in playbooks:
        slug, name, url = pb["slug"], pb["company"], pb["playbook"]
        if slug in heights:
            team = (f'<a href="{url}"><picture><source media="(prefers-color-scheme: dark)" '
                    f'srcset="docs/assets/playbook-logos/{slug}-dark.svg">'
                    f'<img src="docs/assets/playbook-logos/{slug}-light.svg" '
                    f'height="{heights[slug]}" alt="{name}"></picture></a>')
        else:
            team = f"[{_md(name)}]({url})"
        h = pb["headline"]
        n = len(pb["patterns"])
        link = _possessive(name).replace(" ", "&nbsp;")
        rows.append(
            f"| {team} | **{_md(h['multiple'])}** {_md(h['detail'])}"
            f"<br><sub>{_md(h['scope'])}</sub> | [{link}&nbsp;playbook&nbsp;→]({url})"
            f"<br><sub>{n}&nbsp;ci-speedup&nbsp;pattern{'s' if n != 1 else ''}</sub> |")
    return "\n".join([
        f"{README_START} (generated by maintainers/scripts/sync_pattern_companies.py "
        f"from skills/ci-speedup/references/pattern-companies.json sha256={digest}; "
        "do not edit by hand) -->",
        "## Built on what these teams shipped",
        "",
        "ci-speedup's patterns come with proof from the CI of the teams below. Each row",
        f"links to a [CI Playbook]({SOURCE}) that translates the",
        "team's published changes into GitHub Actions techniques, with the source PRs",
        "and posts. When ci-speedup reports a finding, it names the teams that made the",
        "same fix and links their result.",
        "",
        "| Team | Headline | Playbook |",
        "|:---:|---|---|",
        *rows,
        README_END,
    ])






def replace_readme_section(readme: str, section: str) -> str:
    start = readme.find(README_START)
    if start != -1:
        end = readme.index(README_END, start) + len(README_END)
        return readme[:start] + section + readme[end:]
    anchor = readme.find("\n## Choose a skill")
    if anchor == -1:
        raise SyncError("README.md has no playbook-teams markers and no `## Choose a skill` heading")
    return readme[:anchor + 1] + section + "\n\n" + readme[anchor + 1:]


def mono_svg(svg: str, metrics: dict, colour: str) -> str:
    """`svg` as a one-colour silhouette with its viewBox cropped to the ink box.
    Luminance masks keep their white fills, or the shape they cut would vanish."""
    root = re.search(r"<svg\b[^>]*>", svg)
    vb = re.search(r'viewBox="([^"]+)"', root.group(0)) if root else None
    if not vb:
        raise SyncError("logo has no <svg viewBox>")
    x, y, w, h = map(float, vb.group(1).replace(",", " ").split())
    box = (f"{x + metrics['inkLeft'] * w:.3f} {y + metrics['inkTop'] * h:.3f} "
           f"{(metrics['inkRight'] - metrics['inkLeft']) * w:.3f} "
           f"{(metrics['inkBottom'] - metrics['inkTop']) * h:.3f}")
    new_root = re.sub(r'\s(width|height)="[^"]*"', "", root.group(0))
    new_root = re.sub(r'viewBox="[^"]+"', f'viewBox="{box}"', new_root)
    svg = svg.replace(root.group(0), new_root, 1)
    masks: list[str] = []

    def hold(m: re.Match) -> str:
        masks.append(m.group(0))
        return f"\0MASK{len(masks) - 1}\0"

    svg = re.sub(r"<mask\b.*?</mask>", hold, svg, flags=re.S)
    svg = re.sub(r'(fill|stroke)="(?!none)[^"]*"', lambda q: f'{q.group(1)}="{colour}"', svg)
    svg = re.sub(r"(fill|stroke):\s*(?!none)[^;\"]+", lambda q: f"{q.group(1)}:{colour}", svg)
    head = re.search(r"<svg\b[^>]*>", svg).group(0)
    if not re.search(r"\sfill=", head):
        svg = svg.replace(head, head.replace("<svg", f'<svg fill="{colour}"', 1), 1)
    for i, mask in enumerate(masks):
        mask = re.sub(r'(fill|stroke)="(?!none)[^"]*"', lambda q: f'{q.group(1)}="#ffffff"', mask)
        svg = svg.replace(f"\0MASK{i}\0", mask)
    xml.dom.minidom.parseString(svg.encode())   # raises on a broken result
    return svg


# --------------------------------------------------------------------------
# I/O
# --------------------------------------------------------------------------

def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "starsling-skills-sync"})
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 (fixed https URL)
        return resp.read()






def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _metrics_sha(metrics: dict) -> str:
    return _sha(json.dumps(metrics, sort_keys=True).encode())


def check() -> list[str]:
    """Committed files that differ from what the committed JSON generates."""
    data = validate(json.loads(DATA.read_text(encoding="utf-8")))
    stale = []
    readme = README.read_text(encoding="utf-8")
    if replace_readme_section(readme, readme_section(data)) != readme:
        stale.append("README.md")
    stale += _logo_problems(data)
    return stale


def _rel(p: Path) -> str:
    return str(p.relative_to(REPO)) if p.is_relative_to(REPO) else str(p)


def _logo_problems(data: dict) -> list[str]:
    try:
        manifest = json.loads(LOGO_MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [_rel(LOGO_MANIFEST)]
    stale = []
    expected = set()
    for pb in data["playbooks"]:
        if not pb.get("logo"):
            continue
        for scheme in ("light", "dark"):
            name = f"{pb['slug']}-{scheme}.svg"
            expected.add(name)
            p = LOGOS / name
            entry = manifest.get(name)
            if (not p.is_file() or not isinstance(entry, dict)
                    or entry.get("source") != pb["logo"]["url"]
                    or entry.get("metrics_sha256") != _metrics_sha(pb["logo"]["metrics"])
                    or entry.get("sha256") != _sha(p.read_bytes())):
                stale.append(_rel(p))
    extra = ({p.name for p in LOGOS.glob("*.svg")} | set(manifest)) - expected
    stale += sorted(_rel(LOGOS / n) for n in extra)
    return stale


def sync(raw: bytes, logos_from: Path | None) -> None:
    data = validate(json.loads(raw))
    DATA.write_bytes(raw)
    LOGOS.mkdir(parents=True, exist_ok=True)
    wanted = set()
    manifest = {}
    for pb in data["playbooks"]:
        if not pb.get("logo"):
            continue
        name = pb["logo"]["url"].rsplit("/", 1)[1]
        raw_svg = ((logos_from / name).read_bytes() if logos_from
                   else _fetch(pb["logo"]["url"]))
        svg = raw_svg.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        for scheme, colour in (("light", INK_LIGHT), ("dark", INK_DARK)):
            target = LOGOS / f"{pb['slug']}-{scheme}.svg"
            out = mono_svg(svg, pb["logo"]["metrics"], colour).encode("utf-8")
            target.write_bytes(out)
            wanted.add(target)
            manifest[target.name] = {
                "source": pb["logo"]["url"],
                "source_sha256": _sha(raw_svg),
                "metrics_sha256": _metrics_sha(pb["logo"]["metrics"]),
                "sha256": _sha(out),
            }
    for stale in LOGOS.glob("*.svg"):
        if stale not in wanted:
            stale.unlink()
    LOGO_MANIFEST.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    readme = README.read_text(encoding="utf-8")
    README.write_text(replace_readme_section(readme, readme_section(data)), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--from", dest="src", type=Path, help="read the mapping from a local file")
    ap.add_argument("--logos-from", type=Path, help="read logo SVGs from a local directory")
    ap.add_argument("--check", action="store_true", help="diff only; exit 1 when stale")
    args = ap.parse_args(argv)
    try:
        if args.check:
            stale = check()
            for s in stale:
                print(f"stale: {s}", file=sys.stderr)
            if stale:
                print("run: python3 maintainers/scripts/sync_pattern_companies.py", file=sys.stderr)
            return 1 if stale else 0
        raw = args.src.read_bytes() if args.src else _fetch(URL)
        sync(raw, args.logos_from)
    except SyncError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"synced {DATA.relative_to(REPO)} (sha256 {hashlib.sha256(DATA.read_bytes()).hexdigest()})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
