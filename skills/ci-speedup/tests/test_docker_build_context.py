"""OPT129: a Docker build sends `.git` or `node_modules` with its context."""

from datetime import datetime, timedelta
import json
import shutil

import pytest
import yaml

import collect_runs
import scan
from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture

_BROAD_DOCKERFILE = "FROM node:22\nWORKDIR /app\nCOPY . .\nRUN npm run build\n"
_STEPS = (
    "      - uses: actions/checkout@v4\n"
    "      - name: Install dependencies\n"
    "        run: npm ci\n"
)


def _workflow(build: str, steps: str = _STEPS) -> str:
    return "jobs:\n  image:\n    runs-on: ubuntu-latest\n    steps:\n" + steps + build


def _repo(tmp_path, *, dockerfile=_BROAD_DOCKERFILE, dockerignore=None,
          context=".", package_json=True):
    root = tmp_path / "repo"
    directory = root / context
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "Dockerfile").write_text(dockerfile)
    if package_json:
        (directory / "package.json").write_text('{"name": "app"}\n')
    if dockerignore is not None:
        (directory / ".dockerignore").write_text(dockerignore)
    return root


def _hits(monkeypatch, root, raw):
    monkeypatch.setattr(scan, "_OPT102_ROOT", root)
    from detectors.opt129_docker_build_context import detect

    return list(detect(yaml.safe_load(raw), raw))


_RUN_BUILD = ("      - name: Build image\n"
              "        run: docker build -t app .\n")
_ACTION_BUILD = ("      - name: Build image\n"
                 "        uses: docker/build-push-action@v6\n"
                 "        with:\n"
                 "          context: .\n"
                 "          push: false\n")


@pytest.mark.parametrize("build", [_RUN_BUILD, _ACTION_BUILD,
                                   _RUN_BUILD.replace("docker build", "docker buildx build")])
def test_root_context_without_dockerignore_is_an_unsized_observation(tmp_path, monkeypatch, build):
    root = _repo(tmp_path)
    hits = _hits(monkeypatch, root, _workflow(build))
    assert len(hits) == 1, "expected OPT129 for a root build context with no .dockerignore"
    hit, = hits
    assert hit.affected_jobs == ["image"]
    fact = hit.facts["docker_build_context"]
    assert fact["unexcluded"] == [".git", "node_modules"]
    assert fact["dockerignore"] is None
    assert fact["step"] == "Build image"
    assert "COPY . ." in hit.evidence and ".dockerignore" in hit.evidence
    finding = {"pattern": "OPT129", "affected_jobs": ["image"], **hit.facts}
    collect_runs._size_finding(finding, {"long_pole_p50": 600}, 100)
    assert finding["wall_clock_p50_s"] is None
    assert finding["runner_min_saving"] is None
    assert finding["sizing_basis"] == "uncredited"
    assert finding["runner_min_unsized_reason"] == (
        "no captured build log measured the context transfer")


def test_dockerignore_that_misses_one_directory_names_it(tmp_path, monkeypatch):
    root = _repo(tmp_path, dockerignore="# local files\n.git\ndist\n")
    hit, = _hits(monkeypatch, root, _workflow(_RUN_BUILD))
    fact = hit.facts["docker_build_context"]
    assert fact["unexcluded"] == ["node_modules"]
    assert fact["dockerignore"] == ".dockerignore"


@pytest.mark.parametrize("ignore", [
    ".git\nnode_modules\n",
    "/.git/\n/node_modules/\n",
    "**/.git\n**/node_modules\n",
    "./.git\nnode_modules/**\n",
    # Docker matches each line as a glob, so these exclude the same paths.
    ".git*\nnode_modules/*\n",
    "**/.git/**\n**/node_modules/**\n",
    ".gi?\nnode_modul[e]s\n",
    # An allowlist excludes everything it does not re-include.
    "*\n!src\n!package.json\n",
])
def test_excluded_git_and_node_modules_stay_quiet(tmp_path, monkeypatch, ignore):
    root = _repo(tmp_path, dockerignore=ignore)
    assert _hits(monkeypatch, root, _workflow(_RUN_BUILD)) == []


