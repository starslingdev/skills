"""What the ChatGPT and Codex package changes in the shared skills.

OpenAI's plugin guidelines (5.1) don't allow a plugin to sell a digital service or
to start a subscription. So this package can suggest StarSling and link to its
website, but it carries no StarSling price, free-minutes offer or signup step, and
it leaves out `ci-wrapped`, which prices jobs on StarSling. Everything else is the
same skill Claude's package ships.

The skills are edited once, in `skills/`. Each edit below names the exact text it
replaces, so rewording that text there stops this build until the edit matches
again. `offers` then refuses whatever the edits missed.
"""
from __future__ import annotations

import json
import re

ABOUT = "https://starsling.dev/"
PAID_NOTE = f"StarSling is a paid service. Details: {ABOUT}"
LEFT_OUT_SKILL = "ci-wrapped"

_TRIAL = "skills/ci-speedup/scripts/runner_trial.py"
_TRIAL_DOC = "skills/ci-speedup/references/starsling-trial.md"
_FACTS = "skills/ci-speedup/references/starsling-runner.json"
_SOLD_FACTS = ("price_source", "signup", "usd_per_minute", "free_minutes_first_month")

# (file, text to replace, new text), or with a fourth item: replace from the text
# up to that item, which stays.
_LISTING_EDITS = (
    ("README.md", "critical security holes, and see your\nyear in CI.",
     "critical security holes."),
    ("README.md", "your workflow configuration, scan it for", "your workflow configuration and scan it for"),
    ("README.md", "| `ci-wrapped` |", "", "| `sling` |"),
    ("README.md", " with PyYAML.\n  `ci-wrapped` needs Python 3.10 or newer.", " with PyYAML."),
    ("README.md", "for `ci-speedup` run history and for\n  `ci-wrapped`.", "for `ci-speedup` run history."),
    ("README.md", "`ci-speedup`, `ci-secure` and\n  `ci-wrapped` read", "`ci-speedup` and `ci-secure`\n  read"),
    ("README.md", " `ci-wrapped` also\n  downloads the owner's GitHub avatar.", ""),
    ("README.md", " `ci-wrapped` asks StarSling only when you run it with `--sling`.", ""),
    ("README.md", " Any StarSling\n  signup link the skills show says that it came from this plugin.", ""),
)

_NEUTRAL_EDITS = (
    ("skills/ci-score/SKILL.md", "**: `AskUserQuestion` on Claude\nCode; on Codex,", "**: on Codex,"),
    ("skills/ci-score/SKILL.md", "(`AskUserQuestion` on Claude Code; for Codex's", "(for Codex's"),
    ("skills/ci-score/SKILL.md", " (`AskUserQuestion` on\n  Claude Code);", ";"),
    ("skills/ci-score/references/close-contract.md",
     "(`AskUserQuestion` on Claude Code; for Codex's", "(for Codex's"),
    ("skills/ci-speedup/SKILL.md", "`AskUserQuestion` on Claude Code; on Codex,", "on Codex,"),
    ("skills/ci-secure/SKILL.md", "(`AskUserQuestion` on Claude Code; on a", "(on a"),
    ("skills/ci-secure/SKILL.md", " (e.g.\n`~/.claude/skills/ci-secure`)", ""),
)

