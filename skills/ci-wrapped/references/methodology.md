# CI Wrapped methodology

## Window

`--year YYYY` (default: the current year, up to now) or `--last-12-months` (the 365 days up to
now). All times UTC.

## One repo

A card is for one repo: `owner/name` (or `--repos owner/name`) reads that repo alone. More than
one repo named is a usage error (exit 2). Given an owner (org or user) and no repo, the script
lists the owner's non-archived repos pushed to in the 60 days before the window or later; with
one, it counts that repo exactly as `owner/name` would. With more, it ranks them, reads nothing
else, and asks (exit 3) which repo the card should cover:

- Rank: each repo's runs in the window's last 30 days, from one run-listing `total_count` read.
  A read at the 2,500 cap is narrowed to the day, then the hour, ending at the newest run that
  read listed, and the finest read under the cap is scaled to 30 days (`~`, never below 2,500);
  an hour still at the cap is scaled the same way and is still only an estimate (`~`): the reads
  prove 2,500 runs, and a burst would overstate the rate. Three calls a repo at most, for the
  100 most recently pushed repos; ties go by name. Reads are cached like every other read. When
  the budget runs out before every one of those repos is read, nothing is named the busiest: the
  run stops with exit 4 and the reset time. A repo GitHub would not count is left out and named.
- The script prints the five busiest with their 30-day runs and one `ASK:` line naming, in
  backticks, `--repos <busiest>` first (the default), then `--repos` for the next four.

## Counts (the card)

- The run listing's `total_count` for `created=<window>` with `per_page=1`: the
  total, then failed (`status=failure`), scheduled (`event=schedule`), pull request
  (`event=pull_request`), Dependabot (`actor=dependabot[bot]`), succeeded, cancelled, Renovate.
- GitHub caps `total_count` at 2,500 under `created=`. A reading below the cap is exact; a reading
  at the cap is a floor of 2,500. A capped range is split at its midpoint into two non-overlapping
  ranges and each is read again, breadth-first, while the budget lasts.
- A repo's total is read once. When capped, two snapshots (below) at the window's start and end
  give the year's rise in run numbers; a repo averaging half the cap a month or
  more (about 15,000 runs a year) has its months read by run-number counters: a snapshot at
  every UTC month boundary (the same calendar months every monthly count uses), each the
  newest 100 runs created before that midnight, keeping
  each workflow's newest `run_number`. A month's runs are the sum over workflows seen at both
  ends of the rise in their number. A workflow a boundary's page missed is looked up there
  (`/actions/workflows/<id>/runs`, newest run before that midnight, one call), the busiest
  workflow first, 26 look-ups a repo at most; one with no run before a boundary takes its runs
  listed in that month (split under the cap, 6 reads at most), so a run GitHub no longer lists
  is never counted. A gap still left is interpolated by time between the boundaries that saw the
  workflow. A month the counters put under 1.6x the cap is read exactly (the month, then its two
  halves) and taken when exact, the counter kept beside it (`proxy`). Months here are local
  months in `--tz`. No seed enters: two runs read the same months. The snapshots are shared with
  the busiest day's run-number search. Cost: 13 snapshots, up to 26 look-ups, a read per small
  month. A re-run adds no run number, a deleted workflow's runs are missed, so every such month
  is an estimate (`~`). Otherwise (or when a snapshot cannot be read) the months are counted one
  by one, newest first. A capped
  month is read as two halves (exact when both are under the cap); a month still capped is
  estimated from up to 12 windows evenly spaced across it from one random phase (the spacing is
  not a whole number of days, so the windows walk through every hour of the day). Each window is
  read whole, quartered while it is capped (down to a minute); its width carries to the next,
  narrowed after a capped read and doubled after one under 35% of the cap. The month is the mean
  of the windows' rates (each stands for an equal slice of the month, whatever its width) times
  its length, never below 2,500, the runs already counted, or what its two halves proved. The
  windows per month come from a fixed allotment, set before any month is read: the card's share
  less the whole-window read. Each month gets what is left of the allotment for each month still
  to read, between 4 and 12, counted by the repo's own reads (never by the calls cache hits or
  earlier phases spent), so the same repo read twice gets the same windows and the same
  estimate. Scored against exact counts on five public repos (December
  2026, 12 windows): a month's median error 6% (90th percentile 22%); a year's total within 7% in
  11 of 12 trials. An estimate prints with `~`, rounded to
  two significant figures, and any sum with an estimate in it is an estimate. A repo whose total
  is not exact takes the sum of its months as its total once every month has a reading (the month
  strip can fill months the budget-cut month reads left), unless the total read already proved
  more. When the budget runs
  out first, the repo's total is a floor of what was counted: an estimated month adds only the
  2,500 it was capped at, so the floor is never above the true count.
- GitHub lists no run created before a horizon (in December 2026, about March 10, 2026). A month
  before the first month with a listed run, when PRs were merged in it, is not listed: it is
  excluded, drawn as an outlined chip, and the card says "GitHub lists runs from <month>". Only
  when that first month starts more than 240 days before the run: a later one is a late CI
  start, and the months before it are quiet (zero), not unlisted. A first month with under 1% of
  the next month's runs holds stragglers GitHub kept past the horizon (home-assistant/core: 4 runs
  listed in February, 8,999 in March), so the listing starts at the next month.
