"""Turn a ledger into the card's figures and the report's numbers.

Card figures come only from counts (exact or floor). Every dollar and minute
in the report comes from sampled runs scaled to each repo's run count, and is
labelled as an estimate with its coverage: the share of the window's counted
runs that fall in a repo and month the sample drew from (a repo needs at least
two sampled runs). A bootstrap redraw of the samples gives the range.
"""
from __future__ import annotations

import math
import random
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median as _median
from typing import Optional

import wrapped_counts as wc
import wrapped_rates as wr

COVERAGE_BAR = 0.80
COMPUTE_BOUND_S = 10 * 60
BOOTSTRAP = 200          # redraws for the range
BOOTSTRAP_SEED = 2026


F = wc.Figure.from_dict


def account_figure(ledger: dict, key: str) -> wc.Figure:
    figs = [F(r["counts"][key]) for r in ledger["repos"] if key in r["counts"]]
    if len(figs) < len(ledger["repos"]):
        figs.append(wc.Figure(0, wc.EXCLUDED))
    return wc.add(*figs) if figs else wc.Figure(0, wc.EXCLUDED)


def reconcile_totals(ledger: dict, months: list) -> None:
    """A repo whose total is not exact and whose every month has a reading takes the
    sum of its months as its total (`wc.add`: estimate when any month is one, else a
    floor). The month reads and the month strip can fill months after the total was
    set from the months read before the calls ran out (a floor of 12,500 beside
    months that add up to 159,000), and the card's runs must never read below the
    months drawn under them. An exact total stays; one summed with sling's months
    before every month was read is summed again, as any other."""
    mc = ledger.get("month_counts") or {}
    for r in ledger.get("repos") or []:
        tot = (r.get("counts") or {}).get("total")
        got = mc.get(r.get("full_name")) or {}
        if not tot or tot.get("evidence") == wc.EXACT or not months \
                or any(m not in got for m in months):
            continue
        fig = wc.add(*(F(got[m]) for m in months))
        if fig.value < int(tot.get("value") or 0):
            continue  # a total read as at least more than its months: the months missed some
        r["counts"]["total"] = dict(tot, value=fig.value, evidence=fig.evidence)


def month_strip(ledger: dict, months: list) -> Optional[list]:
    """[(month, Figure)] summed across repos, or None unless every repo with
    runs has a reading for every month."""
    mc = ledger.get("month_counts") or {}
    active = [r for r in ledger["repos"] if wc.has_runs(r)]
    if not active:
        return None
    out = []
    exact = {r["full_name"]: _exact_from_total(r, mc.get(r["full_name"]) or {}, months) for r in active}
    for m in months:
        parts = []
        for r in active:
            got = mc.get(r["full_name"], {}).get(m)
            if got is None:
                return None
            parts.append(exact[r["full_name"]].get(m) or F(got))
        out.append((m, wc.add(*parts)))
    return out


def _exact_from_total(repo: dict, mc: dict, months: list) -> dict:
    """With a repo's total exact and every month but one exact, that one month
    is the total less the rest: exact, with no further read."""
    tot = repo["counts"]["total"]
    if tot["evidence"] != wc.EXACT or any(m not in mc for m in months):
        return {}
    floors = [m for m in months if mc[m]["evidence"] != wc.EXACT]
    if len(floors) != 1:
        return {}
    rest = sum(int(mc[m]["value"]) for m in months if m != floors[0])
    v = int(tot["value"]) - rest
    return {floors[0]: wc.Figure(v, wc.EXACT)} if v >= int(mc[floors[0]]["value"]) else {}


def partial_months(ledger: dict, months: list) -> set:
    """Month keys the window covers only in part: a first month it starts
    inside, a last month it ends inside (the current month, for this year)."""
    w = ledger.get("window") or {}
    out = set()
    if not months or not w.get("start") or not w.get("end"):
        return out
    start, end = wc.parse_iso(w["start"]), wc.parse_iso(w["end"])
    if (start.day, start.hour, start.minute, start.second) != (1, 0, 0, 0):
        out.add(months[0])
    if (end + timedelta(seconds=1)).month == end.month:
        out.add(months[-1])
    return out


BEST_SHARE = 0.05  # a best line names something at least this share of the runs

# The card's CI type: (key, title, share of the runs that earns it). Shares are
# counted floors over the counted total, so a type is earned on runs that
# certainly happened. The strongest (share over its bar) wins; with none, the
# type follows the volume. Bars set from the first dogfood runs; tune them as
# real pages come in.
TYPES = [
    ("pull_request", "PR Machine", 0.50),
    ("bots", "Robot Colleague", 0.20),
    ("scheduled", "Clockwork", 0.20),
    ("cancelled", "The Canceller", 0.10),
    ("failed", "Fail Fast", 0.15),
]
CLOCK_TYPES = [  # from start times: (key, title, share of the runs)
    ("night", "The Night Shift", 0.25),     # 00:00-05:59 local
    ("weekend", "Weekend Warrior", 0.30),   # Saturday and Sunday, local
]
CLOCK_MIN_RATES = 24  # rate observations a repo needs before its bins use them
CLOCK_MIN_RUNS = 200
WAIT_MIN_PUSHES = 30  # pushes with pull-request runs needed for a wait estimate  # start times needed before a busiest day or hour is named
ALWAYS_ON = 10_000  # runs in the window for "Always On" when no share stands out


def _rate_shares(obs: list, tz) -> Optional[tuple]:
    """(weekday shares, hour shares) from [iso time, runs per second] observations
    spread over the window: each bin is the mean rate seen in it (a bin nothing
    landed in takes the overall mean), so a bin is as busy as its runs, not as
    large as the number of start times listed in it."""
    days, hours = [[0.0, 0] for _ in range(7)], [[0.0, 0] for _ in range(24)]
    for when, rate in obs:
        t = _ts(when)
        if t is None or not isinstance(rate, (int, float)):
            continue
        t = t.astimezone(tz)
        days[t.weekday()][0] += rate
        days[t.weekday()][1] += 1
        hours[t.hour][0] += rate
        hours[t.hour][1] += 1
    n = sum(c for _r, c in hours)
    if n < CLOCK_MIN_RATES:
        return None
    mean = sum(r for r, _c in hours) / n

    def shares(bins):
        m = [r / c if c else mean for r, c in bins]
        tot = sum(m) or 1.0
        return [x / tot for x in m]
    return shares(days), shares(hours)


def _stamp_shares(months: dict, counts: dict, tz) -> Optional[tuple]:
    """(weekday shares, hour shares, times seen) from the listed start times, each
    month's weighted by that month's run count."""
    days, hours, seen = [0.0] * 7, [0.0] * 24, 0
    for m, stamps in months.items():
        if not stamps:
            continue
        got = counts.get(m)
        w = (int(got["value"]) if got else len(stamps)) / len(stamps)
        for s in stamps:
            t = _ts(s[0] if isinstance(s, list) else s)
            if t is None:
                continue
            t = t.astimezone(tz)
            days[t.weekday()] += w
            hours[t.hour] += w
            seen += 1
    tot = sum(hours)
    if not tot:
        return None
    return [d / tot for d in days], [h / tot for h in hours], seen


BUSIEST_LEAD = 1.15  # an estimated busiest month must beat the next by this much


def busiest_month(strip: list) -> Optional[tuple]:
    """(month, figure) with the most runs. With the top two months exact, the
    larger (a tie names none). When either is an estimate or a floor, only
    when the leader holds BUSIEST_LEAD over the runner-up: a capped month's
    estimate is close, not exact, and a near tie names no month."""
    shown = [(m, f) for m, f in strip or [] if f.evidence != wc.EXCLUDED and f.value > 0]
    if not shown:
        return None
    ranked = sorted(shown, key=lambda mf: -mf[1].value)
    top = ranked[0]
    if len(ranked) == 1:
        return top
    if all(f.evidence == wc.EXACT for _m, f in ranked[:2]):
        return top if top[1].value > ranked[1][1].value else None
    return top if top[1].value >= BUSIEST_LEAD * ranked[1][1].value else None