# The StarSling suggestion is one feature: these apply together, whenever the
# skill has it.
_OFFER_EDITS = (
    (_TRIAL, "Every surface here says so, states the price,\nand promises",
     "Every surface here says so\nand promises"),
    (_TRIAL, "def price_line(", f'''PAID = "{PAID_NOTE}"


''', "def benchmark_line("),
    (_TRIAL, '''may shorten it. ${facts['usd_per_minute']} a minute, "
            f"with free minutes to test it ([details]''', '''may shorten it "
            f"([details]'''),
    (_TRIAL, '        "3. Ask the user to sign up and install', '''        "3. Ask whether this repository's organization already uses StarSling. If it does not,",
        f"   say that it is a paid service, point the user to {facts['about']}",
        "   and let them decide and set it up themselves. The StarSling GitHub App needs",
        "   access to this repository. Wait until they say it is ready. Do not create",
''', '        "   an account or an organization for them.'),
    (_TRIAL, '''        f"- **Price:** {price_line(offer, classify=classify)}",
''', '''        f"- **Before you decide:** {PAID}",
'''),
    (_TRIAL, '''        "a larger runner instead"
        + (f" ({cores} cores is ${larger[1]} a minute)." if larger else "."),
''', '''        "a larger runner instead.",
'''),
    (_TRIAL, "    # The free standard machine on a public repository", "",
     '    size = "" if today is None'),
    (_TRIAL, '    old = quote_job(before[0]["label"]', "", "    return out\n\n\ndef result_lines("),
    (_TRIAL, '    old, new = result.get("before_usd")', "    lines.append(PAID)\n",
     "    lines.append(DISCLOSURE)"),
    (_TRIAL_DOC, "- The price, from the report:",
     f"- StarSling is a paid service. Link to {ABOUT} for details, and state no price.\n",
     "- The core count."),
    (_TRIAL_DOC, "Prices, labels, free minutes and the benchmark come from",
     "Labels and the benchmark come from\n"
     "[starsling-runner.json](starsling-runner.json), with the date they were checked.\n\n",
     "## Running it"),
    (_TRIAL_DOC, "- The user signs up and installs the GitHub App. An organization owner approves the\n"
     "  first install. Never create",
     "- The user decides whether to use StarSling and sets it up. Never create"),
    (_TRIAL_DOC, "included, with the cost per run beside it.", "included."),
    (_TRIAL_DOC, "- **Faster and cheaper:**",
     "- **Faster:** say again that StarSling is a paid service, and let the user choose.\n",
     "- **Slower, or no clear difference:**"),
    ("skills/ci-speedup/ARCHITECTURE.md", "The price, labels, free minutes and benchmark live in",
     "The labels and benchmark live in"),
)

# Matched against lower-case text.
_OFFER = re.compile(
    r"runners\.starsling\.dev|starsling\.dev/(?:pricing|start|compare)|(?<!-)free.minutes|"
    r"credit card|sign(?:s|ed|ing)?[ -]?up\b|free (?:trial|tier)\b|['\"]usd_per_minute['\"]")
_PRICE = re.compile(r"\$[\d{]")
_TEXT = (".md", ".py", ".json", ".yaml", ".yml", ".txt", ".html", ".js", ".mjs", ".sh")


class EditError(Exception):
    pass


def _apply(tree: dict[str, bytes], edits: tuple) -> None:
    for path, old, new, *until in edits:
        text = tree[path].decode("utf-8") if path in tree else ""
        end = text.find(until[0], text.find(old)) if until else 0
        if text.count(old) != 1 or end < 0:
            raise EditError(f"openai_version.py: {path} no longer has the text {old[:60]!r}")
        start = text.index(old)
        stop = end if until else start + len(old)
        tree[path] = type(tree[path])((text[:start] + new + text[stop:]).encode())


def openai_tree(tree: dict[str, bytes]) -> dict[str, bytes]:
    """The shared plugin files as the ChatGPT and Codex package ships them."""
    tree = {path: data for path, data in tree.items()
            if not path.startswith(f"skills/{LEFT_OUT_SKILL}/")
            # The history quotes prices, and no skill needs it to run.
            and not path.endswith("/CHANGELOG.md") and "/changelog.d/" not in path}
    _apply(tree, _LISTING_EDITS + _NEUTRAL_EDITS)
    if _FACTS in tree or _TRIAL in tree:
        _apply(tree, _OFFER_EDITS)
        facts = json.loads(tree[_FACTS])
        kept = {key: value for key, value in facts.items() if key not in _SOLD_FACTS}
        tree[_FACTS] = (json.dumps({**kept, "about": ABOUT}, indent=2) + "\n").encode()
    return tree


def offers(tree: dict[str, bytes]) -> list[str]:
    """Every StarSling price, free offer or signup step left in the package."""
    found = []
    for path, data in sorted(tree.items()):
        if path.startswith(f"skills/{LEFT_OUT_SKILL}/"):
            found.append(f"{path} is part of {LEFT_OUT_SKILL}, which this package leaves out")
        elif path.endswith(_TEXT):
            for number, line in enumerate(data.decode("utf-8").lower().splitlines(), 1):
                match = _OFFER.search(line) or ("starsling" in line and _PRICE.search(line))
                if match:
                    found.append(f"{path}:{number} has a price or signup offer: {match[0][:60]!r}")
    return found
