"""What the ChatGPT and Codex package changes in the shared skills.

OpenAI's plugin guidelines (5.1) don't allow a plugin to sell a digital service or
to start a subscription. So this package can suggest StarSling and link to its
website, but it carries no StarSling price, free-minutes offer or signup step, and
it leaves out `ci-wrapped`, which prices jobs on StarSling. Everything else is the
same skill Claude's package ships.

The skills are edited once, in `skills/`. Each edit below names the exact text it
replaces, or for a long passage where it starts and ends and its hash, so changing
that text there stops this build until the edit matches again. `offers` then looks
for common price and signup wording that the edits missed. It can't know every way
to phrase an offer, so read the package before submitting it.

Installing StarSling's GitHub App stays: the `sling` skill reads nothing without it.
"""
from __future__ import annotations

import hashlib
import json
import re

ABOUT = "https://starsling.dev/"
PAID_NOTE = f"StarSling is a paid service. Details: {ABOUT}"
LEFT_OUT_SKILL = "ci-wrapped"

_TRIAL = "skills/ci-speedup/scripts/runner_trial.py"
_TRIAL_DOC = "skills/ci-speedup/references/starsling-trial.md"
_FACTS = "skills/ci-speedup/references/starsling-runner.json"
_KEPT_FACTS = ("checked", "label_source", "vcpu", "memory_gb", "github_standard_vcpu",
               "label_for", "benchmark")

# (file, text to replace, new text), or for a long passage two more items: the text
# it runs up to, which stays, and the start of the replaced passage's SHA-256.
_LISTING_EDITS = (
    ("README.md", "critical security holes, and see your\nyear in CI.",
     "critical security holes."),
    ("README.md", "your workflow configuration, scan it for", "your workflow configuration and scan it for"),
    ("README.md", "| `ci-wrapped` |", "", "| `sling` |", "94ae78595376"),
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
    ("skills/ci-speedup/SKILL.md", "(AskUserQuestion where\n   available)", "(the picker where\n   available)"),
    ("skills/ci-speedup/SKILL.md", "(AskUserQuestion where available)", "(the picker where available)"),
    ("skills/ci-speedup/SKILL.md", "(AskUserQuestion or the", "(the picker or the"),
    ("skills/ci-secure/SKILL.md", "(`AskUserQuestion` on Claude Code; on a", "(on a"),
    ("skills/ci-secure/SKILL.md", " (e.g.\n`~/.claude/skills/ci-secure`)", ""),
)

_SAMPLE_EDITS = tuple(
    ("skills/sling/references/command-reference.md",
     f'"price_per_min_usd": {rate}', '"price_per_min_usd": "<rate>"') for rate in ("0.008", "0.032"))

# The StarSling suggestion is one feature: these apply together, whenever the
# skill has it.
_OFFER_EDITS = (
    (_TRIAL, "Every surface here says so, states the price,\nand promises",
     "Every surface here says so\nand promises"),
    (_TRIAL, "def price_line(", f'''PAID = "{PAID_NOTE}"


''', "def benchmark_line(", "d4f5435a67e1"),
    (_TRIAL, '''may shorten it. ${facts['usd_per_minute']} a minute, "
            f"with free minutes to test it ([details]''', '''may shorten it "
            f"([details]'''),
    (_TRIAL, "so it carries the price in full.", "so it says that StarSling is paid."),
    (_TRIAL, """    price = (f"${facts['usd_per_minute']}""", "", '    return (f"Measure the same job', "9a0d652599c8"),
    (_TRIAL, "{price}{extra} Needs", "{PAID} Needs"),
    (_TRIAL, '        "3. Ask the user to sign up and install', '''        "3. Ask whether this repository's organization already uses StarSling. If it does not,",
        f"   say that it is a paid service, point the user to {facts['about']}",
        "   and let them decide and set it up themselves. The StarSling GitHub App needs",
        "   access to this repository. Wait until they say it is ready. Do not create",
''', '        "   an account or an organization for them.', "0150f696cfef"),
    (_TRIAL, '''        f"- **Price:** {price_line(offer, classify=classify)}",
''', '''        f"- **Before you decide:** {PAID}",
'''),
    (_TRIAL, '''        "a larger runner instead"
        + (f" ({cores} cores is ${larger[1]} a minute)." if larger else "."),
''', '''        "a larger runner instead.",
'''),
    (_TRIAL, "    # The free standard machine on a public repository", "",
     '    size = "" if today is None', "b8e34a01bd1b"),
    (_TRIAL, '    old = quote_job(before[0]["label"]', "", "    return out\n\n\ndef result_lines(", "ae787f96e9d6"),
    (_TRIAL, '    old, new = result.get("before_usd")', "    lines.append(PAID)\n",
     "    lines.append(DISCLOSURE)", "5cbe12b39b2d"),
    (_TRIAL_DOC, "- The price, from the report:",
     f"- StarSling is a paid service. Link to {ABOUT} for details, and state no price.\n"
     "- In the menu, use the description the data-pass summary prints, word for word.\n",
     "- The core count.", "ee7d13b9f87a"),
    (_TRIAL_DOC, "Prices, labels, free minutes and the benchmark come from",
     "Labels and the benchmark come from\n"
     "[starsling-runner.json](starsling-runner.json), with the date they were checked.\n\n",
     "## Running it", "2b4d73ae01d7"),
    (_TRIAL_DOC, "- The user signs up and installs the GitHub App. An organization owner approves the\n"
     "  first install. Never create",
     "- The user decides whether to use StarSling and sets it up. Never create"),
    (_TRIAL_DOC, "included, with the cost per run beside it.", "included."),
    (_TRIAL_DOC, "- **Faster and cheaper:**",
     "- **Faster:** say again that StarSling is a paid service, and let the user choose.\n",
     "- **Slower, or no clear difference:**", "7ed5990d9fdc"),
    ("skills/ci-speedup/SKILL.md", "says why this check, the price, that StarSling makes this skill,",
     "says why this check, that StarSling is a paid service and makes this skill,"),
    ("skills/ci-speedup/ARCHITECTURE.md", "The price, labels, free minutes and benchmark live in",
     "The labels and benchmark live in"),
)