def clock(ledger: dict, tz) -> Optional[dict]:
    """The night and weekend shares of the runs (in `tz`), for the CI type. A
    repo whose runs were read at spread points (its counting windows and
    sampled stretches, in `rates`) scores each weekday and hour by the mean rate
    seen there; one without them by its listed start times (a month that fits
    one page is listed whole). Repos add up by their runs. None with fewer than
    CLOCK_MIN_RUNS times listed. No busiest day or hour: start times read off
    listing pages come in bursts and are too few to rank either."""
    mc = ledger.get("month_counts") or {}
    rates = ledger.get("rates") or {}
    size = {r.get("full_name"): int((r.get("counts") or {}).get("total", {}).get("value") or 0)
            for r in ledger.get("repos") or []}
    days, hours = [0.0] * 7, [0.0] * 24
    seen = 0
    for repo, months in (ledger.get("clock") or {}).items():
        st = _stamp_shares(months, mc.get(repo) or {}, tz)
        if st is None:
            continue
        seen += st[2]
        got = _rate_shares(rates.get(repo) or [], tz) or st[:2]
        w = size.get(repo) or st[2]
        for i in range(7):
            days[i] += w * got[0][i]
        for i in range(24):
            hours[i] += w * got[1][i]
    tot = sum(hours)
    if seen < CLOCK_MIN_RUNS or not tot:
        return None
    return {"listed": seen, "night": sum(hours[0:6]) / tot, "weekend": (days[5] + days[6]) / tot}


def week(ledger: dict) -> Optional[dict]:
    """The week's shape from the days the collector counted exactly (`week`): the
    busiest weekday by its mean runs a day, the weekend's share (Saturday and
    Sunday's mean days over the week's), and the night's share (runs from 10pm to
    6am over all runs on the days counted). None without two days of every weekday
    or without a run."""
    wk = ledger.get("week") or {}
    # a busy account's days were read whole ([day, runs]): no night share then
    days = [d for d in wk.get("days") or [] if isinstance(d, list) and len(d) in (2, 4)]
    whole = any(len(d) == 2 for d in days)
    days = [d if len(d) == 4 else [d[0], 0, d[1], 0] for d in days]
    per = defaultdict(list)
    for d in days:
        per[datetime.fromisoformat(d[0]).weekday()].append(d[1] + d[2] + d[3])
    if any(len(per[k]) < 2 for k in range(7)):
        return None
    means = [sum(per[k]) / len(per[k]) for k in range(7)]
    tot = sum(means)
    runs = sum(d[1] + d[2] + d[3] for d in days)
    if not tot or not runs:
        return None
    wd = max(range(7), key=lambda i: (means[i], -i))  # ties go to the earlier weekday
    out = {"weekday": wd, "share": means[wd] / tot, "shares": [m / tot for m in means],
           "weekend": (means[5] + means[6]) / tot, "night": sum(d[1] + d[3] for d in days) / runs}
    if whole:
        out = _busy_trim(out, None, None)[0]
    return dict(out, **{"days": len(days), "calls": int(wk.get("calls") or 0), "tz": wk.get("tz") or "UTC",
            "scope": wk.get("scope"), "repo": wk.get("repo")})


# What starts runs: GitHub's event names, a few folded together (a pull request from a
# fork is still a pull request; a review comment is a review). Any other event is
# "other", which is never the headline.
EVENT_GROUPS = {"pull_request": "pull_request", "pull_request_target": "pull_request", "push": "push",
                "issue_comment": "issue_comment", "pull_request_review": "pull_request_review",
                "pull_request_review_comment": "pull_request_review", "schedule": "schedule",
                "workflow_dispatch": "workflow_dispatch", "workflow_run": "workflow_run",
                "merge_group": "merge_group", "dynamic": "dynamic"}
EVENTS = tuple(dict.fromkeys(EVENT_GROUPS.values()))
STARTS_MIN_RUNS = 30  # listed runs needed before the page says what starts them
BOT_NAMES = {"dependabot[bot]": "Dependabot", "renovate[bot]": "Renovate", "github-actions[bot]": "GitHub Actions",
             "copilot-swe-agent[bot]": "Copilot", "pre-commit-ci[bot]": "pre-commit.ci"}


def bot_name(login: str) -> str:
    return BOT_NAMES.get(login) or (login[:-5] if login.endswith("[bot]") else login)


def starts(ledger: dict) -> Optional[dict]:
    """What starts the runs: each event's share of the listed runs (pull_request,
    push, schedule, workflow_dispatch, everything else as other), each month's
    listed runs weighted by that month's run count, as the clock is; and the share
    a bot started (actor type Bot or a login ending in [bot]), with the bots that
    started most. None under STARTS_MIN_RUNS listed runs; the bot share is None for
    a ledger that recorded no actor."""
    mc = ledger.get("month_counts") or {}
    ev, bots, names = defaultdict(float), 0.0, defaultdict(float)
    tot, seen, has_actor = 0.0, 0, True
    for repo, months in (ledger.get("clock") or {}).items():
        for m, stamps in months.items():
            st = [x for x in stamps if isinstance(x, list) and len(x) >= 2]
            if not st:
                continue
            got = (mc.get(repo) or {}).get(m)
            w = (int(got["value"]) if got else len(st)) / len(st)
            for x in st:
                e = EVENT_GROUPS.get(x[1], "other")
                ev[e] += w
                tot += w
                seen += 1
                if len(x) < 5:
                    has_actor = False
                elif x[4]:
                    bots += w
                    names[bot_name(str(x[4]))] += w
    if seen < STARTS_MIN_RUNS or not tot:
        return None
    order = list(EVENTS) + ["other"]
    # largest first, ties in a fixed order; "other" (whatever no group names) always last
    events = sorted(((k, ev[k] / tot) for k in order if ev[k] > 0),
                    key=lambda kv: (kv[0] == "other", -kv[1], order.index(kv[0])))
    return {"events": events, "listed": seen, "bots": (bots / tot) if has_actor else None,
            "bot_names": [n for n, _w in sorted(names.items(), key=lambda kv: (-kv[1], kv[0]))] if has_actor else []}


SPEED_MIN_SAMPLES = 10  # sampled runs a workflow needs before its median is named (3 let one
# 70-minute run of a rare workflow out-rank the repo's main one; 10 keeps the median steady)


def _wf_name(ledger: dict, smp: dict) -> str:
    """A sampled run's workflow by its own name (the collector's `workflow_names`),
    never a run's title. A ledger written before those were kept names a workflow
    by the name most of its sampled runs carry, when at least two do and they are
    half of them or more, else not at all ('')."""
    key = smp.get("workflow_key") or ""
    names = ledger.get("workflow_names")
    if names is not None:
        got = (names.get(smp.get("repo") or "") or {}).get(key)
        if got:
            return got
    votes: dict = {}
    for s in ledger.get("samples") or []:
        if s.get("repo") == smp.get("repo") and (s.get("workflow_key") or "") == key:
            n = s.get("workflow") or ""
            votes[n] = votes.get(n, 0) + 1
    top = max(votes.items(), key=lambda kv: (kv[1], kv[0]), default=("", 0))
    return top[0] if top[0] and top[1] >= 2 and 2 * top[1] >= sum(votes.values()) else ""


