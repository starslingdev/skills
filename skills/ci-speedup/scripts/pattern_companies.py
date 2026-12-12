"""Name the engineering teams that made the same fix as a finding.

`references/pattern-companies.json` is a copy of the map StarSling's CI
Playbooks publish (https://starsling.dev/ci-playbooks/pattern-companies.json):
for each catalog pattern, the teams whose shipped CI change is an instance of
it, with a measured result where the playbook has one. It is static, reviewed
data that ships with the skill; nothing here reads the audited repository.

`add_team_lines` runs once over a rendered report: after every
`Catalog (background + fix recipe)` line it adds one `Teams that made this fix`
line for that pattern. Result text is copied from the JSON word for word.
A missing or unreadable file adds nothing, so it can never break a report.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "references" / "pattern-companies.json"

# The catalog line every finding renders, in its bullet and its bold-line form;
# the pattern id comes from the link's anchor (`#opt24--...`).
_CATALOG_LINE = re.compile(
    r"^(?P<bullet>- )?\*\*Catalog \(background \+ fix recipe\):\*\* \S+#(?P<pid>opt\d+)--\S*$")
_MAX_NAMED = 5  # report-defaults: internal


@lru_cache(maxsize=1)
def load() -> dict:
    """The mapping's `patterns` object; empty when the file is missing or malformed."""
    try:
        data = json.loads(DATA.read_text(encoding="utf-8"))
        patterns = data.get("patterns") if isinstance(data, dict) else None
        return patterns if isinstance(patterns, dict) else {}
    except (OSError, ValueError):
        return {}


def _md(text: str) -> str:
    return re.sub(r"([\\\[\]*])", r"\\\1", text)


def teams_line(pattern: str, patterns: dict | None = None) -> str | None:
    """`Teams that made this fix: ...` for `pattern`, or None when no team maps to it.

    The first row with a measured result is shown in full (team, technique,
    result, source); the other teams are named with a link to their playbook."""
    rows = [r for r in ((load() if patterns is None else patterns).get(pattern.upper()) or [])
            if isinstance(r, dict) and r.get("company") and r.get("playbook")]
    if not rows:
        return None
    lead = next((r for r in rows if r.get("result")), None)
    text = "**Teams that made this fix:**"
    if lead:
        source = f" ([source]({lead['source']}))" if lead.get("source") else ""
        result = _md(lead["result"]).rstrip()
        text += (f" **{_md(lead['company'])}**, [{_md(lead.get('title', ''))}]"
                 f"({lead.get('technique', lead['playbook'])}){source}: {result}")
        if not result.endswith((".", "!", "?")):
            text += "."
    others: dict[str, str] = {}
    for r in rows:
        if not lead or r["company"] != lead["company"]:
            others.setdefault(r["company"], r["playbook"])
    names = [f"[{_md(n)}]({u})" for n, u in sorted(others.items(), key=lambda kv: kv[0].casefold())]
    if len(names) > _MAX_NAMED:
        names = names[:_MAX_NAMED] + [f"{len(others) - _MAX_NAMED} more"]
    if names:
        text += (" Also: " if lead else " ") + ", ".join(names) + "."
    return text


def add_team_lines(report: str, patterns: dict | None = None) -> str:
    """`report` with a teams line after each catalog line whose pattern has teams."""
    out = []
    for line in report.split("\n"):
        out.append(line)
        m = _CATALOG_LINE.match(line)
        if not m:
            continue
        teams = teams_line(m["pid"], patterns)
        if teams:
            out += [f"- {teams}"] if m["bullet"] else ["", teams]
    return "\n".join(out)
