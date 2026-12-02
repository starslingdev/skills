"""Conservative Python command and configuration reads for OPT84."""

from __future__ import annotations

import configparser
from pathlib import Path
import re
import shlex
from typing import Any

PYTHON_ROWS = {
    "pip": ("pip", "uv pip install", "https://docs.astral.sh/uv/pip/compatibility/"),
    "uv-sync": ("Python lockfile tools", "uv sync", "https://docs.astral.sh/uv/concepts/projects/sync/"),
    "ruff-lint": ("Python lint and import checks", "ruff check",
                  "https://docs.astral.sh/ruff/faq/#how-does-ruffs-linter-compare-to-flake8"),
    "ruff-format": ("Black", "ruff format --check",
                    "https://docs.astral.sh/ruff/formatter/black/"),
    "pylint": ("pylint", "ruff check",
               "https://docs.astral.sh/ruff/faq/#how-does-ruff-compare-to-pylint"),
    "python-typecheck": ("Python type checkers", "ty check", "https://docs.astral.sh/ty/"),
}
PYTHON_INSTALL_ROWS = frozenset({"pip", "uv-sync"})
NO_PUBLISHED_RANGE = "benchmark this repository"
_WRAPPERS = frozenset({"uv", "poetry", "pipx", "pipenv", "pdm", "hatch"})
_CONFIG_ARGUMENTS = frozenset({"--config", "--config-file", "--rcfile", "--settings-path"})
_SUPPORTED_FLAKE8 = frozenset({
    "flake8-bugbear", "flake8-builtins", "flake8-comprehensions", "flake8-docstrings",
    "flake8-quotes", "flake8-simplify", "flake8-tidy-imports", "flake8-unused-arguments",
    "flake8-print", "flake8-return", "flake8-bandit",
})
# Flake8 plugins whose package name does not start with `flake8-` and that have
# no Ruff rule-set equivalent.
_UNSUPPORTED_UNPREFIXED_FLAKE8 = frozenset({"darglint", "dlint", "wemake-python-styleguide"})
_BOOLEAN_FLAGS = frozenset({"--check", "--check-only", "-c", "--diff", "--quiet", "-q"})
_SHELL_SEPARATORS = frozenset({"&&", "||", ";", "|"})
# Pylint checks whose behavior depends on its inference or import graph and must
# remain enforced by pylint. Compare the remaining enabled IDs on the checkout.
_PYLINT_GAPS = {
    "no-member", "e1101", "not-callable", "e1102",
    "assignment-from-no-return", "e1111", "unsupported-binary-operation", "e1131",
}


def unwrap(tokens: list[str]) -> list[str]:
    """Read only literal runner prefixes whose remaining command is explicit."""
    inner = tokens
    while inner:
        binary = inner[0].rsplit("/", 1)[-1]
        if re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", binary) and inner[1:2] == ["-m"]:
            inner = inner[2:]
        elif binary in _WRAPPERS and inner[1:2] == ["run"]:
            inner = inner[2:]
            if inner[:1] == ["--"]:
                inner = inner[1:]
        else:
            break
    return inner


def classify(tokens: list[str]) -> tuple[str | None, str | None]:
    inner = unwrap(tokens)
    if not inner:
        return None, None
    binary, *args = inner
    binary = binary.rsplit("/", 1)[-1]
    flags = {arg.split("=", 1)[0] for arg in args}
    if flags & {"--help", "--version", "-h"}:
        return None, None
    if binary == "uv" and args[:2] == ["pip", "install"]:
        return "pip", "target"
    if binary == "uv" and args[:1] == ["sync"]:
        return "uv-sync", "target"
    if binary == "ruff":
        return ("ruff-format" if args[:1] == ["format"] else "ruff-lint"), "target"
    if binary == "ty":
        return "python-typecheck", "target"
    if args[:1] == ["install"]:
        if binary in {"pip", "pip3"}:
            return "pip", "row"
        if binary in {"poetry", "pdm", "pipenv"}:
            return "uv-sync", "row"
    if binary in {"flake8", "pycodestyle", "pyflakes", "pyupgrade"}:
        return "ruff-lint", "row"
    if binary in {"isort", "autoflake"} and flags & {"--check", "--check-only", "-c"}:
        return "ruff-lint", "row"
    if binary == "black" and "--check" in flags:
        return "ruff-format", "row"
    if binary == "pylint":
        return "pylint", "row"
    if binary in {"mypy", "pyright", "basedpyright"}:
        return "python-typecheck", "row"
    return None, None