def longest_job(ledger: dict) -> Optional[dict]:
    """The longest sampled job (its runtime, capped at the runner's limit as every
    job's minutes are): job name, workflow, repo, seconds. None without a sampled job."""
    best = None
    for smp in ledger.get("samples") or []:
        for j in smp.get("jobs") or []:
            if j.get("seconds", 0) > 0 and (best is None or j["seconds"] > best["seconds"]):
                best = {"seconds": j["seconds"], "job": j.get("name") or "", "workflow": _wf_name(ledger, smp),
                        "repo": smp.get("repo") or ""}
    return best


def workflow_speeds(ledger: dict) -> Optional[dict]:
    """Fastest and slowest workflow by the median wall time of their sampled runs
    (start to finish), among workflows with SPEED_MIN_SAMPLES runs or more that
    ran a job: a run whose jobs were all skipped, or that took no time, is never
    the fastest. None with fewer than two such workflows."""
    by = defaultdict(list)
    names = {}
    for smp in ledger.get("samples") or []:
        wall = smp.get("wall")
        if not isinstance(wall, (int, float)) or wall <= 0:
            continue
        if not any(j.get("seconds", 0) > 0 for j in smp.get("jobs") or []):
            continue
        key = (smp.get("repo") or "", smp.get("workflow_key") or smp.get("workflow") or "")
        by[key].append(wall)
        names[key] = _wf_name(ledger, smp)
    # a workflow with no name to show (an old ledger's run titles) is left out
    med = [(_median(v), k) for k, v in by.items() if len(v) >= SPEED_MIN_SAMPLES and names[k]]
    if len(med) < 2:
        return None
    med.sort(key=lambda mk: (mk[0], mk[1]))
    pick = lambda mk: {"seconds": mk[0], "workflow": names[mk[1]], "repo": mk[1][0], "runs": len(by[mk[1]])}  # noqa: E731
    return {"fastest": pick(med[0]), "slowest": pick(med[-1]), "workflows": len(med)}


PR_STATS_MIN = 10  # PRs read before a median open-to-merge time is named


def pr_stats(ledger: dict) -> Optional[dict]:
    """The median hours from a PR's opening to its merge, over the merged PRs read
    (`pr_stats` in the collector), and the biggest of them by lines changed
    (additions plus deletions): its repo, number and size. None when none were read."""
    ps = ledger.get("pr_stats") or {}
    prs = ps.get("prs") or []
    hours = []
    for p in prs:
        a, b = _ts(p[0]), _ts(p[1])
        if a and b and b >= a:
            hours.append((b - a).total_seconds() / 3600)
    if not prs:
        return None
    big = max(prs, key=lambda p: (p[2] + p[3], -p[4]))
    return {"median_hours": _median(hours) if len(hours) >= PR_STATS_MIN else None, "read": len(prs),
            "all_months": bool(ps.get("all_months")),
            "months": int(ps.get("months") or 0), "months_read": int(ps.get("months_read") or 0),
            "month_keys": list(ps.get("month_keys") or []), "missing": ps.get("missing"),
            "biggest": {"lines": big[2] + big[3], "additions": big[2], "deletions": big[3], "number": big[4],
                        "repo": big[5], "title": ps.get("biggest_title")}}


