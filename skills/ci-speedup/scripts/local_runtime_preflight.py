"""Check a checkout's runtime pin before collecting local test timings."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

# `-I` drops the script directory from sys.path; the step walker lives beside us.
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

_BINARIES = {
    "node": ("node", "--version"),
    "bun": ("bun", "--version"),
    "python": ("python3", "--version"),
    "rustc": ("rustc", "--version"),
    "go": ("go", "version"),
    "pnpm": ("pnpm", "--version"),
    "npm": ("npm", "--version"),
    "yarn": ("yarn", "--version"),
}
# asdf plugin names in `.tool-versions` (asdf-golang installs as `golang`).
_ALIASES = {"node": {"node", "nodejs"}, "rustc": {"rust", "rustc"}, "go": {"go", "golang"}}
_ACTIONS = {
    "node": ("actions/setup-node", "node-version"),
    "bun": ("oven-sh/setup-bun", "bun-version"),
    "python": ("actions/setup-python", "python-version"),
    "rustc": ("dtolnay/rust-toolchain", "toolchain"),
    "go": ("actions/setup-go", "go-version"),
    "pnpm": ("pnpm/action-setup", "version"),
}
# One-version files each runtime's version manager (and its setup-* action's
# `*-version-file` input) reads from the checkout root.
_DIRECT = {
    "node": (".nvmrc", ".node-version"),
    "bun": (".bun-version",),
    "python": (".python-version",),
    "go": (".go-version",),
}
_PIN = re.compile(r"v?(\d+(?:\.\d+){0,2}(?:-[A-Za-z0-9.]+)?)(?:\+[A-Za-z0-9.]+)?\Z")
_VERSION = re.compile(r"(?:^|\s)(?:v|go)?(\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?)(?=\s|$)")


def _read(root, relative):
    path = root / relative
    if not path.exists() and not path.is_symlink():
        return None
    if not path.resolve().is_relative_to(root) or not path.is_file():
        raise ValueError("a version source is outside the checkout or is not a file")
    if path.stat().st_size > 512 * 1024:
        raise ValueError("a version source is too large to check")
    return path.read_text(encoding="utf-8")


def _tool_versions(text, runtime):
    values = []
    for line in text.splitlines():
        words = line.split("#", 1)[0].split()
        if words and words[0] in _ALIASES.get(runtime, {runtime}):
            values.append(words[1] if len(words) == 2 else "")
    return values


def _file_pins(name, text, runtime):
    """The versions one version file records, read the way its tool reads it."""
    base = Path(name).name
    if base == ".tool-versions":
        return _tool_versions(text, runtime)
    if runtime == "rustc" and base in ("rust-toolchain", "rust-toolchain.toml"):
        # The legacy `rust-toolchain` may hold TOML or a bare toolchain name.
        if base.endswith(".toml") or "[" in text:
            return [_rust_channel(text)]
        return [text.strip()]
    if base in _DIRECT.get(runtime, ()):
        return [text.split("#", 1)[0].strip()]
    return [""]


def _workflow_pins(root, text, runtime):
    """Literal setup-action inputs for `runtime` in one workflow file.

    Steps are read with the skill's one step walker, so a `- name:` before
    `uses:`, a trailing comment, or a step inside a `parallel:` group is read
    like any other step. A `*-version-file` input is followed to the named file.
    """
    if runtime not in _ACTIONS:
        return []
    import yaml  # PyYAML is a stated requirement of the skill (SKILL.md)
    from workflow_steps import job_walk

    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ValueError("the selected workflow is not valid YAML") from None
    jobs = document.get("jobs") if isinstance(document, dict) else None
    if not isinstance(jobs, dict):
        raise ValueError("the selected workflow has no readable jobs")
    action, field = _ACTIONS[runtime]
    pins = []
    for job in jobs.values():
        walk = job_walk(job)
        if walk.malformed_groups:
            raise ValueError("the selected workflow has steps that could not be read")
        for step in walk.steps():
            uses = step.get("uses")
            name, _, ref = uses.partition("@") if isinstance(uses, str) else ("", "", "")
            if name != action:
                continue
            if runtime == "rustc" and _PIN.fullmatch(ref):
                pins.append(("setup action ref", ref))
            inputs = step.get("with")
            if inputs is None:
                continue
            if not isinstance(inputs, dict):
                pins.append(("setup action input", ""))
                continue
            if field in inputs:
                value = inputs[field]
                # GitHub reads an unquoted `3.10` as the number 3.1, as YAML does.
                literal = (isinstance(value, (str, int, float))
                           and not isinstance(value, bool))
                pins.append(("setup action input", str(value).strip() if literal else ""))
            elif field + "-file" in inputs:
                path = inputs[field + "-file"]
                if not isinstance(path, str) or "${{" in path or not path.strip():
                    pins.append(("setup action input", ""))
                    continue
                source = _read(root, path.strip())
                if source is None:
                    raise ValueError("a setup action names a version file that is missing")
                location = Path(path.strip()).as_posix()
                pins.extend((location, value) for value in _file_pins(location, source, runtime))
    return pins


def _rust_channel(text):
    """Read the literal channel in the toolchain table on Python 3.9 too."""
    section = ""
    channels = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line.startswith("["):
            section = line
        elif section == "[toolchain]" and re.match(r"channel\s*=", line):
            value = re.fullmatch(r"""channel\s*=\s*(['"])([A-Za-z0-9.-]+)\1""", line)
            channels.append(value[2] if value else "")
    return channels[0] if len(channels) == 1 else ""


def read_pins(root, runtime, workflow=None):
    pins = []
    for name in _DIRECT.get(runtime, ()):
        if (value := _read(root, name)) is not None:
            pins.extend((name, pin) for pin in _file_pins(name, value, runtime))
    if runtime == "rustc":
        # rustup: when both files exist in one directory, `rust-toolchain` is used.
        for name in ("rust-toolchain", "rust-toolchain.toml"):
            if (source := _read(root, name)) is not None:
                pins.extend((name, pin) for pin in _file_pins(name, source, runtime))
                break
    if runtime in {"bun", "npm", "pnpm", "yarn"} and (source := _read(root, "package.json")):
        package_manager = json.loads(source).get("packageManager", "")
        if isinstance(package_manager, str) and package_manager.startswith(runtime + "@"):
            pins.append(("package.json", package_manager.split("@", 1)[1]))
    if text := _read(root, ".tool-versions"):
        pins.extend((".tool-versions", pin) for pin in _tool_versions(text, runtime))
    if workflow:
        text = _read(root, workflow)
        if text is None:
            raise ValueError("the selected workflow is unavailable")
        pins.extend(_workflow_pins(root, text, runtime))

    normalized = []
    for location, value in pins:
        match = _PIN.fullmatch(value) if isinstance(value, str) else None
        if not match:
            raise ValueError(f"{location} has a computed or unsupported {runtime} version")
        normalized.append((location, match[1]))
    if not normalized:
        raise ValueError(f"no provable {runtime} version pin was found")
    return normalized


def _compatible(actual, expected):
    if "-" in actual or "-" in expected:
        return actual == expected
    return actual == expected or actual.startswith(expected + ".")


def verify(root, runtime, workflow=None):
    pins = read_pins(root, runtime, workflow)
    strongest = max(pins, key=lambda pin: len(pin[1]))[1]
    if any(not _compatible(strongest, expected) for _, expected in pins):
        raise ValueError(f"conflicting {runtime} version pins")
    # Inherited by the version command below, so that it never downloads anything.
    os.environ.update(RUSTUP_AUTO_INSTALL="0", COREPACK_ENABLE_NETWORK="0",
                      COREPACK_ENABLE_AUTO_PIN="0", npm_config_offline="true",
                      npm_config_manage_package_manager_versions="false", GOTOOLCHAIN="local")
    try:
        result = subprocess.run(_BINARIES[runtime], cwd=root, capture_output=True,
                                text=True, check=False, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError(f"the local {runtime} binary could not report its version") from None
    match = _VERSION.search(result.stdout)
    if result.returncode or not match:
        raise ValueError(f"the local {runtime} binary could not report its version")
    actual = match[1]
    for location, expected in pins:
        if not _compatible(actual, expected):
            raise ValueError(f"{location} requires {runtime} {expected}; local version is {actual}")
    return actual


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=Path.cwd(), type=Path)
    parser.add_argument("--workflow", help="Literal setup inputs in the selected workflow")
    parser.add_argument("runtime", choices=sorted(_BINARIES))
    args = parser.parse_args()
    try:
        version = verify(args.root.resolve(), args.runtime, args.workflow)
    except (json.JSONDecodeError, OSError, AttributeError, ImportError):
        parser.exit(1, "Local timing stopped: the runtime version sources could not be read.\n")
    except ValueError as problem:
        parser.exit(1, f"Local timing stopped: {problem}. "
                    "Use the pinned local version with the owner's approval, "
                    "or measure in CI after authorization.\n")
    print(f"Local {args.runtime} {version} matches the recorded pin.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
