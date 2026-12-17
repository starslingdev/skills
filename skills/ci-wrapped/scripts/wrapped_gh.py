"""A budgeted, cached `gh api` client.

Every REST call that is not answered from the cache spends one unit of the
budget. When the budget is spent, `get` returns None and the caller treats the
figure as unread (a floor of 0), so a short budget never produces a wrong
number, only a looser floor.

Every call counts, `/rate_limit` and the login lookup included (GitHub does not
charge `/rate_limit` to the quota, but the stated budget is a ceiling on calls
made), so the calls a run makes never exceed its budget.

Cache: one JSON file per successful response under the cache directory, kept
for CACHE_TTL_S, so an interrupted run resumes without spending its budget
again. The same answers are also kept in memory for the run, cache directory or
not, so a read made twice in one run is paid once; a hit from memory counts
exactly as a hit from disk would. Entries are keyed by the signed-in login as well as the path: what an
answer holds depends on who asked (private repos), so one login's answers are
never served to another.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Optional

log = logging.getLogger("ci-wrapped")
if os.environ.get("STARSLING_LOG_LEVEL"):
    logging.basicConfig(level=getattr(logging, os.environ["STARSLING_LOG_LEVEL"].upper(), logging.INFO),
                        stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")

CACHE_TTL_S = 24 * 3600
MAX_RATE_WAIT_S = 900
SEARCH_GAP_S = 3.0      # search allows 30 a minute; its secondary limit trips sooner
SEARCH_RETRY_S = 60
DEFAULT_CAP = 500
RATE_LIMITED = "GitHub's rate limit"  # Client.stopped when GitHub refused calls past a short wait

# GitHub's rules for names: a login is letters, digits and single hyphens (not
# leading or trailing), at most 39 characters; a repo name is letters, digits,
# '.', '-' and '_', at most 100, and never '.' or '..'.
_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
_REPO = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


def valid_login(name) -> bool:
    return isinstance(name, str) and bool(_LOGIN.match(name))


def valid_repo(full) -> bool:
    """owner/name, each part as GitHub allows it."""
    if not isinstance(full, str) or full.count("/") != 1:
        return False
    owner, name = full.split("/")
    return valid_login(owner) and bool(_REPO.match(name)) and name not in (".", "..")


def path_segment(s: str) -> str:
    """One URL path segment, escaped (a '/', '#' or '?' cannot leak into the path)."""
    from urllib.parse import quote
    return quote(str(s), safe="")


class Response(dict):
    @property
    def status(self) -> int:
        return int(self.get("status") or 0)

    @property
    def body(self) -> Any:
        return self.get("body")


def _parse_include(out: str) -> Response:
    """Parse `gh api -i` output: status line, headers, blank line, body."""
    head, _, body = out.partition("\r\n\r\n") if "\r\n\r\n" in out else out.partition("\n\n")
    lines = head.splitlines()
    status = 0
    if lines and lines[0].startswith("HTTP/"):
        try:
            status = int(lines[0].split()[1])
        except (IndexError, ValueError):
            status = 0
    headers = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        headers[k.strip().lower()] = v.strip()
    try:
        parsed = json.loads(body) if body.strip() else None
    except json.JSONDecodeError:
        parsed = None
    return Response(status=status, headers=headers, body=parsed)


def _run(args: list) -> Response:
    """Run a `gh api -i` command; a call that got no HTTP answer is status 0 with gh's own error."""
    proc = subprocess.run(args, capture_output=True, text=True, timeout=120)
    res = _parse_include(proc.stdout or "")
    if not res.status:
        res["status"] = 0
        res["error"] = (proc.stderr or "").strip()[:300]
    return res


def gh_runner(path: str) -> Response:
    return _run(["gh", "api", "-i", "-H", "Accept: application/vnd.github+json",
                 "-H", "X-GitHub-Api-Version: 2022-11-28", path])


def gh_graphql(query: str, variables: dict) -> Response:
    """POST /graphql through `gh api graphql`, each variable a string field; a
    list variable goes as repeated `name[]=item` fields, which gh sends as a
    JSON array."""
    args = ["gh", "api", "graphql", "-i", "-f", "query=" + query]
    for k, v in variables.items():
        if v is None:
            continue  # an unset variable is left out: gh would send the text "None"
        if isinstance(v, (list, tuple)):
            for item in v:
                args += ["-f", f"{k}[]={item}"]
        else:
            args += ["-f", f"{k}={v}"]
    return _run(args)