def ci_blocker(ledger: dict) -> Optional[dict]:
    """How often CI was the last thing a merge waited on, over the recently merged PRs
    read (`ci_blocker` in the collector): of the PRs with an approval and a finished check
    run before the merge, those whose CI finished after the last approval, and the median
    minutes from that approval to CI finishing. None under PR_STATS_MIN such PRs."""
    prs = (ledger.get("ci_blocker") or {}).get("prs") or []
    measured, waits = 0, []
    for appr, done, _merged in prs:
        a, d = _ts(appr) if appr else None, _ts(done) if done else None
        if a and d:
            measured += 1
            if d > a:
                waits.append((d - a).total_seconds() / 60)
    if measured < PR_STATS_MIN:
        return None
    return {"read": len(prs), "measured": measured, "blocked": len(waits),
            "pct": 100 * len(waits) // measured, "median_min": _median(waits) if waits else None}

def busiest_day(ledger: dict) -> Optional[dict]:
    """The busiest day the collector counted exactly: its date, its runs, how many
    days were counted exactly and how many were candidates, its zone and scope."""
    bd = ledger.get("busiest_day") or {}
    best = bd.get("best")
    if not best or not best.get("value"):
        return None
    exact = [d for d in bd.get("counted") or [] if d.get("evidence") == wc.EXACT]
    return {"day": best["day"], "value": int(best["value"]), "exact_of": len(exact),
            "candidates": int(bd.get("candidates") or len(exact)), "tz": bd.get("tz") or "UTC",
            "scope": bd.get("scope"), "repo": bd.get("repo"), "repos": bd.get("repos"),
            "scanned_month": bd.get("scanned_month"), "calls": bd.get("calls"),
            "weeks_exact": bool(bd.get("weeks_exact")), "weeks_ranked": bd.get("weeks_ranked"),
            "weeks_counted": bd.get("weeks_counted"), "method": bd.get("method")}


_ts = wc.parse_iso


RUN_SPAN_MAX = timedelta(hours=24)


PUSH_GAP = timedelta(hours=1)  # runs on one commit this far apart are separate pushes (a re-run, a re-push)



def pr_wait(ledger: dict, runs_per_pr: Optional[float]) -> Optional[dict]:
    """About how long each merged PR waited on CI, from the listed runs: the
    pull-request runs on one commit that overlap or follow within PUSH_GAP are
    one push's CI; its wait runs from the first run queued to the last one done.
    Hours per PR = median push wait x pushes per PR, where pushes per PR = runs
    per PR / runs per push. Runs per PR counts pull_request runs only (GitHub's
    event=pull_request count, or the sampled pull_request share), as a push's runs do.
    None without enough pushes or without a runs-per-PR figure."""
    by_sha = defaultdict(list)
    for repo, months in (ledger.get("clock") or {}).items():
        for stamps in months.values():
            for s in stamps:
                if isinstance(s, list) and len(s) >= 4 and s[1] == "pull_request" and s[2]:
                    a, b = _ts(s[0]), _ts(s[3])
                    # GitHub touches updated_at long after a run ends (a re-run, for one), so a run
                    # whose span passes a day says nothing about the wait and is left out
                    if a and b and timedelta(0) <= b - a <= RUN_SPAN_MAX:
                        by_sha[(repo, s[2])].append((a, b))
    waits, sizes = [], []
    for runs in by_sha.values():
        runs.sort()
        pushes = [[runs[0]]]
        for a, b in runs[1:]:
            if a <= max(e for _, e in pushes[-1]) + PUSH_GAP:
                pushes[-1].append((a, b))
            else:
                pushes.append([(a, b)])
        for push in pushes:
            waits.append((max(e for _, e in push) - push[0][0]).total_seconds())
            sizes.append(len(push))
    if len(waits) < WAIT_MIN_PUSHES or not runs_per_pr or runs_per_pr <= 0:
        return None
    median = _median(waits)
    p90 = sorted(waits)[max(0, math.ceil(0.9 * len(waits)) - 1)]  # nearest rank
    per_push = sum(sizes) / len(sizes)
    pushes_per_pr = runs_per_pr / per_push
    return {"hours": median * pushes_per_pr / 3600, "median_push_min": median / 60, "p90_push_min": p90 / 60,
            "runs_per_push": per_push, "pushes_per_pr": pushes_per_pr, "pushes": len(waits)}


def ci_type(stats: dict, bots: wc.Figure, runs: wc.Figure, clk: Optional[dict] = None) -> Optional[tuple]:
    """(key, title, figure behind it) or None when there are no runs. The
    clock types carry no figure: they come from start times, not counts."""
    if not runs.drawable or runs.value <= 0:
        return None
    best = None
    for key, title, bar in CLOCK_TYPES if clk else ():
        if clk.get(key) is None:
            continue
        lift = clk[key] / bar
        if lift >= 1 and (best is None or lift > best[0]):
            best = (lift, key, title, None)
    for key, title, bar in TYPES:
        fig = bots if key == "bots" else stats[key]
        if not fig.drawable:
            continue
        lift = (fig.value / runs.value) / bar
        if lift >= 1 and (best is None or lift > best[0]):
            best = (lift, key, title, fig)
    if best:
        return best[1:]
    return ("volume", "Always On" if runs.value >= ALWAYS_ON else "Steady Shipper", runs)


def _months_elapsed(ledger: dict, months: list, since: Optional[str] = None) -> Optional[float]:
    """The window's length in months: each whole month counts 1, a month the
    window covers in part counts the share of its days covered. With `since`,
    months before it are left out."""
    if since:
        months = [m for m in months if m >= since]
    w = ledger.get("window") or {}
    try:
        start = datetime.fromisoformat(w["start"].replace("Z", "+00:00"))
        end = datetime.fromisoformat((w.get("end") or "").replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return float(len(months)) or None
    total = 0.0
    for m in months:
        y, mo = int(m[:4]), int(m[5:7])
        a = datetime(y, mo, 1, tzinfo=timezone.utc)
        b = datetime(*wc.next_month(y, mo), 1, tzinfo=timezone.utc)
        lo, hi = max(a, start), min(b, end)
        if hi > lo:
            total += (hi - lo).total_seconds() / (b - a).total_seconds()
    return total or None


# The card's power level: fixed bands on the window's merged PRs, nine,
# each roughly 2 to 2.5 times the last, and every one a compliment. A band is a step
# on the count, not a rank, so the card never dresses it as a percentile. Cut
# points set on the first real pages (2026-12-15): one public repo merged 430 in
# the year (Supersonic), a three-repo team 1,491 (Hyperdrive). Two bands added
# above Lightspeed the same day, so an org merging 22,000 does not read like one at 6,000.
POWER_LEVELS = [  # (merged PRs in the window at least, title), strongest first
    (20000, "Singularity"),
    (12000, "Hyperspace"),
    (6000, "Lightspeed"),
    (2500, "Warp Speed"),
    (1000, "Hyperdrive"),
    (400, "Supersonic"),
    (150, "Orbit"),
    (50, "Liftoff"),
    (0, "Launchpad"),
]


def power_level(prs: Optional[dict]) -> Optional[str]:
    """The band for the window's merged PRs. A merged count that is a floor
    gives a floor band, never one above the true count's."""
    if not prs or prs["merged"].value <= 0:
        return None
    n = prs["merged"].value
    return next(title for bar, title in POWER_LEVELS if n >= bar)

def first_active_month(ledger: dict, months: list) -> Optional[str]:
    """The first month with a merged PR or a CI run, when it is later than the
    window's first month; the monthly averages start there. A month whose runs
    were not read for some repo is taken as possibly active (a quiet start
    cannot be shown past it). None when that month is the first."""
    prs = (ledger.get("prs") or {}).get("months") or {}
    mc = ledger.get("month_counts") or {}
    active = [r["full_name"] for r in ledger.get("repos") or [] if wc.has_runs(r)]
    for m in months:
        f = prs.get(m)
        runs = [(mc.get(r) or {}).get(m) for r in active]
        if (f and f.get("value", 0) > 0) or any(x is None or int(x["value"]) > 0 for x in runs):
            return m if m != months[0] else None
    return None


def sling_figure(ledger: dict, key: str) -> Optional[dict]:
    """A figure the collector took from sling (`wrapped_sling`), or None when it is GitHub's."""
    f = ((ledger.get("sling") or {}).get("figures") or {}).get(key)
    return f if isinstance(f, dict) and f.get("source") == "sling" else None


def monthly(ledger: dict, months: list, c: dict, est: dict) -> Optional[dict]:
    """The card's three columns, each a month's average: merged PRs (exact),
    CI jobs and runner minutes (about: scaled from the sampled runs). Jobs and
    minutes need the same sample coverage the dollars need, or they stay off."""
    p = c.get("prs")
    span = _months_elapsed(ledger, months, (p or {}).get("since"))
    if not p or not p.get("per_month") or not span:
        return None
    out = {"prs": p["per_month"], "jobs": None, "minutes": None, "minutes_total": None}
    jm = sling_figure(ledger, "jobs_minutes")
    if jm:  # sling's counts for every repo with runs and every month: exact, no sample needed
        out.update(jobs=jm["jobs"] / span, minutes=jm["minutes"] / span, minutes_total=jm["minutes"], exact=True)
        return out
    # a run count that is a floor scales the samples to an unknown total: no minutes then either
    if est.get("coverage", 0) >= COVERAGE_BAR and est.get("jobs_all") and not est.get("runs_floor"):
        out["jobs"] = est["jobs_all"] / span
        out["minutes"] = est["minutes_all"] / span
        out["minutes_total"] = est["minutes_all"]
    return out


# GitHub's run listing reached back about 280 days on 2026-12-15 (to about 2026-03-10). A first
# listed month that starts more recently than this before the run cannot be that horizon.
HORIZON_MIN_AGE = timedelta(days=240)


STRAY_RATIO = 100  # a first month under 1% of the next is stragglers


def history_from(ledger: dict, months: list, strip: Optional[list]) -> Optional[str]:
    """The first month GitHub lists runs for, when it is later than the window's
    first month and PRs were merged before it: GitHub keeps no run listing past
    a horizon (about nine months back), so those months are not listed, not
    quiet. None when the listing starts with the window or nothing merged earlier."""
    if not strip:
        return None
    vals = [f.value for _m, f in strip]
    # a month with a handful of runs before one with a hundred times more holds stragglers
    # GitHub kept past its horizon, not the month the listing starts
    first = next((m for i, (m, f) in enumerate(strip) if f.value > 0
                  and not (i + 1 < len(vals) and f.value * STRAY_RATIO < vals[i + 1])), None)
    if first is None or first == months[0]:
        return None
    got = (ledger.get("prs") or {}).get("months") or {}
    if not any(got.get(m) and F(got[m]).value > 0 for m in months if m < first):
        return None
    read_at = _ts(ledger.get("read_at"))
    if read_at and datetime(int(first[:4]), int(first[5:7]), 1, tzinfo=timezone.utc) > read_at - HORIZON_MIN_AGE:
        return None  # well inside the history GitHub lists: CI started then, the earlier months are quiet
    return first


def pr_share(ledger: dict, repo: str, months: Optional[list] = None) -> Optional[float]:
    """The share of a repo's runs a pull request started, from the event on
    every run the sampler listed (in `months`, when given). None when it listed none."""
    clk = (ledger.get("clock") or {}).get(repo) or {}
    ev = [s[1] for m, st in clk.items() if months is None or m in months for s in st
          if isinstance(s, list) and len(s) >= 2]
    return sum(1 for e in ev if e == "pull_request") / len(ev) if ev else None


def _estimated_pr_runs(ledger: dict, listed: list) -> Optional[float]:
    """Pull-request runs over the listed months: each repo's month count times
    that month's sampled pull-request share (each month weighted by its own count,
    since the sampler lists about as many runs in a quiet month as in a busy one);
    a month with no sampled run takes the repo's share over the listed months.
    None when a repo with runs had no sample in those months."""
    total = 0.0
    for repo, mc in (ledger.get("month_counts") or {}).items():
        pooled = None
        for m in listed:
            runs = int(mc[m]["value"]) if m in mc else 0
            if runs <= 0:
                continue
            share = pr_share(ledger, repo, [m])
            if share is None:
                pooled = pr_share(ledger, repo, listed) if pooled is None else pooled
                if pooled is None:
                    return None
                share = pooled
            total += runs * share
    return total


def pr_figures(ledger: dict, months: list, pr_runs: wc.Figure, hist: Optional[str] = None) -> Optional[dict]:
    """Merged PRs (exact from search), per month, CI runs per PR, agent share.
    The year is the sum of the months, so the bars and the total are the same
    reads. None when any month could not be searched. Runs per PR is
    (value, evidence): pull-request runs over merged PRs when both are counted;
    otherwise, or when GitHub lists runs only from `hist`, an estimate over the
    full months after it, from the sampled pull-request share."""
    prs = ledger.get("prs") or {}
    got = prs.get("months") or {}
    if not months or any(got.get(m) is None for m in months):
        return None
    per_month = [(m, F(got[m])) for m in months]
    merged = wc.add(*(f for _, f in per_month))
    out = {"merged": merged, "months": per_month, "per_pr": None, "agents": None, "per_month": None,
           "since": first_active_month(ledger, months), "opened": None, "opened_months": None}
    opened = prs.get("opened_months") or {}
    if all(opened.get(m) is not None for m in months):
        out["opened_months"] = [(m, F(opened[m])) for m in months]
        out["opened"] = wc.add(*(f for _, f in out["opened_months"]))
    span = _months_elapsed(ledger, months, out["since"])
    if span and merged.evidence == wc.EXACT:
        # an exact count over the window's length: a whole number, rounded to nearest
        out["per_month"] = int(merged.value / span + 0.5)
    if merged.value > 0 and merged.evidence == wc.EXACT:
        # GitHub's pull-request count covers only the months GitHub lists runs for; with
        # runs from sling, the run strip can reach past that horizon and hide it, so the
        # count is set against the sampled pull-request share instead
        if hist is None and pr_runs.drawable and pr_runs.evidence in (wc.EXACT, wc.FLOOR) \
                and not sling_figure(ledger, "runs"):
            out["per_pr"] = (pr_runs.value / merged.value, pr_runs.evidence)
        else:
            listed = [m for m in months if hist is None or m > hist]
            m_l = sum(F(got[m]).value for m in listed)
            est = _estimated_pr_runs(ledger, listed)
            if m_l > 0 and est:
                out["per_pr"] = (est / m_l, wc.ESTIMATE)
    ag = prs.get("agents")
    if ag and merged.value > 0 and merged.evidence == wc.EXACT:
        a = F(ag)
        # the signals catch some agents, not all: the share is a floor
        top = sorted(((k, F(v)) for k, v in (prs.get("by_agent") or {}).items() if F(v).value > 0),
                     key=lambda kv: -kv[1].value)
        out["agents"] = {"count": a, "pct": (100 * a.value) // merged.value, "top": top}
    return out


def owner_pr_figures(ledger: dict, months: list, repo: Optional[dict]) -> Optional[dict]:
    """PRs merged and opened across every repo of the repo's owner, month by month, for the
    card's PR tile and the story's PR screen: {merged, months, opened, opened_months, per_month,
    login}. None when any month was not counted, or when they are the repo's own counts (an
    owner with one repo with PRs), which the repo's figures already show."""
    o = (ledger.get("prs") or {}).get("owner") or {}
    got, opened = o.get("months") or {}, o.get("opened_months") or {}
    if not months or not o.get("login") or any(got.get(m) is None or opened.get(m) is None for m in months):
        return None
    per_month = [(m, F(got[m])) for m in months]
    names = [r.get("full_name") or "" for r in ledger.get("repos") or []]
    out = {"login": o["login"], "repo": names[0].split("/", 1)[-1] if len(names) == 1 else None,
           "scope": o.get("scope") or "org", "months": per_month, "merged": wc.add(*(f for _, f in per_month)),
           "opened_months": [(m, F(opened[m])) for m in months], "per_month": None, "since": None}
    out["opened"] = wc.add(*(f for _, f in out["opened_months"]))
    if repo and repo["merged"].value == out["merged"].value and \
            (repo.get("opened") is None or repo["opened"].value == out["opened"].value):
        return None
    span = _months_elapsed(ledger, months)
    if span:
        out["per_month"] = int(out["merged"].value / span + 0.5)
    return out


# A busy account: its sampled runs are under this share of the year's runs. Its
# sample-thin stats (the busiest weekday, the night share, the longest job, the slowest
# and fastest workflow, the named bots) are left off the card, story and report: two
# runs on the same busy repos (300k to 1.6M runs, about 1,000 sampled, 0.1% to 0.3%)
# disagreed on every one of them. 2% sits between those and a repo whose sample is a
# real slice of its year (7,800 runs and 1,000 sampled: 13%), so small repos keep all.
BUSY_SAMPLE_SHARE = 0.02


def busy(ledger: dict) -> bool:
    """True when the sampled runs cover under BUSY_SAMPLE_SHARE of the year's runs."""
    runs = sum(int(((r.get("counts") or {}).get("total") or {}).get("value") or 0)
               for r in ledger.get("repos") or [])
    return runs > 0 and len(ledger.get("samples") or []) < BUSY_SAMPLE_SHARE * runs


def _busy_trim(wk: Optional[dict], clk: Optional[dict], st: Optional[dict]) -> tuple:
    """A busy account's week without its weekday and night, its clock without the
    night (so no Night Shift type), its starts without the bots' names."""
    if wk:
        wk = {k: v for k, v in wk.items() if k not in ("weekday", "share", "shares", "night")}
    if clk:
        clk = {k: v for k, v in clk.items() if k != "night"}
    if st:
        st = dict(st, bot_names=[])
    return wk, clk, st


def type_clock(clk: Optional[dict], wk: Optional[dict]) -> Optional[dict]:
    """The clock shares the CI type reads: the weekend share from the days counted exactly
    when there are some, the share the page prints, over listed start times, which come in
    bursts (one 1,020-run Sunday read 45% weekend against 10% counted)."""
    if wk and wk.get("weekend") is not None:
        return dict(clk or {}, weekend=wk["weekend"])  # with no clock, no night share: no Night Shift
    return clk


def card(ledger: dict, months: list, anonymous: bool = False, tz=None) -> dict:
    reconcile_totals(ledger, months)
    runs = account_figure(ledger, "total")
    stats = {k: account_figure(ledger, k) for k in
             ("failed", "cancelled", "scheduled", "pull_request", "succeeded", "dependabot", "renovate")}
    bots = wc.add(stats["dependabot"], stats["renovate"])
    strip = month_strip(ledger, months)
    hist = history_from(ledger, months, strip)
    if hist:
        strip = [(m, wc.Figure(0, wc.EXCLUDED) if m < hist else f) for m, f in strip]
    clk = clock(ledger, tz or timezone.utc)
    is_busy = busy(ledger)
    wk, st = week(ledger), starts(ledger)
    if is_busy:
        wk, clk, st = _busy_trim(wk, clk, st)
    busiest = busiest_month(strip)
    best = None  # the top workflow, when it ran a big enough share of the runs to lead a tile
    tw = ledger.get("top_workflow")
    if tw and not anonymous:
        fig = F(tw["count"])
        if fig.drawable and fig.value >= BEST_SHARE * runs.value and runs.value:
            best = ("workflow", fig, tw.get("name") or "")
    prs = pr_figures(ledger, months, stats["pull_request"], hist)
    lj = None if is_busy else longest_job(ledger)
    sp = None if is_busy else workflow_speeds(ledger)
    ps = pr_stats(ledger)
    if anonymous:  # an anonymous page names nothing but its figures: names go here, at the source
        if prs and prs.get("agents"):
            prs["agents"]["top"] = []
        lj = lj and dict(lj, job=None, workflow=None)
        sp = sp and dict(sp, **{k: dict(sp[k], workflow=None, repo=None) for k in ("fastest", "slowest")})
        if ps and ps.get("biggest"):
            ps = dict(ps, biggest=dict(ps["biggest"], repo=None, number=None, title=None))
    elif ps and ps.get("biggest") and _private_repo(ledger, ps["biggest"].get("repo")):
        # a private repo's PR title and number are its own: the line counts stay
        ps = dict(ps, biggest=dict(ps["biggest"], number=None, title=None))
    return {"history_from": hist, "months_shown": months, "runs": runs, "stats": stats, "bots": bots,
            "type": ci_type(stats, bots, runs, type_clock(clk, wk)),
            "prs": prs, "owner_prs": None if anonymous else owner_pr_figures(ledger, months, prs),
            "level": power_level(prs),
            "clock": clk, "week": wk, "starts": st, "busy": is_busy,
            "longest_job": lj, "anonymous": anonymous,
            "speeds": sp, "pr_stats": ps, "ci_blocker": ci_blocker(ledger), "busiest_day": busiest_day(ledger),
            "strip": strip, "partial": partial_months(ledger, months), "busiest": busiest, "best": best}


def _private_repo(ledger: dict, full: Optional[str]) -> bool:
    """Whether `full` is a private repo of the ledger's; a PR naming no repo, or one
    the ledger does not list, is taken as the counted repo's."""
    rows = ledger.get("repos") or []
    for r in rows:
        if full and (r.get("full_name") or "").lower() == full.lower():
            return bool(r.get("private"))
    return bool(rows) and bool(rows[0].get("private"))


def _wf_key(s: dict) -> str:
    return s.get("workflow_key") or s.get("workflow") or ""


def _sample_weights(ledger: dict, repo: str, samples: list, total: int) -> tuple:
    """(runs each sample stands for, its stratum), in the samples' order. With
    the workflow mix the sampler listed, a workflow's runs in a month (that
    month's count times the workflow's share of the month's listed runs) are
    shared by its samples from that month: a run's minutes depend most on its
    workflow, then on when it ran. A workflow's months with no sample spread
    over its sampled months, and a workflow with no sample over the sampled
    workflows; the weights add up to the repo's runs. The stratum is the
    workflow. Without a mix (an older ledger), by month: a month's samples
    share that month's runs (scaled so the weights add up to the total), or
    all equally."""
    mix = (ledger.get("workflow_mix") or {}).get(repo)
    mc = (ledger.get("month_counts") or {}).get(repo) or {}
    if mix:
        cell = defaultdict(float)  # (workflow, month) -> its runs
        for m, names in mix.items():
            listed = sum(names.values())
            runs = int(mc[m]["value"]) if m in mc else listed
            for w, k in names.items():
                if listed:
                    cell[(w, m)] += runs * k / listed
        n = defaultdict(int)
        for s in samples:
            n[(_wf_key(s), s["month"])] += 1
        wf_all, wf_held = defaultdict(float), defaultdict(float)
        for (w, m), v in cell.items():
            wf_all[w] += v
        for (w, m) in n:
            wf_held[w] += cell.get((w, m), 0.0)
        sampled = {w for w, _m in n}
        # a workflow whose runs were counted exactly stands for that count; the other
        # sampled workflows share what is left of the total by their listed shares
        counted = {w: min(float(total), float(f["value"]))
                   for w, f in ((ledger.get("workflow_counts") or {}).get(repo) or {}).items()
                   if w in sampled and f.get("evidence") == wc.EXACT}
        if sum(counted.values()) > total:
            counted = {}
        rest = total - sum(counted.values())
        held = sum(wf_all[w] for w in sampled if w not in counted)
        if len(counted) == len(sampled) and counted and sum(counted.values()) > 0:
            # every sampled workflow counted: they keep their counted proportions, scaled
            # to the total so the listed workflows with no sample are still stood for
            scale = total / sum(counted.values())
            runs = {w: counted[w] * scale for w in sampled}
            held = 1.0
        else:
            runs = {w: counted[w] if w in counted else rest * wf_all[w] / held for w in sampled} if held > 0 else {}
        if held > 0 and all(wf_held[w] > 0 for w in sampled):
            out = []
            for s in samples:
                w, m = _wf_key(s), s["month"]
                out.append(runs[w] * cell.get((w, m), 0.0) / wf_held[w] / n[(w, m)])
            return out, [_wf_key(s) for s in samples]
    picked = defaultdict(int)
    for s in samples:
        picked[s["month"]] += 1
    runs = {m: int(mc[m]["value"]) for m in picked if m in mc}
    if len(runs) == len(picked) and sum(runs.values()) > 0:
        scale = total / sum(runs.values())
        w = {m: runs[m] / k * scale for m, k in picked.items()}
    else:
        w = {m: total / len(samples) for m in picked}
    return [w[s["month"]] for s in samples], [s["month"] for s in samples]


def _month_shares(ledger: dict, window_months: int) -> Optional[list]:
    """Each month's share of the window's runs, when every repo with runs has
    a count for every month; None otherwise."""
    mc = ledger.get("month_counts") or {}
    active = [r["full_name"] for r in ledger["repos"] if wc.has_runs(r)]
    keys = set().union(*(set(mc.get(r) or {}) for r in active)) if active else set()
    if not active or len(keys) != window_months or any(set(mc.get(r) or {}) != keys for r in active):
        return None
    runs = [sum(int(mc[r][m]["value"]) for r in active) for m in sorted(keys)]
    tot = sum(runs)
    return [v / tot for v in runs] if tot else None


def _free_minutes(mins: float, per_month: float, shares: Optional[list], window_months: int) -> float:
    """A monthly allowance (minutes, or dollars for GitHub's included compute)
    applies to that month's use only. With the month
    shares unknown, the allowance is pooled over the window (the larger credit)."""
    if shares:
        return sum(min(mins * s, per_month) for s in shares)
    return min(mins, per_month * window_months)


def _covered_runs(ledger: dict, repo: str, samples: list, total: float, window_months: int) -> float:
    """Runs in the months this repo's samples come from: the strata the sample can
    speak for. With every month counted and the unsampled ones exact, that is the
    total less the unsampled months; otherwise the sampled months' own counts
    (a floor). A repo with no month counts (an older ledger) counts whole."""
    mc = (ledger.get("month_counts") or {}).get(repo) or {}
    if not mc:
        return total
    months = {s["month"] for s in samples}
    rest = [v for m, v in mc.items() if m not in months]
    if len(mc) >= window_months and all(v["evidence"] == wc.EXACT for v in rest):
        return max(0.0, total - sum(int(v["value"]) for v in rest))
    return min(total, sum(int(mc[m]["value"]) for m in months if m in mc))


def _prepare(ledger: dict, by_repo: dict, totals: dict) -> list:
    """Each measured repo's samples, weights and strata, every job priced once:
    [(repo, samples, weights, strata, priced)], `priced[i]` the (job, price)
    pairs of samples[i]. The bootstrap redraws reuse it instead of pricing
    every job again on every redraw."""
    day0 = ledger["window"]["start"][:10]
    out = []
    for repo, samples in by_repo.items():
        if len(samples) < 2 or repo not in totals:
            continue
        weights, strata = _sample_weights(ledger, repo, samples, totals[repo].value)
        priced = [[(j, wr.price_job(j["labels"], j["seconds"], j["day"] or day0, s["private"])) for j in s["jobs"]]
                  for s in samples]
        out.append((repo, samples, weights, strata, priced))
    return out


def _new_row() -> dict:
    return {"runtime_min": 0.0, "billed_min": 0.0, "current": 0.0, "starsling": 0.0,
            "priced": True, "on_starsling": True, "jobs": 0}


def _by_provider(rows: dict) -> dict:
    providers = defaultdict(list)
    for (prov, rtype), row in sorted(rows.items(), key=lambda kv: -kv[1]["current"]):
        providers[prov].append(dict(row, runner_type=rtype))
    return dict(providers)


def _rows(ledger: dict, by_repo: dict, totals: dict, rng: Optional[random.Random] = None,
          prep: Optional[list] = None) -> tuple:
    """Per (provider, runner type) totals, scaled from the samples. With `rng`,
    one bootstrap replicate (`_redraw`)."""
    prep = _prepare(ledger, by_repo, totals) if prep is None else prep
    if rng:
        return _redraw(_redraw_plan(prep), rng)
    rows = defaultdict(_new_row)
    stats = {"jobs": 0, "under_min": 0, "public_free_min": 0.0, "public_offered_min": 0.0, "starsling_min": 0.0, "compute_bound": [],
             "jobs_w": 0.0, "minutes_w": 0.0}
    for repo, samples, weights, _strata, priced in prep:
        for s, w, jobs in zip(samples, weights, priced):
            for j, p in jobs:
                stats["jobs"] += 1
                # a job a cancelled run listed at 0 seconds never ran: it is no CI job
                stats["jobs_w"] += w if j["seconds"] > 0 else 0.0
                stats["minutes_w"] += w * j["seconds"] / 60.0
                stats["under_min"] += 1 if 0 < j["seconds"] < 60 else 0
                if p.free_public:
                    stats["public_free_min"] += w * j["seconds"] / 60.0
                    if wr.starsling_rate(p.shape) is not None:  # a shape StarSling runs
                        stats["public_offered_min"] += w * j["seconds"] / 60.0
                    continue
                if p.shape.provider == wr.STARSLING:
                    stats["starsling_min"] += w * j["seconds"] / 60.0
                row = rows[(p.shape.provider, p.shape.runner_type)]
                row["jobs"] += 1
                row["runtime_min"] += w * j["seconds"] / 60.0
                row["billed_min"] += w * p.billed_minutes
                if p.current_usd is None:
                    row["priced"] = False
                else:
                    row["current"] += w * p.current_usd
                if p.starsling_usd is None:
                    row["on_starsling"] = False
                    if p.current_usd is not None:
                        row["starsling"] += w * p.current_usd  # stays at current cost
                else:
                    row["starsling"] += w * p.starsling_usd
                if j["seconds"] >= COMPUTE_BOUND_S and p.starsling_usd is not None:
                    stats["compute_bound"].append({"repo": repo, "workflow": _wf_name(ledger, s), "job": j["name"],
                                                   "minutes": round(j["seconds"] / 60), "runner": p.shape.runner_type})
    return _by_provider(rows), stats


def _sample_sums(jobs: list) -> tuple:
    """One sample's priced jobs summed per (provider, runner type): {key: [billed
    minutes, current $, StarSling $, priced, on StarSling]}, and its minutes."""
    out = {}
    minutes = 0.0
    for j, p in jobs:
        minutes += j["seconds"] / 60.0
        if p.free_public:
            continue
        a = out.get((p.shape.provider, p.shape.runner_type))
        if a is None:
            a = out[(p.shape.provider, p.shape.runner_type)] = [0.0, 0.0, 0.0, True, True]
        a[0] += p.billed_minutes
        if p.current_usd is None:
            a[3] = False
        else:
            a[1] += p.current_usd
        if p.starsling_usd is None:
            a[4] = False
            if p.current_usd is not None:
                a[2] += p.current_usd  # stays at current cost
        else:
            a[2] += p.starsling_usd
    return out, minutes


def _redraw_plan(prep: list) -> list:
    """Per repo, its strata in draw order, each a list of (sample sums, weight):
    a stratum of one has no spread of its own, so the singletons share one pool."""
    plan = []
    for _repo, _samples, weights, strata, priced in prep:
        sizes = defaultdict(int)
        for k in strata:
            sizes[k] += 1
        groups = defaultdict(list)
        for jobs, w, k in zip(priced, weights, strata):
            groups[k if sizes[k] > 1 else None].append((_sample_sums(jobs), w))
        plan.append([groups[k] for k in sorted(groups, key=lambda k: (k is None, k or ""))])
    return plan


def _redraw(plan: list, rng: random.Random) -> tuple:
    """One bootstrap replicate: each stratum's samples drawn again with
    replacement from that stratum, each pick keeping the runs it stands for (on
    average a redraw is the headline)."""
    rows = {}
    minutes_w = 0.0
    for groups in plan:
        picks = []
        for g in groups:
            picks += [rng.choice(g) for _ in g]
        for (sums, minutes), w in picks:
            minutes_w += w * minutes
            for key, a in sums.items():
                row = rows.get(key)
                if row is None:
                    row = rows[key] = _new_row()
                row["billed_min"] += w * a[0]
                row["current"] += w * a[1]
                row["starsling"] += w * a[2]
                row["priced"] = row["priced"] and a[3]
                row["on_starsling"] = row["on_starsling"] and a[4]
    return _by_provider(rows), {"minutes_w": minutes_w}


def _per_provider(ledger: dict, providers: dict, window_months: int) -> tuple:
    """GitHub and Blacksmith totals after each one's monthly allowance (Blacksmith's
    free minutes; GitHub Free's included compute, the smallest plan's, on standard
    runners), and whether an allowance had to be pooled over the window (month
    split unknown)."""
    shares = _month_shares(ledger, window_months)
    per = {}
    for prov in (wr.GITHUB, wr.BLACKSMITH):
        rows_p = [r for r in providers.get(prov, []) if r["priced"]]
        cur = sum(r["current"] for r in rows_p)
        ss = sum(r["starsling"] for r in rows_p)
        # recurring allowances come off the current side, and off the StarSling side for
        # the jobs that stay where they are (a runner StarSling does not offer): the
        # account keeps that allowance for them
        kept = [r for r in rows_p if not r["on_starsling"]]
        free = kept_free = 0.0
        if prov == wr.BLACKSMITH:
            allow = wr.blacksmith_free_minutes_per_month()
            mins = sum(r["billed_min"] for r in rows_p)
            if mins > 0:
                free = _free_minutes(mins, allow, shares, window_months) * (cur / mins)
            k_mins = sum(r["billed_min"] for r in kept)
            if k_mins > 0:
                kept_free = _free_minutes(k_mins, allow, shares, window_months) * (sum(r["current"] for r in kept) / k_mins)
        else:  # GitHub's included compute is dollars, and covers standard runners only
            allow = wr.github_included_usd_per_month()
            std = sum(r["current"] for r in rows_p if wr.github_standard(r["runner_type"]))
            if std > 0:
                free = _free_minutes(std, allow, shares, window_months)
            k_std = sum(r["current"] for r in kept if wr.github_standard(r["runner_type"]))
            if k_std > 0:
                kept_free = _free_minutes(k_std, allow, shares, window_months)
        net = _cents(max(0.0, cur - free))
        ss = _cents(max(0.0, ss - kept_free))
        per[prov] = {"current": cur, "free": free, "current_net": net, "starsling": ss,
                     "saving": net - ss, "saving_pct": ((net - ss) / net) if net else 0.0}
    pooled = shares is None and any(v["free"] > 0 for v in per.values())
    return per, pooled


def _cents(x: float) -> float:
    """A dollar figure under half a cent is float residue (free minutes that
    cancel a cost leave 1e-17, not 0): zero, so no share is divided by it."""
    return 0.0 if abs(x) < 0.005 else x


ON_STARSLING_SHARE, ON_STARSLING_RUNS = 0.10, 2  # an account "already on StarSling": a tenth of runner time, two runs


def estimate(ledger: dict, window_months: int, replicates: int = BOOTSTRAP) -> dict:
    """Scaled per-provider, per-runner-type estimates from the sampled runs,
    with `replicates` bootstrap redraws of the samples for a range."""
    by_repo = defaultdict(list)
    for s in ledger.get("samples") or []:
        by_repo[s["repo"]].append(s)
    totals = {r["full_name"]: F(r["counts"]["total"]) for r in ledger["repos"]}
    all_runs = sum(f.value for f in totals.values())
    measured = {r: ss for r, ss in by_repo.items() if len(ss) >= 2 and r in totals}
    sampled_runs = sum(totals[r].value for r in measured)
    covered = sum(_covered_runs(ledger, r, ss, totals[r].value, window_months) for r, ss in measured.items())
    coverage = (covered / all_runs) if all_runs else 0.0
    prep = _prepare(ledger, by_repo, totals)
    providers, st = _rows(ledger, by_repo, totals, prep=prep)
    per, pooled = _per_provider(ledger, providers, window_months)
    rng = random.Random(BOOTSTRAP_SEED)
    boot = []
    plan = _redraw_plan(prep) if measured and replicates else []
    for _ in range(replicates if measured else 0):
        prov_b, _st = _redraw(plan, rng)
        per_b, _p = _per_provider(ledger, prov_b, window_months)
        net_b = sum(v["current_net"] for v in per_b.values())
        ss_b = sum(v["starsling"] for v in per_b.values())
        boot.append({"pct": ((net_b - ss_b) / net_b) if net_b else 0.0, "current_net": net_b, "starsling": ss_b})
    gh_rows = [r for r in providers.get(wr.GITHUB, []) if r["priced"] and r["billed_min"] > 0]
    rounding = sum(r["current"] * (1 - min(r["runtime_min"], r["billed_min"]) / r["billed_min"]) for r in gh_rows)
    not_offered = any(r["priced"] and not r["on_starsling"]
                      for prov in (wr.GITHUB, wr.BLACKSMITH) for r in providers.get(prov, []))
    current = sum(v["current"] for v in per.values())
    current_net = _cents(sum(v["current_net"] for v in per.values()))
    starsling = sum(v["starsling"] for v in per.values())
    saving = current_net - starsling
    # a run count that is a floor (GitHub stopped counting) leaves the share sampled unknown
    runs_floor = any(f.evidence == wc.FLOOR and f.value > 0 for f in totals.values())
    # a total that was never read leaves the share sampled unknown: nothing is compared
    runs_partial = any(f.evidence == wc.EXCLUDED for f in totals.values())
    runs_floor = runs_floor or runs_partial
    # every sampled minute, the free ones in public repos included: the share on StarSling
    # is of all the account's runner time
    runtime = sum(r["runtime_min"] for rows in providers.values() for r in rows) + st["public_free_min"]
    ss_min = sum(r["runtime_min"] for r in providers.get(wr.STARSLING, []))
    ss_runs = sum(1 for s in ledger.get("samples") or []
                  if any(wr.classify(j.get("labels") or []).provider == wr.STARSLING for j in s.get("jobs") or []))
    on_starsling = ss_runs >= ON_STARSLING_RUNS and runtime > 0 and ss_min / runtime >= ON_STARSLING_SHARE
    jobs_total = st["jobs"]
    minutes_all = st["minutes_w"] * all_runs / sampled_runs if sampled_runs else 0.0
    jobs_all = st["jobs_w"] * all_runs / sampled_runs if sampled_runs else 0.0
    sampled_minutes = minutes_all
    # the share of runner time on StarSling runners: the sampled split, a ratio of like with like
    share = (ss_min / runtime) if runtime > 0 else None
    ss_sling = sling_figure(ledger, "starsling_minutes")
    if ss_sling:
        # sling's StarSling-runner minutes are exact; against sling's own total when that is
        # sling's too, else the sampled estimate of every runner minute
        jm = sling_figure(ledger, "jobs_minutes")
        every = jm["minutes"] if jm else minutes_all
        on_starsling = every > 0 and ss_sling["minutes"] / every >= ON_STARSLING_SHARE
        if jm:
            share = min(1.0, ss_sling["minutes"] / jm["minutes"]) if jm["minutes"] > 0 else share
        else:
            # every minute is at least the StarSling minutes alone, and at least sling's exact
            # count over the sampled share: StarSling's part never reads above that share
            minutes_all = max(minutes_all, ss_sling["minutes"] / share if share else ss_sling["minutes"])
            if sampled_minutes > 0:
                # the jobs follow the minutes sling raised, at the sampled minutes per job
                jobs_all *= minutes_all / sampled_minutes
    return {"coverage": coverage, "repo_coverage": (sampled_runs / all_runs) if all_runs else 0.0,
            "comparable": coverage >= COVERAGE_BAR and current_net > 0 and not runs_floor and not on_starsling,
            "runs_floor": runs_floor, "runs_partial": runs_partial, "on_starsling": on_starsling,
            "providers": providers, "per_provider": per, "current": current,
            "free_blacksmith": per[wr.BLACKSMITH]["free"],
            "free_github": per[wr.GITHUB]["free"],
            "free_pooled": pooled,
            "current_net": current_net, "starsling": starsling,
            "saving": saving, "saving_pct": (saving / current_net) if current_net else 0.0,
            "bootstrap": boot,
            "jobs_sampled": jobs_total,
            # every job and runner minute, free ones included, scaled from the samples
            # the weights already scale each sampled repo to all its runs; only unsampled repos remain
            "jobs_all": jobs_all,
            "minutes_all": minutes_all, "starsling_share": share, "share_under_minute": (st["under_min"] / jobs_total) if jobs_total else 0.0,
            "github_rounding": rounding, "not_offered": not_offered,
            "public_free_minutes": st["public_free_min"], "public_offered_minutes": st.get("public_offered_min", 0.0), "already_starsling_minutes": ss_sling["minutes"] if ss_sling else st["starsling_min"],
            "already_starsling_exact": bool(ss_sling),
            "sampled_runs": len(ledger.get("samples") or []),
            "unmeasured_repos": [r for r, f in totals.items() if f.value > 0 and len(by_repo.get(r, [])) < 2],
            "compute_bound": sorted(st["compute_bound"], key=lambda c: -c["minutes"])[:8],
            "all_public": bool(ledger["repos"]) and not any(r["private"] for r in ledger["repos"])}


def _interval(values: list) -> Optional[tuple]:
    """The 5th to 95th percentile of the bootstrap values."""
    vals = sorted(v for v in values if v is not None)
    if len(vals) < 20:
        return None
    return vals[int(0.05 * (len(vals) - 1))], vals[int(round(0.95 * (len(vals) - 1)))]


def prices_nothing(est: Optional[dict]) -> bool:
    """A public repo that pays for no runner: its standard GitHub-hosted runners are free, so
    the page shows speed, not dollars. Blacksmith and larger runners bill public repos too,
    and a public repo on them is priced like a private one."""
    return bool((est or {}).get("all_public")) and not (est or {}).get("current_net", 0) > 0


def headline_saving(est: dict) -> dict:
    """What the chat summary and the page lead with: the estimated share saved.
    `range` is the bootstrap 90% interval of the share saved; when it spans zero
    the page claims no direction."""
    boot = est.get("bootstrap") or []
    return {"pct": est["saving_pct"], "amount": est["saving"], "coverage": est["coverage"],
            "range": _interval([b["pct"] for b in boot]),
            "current_range": _interval([b["current_net"] for b in boot]),
            "starsling_range": _interval([b["starsling"] for b in boot])}