- A node's floor is the larger of its own reading's floor and the sum of its children's floors;
  an unread child counts 0. A node is exact when its own reading is under the cap, or when both
  children are exact.
- Display: exact figures under 1,000 print exactly; anything else at or above 1,000 is rounded
  down to two significant figures with `+`; floors under 1,000 print as `N+`. Zero and unread
  figures are not drawn.
- The card shows counts, never a success rate: a ratio of two rounded or floor figures is not
  known to a decimal.
- The card: "CI Wrapped" at the top left, "Powered by" and the StarSling logo at the bottom right, the repo owner's avatar and the repo's `owner/name`, a pill
  with the merged PRs (below), then numbered panels. With merged PRs: the year's
  merged PRs (the hero, exact, with the month average under it and a bar per month) and the
  year's ~CI minutes beside it at the same size (the month average under it; shown at 80%
  coverage or more over a run count that is not a floor, else CI runs per PR takes that half),
  then CI runs per PR, ~PR wait on CI (only when the wait estimate below has a value), the top
  workflow, agent against human PRs, the busiest day and the busiest month (below) and CI runs in
  the window. A
  panel whose figure is missing gives its place to the next; the panel beside the hero is always a CI figure, so the PR
  count never stands alone. Two rows of panels at most: one that does not fit is dropped. Each
  number is sized to fit its panel on one line, never cut or ellipsized (a hidden `+` would hide a
  floor). Without merged PRs, the hero is the window's CI runs and the panels are the busiest day,
  the busiest month, top workflow, failed, cancelled and scheduled runs. Every figure, on the card,
  the story and the report, has its metric's name set large right under it ("CI RUNS", "RUNS ON
  BUSIEST DAY"), one style throughout.
- Agent against human PRs: the agent PRs (a floor in practice: an agent with no marker counts as a person,
  and a branch named `codex/` by hand is the rare miss the other way)
  against the rest of the merged PRs, which is therefore a ceiling, written `≤`. With a merged count
  that is not exact, the share alone.
- The habit line: one fact, the first of these whose share of the runs clears its bar by the
  most: cancelled runs (4%), failed runs (6%), scheduled runs (5%), bot-started runs (5%). Counted
  figures only (a floor keeps its `+`); a fact already on a panel is skipped; with none, no line.
- Power level: fixed bands on the window's merged PRs (a floor count gives a floor band), nine
  of them, each 1.7 to 3 times the last, every one a compliment:

  | Merged PRs in the window | Power level |
  |---|---|
  | under 50 | Launchpad |
  | 50 | Liftoff |
  | 150 | Orbit |
  | 400 | Supersonic |
  | 1,000 | Hyperdrive |
  | 2,500 | Warp Speed |
  | 6,000 | Lightspeed |
  | 12,000 | Hyperspace |
  | 20,000 | Singularity |

  The cut points were set on the first real pages: one public repo merged 430 in 2026
  (Supersonic), a three-repo team 1,491 (Hyperdrive), which leaves room above for large orgs and
  monorepos. A band is a step on the count, not a rank: the card never shows it, or anything
  else, as "Top X%". No band is raised for agent PRs. Without merged PRs the row shows the CI type.
- The card is titled `owner/name`; the pill beside it gives the merged PRs (and the agent
  share). The panels carry the PR and agent counts. It is the place a published rank could go later, and
  never shows one now.
- The bottom chip grid is CI runs per month, 20 cells a month lit in proportion to the busiest
  month (any run lights at least one) and brighter the busier the month: a floor month's cells are
  dimmed, the month in progress is
  drawn hollow and named "so far". It is per month because that is the finest grain every run is
  counted at; the start times the sampler lists are one page of each month, too few to draw days.
  The hero's bars and the dots are each scaled to their own busiest month, and the card says so.
- The avatar: one request for the repo owner's `avatar_url` (from the repo read) at `&s=160`, only from `avatars.githubusercontent.com`, spending one
  call of the budget; a PNG, JPEG or GIF (told by its bytes) is stored in the ledger as a `data:`
  URI, so the page still loads nothing from outside. Anything else, or `--anonymous`, draws the
  initial instead.
- Look: square corners throughout; StarSling's Munsell blue as light on a Prussian-blue ground
  (a radial glow, a faint dot grid, 1px hairline panels, mono eyebrow labels). The bright theme is
  the same system on a light ground.
- Export: "Copy as image" waits for the fonts, switches every animation off, and draws the card,
  in the theme on screen, at 720x960 on a dark 1440x1080 backdrop with a hairline through it, the
  site bottom left and the handle bottom right.
  The prefilled post: "My CI Wrapped 2026: N PRs merged, CI ran [at least|about] K times per PR,
  <Power level>. starsling.dev/ci-wrapped", "at least" when the run count is a floor, "about"
  when runs per PR is an estimate.
- The month strip is drawn only when the repo has a count for every month. A month at
  the 2,500 cap is split and read again the same way the total is, while the budget lasts; when a
  repo's total is exact and only one month is still capped, that month is the total less the
  others. So the dots and the total come from the same kind of read. A month
  the window covers only in part (the current month, for this year) is drawn hollow and labelled
  "so far".