def _read(root: Path, path: Path) -> str:
    path = path.resolve()
    path.relative_to(root)
    if not path.is_file():
        raise OSError("not a regular config file")
    return path.read_text(encoding="utf-8")


def _config(root: Path, folder: Path, names: tuple[str, ...]) -> dict[str, Any]:
    """Read present config across the working directory's ancestor chain."""
    facts: dict[str, Any] = {}
    for current in (folder, *folder.parents):
        for name in names:
            path = current / name
            if not path.exists():
                continue
            text = _read(root, path)
            if name.endswith(".toml"):
                import tomllib
                value = tomllib.loads(text)
            else:
                ini = configparser.ConfigParser(interpolation=None)
                ini.read_string(text)
                value = {section: dict(ini[section]) for section in ini.sections()}
            facts[path.relative_to(root).as_posix()] = value
        if current == root:
            break
    return facts


def _requirements(root: Path, folder: Path, args: list[str]) -> tuple[list[str], bool]:
    """Read literal requirements and include files plus whether all are pinned."""
    content: list[str] = []
    read: set[Path] = set()
    pending: list[tuple[Path, list[str]]] = [(folder, args)]
    unknown = False
    while pending:
        cwd, rows = pending.pop()
        for index, req in enumerate(rows):
            if req in {"-r", "--requirement", "-c", "--constraint"}:
                continue
            flag, equals, value = req.partition("=")
            previous = rows[index - 1] if index else ""
            include = (req if previous in {"-r", "--requirement", "-c", "--constraint"}
                       else value if equals and flag in {"--requirement", "--constraint"}
                       else req[2:] if req.startswith(("-r", "-c")) and not req.startswith("--")
                       else "")
            if include:
                if "$" in include:
                    unknown = True
                    continue
                path = (cwd / include).resolve()
                if path in read:
                    continue
                read.add(path)
                if len(read) > 100:
                    raise OSError("requirements chain is too large to read")
                text = _read(root, path).replace("\\\n", " ")
                lines = [line.partition(" #")[0].strip() for line in text.splitlines()]
                expanded = []
                for line in lines:
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith(("-r ", "-c ", "--requirement ", "--constraint ")):
                        expanded.extend(shlex.split(line))
                    else:
                        expanded.append(line)
                pending.append((path.parent, expanded))
            elif req and req != "--require-hashes":
                content.append(req)
    pin = r"[A-Za-z0-9_.-]+(?:\[[A-Za-z0-9_,.-]+\])?\s*==\s*[A-Za-z0-9_.+!-]+"
    pinned = bool(content) and not unknown and all(
        re.fullmatch(pin + r"(?:\s+--hash=sha256:[a-fA-F0-9]{64})*", req)
        for req in content)
    return content, pinned


def _declared_lines(value: Any) -> tuple[list[str], bool]:
    """Dependency lines from a setup.cfg or tox.ini value, and whether one could
    not be read as a literal requirement (an include, a file: or a substitution)."""
    lines = [line.partition("#")[0].strip() for line in str(value or "").splitlines()]
    lines = [line for line in lines if line]
    return lines, any(line.startswith(("-", "file:")) or "{" in line for line in lines)


_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
_INSTALLERS = frozenset({"pip", "pip3", "uv", "poetry", "pdm", "pipenv", "pipx", "conda",
                         "mamba", "micromamba", "hatch", "easy_install"})
_INSTALL_VERBS = frozenset({"install", "inject", "add", "sync", "upgrade", "update"})
# Installs that read only the dependency declarations `_plugin_facts` reads itself.
_DECLARED_INSTALLS = ({"poetry", "install"}, {"pdm", "install"}, {"uv", "sync"})


