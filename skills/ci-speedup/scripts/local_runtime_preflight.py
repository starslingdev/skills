"""Check a checkout's runtime pin before collecting local test timings."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess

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
_ALIASES = {"node": {"node", "nodejs"}, "rustc": {"rust", "rustc"}}
_ACTIONS = {
    "node": ("actions/setup-node", "node-version"),
    "bun": ("oven-sh/setup-bun", "bun-version"),
    "python": ("actions/setup-python", "python-version"),
    "rustc": ("dtolnay/rust-toolchain", "toolchain"),
    "go": ("actions/setup-go", "go-version"),
    "pnpm": ("pnpm/action-setup", "version"),
}
_PIN = re.compile(r"v?(\d+(?:\.\d+){0,2}(?:-[A-Za-z0-9.]+)?)(?:\+[A-Za-z0-9.]+)?\Z")
_VERSION = re.compile(r"(?:^|\s)(?:v|go)?(\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?)(?=\s|$)")
_USES = re.compile(r"^(\s*)-\s*uses:\s*['\"]?([^\s'\"]+)['\"]?\s*$")


def _read(root, relative):
    path = root / relative
    if not path.exists() and not path.is_symlink():
        return None
    if not path.resolve().is_relative_to(root) or not path.is_file():
        raise ValueError("a version source is outside the checkout or is not a file")
    if path.stat().st_size > 512 * 1024:
        raise ValueError("a version source is too large to check")
    return path.read_text(encoding="utf-8")


def _workflow_pins(text, runtime):
    if runtime not in _ACTIONS:
        return []
    action, field = _ACTIONS[runtime]
    entry = None
    values = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if match := _USES.fullmatch(line):
            name, _, ref = match[2].partition("@")
            entry = len(match[1]) if name == action else None
            if entry is not None and runtime == "rustc" and _PIN.fullmatch(ref):
                values.append(ref)
            continue
        indent = len(line) - len(line.lstrip())
        if entry is not None and indent <= entry:
            entry = None
        if entry is not None:
            key, _, value = line.strip().partition(":")
            if key == field:
                values.append(value.split(" #", 1)[0].strip().strip("'\""))
            elif key in (field + "-file", "with") and value.strip():
                values.append("")
    return values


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
    direct = {"node": ".nvmrc", "bun": ".bun-version"}
    if runtime in direct and (value := _read(root, direct[runtime])) is not None:
        pins.append((direct[runtime], value.split("#", 1)[0].strip()))
    if runtime == "rustc" and (source := _read(root, "rust-toolchain.toml")) is not None:
        pins.append(("rust-toolchain.toml", _rust_channel(source)))
    if runtime in {"bun", "npm", "pnpm", "yarn"} and (source := _read(root, "package.json")):
        package_manager = json.loads(source).get("packageManager", "")
        if isinstance(package_manager, str) and package_manager.startswith(runtime + "@"):
            pins.append(("package.json", package_manager.split("@", 1)[1]))
    if text := _read(root, ".tool-versions"):
        for line in text.splitlines():
            words = line.split("#", 1)[0].split()
            if words and words[0] in _ALIASES.get(runtime, {runtime}):
                pins.append((".tool-versions", words[1] if len(words) == 2 else ""))
    if workflow:
        text = _read(root, workflow)
        if text is None:
            raise ValueError("the selected workflow is unavailable")
        pins.extend(("setup action input", value) for value in _workflow_pins(text, runtime))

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
    env = dict(os.environ, RUSTUP_AUTO_INSTALL="0", COREPACK_ENABLE_NETWORK="0",
               COREPACK_ENABLE_AUTO_PIN="0", npm_config_offline="true",
               npm_config_manage_package_manager_versions="false", GOTOOLCHAIN="local")
    try:
        result = subprocess.run(_BINARIES[runtime], cwd=root, env=env, capture_output=True,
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
    except (json.JSONDecodeError, OSError, AttributeError):
        parser.exit(1, "Local timing stopped: the runtime version sources could not be read.\n")
    except ValueError as problem:
        parser.exit(1, f"Local timing stopped: {problem}. "
                    "Use the pinned local version with the owner's approval, "
                    "or measure in CI after authorization.\n")
    print(f"Local {args.runtime} {version} matches the recorded pin.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