def test_dockerfile_specific_ignore_file_takes_precedence(tmp_path, monkeypatch):
    root = _repo(tmp_path, dockerignore="dist\n")
    (root / "Dockerfile.dockerignore").write_text(".git\nnode_modules\n")
    assert _hits(monkeypatch, root, _workflow(_RUN_BUILD)) == []


@pytest.mark.parametrize("dockerfile", [
    "FROM node:22\nCOPY package.json package-lock.json ./\nCOPY src ./src\n",
    "FROM node:22 AS deps\nFROM node:22\nCOPY --from=deps / .\n",
])
def test_narrow_copies_stay_quiet(tmp_path, monkeypatch, dockerfile):
    root = _repo(tmp_path, dockerfile=dockerfile)
    assert _hits(monkeypatch, root, _workflow(_RUN_BUILD)) == []


def test_add_dot_counts_as_a_broad_copy(tmp_path, monkeypatch):
    root = _repo(tmp_path, dockerfile="FROM node:22\nADD . /app\n")
    hit, = _hits(monkeypatch, root, _workflow(_RUN_BUILD))
    assert "ADD . /app" in hit.evidence


def test_ambiguous_negation_stays_quiet(tmp_path, monkeypatch):
    root = _repo(tmp_path, dockerignore=".git\nnode_modules\n!node_modules/keep\n")
    assert _hits(monkeypatch, root, _workflow(_RUN_BUILD)) == []


def test_subdirectory_context_needs_no_git_exclusion(tmp_path, monkeypatch):
    root = _repo(tmp_path, context="app", dockerignore="node_modules\n")
    build = _ACTION_BUILD.replace("context: .", "context: ./app")
    steps = _STEPS + "        working-directory: app\n"
    assert _hits(monkeypatch, root, _workflow(build, steps)) == []
    (root / "app" / ".dockerignore").unlink()
    # An install in another directory leaves no node_modules in this context.
    assert _hits(monkeypatch, root, _workflow(build)) == []
    hit, = _hits(monkeypatch, root, _workflow(build, steps))
    assert hit.facts["docker_build_context"]["unexcluded"] == ["node_modules"]
    assert hit.facts["docker_build_context"]["context"] == "app"


def test_node_modules_needs_an_earlier_install(tmp_path, monkeypatch):
    root = _repo(tmp_path, dockerignore=".git\n")
    steps = "      - uses: actions/checkout@v4\n"
    assert _hits(monkeypatch, root, _workflow(_RUN_BUILD, steps)) == []


@pytest.mark.parametrize("install", [
    "npm install --global pnpm", "npm i -g yarn", "yarn --version", "yarn build",
    "pnpm install -g turbo",
])
def test_tool_setup_is_not_a_dependency_install(tmp_path, monkeypatch, install):
    root = _repo(tmp_path, dockerignore=".git\n")
    steps = _STEPS.replace("npm ci", install)
    assert _hits(monkeypatch, root, _workflow(_RUN_BUILD, steps)) == []


@pytest.mark.parametrize("install", ["yarn", "yarn install --frozen-lockfile", "pnpm i",
                                     "npm install", "bun install"])
def test_dependency_installs_put_node_modules_in_the_context(tmp_path, monkeypatch, install):
    root = _repo(tmp_path, dockerignore=".git\n")
    hit, = _hits(monkeypatch, root, _workflow(_RUN_BUILD, _STEPS.replace("npm ci", install)))
    assert hit.facts["docker_build_context"]["unexcluded"] == ["node_modules"]