def _strip_prefixes(words: list[str]) -> list[str]:
    """Drop leading environment assignments and `sudo` / `env` / `time` style
    prefixes, then the literal runner prefixes `unwrap` reads, until stable."""
    while True:
        before = words
        while words and _ASSIGNMENT.fullmatch(words[0]):
            words = words[1:]
        binary = words[0].rsplit("/", 1)[-1] if words else ""
        if binary in {"sudo", "env", "time", "command", "nice", "exec", "nohup"}:
            words = words[1:]
            while words and (words[0].startswith("-") or _ASSIGNMENT.fullmatch(words[0])):
                takes_value = binary == "sudo" and words[0] in {"-u", "-g", "-C", "-D"}
                words = words[2:] if takes_value else words[1:]
        words = unwrap(words)
        if words == before:
            return words


def _job_installs(root: Path, folder: Path, job_runs: list[str]) -> tuple[list[str], bool]:
    """Packages that literal `pip install` / `uv pip install` commands in the job
    name, and whether some install in the job could not be followed."""
    deps: list[str] = []
    incomplete = False
    for run in job_runs:
        for line in run.replace("\\\n", " ").splitlines():
            try:
                words = shlex.split(line, comments=True)
            except ValueError:
                incomplete = True
                continue
            command: list[str] = []
            for word in [*words, ";"]:
                if word not in _SHELL_SEPARATORS:
                    command.append(word)
                    continue
                raw, command = command, []
                inner = _strip_prefixes(raw)
                binary = inner[0].rsplit("/", 1)[-1] if inner else ""
                if binary in {"pip", "pip3"} and inner[1:2] == ["install"]:
                    args = inner[2:]
                elif binary == "uv" and inner[1:3] == ["pip", "install"]:
                    args = inner[3:]
                else:
                    if any({binary, arg} == pair for pair in _DECLARED_INSTALLS
                           for arg in inner[1:2]):
                        continue
                    names = {word.rsplit("/", 1)[-1] for word in raw}
                    if names & _INSTALLERS and names & _INSTALL_VERBS:
                        incomplete = True
                    continue
                if any("$" in arg or "<" in arg for arg in args):
                    incomplete = True
                    continue
                try:
                    content, _pinned = _requirements(root, folder, args)
                except (OSError, ValueError):
                    incomplete = True
                    continue
                deps += [dep for dep in content if not dep.startswith("-")]
    return deps, incomplete


def _pre_commit_flake8(root: Path) -> list[str]:
    """`additional_dependencies` of the repo's Flake8 pre-commit hooks."""
    deps: list[str] = []
    for name in (".pre-commit-config.yaml", ".pre-commit-config.yml"):
        if not (root / name).exists():
            continue
        import yaml
        try:
            doc = yaml.safe_load(_read(root, root / name)) or {}
        except yaml.YAMLError as exc:
            raise ValueError("unparseable pre-commit config") from exc
        for repo in doc.get("repos") or []:
            for hook in repo.get("hooks") or []:
                if hook.get("id") == "flake8":
                    deps += [str(dep) for dep in hook.get("additional_dependencies") or []]
    return deps


