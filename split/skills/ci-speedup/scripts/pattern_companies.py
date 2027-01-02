from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "references" / "pattern-companies.json"

_CATALOG_LINE = re.compile(
    r"^(?P<bullet>- )?\*\*Catalog \(background \+ fix recipe\):\*\* \S+#(?P<pid>opt\d+)--\S*$")
_MAX_NAMED = 5  # report-defaults: internal


@lru_cache(maxsize=1)
def load() -> dict:
    try:
        data = json.loads(DATA.read_text(encoding="utf-8"))
        patterns = data.get("patterns") if isinstance(data, dict) else None
        return patterns if isinstance(patterns, dict) else {}
    except (OSError, ValueError):
        return {}


def _md(text: str) -> str:
    return re.sub(r"([\\\[\]*])", r"\\\1", text)


def teams_line(pattern: str, patterns: dict | None = None) -> str | None:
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