- The busiest workflow, in 15 calls at most. On a repo whose months are read from run numbers
  (above), the workflows the samples saw are ranked by their rise in run number over the window,
  summed month by month as the months are (no call, no seed). The leader is counted the same way
  as the card (`/actions/workflows/<id>/runs?created=<window>`, split when capped) when that can
  finish in the 15 calls; else its rise is named as an estimate (`~`). On any other repo the
  sampled month listings (`per_page=100`) are tallied by `workflow_id`, scaled to the repo's run
  count; the tally only ranks candidates (a month's newest page can over-represent whatever ran
  last): the leading three are each counted the same way while the 15 calls last, and the largest
  count is named. A workflow that is on none of the sampled pages is not a candidate.
- The busiest workflow tile, named in quotes, only if it holds at least 5% of the runs (left off
  with `--anonymous`, since a workflow name can identify the account).
- Busiest month: the month strip's month with the most runs. With the top two months exact, the
  larger (a tie names none). When either is estimated (a month past the count cap) or a floor,
  only when the leader has at least 15% more runs than the next; a near tie names no month.
- Night and weekend shares (for The Night Shift and Weekend Warrior): a repo read at spread points
  (its counting windows and the sampler's stretches, below) scores each weekday and hour by the
  mean rate seen there (runs per second; a bin no point landed in takes the overall mean), once it
  has 24 such points; otherwise the start times on the pages the sampler reads, each month's
  weighted by its run count. In the timezone of the machine
  that ran the skill (its named zone, from `$TZ`, `/etc/localtime` or `/etc/timezone`; UTC, with a
  printed note, when none names one) or `--tz`. Used only from 200 start times or more. Where
  the busiest-weekday read counted days exactly (Moments from the year), Weekend Warrior takes
  the weekend share from those days instead, the share the page prints: start times on listing
  pages come in bursts, and one 1,020-run Sunday read 45% weekend against 10% counted.
- Your CI type, the strongest of: PR Machine (pull-request runs at least 50% of all runs), Robot
  Colleague (bot-started, 20%), Clockwork (scheduled, 20%), The Canceller (cancelled, 10%), Fail
  Fast (failed, 15%), The Night Shift (start times 00:00-05:59 local, 25%) and Weekend Warrior
  (Saturday and Sunday, 30%), each by how far its share clears its bar. Shares of counts use the
  counted floors. With none, Always On (10,000 runs or more) or Steady Shipper. The bars were set
  on the first real pages and are meant to be tuned as more come in.
- Succeeded, pull-request and bot-started counts are in the report. Under the card, a "Post it on
  X" link carries the prefilled text; the image is attached with "Copy as image".

## Moments from the year (the story and the report)

Story screens, one per figure, and the report's "Moments from the year". The story runs: the
intro, merged PRs, the year's CI compute (its CI minutes and jobs on the same screen), CI runs per
PR, PR wait, CI runs, the busiest day, the biggest PR, then the card. The card shows only the
busiest day, when its panel fits. Exact counts are printed whole; every estimate says "about".

- Busiest day: the runs created in one local day, midnight to midnight in the timezone above
  (`--tz`, else the machine's named zone, else UTC; a daylight-saving day is 23 or 25 hours),
  counted exactly with `/actions/runs?created=<start>..<end>` (`total_count`, both ends inclusive,
  so a split's halves are `[start, mid]` and `[mid+1s, end]`). A window past GitHub's 2,500 cap is
  split under it and summed. No sampled run picks the day, so a fixed account names the same day
  on every seed. Every local week of the window is counted first (one call each). When every week
  is under the cap, the largest exact interval is split at a day boundary (one call: the other
  half is the parent less the counted one) until the largest is one day, which no other can beat:
  the page says "Busiest day". When a week is past the cap, the days are ranked by workflow run
  numbers: one 100-row listing of the three hours before local midnight at 49 points of the year
  gives each workflow's `run_number` there, and the rise between two points is the runs between
  them. Blocks with more than their share are narrowed to single days (up to 68 calls in all),
  and the top days are counted exactly (about 12 calls). When every ranked day is counted and
  calls are left, the ranking is widened (more blocks narrowed, more single days) and the new
  days are counted, up to three times; the budget is unchanged, so only calls the run would
  otherwise leave unspent go there. The ranking is never printed; a day is
  printed only when its exact count finished, and the page says "Biggest day we found". The
  ranking misses a day whose runs the run numbers do not show (a workflow that started or was
  renamed inside the stretch); on a synthetic year it missed 5 days in 365 with every run visible
  and 157 with a quarter of a spike's runs invisible to it. Cost: at least about 70 calls on a repo under the cap and 80 on one past it, and every call the run has left.
- Calls held back: when the samples start, 45% of what is left, at most 135 calls, is held back
  from their listings and jobs reads, shared 15 / 70 / 50 between the top workflow's leading
  count, the week (below) and the busiest day, so the run stays inside the budget on the GraphQL
  and REST-only paths alike. On the GraphQL path, and on the REST-only path for a repo whose days
  are ranked by run numbers, the busiest day holds its whole plan instead (about 70 or 80 calls,
  40% of the budget at most), from the budget and the month counts only, so a rerun from the
  cache holds the same. The month strip, a card figure, may still spend them. The busiest day
  is the run's last phase and takes every call left, counted in reads (a cached answer counts
  as the call it first cost, so a rerun from the cache reads the same days): a small repo
  spends them proving its day, a big one counting more of its ranked days.
- Busiest weekday, night share and weekend share (the week): from days counted exactly, never
  from listed start times (those come in bursts, and two runs of one repo named different
  weekdays and hours). Each weekday's days in the window are cut into four stretches and one day
  is drawn at random from each (a fixed seed), so every weekday gets four days spread across the
  year: about 28 days, counted a round (one day of each weekday) at a time. Each day is counted in
  three local windows, midnight to 6am, 6am to 10pm and 10pm to midnight, each split under the
  2,500 cap as the busiest day's are; a round the calls run out in is dropped whole. The busiest
  weekday is the one with the most runs a day on average (ties to the earlier); the weekend share
  is Saturday's and Sunday's averages over the week's; the night share is the runs from 10pm to
  6am over all runs on the days counted. A busy repo (below) shows the weekend share only, so
  its days are read whole: one local window a day, sized to its month's average day at 80% of
  the cap, about a third of the calls (28 days cost about 28 calls at 440 runs a day, and about
  55 for 21 days at 1.6M runs a year). Up to 70 REST calls; under two days of every weekday, none of the three is shown.
  Estimates. There is no busiest hour. (The Night Shift CI type keeps its own 00:00-05:59 bar,
  from start times.)
- What starts runs: the listed runs' `event`, grouped and named in plain words: pull requests
  (`pull_request`, `pull_request_target`), pushes, comments on PRs and issues (`issue_comment`),
  PR reviews (`pull_request_review`, `pull_request_review_comment`), a schedule, someone pressing
  Run (`workflow_dispatch`), other workflows finishing (`workflow_run`), the merge queue
  (`merge_group`) and GitHub itself (`dynamic`: Dependabot, Copilot and the like); any other event
  is "everything else", always listed last and never the headline. Each month's listed runs
  weighted by that month's run count; from 30 listed runs. A run is
  bot-started when its `actor` has type `Bot` or a login ending in
  `[bot]`; the commonest bots are named, people never.
- A workflow's name: the name most of its listed runs carry, when at least two do and they are
  half its runs or more; else its file's name (`pr-check` for `.github/workflows/pr-check.yml`). A
  workflow with `run-name:` gives each run its own title (a PR's number, a branch), and a title
  never names a workflow.
- Busy accounts: when the sampled runs (with their jobs read) are under 2% of the year's runs
  (`BUSY_SAMPLE_SHARE`), the busiest weekday, the night share and the Night Shift type, the
  longest job, the slowest and fastest workflow and the named bots are left off the card, story
  and report. On five public accounts read twice with different seeds, the four busy ones
  (300k to 1.6M runs, 1,000 sampled: 0.1% to 0.3%) named a different busiest weekday on all three
  that had one, a different longest job and a different slowest or fastest workflow on all four,
  different top bots on one, and night shares up to 8 points apart. The
  fifth (7,800 runs, 13% sampled) keeps them all. The figures they come from cost no calls of their
  own: the samples and the week are read for the runner minutes and the weekend share.
- Longest job: the sampled job with the most minutes (as counted for runner minutes, so a job that
  waited for a runner or ran past GitHub's limit is cut as above), with its workflow. With
  `--anonymous`, its length only.
- Fastest and slowest workflow: the median wall time of a workflow's sampled runs (`run_started_at`,
  else `created_at`, to `updated_at`, up to a day), for workflows with 10 or more sampled runs whose
  jobs ran (a run whose jobs were all skipped, or that took no time, is never counted). Needs two
  such workflows.
- PR open to merge and the biggest PR: GraphQL search for merged PRs (`is:pr is:merged`, the same
  scope as the PR counts, `merged:<month>`), up to 100 per month (the most recently updated), two
  months per request and up to 12 requests, so a year costs 6 GraphQL requests per scope (oldest
  month first). A request that fails without a refusal (GitHub's search over 100 PRs' sizes can
  time out) leaves its months unread and the next is asked; two failures in a row end the reads,
  and GraphQL stays on for the jobs reads. When months go unread, the page says how many were read
  and names the others. No login is needed; with one, answers are cached like REST ones, so a
  rerun asks nothing. The
  median of `mergedAt` less `createdAt` over the PRs read (from 10 of them); the biggest is the
  one with the most lines added plus deleted, shown by repo and number and its size, never its
  author. Its title (control characters dropped, whitespace collapsed, cut at 90 characters with
  "…") appears on the story's biggest-PR screen only: never on the card, and not with
  `--anonymous`. A private repo's biggest PR shows its size only: neither its number nor its title. The ledger keeps that one title, no other. Without GraphQL (no client, an error, or a refusal such as sandboxed sessions
  get) both are left off: no REST fallback, and GraphQL is not asked again in that run.
- CI as the last thing left before a merge: GraphQL search for the window's merged PRs, most
  recently updated first (search cannot sort by merge time), 50 at most (five requests of 10, six
  at most with retries), each with its last 20 approving reviews and the finish times of the completed check runs on its head commit.
  A review or a check run after the merge is dropped. A head commit with more than 100 check
  suites or 100 finished runs in one suite has no finish time: the last run may be on a page
  not read, so that PR is not counted. Of the PRs with both an approval and a
  check run before the merge, CI was the last thing left when the latest check run finished after
  the latest approval; the share is those PRs over that count, and the wait is the median minutes
  from that approval to that finish. The ledger keeps only the three times per PR. Under 10 such
  PRs, or without GraphQL, the figure is left off. A PR merged without an approval is not counted:
  there is no approval to wait on.

## Merged and opened PRs (the card)

- Per month, `is:pr is:merged merged:<month>` (merged) and `is:pr created:<month>` (opened),
  scoped by `repo:owner/name`. Search's
  `total_count` is exact; a response marked `incomplete_results` is a floor. A failed month keeps
  PRs off the card; a failed opened month leaves only the opened figure off.
- The same two searches over `org:<owner>` (or `user:<owner>` for a personal account), month by
  month, count every repo of the owner the login can see: the card's PR tile shows them under the
  owner's name as the card's title (alone in the header: every other tile names the repo in
  its corner), the story's PR screen shows them tagged `@owner ORG` (every other screen is tagged `owner/name REPO`), and the report's month table
  adds them as two columns. They go out by GraphQL only (no budget call); a month GraphQL does
  not answer leaves the owner's figures out, and the tile, title and screen are the repo's. CI
  runs per PR, PR wait on CI, the agent share and the power level always count the repo.
- Every PR count (24 month searches and the 10 agent searches) goes out as one GraphQL
  request, up to 40 aliased `search(type: ISSUE) { issueCount }` fields each. A GraphQL request
  spends no budget call: GraphQL has its own hourly allowance, counted in points, apart from the
  REST quota the budget counts, and its search limit is its own, apart from REST search's 30 a
  minute. When GraphQL
  answers with an error or leaves a field out, those queries go to `GET /search/issues`, one call
  each, spaced 3 s apart; a secondary rate limit waits for its `retry-after` (else 60 s) and
  retries. 31 calls of the budget are reserved for search, enough for the REST route.
  GraphQL search answers 0 for a repo the login cannot see, where REST refuses it, so the request
  also looks up the repo it searches; one it cannot see errors, and
  the batch goes to REST, which marks it unsearchable. GraphQL carries no `incomplete_results`;
  its counts are taken as exact. The avatar, read after search, spends one
  more.
- The month average divides the year's merged PRs by the months elapsed, a month in progress
  counted by its share of days.
- Agent PRs: ten disjoint searches, one per signal: authored by `app/copilot-swe-agent`,
  `app/devin-ai-integration`, `app/cursor`, `app/claude`, `app/google-labs-jules`,
  `app/codegen-sh`; on a branch starting `codex/`, `cursor/` or `copilot/` with those authors
  excluded; and the body phrase "Generated with Claude Code" with those authors and branches
  excluded. Disjoint, so each PR counts once. The branch prefixes are how Codex, and Cursor and
  Copilot working under a person's account, name their branches (the signal PR Arena counts
  them by); a branch named that way by hand also counts. Agents that leave no marker are
  counted as people. The phrase is the words of the footer Claude Code writes ("Generated with [Claude
  Code](https://claude.com/claude-code)", earlier with a claude.ai/code link). GitHub search
  cannot anchor a phrase to that footer: it drops the emoji and the link, and a phrase that adds
  any part of the link matches none of the PRs carrying the footer. So a human PR whose body
  quotes the words in prose (say, one removing them from a template) also counts. Such PRs are
  rare beside the PRs carrying the footer, and the figure is labelled as signals.
- CI runs per PR: pull_request-event runs divided by merged PRs, one decimal under 10; a floor is
  rounded down and marked `+`. When the total was estimated, or GitHub lists runs only from a
  later month, it is an estimate (`~`): the month counts, each times the share of that
  month's sampled runs a pull request started (the share over those months when a month
  has no sampled run), over the PRs merged in the same months (the full months after the
  first listed one).
- PR wait on CI: the sampled pull-request runs on one commit that overlap or start within an hour
  of each other are one push; the median (p50) push wait (the middle two averaged) times pushes
  per PR. Pushes per PR is CI runs per PR over runs per push; both count `pull_request` runs only
  (a `pull_request_target` run runs on the base branch, never on a pushed commit). The story's and the report's wait text gives the
  p50 and the p90 push wait (the nearest-rank 90th percentile) and the pushes per PR. It is an
  estimate, not a measured median over PRs.
- StarSling's share and the year's CI minutes beside sling: the share of runner time on StarSling
  runners is the sampled split (StarSling-runner minutes over every sampled minute), or sling's
  minutes over sling's own total when jobs and minutes are sling's. With sling's exact
  StarSling-runner minutes and the sampled estimate of every minute, the year's CI minutes are at
  least sling's minutes over that share, so no surface shows StarSling above all CI; sling's count
  is written out whole, as exact figures are. When that raises the minutes above the sampled
  estimate, the jobs are raised by the same factor, at the sampled minutes per job.
- CI jobs: every sampled job that ran, weighted as the minutes are. A job a cancelled run lists
  at 0 seconds never ran and is not counted.
- Runner minutes a month: every sampled job (free ones included) weighted as the
  dollar estimate weights it (the samples scaled once to the counted runs), divided by
  months elapsed. Shown only at
  80% coverage or more, rounded to two significant figures and marked `~`.

## Samples (the report)

- A job's minutes are its `completed_at` less its `started_at`, at most 6 hours on a GitHub-hosted
  label (`ubuntu-`, `windows-`, `macos-`) and 5 days on any other, the limits at which GitHub cancels
  a job: timestamps further apart are GitHub's bookkeeping, not runtime.
- A job whose record names no runner (`runner_id` and `runner_name` empty) never ran and counts no
  minutes: GitHub cancels a job no runner picks up after a day, and its timestamps span that wait.
- Up to 1,000 runs when GitHub answers GraphQL, 250 when it does not (below). The picks are
  spread evenly across the window's months; one listing call per sampled month (`per_page=100`)
  gives the month's run count, skipped for a month the card counts already put above 100 runs
  (that count stands in) and for one they counted at exactly 0 (nothing to list). When the month
  has more than 100 runs, four stretches (eight with GraphQL, when the listings fit the budget
  that way) evenly spaced across the month from one random phase are
  listed too: at each point, the newest page of runs created before it. Each stretch's rate (its
  runs over the seconds they span, at least a minute) is kept for the night and weekend shares. The
  listed runs give each workflow's share of the repo's runs (each month's listed workflows
  scaled by that month's run count; a workflow is its file, by id, since two files can share a
  name). The jobs reads go to workflows, not months: first two for
  each workflow with at least 1% of the runs (busiest first), then the rest by each workflow's
  share of the minutes (its share of the runs times the mean minutes of its first reads), so a
  rare workflow that runs for hours is timed often, or its share of the runs where that is larger,
  so a busy workflow whose first reads were cancelled runs (0 minutes) is still read. After those first reads, the (up to three)
  workflows holding at least 10% of the minutes are counted over the window from their own run
  listing (`actions/workflows/{id}/runs`, split like the card's counts, at most 7 reads each,
  only when its share puts it under 7,500 runs, and paid from at most a quarter of the
  remaining jobs reads); an exact count replaces the workflow's share
  read off the listed pages, which swings a few points between samples. Within a workflow the runs read take turns
  across the months, each month shuffled (fixed seed). When the budget runs short the first
  page is used.