def _plugin_facts(root: Path, folder: Path, configs: dict[str, Any],
                  job_runs: list[str]) -> tuple[bool, list[str]]:
    files: set[Path] = set()
    for current in (folder, *folder.parents):
        for pattern in ("*requirements*.txt", "*requirements*.in",
                        "requirements/*.txt", "requirements/*.in"):
            files.update(path for path in current.glob(pattern) if path.is_file())
        if current == root:
            break
    reqs, _pinned = _requirements(root, folder, [arg for file in sorted(files)
                                                for arg in ("-r", str(file))])
    deps, incomplete = _job_installs(root, folder, job_runs)
    deps += list(reqs) + _pre_commit_flake8(root)
    if (root / "Pipfile").exists():
        import tomllib
        pipfile = tomllib.loads(_read(root, root / "Pipfile"))
        deps += [*(pipfile.get("packages") or {}), *(pipfile.get("dev-packages") or {})]
    for path, doc in configs.items():
        name = path.rsplit("/", 1)[-1]
        if name in {"setup.cfg", "tox.ini"}:
            values = []
            if name == "setup.cfg":
                options = doc.get("options") or {}
                values += [options.get(key) for key in
                           ("install_requires", "tests_require", "setup_requires")]
                values += list((doc.get("options.extras_require") or {}).values())
            else:
                values += [section.get("deps") for key, section in doc.items()
                           if key == "testenv" or key.startswith("testenv:")]
            for value in values:
                lines, unread = _declared_lines(value)
                deps += lines
                incomplete = incomplete or unread
            continue
        deps += list((doc.get("project") or {}).get("dependencies") or [])
        for group in ((doc.get("project") or {}).get("optional-dependencies") or {}).values():
            deps += list(group)
        for group in (doc.get("dependency-groups") or {}).values():
            deps += [dep for dep in group if isinstance(dep, str)]
        poetry = ((doc.get("tool") or {}).get("poetry") or {})
        deps += list(poetry.get("dependencies") or {}) + list(poetry.get("dev-dependencies") or {})
        for group in (poetry.get("group") or {}).values():
            deps += list(group.get("dependencies") or {})
        tool = doc.get("tool") or {}
        for env in ((tool.get("hatch") or {}).get("envs") or {}).values():
            deps += list(env.get("dependencies") or []) + list(env.get("extra-dependencies") or [])
        for group in ((tool.get("pdm") or {}).get("dev-dependencies") or {}).values():
            deps += list(group)
        deps += list((tool.get("uv") or {}).get("dev-dependencies") or [])
    names = {m.group(0).lower().replace("_", "-") for raw in deps
             if isinstance(raw, str) and (m := re.match(r"[A-Za-z0-9_.-]+", raw))}
    gaps = sorted(name for name in names if (name.startswith("flake8-")
                                             and name not in _SUPPORTED_FLAKE8)
                  or name in _UNSUPPORTED_UNPREFIXED_FLAKE8)
    if any("flake8:local-plugins" in doc for doc in configs.values()):
        gaps.append("a locally configured Flake8 plugin")
    return "flake8" in names and not incomplete, gaps


def fit_for(row: str, tokens: list[str], root: Path | None, wd: str,
            job_runs: list[str] | None = None) -> tuple[str, list[str], dict]:
    """Fit and auditable facts for a single resolved Python invocation."""
    inner = unwrap(tokens)
    binary = inner[0].rsplit("/", 1)[-1]
    args = inner[1:]
    facts: dict[str, Any] = {"binary": binary}
    if row == "uv-sync":
        return "recipe-only", ["lockfile migration is a project change. Compare locked environments first"], facts
    if root is None or any(arg.split("=", 1)[0] in _CONFIG_ARGUMENTS for arg in args):
        return "held", [], facts
    root = root.resolve()
    folder = (root / wd).resolve()
    try:
        folder.relative_to(root)
        files = _config(root, folder, {
            "pip": ("pyproject.toml", "setup.cfg"),
            "ruff-lint": ("pyproject.toml", "setup.cfg", ".flake8", "tox.ini", ".ruff.toml", "ruff.toml"),
            "ruff-format": ("pyproject.toml", ".ruff.toml", "ruff.toml"),
            "pylint": ("pyproject.toml", "setup.cfg", ".pylintrc"),
            "python-typecheck": ("pyproject.toml", "setup.cfg", "mypy.ini", "tox.ini"),
        }[row])
        facts["configs"] = list(files)
        if row == "pip":
            _deps, pinned = _requirements(root, folder, args[1:])
            facts["pinned"] = pinned
            return ("drop-in" if pinned else "dual-run",
                    ["compare pip freeze for both frozen environments"]
                    + ([] if pinned else ["open or unreadable version constraints can resolve differently"]),
                    facts)
        if row == "ruff-lint" and binary == "flake8":
            known, gaps = _plugin_facts(root, folder, files, list(job_runs or []))
            facts.update(plugins_known=known, plugin_gaps=gaps)
            if gaps or not known:
                return "dual-run", [
                    "retain Flake8 checks without an equivalent: " + ", ".join(gaps)
                    if gaps else "the installed Flake8 plugin list could not be established"], facts
        if row == "ruff-format":
            black = [key for doc in files.values()
                     for key in ((doc.get("tool") or {}).get("black") or {})]
            unknown = sorted(set(black) - {"line-length", "exclude", "extend-exclude", "force-exclude"})
            unknown += sorted(arg for arg in args if arg.startswith("-")
                              and arg not in {"--check", "--diff", "--quiet", "-q"})
            facts["unsupported_options"] = unknown
            return ("dual-run" if unknown else "drop-in",
                    ["Black compatibility differs for some formatting and comment layouts"]
                    + (["review unsupported or unmapped options: " + ", ".join(unknown)] if unknown else []),
                    facts)
        if row == "pylint":
            enabled = []
            for doc in files.values():
                entries = ((doc.get("tool") or {}).get("pylint") or {})
                for section, config in {**doc, **entries}.items():
                    if isinstance(config, dict) and ("message" in section.lower()
                                                    or section.lower() == "pylint"):
                        value = config.get("enable", "")
                        enabled += list(value) if isinstance(value, list) else str(value).split(",")
            gaps = sorted({str(value).strip() for value in enabled
                           if str(value).strip().lower() in _PYLINT_GAPS})
            reasons = ["retain pylint because Ruff implements only part of its rule set"]
            if gaps:
                reasons.append("Ruff lacks these enabled pylint checks: " + ", ".join(gaps))
            return "dual-run", reasons, facts
        if row == "python-typecheck":
            return "dual-run", ["ty is in preview and reports different diagnostics. Retain the existing type check"], facts
        return "drop-in", ["compare rule IDs and the complete file set"], facts
    except (OSError, ValueError, ImportError, AttributeError, TypeError, configparser.Error):
        return "held", [], facts


