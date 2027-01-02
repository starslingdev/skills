#!/usr/bin/env python3
"""ci-wrapped: one repo's CI year as a shareable HTML page.

    python3 wrapped_cli.py owner/repo [--year 2026 | --last-12-months]
                           [--anonymous] [--tz ZONE] [--sling] [--out DIR]
    python3 wrapped_cli.py <owner> [--repos owner/repo] ...
    python3 wrapped_cli.py --from-ledger LEDGER.json [--anonymous] [--tz ZONE] [--out DIR]

It counts one repo at a time. Given an owner (org or user) and no repo, it counts
the owner's one active repo, or asks which repo when there are several.

Exit codes:
  0  page written
  2  usage error (more than one repo named, a name GitHub would not allow), gh
     missing, or the owner or the repo could not be read
  3  ask once: the owner has several active repos. The ASK line lists the five
     busiest by runs in the last 30 days and names a rerun for each,
     `--repos <busiest>` first (the default).
  4  GitHub's quota: too little of it is left, or its rate limit stopped the run
     before the card counts were read. No page is written; the message says when
     the quota resets.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from typing import Callable, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import wrapped_collect as col  # noqa: E402
import wrapped_estimate as we  # noqa: E402
import wrapped_gh as wg  # noqa: E402
import wrapped_render as rend  # noqa: E402
import wrapped_sling as ws  # noqa: E402


EXIT_OK, EXIT_USAGE, EXIT_ASK, EXIT_QUOTA = 0, 2, 3, 4
ONE_REPO = "ci-wrapped takes one repo: owner/repo"


def say(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def reset_text(reset_at: Optional[float], now: float) -> str:
    if not reset_at:
        return "GitHub's quota resets within the hour"
    at = datetime.fromtimestamp(reset_at, timezone.utc)
    mins = max(0, int(round((reset_at - now) / 60)))
    return "GitHub's quota resets at %s UTC (in about %d min)" % (at.strftime("%H:%M"), mins)


def repos_n(n: int) -> str:
    return rend._count(str(n), "repo")


ASK_REPOS = 5  # repos the pick-a-repo ASK names


def ranked_text(row: dict) -> str:
    n = row.get("runs_30d")
    if n is None:
        return "not read"
    mark = {col.wc.ESTIMATE: ("~", ""), col.wc.FLOOR: ("", "+")}.get(row.get("evidence"), ("", ""))
    return "%s%s%s run%s" % (mark[0], format(n, ","), mark[1], "" if n == 1 and not any(mark) else "s")


def ask_repo(ranked: list, n_repos: int, window_label: str) -> int:
    """Print the busiest repos and one ASK line naming a rerun for each, the
    busiest first (the default). ci-wrapped counts one repo at a time."""
    top = ranked[:ASK_REPOS]
    say("busiest repos by runs in the last 30 days of %s%s:" % (
        window_label, "" if n_repos <= col.RANK_MAX else " (the %d most recently pushed of %d read)"
        % (col.RANK_MAX, n_repos)))
    for i, r in enumerate(top, 1):
        say("  %d. %s  %s" % (i, r["full_name"], ranked_text(r)))
    opts = ["`--repos %s --busiest` (the busiest; the default)" % top[0]["full_name"]]
    opts += ["`--repos %s`" % r["full_name"] for r in top[1:]]
    say("ASK: which repo should the card cover? Rerun with %s." % ", or with ".join(opts))
    return EXIT_ASK


def quota_stop(client, why: str) -> int:
    say("%s; no page was written. %s; rerun then (answers already read are cached)."
        % (why, reset_text(client.reset_at, client.now())))
    return EXIT_QUOTA


def default_cache(account: str) -> str:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "ci-wrapped", account.lower())


def default_out(name: str) -> str:
    """Where a run keeps the page and its ledger: one folder per repo under the
    home folder, the person's to find again (an agent's scratch folder is not)."""
    return os.path.join(os.path.expanduser("~"), "ci-wrapped", re.sub(r"[^a-z0-9._-]+", "-", name.lower()))


def months_of(ledger: dict) -> list:
    start, end = col.wc.parse_iso(ledger["window"]["start"]), col.wc.parse_iso(ledger["window"]["end"])
    return [m[0] for m in col.months_in({"start": start, "end": end})]


def pin_window(window: dict, cache_dir: str, now: datetime, repo: Optional[str] = None) -> dict:
    """Reuse the window of a run of the same repo started less than a day ago. A
    window that ends "now" moves every run, and every count path names its end, so
    without this a rerun would never hit the cache. Pinned per repo: another repo
    has nothing cached to reuse, and an older window would only cost it the month
    sling reads to date."""
    name = "window.json" if not repo else "window-%s.json" % re.sub(r"[^a-z0-9._-]+", "-", repo.lower())
    path = os.path.join(cache_dir, name)
    try:
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
        if 0 <= now.timestamp() - float(rec["at"]) <= wg.CACHE_TTL_S:
            start = datetime.fromisoformat(rec["start"].replace("Z", "+00:00"))
            end = datetime.fromisoformat(rec["end"].replace("Z", "+00:00"))
            return dict(window, start=start, end=end)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    os.makedirs(cache_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"at": now.timestamp(), "start": col.wc.iso(window["start"]),
                   "end": col.wc.iso(window["end"])}, fh)
    return window


def _zone_ok(name: str) -> bool:
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(name)
        return True
    except Exception:  # noqa: BLE001 - any failure means "not a zone this machine knows"
        return False


def _after_zoneinfo(path: str) -> Optional[str]:
    """'Area/City' from a path such as /usr/share/zoneinfo/Area/City."""
    if "zoneinfo/" not in path:
        return None
    name = path.rsplit("zoneinfo/", 1)[1]
    for prefix in ("posix/", "right/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name or None


def local_zone_name(environ=None, localtime: str = "/etc/localtime",
                    timezone_file: str = "/etc/timezone") -> Optional[str]:
    """This machine's IANA zone name: $TZ, else the zone /etc/localtime links to,
    else /etc/timezone. None when none of them names a zone this machine knows."""
    env = os.environ if environ is None else environ
    cands = []
    tz = (env.get("TZ") or "").strip()
    if tz:
        tz = tz[1:] if tz.startswith(":") else tz
        cands.append(_after_zoneinfo(tz) or tz)
    try:
        if os.path.islink(localtime):
            cands.append(_after_zoneinfo(os.path.realpath(localtime)) or "")
    except OSError:
        pass
    try:
        with open(timezone_file, encoding="utf-8") as fh:
            cands.append(fh.readline().strip())
    except OSError:
        pass
    for c in cands:
        if c and _zone_ok(c):
            return c
    return None


def resolve_tz(name: Optional[str], note: Optional[Callable[[str], None]] = None):
    """--tz Area/City, else this machine's named zone, so the night and weekend shares keep
    each date's own UTC offset (DST included). GitHub reports times in UTC; when
    the machine's zone cannot be named, UTC, and `note` says so."""
    from zoneinfo import ZoneInfo
    if name:
        return ZoneInfo(name)
    local = local_zone_name()
    if local:
        return ZoneInfo(local)
    if note:
        note("could not tell this machine's timezone; showing times in UTC (pass --tz Area/City to change it)")
    try:
        return ZoneInfo("UTC")
    except Exception:  # noqa: BLE001 - no tz database on this machine
        return timezone.utc