- Each picked run's jobs, all attempts (`filter=all`), every page (up to 1,000 jobs). A run whose
  jobs cannot all be read is not a sample. Skipped jobs and jobs with no start or end time are
  left out.
- How the jobs are read. With GraphQL: every listed run names its check suite
  (`check_suite_node_id`), and a suite holds the run's jobs as check runs (name, status,
  conclusion, start and end). One `nodes(ids:)` request reads 100 suites' check runs, all
  attempts (`checkType: ALL`), 100 a suite, later pages by cursor; each request costs about one
  point of GraphQL's hourly allowance and no budget call. A suite whose later page cannot be read is read
  through REST, and GraphQL is not asked again that run. Before any GraphQL read the run asks
  GraphQL its points (`rateLimit`), and the reads stop when fewer than 200 are left. A check run
  that ended a second before it started (as skipped jobs do) counts 0 seconds, never less.
- Runner labels with GraphQL. A check run does not say which runner it ran on, and the 6-hour
  limit and every price depend on that. So one run per workflow (a re-run when one was picked)
  is read through REST as well, and each job read through GraphQL takes the labels a job of the
  same name had in that REST read; a name the REST read did not have takes the labels most of
  that workflow's jobs ran on. This assumes a workflow's job of a given name runs on the same
  runner every time, which holds unless `runs-on` is computed per run (from an input, say); a
  matrix job carries its matrix values in its name, so each leg keeps its own labels.
  The month listings stop short of the calls these label reads need. A workflow whose label read
  could not be made has its runs read through REST, or not sampled when the budget is gone; a
  run never takes another workflow's labels.