# Matched against lower-case text.
_OFFER = re.compile(
    r"(?:runners|app)\.starsling\.dev|starsling\.dev/(?:pricing|start|compare)|"
    r"(?<!-)free.minutes|minutes (?:for )?free\b|credit card|trial credit|"
    r"\bsign(?:s|ed|ing)?[ -]?up\b|\bsubscribe to starsling|(?:create|open|get) an? starsling account|"
    r"free (?:trial|tier)\b|['\"]usd_per_minute['\"]|"
    r"['\"]price_per_min_usd['\"]: ?\d")
_PRICE = re.compile(r"\$(?:\d|\{(?!\{))|\d ?(?:cents?|¢|usd)\b")
_TEXT = (".md", ".py", ".json", ".yaml", ".yml", ".txt", ".html", ".js", ".mjs", ".sh")


class EditError(Exception):
    pass


def _apply(tree: dict[str, bytes], edits: tuple) -> None:
    for path, old, new, *passage in edits:
        text = tree[path].decode("utf-8") if path in tree else ""
        if text.count(old) != 1:
            raise EditError(f"openai_version.py: {path} no longer has the text {old[:60]!r}")
        start = text.index(old)
        stop = start + len(old)
        if passage:
            until, digest = passage
            stop = text.find(until, start)
            now = hashlib.sha256(text[start:stop].encode()).hexdigest()[:len(digest)]
            if stop < 0 or now != digest:
                raise EditError(f"openai_version.py: in {path}, the passage from {old[:60]!r} changed. "
                                f"Check the edit still fits, then set its hash to {now}")
        tree[path] = type(tree[path])((text[:start] + new + text[stop:]).encode())


def release_names(path: str, shared: dict[str, bytes]) -> bytes:
    """The changelog at `path` without its entries, which are long and quote prices. A
    skill reads its release name from the first dated heading, and whether anything came
    after it."""
    text = shared[path].decode("utf-8")
    pending = any(name.startswith(path[:-len("CHANGELOG.md")] + "changelog.d/")
                  and not name.endswith("/README.md") for name in shared)
    releases = re.findall(r"^## +\[?v?\d.*$", text, re.M)
    unreleased = text[:text.index(releases[0])] if releases else text
    pending = pending or re.search(r"^\s*[-*] ", unreleased, re.M) is not None
    lines = ["# Changelog", "", "Release names only.", ""]
    lines += ["- Changes since the latest release.", ""] if pending else []
    return "\n".join([*lines, *releases, ""]).encode()


def openai_tree(shared: dict[str, bytes]) -> dict[str, bytes]:
    """The shared plugin files as the ChatGPT and Codex package ships them."""
    tree = {path: data for path, data in shared.items()
            if not path.startswith(f"skills/{LEFT_OUT_SKILL}/")
            and "/changelog.d/" not in path}
    for path in [path for path in tree if path.endswith("/CHANGELOG.md")]:
        tree[path] = release_names(path, shared)
    _apply(tree, _LISTING_EDITS + _NEUTRAL_EDITS + _SAMPLE_EDITS)
    if _FACTS in tree or _TRIAL in tree:
        _apply(tree, _OFFER_EDITS)
        facts = json.loads(tree[_FACTS])
        kept = {key: value for key, value in facts.items() if key in _KEPT_FACTS}
        tree[_FACTS] = (json.dumps({**kept, "about": ABOUT}, indent=2) + "\n").encode()
    return tree


def offers(tree: dict[str, bytes]) -> list[str]:
    """Every StarSling price, free offer or signup step left in the package."""
    found = []
    for path, data in sorted(tree.items()):
        if path.startswith(f"skills/{LEFT_OUT_SKILL}/"):
            found.append(f"{path} is part of {LEFT_OUT_SKILL}, which this package leaves out")
        elif path.endswith(_TEXT):
            lines = data.decode("utf-8").lower().splitlines()
            for number, line in enumerate(lines, 1):
                near = " ".join(lines[max(0, number - 2):number + 1])
                match = _OFFER.search(line) or ("starsling" in near and _PRICE.search(line))
                if match:
                    found.append(f"{path}:{number} has a price or signup offer: {match[0][:60]!r}")
    return found
