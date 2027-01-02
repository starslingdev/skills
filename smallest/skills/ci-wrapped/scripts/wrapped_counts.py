"""Exact counts and true floors from GitHub's capped `total_count`.

GitHub's run listing answers `total_count` for a `created=` range, but caps it
at COUNT_CAP: a range holding 3,818 runs reads 2,500. A reading below the cap
is exact; a reading at the cap is only a floor ("at least 2,500"). A capped
range is split in two at its midpoint and each half read again, recursively,
while the budget lasts.

Floor arithmetic, one node per date range:
  - a reading below the cap is exact: floor = value, exact = True
  - a reading at the cap is a floor: floor = COUNT_CAP
  - an unread node is a floor of 0
  - a node's floor is max(its own reading's floor, the sum of its children's
    floors); it is exact when its own reading is exact, or when both children
    are exact

Every figure that leaves this module carries an evidence class: `exact`,
`floor`, `estimate` (scaled from counted ranges, printed "~"), or `excluded`
(nothing read). Excluded figures are never drawn.

A range too busy to get under the cap inside the budget is estimated the way
ci-cost's census estimates a split it could not finish: at the rate over the
ranges that were counted, never below what is known (a capped range holds at
least COUNT_CAP). `estimate_range` picks which ranges to count: a few narrow
windows spread across the range, each halved until it reads under the cap, so a
repo running hundreds of runs an hour still gets counted windows.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

COUNT_CAP = 2500

EXACT, FLOOR, ESTIMATE, EXCLUDED = "exact", "floor", "estimate", "excluded"
ESTIMATE_WINDOWS = 12       # counted windows per capped range (the default; the collector sizes it to its budget)
ESTIMATE_WINDOWS_MIN = 4    # the fewest, when the budget is shared by several big repos
ESTIMATE_FILL = 0.7         # a window is sized to count about this share of the cap
ESTIMATE_MIN_S = 60         # a window this short still at the cap is not halved again


@dataclass
class Figure:
    """A number and how much we know about it."""
    value: int
    evidence: str  # EXACT | FLOOR | EXCLUDED

    @property
    def drawable(self) -> bool:
        return self.evidence != EXCLUDED and self.value > 0

    @classmethod
    def from_dict(cls, d: dict) -> "Figure":
        """A figure as the ledger stores it: {"value", "evidence"}."""
        return cls(int(d["value"]), d["evidence"])

    def to_dict(self, source: Optional[str] = None) -> dict:
        out = {"value": self.value, "evidence": self.evidence}
        if source:
            out["source"] = source
        return out


def has_runs(row: dict) -> bool:
    """A ledger repo row not counted at exactly 0 runs: it ran CI, or its count is unknown."""
    t = row["counts"]["total"]
    return not (t["value"] == 0 and t["evidence"] == EXACT)


def add(*figs: Figure) -> Figure:
    """Sum of figures: exact only when every part is exact; excluded parts add 0
    and turn the sum into a floor (the missing part is at least 0); any
    estimated part makes the sum an estimate."""
    if not figs:
        return Figure(0, EXCLUDED)
    total = sum(f.value for f in figs if f.evidence != EXCLUDED)
    if all(f.evidence == EXCLUDED for f in figs):
        return Figure(0, EXCLUDED)
    if all(f.evidence == EXACT for f in figs):
        return Figure(total, EXACT)
    if any(f.evidence == ESTIMATE for f in figs):
        return Figure(total, ESTIMATE)
    return Figure(total, FLOOR)


@dataclass
class Node:
    start: datetime
    end: datetime  # inclusive, whole seconds
    reading: Optional[int] = None  # raw total_count, None = unread
    children: list = field(default_factory=list)

    @property
    def capped(self) -> bool:
        return self.reading is not None and self.reading >= COUNT_CAP

    def floor(self) -> int:
        own = 0 if self.reading is None else min(self.reading, COUNT_CAP) if self.capped else self.reading
        kids = sum(c.floor() for c in self.children) if self.children else 0
        return max(own, kids)

    def exact(self) -> bool:
        if self.reading is not None and not self.capped:
            return True
        return bool(self.children) and all(c.exact() for c in self.children)

    def figure(self) -> Figure:
        if self.reading is None and not self.children:
            return Figure(0, EXCLUDED)
        if self.exact():
            return Figure(self.floor(), EXACT)
        return Figure(self.floor(), FLOOR)

    def split(self) -> list:
        """Two halves at the midpoint, inclusive ranges that do not overlap."""
        span = int((self.end - self.start).total_seconds())
        if span < 1:
            return []
        mid = self.start + timedelta(seconds=span // 2)
        self.children = [Node(self.start, mid), Node(mid + timedelta(seconds=1), self.end)]
        return self.children


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s) -> Optional[datetime]:
    """An ISO-8601 time as GitHub writes it ("...Z"); None when it does not parse."""
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def next_month(y: int, m: int) -> tuple:
    """(year, month) of the month after y-m."""
    return y + (m == 12), m % 12 + 1


def created_range(start: datetime, end: datetime) -> str:
    return f"{iso(start)}..{iso(end)}"


def count_tree(root: Node, read: Callable[[Node], Optional[int]], can_spend: Callable[[], bool]) -> Node:
    """Read `root`, then split capped nodes breadth-first while `can_spend()`.
    `read(node)` returns total_count or None when the read failed or the budget
    refused it. Breadth-first, so a short budget still tightens the whole range
    evenly rather than resolving one corner exactly."""
    if root.reading is None and not root.children:
        if not can_spend():
            return root
        root.reading = read(root)
    queue = [root] if root.capped else []
    while queue:
        node = queue.pop(0)
        for child in node.split():
            if not can_spend():
                return root
            child.reading = read(child)
            if child.capped:
                queue.append(child)
    return root


def estimate_range(start: datetime, end: datetime, read: Callable[[datetime, datetime], Optional[int]],
                   can_spend: Callable[[], bool], rng, windows: int = ESTIMATE_WINDOWS,
                   per_s: Optional[float] = None, seen=None) -> Optional[Figure]:
    """Runs in [start, end] (inclusive, whole seconds) for a range whose count
    is capped: `windows` windows evenly spaced across the range from one random
    phase, each read whole. The spacing is not a whole number of days, so the
    windows walk through every hour of the day. A window still at the cap is
    quartered and read again; each window's width carries to the next, narrowed
    after a capped read and widened after a light one, so each call counts close
    to the cap. The estimate is the mean of the windows' rates (each stands for an
    equal slice of the range, whatever its width), times the range's length, each window weighted alike (never below COUNT_CAP or the runs counted). `per_s`, a
    rate already seen nearby, sizes the first window; `seen(a, b, runs)` hears
    each window counted. None when no window was counted (the range stays a floor)."""
    span = (end - start).total_seconds() + 1
    step = span / windows
    phase = step * rng.random()
    width = step if not per_s else min(step, max(ESTIMATE_MIN_S, ESTIMATE_FILL * COUNT_CAP / per_s))
    counted, rates = 0, []
    for i in range(windows):
        centre = start + timedelta(seconds=phase + step * i)
        while True:
            if not can_spend():
                break
            a = max(start, centre - timedelta(seconds=width / 2)).replace(microsecond=0)
            b = min(end, a + timedelta(seconds=width) - timedelta(seconds=1)).replace(microsecond=0)
            got = read(a, b)
            if got is None:
                break
            if got < COUNT_CAP:
                counted += got
                rates.append(got / ((b - a).total_seconds() + 1))
                if seen:
                    seen(a, b, got)
                if got < COUNT_CAP * ESTIMATE_FILL / 2:  # light: the next window can be wider
                    width = min(step, width * 2)
                break
            if width <= ESTIMATE_MIN_S:
                break
            width = max(ESTIMATE_MIN_S, width / 4)
    if not rates:
        return None
    # each window stands for an equal slice of the range, whatever its width: the mean of
    # their rates. (Pooling counts over seconds weights the wide, quiet windows and
    # undercounts the busy stretches that had to be read narrow.)
    value = max(COUNT_CAP, int(round(sum(rates) / len(rates) * span)), int(counted))
    return Figure(value, ESTIMATE)


def _round_2sf(n: int) -> int:
    if n < 100:
        return n
    unit = 10 ** (len(str(n)) - 2)
    return int(n / unit + 0.5) * unit


def _round_down_2sf(n: int) -> int:
    if n < 100:
        return n
    digits = len(str(n))
    unit = 10 ** (digits - 2)
    return (n // unit) * unit


def display(fig: Figure) -> Optional[str]:
    """Card text for a figure, or None when it must not be drawn.

    Exact figures under 1,000 print exactly. Anything else at or above 1,000
    is rounded DOWN to two significant figures and carries "+", unless it is
    exact and already round. Floors under 1,000 print as "N+". A displayed
    figure is never above the truth."""
    if not fig.drawable:
        return None
    v = fig.value
    if fig.evidence == ESTIMATE:
        return f"~{_round_2sf(v):,}"
    if fig.evidence == EXACT and v < 1000:
        return f"{v:,}"
    r = _round_down_2sf(v)
    if fig.evidence == EXACT and r == v:
        return f"{v:,}"
    return f"{r:,}+"


def workflow_shares(mix: dict, counts: dict) -> dict:
    """Each workflow's share of the runs over the listed months, each month's
    listed runs standing for that month's count (or for themselves when the
    month has none)."""
    tot = defaultdict(float)
    for key, names in mix.items():
        listed = sum(names.values())
        if not listed:
            continue
        runs = int(counts[key]["value"]) if key in counts else listed
        for name, n in names.items():
            tot[name] += runs * n / listed
    s = sum(tot.values())
    return {k: v / s for k, v in tot.items()} if s else {}