- The REST read of each workflow's run doubles as a check: the same run is read through GraphQL
  too, and if the two job counts differ (a suite that lacks a re-run's earlier attempts, say)
  GraphQL is turned off for the rest of the run and the jobs are read through REST.
- Without GraphQL: one REST call per run (more past 100 jobs). That is the path when GitHub
  refuses GraphQL (a 403, as in Claude Code cloud sessions), a GraphQL request fails, or its
  points run low; the first refusal or failure turns GraphQL off for the rest of the run, so it
  is asked once at most. A suite GraphQL cannot read whole (a later page fails) is read through
  REST while the budget lasts. The page's method list says which way the jobs were read, and the
  ledger records it (`jobs_read`).
- Each sample stands for its workflow's runs in its month: that month's count times the
  workflow's share of the month's listed runs, shared by the workflow's samples from that month.
  A workflow counted exactly stands for its count, and the other sampled workflows share the rest
  of the repo's runs by their listed shares (when every sampled workflow was counted, they keep
  their counted proportions, scaled to the repo's runs) (a workflow's months with no sample spread over its sampled months, a listed workflow with no
  sample over the sampled workflows). A ledger with no
  workflow mix falls back to months: a month's samples share that month's run count, scaled so a
  repo's samples add up to its counted runs, or (repo runs / sampled runs) where a sampled month
  has no count. A repo with fewer than
  two sampled runs is listed as not measured.
