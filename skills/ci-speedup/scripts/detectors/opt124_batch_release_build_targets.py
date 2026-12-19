"""Find adjacent literal builds that differ only by the selected target."""
from __future__ import annotations

from dataclasses import dataclass
import re
import shlex

from . import Pattern

_LITERAL = re.compile(r"^[A-Za-z0-9_./+-]+$")  # report-defaults: internal
_CARGO_FLAGS = {"--release", "--locked", "--frozen", "--offline", "--no-default-features"}  # report-defaults: internal
_GO_FLAGS = {"-trimpath", "-race", "-buildvcs=false", "-buildvcs=true", "-mod=readonly"}  # report-defaults: internal
_DOTNET_FLAGS = {"--no-restore", "--no-incremental", "--nologo"}  # report-defaults: internal
_CMD_CHAIN = re.compile(r"\s*&&\s*")  # report-defaults: internal


@dataclass(frozen=True)
class Build:
    tool: str
    target: str
    shared: tuple[str, ...]


def _cargo(args):
    flags, targets = [], []
    while args:
        token, *args = args
        if token in {"--bin", "-p", "--package"} and args and _LITERAL.fullmatch(args[0]):
            target, *args = args
            targets.append(("--bin" if token == "--bin" else "-p", target))
        elif token in _CARGO_FLAGS:
            flags.append(token)
        else:
            return None
    if len(targets) != 1:
        return None
    option, target = targets[0]
    return Build("cargo", target, (*flags, option))


def _literal_repo_path(path):
    return (bool(_LITERAL.fullmatch(path)) and not path.startswith("/")
            and ".." not in path.split("/"))


def _go(args):
    flags, output, target = [], "", ""
    while args:
        token, *args = args
        if token == "-o" and not output and args and _literal_repo_path(args[0]):
            output, *args = args
        elif token in _GO_FLAGS and not target:
            flags.append(token)
        elif not target and token.startswith("./") and _literal_repo_path(token):
            target = token.rstrip("/")
        else:
            return None
    directory, slash, name = output.rpartition("/")
    if not target or not slash or name != target.rsplit("/", 1)[-1]:
        return None
    return Build("go", target, (*flags, directory))


def _dotnet(args):
    flags, target = [], ""
    while args:
        token, *args = args
        if token in {"-c", "--configuration"} and args and _LITERAL.fullmatch(args[0]):
            mode, *args = args
            flags.extend(("--configuration", mode))
        elif token in _DOTNET_FLAGS:
            flags.append(token)
        elif not target and token.endswith(".csproj") and _literal_repo_path(token):
            target = token
        else:
            return None
    return Build("dotnet", target, tuple(flags)) if target else None


def _build(command):
    if re.search(r"[$`;&|<>\\\n]", command):
        return None
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if len(words) < 3 or words[1] != "build":
        return None
    parser = {"cargo": _cargo, "go": _go, "dotnet": _dotnet}.get(words[0])
    return parser(words[2:]) if parser is not None else None


def _commands(steps):
    for step in steps:
        if not isinstance(step, dict) or set(step).difference({"run", "name", "working-directory", "shell"}):
            yield None
            continue
        command = step.get("run")
        cwd = step.get("working-directory", ".")
        shell = step.get("shell", "")
        if (not isinstance(command, str) or not isinstance(cwd, str)
                or not _literal_repo_path(cwd) or shell not in ("", "bash", "sh")):
            yield None
            continue
        pieces = _CMD_CHAIN.split(command.strip())
        builds = [_build(piece) for piece in pieces]
        if any(build is None for build in builds):
            yield None
            continue
        for build in builds:
            yield command.splitlines()[0].strip(), cwd, shell, build


def detect(doc, raw):
    from scan import Hit, _jobs_from_doc, _line_of_in_job

    for job, spec in _jobs_from_doc(doc).items():
        candidate = []
        for entry in [*_commands(spec.get("steps") or []), None]:
            if entry is None or (candidate and (
                entry[1:3] != candidate[-1][1:3]
                or entry[3].tool != candidate[-1][3].tool
                or entry[3].shared != candidate[-1][3].shared
            )):
                targets = [item[3].target for item in candidate]
                if len(targets) >= 2 and len(set(targets)) == len(targets):
                    first, _, _, build = candidate[0]
                    evidence = (f"{len(targets)} adjacent {build.tool} builds have the same "
                                "options and different literal targets. Test one invocation "
                                "with the same outputs and failure checks.")
                    reason = "no paired build measured the same targets in one invocation"
                    yield Hit(
                        line=_line_of_in_job(raw, job, first), affected_jobs=[job],
                        evidence=evidence, match_text=build.tool,
                        facts={"runner_min_unsized_reason": reason,
                               "wall_clock_unsized_reason": reason,
                               "release_build_targets": {"tool": build.tool, "targets": targets}},
                    )
                candidate = []
            if entry is not None:
                candidate.append(entry)


PATTERN = Pattern(id="OPT124", kind="static", detect=detect)
