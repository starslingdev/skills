"""Render the ledger as one self-contained HTML page: the shareable card, then the report.

No network requests: fonts are embedded as data URIs, there are no external
scripts, stylesheets or images. Every repo, workflow, job and runner name is
HTML-escaped. The card draws only exact figures and true floors (see
wrapped_counts.display) and estimates marked ~; it never shows a dollar
figure, a person's name or a repo name. The only image is the account's
avatar, embedded as a data: URI the collector checked.
"""
from __future__ import annotations

import re
import base64
import html
import os
from datetime import datetime, timezone
from functools import lru_cache
from typing import Optional

import wrapped_counts as wc
import wrapped_estimate as we
import wrapped_rates as wr
import wrapped_sling as ws

_FONTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "references", "fonts")
# fixed English names, whatever the machine's locale
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
FULL_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
               "October", "November", "December"]
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def re_tags(s: str) -> str:
    """Plain text of a sentence built for the page (chat summary)."""
    return html.unescape(re.sub(r"<[^>]+>", "", s))


def clean_title(value, limit: int = 90) -> str:
    """A PR title as one plain line: control characters dropped, runs of space
    collapsed, cut at `limit` characters with an ellipsis. "" for no title."""
    if not isinstance(value, str):
        return ""
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "\u2026"