- Coverage: the share of counted runs that fall in a repo and month the samples came from (the
  strata the sample can speak for). With every month counted and the unsampled months exact,
  that is the repo's runs less its unsampled months; otherwise the sampled months' own counts.
  Under 80%, the page shows the runner mix in minutes, with no dollar figures.
- Range: the samples are redrawn 200 times (with replacement within each repo's workflow, a
  workflow with one sample pooled with the repo's other single ones, each pick keeping the runs
  it stands for; fixed seed) and
  the saving recomputed each time; the page gives the 5th to 95th percentile of the share saved,
  of today's cost and of the StarSling cost (estimated dollars are written "about"). When that range
  spans zero, the page says the sample cannot tell whether StarSling costs less or more, and
  claims neither.
- When whole-minute rounding accounts for at least half of the GitHub-hosted gap (billed minutes
  over runtime, priced), the page says so.

## Prices

- GitHub-hosted: `references/runner-rates.json`, GitHub's published per-minute prices from its
  Actions runner pricing page. Each job is rounded up to the whole minute. Standard runners in public
  repos bill $0 and are left out of the comparison; larger runners bill everywhere.
- Blacksmith: `references/vendor-rates.json`, from the pricing page's per-size data. Each job is
  rounded up to the whole minute. A size it does not list, or a job dated outside every price
  period, is left unpriced.