@pytest.mark.parametrize("cleanup, ignore", [
    ("rm -rf node_modules", ".git\n"),
    ("rm -rf .git", "node_modules\n"),
])
def test_paths_removed_before_the_build_stay_quiet(tmp_path, monkeypatch, cleanup, ignore):
    root = _repo(tmp_path, dockerignore=ignore)
    steps = _STEPS + f"      - run: {cleanup}\n"
    assert _hits(monkeypatch, root, _workflow(_RUN_BUILD, steps)) == []


def test_cleanup_in_another_directory_keeps_the_finding(tmp_path, monkeypatch):
    root = _repo(tmp_path, dockerignore=".git\n")
    steps = _STEPS + ("      - run: rm -rf node_modules\n"
                      "        working-directory: tools\n")
    hit, = _hits(monkeypatch, root, _workflow(_RUN_BUILD, steps))
    assert hit.facts["docker_build_context"]["unexcluded"] == ["node_modules"]


def test_install_with_an_inline_env_setting_counts(tmp_path, monkeypatch):
    root = _repo(tmp_path, dockerignore=".git\n")
    steps = _STEPS.replace("npm ci", "HUSKY=0 CI=true npm ci")
    hit, = _hits(monkeypatch, root, _workflow(_RUN_BUILD, steps))
    assert hit.facts["docker_build_context"]["unexcluded"] == ["node_modules"]


def test_a_broad_copy_in_an_unbuilt_stage_stays_quiet(tmp_path, monkeypatch):
    dockerfile = ("FROM node:22 AS dev\nCOPY . .\n"
                  "FROM node:22\nCOPY package.json ./\n")
    root = _repo(tmp_path, dockerfile=dockerfile)
    assert _hits(monkeypatch, root, _workflow(_RUN_BUILD)) == []


@pytest.mark.parametrize("dockerfile", [
    "FROM node:22 AS build\nCOPY . .\nFROM nginx\nCOPY --from=build /app/dist /srv\n",
    "FROM node:22 AS base\nCOPY . .\nFROM base\nRUN npm test\n",
    "FROM node:22\nCOPY . .\nFROM nginx\nCOPY --from=0 /app /srv\n",
])
def test_a_broad_copy_in_a_stage_the_final_stage_needs_counts(tmp_path, monkeypatch, dockerfile):
    root = _repo(tmp_path, dockerfile=dockerfile)
    hit, = _hits(monkeypatch, root, _workflow(_RUN_BUILD))
    assert "COPY . ." in hit.evidence


@pytest.mark.parametrize("build", [
    # The action builds from the Git context when `context` is not set.
    "      - uses: docker/build-push-action@v6\n        with:\n          push: false\n",
    "      - run: docker build -t app ${{ inputs.context }}\n",
    "      - run: docker build -t app https://example.com/app.git\n",
    "      - run: docker build --target test -t app .\n",
    "      - run: cd app && docker build -t app .\n",
])
def test_unresolved_or_remote_contexts_stay_quiet(tmp_path, monkeypatch, build):
    root = _repo(tmp_path)
    assert _hits(monkeypatch, root, _workflow(build)) == []


def test_without_a_repository_root_the_scan_stays_quiet(monkeypatch):
    monkeypatch.setattr(scan, "_OPT102_ROOT", None)
    from detectors.opt129_docker_build_context import detect

    raw = _workflow(_RUN_BUILD)
    assert list(detect(yaml.safe_load(raw), raw)) == []


# ---- measured: the BuildKit context transfer on the drilled gate --------------