GQL_SEARCHES = 40  # aliased searches per GraphQL request
_SCOPE = re.compile(r"(?<![-\w])(repo|org|user):([\w.-]+(?:/[\w.-]+)?)")


def _search_path(q: str) -> str:
    """The REST search path for `q`, one result: also the cache key GraphQL's answers share."""
    from urllib.parse import quote
    return "search/issues?q=" + quote(q, safe="") + "&per_page=1"


def _scopes(qs: list) -> list:
    """The distinct (kind, name) search scopes the queries name: repo:o/n, org:x, user:x."""
    return list(dict.fromkeys((k, n) for q in qs for k, n in _SCOPE.findall(q)
                              if (k == "repo") == ("/" in n)))


AVATAR_HOST = "https://avatars.githubusercontent.com/"
AVATAR_MAX_BYTES = 256 * 1024
_IMAGE_MAGIC = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpeg"), (b"GIF87a", "gif"), (b"GIF89a", "gif"))


def fetch_bytes(url: str) -> Optional[bytes]:
    """GET an image; None on any failure or past AVATAR_MAX_BYTES."""
    import urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "ci-wrapped"}),
                                    timeout=20) as r:
            data = r.read(AVATAR_MAX_BYTES + 1)
    except Exception:  # noqa: BLE001 - an avatar is decoration: any failure means the monogram
        return None
    return data if len(data) <= AVATAR_MAX_BYTES else None


def image_data_uri(data: Optional[bytes]) -> Optional[str]:
    """A data: URI for PNG, JPEG or GIF bytes, told by their magic bytes; None
    for anything else, so the page never embeds a type it did not check."""
    import base64
    if not data:
        return None
    for magic, kind in _IMAGE_MAGIC:
        if data.startswith(magic):
            return f"data:image/{kind};base64," + base64.b64encode(data).decode("ascii")
    return None