- StarSling: `references/starsling-rates.json`, per second at the same OS, architecture and vCPU.
  No speedup is assumed.
- The page's method list names only the price sources the report used, as links, with the date
  each was read (UTC).
- Free allowances: Blacksmith's 3,000 minutes a month come off today's cost, and off the StarSling
  side for the jobs that stay on Blacksmith (a runner StarSling does not offer); likewise GitHub's
  included compute for the standard runners that stay on GitHub (macOS, Windows, Arm). GitHub's included
  compute is a dollar amount that depends on the owner's plan, so the smallest is assumed: GitHub
  Free's $12 a month (`included_compute` in `references/runner-rates.json`), credited against the
  cost of standard GitHub-hosted runners in private repos. Larger runners get no credit (on the
  Free plan they do not draw from it). Each month's allowance covers that month's share of the estimated cost or minutes (its share of the window's
  runs) and does not carry over; when a month's count is missing, the allowance is pooled over the window, the larger
  credit, and the page states the saving as "at least" (or a cost increase as "at most"). One-time credits and opt-in discounts are left out.
- A price whose `checkedAt` is older than 120 days fails the test suite.

## Cache

Successful and 404 answers are cached for a day, keyed by the signed-in login as well as the
request: what an answer holds depends on who asked (private repos), so one login's answers are
never served to another. The login is read from GitHub at the start of every run, never from the
cache; when it cannot be read the run caches nothing on disk. Within one run every such answer is
also kept in memory, disk cache or not, so a read made twice is paid once; a hit from memory
counts as a hit from disk would. A rerun within the day reuses the first run's window (a window that ends
"now" would otherwise change every count query).

## Budget

`min(500, half the remaining core quota)` (ci-speedup's `rest_allocation`, copied in
`scripts/wrapped_vendor_budget.py`); 500 when the quota cannot be read. Every REST call counts against it, the `/rate_limit` lookup (free on
GitHub's side) and the login lookup included, so the calls made never exceed the budget. GraphQL
requests (the PR counts, the PR stats and the sampled jobs) spend none of it: they come out of GraphQL's own
hourly allowance, and the usage line and ledger count them apart, in requests and points. The
card phase gets the allocation less 31 calls for search and 40% for samples;
whatever it does not spend rolls over.

A named repo never asks: when too little quota is left for its card counts, it stops with
exit 4 and the reset time.

On a rate limit the script waits up to 15 minutes for the reset; the retry after a wait spends a
call from the budget like any other. A longer wait stops the run. If that happens before the card
counts are read (or while reading the repo, or ranking the owner's repos), no page is written: the script
prints when the quota resets and exits 4, since a card from part of the counts would understate
the year. A stop after the card counts renders the page from what was read, and the usage line
says the rate limit stopped it.

Names are checked against GitHub's rules (an org or user: letters, digits and single hyphens; a
repo: letters, digits, `.`, `-`, `_`) before any call, and escaped in every request path. The
named repo must be readable; one that is not stops the run (exit 2), naming it.

## sling (optional)

Only when the run passes `--sling`, the `sling` CLI is installed and signed in, and StarSling's
GitHub App covers the organization, some figures come from StarSling's control plane. sling counts StarSling-runner
work only: a run counts when it had a job on a StarSling runner, and its minutes are the minutes
of those jobs. Read off a live organization (2026-12-15), one repo's November was 275 sling runs
against 784 on GitHub, another's 9 against 787, while a repo whose every run uses StarSling
runners matched (12 and 12). So sling supplies run counts only for repos whose runs all use
StarSling runners, and minutes on StarSling runners for every repo.

sling calls spend none of GitHub's quota and add no GitHub calls; they have their own cap (60 a
run), each with a 30-second timeout, eight at a time, and each is logged at DEBUG (arguments,
exit code, reply size; never the reply). The script never runs `sling login` and never installs
sling. `CI_WRAPPED_SOURCE=gh` or `--no-sling` turns the path off.

