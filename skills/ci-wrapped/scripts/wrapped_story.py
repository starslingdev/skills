"""The story: the card's figures one screen at a time, before the card itself.

Each screen leads with a short line, then one figure from the card (the same
text, the same ~ and + marks), then a picture of it. The last screen is the
card with its share buttons. Without the script the screens are not shown and
the page opens on the card, as before.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

import wrapped_counts as wc
import wrapped_estimate as we
import wrapped_rates as wr


class _Render:
    """wrapped_render, read when first used: it imports this module while it loads."""
    def __getattr__(self, name):
        import wrapped_render
        return getattr(wrapped_render, name)


rend = _Render()


def esc(s) -> str:
    return rend.esc(s)

# Afacad bold's advance widths in em at the figure's letter-spacing, measured in a browser;
# the ~ and + marks are set at .42em (`.sfig .mk`)
GLYPH_EM = {"0": .64, "1": .36, "2": .6, "3": .6, "4": .59, "5": .6, "6": .6, "7": .5, "8": .58, "9": .6,
            ",": .18, ".": .18, "~": .23, "+": .24}
LINE_CQI = 86  # the stage's line, in container widths: its width less 24px of padding a side, with room


def _size(text: str, most: float = 46.0) -> float:
    """A figure's size in container widths (cqi): as large as fills one line of
    the stage, from the font's own glyph widths, and no larger than `most`."""
    em = sum(GLYPH_EM.get(ch, .6) for ch in text) or .6
    return round(min(most, LINE_CQI / em), 2)


def _fig(text: str, most: float = 46.0) -> str:
    """The big figure: the marks set small as on the card; digits count up
    when the screen opens (the script reads data-n, the text stays the truth)."""
    digits = text.lstrip("~").rstrip("+").replace(",", "")
    n = f' data-n="{digits}"' if digits.isdigit() else ""
    # data-driven: --fs is the figure's size, fitted to its length
    return f'<p class="sfig" style="--fs:{_size(text, most)}"><span class="cu"{n}>{rend._num(text)}</span></p>'


def _screen(key: str, tease: str, body: str, sub: str = "", art: str = "", metric: str = "",
            more: str = "") -> dict:
    """One screen. `metric` is the figure's name, set large right under it; `more`
    follows its sub line in the main block; its ground (`tone`) is set in turn
    once every screen is known."""
    return {"key": key, "tone": "", "tease": tease, "body": body, "sub": sub, "art": art, "metric": metric,
            "more": more}


# Screens whose figure is one of the card's own (the others are the story's alone)
CARD_KEYS = ("prs", "per-pr", "wait", "minutes", "runs", "day", "big-pr")


def _bars(series: list, partial: set, label: bool = False) -> str:
    """Twelve month bars, the busiest lit, growing in turn; with `label`, the
    busiest carries its count."""
    if not series or not any(f.value for _, f in series):
        return ""
    top = max(f.value for _, f in series) or 1
    out = []
    for i, (m, f) in enumerate(series):
        cls = "bar" + (" so" if m in partial else "") + (" pk" if f.value == top else "")
        cls += " nl" if f.evidence == wc.EXCLUDED else ""
        # data-driven: --h is the month's share of the busiest month, --i its place in the stagger
        pk = (f'<em class="pkv{" end" if i >= len(series) - 3 else ""}">{esc(wc.display(f))}</em>'
              if label and f.value == top and wc.display(f) else "")
        out.append(f'<span class="{cls}" style="--h:{max(0.03, f.value / top):.3f};--i:{i}">'
                   f'{pk}<i></i><b>{esc(rend.month_label(m)[0])}</b></span>')
    return f'<div class="sbars" aria-hidden="true">{"".join(out)}</div>'


def _week(day: str) -> str:
    rows = "".join(f'<li class="{"on" if d == day else ""}" style="--i:{i}">{esc(d)}</li>'
                   for i, d in enumerate(rend.WEEKDAYS))
    return f'<ol class="sweek" aria-hidden="true">{rows}</ol>'