def esc(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


@lru_cache(maxsize=None)
def _font(name: str) -> str:
    with open(os.path.join(_FONTS, name), "rb") as fh:
        return base64.b64encode(fh.read()).decode("ascii")


def usd(x: float) -> str:
    if abs(x) >= 1000:
        return f"${x:,.0f}"
    return f"${x:,.2f}"


def pct(x: float) -> str:
    return f"{x * 100:.0f}%"


def minutes(x: float) -> str:
    return f"{x:,.0f}"


def month_label(key: str) -> str:
    return MONTHS[int(key[5:7]) - 1]


def month_name(key: str) -> str:
    """'March' for 2026-03; the key itself when it names no month."""
    try:
        m = int(key[5:7])
    except ValueError:
        return key
    return FULL_MONTHS[m - 1] if len(key) == 7 and key[4] == "-" and 1 <= m <= 12 else key


def whole(fig: wc.Figure) -> Optional[str]:
    """An exact count printed whole; anything else as the card prints it (wc.display)."""
    return f"{fig.value:,}" if fig.evidence == wc.EXACT else wc.display(fig)


# ---------------------------------------------------------------- card ----
_TYPE_WHY = {
    "pull_request": "{n} of your runs came from pull requests.",
    "bots": "{n} of your runs were started by a bot.",
    "scheduled": "{n} of your runs ran on a schedule, with nobody pushing anything.",
    "cancelled": "You hit cancel on {n} runs.",
    "failed": "{n} of your runs went red. You found out fast.",
    "night": "Most of the night, CI was the one awake.",
    "weekend": "Saturdays and Sundays were no break for CI.",
    "volume": "",
}


def _count(text: str, word: str) -> str:
    """A figure and its noun, singular for exactly one ("1 run", "~1 minute")."""
    one = text.split()[-1].strip("~+\u2264").replace(",", "") == "1" if text.strip() else False
    return f"{text} {word if one else word + 's'}"


def _habit_line(c: dict) -> Optional[str]:
    """Failures and cancels in one line, leaving out whichever the CI type already said."""
    key = (c.get("type") or ("",))[0]
    red = wc.display(c["stats"]["failed"]) if key != "failed" and c["stats"]["failed"].value > 0 else None
    stop = wc.display(c["stats"]["cancelled"]) if key != "cancelled" and c["stats"]["cancelled"].value > 0 else None
    if red and stop:
        return f"{_count(red, 'run')} went red, and you hit cancel on {stop} more."
    if red:
        return f"{_count(red, 'run')} went red."
    if stop:
        return f"You hit cancel on {_count(stop, 'run')}."
    return None

SHARE_JS = """(function(){
var post=document.getElementById('post-text'),say=document.getElementById('share-said'),
wrap=document.getElementById('card-wrap');
function tell(m){say.textContent=m;}
var picks=document.querySelectorAll('[data-set-theme]');
function theme(t){if(t!=='dark'&&t!=='bright'){return;}wrap.setAttribute('data-theme',t);
for(var i=0;i<picks.length;i++){picks[i].setAttribute('aria-pressed',String(picks[i].getAttribute('data-set-theme')===t));}}
var q=/[?&]theme=(dark|bright)\\b/.exec(location.search);if(q){theme(q[1]);}
for(var i=0;i<picks.length;i++){picks[i].addEventListener('click',function(){theme(this.getAttribute('data-set-theme'));});}
function reveal(){post.classList.add('shown');tell('Copy failed: the post text is selected below, copy it.');
try{var r=document.createRange();r.selectNodeContents(post);var s=window.getSelection();s.removeAllRanges();
s.addRange(r);}catch(e){}}
document.getElementById('copy-text').addEventListener('click',function(){
var cb=navigator.clipboard;if(!cb||!cb.writeText){reveal();return;}
try{cb.writeText(post.textContent).then(function(){tell('Post text copied.');},reveal);}catch(e){reveal();}});
function el(tag,cls,text){var e=document.createElement(tag);if(cls){e.className=cls;}if(text){e.textContent=text;}return e;}
function go(keep){return function(){(document.fonts?document.fonts.ready:Promise.resolve()).then(function(){shoot(keep);});};}
document.getElementById('copy-img').addEventListener('click',go(false));
document.getElementById('save-img').addEventListener('click',go(true));
function shoot(keep){
var f=el('div','xframe'),st=el('style');if(wrap.getAttribute('data-theme')==='bright'){f.classList.add('xbright');}
st.textContent=document.querySelector('style').textContent+'*{animation:none!important;transition:none!important}';
f.appendChild(st);
var w=wrap.cloneNode(true);w.removeAttribute('id');f.appendChild(w);
f.appendChild(el('span','xsite','starsling.dev/ci-wrapped'));f.appendChild(el('span','xwho',wrap.getAttribute('data-who')));
var svg='<svg xmlns="http://www.w3.org/2000/svg" width="1440" height="1080"><foreignObject width="1440" '+
'height="1080">'+new XMLSerializer().serializeToString(f)+'</foreignObject></svg>';
var img=new Image();
img.onload=function(){var cv=document.createElement('canvas');cv.width=1440;cv.height=1080;
cv.getContext('2d').drawImage(img,0,0);
if(keep){save(cv);return;}
cv.toBlob(function(b){if(!b){tell('Copy failed: screenshot the card instead.');return;}
var done=function(){tell('Copied a 1440x1080 image of the card.');};
if(navigator.clipboard&&window.ClipboardItem){navigator.clipboard.write([new ClipboardItem({'image/png':b})])
.then(done,function(){save(cv);});}else{save(cv);}},'image/png');};
img.onerror=function(){tell('Copy failed: screenshot the card instead.');};
img.src='data:image/svg+xml;charset=utf-8,'+encodeURIComponent(svg);}
function save(cv){var a=document.createElement('a'),nm=['ci-wrapped',(wrap.getAttribute('data-who')||'').replace(/^@/,''),
wrap.getAttribute('data-year'),wrap.getAttribute('data-theme')].filter(Boolean).join('-').toLowerCase().replace(/[^a-z0-9._-]+/g,'-')+'.png';a.download=nm;a.href=cv.toDataURL('image/png');
document.body.appendChild(a);a.click();a.remove();tell('Saved the card as '+nm+' (1440x1080).');}
})();"""


def _sha256(js: str) -> str:
    import hashlib
    return "sha256-" + base64.b64encode(hashlib.sha256(js.encode("utf-8")).digest()).decode("ascii")


import wrapped_story as story  # noqa: E402  (it reads the helpers above)

PAGE_JS = SHARE_JS + "\n" + story.STORY_JS
_SHARE_HASH = _sha256(PAGE_JS)  # the CSP lets this one script run, and no other
THEMES = ("dark", "bright")


def share_text(c: dict, window_label: str) -> str:
    """The prefilled post, in the shape people post verbatim: the PR count, its
    CI cost ("at least" only when the run count is a floor), the power level."""
    p, op = c.get("prs"), c.get("owner_prs")
    shown = op or p  # the PR count the card's PR tile shows: the owner's on an owner's card
    if shown and shown["merged"].value > 0:
        parts = [f"{whole(shown['merged'])} PRs merged" + (f" across @{op['login']}" if op else "")]
        if p and p["merged"].value > 0 and p["per_pr"] and p["per_pr"][0] >= 1:
            mask = c.get("mask")
            # the repo the CI figure counts; a private one is not named
            where = f" on {mask['post']}" if op and mask else (f" on {op['repo']}" if op and op.get("repo") else "")
            parts.append(f"CI{where} ran {per_pr_words(p['per_pr'])} times per PR")
        if c.get("level"):
            parts.append(c["level"])
        return f"My CI Wrapped {window_label}: {', '.join(parts)}. starsling.dev/ci-wrapped"
    runs = wc.display(c["runs"]) or "0"
    t = c.get("type")
    kind = f", {t[1]}" if t else ""
    return f"My CI Wrapped {window_label}: {runs} workflow runs{kind}. starsling.dev/ci-wrapped"


def per_pr_text(pp) -> str:
    """Runs per PR as the card prints it: one decimal under 10, whole above;
    an estimate with ~ (to nearest), a floor with + (rounded down)."""
    v, ev = pp
    if ev == wc.FLOOR:
        n = (int(v * 10) / 10) if v < 10 else int(v)
    else:
        n = round(v, 1) if v < 10 else int(v + 0.5)
    text = f"{n:,.1f}".rstrip("0").rstrip(".") if isinstance(n, float) else f"{n:,}"
    return ("~" if ev == wc.ESTIMATE else "") + text + ("+" if ev == wc.FLOOR else "")


def per_pr_words(pp) -> str:
    """Runs per PR in a sentence: "at least 3.2", "about 12", or the plain figure."""
    pre = {wc.FLOOR: "at least ", wc.ESTIMATE: "about "}.get(pp[1], "")
    return pre + per_pr_text(pp).lstrip("~").rstrip("+")


def _agent_pct(a: dict) -> str:
    """The agent share in words: "Under 1%" when agents opened some PRs but
    under one in a hundred, never "at least 0%"."""
    if a["pct"] <= 0 and a["count"].value > 0:
        return "Under 1%"
    return f"At least {a['pct']}%"


def _top_agent(a: dict) -> str:
    top = a.get("top") or []
    return top[0][0] if top else ""


def _about(x: float) -> str:
    """An estimate for the card: two significant figures, marked with ~."""
    n = max(1, int(x + 0.5))  # under one rounds up to ~1, never ~0
    if n >= 100:
        q = 10 ** (len(str(n)) - 2)
        n = int(round(n / q) * q)
    return f"~{n:,}"


def _mins(m: dict, x: float) -> str:
    """Minutes on the card: exact when sling counted them (`monthly`'s exact), else ~."""
    return f"{int(round(x)):,}" if m.get("exact") else _about(x)


def _num(text: str) -> str:
    """A tile's number: a trailing + (a floor) and a leading ~ (an estimate)
    set smaller, so the digits carry the tile."""
    out = esc(text)
    if text.startswith("~"):
        out = f'<i class="mk">~</i>{esc(text[1:])}'
    if text.endswith("+"):
        out = out[:-1] + '<i class="mk">+</i>'
    return out


def _spark(series: list, partial: set, label: str) -> str:
    """Monthly bars inside the hero tile, scaled to the busiest month; a month
    still in progress is drawn hollow, a floor month dimmed."""
    if not series or not any(f.value for _, f in series):
        return ""
    top = max(f.value for _, f in series) or 1
    bars = []
    for i, (m, f) in enumerate(series):
        cls = "sb" + (" so" if m in partial else "") + (" fl" if f.evidence == wc.FLOOR else "")
        cls += " pk" if f.value == top else ""
        # data-driven: --h is the month's share of the busiest month, --d its stagger
        bars.append(f'<i class="{cls}" style="--h:{max(0.04, f.value / top):.3f};--d:{120 + i * 35}ms" '
                    f'title="{esc(month_label(m))}: {esc(wc.display(f) or "0")}"></i>')
    return f'<div class="spark" role="img" aria-label="{esc(label)}">{"".join(bars)}</div>'


DOT_COLS, DOT_ROWS = 4, 5


def _dots(c: dict, rtag: Optional[str] = None) -> str:
    """The bottom pattern: CI runs per month as a chip grid, 20 cells a month,
    lit in proportion to the busiest month (bottom row first), busier months
    brighter. Per month
    because that is the finest grain every run is counted at: the start times
    the sampler lists cover a page of each month, not every day."""
    strip = c.get("strip")
    if not strip or not any(f.value for _, f in strip):
        return ""
    top = max(f.value for _, f in strip) or 1
    cells = DOT_COLS * DOT_ROWS
    months = []
    for m, f in strip:
        lit = 0 if f.value <= 0 else max(1, -(-cells * f.value // top))  # ceiling: any run lights a dot
        kind = (" so" if m in c.get("partial", ()) else "") + (" fl" if f.evidence == wc.FLOOR else "")
        kind += " nl" if f.evidence == wc.EXCLUDED else ""  # before GitHub's run listing starts: not drawn as 0
        kind += " pk" if f.value == top else ""
        dots = []
        for r in range(DOT_ROWS):
            for col_ in range(DOT_COLS):
                rank = (DOT_ROWS - 1 - r) * DOT_COLS + col_
                dots.append('<i class="on"></i>' if rank < lit else "<i></i>")
        n = "not listed by GitHub" if f.evidence == wc.EXCLUDED else f"{wc.display(f) or '0'} runs"
        # data-driven: --i is the month's share of the busiest month, so busier chips glow brighter
        months.append(f'<div class="mo{kind}" title="{esc(month_label(m))}: {esc(n)}" '
                      f'style="--i:{f.value / top:.3f}">'
                      f'<div class="dg">{"".join(dots)}</div><span>{esc(month_label(m)[0])}</span></div>')
    lab = "CI runs by month" + (f" · {esc(rtag)}" if rtag else "")
    return (f'<div class="dots"><span class="lab">{lab}</span>'
            f'<div class="dgrid" role="img" aria-label="CI runs per month">{"".join(months)}</div></div>')


def _month_tag(m: str, months: list) -> str:
    """A month's short name, with its year when the window spans two years."""
    years = {k[:4] for k in months or ()}
    return f"{month_label(m)} {m[:4]}" if len(years) > 1 else month_label(m)


def _partial_text(c: dict) -> str:
    """The partial months for the card's note: the window's first month "in
    part" (it has ended), its last "so far"."""
    shown = c.get("months_shown") or sorted(c.get("partial", ()))
    out = []
    for m in sorted(c.get("partial", ())):
        when = "in part" if shown and m == shown[0] and m != shown[-1] else "so far"
        out.append(f", {_month_tag(m, shown)} {when}")
    return "".join(out)


def _opened_text(p: dict) -> str:
    return whole(p["opened"])


def _merged_text(p: dict) -> str:
    """Merged PRs as the card prints them: an exact count whole, a floor with +."""
    return whole(p["merged"]) or "0"


def _agent_tile(p: dict) -> dict:
    """PRs opened by coding agents: a floor (an agent with no marker counts as
    a person), so it carries a +; the top agent under it. The pill already
    gives the share. Without an exact merged count, the share alone."""
    a = p["agents"]
    top = _top_agent(a)
    sub = f"top: {top}" if top else ""
    if p["merged"].evidence != wc.EXACT:
        return _tile("PRs by coding agents", f"{a['pct']}%+", sub, span=4)
    return _tile("PRs by coding agents", f"{a['count'].value:,}+", sub, span=4)


# The card's habit line: one dry, true fact about how the CI behaves. Each
# candidate is a counted figure (exact or a labelled floor) with the share of
# the runs that makes it notable; the one that clears its bar by the most wins.
HABITS = [  # (key, share of the runs that makes it worth a line, sentence)
    ("cancelled", 0.04, "{n} runs were cancelled mid-flight."),
    ("failed", 0.06, "{n} runs went red."),
    ("scheduled", 0.05, "{n} runs started on a schedule, with nobody pushing anything."),
    ("bots", 0.05, "Bots started {n} runs without being asked."),
]


def habit(c: dict, skip: tuple = ()) -> Optional[str]:
    """The most striking habit, or None: the candidate whose share of the
    runs clears its bar by the most. Counts are shown as counted (a floor
    keeps its +); nothing is estimated."""
    runs = c.get("runs")
    if not runs or not runs.drawable:
        return None
    best = None
    for key, bar, text in HABITS:
        if key in skip:  # already a tile on this card
            continue
        fig = c["bots"] if key == "bots" else (c.get("stats") or {}).get(key)
        if not fig or not fig.drawable or not wc.display(fig):
            continue
        lift = fig.value / runs.value / bar
        if lift >= 1 and (best is None or lift > best[0]):
            best = (lift, text.format(n=wc.display(fig)))
    return best[1] if best else None


def _a_month(c: dict) -> str:
    """'a month', or 'a month since July' when the averages start late."""
    since = (c.get("prs") or {}).get("since")
    return f"a month since {month_name(since)}" if since else "a month"


def _tile(label: str, value: str, sub: str = "", span: int = 2, extra: str = "", cls: str = "",
          key: str = "") -> dict:
    """A tile; `key` names what it counts, for layout and the habit line (never its label text)."""
    return {"label": label, "value": value, "sub": sub, "span": span, "extra": extra, "cls": cls, "key": key}


def _in_year(label: str, window_label: str) -> str:
    """'CI runs in 2026' for a calendar year; the bare label for any other window."""
    return f"{label} in {window_label}" if window_label.isdigit() else label


def _fit(pool: list, rows: int = 2, width: int = 6) -> list:
    """Lay tiles into `rows` rows of `width` columns in priority order: each row
    takes the earliest tiles that still fit it, so a tile too wide for one
    row's gap leads the next. A row left short widens its last tile. What does
    not fit is dropped, never squeezed."""
    out, left = [], [dict(t) for t in pool]
    while left and len(out) < rows:
        row, used = [], 0
        for t in left:
            if used + t["span"] <= width:
                row.append(t)
                used += t["span"]
        if not row:
            break
        left = [t for t in left if not any(t is r for r in row)]
        row[-1]["base_span"] = row[-1]["span"]
        row[-1]["span"] += width - used
        out.append(row)
    return out


WF_MAX, WF_ONE_LINE = 44, 16  # a workflow name: longest kept, longest set on one line


def _workflow_tile(c: dict) -> Optional[dict]:
    best = c.get("best")
    if not best or best[0] != "workflow":
        return None
    text, short = wc.display(best[1]), safe_name(best[2])
    if not text or not short:
        return None  # the card names no amounts, people or paths: only the handle
    value = f"“{short}”"
    if len(value) <= WF_ONE_LINE:
        return _tile("Top workflow", value, _count(text, "run"), cls="wf")
    # a long name wraps onto two lines, sized to the longer one, rather than shrinking on one
    words = value.split(" ")
    cut = min(range(1, len(words)), key=lambda i: max(len(" ".join(words[:i])), len(" ".join(words[i:]))),
              default=None)
    if cut is None:
        lines = [value]
    else:
        lines = [" ".join(words[:cut]), " ".join(words[cut:])]
    t = _tile("Top workflow", value, _count(text, "run"), span=3, cls="wf wrap")
    t["fit"] = max(lines, key=len)
    t["raw"] = "<br>".join(esc(x) for x in lines)  # the break falls where the two lines balance
    return t


WF_PATH = re.compile(r"\.github/workflows/([^/]+\.ya?ml)")


def _file_name(name):
    """A workflow file with no `name:` line is named by its path,
    ".github/workflows/go.yml": show its file name, "go.yml"."""
    m = WF_PATH.fullmatch(name) if isinstance(name, str) else None
    return m.group(1) if m else name


def safe_name(name) -> Optional[str]:
    """A workflow or job name the shareable surfaces may show: none carrying an
    amount, an @-handle, a URL or an owner/repo path (the card's own rule).
    A workflow GitHub names by its file path shows its file name (`_file_name`)."""
    name = _file_name(name)
    if not name or re.search(r"[$€£¥@]|https?:|\w/\w", str(name)):
        return None
    name = str(name)
    return name if len(name) <= WF_MAX else name[:WF_MAX - 1].rstrip() + "…"


def day_long(iso: str) -> str:
    """'12 March' for 2026-03-12."""
    d = datetime.fromisoformat(iso)
    return f"{d.day} {FULL_MONTHS[d.month - 1]}"


def day_short(iso: str) -> str:
    d = datetime.fromisoformat(iso)
    return f"{MONTHS[d.month - 1]} {d.day}"


def cap(text: str) -> str:
    """The first letter capitalised, the rest as written ("PRs" stays "PRs")."""
    return text[:1].upper() + text[1:]

def dur(seconds: float) -> str:
    """A duration in plain words, whole units: '2h 14m', '38 min', '45 sec'."""
    s = int(round(seconds))
    if s >= 3600:
        h, m = divmod(s // 60, 60)
        return f"{h}h {m}m" if m else f"{h}h"
    if s >= 60:
        return f"{int(round(s / 60))} min"
    return f"{max(1, s)} sec"


def about_pct(x: float) -> str:
    """A share from a sample, for a figure: '~12%' ('under 1%' below one)."""
    n = int(round(x * 100))
    return "~" + (f"{n}%" if n >= 1 else "<1%")


def about_hours(h: float) -> str:
    """A median time from a sample, for a figure: '~6.5' hours, '~40' minutes under an hour."""
    if h < 1:
        return f"~{max(1, int(round(h * 60)))}"
    return f"~{h:.1f}" if h < 10 else f"~{int(round(h)):,}"


def hours_unit(h: float) -> str:
    return "minutes" if h < 1 else ("hour" if round(h, 1) == 1 else "hours")


EVENT_WORDS = {"pull_request": "pull requests", "push": "pushes", "issue_comment": "comments on PRs and issues",
               "pull_request_review": "PR reviews", "schedule": "a schedule",
               "workflow_dispatch": "someone pressing Run", "workflow_run": "other workflows finishing",
               "merge_group": "the merge queue", "dynamic": "GitHub itself (Dependabot, Copilot and the like)",
               "other": "everything else"}


def share_words(x: float) -> str:
    """A share for a sentence: "under 1%" rather than "0%"."""
    return "under 1%" if 0 < x < 0.005 else pct(x)


def about_share(x: float) -> str:
    """An estimated share for a sentence: "about 19%", or "under 1%" (never "about under 1%")."""
    return share_words(x) if 0 < x < 0.005 else "about " + share_words(x)


# The top counted day's name: "Busiest day" only when every week of the window was
# counted exactly (so no busier day can hide); otherwise this. One place to change it.
DAY_FOUND_LABEL = "Biggest day we found"
DAY_BUSIEST_LABEL = "Busiest day"


def day_label(bd: dict) -> str:
    """The top counted day's name, capitalised: DAY_BUSIEST_LABEL or DAY_FOUND_LABEL."""
    return DAY_BUSIEST_LABEL if bd.get("weeks_exact") else DAY_FOUND_LABEL


def day_words(bd: dict) -> str:
    """The same name inside a sentence: 'busiest day' or 'biggest day we found'."""
    lab = day_label(bd)
    return lab[0].lower() + lab[1:]


def _busiest_day_tile(bd: dict) -> dict:
    """The busiest day on the card: its exact run count, the date under the metric."""
    sub = day_short(bd["day"])
    return _tile(f"Runs on {day_words(bd)}", f"{bd['value']:,}", sub, span=3)


def _busiest_day_note(bd: dict) -> str:
    """How the busiest day was found, in plain words."""
    tz = bd.get('tz_label') or bd['tz']
    if bd.get("method") == "run-numbers":
        return (f"Counted exactly, midnight to midnight in {tz} time. The year has too many runs to "
                "count every week, so its days were first ranked by how far each workflow's run numbers moved "
                f"between a few dozen points of the year, then the top {bd['exact_of']} counted exactly; the "
                "largest of those. A day whose runs the run numbers hide can still be busier.")
    if bd.get("weeks_ranked") is not None:
        weeks = bd["weeks_ranked"]
        if bd.get("weeks_exact"):
            return (f"Counted exactly, midnight to midnight in {tz} time: each of the year's {weeks} "
                    f"weeks counted exactly, then the busiest stretch split day by day ({bd['exact_of']} single "
                    "days counted) until one day was larger than any stretch left: no other day can beat it.")
        return (f"Counted exactly, midnight to midnight in {tz} time: the year's {weeks} weeks "
                f"ranked by their runs, then {bd['exact_of']} days of the top weeks counted exactly; the "
                "largest of those.")
    return (f"Counted exactly, midnight to midnight in {tz} time: the busiest of the "
            f"{bd['exact_of']} likeliest days counted. A busier day may hide in a month the "
            "sampled run listings saw little of.")


def _bento(c: dict, window_label: str) -> tuple:
    """(hero, side, rows): the hero tile and the tile beside it, then two rows
    of tiles in priority order."""
    p = c.get("prs")
    runs = wc.display(c["runs"])
    wf = _workflow_tile(c)
    busiest = None
    if c.get("busiest") and c["busiest"][1].value > 0 and wc.display(c["busiest"][1]):
        busiest = _tile("Busiest month", month_label(c["busiest"][0]), _count(wc.display(c['busiest'][1]), "run"))
    day = _busiest_day_tile(c["busiest_day"]) if c.get("busiest_day") else None
    # an exact zero is a figure too: a PR count with no CI at all still has its CI beside it
    runs_text = runs or ("0" if c["runs"].evidence == wc.EXACT else None)
    runs_tile = _tile(_in_year("CI runs", window_label), runs_text, key="runs") if runs_text else None
    # the owner's every repo when they were counted (the card's title); every other tile, this repo
    op = c.get("owner_prs")
    if (p and p["merged"].value > 0) or op:
        hp = op or p
        merged = _merged_text(hp)
        # the year's total leads, exact; the month average is its subline
        sub = [f"{hp['per_month']:,} {'a month' if op else _a_month(c)}"] if hp.get("per_month") else []
        if hp.get("opened") and hp["opened"].value > 0 and wc.display(hp["opened"]):
            sub.append(f"{_opened_text(hp)} opened")
        hero = _tile(_in_year("PRs merged", window_label), merged, " · ".join(sub))
        hero["extra"] = _spark(hp["months"], c.get("partial", set()), "merged PRs per month")
        m = c.get("monthly") or {}
        # beside the year's PRs, the year's CI minutes (the month average under it, as under the PRs);
        # runs per PR leads the row below. Without minutes, runs per PR takes the right half.
        per_pr = (_tile("CI runs per PR", per_pr_text(p["per_pr"]), "for every merged PR", key="per_pr")
                  if p and p["per_pr"] and p["per_pr"][0] >= 1 else None)
        side = None
        if m.get("minutes_total"):
            side = _tile(_in_year("CI minutes", window_label), _mins(m, m["minutes_total"]),
                         f"{_mins(m, m['minutes'])} {_a_month(c)}", key="minutes")
        pool = []
        if side is None:
            side = per_pr
        elif per_pr:
            pool.append(per_pr)
        w = c.get("wait")
        if w:
            num, unit = _wait_text(w["hours"]).split(" ", 1)
            pool.append(_tile("PR wait on CI", "~" + num, f"{unit} per PR"))
        if m.get("minutes") and not m.get("minutes_total"):
            pool.append(_tile("Runner minutes", _mins(m, m["minutes"]), _a_month(c), key="runner_minutes"))
        a = (p or {}).get("agents")
        if a and a["count"].value > 0:
            pool.append(_agent_tile(p))
        # the year's CI runs before the busiest day and month: a full card drops those first
        pool += [t for t in (wf, runs_tile, day, busiest) if t]
        if side is None:  # the PR count never stands alone: the year's CI runs sit beside it
            side = runs_tile
            pool = [t for t in pool if t is not side]
    else:
        # a total that was not read is "not read", never a zero
        hero = _tile(_in_year("CI runs", window_label), runs_text or "Not read")
        side = busiest
        stats = c["stats"]
        pool = [t for t in (wf, day) if t]
        for key, lab in (("failed", "Runs went red"), ("cancelled", "Runs cancelled"),
                         ("scheduled", "Scheduled runs")):
            text = wc.display(stats[key]) if stats[key].value > 0 else None
            if text:
                pool.append(_tile(lab, text, key=key))
    rows = _fit(pool)
    if side and side["key"] == "per_pr" and rows:
        rows[0] = _to_right(rows[0], "runner_minutes")  # minutes sit at the right end, under it
    return hero, side, rows


def _to_right(row: list, key: str) -> list:
    """Move the tile keyed `key` to the row's right end, keeping each tile's
    own width and widening the new last tile if the row was short."""
    hit = next((t for t in row if t["key"] == key), None)
    if hit is None or row[-1] is hit:
        return row
    width = sum(t["span"] for t in row)
    widened = row[-1]
    widened["span"] = widened.get("base_span", widened["span"])
    out = [t for t in row if t is not hit] + [hit]
    out[-1]["span"] += width - sum(t["span"] for t in out)
    return out


TONES_ROW = (("c", "d", "e"), ("f", "g", "h"))


# Usable width of a tile's number, in design pixels, by column span; and the
# largest size each kind of tile sets its number at.
NUM_WIDTH = {2: 172, 3: 280, 4: 390, 6: 616}
NUM_MAX = {"hero": 112, "side": 88, "tile": 46}


NUM_WIDTH_BESIDE_BARS = 250
NUM_MAX_ABOVE_BARS = 84
NUM_MAX_WRAPPED = 24  # two lines, the metric under them and the run count fit a 133px row tile


def _num_size(text: str, span: int, kind: str, width: Optional[int] = None) -> int:
    """A font size (design pixels) at which `text` fits its tile on one line,
    so a number is never cut or ellipsized: a hidden + would break the floor
    rule. Afacad's bold figures run about 0.52em; the small marks (+ ~ ≤)
    and spaces about 0.2em."""
    small = sum(1 for ch in text if ch in "+~≤ ")
    ems = 0.52 * (len(text) - small) + 0.2 * small
    fit = (width or NUM_WIDTH.get(span, 172)) / ems if ems else NUM_MAX[kind]
    return int(min(NUM_MAX[kind], fit))


def _tile_html(t: dict, tone: str, n: int, hero: bool = False, fs: Optional[int] = None,
               rtag: Optional[str] = None) -> str:
    sub = f'<span class="sub">{esc(t["sub"])}</span>' if t["sub"] else ""
    kind = "hero" if hero else ("side" if "side" in t["cls"].split() else "tile")
    # the hero's bars take the right of its tile, so its number has the left
    fs = fs or _num_size(t.get("fit") or t["value"], t["span"], kind,
                         NUM_WIDTH_BESIDE_BARS if 'class="spark"' in t["extra"] else None)
    if "wrap" in t["cls"].split():
        fs = min(fs, NUM_MAX_WRAPPED)  # two lines share the height one number has
    num = t.get("raw") or _num(t["value"])
    rt = bool(rtag)
    # the metric's name sits right under its number, large: what the number counts is never a guess
    return (f'<div class="tile s{t["span"]} t-{tone}{" hero" if hero else ""}'
            f'{(" " + t["cls"]) if t["cls"] else ""}"><span class="hl{" rt" if rt else ""}">'
            # on an owner's card, the tiles that count this repo alone name it in their corner
            + (f'<span class="rtag">{esc(rtag)}</span>' if rt else "") +
            f'<span class="n">{n:02d}</span></span>'
            # data-driven: --fs is the number's size, fitted to its tile
            f'<b class="num" style="--fs:{fs}">{num}</b><span class="metric">{esc(t["label"])}</span>'
            f'{sub}{t["extra"]}</div>')


def _avatar(ledger_account: dict, handle: Optional[str]) -> str:
    """The org's avatar, embedded as a checked data: URI; else a monogram."""
    uri = ledger_account.get("avatar") if handle else None
    if isinstance(uri, str) and re.fullmatch(r"data:image/(png|jpeg|gif);base64,[A-Za-z0-9+/]+={0,2}", uri):
        return f'<img class="av" src="{uri}" alt="">'
    letter = (handle or "CI")[:1].upper() if handle else "CI"
    return f'<span class="av mono" aria-hidden="true">{esc(letter)}</span>'


def _pill(c: dict) -> str:
    """The hook beside the handle: merged PRs and the agent share, both as
    counted. A fact, never a rank; a published "Top X%" could take its place
    later, a made-up one never."""
    p = c.get("prs")
    if p and p["merged"].value > 0:
        text = _count(_merged_text(p), "PR")
        if p.get("agents") and p["agents"]["count"].value > 0:
            share = p["agents"]["pct"]
            text += f" · {share}%+ by agents" if share >= 1 else " · under 1% by agents"
    else:
        runs = wc.display(c["runs"])
        if not runs:
            return ""
        text = _count(runs, "CI run")
    return f'<span class="pill" data-pill="hook">{esc(text)}</span>'


def repo_mask(ledger: dict, anonymous: bool = False) -> Optional[dict]:
    """What a private repo is called wherever a person may post it: never its name,
    only its owner. "Busiest repo in @owner" when the ask's busiest pick made the card
    (or the owner had one active repo), else "A repo in @owner". None for a public repo
    and on an anonymous card, whose header names no one (the report below it masks
    the repo either way: `render_report`)."""
    rows = ledger.get("repos") or []
    if anonymous or len(rows) != 1 or not rows[0].get("private") or "/" not in (rows[0].get("full_name") or ""):
        return None
    owner = rows[0]["full_name"].split("/", 1)[0]
    busiest = bool(ledger.get("busiest"))
    return {"owner": owner, "who": f"@{owner}",
            "long": f"{'Busiest repo' if busiest else 'A repo'} in @{owner}",
            "tag": "busiest repo" if busiest else "private repo",
            "post": "its busiest repo" if busiest else "one of its repos"}


def shown_handle(ledger: dict, anonymous: bool = False) -> Optional[str]:
    """The handle the page's title and file carry: the repo, or @owner for a private one."""
    if anonymous:
        return None
    mask = repo_mask(ledger)
    return mask["who"] if mask else _page_handle(ledger)


def _page_handle(ledger: dict) -> str:
    """Who the page is for: the repo (owner/name)."""
    rows = ledger.get("repos") or []
    if rows and rows[0].get("full_name"):
        return rows[0]["full_name"]
    return ledger["account"]["name"]


def render_card(c: dict, handle: Optional[str], window_label: str, account: Optional[dict] = None,
                theme: str = "dark") -> str:
    """The shareable card: the wordmark, a header (avatar, handle, a factual
    pill), numbered hairline panels, a power-level row on a hairline, and a
    chip grid of CI runs per month. Every figure is exact, a floor marked +, or an estimate marked ~."""
    account = account or {}
    hero, side, rows = _bento(c, window_label)
    # an owner's card: the owner leads the header and the PR tile; the tiles that count
    # this repo alone carry its name in their corner; the header names only the owner
    op = c.get("owner_prs") if handle and "/" in handle else None
    mask = c.get("mask")
    rtag = (mask["tag"] if mask else handle.split("/", 1)[1]) if op else None
    if side and side["key"] in ("per_pr", "minutes"):
        # PRs and their CI carry equal weight: two halves, one number size
        hero, side = dict(hero, span=3), dict(side, span=3)
        fs = min(_num_size(t["value"], 3, "hero") for t in (hero, side))
        if 'class="spark"' in hero["extra"]:
            fs = min(fs, NUM_MAX_ABOVE_BARS)  # the month bars take a strip under the PRs
        tiles = [_tile_html(hero, "a", 1, hero=True, fs=fs),
                 _tile_html(side, "b", 2, hero=True, fs=fs, rtag=rtag)]
    else:
        hero = dict(hero, span=4 if side else 6)
        if side:
            side = dict(side, cls=(side["cls"] + " side").strip())
        tiles = ([_tile_html(hero, "a", 1, hero=True)]
                 + ([_tile_html(side, "b", 2, rtag=rtag)] if side else []))
    for r, row in enumerate(rows):
        for i, t in enumerate(row):
            tiles.append(_tile_html(t, TONES_ROW[r][i % 3], len(tiles) + 1, rtag=rtag))
    if c.get("level"):
        level = f'<div class="level"><b class="lvl">{esc(c["level"])}</b><span class="metric">Power level</span></div>'
    elif c.get("type"):
        level = f'<div class="level"><b class="lvl">{esc(c["type"][1])}</b><span class="metric">CI type</span></div>'
    else:
        level = ""
    line = habit(c, tuple(t["key"] for row in rows for t in row if t["key"] in ("failed", "cancelled", "scheduled")))
    hab = f'<p class="habit"><span class="lab">Habit</span><span>{esc(line)}</span></p>' if line else ""
    shown = "".join(tiles) + level + hab
    notes = []
    if "+" in re_tags(shown) or any(
            f.evidence == wc.FLOOR for _, f in (c.get("strip") or [])):
        notes.append("+ means at least: GitHub caps its counts, and long counts are rounded down.")
    if "\u2264" in shown:
        notes.append("\u2264 means at most.")
    if "<i class=\"mk\">~" in shown:
        notes.append("~ means about, scaled from sampled runs.")
    dots = _dots(c, rtag)
    spark = "class=\"spark\"" in shown
    if dots or spark:
        what = "Bars and dots: each" if dots and spark else ("Dots:" if dots else "Bars:")
        notes.append(f"{what} scaled to its own busiest month"
                     + _partial_text(c) + ".")
    if dots and c.get("history_from"):
        notes.append(f"GitHub lists runs from {month_name(c['history_from'])}; earlier months are not listed.")
    year = window_label if window_label.isdigit() else ""
    who = (mask["who"] if mask else handle if "/" in handle else f"@{handle}") if handle else "Our CI year"
    title = op["login"] if op else who
    # data-driven: --hs is the handle's size, set down so a long handle fits beside the avatar
    hs = int(min(48, 540 / (0.55 * len(title))))
    theme = theme if theme in THEMES else "dark"
    return f"""
<div class="card-wrap" id="card-wrap" data-theme="{theme}" data-year="{esc(year)}" data-who="{esc(who) if handle else ''}">
<section class="card" id="card" aria-label="CI year card">
  <div class="top"><span class="wordmark">CI Wrapped</span></div>
  <header class="hd"><span class="avw">{_avatar(account, handle)}</span><div class="ttl"><h1 style="--hs:{hs}">{esc(title)}</h1>
  {"" if op else f'<p class="id">{_pill(c)}</p>'}</div></header>
  <div class="bento">{"".join(tiles)}</div>
  {level}
  {hab}
  {dots}
  <p class="notes">{" ".join(f"<span>{esc(n)}</span>" for n in notes)}</p>
  <footer class="ft"><span class="site">starsling.dev/ci-wrapped</span><span class="pw">Powered by<span class="pwl">{LOGO_INLINE}StarSling</span></span></footer>
</section>
</div>"""


# -------------------------------------------------------------- report ----
def _sampled(est: dict, runs_text: Optional[str], scaled: bool) -> str:
    """How far the sample reaches: every month, or a share of the runs."""
    n = est["sampled_runs"]
    if est["coverage"] >= 0.995:
        if scaled and runs_text:
            return f"{n} sampled runs across every month, scaled to all {runs_text} runs"
        return f"{n} runs sampled across every month"
    held = f"the months that hold {pct(est['coverage'])} of the window's runs"
    return f"{n} runs sampled from {held}" + (", scaled to those runs" if scaled else "")


def _range(head: dict) -> str:
    """The bootstrap range, once the direction is settled (see _undecided)."""
    r = head.get("range")
    if not r or r[0] < 0 < r[1]:
        return ""
    lo, hi = sorted((abs(r[0]), abs(r[1])))
    parts = []
    if pct(lo) != pct(hi):
        parts.append(f"between {pct(lo)} and {pct(hi)} {'less' if r[0] >= 0 else 'more'}")
    for label, key in (("the cost on your current runners", "current_range"), ("StarSling's", "starsling_range")):
        d = head.get(key)
        if d and usd(d[0]) != usd(d[1]):
            parts.append(f"{label} between {usd(d[0])} and {usd(d[1])}")
    if not parts:
        return ""
    return " Redrawing the sample puts it " + (", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1
                                                else parts[0]) + "."


def _undecided(head: dict) -> bool:
    r = head.get("range")
    return bool(r) and r[0] < 0 < r[1]


def money_sentence(head: dict, est: dict, runs_text: Optional[str] = None) -> str:
    """The lead money line, for a saving or for StarSling costing more. When
    redrawing the sample leaves the direction open, it says so and claims none."""
    if _undecided(head):
        lo, hi = head["range"]
        what = f'an estimated {usd(est["current_net"])} on your current runners'
        return (f'From {_sampled(est, runs_text, True)}, this sample cannot tell whether '
                f'StarSling would cost less or more than {what}: redrawing it gives anything from {pct(abs(lo))} '
                f'more to {pct(hi)} less.')
    if abs(head.get("pct") or 0) < 0.005 or est.get("current_net", 0) < 0.005:
        return (f'<b>About the same</b> on StarSling: about {usd(est["current_net"])} now against about '
                f'{usd(est["starsling"])}, from {_sampled(est, runs_text, True)}.')
    word = "less" if head["pct"] > 0 else "more"
    bound = ("at least " if head["pct"] > 0 else "at most ") if est.get("free_pooled") else ""
    line = (f'<b>{bound}{pct(abs(head["pct"]))}</b> {word} on StarSling: about {usd(est["current_net"])} on your current runners '
            f'against about {usd(est["starsling"])}, estimated from {_sampled(est, runs_text, True)}.' + _range(head))
    if est.get("free_pooled"):
        line += (" The month-by-month split of the runs is unknown, so monthly allowances are credited as if "
                 "every month used all of its allowance, which keeps the saving at its smallest.")
    return line


def _provider_table(name: str, rows: list, dollars: bool = True) -> str:
    """Under the coverage bar (`dollars` False) the table shows minutes only."""
    body = []
    for r in rows:
        cur = usd(r["current"]) if r["priced"] else "not priced"
        ss = usd(r["starsling"]) if (r["priced"] and r["on_starsling"]) else (
            "same as now" if r["priced"] else "not priced")
        money = f"<td>{esc(cur)}</td><td>{esc(ss)}</td>" if dollars else ""
        body.append(f"<tr><td>{esc(r['runner_type'])}</td><td>{minutes(r['runtime_min'])}</td>"
                    f"<td>{minutes(r['billed_min'])}</td>{money}</tr>")
    head = "<th>Cost</th><th>On StarSling</th>" if dollars else ""
    return (f"<h3>{esc(name)}</h3><table><thead><tr><th>Runner type</th><th>Runtime min</th>"
            f"<th>Billable min</th>{head}</tr></thead><tbody>"
            + "".join(body) + "</tbody></table>")


def _wait_text(hours: float) -> str:
    """Under an hour in whole minutes; otherwise hours to one decimal."""
    if hours < 1:
        m = max(1, round(hours * 60))
        return _count(str(m), "minute")
    return f"{hours:,.1f} hours"


def _cell(fig) -> str:
    """A month-table cell: an exact count whole (the column then adds up to the
    exact total above it), anything else as the card prints it, and a dash for
    a month with no count."""
    if fig is None:
        return "–"
    return whole(fig) or "–"


def _prs_section(ledger: dict, c: dict) -> str:
    """PRs and CI: merged PRs and CI runs by month, runs per PR, the agent
    share, the wait estimate, and the CI habits the card leaves off."""
    p = c.get("prs")
    out = ["<h2>PRs and CI</h2>"]
    if p:
        # an exact count prints whole here, as on the card: the floor rounding is for capped counts
        merged = whole(p["merged"])
        line = f"{esc(merged)} pull requests merged"
        if p.get("opened") and wc.display(p["opened"]):
            line += f" ({esc(_opened_text(p))} opened)"
        if p["per_pr"]:
            ev = p["per_pr"][1]
            how = ("pull-request-triggered runs over merged PRs" if ev != wc.ESTIMATE else
                   "the runs counted each month times the share of sampled runs a pull request started, "
                   "over merged PRs" + (f", over the full months after {month_name(c['history_from'])}"
                                        if c.get("history_from") else ""))
            line += f"; CI ran {per_pr_words(p['per_pr'])} pull-request runs per merged PR ({how})"
        out.append(f"<p>{line}.</p>")
        runs = dict(c["strip"] or [])
        opened = dict(p.get("opened_months") or [])
        op = c.get("owner_prs")
        if op:
            out.append(f"<p>The card's PR tile and the story's PR screen count every repo of "
                       f"@{esc(op['login'])} that this login can see: {esc(_merged_text(op))} PRs merged and "
                       f"{esc(_opened_text(op))} opened, from the same GitHub searches over "
                       f"<code>{esc(op.get('scope') or 'org')}:{esc(op['login'])}</code>. "
                       "Every other figure counts this repo.</p>")
        o_merged, o_opened = dict(op["months"]) if op else {}, dict(op["opened_months"]) if op else {}
        rows = []
        for m, pf in p["months"]:
            rf = runs.get(m)
            so_far = " (in part)" if m in c.get("partial", ()) and m == p["months"][0][0] and len(p["months"]) > 1 else (
                " (so far)" if m in c.get("partial", ()) else "")
            of = opened.get(m)
            org = f"<td>{esc(_cell(o_opened.get(m)))}</td><td>{esc(_cell(o_merged.get(m)))}</td>" if op else ""
            rows.append(f"<tr><td>{esc(_month_tag(m, [k for k, _ in p['months']]))}{so_far}</td>"
                        f"<td>{esc(_cell(of))}</td><td>{esc(_cell(pf))}</td>{org}<td>{esc(_cell(rf))}</td></tr>")
        org_head = (f"<th>@{esc(op['login'])} PRs opened</th><th>@{esc(op['login'])} PRs merged</th>" if op else "")
        out.append('<div class="table-scroll"><table><thead><tr><th>Month</th><th>PRs opened</th><th>PRs merged</th>'
                   f'{org_head}<th>CI runs</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table></div>")
        out.append('<p class="small">CI runs here are every run in the month, whatever started it.</p>')
        if p["agents"]:
            a = p["agents"]
            sig = ledger.get("prs", {}).get("signals") or {}
            apps = ", ".join(f"app/{x}" for x in sig.get("apps", []))
            heads = ", ".join(sig.get("branches", []))
            on_branch = f", on a branch named {esc(heads)}\u2026" if heads else ""
            out.append(f'<p>{_agent_pct(a)} of merged PRs ({esc(wc.display(a["count"]))}) were opened with a '
                       f'coding agent: opened by one of {esc(apps)}{on_branch}, or carrying Claude Code\'s '
                       f'\u201c{esc(sig.get("body", ""))}\u201d footer. An agent that opens PRs under a '
                       "person's account without a marker is counted as a person.</p>")
            if a.get("top"):
                out.append("<h3>Top AI contributors</h3><table class=\"kv\"><tbody>" + "".join(
                    f"<tr><th>{esc(n)}</th><td>{esc(_count(wc.display(f), 'merged PR'))}</td></tr>" for n, f in a["top"])
                    + "</tbody></table>")
        w = c.get("wait")
        if w and p["merged"].evidence == wc.EXACT:
            # Built outside the f-string below: a nested f-string reusing the outer quote is a
            # SyntaxError before Python 3.12, and the floor is 3.10.
            push_min = _count(f"{w['median_push_min']:.1f}", "minute")
            p90 = _count(f"{w.get('p90_push_min', w['median_push_min']):.1f}", "minute")
            out.append(f'<p>Your PRs waited about <b>{_wait_text(w["hours"])}</b> each on CI <em>estimate</em></p>'
                       f'<p class="small">From {w["pushes"]:,} pushes in the sampled run listings: CI on one push '
                       f'(the pull-request runs on one commit, about {w["runs_per_push"]:.1f} of them) took '
                       f'{push_min} at the median (p50) and {p90} at p90, from the first run queued to the last one '
                       f'finished. Pull-request runs per PR (not counting pull_request_target runs, which run on the '
                       f'base commit) over runs per push gives about {w["pushes_per_pr"]:.1f} pushes per merged PR. '
                       "Wait = p50 push wait x pushes per PR, an estimate, not a measured median of PRs.</p>")
    else:
        out.append("<p>Merged pull requests could not be counted: GitHub search did not answer for every month.</p>")
    extra = []
    t = c.get("type")
    if t:
        why = _TYPE_WHY[t[0]].format(n=(wc.display(t[2]) if t[2] is not None else "") or "")
        extra.append(f"Your CI type: <b>{esc(t[1])}</b>. {esc(why)}")
    habit = _habit_line(c)
    if habit:
        extra.append(esc(habit))
    out += [f"<p>{x}</p>" for x in extra]
    return "".join(out)


def pr_months_short(ps: dict) -> str:
    """'' when the PR searches reached every month; else 'first N of M months'."""
    n, m = ps.get("months_read") or 0, ps.get("months") or 0
    return "" if ps.get("all_months") or not m or n >= m else f"{n} of {m} months"


def pr_months_note(ps: dict) -> str:
    """Which months the PR searches read: every month of the window, or the ones
    read, naming those that were not."""
    if not pr_months_short(ps):
        return "up to 100 from each month of the window, the most recently merged first"
    n, m = ps.get("months_read") or 0, ps["months"]
    keys = ps.get("month_keys") or []
    left = ps.get("missing") if ps.get("missing") is not None else keys[n:]
    names = [month_name(k) for k in left]
    gap = ""
    if len(names) == 1:
        gap = f" ({names[0]} was not read)"
    elif names:
        run = all(keys.index(b) == keys.index(a) + 1 for a, b in zip(left, left[1:])) if all(k in keys for k in left) else False
        gap = (f" ({names[0]} to {names[-1]} were not read)" if run
               else f" ({', '.join(names[:-1])} and {names[-1]} were not read)")
    return f"up to 100 from each of {n} of the window's {m} months, the most recently merged first{gap}"

def _stat(num: str, metric: str, sub: str = "") -> str:
    """One report stat: the number, its metric's name right under it, a detail line."""
    return (f'<div class="rstat"><b class="rnum">{_num(num)}</b><span class="metric">{esc(metric)}</span>'
            + (f'<span class="rsub">{esc(sub)}</span>' if sub else "") + "</div>")


def _moments_section(c: dict) -> str:
    """The year's fun stats, each a number with its name under it, then how each was found."""
    tiles, notes = [], []
    bd = c.get("busiest_day")
    if bd:
        tiles.append(_stat(f"{bd['value']:,}", f"Runs on the {day_words(bd)} ({day_long(bd['day'])})",
                           f"{day_label(bd)}, counted exactly"))
        notes.append(f"<b>{esc(day_label(bd))}.</b> " + esc(_busiest_day_note(bd)))
    wk = c.get("week")
    if wk:
        tz = wk.get("tz_label") or wk["tz"]
        full = "weekday" in wk and "night" in wk  # a busy account's week has its weekend share only
        if full:
            tiles.append(_stat(WEEKDAYS[wk["weekday"]], "Busiest weekday", f"about {pct(wk['share'])} of a week's runs"))
            tiles.append(_stat(about_pct(wk["night"]), "Runs between 10pm and 6am", "the night shift"))
        tiles.append(_stat(about_pct(wk["weekend"]), "Runs on the weekend", "Saturday and Sunday"))
        notes.append((f"<b>Busiest weekday, night and weekend.</b> From {wk['days']} days counted exactly, "
                      f"the same number of each weekday, drawn at random across the year, in {esc(tz)} time: "
                      "each day's runs from midnight to 6am, 6am to 10pm and 10pm to midnight. Estimates for the "
                      "year: night is 10pm to 6am; the weekend is Saturday and Sunday.") if full else
                     (f"<b>Weekend.</b> From {wk['days']} days counted exactly, the same number of each "
                      f"weekday, drawn at random across the year, in {esc(tz)} time. An estimate for the year: "
                      "Saturday and Sunday's share of a week's runs."))
    st = c.get("starts")
    if st:
        ev = st["events"]
        tiles.append(_stat(about_pct(ev[0][1]), f"Runs started by {EVENT_WORDS[ev[0][0]]}",
                           " · ".join(f"{about_share(v)} by {EVENT_WORDS[k]}" for k, v in ev[1:3])))
        if st.get("bots"):
            tiles.append(_stat(about_pct(st["bots"]), "Runs started by bots",
                               ("mostly " + " and ".join(st["bot_names"][:2])) if st["bot_names"] else ""))
        rows = "".join(f"<tr><th>{esc(cap(EVENT_WORDS[k]))}</th><td>{about_share(v)}</td></tr>" for k, v in ev)
        notes.append("<b>What starts runs</b>, by the event GitHub names for each run, from the "
                     f"{st['listed']:,} runs in the sampled listings (each month weighted by its run count):"
                     f'<table class="kv"><tbody>{rows}</tbody></table>'
                     + ("A run counts as bot-started when GitHub names a bot as its actor." if st.get("bots") is not None
                        else ""))
    lj = c.get("longest_job")
    if lj:
        job, wf = safe_name(lj["job"]), safe_name(lj["workflow"])
        where = f"“{job}” in “{wf}”" if job and wf else ""
        tiles.append(_stat(dur(lj["seconds"]), "Longest job", where))
        notes.append("<b>Longest job</b>: the longest of the sampled jobs, start to finish.")
    sp = c.get("speeds")
    if sp:
        for key, label in (("slowest", "Slowest workflow"), ("fastest", "Fastest workflow")):
            w = sp[key]
            name = safe_name(w["workflow"])
            tiles.append(_stat(dur(w["seconds"]), f"{label}, median run",
                               (f"“{name}” · " if name else "") + _count(str(w["runs"]), "sampled run")))
        notes.append(f"<b>Fastest and slowest workflow</b>: the median time from a run's start to its finish, over "
                     f"the sampled runs of each of the {sp['workflows']} workflows with at least "
                     f"{we.SPEED_MIN_SAMPLES} of them; a run whose jobs were all skipped does not count.")
    ps = c.get("pr_stats")
    if ps:
        if ps.get("median_hours") is not None:
            h = ps["median_hours"]
            tiles.append(_stat(about_hours(h), f"{hours_unit(h).capitalize()} from PR open to merge (median)",
                               f"over {ps['read']:,} merged PRs read"
                               + (f", {pr_months_short(ps)}" if pr_months_short(ps) else "")))
        b = ps["biggest"]
        tiles.append(_stat(f"{b['lines']:,}", "Lines changed in the biggest PR",
                           (f"{'' if c.get('mask') else b['repo']}#{b['number']} · "
                            if b.get("repo") and b.get("number") else "")
                           + f"+{b['additions']:,} −{b['deletions']:,}"))
        notes.append(f"<b>PR open to merge and the biggest PR</b>: from {ps['read']:,} merged PRs read with GitHub "
                     f"search, {pr_months_note(ps)}, so the median is not only the last month's. The biggest "
                     "PR is the one with the most lines added and deleted among those read.")
    cb = c.get("ci_blocker")
    if cb:
        wait = (f" · a median of {dur(cb['median_min'] * 60)} after the last approval"
                if cb.get("median_min") is not None else "")
        tiles.append(_stat(f"{cb['pct']}%", "Merges where CI was the last thing left",
                           f"{cb['blocked']:,} of {cb['measured']:,} approved PRs{wait}"))
        notes.append(f"<b>CI as the last thing left</b>: of {cb['read']:,} recently updated merged PRs, the "
                     f"{cb['measured']:,} with an approval and a finished check run before the merge. CI was the "
                     "last thing left when the last check run on the PR's head commit finished after its last "
                     "approval; the wait is the time between the two. A PR merged without an approval is "
                     "not counted.")
    if not tiles:
        return ""
    return ('<h2>Moments from the year</h2><div class="rstats">' + "".join(tiles) + "</div>"
            + "".join(f'<p class="small">{n}</p>' for n in notes))


def _no_compare_note(est: dict) -> str:
    """Why the page shows no dollar comparison, with the reason that applies."""
    if est.get("on_starsling"):
        return "Your CI already runs on StarSling, so there is nothing to compare."
    if est.get("runs_partial"):
        return ("GitHub did not answer the count of the year's runs, so the share the sampled runs stand for "
                "is unknown: this page shows the sampled runner mix without totals.")
    if est.get("runs_floor"):
        return ("GitHub stopped counting the repo's runs before the end, so the year's run count is a floor "
                "(at least that many): the share the sampled runs stand for is unknown, and this page shows "
                "the sampled runner mix without totals.")
    cov = est.get("coverage", 0)
    if cov >= we.COVERAGE_BAR and est.get("current", 0) > 0 and est.get("free_github") is not None:
        # a private repo's cost all covered by the monthly allowances: say so, it was not free as public
        who = [w for w, v in (("GitHub Free's included compute", est.get("free_github")),
                              ("Blacksmith's free minutes", est.get("free_blacksmith"))) if v]
        if who:
            return (f"{' and '.join(who)} {'cover' if len(who) > 1 else 'covers'} the estimated "
                    f"{usd(est['current'])} these runs cost, so there is no bill to compare. The runner mix is below.")
    if cov >= we.COVERAGE_BAR:
        return ("Nothing in the sampled runs billed on GitHub: they ran free in public repos, so there is "
                "no bill to compare. The runner mix is below.")
    # rounded down, so 79.96% never prints as the 80% it falls short of
    return (f"The sampled runs cover {int(cov * 100)}% of the year's runs, under the "
            f"{pct(we.COVERAGE_BAR)} needed for a dollar comparison, so this page shows the sampled "
            "runner mix without totals.")


def _on_starsling_section(ledger: dict, est: dict) -> str:
    """An account already on StarSling: why there is no comparison, and its
    StarSling-runner minutes (exact when sling counted them, else scaled from
    the sampled runs). No dollars."""
    label = ledger["window"]["label"]
    ss = we.sling_figure(ledger, "starsling_minutes")
    if ss:
        line = (f" {int(round(ss['minutes'])):,} runner minutes ran on StarSling runners in {label}, "
                "as StarSling's control plane counted them.")
    elif (est.get("already_starsling_minutes") and est.get("coverage", 0) >= we.COVERAGE_BAR
          and not est.get("runs_floor")):
        # scaled to the counted runs: a year total only on the coverage the card's minutes need
        # (`we.monthly`), and never over a run count that is a floor
        line = (f" About {_about(est['already_starsling_minutes'])[1:]} runner minutes ran on StarSling runners "
                f"in {label}, scaled from the sampled runs.")
    else:
        line = ""
    return f'<h2>Already on StarSling</h2><p class="note">{esc(_no_compare_note(est) + line)}</p>'


COMPARE_URL = "https://starsling.dev/compare/github-actions"


def _public_speed_section() -> str:
    """The cost section for an all-public account: standard runners are free there, so no savings."""
    return ('<h2>Faster runners for public repos</h2><p class="note">This repo is public, so standard '
            'GitHub-hosted runners cost nothing. StarSling Runners run the same jobs up to 2.32x faster than '
            f'GitHub-hosted runners. <a href="{COMPARE_URL}">See the comparison</a>.</p>')


def render_report(ledger: dict, c: dict, est: dict, head: dict) -> str:
    # a private repo is masked in the report whatever the card shows: an anonymous card
    # drops the mask with the handle, and the report must not name the repo for it
    mask = c.get("mask") or repo_mask(ledger)
    if mask and c.get("anonymous"):  # anonymous: the owner goes unnamed as well
        mask = dict(mask, owner="", who="", long="A private repo", post="one of its repos")
    c = dict(c, mask=mask)
    out = ['<section class="report">']
    out.append(_prs_section(ledger, c))
    out.append(_moments_section(c))
    # money: a public account pays nothing for standard runners, so it gets the speed claim and a link,
    # nothing calculated.
    if est.get("on_starsling"):
        out.append(_on_starsling_section(ledger, est))  # no pitch, no comparison, no benchmark
    elif we.prices_nothing(est):
        out.append(_public_speed_section())
    else:
        out.append("<h2>What it cost, and the same jobs on StarSling</h2>")
        if est["comparable"]:
            out.append('<p class="money">' + money_sentence(head, est, wc.display(c["runs"])) + '</p>')
            out.append('<p>' + rounding_sentence(est) + '</p>')
        else:
            out.append(f'<p class="note">{esc(_no_compare_note(est))}</p>')
        for prov in (wr.GITHUB, wr.BLACKSMITH, wr.STARSLING, wr.OTHER, wr.SELF_HOSTED):
            rows = est["providers"].get(prov)
            if rows and prov == wr.STARSLING:
                out.append("<h3>Already on StarSling</h3><table><thead><tr><th>Runner</th><th>Runtime min</th></tr>"
                           "</thead><tbody>" + "".join(f"<tr><td>{esc(r['runner_type'])}</td><td>{minutes(r['runtime_min'])}"
                                                       "</td></tr>" for r in rows) + "</tbody></table>")
            elif rows:
                out.append(_provider_table(wr.PROVIDER_NAMES[prov], rows, est["comparable"]))
        if est["providers"]:
            notes = ["Estimates: each repo's sampled runs scaled to its counted runs."]
            if est["not_offered"]:
                notes.append("Runner types StarSling does not offer keep their current cost in both columns.")
            if est["providers"].get(wr.OTHER) or est["providers"].get(wr.SELF_HOSTED):
                notes.append("Self-hosted and other runners are counted and not priced.")
            out.append(f'<p class="small">{esc(" ".join(notes))}</p>')
        credits = []
        if est.get("free_github"):
            credits.append(usd(est["free_github"]) + " of GitHub Free" + chr(39) + "s included compute ($12 a month, the smallest plan" + chr(39) + "s)")
        if est["free_blacksmith"]:
            credits.append(usd(est["free_blacksmith"]) + " of Blacksmith" + chr(39) + "s monthly free minutes")
        if est["comparable"] and credits:
            out.append(f'<p class="small">Taken off the cost on your current runners: {esc(" and ".join(credits))}.</p>')
    # year in numbers
    out.append("<h2>The year in numbers</h2><table class=\"kv\"><tbody>")
    rows = [("Workflow runs", wc.display(c["runs"])), ("Succeeded", wc.display(c["stats"]["succeeded"])),
            ("Failed", wc.display(c["stats"]["failed"])), ("Cancelled", wc.display(c["stats"]["cancelled"])),
            ("Scheduled", wc.display(c["stats"]["scheduled"])),
            ("Pull request", wc.display(c["stats"]["pull_request"])),
            ("Started by Dependabot or Renovate", wc.display(c["bots"]))]
    for k, v in rows:
        if v is not None:
            out.append(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>")
    if est["jobs_sampled"]:
        out.append(f"<tr><th>Jobs read in {est['sampled_runs']} sampled runs</th><td>{est['jobs_sampled']:,} "
                   "<em>sampled</em></td></tr>")
    out.append("</tbody></table>")
    if est["compute_bound"] and not est.get("on_starsling"):
        out.append("<h2>Long jobs worth a benchmark</h2><p>These sampled jobs ran ten minutes or more on a "
                   "runner StarSling offers. Long jobs gain the most from faster CPUs; ask your agent to "
                   "benchmark one on StarSling before moving anything.</p><table><thead><tr><th>Repo</th>"
                   "<th>Workflow</th><th>Job</th><th>Minutes</th><th>Runner</th></tr></thead><tbody>")
        for j in est["compute_bound"]:
            out.append(f"<tr><td>{esc(c['mask']['tag'] if c.get('mask') else j['repo'])}</td><td>{esc(j['workflow'])}</td><td>{esc(j['job'])}</td>"
                       f"<td>{j['minutes']}</td><td>{esc(j['runner'])}</td></tr>")
        out.append("</tbody></table>")
    if est["unmeasured_repos"]:
        names = ", ".join(c["mask"]["tag"] if c.get("mask") else r for r in est["unmeasured_repos"][:20])
        more = len(est["unmeasured_repos"]) - 20
        out.append(f'<p class="small">Not measured (fewer than two sampled runs): {esc(names)}'
                   f'{esc(f" and {more} more" if more > 0 else "")}.</p>')
    out.append(_method(ledger, est, c.get("mask")))
    out.append("</section>")
    html_out = "\n".join(out)
    return html_out.replace("<table", "<div class='table-scroll'><table").replace("</table>", "</table></div>")


def rounding_sentence(est: dict) -> str:
    """Name whole-minute rounding as the gap when it is most of it."""
    under = pct(est["share_under_minute"])
    gh = est["per_provider"][wr.GITHUB]
    gap = gh["current"] - gh["starsling"]
    if gap > 0 and est["github_rounding"] >= 0.5 * gap:
        return (f"Most of the gap is whole-minute rounding: {under} of sampled jobs ran under a minute, and "
                "GitHub bills each of those as a full minute. StarSling bills per second.")
    return (f"StarSling bills per second. {under} of sampled jobs ran under a minute, which whole-minute "
            "billing rounds up to a full minute.")


def _link(url: str) -> str:
    """A source URL as a link (an https URL only; anything else stays text)."""
    u = str(url)
    if not u.startswith("https://"):
        return esc(u)
    return f'<a href="{esc(u)}" rel="noopener noreferrer">{esc(u)}</a>'


def _repos_line(ledger: dict, mask: Optional[dict] = None) -> str:
    """The repo the counts are for (a private one by its owner alone)."""
    if mask:
        return f"Repo: {mask['long'][0].lower()}{mask['long'][1:]}."
    names = [r.get("full_name") for r in ledger.get("repos") or [] if r.get("full_name")]
    return f"Repo: {names[0]}." if names else "Repo: none read."


_SLING_QUIET = ("not_asked", "sling_not_installed", "opted_out", "not_an_org")


def _sling_line(ledger: dict) -> Optional[str]:
    """Which figures came from sling, and why the others did not, in the fixed
    vocabulary of wrapped_sling.REASON_LABELS. Nothing when sling was never in play."""
    sl = ledger.get("sling") or {}
    why = lambda r: esc(ws.REASON_LABELS.get(str(r), "sling not used"))  # noqa: E731
    if not sl or sl.get("reason") in _SLING_QUIET:
        return None
    if sl.get("source") != ws.SOURCE_SLING:
        return f"sling (StarSling's control plane) was not used: {why(sl.get('reason'))}. Every figure is from GitHub."
    figs = sl.get("figures") or {}
    repos = sl.get("repos") or {}
    # a repo whose coverage check passed but whose runs on the page stayed GitHub's (sling_months 0)
    took = lambda v: v.get("source") == ws.SOURCE_SLING and v.get("sling_months", 1) != 0  # noqa: E731
    n_sling = sum(1 for v in repos.values() if took(v))
    names = {"runs": f"workflow runs in {n_sling} of {len(repos)} repos",
             "jobs_minutes": "jobs and runner minutes",
             "starsling_minutes": "runner minutes on StarSling runners"}
    used = [names[k] for k in names if (figs.get(k) or {}).get("source") == ws.SOURCE_SLING]
    out = []
    if used:
        out.append(f"From sling (StarSling's control plane, which counts StarSling-runner work only; "
                   f"{int(sl.get('calls') or 0)} sling calls, which spend none of GitHub's API quota): "
                   f"{', '.join(used)}.")
    tol = sl.get("tolerance") or {}
    if tol:
        out.append(f"A repo's runs come from sling only when sling's count agrees with a count GitHub already "
                   f"read (a capped repo's newest whole month, else its year): at least {tol.get('min_runs', 0)} "
                   f"runs, within {tol.get('abs', 0)} runs or {tol.get('rel', 0):.0%} "
                   f"({tol.get('rel_estimate', 0):.0%} against an estimate); sling then replaces the months "
                   "GitHub could not count exactly. Jobs and runner minutes come from sling only when sling's "
                   "runner labels cover the sampled jobs' labels.")
    declined = {}
    for v in repos.values():
        if not took(v):
            r = v.get("reason") if v.get("source") != ws.SOURCE_SLING else "gh_exact"
            declined[r] = declined.get(r, 0) + 1
    gh = [f"workflow runs in {_count(str(n), 'repo')} ({why(r)})" for r, n in sorted(declined.items(), key=str)]
    gh += [f"{names[k]} ({why((figs.get(k) or {}).get('reason'))})" for k in ("jobs_minutes", "starsling_minutes")
           if (figs.get(k) or {}).get("source") != ws.SOURCE_SLING]
    if gh:
        out.append("From GitHub instead: " + "; ".join(gh) + ".")
    if sl.get("partial"):
        out.append("sling reported partial telemetry on some reads (exit 6); their figures are as sling emitted them.")
    return " ".join(out)


def _jobs_read_line(ledger: dict) -> Optional[str]:
    """How the sampled runs' jobs were read: through GraphQL in batches, or one
    REST call a run (a smaller sample) when GraphQL was off or refused."""
    jr = ledger.get("jobs_read") or {}
    if not jr or not ledger.get("samples"):
        return None
    if jr.get("path") == "graphql":
        return (f"Sampled runs' jobs: {jr.get('graphql_runs', 0):,} runs read through GitHub's GraphQL API, up to "
                f"100 a request ({jr.get('graphql_points', 0):,} points of GraphQL's own hourly allowance, no REST "
                f"call), and {jr.get('label_reads', 0):,} through REST, one per workflow, for the runner labels "
                "the GraphQL answer does not carry.")
    refused = jr.get("why") and jr.get("why") != "no GraphQL client"
    return ("Sampled runs' jobs: one REST call a run, so the sample is up to 250 runs"
            + (" (GitHub's GraphQL API, which reads up to 1,000, was not available to this run)" if refused else "")
            + ".")


def _method(ledger: dict, est: Optional[dict] = None, mask: Optional[dict] = None) -> str:
    u = ledger.get("usage") or {}
    gh = wr.github_rates()
    bs = wr.vendor_rates()["vendors"][0]
    ss = wr.starsling_rates()
    provs = (est or {}).get("providers") or {}
    used_github = bool(provs.get(wr.GITHUB) or (est or {}).get("public_free_minutes"))
    used_blacksmith = bool(provs.get(wr.BLACKSMITH))
    priced = not we.prices_nothing(est)  # a public repo that pays for no runner prices nothing
    used_github, used_blacksmith = used_github and priced, used_blacksmith and priced
    items = [
        "Counts come from GitHub's run listing for the window. GitHub caps a listing's count at "
        f"{wc.COUNT_CAP:,}; a capped range is split in two and read again, and a figure with + is a floor "
        "that is never above the true count.",
        _repos_line(ledger, mask),
        f"GitHub-hosted prices: {', '.join(_link(u) for u in gh.get('sources', []))} (read {esc(gh.get('verified_date'))} UTC). "
        "Each job rounds up to the whole minute; standard runners are free in public repos, and in private repos "
        "the included compute of GitHub Free, the smallest plan, comes off their cost." if used_github else None,
        f"Blacksmith prices: {_link(bs['pricingUrl'])} (read {esc(bs['sizes'][0]['checkedAt'])} UTC), each job rounded "
        f"up to the whole minute, {bs['freeMinutesPerMonth']:,} free minutes a month." if used_blacksmith else None,
        f"StarSling prices: {_link(ss['pricingUrl'])} (read {esc(ss['checkedAt'])} UTC), billed per second at the same "
        "vCPU, OS and architecture. No speedup is assumed." if priced else None,
        f"GitHub API calls: {u.get('spent', 0)} of a {u.get('budget', 0)}-call budget"
        + (f" (another {u.get('cached', 0)} answered from the local cache)" if u.get("cached") else "")
        + (f"; stopped early by the {esc(u['stopped'])}" if u.get("stopped") else "") + ".",
    ]
    items.append(_jobs_read_line(ledger))
    items.append(_sling_line(ledger))
    p = ledger.get("prs") or {}
    if p.get("scopes"):
        # name only the signals this ledger searched: a ledger saved before the branch
        # searches existed re-renders with the signals it had
        heads = ", ".join((p.get("signals") or {}).get("branches") or [])
        on_branch = f", on a branch an agent names ({esc(heads)})" if heads else ""
        items.append("Merged PRs: GitHub search <code>is:pr is:merged</code>, one search per month, whose "
                     "count is exact. Search sees only the repos this gh login can read"
                     + ("; one or more named repos could not be searched, so PRs are left off the card."
                        if p.get("unsearchable") else ".")
                     + " Agent PRs: authored by a coding agent's GitHub App (Copilot, Devin, Cursor, Claude, "
                     f"Jules, Codegen){on_branch} or carrying the Claude Code footer; each PR counted once.")
    return "<h2>Method and sources</h2><ul class=\"method\">" + "".join(f"<li>{i}</li>" for i in items if i) + "</ul>"


# ---------------------------------------------------------------- page ----
CSS = """
@font-face{font-family:Afacad;src:url(data:font/woff2;base64,%(afacad)s) format('woff2');font-weight:400 700}
@font-face{font-family:Geist;src:url(data:font/woff2;base64,%(geist)s) format('woff2');font-weight:100 900}
@font-face{font-family:'Geist Mono';src:url(data:font/woff2;base64,%(mono)s) format('woff2');font-weight:100 900}
:root{--bg:oklch(16%% .035 238);--bg2:oklch(21%% .042 232);--ink:oklch(96%% .012 200);--dim:oklch(73%% .03 215);
--faint:oklch(52%% .035 220);--line:oklch(33%% .04 228);--teal:oklch(83%% .13 184);--teal2:oklch(58%% .1 190);
--amber:oklch(86%% .14 80);--amber2:oklch(72%% .13 70);--ease:cubic-bezier(.22,1,.36,1)}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.6 Geist,ui-sans-serif,sans-serif;
font-variant-numeric:tabular-nums;-webkit-font-smoothing:antialiased}
main{max-width:1248px;margin:0 auto;padding:clamp(12px,3vw,24px)}
.share{max-width:720px;margin:18px auto 0;display:flex;flex-wrap:wrap;align-items:center;gap:10px 14px;font-size:14px;
color:var(--dim)}
.share a{color:var(--teal);font-weight:600;text-underline-offset:3px}
.share button{font:600 14px Geist,sans-serif;color:var(--bg);background:var(--teal);border:0;border-radius:0;
padding:9px 14px;cursor:pointer}
.share button.ghost-btn{background:transparent;color:var(--teal);box-shadow:0 0 0 1px var(--teal) inset}
.share button:focus-visible,.share a:focus-visible{outline:2px solid var(--ink);outline-offset:2px}
.themes{display:inline-flex;border-radius:0;box-shadow:0 0 0 1px var(--line) inset;padding:3px;gap:2px}
.share .themes button{background:transparent;color:var(--dim);padding:6px 11px;border-radius:0}
.share .themes button[aria-pressed=true]{background:var(--ink);color:var(--bg)}
#post-text{flex-basis:100%%;margin:0;font:13px 'Geist Mono',monospace;color:var(--dim)}
#share-said{color:var(--ink)}
/* ---- report ---- */
.report{max-width:68ch;margin:clamp(40px,7vw,88px) auto 64px;padding:0 4px;counter-reset:sec}
.report h2{counter-increment:sec;font:700 clamp(26px,3.4vw,36px)/1.1 Afacad,sans-serif;letter-spacing:-.01em;
margin:clamp(44px,6vw,72px) 0 14px;text-wrap:balance}
.report h2::before{content:counter(sec,decimal-leading-zero);display:block;margin-bottom:6px;
font:500 12px 'Geist Mono',monospace;color:var(--teal);letter-spacing:.08em}
.report h3{font:600 19px Afacad,sans-serif;margin:30px 0 6px;color:var(--ink)}
.report p{margin:10px 0;text-wrap:pretty}
.money{font-size:18px;line-height:1.5}
.money b{display:block;font:700 clamp(44px,6vw,64px)/1 Afacad,sans-serif;color:var(--teal);
letter-spacing:-.02em;margin-bottom:6px}
.table-scroll{overflow-x:auto}
table{width:100%%;border-collapse:collapse;font-size:14px;margin:6px 0 4px}
th,td{text-align:left;padding:9px 10px 9px 0;border-bottom:1px solid var(--line);vertical-align:baseline}
thead th{font:500 11px 'Geist Mono',monospace;text-transform:uppercase;letter-spacing:.06em;color:var(--dim);
border-bottom-color:var(--faint)}
td:nth-child(n+2),th:nth-child(n+2){text-align:right}
td:nth-child(n+2){font-family:'Geist Mono',monospace;font-size:13px}
.kv th{font-weight:400;color:var(--dim);text-align:left}
.kv td{text-align:right}
.small,.method{font-size:13px;color:var(--dim)}
/* the year's moments: a number, its metric's name right under it in large type, then a detail line */
.rstats{display:grid;grid-template-columns:1fr;gap:1px;margin:18px 0;
background:var(--line);box-shadow:0 0 0 1px var(--line)}
@media(min-width:640px){.rstats{grid-template-columns:repeat(3,1fr)}
.rstats>:last-child:nth-child(3n+1){grid-column:1/-1}.rstats>:last-child:nth-child(3n+2){grid-column:span 2}}
.rstat{display:flex;flex-direction:column;padding:16px 16px 14px;background:var(--bg)}
.rnum{font:700 clamp(34px,4.4vw,44px)/.95 Afacad,sans-serif;letter-spacing:-.015em;color:var(--ink);white-space:nowrap}
.rnum .mk{font-style:normal;font-size:.55em;vertical-align:.5em;margin:0 .04em;color:var(--teal)}
.report .metric{margin-top:8px;font:700 17px/1.1 Afacad,sans-serif;letter-spacing:.03em;text-transform:uppercase;
color:var(--ink);text-wrap:balance}
.rsub{margin-top:6px;font-size:13px;line-height:1.35;color:var(--dim)}
.method li{margin:6px 0;overflow-wrap:anywhere}
.note{padding:14px 18px;border-radius:10px;background:oklch(22%% .045 210);color:var(--ink)}
em{font-style:normal;font:500 10px 'Geist Mono',monospace;color:var(--teal);border:1px solid var(--line);
padding:2px 7px;border-radius:99px;margin-left:8px;vertical-align:2px;letter-spacing:.04em;text-transform:uppercase}
@media print{body{background:#fff;color:#111}.card{break-after:page;-webkit-print-color-adjust:exact;
print-color-adjust:exact}.report{color:#111}.small,.method,thead th,.kv th{color:#444}.money b{color:#0a6b66}}
"""


CARD_CSS = """
/* ---- card: 720x960 (3:4) at full width; --u is one design pixel, so it scales whole.
   Square corners throughout; one hue: Munsell blue as light on a black ground. ---- */
.card-wrap{container-type:inline-size;width:100%;max-width:720px;margin:0 auto;
--g0:#141418;--g1:#08080a;--g2:#040405;--light:transparent;--grid:rgb(244 247 248 / .06);
--hair:rgb(0 168 198 / .5);--hair2:rgb(244 247 248 / .16);--fill:rgb(244 247 248 / .03);--solid:#0d0d10;
--ink0:#f4f7f8;--ink1:rgb(244 247 248 / .66);--cy:#00a8c6;--lit:0 168 198;--glow:transparent;
--unlit:rgb(244 247 248 / .08)}
.card-wrap[data-theme=bright]{--g0:#ffffff;--g1:#ffffff;--g2:#f2f6f7;--light:rgb(0 168 198 / 0);
--grid:rgb(0 22 28 / .10);--hair:rgb(0 22 28 / .9);--hair2:rgb(0 22 28 / .35);--fill:#ffffff;
--solid:#ffffff;--ink0:#00161c;--ink1:rgb(0 22 28 / .74);--cy:#00718a;--lit:0 168 198;--glow:rgb(0 0 0 / 0);
--unlit:rgb(0 22 28 / .08)}
/* high contrast: the two top halves are solid Munsell blocks, dark ink on them */
.card-wrap[data-theme=bright] .hero{background:#00a8c6;box-shadow:0 0 0 2px var(--hair) inset}
.card-wrap[data-theme=bright] .hero .metric,.card-wrap[data-theme=bright] .hero .n,
.card-wrap[data-theme=bright] .hero .sub,.card-wrap[data-theme=bright] .hero .mk{color:#00161c}
.card{--u:calc(100cqw / 720);position:relative;overflow:hidden;width:100%;aspect-ratio:3/4;
padding:calc(34*var(--u)) calc(34*var(--u)) calc(28*var(--u));
display:grid;grid-template-rows:auto auto 1fr auto auto auto auto auto;gap:calc(10*var(--u));
background:radial-gradient(60% 45% at 50% 52%,var(--light),transparent 72%),
linear-gradient(165deg,var(--g0) 0%,var(--g1) 48%,var(--g2) 100%);color:var(--ink0);
box-shadow:0 0 0 1px var(--hair2) inset;font-family:Geist,ui-sans-serif,sans-serif}
.card::before{content:"";position:absolute;inset:0;pointer-events:none;
background:radial-gradient(circle,var(--grid) 0 calc(1.1*var(--u)),transparent calc(1.5*var(--u)));
background-size:calc(24*var(--u)) calc(24*var(--u));
mask-image:radial-gradient(80% 70% at 50% 45%,#000 30%,transparent 100%)}
.card>*{position:relative}
.top{display:flex;justify-content:space-between;align-items:center}
.wordmark{font:700 calc(24*var(--u))/1 Afacad,sans-serif;letter-spacing:.06em;text-transform:uppercase;color:var(--ink0)}
.eyebrow{font:500 calc(14*var(--u))/1 'Geist Mono',monospace;letter-spacing:.22em;text-transform:uppercase;color:var(--cy)}
/* the avatar is a square as tall as the title and its pill: its top meets the title's, its foot the pill's */
.hd{display:flex;align-items:stretch;gap:calc(18*var(--u))}
.avw{flex:none;position:relative;aspect-ratio:1;min-height:calc(46*var(--u))}
.av{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;display:grid;place-items:center;
box-shadow:0 0 0 1px var(--hair),0 0 calc(24*var(--u)) var(--glow);background:var(--fill);color:var(--cy);
font:700 calc(40*var(--u))/1 Afacad,sans-serif}
.ttl{min-width:0;flex:1;display:flex;flex-direction:column;justify-content:center;gap:calc(8*var(--u))}
.ttl h1{margin:0;padding-bottom:.18em;margin-bottom:-.18em;font:700 calc(var(--hs,48)*var(--u))/.95 Afacad,sans-serif;
letter-spacing:-.01em;color:var(--ink0);
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.id{margin:0;display:flex;flex-wrap:wrap;align-items:center;gap:calc(12*var(--u))}
.pill{padding:calc(6*var(--u)) calc(10*var(--u));box-shadow:0 0 0 1px var(--hair) inset;background:var(--fill);
color:var(--cy);font:500 calc(13*var(--u))/1 'Geist Mono',monospace;letter-spacing:.14em;text-transform:uppercase;
white-space:nowrap}
.bento{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));grid-template-rows:1.5fr;grid-auto-rows:1fr;
gap:calc(12*var(--u)) calc(16*var(--u));min-height:0}
.tile{position:relative;min-width:0;min-height:0;overflow:hidden;padding:calc(12*var(--u)) calc(18*var(--u)) calc(16*var(--u));
display:flex;flex-direction:column;background:var(--fill);box-shadow:0 0 0 1px var(--hair2) inset}
.tile::before{content:"";position:absolute;left:0;top:0;width:calc(7*var(--u));height:calc(7*var(--u));
background:var(--hair)}
.s2{grid-column:span 2}.s3{grid-column:span 3}.s4{grid-column:span 4}.s6{grid-column:span 6}
.tile .n{font:500 calc(13*var(--u))/1.2 'Geist Mono',monospace;letter-spacing:.12em;color:var(--cy)}
/* the panel's number sits in its top-right corner, out of the way of the figure and its name */
.tile .hl{position:absolute;top:calc(12*var(--u));right:calc(14*var(--u));display:block;
font-size:calc(13*var(--u));line-height:1.2;white-space:nowrap}
.tile .sub,.tile .metric{flex-shrink:0}
/* on an owner's card, the repo a tile counts, beside its number on a hairline: the pill is its key.
   The line rides higher, clear of a figure that fills its tile, and a long name ends in an ellipsis. */
.tile .hl.rt{top:calc(6*var(--u));display:flex;max-width:calc(100% - 28*var(--u))}
.tile .hl.rt .n{flex:none}
.tile .rtag{min-width:0;margin-right:calc(9*var(--u));padding-right:calc(9*var(--u));
box-shadow:inset -1px 0 0 var(--hair2);font:500 calc(13*var(--u))/1.2 'Geist Mono',monospace;
letter-spacing:.12em;text-transform:uppercase;color:var(--cy);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.card-wrap[data-theme=bright] .hero .rtag{color:#00161c;box-shadow:inset -1px 0 0 rgb(0 22 28 / .4)}
/* every figure's metric name right under it: large, bold, a step below the figure itself */
.card .metric{margin-top:calc(6*var(--u));font:700 calc(19*var(--u))/1.05 Afacad,sans-serif;letter-spacing:.03em;
text-transform:uppercase;color:var(--ink0);overflow-wrap:anywhere}
.card .hero .metric{font-size:calc(23*var(--u))}
.card .tile:not(.hero) .metric{font-size:calc(15*var(--u));letter-spacing:.05em}
/* bright: the small panels' names in deep Munsell, readable on white; the hero's in ink on its block */
.card-wrap[data-theme=bright] .card .metric{color:#00718a}
.card-wrap[data-theme=bright] .card .hero .metric{color:#00161c}
.tile .num{margin-top:auto;font:700 calc(var(--fs,52)*var(--u))/.95 Afacad,sans-serif;letter-spacing:-.015em;
white-space:nowrap;color:var(--ink0);text-shadow:0 0 calc(18*var(--u)) var(--glow)}
.wrap .num{flex-shrink:0;white-space:normal;line-height:1.04;padding-bottom:.04em;overflow-wrap:anywhere;display:-webkit-box;-webkit-box-orient:vertical;
-webkit-line-clamp:2;overflow:hidden}
.mo.nl .dg{opacity:.35}
.mo.nl i{background:none;box-shadow:0 0 0 1px var(--hair) inset}
.tile .sub+.sub{margin-top:calc(3*var(--u))}
.tile .sub{margin-top:calc(5*var(--u));padding-bottom:.12em;font:500 calc(14.5*var(--u))/1.25 Geist,sans-serif;color:var(--ink1);
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mk{font-style:normal;font-size:.55em;vertical-align:.5em;margin:0 .04em;color:var(--cy)}
.hero{box-shadow:0 0 0 1px var(--hair) inset,0 0 calc(36*var(--u)) var(--light);
background:linear-gradient(160deg,rgb(var(--lit) / .16),var(--fill) 70%)}
.hero .num{margin-top:calc(10*var(--u));line-height:.9;
text-shadow:0 0 calc(30*var(--u)) var(--glow),0 0 calc(4*var(--u)) var(--glow)}
.hero .sub{font-size:calc(17*var(--u))}
.side .num{line-height:.9}
.spark{position:absolute;right:calc(18*var(--u));bottom:calc(20*var(--u));width:36%;height:52%;display:flex;
align-items:flex-end;gap:calc(4*var(--u));border-bottom:1px solid var(--hair)}
.s3 .spark{position:static;width:100%;height:calc(22*var(--u));margin-top:calc(8*var(--u))}
.card-wrap[data-theme=bright] .hero .sb{background:rgb(0 22 28 / .40)}
.card-wrap[data-theme=bright] .hero .sb.pk{background:#00161c;box-shadow:none}
.card-wrap[data-theme=bright] .hero .sb.so{background:transparent;box-shadow:0 0 0 1px #00161c inset}
.card-wrap[data-theme=bright] .hero .spark{border-bottom-color:#00161c}
.sb{flex:1;height:100%;background:rgb(var(--lit) / .45);transform:scaleY(var(--h));transform-origin:bottom}
.sb.pk{background:rgb(var(--lit));box-shadow:0 0 calc(14*var(--u)) var(--glow)}
.sb.so{background:transparent;box-shadow:0 0 0 1px rgb(var(--lit)) inset}
.sb.fl{background:rgb(var(--lit) / .22)}
.level{display:flex;flex-direction:row;align-items:baseline;justify-content:space-between;gap:calc(16*var(--u));
padding:calc(14*var(--u)) calc(18*var(--u));background:var(--solid);box-shadow:0 0 0 1px var(--hair) inset}
.level .metric{margin-top:0}
.dots .lab{font:500 calc(14*var(--u))/1 'Geist Mono',monospace;letter-spacing:.2em;text-transform:uppercase;
color:var(--cy)}
.level b{font:700 calc(38*var(--u))/1 Afacad,sans-serif;color:var(--ink0);white-space:nowrap;
text-shadow:0 0 calc(22*var(--u)) var(--glow)}
.habit{margin:0;display:flex;align-items:baseline;gap:calc(14*var(--u));
font:500 calc(15*var(--u))/1.3 'Geist Mono',monospace;color:var(--ink0)}
.habit .lab{flex:none;font-size:calc(13*var(--u));letter-spacing:.2em;text-transform:uppercase;color:var(--cy)}
.dots{display:flex;flex-direction:column;gap:calc(8*var(--u))}
.dgrid{display:flex;justify-content:space-between}
.mo{display:flex;flex-direction:column;align-items:center;gap:calc(6*var(--u))}
.dg{display:grid;grid-template-columns:repeat(4,calc(8*var(--u)));gap:calc(2.5*var(--u));padding:calc(4*var(--u));
box-shadow:0 0 0 1px var(--hair2) inset;background:var(--fill)}
.dg i{width:calc(8*var(--u));height:calc(8*var(--u));background:var(--unlit)}
.dg i.on{background:rgb(var(--lit) / calc(.3 + .7 * var(--i,1)))}
.mo.pk .dg{box-shadow:0 0 0 1px var(--hair) inset,0 0 calc(18*var(--u)) var(--light)}
.mo.pk i.on{box-shadow:0 0 calc(6*var(--u)) var(--glow)}
.mo.fl i.on{background:rgb(var(--lit) / .25)}
.mo.so i.on{background:transparent;box-shadow:0 0 0 1px rgb(var(--lit)) inset}
.mo span{font:500 calc(12*var(--u))/1 'Geist Mono',monospace;color:var(--ink1)}
.notes{margin:0;display:grid;grid-template-columns:1fr;gap:calc(2*var(--u)) calc(16*var(--u));
font:500 calc(11.5*var(--u))/1.35 'Geist Mono',monospace;color:var(--ink1)}
.ft{display:flex;justify-content:space-between;align-items:center;padding-top:calc(12*var(--u));
border-top:1px solid var(--hair2);font:500 calc(14*var(--u))/1 'Geist Mono',monospace;letter-spacing:.16em;
text-transform:uppercase;color:var(--ink1)}
.ft .site{color:var(--ink0);text-transform:none;letter-spacing:.02em;font-size:calc(16*var(--u))}
.ft .pw{display:flex;align-items:center;gap:calc(10*var(--u))}
.ft .pwl{display:flex;align-items:center;gap:calc(8*var(--u));font:700 calc(20*var(--u))/1 Afacad,sans-serif;letter-spacing:.06em;color:var(--ink0)}
.ft .pwl .slogo{width:calc(22*var(--u));height:calc(22*var(--u))}
@media (prefers-reduced-motion:no-preference){
.tile,.level{animation:rise .6s var(--ease) both}
.tile:nth-child(2){animation-delay:60ms}.tile:nth-child(3){animation-delay:120ms}.tile:nth-child(4){animation-delay:160ms}
.tile:nth-child(5){animation-delay:200ms}.tile:nth-child(6){animation-delay:240ms}.tile:nth-child(7){animation-delay:280ms}
.level{animation-delay:320ms}
.sb{animation:grow .8s var(--ease) both;animation-delay:var(--d)}
}
@keyframes rise{from{opacity:0;transform:translateY(calc(10*var(--u)))}to{opacity:1;transform:none}}
@keyframes grow{from{transform:scaleY(0)}to{transform:scaleY(var(--h))}}
/* ---- the 1440x1080 export: the card centred on the dark ground, site and handle in the corners ---- */
.xframe{position:relative;width:1440px;height:1080px;overflow:hidden;font-family:Geist,sans-serif;
background:radial-gradient(48% 52% at 50% 50%,rgb(0 168 198 / .22),transparent 75%),
linear-gradient(165deg,#0b2f38,#04161c 70%)}
.xframe::before{content:"";position:absolute;inset:0;
background:radial-gradient(circle,rgb(150 225 240 / .12) 0 1.2px,transparent 1.6px);background-size:28px 28px}
.xframe::after{content:"";position:absolute;left:0;right:0;top:540px;height:1px;
background:linear-gradient(90deg,transparent,rgb(0 168 198 / .55) 15%,rgb(0 168 198 / .55) 85%,transparent)}
.xframe .card-wrap{position:absolute;z-index:1;left:360px;top:36px;width:720px;max-width:none;margin:0;
box-shadow:0 0 90px rgb(0 168 198 / .25)}
.xsite,.xwho{position:absolute;bottom:30px;font:500 26px/1 'Geist Mono',monospace;letter-spacing:.04em;color:#f2fbfd}
.xsite{left:44px}.xwho{right:44px}
.xframe.xbright{background:radial-gradient(48% 52% at 50% 50%,rgb(0 168 198 / .16),transparent 75%),
linear-gradient(165deg,#f4fafb,#dcebef 70%)}
.xframe.xbright::before{background:radial-gradient(circle,rgb(0 72 88 / .14) 0 1.2px,transparent 1.6px);background-size:28px 28px}
.xframe.xbright .card-wrap{box-shadow:0 0 90px rgb(0 72 88 / .16)}
.xframe.xbright .xsite,.xframe.xbright .xwho{color:#00161c}
"""


def tz_label(tz) -> str:
    """A short zone name for the card: the abbreviation now (PST, CET), else UTC."""
    return datetime.now(tz or timezone.utc).strftime("%Z") or "UTC"


def _zone_label(key: str) -> str:
    """A zone for a sentence ("Los Angeles time"): an IANA key by its city, else the
    zone's short name (UTC)."""
    if "/" in key:
        return key.rsplit("/", 1)[-1].replace("_", " ")
    try:
        from zoneinfo import ZoneInfo
        return tz_label(ZoneInfo(key))
    except Exception:  # noqa: BLE001 - a key this machine does not know prints as itself
        return key

def _share(c: dict, window_label: str, theme: str = "dark") -> str:
    """Under the card: copy buttons, the theme switch, and a prefilled post (a plain link)."""
    from urllib.parse import quote
    url = "https://x.com/intent/post?text=" + quote(share_text(c, window_label), safe="")
    return ('<div class="share"><button type="button" id="copy-img">Copy as image</button>'
            '<button type="button" id="save-img" class="ghost-btn">Save image</button>'
            '<button type="button" id="copy-text" class="ghost-btn">Copy post text</button>'
            '<span class="themes" role="group" aria-label="Card theme">'
            + "".join(f'<button type="button" data-set-theme="{t}" aria-pressed="{str(t == theme).lower()}">'
                      f'{t.capitalize()}</button>' for t in THEMES) + '</span>'
            '<a href="' + esc(url) + '" rel="noopener noreferrer">Post it on X</a>'
            '<span id="share-said" role="status"></span>'
            f'<p id="post-text">{esc(share_text(c, window_label))}</p></div>')


_LOGO = open(os.path.join(os.path.dirname(__file__), "..", "references", "starsling-logo.svg"),
             encoding="utf-8").read().strip()
# the logo's paths once per page, as a symbol; each place it shows draws it with <use>
LOGO_DEFS = ('<svg class="sdefs" aria-hidden="true"><symbol id="slogo" viewBox="0 0 264 264" fill="none">'
             + _LOGO[_LOGO.index(">") + 1:_LOGO.rindex("</svg>")].strip() + "</symbol></svg>")
LOGO_SVG = '<svg class="slogo" aria-hidden="true" viewBox="0 0 264 264"><use href="#slogo"/></svg>'
# the card's own copy of the logo, paths and all: the copied image serializes only the
# card, where a <use> of the story's symbol would reach nothing and leave a blank
LOGO_INLINE = ('<svg class="slogo" aria-hidden="true" viewBox="0 0 264 264" fill="none">'
               + _LOGO[_LOGO.index(">") + 1:_LOGO.rindex("</svg>")].strip() + "</svg>")


def render_page(ledger: dict, months: list, window_months: int, anonymous: bool = False, tz=None,
                theme: str = "dark", c: Optional[dict] = None, est: Optional[dict] = None) -> str:
    """The page. `c` and `est` are we.card and we.estimate of this ledger, when the
    caller already has them."""
    c = we.card(ledger, months, anonymous=anonymous, tz=tz) if c is None else c
    if c.get("busiest_day"):
        c["busiest_day"]["tz_label"] = _zone_label(c["busiest_day"]["tz"])
    if c.get("week"):
        c["week"]["tz_label"] = _zone_label(c["week"]["tz"])
    est = we.estimate(ledger, window_months) if est is None else est
    c["monthly"] = we.monthly(ledger, months, c, est)
    if c.get("prs"):
        c["wait"] = we.pr_wait(ledger, c["prs"]["per_pr"][0] if c["prs"]["per_pr"] else None)
    head = we.headline_saving(est)
    handle = None if anonymous else _page_handle(ledger)
    c["mask"] = repo_mask(ledger, anonymous)
    label = ledger["window"]["label"]
    css = CSS % {"afacad": _font("afacad.woff2"), "geist": _font("geist.woff2"), "mono": _font("geist-mono.woff2")}
    css += CARD_CSS + story.STORY_CSS
    theme = theme if theme in THEMES else "dark"
    title = f"CI Wrapped {label}" + ("" if anonymous else f" · {shown_handle(ledger)}")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; font-src data:; img-src data:; script-src '{_SHARE_HASH}'">
<title>{esc(title)}</title>
<style>{css}</style></head>
<body>{story.render_story(c, handle, label, est, head)}<main>
{render_card(c, handle, label, ledger["account"], theme)}
{_share(c, label, theme)}
{render_report(ledger, c, est, head)}
</main><script>{PAGE_JS}</script></body></html>
"""