def _replay(tmp_path, monkeypatch, *, dockerignore=None, transfer="412.53MB 18.4s done",
            build_s=40, build=_RUN_BUILD):
    fixture = tmp_path / "docker-context"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    (fixture / "Dockerfile").write_text(_BROAD_DOCKERFILE)
    (fixture / "package.json").write_text('{"name": "app"}\n')
    if dockerignore is not None:
        (fixture / ".dockerignore").write_text(dockerignore)
    workflow = fixture / "workflows" / "ci.yml"
    source = workflow.read_text()
    old = "      - run: make test-32"
    assert old in source
    source = source.replace(old, _STEPS + build + old)
    workflow.write_text(source)
    responses = fixture / "responses.json"
    data = json.loads(responses.read_text())

    def stamp(moment):
        return moment.isoformat().replace("+00:00", "Z")

    for jobs in data["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            existing, = job["steps"]
            start = datetime.fromisoformat(existing["started_at"].replace("Z", "+00:00"))
            spans = []
            for name, seconds in (("Run actions/checkout@v4", 2),
                                  ("Install dependencies", 10), ("Build image", build_s)):
                spans.append((name, start, start + timedelta(seconds=seconds)))
                start += timedelta(seconds=seconds)
            job["steps"] = [
                {"name": name, "number": number, "status": "completed",
                 "conclusion": "success", "started_at": stamp(begin),
                 "completed_at": stamp(end)}
                for number, (name, begin, end) in enumerate(spans, start=1)
            ] + [dict(existing, number=len(spans) + 1, started_at=stamp(start))]
            build_start = spans[-1][1]
            lines = [
                (build_start, "##[group]Run docker build -t app ."),
                (build_start, "docker build -t app ."),
                (build_start, "##[endgroup]"),
                (build_start + timedelta(seconds=1), "#5 [internal] load build context"),
                (build_start + timedelta(seconds=11), "#5 transferring context: 230.10MB 10.0s"),
                (build_start + timedelta(seconds=20), f"#5 transferring context: {transfer}"),
                (build_start + timedelta(seconds=20), "#5 DONE 18.6s"),
            ]
            prefix = [f"{stamp(when)} {line}" for when, line in lines]
            data["logs"][str(job["id"])] = "\n".join(
                [*prefix, data["logs"].get(str(job["id"]), "")])
    responses.write_text(json.dumps(data))
    scratch = tmp_path / "replay"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.skipped and not check.ok] == []
    return [row for row in doc["findings"] if row.get("pattern") == "OPT129"], report


def test_measured_context_transfer_on_the_gate_admits_the_finding(tmp_path, monkeypatch):
    rows, report = _replay(tmp_path, monkeypatch)
    assert len(rows) == 1, "expected OPT129 with the measured context transfer"
    row, = rows
    measured = row["docker_build_context"]["measured"]
    assert measured["transfer_s"] == 18.4
    assert measured["size"] == "412.53MB"
    assert measured["step_s"] == 40
    assert row["sizing_basis"] == "measured"
    assert "412.53MB" in row["measured_signal"] and "18.4s" in row["measured_signal"]
    assert "412.53MB" in report and "OPT129" in report


def test_excluded_paths_produce_nothing(tmp_path, monkeypatch):
    rows, _ = _replay(tmp_path, monkeypatch, dockerignore=".git\nnode_modules\n")
    assert rows == []


@pytest.mark.parametrize(("transfer", "build_s"), [
    # A transfer under the floor is not a measurable share of the build.
    ("2.10MB 1.2s done", 40),
    # A transfer that is a small share of a long build step.
    ("412.53MB 18.4s done", 300),
])
def test_small_transfers_stay_unmeasured_observations(tmp_path, monkeypatch, transfer, build_s):
    rows, _ = _replay(tmp_path, monkeypatch, transfer=transfer, build_s=build_s)
    row, = rows
    assert "measured" not in row["docker_build_context"]
    assert row["sizing_basis"] == "uncredited"
    assert row["wall_clock_p50_s"] is None and row["runner_min_saving"] is None


def test_a_step_with_two_builds_is_not_measured(tmp_path, monkeypatch):
    # BuildKit IDs restart per build, so one step's transfers cannot be tied
    # to the build the static half matched.
    build = _RUN_BUILD.replace("docker build -t app .",
                               "docker build -t app . && docker build -t other -f Other .")
    rows, _ = _replay(tmp_path, monkeypatch, build=build)
    row, = rows
    assert "measured" not in row["docker_build_context"]
    assert row["sizing_basis"] == "uncredited"