def _grid(strip: list, partial: set) -> str:
    """The card's month chips, large: 20 cells a month, lit in proportion."""
    if not strip or not any(f.value for _, f in strip):
        return ""
    top = max(f.value for _, f in strip) or 1
    out = []
    for i, (m, f) in enumerate(strip):
        lit = 0 if f.value <= 0 else max(1, -(-rend.DOT_ROWS * rend.DOT_COLS * f.value // top))
        cls = "mo" + (" nl" if f.evidence == wc.EXCLUDED else "") + (" so" if m in partial else "")
        cells = "".join('<i class="on"></i>' if (rend.DOT_ROWS - 1 - r) * rend.DOT_COLS + col < lit else "<i></i>"
                        for r in range(rend.DOT_ROWS) for col in range(rend.DOT_COLS))
        out.append(f'<span class="{cls}" style="--i:{i}"><span class="g">{cells}</span>'
                   f'<b>{esc(rend.month_label(m)[0])}</b></span>')
    return f'<div class="sgrid" aria-hidden="true">{"".join(out)}<b class="wipe"></b></div>'


TONES = ("light", "munsell", "black")  # the story's grounds, in turn: paper white, Munsell blue, black


def _short(handle: Optional[str]) -> Optional[str]:
    """The repo's own name, from owner/name; None on an anonymous card."""
    return handle.split("/")[-1] if handle else None


def _ticks(n: int) -> str:
    """One square per run a merged PR set off, the first one outlined: the PR itself."""
    # data-driven: --i staggers each square's pop
    return ('<div class="ticks" aria-hidden="true">'
            + "".join(f'<i style="--i:{i}"></i>' for i in range(n)) + '</div>')


def _year(lit: int) -> str:
    """A year as 365 squares, `lit` of them on, revealed left to right."""
    cells = "".join('<i class="on"></i>' if i < lit else "<i></i>" for i in range(365))
    return f'<div class="yr" aria-hidden="true">{cells}<b class="wipe"></b></div>'


def _span_words(days: float) -> str:
    """How long a run of compute days is, in words."""
    if days >= 730:
        return f"About {round(days / 365)} years of compute, back to back"
    if days >= 365:
        return "More than a year of compute, back to back"
    if days >= 270:
        return "Nearly a year, back to back"
    if days >= 14:
        return f"About {round(days / 7)} weeks, back to back"
    return ""


def _rate_words(runs: int) -> str:
    """A day's runs as a pace: per minute when there is at least one a minute."""
    per_min = runs / 1440
    if per_min >= 1.5:
        return f"About {round(per_min)} runs a minute, around the clock."
    if runs >= 48:
        every = round(1440 / runs)
        return ("About one run a minute, around the clock." if every <= 1
                else f"About one run every {every} minutes, around the clock.")
    return ""


def screens(c: dict, handle: Optional[str], window_label: str, est: Optional[dict] = None,
            head: Optional[dict] = None) -> list:
    """The story's screens in order: the intro, what shipped and what it cost in
    CI, the busiest day, the biggest PR, StarSling's ad and the card. A screen
    whose figure is missing is left out."""
    year = window_label if window_label.isdigit() else "this year"
    mask = c.get("mask")  # a private repo: its owner stands in for its name
    name = mask["owner"] if mask else _short(handle)
    out = [_screen("intro", "", _intro(window_label, mask["long"] if mask else handle), "",
                   '<span class="stap">Tap to start</span>')]
    p = c.get("prs")
    partial = c.get("partial", set())
    m = c.get("monthly") or {}
    most = 46.0
    op = c.get("owner_prs")
    if (p and p["merged"].value > 0) or op:
        # the PRs screen counts the owner's every repo when they were counted; the rest, this repo
        hp = op or p
        merged = rend._merged_text(hp)
        most = _size(merged)  # every figure after it is set no larger than the PR count
        top = max(hp["months"], key=lambda mf: mf[1].value) if hp.get("months") else None
        callout = (f'<p class="callout"><span>Busiest month</span><strong>'
                   f'{esc(rend.month_name(top[0]))} · {esc(rend._count(wc.display(top[1]), "PR"))}'
                   f'</strong></p>') if top and top[1].value > 0 and wc.display(top[1]) else ""
        who = f'<span class="nw">{esc(op["login"] if op else name)}</span>' if (op or name) else "you"
        if op:
            # as the card's PR tile has it: the month average, then the PRs opened
            sub = [f"{op['per_month']:,} a month"] if op.get("per_month") else []
            sub += [f"{rend._opened_text(op)} opened"] if op["opened"].value > 0 else []
            sub = " · ".join(sub)
        else:
            sub = f"{p['per_month']:,} {rend._a_month(c)}" if p.get("per_month") else ""
        prs = _screen("prs", f"First, what {who} shipped.", _fig(merged, most), esc(sub),
                      callout + _bars(hp["months"], partial, label=True), metric=f"PRs merged in {year}")
        if op:
            prs["tag"], prs["org"] = f"@{op['login']}", True
        out.append(prs)
        pp = (p or {}).get("per_pr")
        if pp and pp[0] >= 1:
            n = int(round(pp[0]))
            out.append(_screen("per-pr", "Every PR brought company.", _fig(rend.per_pr_text(pp), most),
                               esc(f"Every merged PR set off about {rend._count(f'{n:,}', 'workflow run')}."),
                               _ticks(min(n, 96)) + f'<p class="cap"><span>One PR</span><span>{n:,} runs</span></p>',
                               metric="CI runs per merged PR"))
        w = c.get("wait")
        if w:
            num, unit = rend._wait_text(w["hours"]).split(" ", 1)
            out.append(_screen("wait", "Then every push waited.", _fig("~" + num, most),
                               esc(f"{w['median_push_min']:.1f} min per push (p50), "
                                   f"{w.get('p90_push_min', w['median_push_min']):.1f} at p90, "
                                   f"times about {w['pushes_per_pr']:.0f} pushes per merged PR."
                                   if "median_push_min" in w and "pushes_per_pr" in w else
                                   "The median wait after a push, times pushes per merged PR."),
                               '<div class="pipe" aria-hidden="true"><span>push</span><b><i></i></b>'
                               '<span class="p1">green</span></div>', metric=f"{unit.capitalize()} of PR wait on CI"))
    if m.get("minutes_total"):
        days = m["minutes_total"] / 1440
        # monthly holds averages a month: the year's jobs are the jobs a month times the months
        jobs = m["jobs"] * m["minutes_total"] / m["minutes"] if m.get("jobs") and m.get("minutes") else None
        duo = (f'<div class="duo"><p><b>{esc(rend._mins(m, m["minutes_total"]))}</b><span>CI minutes</span></p>'
               + (f'<p><b>{esc(rend._mins(m, jobs))}</b><span>CI jobs</span></p>' if jobs else "") + '</div>')
        if days >= 2:
            # exact when sling counted the minutes, as on the card's own tile
            fig = f"{int(days):,}" if m.get("exact") else rend._about(days)
            out.append(_screen("minutes", "The runners kept busy.", _fig(fig, most), esc(_span_words(days)),
                               _year(min(365, int(round(days)))), metric=f"Days of CI compute time in {year}",
                               more=duo))
        else:
            out.append(_screen("minutes", "The runners kept busy.", _fig(rend._mins(m, m["minutes_total"]), most),
                               "", "", metric=f"CI minutes in {year}"))
    runs = wc.display(c["runs"])
    if runs:
        b = c.get("busiest")
        hot = (f"{rend.month_name(b[0])} ran hottest."
               if b and b[1].value > 0 and wc.display(b[1]) else "")
        out.append(_screen("runs", "All of it, run by run.", _fig(runs, most), esc(hot),
                           _grid(c.get("strip") or [], partial), metric=f"CI runs in {year}"))
    bd = c.get("busiest_day")
    if bd:
        d = datetime.fromisoformat(bd["day"])
        found = not bd.get("weeks_exact")
        out.append(_screen("day", "The biggest CI day we found." if found else "Your busiest day.",
                           _fig(f"{bd['value']:,}", most), esc(_rate_words(bd["value"])),
                           _week(rend.WEEKDAYS[d.weekday()]),
                           metric=f"CI runs on {rend.WEEKDAYS[d.weekday()]} {rend.day_long(bd['day'])}"))
    ps = c.get("pr_stats")
    if ps and ps.get("biggest"):
        big = ps["biggest"]
        sub = (f'<span class="mono">#{big["number"]}</span> ' if big.get("number") else "") + (
            f'<span class="mono">+{big["additions"]:,}</span> <span class="mono del">−{big["deletions"]:,}</span>')
        title = rend.clean_title(big.get("title"))
        sub = (f'<span class="prt">{esc(title)}</span><br>' if title else "") + sub
        out.append(_screen("big-pr", "And one PR was a monster.", _fig(f"{big['lines']:,}", most), sub,
                           metric="Lines changed in the biggest PR"))
    keys = [sc["key"] for sc in out]
    if "minutes" in keys and "prs" in keys:  # total CI compute comes right after the PRs merged
        out.insert(keys.index("prs") + 1, out.pop(keys.index("minutes")))
    ad = ad_screen(c, est, head, name, year)
    for k, sc in enumerate(out[1:]):  # the grounds take turns after the intro
        sc["tone"] = TONES[k % len(TONES)]
        if handle and "tag" not in sc:
            sc["tag"] = mask["long"] if mask else handle  # whose figure it is: the repo, or the owner on the PRs screen
            sc["bare"] = bool(mask)  # "Busiest repo in @owner" already says it is a repo
    if ad:
        out.append(ad)
    return out


def _intro(window_label: str, handle: Optional[str]) -> str:
    """The opening: YOUR YEAR IN CI, the year stacked in two halves, the repo underlined."""
    yr = window_label if window_label.isdigit() else "12 mo"
    halves = [yr[:2], yr[2:]] if len(yr) == 4 and yr.isdigit() else [yr]
    rows = "".join(f'<p class="ifit iyear">{esc(h)}</p>' for h in halves)
    return (f'<div class="istack"><div class="ihead"><p class="ifit ikick">Your year in CI</p>'
            f'<p class="isub">in GitHub Actions</p></div>{rows}'
            f'<p class="ifit irepo" data-max=".058">{esc(handle or "Your team")}</p></div>')


SPEEDUP = 2.32  # StarSling Runners against GitHub-hosted runners, "up to", as the report states it
SETUP_PROMPT = "Read https://docs.starsling.dev/start.md then set me up on StarSling."
MOVE_PROMPT = "Read https://docs.starsling.dev/start.md then move my remaining workflows onto StarSling."


def _receipt(lines: list, label: str, fig: str, unit: str, bars: list, src: str) -> str:
    rows = "".join(f'<div class="rl" style="--i:{i}"><span class="op">{esc(op)}</span><span class="rk">{esc(k)}</span>'
                   f'<span class="dots"></span><span class="rv">{esc(v)}</span></div>' for i, (op, k, v) in enumerate(lines))
    # data-driven: --w is each bar's share of the larger
    lanes = "".join(f'<div class="lane{" ss" if i else ""}"><span class="ln">{esc(n)}</span>'
                    f'<span class="lb"><i style="--w:{w:.3f}"></i></span><span class="lv">{esc(v)}</span></div>'
                    for i, (n, v, w) in enumerate(bars))
    u = f'<span class="u">{esc(unit)}</span>' if unit else ""
    return (f'<div class="rcpt">{rows}<div class="rr"></div><p class="adlab">{esc(label)}</p>'
            f'<p class="adfig">{rend._num(fig)}{u}</p><div class="race">{lanes}</div>'
            f'<p class="src"><span class="sq"></span>{esc(src)}</p></div>')


def _k(x: float) -> str:
    """A dollar bar label: $41.2k."""
    return f"${x / 1000:,.1f}k" if x >= 1000 else rend.usd(x)


def ad_screen(c: dict, est: Optional[dict], head: Optional[dict], name: Optional[str], year: str) -> Optional[dict]:
    """StarSling's slide, worked from this repo's own year: for a repo already on
    StarSling a thank-you with its StarSling compute; for a priced comparison with a
    clear saving the dollars, credit and StarSling's price; otherwise its
    GitHub-hosted compute at StarSling's speed. None without the figures for one."""
    if not est:
        return None
    m = c.get("monthly") or {}
    total = m.get("minutes_total") or 0
    whose = f'<span class="nw">{esc(name)}</span>’s' if name else "Your"
    lines = None
    if est.get("on_starsling"):
        ss = est.get("already_starsling_minutes") or 0
        if not total or ss <= 0:
            return None
        # the total is never under the StarSling minutes (`we.estimate`), and the share is the
        # sampled split of runner time, not one count over another read another way
        total = max(total, ss)
        share = est.get("starsling_share")
        share = min(1.0, ss / total) if share is None else min(1.0, share)
        d_all, d_ss = total / 1440, ss / 1440
        whole = f"{int(round(ss)):,}" if est.get("already_starsling_exact") else rend._about(ss)
        body = _receipt([("", f"CI compute, {year}", f"{rend._about(d_all)} days"),
                         ("", "On StarSling Runners", f"{rend._about(d_ss)} days"),
                         ("", "Share of the year", rend.about_pct(share))],
                        "Of CI compute on StarSling Runners", rend._about(d_ss), "days",
                        [("All CI", f"{rend._about(d_all).lstrip('~')} d", 1.0),
                         ("StarSling", f"{rend._about(d_ss).lstrip('~')} d", min(1.0, ss / total))],
                        f"From this repo’s {whole} StarSling minutes")
        head_line = f'Thanks for running on StarSling, {esc(name) if name else "team"}.'
        return _ad(head_line, body, "Thank you", "From StarSling", "Move the rest of your CI", MOVE_PROMPT,
                   "Copy prompt", "thanks")
    undecided = bool(head) and rend._undecided(head)
    # a public repo that pays for no runner gets no dollars, as in the report
    if est.get("comparable") and not we.prices_nothing(est) and est.get("saving", 0) > 0 and not undecided:
        net, ss = est["current_net"], est["starsling"]
        gross = net + (est.get("free_github") or 0) + (est.get("free_blacksmith") or 0)
        lines = [("", f"Your runners, {year} (est.)", rend.usd(gross))]
        if est.get("free_github"):
            lines.append(("−", "GitHub Free credit", rend.usd(est["free_github"])))
        if est.get("free_blacksmith"):
            lines.append(("−", "Blacksmith free minutes", rend.usd(est["free_blacksmith"])))
        lines.append(("−", "Same jobs on StarSling", rend.usd(ss)))
        # pooled allowances make the saving a floor: "at least", as the report says
        body = _receipt(lines, f"Back in {year} · {'at least ' if est.get('free_pooled') else ''}{rend.pct(est['saving_pct'])} less", "~$" + rend._about(est["saving"]).lstrip("~"), "",
                        [("Now", _k(net), 1.0), ("StarSling", _k(ss), ss / net)],
                        "Priced job by job from this repo’s runs")
    else:
        rows = est.get("providers") or {}
        # only the shapes StarSling runs (Linux x64): no speed claim on Windows, macOS or ARM
        gh_rows = rows.get(wr.GITHUB, [])
        gh_rt = sum(r["runtime_min"] for r in gh_rows if r.get("on_starsling", True))
        pub = est.get("public_offered_minutes") or 0
        linux_only = pub < (est.get("public_free_minutes") or 0) or any(not r.get("on_starsling", True) for r in gh_rows)
        all_rt = sum(r["runtime_min"] for rr in rows.values() for r in rr) + (est.get("public_free_minutes") or 0)
        gh = (gh_rt + pub) / all_rt * total if all_rt and total else 0
        days = gh / 1440
        if days < 2:
            # CI on its own runners: their hardware is unknown, so only StarSling's published figure
            own = _own_runner_minutes(rows, all_rt, total)
            if own / 1440 < 2:
                return None
            # every GitHub-hosted minute, Windows and macOS included: the speed test above
            # counts only Linux x64, but this line is subtracted from the year's compute
            gh_all = (sum(r["runtime_min"] for r in gh_rows) + (est.get("public_free_minutes") or 0)) / all_rt * total
            return _own_runners_ad(name, year, total, own, gh_all)
        fast = days / SPEEDUP
        kind = "GitHub-hosted Linux" if linux_only else "GitHub-hosted"
        label = "CI compute, " + year if gh >= 0.95 * total else f"{kind} compute, {year}"
        body = _receipt([("", label, f"{rend._about(days)} days"),
                         ("÷", "StarSling Runners, up to", f"{SPEEDUP}× faster")],
                        "Of CI compute, as little as", rend._about(fast), "days",
                        [("Now", f"{rend._about(days).lstrip('~')} d", 1.0),
                         ("StarSling", f"{rend._about(fast).lstrip('~')} d", 1 / SPEEDUP)],
                        f"From {rend._about(gh)} {kind} minutes")
    return _ad(f"{whose} year, if it ran on StarSling Runners.", body, "Ad", "Sponsored",
               "Paste into your coding agent", SETUP_PROMPT, "Copy setup prompt", "pitch")


def _own_runner_minutes(rows: dict, all_rt: float, total: float) -> float:
    """The year's CI minutes on self-hosted runners: jobs whose labels say self-hosted,
    scaled from the sampled runtimes to the year's minutes. Runners of other providers,
    whose labels do not say so, are not counted as the repo's own."""
    own_rt = sum(r["runtime_min"] for rr in rows.values() for r in rr if "self-hosted" in (r.get("runner_type") or ""))
    return own_rt / all_rt * total if all_rt and total else 0


def _own_runners_ad(name: Optional[str], year: str, total: float, own: float, gh: float) -> dict:
    """StarSling's slide for CI on the repo's own runners: their hardware is unknown, so it
    names the compute and StarSling's published speed against GitHub-hosted runners."""
    d_own, d_gh = own / 1440, gh / 1440
    top = max(d_own, d_gh)  # GitHub-hosted can be the larger: Windows jobs never earn the speed slide
    if d_gh >= 2:
        gh_long, gh_short = f"{rend._about(d_gh)} days", f"{rend._about(d_gh).lstrip('~')} d"
    else:
        gh_long, gh_short = f"{rend._about(gh / 60)} hours", f"{rend._about(gh / 60).lstrip('~')} h"
    body = _receipt([("", f"CI compute, {year}", f"{rend._about(total / 1440)} days"),
                     ("−", "On GitHub-hosted runners", gh_long)],
                    "CI compute on your own runners", rend._about(d_own), "days",
                    [("Yours", f"{rend._about(d_own).lstrip('~')} d", max(d_own / top, 0.01)),
                     ("GitHub", gh_short, max(d_gh / top, 0.01))],
                    f"StarSling Runners: up to {SPEEDUP}× faster than GitHub-hosted")
    whose = f'<span class="nw">{esc(name)}</span>’s' if name else "your"
    return _ad(f"Hand {whose} runners to StarSling.", body, "Ad", "Sponsored", "Paste into your coding agent",
               SETUP_PROMPT, "Copy setup prompt", "own")


def _ad(headline: str, body: str, tag: str, by: str, panel: str, prompt: str, button: str, kind: str) -> dict:
    """The teal slide; `headline` is HTML already escaped."""
    html_ = (f'<div class="adtop"><span class="adtag">{esc(tag)}</span><span>{esc(by)}</span>'
             f'<span class="adb">{rend.LOGO_SVG}StarSling</span></div>'
             f'<p class="adh">{headline}</p>{body}'
             f'<div class="adbox"><p class="adl">{esc(panel)}</p><p class="adq">{esc(prompt)}</p>'
             f'<button type="button" class="adcta" data-copy="{esc(prompt)}"><span>{esc(button)}</span>'
             f'<span aria-hidden="true">⧉</span></button></div>')
    return {"key": "ad", "body": html_, "kind": kind}


def _screen_html(s: dict, i: int) -> str:
    if s["key"] == "ad":
        return (f'<section class="scr t-teal ad-{s["kind"]}" data-key="ad" aria-label="StarSling" hidden>'
                f'{s["body"]}</section>')
    if s["key"] == "intro":
        return (f'<section class="scr t-intro" data-key="intro" aria-label="Your year in CI"{" hidden" if i else ""}>'
                f'<div class="irings" aria-hidden="true">{rend.LOGO_SVG}</div>{s["body"]}'
                f'<div class="sart">{s["art"]}</div></section>')
    # tease and sub are HTML already escaped where they are built (a name in nowrap, mono numbers)
    tease = f'<p class="stease">{s["tease"]}</p>' if s["tease"] else ""
    sub = f'<p class="ssub">{s["sub"]}</p>' if s["sub"] else ""
    # the figure's name sits right under it
    metric = f'<p class="metric">{esc(s["metric"])}</p>' if s["metric"] else ""
    kind = "org" if s.get("org") else "repo"
    tag = (f'<p class="stag{" org" if s.get("org") else ""}">{esc(s["tag"])}'
           + ("" if s.get("bare") else f'<span class="sk">{kind}</span>') + '</p>'
           if s.get("tag") else "")
    return (f'<section class="scr t-{s["tone"]}" data-key="{s["key"]}" aria-label="{esc(s["metric"])}"'
            f'{" hidden" if i else ""}>{tag}{tease}'
            f'<div class="sfront">{s["body"]}{metric}{sub}{s.get("more", "")}</div><div class="sart">{s["art"]}</div></section>')


BURST = ("#2fc6df", "#00a8c6", "#f2c14e", "#e0303f", "#f2fbfd")


def _burst() -> str:
    """Square run ticks thrown once from behind the card as it lands."""
    out = []
    for i in range(22):
        ang = i * 360 / 22 + (i % 3) * 7
        # data-driven: each tick's angle, reach, colour and delay
        out.append(f'<i style="--a:{ang:.0f}deg;--r:{34 + (i * 37) % 22}cqi;--c:{BURST[i % len(BURST)]};'
                   f'--d:{(i % 4) * 40}ms"></i>')
    return f'<div class="burst" aria-hidden="true">{"".join(out)}</div>'


def render_story(c: dict, handle: Optional[str], window_label: str, est: Optional[dict] = None,
                 head: Optional[dict] = None) -> str:
    """The story stage; its last screen is filled with the card by the script."""
    ss = screens(c, handle, window_label, est, head)
    bars = "".join("<i><b></b></i>" for _ in range(len(ss) + 1))
    body = "".join(_screen_html(s, i) for i, s in enumerate(ss))
    return f"""<div class="story" id="story" hidden>{rend.LOGO_DEFS}
<div class="stage" id="stage" tabindex="-1" role="region" aria-roledescription="story" aria-label="CI Wrapped {esc(window_label)}">
<div class="sbar" aria-hidden="true">{bars}</div>
<div class="shead"><span class="wordmark"><span>CI Wrapped</span></span>
<span class="sctl"><button type="button" id="s-pause" aria-label="Pause">Pause</button>
<button type="button" id="s-skip">Skip to card</button></span></div>
{body}
<section class="scr t-card" data-key="card" aria-label="Your card" hidden>{_burst()}<div class="slot" id="card-slot"></div>
<p class="sfoot"><button type="button" class="srep" id="s-replay">Replay</button>
<button type="button" class="srep" id="s-report">See the full report</button></p></section>
<span class="sr" role="status" id="s-said"></span>
</div>
<button type="button" class="snav prev" id="s-prev" aria-label="Previous">&larr;</button>
<button type="button" class="snav next" id="s-next" aria-label="Next">&rarr;</button>
</div>"""


STORY_CSS = """
/* ---- story: a 9:16 stage, full screen on a phone, centred with arrows on a desk ---- */
html.storying,html.storying body{overflow:hidden;height:100%}
html.storying main>.card-wrap,html.storying main>.share{display:none}
.stage:focus{outline:none}
@media print{.story{display:none!important}html.storying,html.storying body{overflow:visible;height:auto}}
.sdefs{position:absolute;width:0;height:0;overflow:hidden}
.story{position:fixed;inset:0;z-index:10;display:grid;place-items:center;
background:radial-gradient(60% 50% at 50% 50%,rgb(0 168 198 / .12),transparent 70%),#050506}
.story[hidden]{display:none}
.stage{--ground:#08080a;--ink:#f4f7f8;--soft:rgb(244 247 248 / .72);--acc:#00a8c6;--line:rgb(244 247 248 / .2);
--grid:rgb(244 247 248 / .07);--wash:rgb(0 168 198 / .16);
position:relative;container-type:size;overflow:hidden;width:min(100vw,calc((100dvh - 40px) * 9 / 16));
height:min(100dvh,calc(100vw * 16 / 9));max-height:calc(100dvh - 40px);color:var(--ink);
background:radial-gradient(70% 45% at 8% 12%,var(--wash),transparent 70%),var(--ground);
touch-action:pan-y;user-select:none;-webkit-user-select:none}
@media (max-width:600px),(max-height:560px){.stage{width:100vw;height:100dvh;max-height:none}}
.stage::before{content:"";position:absolute;inset:0;pointer-events:none;opacity:.7;
background:radial-gradient(circle,var(--grid) 0 1.2px,transparent 1.6px);background-size:22px 22px;
mask-image:linear-gradient(180deg,transparent,#000 30%,#000 70%,transparent)}
/* grounds: paper white, Munsell blue and black in turn; black for the intro and the card, teal for StarSling */
.t-intro,.t-black,.t-card{--ground:#08080a;--ink:#f4f7f8;--soft:rgb(244 247 248 / .72);--acc:#00a8c6;--line:rgb(244 247 248 / .2);
--grid:rgb(244 247 248 / .07);--wash:rgb(0 168 198 / .16)}
.t-light{--ground:#f4f7f8;--ink:#08080a;--soft:rgb(8 8 10 / .7);--acc:#0990a6;--line:rgb(8 8 10 / .2);
--grid:rgb(8 8 10 / .08);--wash:rgb(0 168 198 / .12)}
.t-munsell{--ground:#00a8c6;--ink:#08080a;--soft:rgb(8 8 10 / .78);--acc:#08080a;--line:rgb(8 8 10 / .3);
--grid:rgb(8 8 10 / .12);--wash:rgb(255 255 255 / .22)}
.t-teal{--ground:#31baba;--ink:#08080a;--soft:rgb(8 8 10 / .72);--acc:#08080a;--line:rgb(8 8 10 / .35);
--grid:rgb(8 8 10 / .1);--wash:rgb(255 255 255 / .24)}
.stage.t-munsell,.stage.t-teal{background:radial-gradient(110% 60% at 90% 6%,var(--wash),transparent 60%),var(--ground)}
.sbar{position:absolute;z-index:3;left:12px;right:12px;top:12px;display:flex;gap:4px}
.sbar i{flex:1;height:3px;background:color-mix(in srgb,var(--ink) 22%,transparent);overflow:hidden}
.sbar b{display:block;height:100%;background:var(--acc);transform:scaleX(0);transform-origin:left}
.sbar i.done b{transform:none}
.sbar i.now b{animation:fill var(--dur,6s) linear forwards}
.stage.paused .sbar i.now b{animation-play-state:paused}
@keyframes fill{to{transform:none}}
.shead{position:absolute;z-index:3;left:16px;right:12px;top:22px;display:flex;align-items:center;
justify-content:space-between;gap:8px}
.shead .wordmark{display:inline-flex;align-items:center;gap:8px;font:700 15px/1 Afacad,sans-serif;letter-spacing:.08em;
text-transform:uppercase;color:var(--ink)}
.slogo{width:17px;height:17px;flex:none}
.sctl{display:flex;gap:6px}
.sctl button,.srep{font:500 11px/1 'Geist Mono',monospace;letter-spacing:.12em;text-transform:uppercase;border-radius:0;
color:var(--ink);background:transparent;border:0;box-shadow:0 0 0 1px color-mix(in srgb,var(--ink) 40%,transparent) inset;
padding:0 12px;min-height:40px;cursor:pointer}
.sctl button:focus-visible,.srep:focus-visible,.snav:focus-visible,.adcta:focus-visible{outline:2px solid var(--ink);outline-offset:2px}
.scr{position:absolute;inset:0;color:var(--ink);display:flex;flex-direction:column;padding:84px 24px 28px}
.scr[hidden]{display:none}
.stease{margin:10px 0 0;font:600 clamp(28px,10cqi,44px)/1.04 Afacad,sans-serif;letter-spacing:-.01em;
text-wrap:balance;max-width:16ch}
.nw{white-space:nowrap}
/* whose figure: the repo outlined, the owner's every repo filled */
.stag{align-self:flex-start;margin:0;padding:5px 9px;border:1.5px solid var(--ink);color:var(--ink);
font:500 clamp(11px,3.2cqi,14px)/1 'Geist Mono',monospace;letter-spacing:.02em;max-width:100%;
overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.stag.org{background:var(--ink);color:var(--ground)}
.stag .sk{margin-left:.7em;padding-left:.7em;border-left:1px solid currentColor;opacity:.7;text-transform:uppercase;letter-spacing:.14em;font-size:.85em}
.ssub .prt{display:inline-block;margin-bottom:.3em;font-weight:600;color:var(--ink)}
.sfront .duo{margin-top:3cqh}
.sfront{position:relative;z-index:1;flex:none;margin:auto 0}
/* the figure centred in the room left under the title; the picture gives way when room runs
   out, so a tall figure never runs under it */
.sfig{margin:0;font:700 min(calc(var(--fs) * 1cqi),24cqh)/.86 Afacad,sans-serif;letter-spacing:-.025em;white-space:nowrap;color:var(--ink)}
.sfig .mk{font-style:normal;font-size:.42em;vertical-align:.95em;margin-right:.04em;color:var(--ink);opacity:.55}
.scr:not(.t-card) .metric{margin:.45em 0 0;font:700 clamp(24px,8.4cqi,38px)/1.02 Afacad,sans-serif;letter-spacing:.02em;
text-transform:uppercase;color:var(--acc);text-wrap:balance}
.ssub{margin:14px 0 0;font:500 clamp(15px,4.6cqi,19px)/1.35 Geist,sans-serif;color:var(--soft);text-wrap:balance;max-width:32ch}
.mono{font-family:'Geist Mono',monospace;font-size:.92em;color:var(--ink)}.mono.del{opacity:.65}
.sart{position:relative;flex:0 1 auto;min-height:0;max-height:26cqh;margin-top:2.4cqh;overflow:hidden;display:flex;flex-direction:column;justify-content:flex-end}
.sart:empty{display:none}
.stap{display:inline-block;font:500 12px/1 'Geist Mono',monospace;letter-spacing:.16em;text-transform:uppercase;color:var(--acc)}
.stap::after{content:" \\2192"}
/* the intro: YOUR YEAR IN CI, the year in two halves, the repo underlined, the mark turning slowly behind */
.t-intro .irings{position:absolute;right:-38%;top:6%;width:120%;opacity:.16;color:var(--ink);pointer-events:none}
.t-intro .irings .slogo{width:100%;height:auto}
.t-intro .istack{flex:1;min-height:0;display:flex;flex-direction:column;justify-content:space-between;gap:2cqh;margin-top:1cqh;position:relative;z-index:1}
.ifit{margin:0;white-space:nowrap;color:var(--ink);font:700 calc(var(--fs,12) * 1cqi)/.86 Afacad,sans-serif;align-self:flex-start}
.ikick{--fs:11.5;text-transform:uppercase;letter-spacing:.01em;color:var(--acc)}
.iyear{font-size:min(92cqi,39cqh);letter-spacing:-.06em;line-height:.74;margin:-1cqh 0;align-self:center}
.ihead{display:flex;flex-direction:column;gap:1.2cqh}
.isub{margin:0;font:600 6.4cqi/1 Afacad,sans-serif;color:var(--ink);opacity:.85}
.irepo{--fs:8;font-weight:600;letter-spacing:-.01em;padding-bottom:2.4cqh;border-bottom:2px solid var(--acc);align-self:stretch;
overflow:hidden;text-overflow:ellipsis}
.t-intro .sart{position:static;margin-top:2.4cqh;max-height:none}
/* the pictures */
.sbars{display:flex;align-items:flex-end;gap:5px;height:18cqh;flex-shrink:0}
.sbars .bar{flex:1;height:100%;display:flex;flex-direction:column;justify-content:flex-end;gap:6px;position:relative}
.sbars .bar i{display:block;height:calc(var(--h) * 100% - 18px);min-height:2px;background:color-mix(in srgb,var(--ink) 30%,transparent);
transform-origin:bottom}
.sbars .bar.pk i{background:var(--ink)}
.sbars .bar.so i{background:transparent;box-shadow:0 0 0 1.5px var(--ink) inset}
/* centred with translate, not transform: the entry animation ends on transform:none */
.sbars .pkv{position:absolute;left:50%;translate:-50% 0;bottom:calc(var(--h) * (100% - 18px) + 32px);
font:600 3.4cqi/1 'Geist Mono',monospace;font-style:normal;color:var(--ink);white-space:nowrap}
.sbars .pkv.end{left:auto;right:0;translate:none}
.sbars b,.sgrid b{font:500 10px/1 'Geist Mono',monospace;text-align:center;color:var(--soft)}
.callout{display:flex;flex-direction:column;gap:.4cqh;margin:0 0 7cqh}
.callout span,.cap,.duo span,.pipe{font:500 3.2cqi/1 'Geist Mono',monospace;letter-spacing:.12em;text-transform:uppercase}
.callout span{color:var(--soft)}
.callout strong{font:700 8cqi/1 Afacad,sans-serif;color:var(--ink)}
.ticks{display:grid;grid-template-columns:repeat(12,1fr);gap:1.4cqi}
.ticks i{aspect-ratio:1;background:var(--ink)}
.ticks i:first-child{outline:2px solid var(--ink);outline-offset:2px}
.cap{display:flex;justify-content:space-between;margin:1.6cqh 0 0;color:var(--ink)}
.pipe{display:flex;align-items:center;gap:3cqi;color:var(--soft)}
.pipe b{flex:1;height:1.6cqh;background:color-mix(in srgb,var(--ink) 14%,transparent);position:relative;overflow:hidden}
.pipe b i{position:absolute;inset:0;background:var(--acc);transform-origin:left}
.pipe .p1{color:var(--acc)}
.yr{display:grid;grid-template-columns:repeat(31,1fr);gap:2px;margin-bottom:2.4cqh;position:relative;overflow:hidden}
/* the year grid always shows whole and full width; on a short screen the figure above it
   gives way instead */
.sart:has(>.yr){flex:none;max-height:none}
.scr:has(>.sart>.yr) .sfig{font-size:min(calc(var(--fs) * 1cqi),24cqh,calc(40cqh - 162px))}
.yr i{aspect-ratio:1;background:color-mix(in srgb,var(--ink) 18%,transparent)}
.yr i.on{background:var(--ink)}
.yr .wipe,.sgrid .wipe{position:absolute;inset:0;background:var(--ground);transform-origin:right;transform:scaleX(0)}
.duo{display:grid;grid-template-columns:1fr 1fr;gap:4cqi;border-top:1px solid var(--line);padding-top:2.4cqh}
.duo p{margin:0;display:flex;flex-direction:column;gap:.6cqh}
.duo b{font:700 9.5cqi/1 Afacad,sans-serif;color:var(--ink)}
.duo span{color:var(--soft)}
.sgrid{display:flex;justify-content:space-between;gap:4px;position:relative}
.sgrid .mo{display:flex;flex-direction:column;align-items:center;gap:6px}
.sgrid .g{display:grid;grid-template-columns:repeat(4,1fr);gap:1px}
.sgrid .g i{width:calc((100cqi - 128px) / 48);aspect-ratio:1;background:color-mix(in srgb,var(--ink) 14%,transparent)}
.sgrid .g i.on{background:var(--ink)}
.t-black .sgrid .g i.on{background:var(--acc)}
.sgrid .nl .g{opacity:.45}.sgrid .so i.on{background:transparent;box-shadow:0 0 0 1px var(--ink) inset}
.sgrid b{color:var(--ink);font-size:11px}
.sweek{list-style:none;margin:0;padding:0;display:grid;gap:2px;font:700 clamp(18px,6cqi,26px)/1 Afacad,sans-serif;
letter-spacing:-.01em;text-transform:uppercase}
.sweek li{color:color-mix(in srgb,var(--ink) 18%,transparent)}
.sweek li.on{color:var(--ink)}
.sweek li.on::after{content:"";display:inline-block;width:.42em;height:.42em;margin-left:.3em;background:var(--acc);vertical-align:.12em}
/* StarSling's slide: a receipt worked from the repo's own year */
.scr.t-teal{padding:84px 24px 24px;color:var(--ink)}
.adtop{display:flex;align-items:center;gap:10px;font:500 11px/1 'Geist Mono',monospace;letter-spacing:.14em;text-transform:uppercase;color:var(--soft)}
.adtag{background:#08080a;color:#31baba;padding:4px 7px}
.adb{margin-left:auto;display:inline-flex;align-items:center;gap:6px;color:#08080a;font-weight:700}
.adb .slogo{width:15px;height:15px}
.adh{margin:3cqh 0 0;font:700 8.6cqi/1 Afacad,sans-serif;letter-spacing:-.01em;text-wrap:balance}
.rcpt{margin-top:auto;border-top:2px solid #08080a;padding-top:2cqh}
.rl{display:grid;grid-template-columns:5cqi auto 1fr auto;align-items:baseline;gap:1.6cqi;margin-bottom:1.3cqh;
font:500 3.3cqi/1.2 'Geist Mono',monospace;letter-spacing:.03em}
.rl .op,.rl .rv{font-weight:700}
.rl .dots{border-bottom:2px dotted rgb(8 8 10 / .4);transform:translateY(-.35em)}
.rr{border-top:2px solid #08080a;margin:1.8cqh 0 2.2cqh}
.adlab{margin:0;font:700 4.4cqi/1 Afacad,sans-serif;letter-spacing:.04em;text-transform:uppercase}
.adfig{margin:.8cqh 0 0 -1.5cqi;font:700 min(30cqi,15cqh)/.8 Afacad,sans-serif;letter-spacing:-.045em;white-space:nowrap}
.adfig .mk{font-style:normal;font-size:.5em;vertical-align:.6em;opacity:.6}
.adfig .u{font-size:.34em;letter-spacing:0;margin-left:2cqi}
.race{margin-top:2.6cqh;display:grid;gap:1.2cqh}
.lane{display:grid;grid-template-columns:22cqi 1fr 16cqi;align-items:center;gap:2.4cqi;
font:500 3.2cqi/1 'Geist Mono',monospace;letter-spacing:.06em;text-transform:uppercase}
.lb{height:3.2cqh;background:rgb(8 8 10 / .14);position:relative}
.lb i{position:absolute;inset:0;background:rgb(8 8 10 / .38);transform-origin:left;transform:scaleX(var(--w))}
.lane.ss{font-weight:700}.lane.ss .lb i{background:#08080a}
.lv{text-align:right;font-weight:600}
.src{display:flex;align-items:center;gap:2cqi;margin:2.2cqh 0 0;font:500 2.8cqi/1 'Geist Mono',monospace;
letter-spacing:.08em;text-transform:uppercase;color:var(--soft)}
.src .sq{width:1.8cqi;height:1.8cqi;background:#08080a}
.adbox{margin-top:3.4cqh;background:#08080a;color:#f4f7f8;padding:4.4cqi;user-select:text;-webkit-user-select:text}
.adl{margin:0 0 1.2cqh;font:500 2.8cqi/1 'Geist Mono',monospace;letter-spacing:.14em;text-transform:uppercase;color:#31baba}
.adq{margin:0;font:3.4cqi/1.45 'Geist Mono',monospace;overflow-wrap:anywhere}
.adcta{margin-top:2cqh;width:100%;display:flex;justify-content:space-between;align-items:center;padding:3.6cqi 4cqi;
background:#31baba;color:#08080a;border:0;border-radius:0;cursor:pointer;
font:600 3.6cqi/1 'Geist Mono',monospace;letter-spacing:.06em;text-transform:uppercase}
/* the card */
.stage.t-card .sctl{visibility:hidden}
.scr.t-card{padding:64px 12px 16px;align-items:center;overflow-x:hidden;overflow-y:auto;user-select:text;-webkit-user-select:text}
.slot{width:100%;max-width:min(100%,calc((100cqh - 170px) * .75));display:flex;flex-direction:column;gap:24px;padding-top:20px}
.slot .card-wrap{max-width:none}
.slot .share{margin:0;justify-content:center;font-size:13px}
.slot #post-text{display:none}
.slot #post-text.shown{display:block}
.sfoot{margin:24px 0 0;display:flex;gap:12px}
.srep{color:#f4f7f8;box-shadow:0 0 0 1px rgb(244 247 248 / .45) inset}
.snav{position:absolute;top:50%;width:44px;height:44px;margin-top:-22px;font:400 18px/1 Geist,sans-serif;border-radius:0;
color:#f4f7f8;background:transparent;border:0;box-shadow:0 0 0 1px rgb(244 247 248 / .35) inset;cursor:pointer}
.snav.prev{right:calc(50% + min(50vw,(100dvh - 40px) * 9 / 32) + 18px)}
.snav.next{left:calc(50% + min(50vw,(100dvh - 40px) * 9 / 32) + 18px)}
.snav:disabled{opacity:.3;cursor:default}
@media (max-width:600px),(max-height:560px){.snav{display:none}}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
/* motion: one beat a screen, transform and opacity only */
@media (prefers-reduced-motion:no-preference){
.scr.in .stag,.scr.in .stease,.scr.in .adh{animation:sin .7s var(--ease) both .05s}
.scr.in .sfront{animation:sup .8s var(--ease) both .55s}
.scr.in .sart{animation:sin .7s var(--ease) both .8s}
.scr.in .sbars .bar i{animation:sgrow .9s var(--ease) both;animation-delay:calc(.9s + var(--i) * 45ms)}
.scr.in .sbars .pkv{animation:sin .5s var(--ease) both 1.6s}
.scr.in .ticks i{animation:pop .25s cubic-bezier(.25,1,.5,1) both;animation-delay:calc(.9s + var(--i) * 18ms)}
.scr.in .pipe b i{animation:grow 1.4s cubic-bezier(.25,1,.5,1) both 1s}
.scr.in .yr .wipe,.scr.in .sgrid .wipe{animation:wipe 1.6s cubic-bezier(.25,1,.5,1) both .9s}
.scr.in .sgrid .mo,.scr.in .sweek li{animation:sin .5s var(--ease) both;animation-delay:calc(.9s + var(--i) * 50ms)}
.scr.in .sweek li.on{animation:land .6s var(--ease) both;animation-delay:calc(.9s + var(--i) * 50ms)}
.scr.in[data-key=intro] .istack>*{animation:sup .9s var(--ease) both}
.scr.in[data-key=intro] .istack>:nth-child(2){animation-delay:.12s}.scr.in[data-key=intro] .istack>:nth-child(3){animation-delay:.24s}
.scr.in[data-key=intro] .istack>:last-child{animation-delay:.4s}
.scr.in[data-key=intro] .irings .slogo{animation:spin 90s linear infinite}
.scr.in[data-key=intro] .stap{animation:sin .6s var(--ease) both .9s,nudge 1.8s ease-in-out 1.8s infinite}
.scr.in .rl{animation:sin .45s var(--ease) both;animation-delay:calc(.45s + var(--i) * .32s)}
.scr.in .rr,.scr.in .adlab,.scr.in .adfig,.scr.in .src{animation:sin .6s var(--ease) both 1.5s}
.scr.in .lb i{animation:grow 1.1s cubic-bezier(.25,1,.5,1) both 1.7s}
.scr.in .adbox{animation:sin .6s var(--ease) both 2s}
.scr.in.t-card .slot{animation:sin .6s var(--ease) both}
.scr.in .burst i{animation:throw 1.1s cubic-bezier(.16,1,.3,1) both;animation-delay:calc(.25s + var(--d))}
}
@media (prefers-reduced-motion:reduce){.sbar i.now b{animation:none;transform:none}}
.burst{position:absolute;left:50%;top:44%;width:0;height:0;pointer-events:none;z-index:2}
.burst i{position:absolute;width:9px;height:9px;margin:-4.5px;background:var(--c);opacity:0}
@keyframes throw{0%{opacity:1;transform:rotate(var(--a)) translateY(0) scale(1)}
80%{opacity:1}100%{opacity:0;transform:rotate(var(--a)) translateY(calc(-1 * var(--r))) rotate(140deg) scale(.6)}}
@keyframes land{from{opacity:0;transform:translateX(-10px)}to{opacity:1;transform:none}}
@keyframes nudge{0%,100%{transform:none}50%{transform:translateX(4px)}}
@keyframes sin{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
@keyframes sup{from{opacity:0;transform:translateY(28px) scale(.97)}to{opacity:1;transform:none}}
@keyframes sgrow{from{transform:scaleY(0)}to{transform:none}}
@keyframes pop{from{opacity:0;transform:scale(.4)}to{opacity:1;transform:none}}
@keyframes grow{from{transform:scaleX(0)}}
@keyframes wipe{from{transform:scaleX(1)}to{transform:scaleX(0)}}
@keyframes spin{to{transform:rotate(360deg)}}
/* ?video=1: the story as a 9:16 recording, the stage full bleed, controls and fine print off */
html.video .stage{width:100vw;height:100vh;max-height:none;border:0;border-radius:0;box-shadow:none}
html.video .sctl,html.video .stage.t-card .sctl{visibility:hidden}
html.video .share,html.video .sfoot,html.video .notes{display:none}
html.video .sart:has(>.callout){max-height:none}
html.video .snav{display:none}
html.video .scr.in .sfront{animation-delay:.1s}
html.video .scr.in .sart{animation-delay:.3s}
/* 4:5 (the default video, for X): an 864x1080 frame, padded off every edge */
html.video.v45 .sbar{left:60px;right:60px;top:52px}
html.video.v45 .shead{left:60px;right:60px;top:74px}
html.video.v45 .scr{padding:140px 60px 68px}
html.video.v45 .scr.t-card{padding:128px 60px 60px}
html.video.v45 .yr{width:min(100%,500px)}
html.video.v45 .sgrid .g i{width:calc((100cqi - 200px) / 48)}
html.video.v45 .slot{max-width:min(100%,calc((100cqh - 290px) * .75))}
html.video .scr.in .sbars .bar i{animation-duration:.6s;animation-delay:calc(.5s + var(--i) * 30ms)}
html.video .scr.in .sbars .pkv{animation-delay:1.1s}
html.video .scr.in .ticks i{animation-delay:calc(.5s + var(--i) * 12ms)}
html.video .scr.in .pipe b i{animation-duration:.9s;animation-delay:.6s}
html.video .scr.in .yr .wipe,html.video .scr.in .sgrid .wipe{animation-duration:1s;animation-delay:.6s}
html.video .scr.in .sgrid .mo,html.video .scr.in .sweek li,html.video .scr.in .sweek li.on{animation-delay:calc(.6s + var(--i) * 30ms)}
"""


STORY_JS = """(function(){
var story=document.getElementById('story'),stage=document.getElementById('stage');
if(!story||/[?&]story=0\\b/.test(location.search)){return;}
var scr=[].slice.call(stage.querySelectorAll('.scr')),segs=[].slice.call(stage.querySelectorAll('.sbar i')),
slot=document.getElementById('card-slot'),wrap=document.getElementById('card-wrap'),share=document.querySelector('.share'),
home=wrap.parentNode,after=share.nextSibling,pause=document.getElementById('s-pause'),said=document.getElementById('s-said'),
prev=document.getElementById('s-prev'),next=document.getElementById('s-next'),still=matchMedia('(prefers-reduced-motion: reduce)'),
at=-1,held=false,DUR=6000,main=document.querySelector('main'),back=null;
var vid=/[?&]video=1\\b/.test(location.search);
if(vid){document.documentElement.classList.add('video');if(!/[?&]fmt=9x16\\b/.test(location.search)){document.documentElement.classList.add('v45');}still={matches:false};
var pq=/[?&]per=(\\d+(?:\\.\\d+)?)\\b/.exec(location.search);DUR=pq?+pq[1]*1000:2500;
scr=scr.filter(function(s,j){var k=s.getAttribute('data-key');if(k!=='intro'&&k!=='ad'){return true;}
s.parentNode.removeChild(s);segs[j].parentNode.removeChild(segs[j]);return false;});
segs=[].slice.call(stage.querySelectorAll('.sbar i'));}
var vt=0,vend=0,vcu=[];
function vhold(i){var k=scr[i].getAttribute('data-key');return k==='card'?5000:(k==='prs'||k==='big-pr'?DUR+1000:DUR);}
function count(s){var els=s.querySelectorAll('.cu[data-n]');[].forEach.call(els,function(el){
if(el.getAttribute('data-keep')===null){el.setAttribute('data-keep',el.innerHTML);}
var keep=el.getAttribute('data-keep'),n=+el.getAttribute('data-n'),run=(el._run||0)+1;el._run=run;el.innerHTML=keep;
if(still.matches||!n){return;}
var mk=el.querySelector('.mk'),pre=mk&&el.firstChild===mk?mk.outerHTML:'',post=!pre&&mk?mk.outerHTML:'',
t0=null;el.innerHTML=pre+'0'+post;
if(vid){vcu.push({el:el,s:s,n:n,pre:pre,post:post,keep:keep,t0:vt});return;}
function step(t){if(el._run!==run){return;}if(!t0){t0=t;}var k=Math.min(1,(t-t0-750)/1100);if(k<0){k=0;}
var v=Math.round(n*(1-Math.pow(1-k,4)));el.innerHTML=pre+v.toLocaleString('en-US')+post;
if(k<1&&s.classList.contains('in')){requestAnimationFrame(step);}else{el.innerHTML=keep;}}
requestAnimationFrame(step);});}
function fit(s){[].forEach.call(s.querySelectorAll('.ifit:not(.iyear)'),function(el){
el.style.fontSize='';var r=document.createRange();r.selectNodeContents(el);
var k=el.getBoundingClientRect().width/(el.offsetWidth||1)||1,w=r.getBoundingClientRect().width/k,
a=el.parentNode.clientWidth*.99;if(w&&a){
el.style.fontSize=Math.min(parseFloat(getComputedStyle(el).fontSize)*a/w,s.clientHeight*(+el.getAttribute('data-max')||.07))+'px';}});}
[].forEach.call(stage.querySelectorAll('.adcta'),function(b){b.addEventListener('click',function(e){e.stopPropagation();
var t=b.getAttribute('data-copy'),l=b.querySelector('span'),was=l.textContent;
function done(ok){l.textContent=ok?'Copied':'Select the prompt above';setTimeout(function(){l.textContent=was;},2200);
if(!ok){var q=b.parentNode.querySelector('.adq'),r=document.createRange();r.selectNodeContents(q);
var sel=getSelection();sel.removeAllRanges();sel.addRange(r);}}
if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(t).then(function(){done(true);},function(){done(false);});}
else{done(false);}});});
addEventListener('resize',function(){if(at>=0){fit(scr[at]);}});
if(document.fonts&&document.fonts.ready){document.fonts.ready.then(function(){if(at>=0){fit(scr[at]);}});}
function show(i){if(i<0||i>=scr.length){return;}
if(at>=0){scr[at].classList.remove('in');scr[at].hidden=true;}
at=i;var s=scr[i];s.hidden=false;void s.offsetWidth;s.classList.add('in');
stage.className='stage '+(s.className.match(/t-[a-z]+/)||[''])[0]+(held?' paused':'');
segs.forEach(function(g,j){g.className=j<i?'done':(j===i?'now':'');});
var last=i===scr.length-1;prev.disabled=i===0;next.disabled=last;
if(last){segs[i].className='done';}
said.textContent=s.getAttribute('aria-label');if(vid){vend=vt+vhold(i);vcu=[];}fit(s);count(s);arm();
if(vid&&vstep){vstep(0);}}
function arm(){var last=at===scr.length-1;
if(last||held||still.matches){if(still.matches&&!last){segs[at].className='done';}return;}
var g=segs[at].querySelector('b');g.style.animation='none';void g.offsetWidth;g.style.animation='';
stage.style.setProperty('--dur',(vid?vhold(at):DUR)+'ms');}
segs.forEach(function(g){g.querySelector('b').addEventListener('animationend',function(){if(!held&&!vid){show(at+1);}});});
if(vid){
// ?video=1 runs on its own clock: ciWrappedVideo.step(ms) moves the story, its count-ups and every
// CSS animation on by exactly ms, whatever time a recording spends between steps.
var vstep=function(ms){vt+=ms;if(at<scr.length-1&&vt>=vend-.5){show(at+1);}
vcu.forEach(function(c){var k=Math.min(1,(vt-c.t0-750)/1100);if(k<0){k=0;}
c.el.innerHTML=k>=1?c.keep:c.pre+Math.round(c.n*(1-Math.pow(1-k,4))).toLocaleString('en-US')+c.post;});
document.getAnimations().forEach(function(a){if(a._v0===undefined){a._v0=vt;}a.pause();a.currentTime=Math.max(0,vt-a._v0);});
return scr[at].getAttribute('data-key');};
var vsum=5000;for(var vi=0;vi<scr.length-1;vi++){vsum+=vhold(vi);}
document.documentElement.setAttribute('data-video-seconds',String(vsum/1000));
window.ciWrappedVideo={step:vstep,seconds:vsum/1000};}
function hold(v){held=v;stage.classList.toggle('paused',v);pause.textContent=v?'Play':'Pause';
pause.setAttribute('aria-label',v?'Play':'Pause');}
function open(){wrap.parentNode===slot||(slot.appendChild(wrap),slot.appendChild(share));
story.hidden=false;document.documentElement.classList.add('storying');back=document.activeElement;
if(main){main.inert=true;main.setAttribute('aria-hidden','true');}show(0);stage.focus({preventScroll:true});}
function close(){home.insertBefore(wrap,after);home.insertBefore(share,after);story.hidden=true;
document.documentElement.classList.remove('storying');if(at>=0){scr[at].classList.remove('in');}
if(main){main.inert=false;main.removeAttribute('aria-hidden');}if(back&&back.focus&&back!==document.body){back.focus();}}
pause.addEventListener('click',function(e){e.stopPropagation();hold(!held);});
document.getElementById('s-skip').addEventListener('click',function(e){e.stopPropagation();show(scr.length-1);});
document.getElementById('s-replay').addEventListener('click',function(){hold(false);show(0);});
document.getElementById('s-report').addEventListener('click',function(){close();
var r=document.querySelector('.report');if(r){r.scrollIntoView();}});
prev.addEventListener('click',function(){show(at-1);});next.addEventListener('click',function(){show(at+1);});
var x0=0,y0=0,t0=0,down=false,hard=null;
stage.addEventListener('pointerdown',function(e){if(e.target.closest('button,a,.t-card,.adbox')){return;}
down=true;try{stage.setPointerCapture(e.pointerId);}catch(_){}x0=e.clientX;y0=e.clientY;t0=Date.now();hard=setTimeout(function(){hold(true);hard='held';},260);});
stage.addEventListener('pointerup',function(e){if(!down){return;}down=false;
var dx=e.clientX-x0,dy=e.clientY-y0;if(hard==='held'){hold(false);hard=null;return;}clearTimeout(hard);hard=null;
if(Math.abs(dx)>40&&Math.abs(dx)>Math.abs(dy)){show(at+(dx<0?1:-1));return;}
if(Math.abs(dx)<12&&Math.abs(dy)<12){var r=stage.getBoundingClientRect();show(at+(e.clientX-r.left<r.width/3?-1:1));}});
stage.addEventListener('pointercancel',function(){down=false;clearTimeout(hard);if(hard==='held'){hold(false);}hard=null;});
document.addEventListener('keydown',function(e){if(story.hidden){return;}
var onCtl=e.target.closest&&e.target.closest('button,a,input,select,textarea');
if(e.key===' '&&onCtl){return;}
if(e.key===' '){e.preventDefault();hold(!held);}
else if(e.key==='ArrowRight'){e.preventDefault();show(at+1);}
else if(e.key==='ArrowLeft'){e.preventDefault();show(at-1);}
else if(e.key==='Escape'){close();}
else if((e.key==='r'||e.key==='R')&&!e.metaKey&&!e.ctrlKey){hold(false);show(0);}});
var printed=-1;
addEventListener('beforeprint',function(){if(!story.hidden){printed=at;hold(true);close();}});
addEventListener('afterprint',function(){if(printed>=0){var i=printed;printed=-1;open();show(i);}});
document.addEventListener('visibilitychange',function(){if(document.hidden&&!held&&!vid){hold(true);}});
open();
})();"""