def figures(ledger: dict, anonymous: bool = False, tz=None) -> tuple:
    """(months, card, estimate), computed once for both the page and the summary:
    the estimate's bootstrap is the slow part of a render."""
    months = months_of(ledger)
    return months, we.card(ledger, months, anonymous=anonymous, tz=tz), we.estimate(ledger, len(months))


def write_page(ledger: dict, out_dir: str, anonymous: bool, tz=None, theme: str = "dark",
               figs: Optional[tuple] = None) -> str:
    months, c, est = figs or figures(ledger, anonymous, tz)
    page = rend.render_page(ledger, months, len(months), anonymous=anonymous, tz=tz, theme=theme, c=c, est=est)
    # named for the repo, as its card is titled
    who = "anonymous" if anonymous else re.sub(r"[^a-z0-9._-]+", "-", rend.shown_handle(ledger).lower().lstrip("@"))
    if not anonymous and rend.repo_mask(ledger):
        # a private repo's page names its owner alone; a short digest of the repo keeps two
        # of one owner's repos from writing the same file
        who += "-" + hashlib.sha256(ledger["repos"][0]["full_name"].lower().encode()).hexdigest()[:6]
    name = "ci-wrapped-%s-%s.html" % (who, ledger["window"]["slug"])
    os.makedirs(out_dir, exist_ok=True)  # a new --out folder, not a failure after the whole run's calls
    path = os.path.join(out_dir, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(page)
    return path


def asset_base(page_path: str, day: str) -> str:
    """The video's and cards' shared name: the page's (owner and window), then when they are made
    (YYYY-MM-DD-HHMM, UTC), so two windows' exports, or two runs', never share a file."""
    stem = os.path.basename(page_path)[:-len(".html")]
    return os.path.join(os.path.dirname(os.path.abspath(page_path)), stem + "-on-" + day)


def asset_lines(page_path: str, day: Optional[str] = None) -> str:
    base = asset_base(page_path, day or datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M"))
    return "\n".join(["video: " + base + "-story.mp4", "cards: " + base + "-card-dark.png, " + base + "-card-bright.png"])


def summary(ledger: dict, figs: Optional[tuple] = None) -> str:
    _months, c, est = figs or figures(ledger)
    head = we.headline_saving(est)
    lines = []
    runs = rend.wc.display(c["runs"]) or "0"
    if est.get("on_starsling"):
        lines.append("Your CI already runs on StarSling: no comparison.")
    elif we.prices_nothing(est):
        # the page's rule: standard runners are free in public repos, so nothing is priced
        lines.append("The repo is public: standard GitHub-hosted runners cost nothing there, "
                     "so the page shows runner speed, not dollars.")
    elif est["comparable"]:
        lines.append(rend.re_tags(rend.money_sentence(head, est, runs)))
    else:
        lines.append("No dollar comparison: " + rend.re_tags(rend._no_compare_note(est)))
    lines.append("%s workflow runs in %s." % (runs, ledger["window"]["label"]))
    sl = ledger.get("sling") or {}
    if sl.get("source") == ws.SOURCE_SLING:
        used = [k for k, v in (sl.get("figures") or {}).items() if (v or {}).get("source") == ws.SOURCE_SLING]
        lines.append("sling (StarSling-runner work): %s (%d sling calls; they spend no GitHub API quota)."
                     % (", ".join(used) or "no figures", sl.get("calls", 0)))
    u = ledger.get("usage") or {}
    lines.append("GitHub API: %s of %s budgeted calls%s." % (u.get("spent", 0), u.get("budget", 0),
                 ("; stopped early by the %s" % u["stopped"]) if u.get("stopped") else ""))
    jr = ledger.get("jobs_read") or {}
    if jr.get("path") == "graphql":
        lines.append("Jobs of %d sampled runs read through GraphQL (%d requests, %d points; %d REST label reads)."
                     % (jr.get("graphql_runs", 0), jr.get("graphql_requests", 0), jr.get("graphql_points", 0),
                        jr.get("label_reads", 0)))
    elif jr.get("why") and jr["why"] != "no GraphQL client":
        lines.append("Jobs read through REST, one call a run, so the sample is smaller (GraphQL: %s)." % jr["why"])
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ci-wrapped", description=ONE_REPO)
    ap.add_argument("target", nargs="?", help="owner/repo, or an owner (org or user) to pick a repo from")
    ap.add_argument("--repos", help="owner/repo: the one repo to count")
    ap.add_argument("--year", type=int)
    ap.add_argument("--last-12-months", action="store_true")
    ap.add_argument("--anonymous", action="store_true", help="leave the repo's name off the page")
    ap.add_argument("--busiest", action="store_true",
                    help="the repo is the owner's busiest (the ask's default): a private one shows as "
                         "'Busiest repo in @owner'")
    ap.add_argument("--out", default=None,
                    help="folder for the page and its ledger (default: ~/ci-wrapped/<owner>-<repo>)")
    ap.add_argument("--cache-dir")
    ap.add_argument("--from-ledger")
    ap.add_argument("--tz", help="IANA zone for the busiest day, the busiest weekday and the night and weekend shares "
                    "(default: this machine's zone)")
    ap.add_argument("--sling", action="store_true",
                    help="also ask the sling CLI for StarSling-runner counts (off by default: every figure "
                         "comes from GitHub)")
    ap.add_argument("--no-sling", action="store_true",
                    help="never ask sling (the default; also: CI_WRAPPED_SOURCE=gh)")
    ap.add_argument("--theme", choices=rend.THEMES, default="dark",
                    help="the card's theme when the page opens (the page can switch it)")
    ap.add_argument("--video", action="store_true",
                    help="also print where the story video and the card images go (SKILL.md step 6)")
    a = ap.parse_args(argv)
    try:
        tz = resolve_tz(a.tz, note=say)
    except Exception:
        print("unknown --tz %r: use an IANA name such as America/Los_Angeles" % a.tz, file=sys.stderr)
        return EXIT_USAGE

    if a.from_ledger:
        with open(a.from_ledger, encoding="utf-8") as fh:
            ledger = json.load(fh)
        figs = figures(ledger, a.anonymous, tz)
        # beside its ledger unless told otherwise
        path = write_page(ledger, a.out or os.path.dirname(os.path.abspath(a.from_ledger)), a.anonymous, tz,
                          a.theme, figs)
        print(summary(ledger, figs))
        print("page: " + os.path.abspath(path))
        if a.video:
            print(asset_lines(path))
        return 0
    if a.repos and "," in a.repos.strip(",") or a.repos is not None and not a.repos.strip(" ,"):
        say(ONE_REPO)
        return EXIT_USAGE
    repo = a.repos.strip(" ,") if a.repos else (a.target if a.target and "/" in a.target else None)
    if repo is not None and not wg.valid_repo(repo):
        say("not a GitHub owner/name: %s (%s)" % (repo, ONE_REPO))
        return EXIT_USAGE
    owner = repo.split("/")[0] if repo else a.target
    if a.target and repo and a.repos and "/" not in a.target and a.target.lower() != owner.lower():
        say("--repos %s is not one of %s's repos" % (repo, a.target))
        return EXIT_USAGE
    if not owner:
        ap.error("an owner/repo (or an owner to pick a repo from) is required")
    if not wg.valid_login(owner):
        say("%r is not a GitHub org or user name (letters, digits and single hyphens)" % owner)
        return EXIT_USAGE
    if a.year and a.last_12_months:
        ap.error("--year and --last-12-months are exclusive")
    if not shutil.which("gh"):
        say("gh is not installed; install the GitHub CLI and run `gh auth login`.")
        return EXIT_USAGE

    now = datetime.now(timezone.utc)
    window = col.window_for(a.year, a.last_12_months, now)
    cache = a.cache_dir or default_cache(owner)
    window = pin_window(window, os.path.join(cache, window["slug"]), now, repo)
    client = wg.Client(budget=1, cache_dir=os.path.join(cache, window["slug"]), progress=say)
    core = client.rate_limit()
    budget = wg.allocation(core)
    client.budget = budget
    say("budget: %d GitHub API calls (%s)" % (budget, "quota unreadable, using the cap" if core is None
        else "%d remaining this hour" % core["remaining"]))
    if budget <= client.spent + col.RERUN_PRE_CALLS:
        return quota_stop(client, "GitHub's API quota is too low to read the repo (%s calls left this hour)"
                          % (core or {}).get("remaining", 0))
    if client.whoami() is None:
        client.cache_dir = None  # the cache is keyed by login; without one, nothing is cached
        say("could not read the signed-in login; running without the cache")

    c = col.Collector(client, owner, window, progress=say,
                      sling=ws.Sling(no_sling=a.no_sling or not a.sling, cache_dir=client.cache_dir,
                                     cache_key="%s\n%s" % ((client.identity or "").lower(), col.wc.iso(window["end"])),
                                     now=lambda: datetime.now(timezone.utc).timestamp()),
                      now=now, tz=tz)
    c.ledger["read_at"] = col.wc.iso(now)  # tells a late CI start from GitHub's history horizon
    if repo:
        try:
            repos = c.named_repo(repo)
        except col.RepoUnreadable as e:
            if client.stopped == wg.RATE_LIMITED:
                return quota_stop(client, "GitHub's rate limit stopped the run while reading %s" % repo)
            say("could not read %s (%s); check the name and `gh auth status`" % (repo, e.why))
            return EXIT_USAGE
    elif c.resolve_account() is None:
        if client.stopped == wg.RATE_LIMITED:
            return quota_stop(client, "GitHub's rate limit stopped the run while reading %s" % owner)
        say("could not read %s as an org or a user (check the name and `gh auth status`)" % owner)
        return EXIT_USAGE
    else:
        listed = c.list_repos()
        if client.stopped == wg.RATE_LIMITED:
            return quota_stop(client, "GitHub's rate limit stopped the run while listing %s's repos" % owner)
        if not listed:
            say("%s has no repo pushed to since %s; name one with `%s/<repo>`"
                % (owner, (window["start"] - col.timedelta(days=col.STALE_DAYS)).date(), owner))
            return EXIT_USAGE
        if len(listed) > 1:
            ranked = c.rank_repos(listed)
            if client.stopped == wg.RATE_LIMITED:
                return quota_stop(client, "GitHub's rate limit stopped the run while ranking %s's repos" % owner)
            unread = [r for r in ranked if r["runs_30d"] is None]
            if unread and not client.can_spend():
                # an unread repo sorts last, so naming a busiest would be a guess
                return quota_stop(client, "GitHub's API quota ran out ranking %s's repos (%d of %d read)"
                                  % (owner, len(ranked) - len(unread), len(ranked)))
            read = [r for r in ranked if r["runs_30d"] is not None]
            if not read:
                say("could not read run counts for any of %s's repos (check `gh auth status`)" % owner)
                return EXIT_USAGE
            if unread:
                say("could not read run counts for %s; not ranked: %s"
                    % (repos_n(len(unread)), ", ".join(r["full_name"] for r in unread)))
            return ask_repo(read, len(listed), window["label"])
        repos = c.one_repo(listed[0])  # one active repo: its card, as `owner/repo` would make it
    name = repos[0]["full_name"]
    card_share = col.plan_card_share(client.remaining())
    if card_share < 1:
        return quota_stop(client, "GitHub's API quota is too low to count runs in %s" % name)
    say("counting runs in %s for %s" % (name, window["label"]))
    ledger = c.run(repos, card_share)
    # a private repo's card says "Busiest repo in @owner" only when it is: the ask's
    # busiest pick, or the owner's one active repo
    ledger["busiest"] = bool(a.busiest or not repo)
    if c.card_stopped == wg.RATE_LIMITED:
        # A card from part of the counts would understate the year (a zero-run card for
        # a repo with runs); stop instead, and say when a rerun can finish it.
        return quota_stop(client, "GitHub's rate limit stopped the run before the card counts were read")
    if (ledger["repos"][0]["counts"].get("total") or {}).get("evidence") == col.wc.EXCLUDED:
        # the repo read, but no run count did (a 403 on its Actions): a page would say 0 runs
        say("could not read the workflow runs of %s; no page was written. The token needs read "
            "access to the repo's Actions (check `gh auth status`)." % name)
        return EXIT_USAGE
    out = a.out or default_out(name)
    os.makedirs(out, exist_ok=True)
    lpath = os.path.join(out, "ledger-%s-%s.json" % (re.sub(r"[^a-z0-9._-]+", "-", name.lower()), window["slug"]))
    with open(lpath, "w", encoding="utf-8") as fh:
        json.dump(ledger, fh, indent=1)
    figs = figures(ledger, a.anonymous, tz)
    path = write_page(ledger, out, a.anonymous, tz, a.theme, figs)
    print(summary(ledger, figs))
    print("page: " + os.path.abspath(path))
    if a.video:
        print(asset_lines(path))
    print("ledger: " + os.path.abspath(lpath))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