class Client:
    def __init__(self, budget: int, cache_dir: Optional[str] = None,
                 runner: Callable[[str], Response] = gh_runner,
                 graphql: Optional[Callable[[str, dict], Response]] = None,
                 fetch: Callable[[str], Optional[bytes]] = fetch_bytes,
                 sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], float] = time.time,
                 progress: Callable[[str], None] = lambda s: print(s, file=sys.stderr, flush=True)):
        self.budget = max(0, int(budget))
        self.spent = 0
        self.cached = 0
        self.rest_cached = 0  # cached answers whose first read spent a budget call (REST, not GraphQL)
        self.cache_dir = cache_dir
        self.runner = runner
        # GraphQL counts searches with no 30-a-minute spacing; off unless asked
        # for, or when the REST runner is the real gh (a fake runner gets no real GraphQL)
        self.graphql = graphql if graphql is not None else (gh_graphql if runner is gh_runner else None)
        self.fetch = fetch
        self.sleep = sleep
        self._last_search = 0.0
        self.now = now
        self.progress = progress
        self.stopped: Optional[str] = None  # why calls stopped early, for the usage line
        self.reset_at: Optional[float] = None  # epoch seconds the quota resets, when GitHub said
        self.identity: Optional[str] = None  # the signed-in login, part of every cache key
        # GraphQL has its own hourly allowance, in points, apart from the REST quota the
        # budget counts: its requests spend no budget call and are tallied here instead.
        # The first refusal or failure turns it off for the rest of the run, so a session
        # where GitHub refuses GraphQL outright wastes one request at most.
        self.gql_off: Optional[str] = None
        self.gql_requests = 0
        self.gql_points = 0
        self.gql_remaining: Optional[int] = None
        self._lock = threading.Lock()
        self._mem: dict = {}  # cache key -> the record a cache file would hold, for this run
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)

    # --- budget -----------------------------------------------------------
    def can_spend(self) -> bool:
        with self._lock:
            return self.stopped is None and self.spent < self.budget

    def remaining(self) -> int:
        with self._lock:
            return max(0, self.budget - self.spent)

    def reads_left(self) -> int:
        """The budget less every REST read so far, cached ones included: what a first
        run would have left here, so a rerun from the cache makes the same reads."""
        with self._lock:
            return max(0, self.budget - self.spent - self.rest_cached)

    def _reserve(self) -> bool:
        with self._lock:
            if self.stopped is not None or self.spent >= self.budget:
                if self.stopped is None:
                    self.stopped = "budget"
                return False
            self.spent += 1
            return True

    # --- GraphQL ----------------------------------------------------------
    def gql_available(self) -> bool:
        return self.graphql is not None and self.gql_off is None

    def gql(self, query: str, variables: dict, cache: bool = False, soft: bool = False) -> Optional[Response]:
        """One GraphQL request, or None when GraphQL is off for this run. A
        response that is not a 200 carrying `data` (a 403 refusal, a server
        error, gh failing) turns GraphQL off for the rest of the run; a 200
        with `errors` beside its data is the caller's to judge. The points a
        request cost and the points left are read off `rateLimit` when the
        query asks for it. With `cache`, an answer without errors is kept like
        a REST one (keyed by the query, its variables and the signed-in login),
        so a rerun asks GraphQL nothing for it. With `soft`, a failure that is not a
        refusal (a timeout, a 5xx, gh failing without a 401 or 403) leaves GraphQL on:
        a heavy search may fail where the next request would not."""
        if not self.gql_available():
            return None
        key = ("graphql:" + hashlib.sha256((query + "\n" + json.dumps(variables, sort_keys=True)).encode()).hexdigest()
               if cache else None)
        hit = self._hit(key, lambda h: isinstance(h.body, dict) and isinstance(h.body.get("data"), dict)) \
            if key else None
        if hit is not None:
            return hit
        with self._lock:
            self.gql_requests += 1
        log.debug("GRAPHQL %d variables", len(variables))
        res = self.graphql(query, variables)
        body = res.body if isinstance(res.body, dict) else {}
        data = body.get("data")
        if res.status != 200 or not isinstance(data, dict):
            msg = str(body.get("message") or "")[:120]
            err = str(res.get("error") or "")
            refused = res.status in (401, 403) or "HTTP 401" in err or "HTTP 403" in err
            if soft and not refused:
                log.debug("GraphQL request failed (%s); GraphQL stays on", res.status)
                return None
            why = (f"GitHub answered {res.status}" if res.status else "the request failed") + (f": {msg}" if msg else "")
            with self._lock:
                self.gql_off = self.gql_off or why
            log.debug("GraphQL off for this run (%s)", why)
            return None
        rl = data.get("rateLimit")
        if isinstance(rl, dict):
            with self._lock:
                if isinstance(rl.get("cost"), int):
                    self.gql_points += rl["cost"]
                if isinstance(rl.get("remaining"), int):
                    self.gql_remaining = rl["remaining"]
        if key and not body.get("errors"):
            self._cache_put(key, body, spent=False)
        return res

    # --- cache ------------------------------------------------------------
    def _who(self) -> str:
        return (self.identity or "").lower()

    def _cache_path(self, path: str) -> Optional[str]:
        if not self.cache_dir:
            return None
        key = self._who() + "\n" + path
        return os.path.join(self.cache_dir, hashlib.sha256(key.encode()).hexdigest()[:32] + ".json")

    def _record(self, path: str) -> Optional[dict]:
        """The cached record for `path`: this run's memory first, then the cache file."""
        rec = self._mem.get(self._who() + "\n" + path)
        if rec is not None:
            return dict(rec, body=json.loads(rec["body"]))  # a fresh copy, as a file read gives
        p = self._cache_path(path)
        if not p or not os.path.exists(p):
            return None
        try:
            with open(p, encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return None
        return rec if rec.get("path") == path and rec.get("who", "") == self._who() else None

    def _cache_get(self, path: str) -> Optional[Response]:
        rec = self._record(path)
        if rec is None or self.now() - float(rec.get("at", 0)) > CACHE_TTL_S:
            return None
        if rec.get("spent", not path.startswith("graphql:")):
            with self._lock:
                self.rest_cached += 1
        return Response(status=int(rec.get("status", 200)), headers={}, body=rec.get("body"))

    def _hit(self, path: str, usable: Callable[[Response], bool] = lambda h: True) -> Optional[Response]:
        """A usable cached answer for `path`, counted as a cache hit; None otherwise."""
        hit = self._cache_get(path)
        if hit is None or not usable(hit):
            return None
        with self._lock:
            self.cached += 1
        return hit

    def _cache_put(self, path: str, body: Any, status: int = 200, spent: bool = True) -> None:
        """`spent`: the answer cost a budget call (a REST one); a GraphQL answer did not."""
        rec = {"path": path, "who": self._who(), "at": self.now(), "status": status, "body": body, "spent": spent}
        text = json.dumps(rec)
        self._mem[self._who() + "\n" + path] = dict(rec, body=json.dumps(body))
        p = self._cache_path(path)
        if not p:
            return
        tmp = p + ".tmp%d" % threading.get_ident()
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, p)

    # --- calls ------------------------------------------------------------
    def rate_limit(self) -> Optional[dict]:
        """The core quota. GitHub does not charge it to the quota, but it is a
        call, so it counts against the budget (made before the budget is set, it
        is the first call the budget covers). None when it cannot be read."""
        with self._lock:
            self.spent += 1
        res = self.runner("rate_limit")
        if res.status != 200 or not isinstance(res.body, dict):
            return None
        core = (res.body.get("resources") or {}).get("core") or {}
        if not isinstance(core.get("remaining"), int):
            return None
        if isinstance(core.get("reset"), (int, float)):
            self.reset_at = float(core["reset"])
        return core

    def whoami(self) -> Optional[str]:
        """The signed-in login, read from GitHub (never from the cache, since
        the cache is keyed by it), and made part of every cache key. None when
        it cannot be read; the caller then runs without a cache."""
        if not self._reserve():
            return None
        log.debug("GET user (identity)")
        res = self.runner("user")
        login = (res.body or {}).get("login") if res.status == 200 and isinstance(res.body, dict) else None
        if not isinstance(login, str) or not login:
            return None
        self.identity = login
        return login

    def get(self, path: str) -> Optional[Response]:
        """A 200 response (from cache or GitHub), a non-200 response, or None
        when the budget refused the call or the rate limit stopped the run."""
        hit = self._hit(path)
        if hit is not None:
            return hit
        if not self._reserve():
            return None
        log.debug("GET %s", path)
        res = self.runner(path)
        if res.status in (403, 429) and self._rate_limited(res):
            if not self._wait_for_reset(res) or not self._reserve():
                return None  # the retry is a call too, and spends the budget like one
            res = self.runner(path)
        # A definite answer is cached; a rate limit is not one, and neither is a 403: it
        # depends on the login's scopes, which the person may widen before rerunning.
        if res.status in (200, 404):
            self._cache_put(path, res.body, res.status)
        if log.isEnabledFor(logging.DEBUG):  # the size costs a json.dumps of the whole answer
            log.debug("-> %s (%d bytes)", res.status, len(json.dumps(res.body)) if res.body is not None else 0)
        return res

    def avatar(self, url: str) -> Optional[str]:
        """The account's avatar as a data: URI, so the page stays self-contained.
        Only GitHub's avatar host is fetched; the call spends the budget like
        any other and the answer is cached. None when it cannot be read."""
        if not isinstance(url, str) or not url.startswith(AVATAR_HOST):
            return None
        url += ("&" if "?" in url else "?") + "s=160"
        key = "avatar:" + url
        hit = self._hit(key)
        if hit is not None:
            return hit.body if isinstance(hit.body, str) else None
        if not self._reserve():
            return None
        log.debug("AVATAR %s", url)
        uri = image_data_uri(self.fetch(url))
        if uri:
            self._cache_put(key, uri)
        return uri

    def search(self, q: str) -> Optional[Response]:
        """GET /search/issues for `q`, one result. Search has its own limit (30
        a minute) and a stricter secondary one, so calls are spaced SEARCH_GAP_S
        apart and a 403/429 waits SEARCH_RETRY_S and retries, up to twice.
        Every call, retries included, spends the budget like any other."""
        path = _search_path(q)
        hit = self._hit(path)
        if hit is not None:
            return hit
        for attempt in range(3):
            gap = SEARCH_GAP_S - (self.now() - self._last_search)
            if self._last_search and gap > 0:
                self.sleep(gap)
            if not self._reserve():
                return None
            log.debug("SEARCH %s", q)
            res = self.runner(path)
            self._last_search = self.now()
            if res.status not in (403, 429) or attempt == 2:
                break
            h = res.get("headers") or {}
            ra = h.get("retry-after", "")
            wait = min(float(ra), MAX_RATE_WAIT_S) if ra.isdigit() else SEARCH_RETRY_S
            self.progress(f"GitHub search asked to slow down; waiting {int(wait)}s")
            self.sleep(wait)
        if res.status == 200:
            self._cache_put(path, res.body, res.status)
        return res

    def search_counts(self, qs: list, rest: bool = True) -> dict:
        """{q: Response} for /search/issues `total_count`s. Asked of GraphQL first,
        GQL_SEARCHES aliased `search { issueCount }` fields per request (GraphQL
        points, no budget call); whatever GraphQL does not answer (an error, a
        missing field, no GraphQL) goes to `search` one query at a time, unless `rest` is False:
        then it is left out of the answer. Answers are cached under the REST search path, so
        either route reuses the other's."""
        out = {}
        todo = []
        for q in dict.fromkeys(qs):
            hit = self._hit(_search_path(q))
            if hit is not None:
                out[q] = hit
            else:
                todo.append(q)
        if self.gql_available():
            for i in range(0, len(todo), GQL_SEARCHES):
                part = todo[i:i + GQL_SEARCHES]
                vars_ = {f"q{k}": q for k, q in enumerate(part)}
                decl = [f"$q{k}: String!" for k in range(len(part))]
                fields = [f"s{k}: search(query: $q{k}, type: ISSUE, first: 1) {{ issueCount }}"
                          for k in range(len(part))]
                # GraphQL search answers 0 for a repo the login cannot see, where REST
                # search refuses (422): look every scope up too, so one it cannot see
                # errors (NOT_FOUND) and the batch goes to REST, which says so
                for j, (kind, name) in enumerate(_scopes(part)):
                    if kind == "repo":
                        vars_[f"o{j}"], vars_[f"n{j}"] = name.split("/", 1)
                        decl += [f"$o{j}: String!", f"$n{j}: String!"]
                        fields.append(f"c{j}: repository(owner: $o{j}, name: $n{j}) {{ id }}")
                    else:
                        vars_[f"l{j}"] = name
                        decl.append(f"$l{j}: String!")
                        fields.append(f"c{j}: {'organization' if kind == 'org' else 'user'}(login: $l{j}) {{ id }}")
                log.debug("GRAPHQL %d searches", len(part))
                fields.append("rateLimit { cost remaining }")  # its points, counted with the rest
                res = self.gql(f"query({', '.join(decl)}) {{ {' '.join(fields)} }}", vars_)
                data = res.body.get("data") if res is not None else None
                if not isinstance(data, dict) or res.body.get("errors"):
                    self.progress("GitHub GraphQL search failed; counting with REST search" if rest
                                  else "GitHub GraphQL search failed; leaving those counts out")
                    break
                for k, q in enumerate(part):
                    got = data.get(f"s{k}")
                    if isinstance(got, dict) and isinstance(got.get("issueCount"), int):
                        body = {"total_count": got["issueCount"], "incomplete_results": False}
                        self._cache_put(_search_path(q), body, spent=False)
                        out[q] = Response(status=200, headers={}, body=body)
        for q in todo:
            if q not in out and rest:
                out[q] = self.search(q)
        return out

    def _rate_limited(self, res: Response) -> bool:
        h = res.get("headers") or {}
        if h.get("x-ratelimit-remaining") == "0" or "retry-after" in h:
            return True
        msg = json.dumps(res.body or "").lower()
        return "rate limit" in msg

    def _wait_for_reset(self, res: Response) -> bool:
        h = res.get("headers") or {}
        wait: Optional[float] = None
        if h.get("retry-after", "").isdigit():
            wait = float(h["retry-after"])
        elif h.get("x-ratelimit-reset", "").isdigit():
            wait = float(h["x-ratelimit-reset"]) - self.now() + 1
        if wait is None or wait > MAX_RATE_WAIT_S:
            with self._lock:
                self.stopped = RATE_LIMITED
                if wait is not None:
                    self.reset_at = self.now() + wait
            return False
        self.progress(f"GitHub rate limit reached; waiting {int(max(wait, 0))}s for it to reset")
        self.sleep(max(wait, 0))
        return True


def allocation(core: Optional[dict], cap: int = DEFAULT_CAP) -> int:
    """min(cap, half the remaining quota); `cap` when the quota cannot be read."""
    from wrapped_vendor_budget import rest_allocation
    if core is None:
        return cap
    return min(cap, rest_allocation(int(core["remaining"]), accepted=False))