def _interpreter(tokens: list[str]) -> str:
    """A shell expression for the interpreter the measured command runs under,
    through the same runner prefixes (`poetry run`, `uv run`, ...)."""
    prefix: list[str] = []
    python = None
    inner = tokens
    while inner:
        binary = inner[0].rsplit("/", 1)[-1]
        if re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", binary) and inner[1:2] == ["-m"]:
            python, inner = inner[0], inner[2:]
        elif binary in _WRAPPERS and inner[1:2] == ["run"]:
            prefix, inner = prefix + inner[:2], inner[2:]
            if inner[:1] == ["--"]:
                inner = inner[1:]
        else:
            break
    if python is None:
        binary = inner[0].rsplit("/", 1)[-1] if inner else ""
        python = "python3" if binary == "pip3" else "python"
    probe = shlex.join([*prefix, python, "-c", "import sys; print(sys.executable)"])
    return f'"$({probe})"'


def benchmark_commands(row: str, tokens: list[str], wd: str) -> list[str]:
    """[the leaf as CI runs it, the target] — both timed from the leaf's directory,
    the target pointed at the interpreter the measured command used. Paths carry
    over only when every flag is a known boolean or `--flag=value`."""
    pre = f"cd {shlex.quote(wd)} && " if wd else ""
    args = unwrap(tokens)[1:]
    if row == "pip":
        after = f"uv pip install --python {_interpreter(tokens)} " + shlex.join(args[1:])
    elif row == "uv-sync":
        after = "uv sync"
    else:
        paths = [arg for arg in args if not arg.startswith("-")]
        if not paths or any(arg.startswith("-") and "=" not in arg and arg not in _BOOLEAN_FLAGS
                            for arg in args):
            paths = ["."]
        if row == "python-typecheck":
            after = f"uvx ty check --python {_interpreter(tokens)} " + shlex.join(paths)
        else:
            after = shlex.join({
                "ruff-lint": ["uvx", "ruff", "check"], "pylint": ["uvx", "ruff", "check"],
                "ruff-format": ["uvx", "ruff", "format", "--check"],
            }[row] + paths)
    return [f"({pre}time {shlex.join(tokens)})", f"({pre}time {after})"]