Whether sling is asked at all, in order: the opt-out; a repo a personal account owns never
(StarSling covers organizations only); `sling` on the PATH; `sling whoami --agent` returning an
`identity`; then a one-row `sling runs list --repo <repo> --limit 1 --agent` probe, whose
`run_url` must start with `https://github.com/<repo>/`. Exit 4 there means the app is not
installed on the organization (or the login is not a member). Any other answer keeps every
figure on GitHub, and the method list says why.

The reads, all `--agent` and all `--repo owner/name`, so the repo's rows never fall past the 100
rows `top` answers for a busy organization and its label rows are its own; one call a month
each (about 41 a year):

- `sling top --by repo --metric jobs -n 100 --month YYYY-MM --repo owner/name` for the month
  before the window and every month in it: the repo-month's runs, jobs and runner minutes. Rows
  name a repo by its bare name (or `owner/name`); rows for other repos are dropped, since sling
  ignores flags it does not know. A missing `jobs` or `runner_minutes` is unavailable, never 0.
  The repo's first month with rows may start mid-month (the app installed, or the repo added,
  then), so sling covers it from the month after; when the month before the window already
  has its rows, from the window's first month. Earlier months stay on GitHub.
- `sling usage --group-by repo --month YYYY-MM --repo owner/name`: the repo's StarSling-runner
  minutes.
- `sling usage --group-by label --month YYYY-MM --repo owner/name`: the runner labels sling
  reports (`starsling-*` only).

`--month` reads a whole calendar month. A month the window covers in part is read from GitHub,
except the window's last month when the window ends now (sling's month-to-date is then the
window's part of it).

**Coverage check.** It reads nothing from GitHub: it runs after the card counts, on what they
read. A repo counted month by month (over the 2,500 cap) is checked on its newest whole month
that GitHub counted or estimated; any other on its exact total for the window, against
sling's months summed (sling must cover every month of the window for that repo). GitHub's count
must be at least 50 runs and sling's above 0: below 50 the 5-run allowance is a tenth of the
count, and a repo that sometimes runs off StarSling can match by chance (a sling 0 against
GitHub's 4 once did). They agree within 5 runs or 2% of GitHub's count, whichever is larger (10%
when GitHub's count is an estimate): a run GitHub lists that never started a job (awaiting
approval, a startup failure) leaves nothing for StarSling to see, and a run at a month's edge can
land either side of it, while a repo with some runs off StarSling differs by far more. A repo
that agrees takes sling's exact count for each month sling covers that GitHub read but did not
count exactly, when that month's count fits GitHub's own reading too (at or above a floor, within
10% of an estimate and never under what the reads behind the estimate proved, kept in the ledger as
the month's `floor`), and its total is summed again from its months, never under what GitHub's
reads proved; months GitHub counted exactly keep GitHub's count, and a month GitHub did not read
stays unread. A repo whose window GitHub counted
exactly in one read takes sling's months only when they add up to that count; otherwise its months
are read from GitHub, so the month table adds up to the total, and sling stands for that repo's
jobs and minutes only.

**Per figure.** Each figure records its source in the ledger (`sling.figures`, the repo's
`sling.repos` verdict with its check, and `source` on the run counts it changed), with a reason
from a fixed list when sling was declined:

- Runs: as above.
- Runner minutes on StarSling runners: from `usage --group-by repo` whenever every month of the
  window answered. They decide whether the account already runs on StarSling (a tenth of the
  runner minutes), against sling's total minutes when those are sling's, else the sampled estimate.
  An account already on StarSling gets, in place of the cost section, the year's minutes on
  StarSling runners: exact from sling, else scaled from the sampled runs only on the coverage the
  card's minutes need and never over a run count that is a floor (no dollars).
- The card's and the story's CI minutes: exact (no `~`) wherever jobs and minutes are sling's.
- Jobs and runner minutes (the card's CI minutes): from sling, exact, only when the repo took its
  runs from sling for every month of the window, no month failed or skipped the per-month check
  above (a month GitHub counted exactly fits within 2%), every month carries both
  numbers, sling's two minute counts (`top --by repo` and `usage --group-by repo`) agree within
  5%, and sling's label rows name the runner label of all but 2% of the sampled jobs' seconds.
  Since sling reports `starsling-*` labels only, a repo with any job on another runner
  keeps jobs and minutes on the sampled path.
- CI runs per PR: with any runs from sling, estimated from the sampled pull-request share times
  the monthly runs, never GitHub's pull-request count over the merged PRs: that count covers only
  the months GitHub lists runs for, which sling's months can reach past.
- The busiest workflow, merged and opened PRs, the avatar, the failed, cancelled,
  scheduled, pull-request and bot shares, and the sampled jobs behind every dollar figure always
  come from GitHub.

A read that fails (a non-zero exit other than 6, a timeout, output that is not the documented
JSON) moves only the figures it feeds back to GitHub; "the sling call cap ran out" is given only
when a call was refused for the cap. Exit 6 (partial telemetry) is used as emitted and noted in
the method list.
