
from __future__ import annotations

import json
import re
import subprocess
from functools import lru_cache
from typing import Any

from config import (
    AUTH_ERROR_PATTERNS,
    PENDING_LOG_MARKERS,
    RATE_LIMIT_PATTERNS,
    RATE_LIMIT_RESET_PATTERN,
    REPO_NAME_PATTERN,
    SUBPROCESS_TIMEOUT,
    SUBPROCESS_TIMEOUT_EXTENDED,
    setup_logging,
)

logger = setup_logging(__name__)


class GitHubAPIError(RuntimeError):

    pass


class RateLimitError(GitHubAPIError):

    def __init__(self, message: str, reset_time: str | None = None):
        super().__init__(message)
        self.reset_time = reset_time


class AuthenticationError(GitHubAPIError):

    pass


class APITimeoutError(GitHubAPIError):

    pass


def _run_auth_check() -> bool:
    try:
        result = subprocess.run(
            ["gh", "auth", "status"],
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT,
        )
        logger.debug("gh auth status — returncode=%s", result.returncode)
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        logger.error("Timeout checking gh CLI authentication status")
        return False
    except FileNotFoundError:
        logger.error("gh CLI is not installed. Install from: https://cli.github.com/")
        return False


@lru_cache(maxsize=1)
def check_prereqs() -> bool:
    result = _run_auth_check()
    if not result:
        logger.error("gh CLI is not authenticated. Run: gh auth login")
    return result


def verify_auth_fresh() -> bool:
    result = _run_auth_check()
    if not result:
        logger.warning("GitHub authentication check failed")
    return result


def check_rate_limit_error(stderr: str) -> tuple[bool, str | None]:
    for pattern in RATE_LIMIT_PATTERNS:
        if pattern.search(stderr):
            reset_match = RATE_LIMIT_RESET_PATTERN.search(stderr)
            reset_time = reset_match.group(1) if reset_match else None
            return True, reset_time

    return False, None


def check_auth_error(stderr: str) -> bool:
    for pattern in AUTH_ERROR_PATTERNS:
        if pattern.search(stderr):
            return True
    return False


def run_graphql(
    query: str,
    variables: dict[str, Any] | None = None,
    timeout: int = SUBPROCESS_TIMEOUT,
) -> dict[str, Any]:
    request_body = {"query": query}
    if variables:
        request_body["variables"] = variables

    cmd = ["gh", "api", "graphql", "--input", "-"]

    try:
        result = subprocess.run(
            cmd,
            input=json.dumps(request_body),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        logger.debug(
            "gh api graphql — query=%s vars=%s, response %d bytes",
            query[:80].replace(chr(10), ' '),
            list(variables.keys()) if variables else [],
            len(result.stdout),
        )
    except subprocess.TimeoutExpired:
        msg = f"GraphQL query timed out after {timeout} seconds"
        logger.error(msg)
        raise APITimeoutError(msg)

    if result.returncode != 0:
        is_rate_limited, reset_time = check_rate_limit_error(result.stderr)
        if is_rate_limited:
            msg = "GitHub API rate limit exceeded."
            if reset_time:
                msg += f" Resets at: {reset_time}"
            msg += " Please wait and try again."
            logger.warning(msg)
            raise RateLimitError(msg, reset_time)

        if check_auth_error(result.stderr):
            msg = (
                "GitHub authentication failed or token expired. "
                "Please run 'gh auth login' to re-authenticate."
            )
            logger.error(msg)
            raise AuthenticationError(msg)

        logger.error(f"GraphQL query failed: {result.stderr}")
        raise GitHubAPIError(f"GraphQL query failed: {result.stderr}")

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse GraphQL response: {e}")
        raise GitHubAPIError(
            f"Failed to parse GraphQL response: {e}\nRaw: {result.stdout}"
        )


def run_gh_api(
    endpoint: str,
    method: str = "GET",
    fields: dict[str, str] | None = None,
    jq_filter: str | None = None,
    paginate: bool = False,
    timeout: int = SUBPROCESS_TIMEOUT,
    quiet_not_found: bool = False,
    quiet_forbidden: bool = False,
    hostname: str | None = None,
) -> str:
    cmd = ["gh", "api", endpoint]

    if hostname:
        cmd.extend(["--hostname", hostname])

    if method != "GET":
        cmd.extend(["-X", method])

    if paginate:
        cmd.append("--paginate")

    if fields:
        for key, value in fields.items():
            cmd.extend(["-f", f"{key}={value}"])

    if jq_filter:
        cmd.extend(["-q", jq_filter])

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        logger.debug(
            "gh api %s — exit=%s, response %d bytes",
            endpoint,
            result.returncode,
            len(result.stdout),
        )
    except subprocess.TimeoutExpired:
        msg = f"API call to {endpoint} timed out after {timeout}s"
        logger.error(msg)
        raise APITimeoutError(msg)

    if result.returncode != 0:
        stderr = result.stderr

        is_rate_limited, reset_time = check_rate_limit_error(stderr)
        if is_rate_limited:
            msg = "GitHub API rate limit exceeded."
            if reset_time:
                msg += f" Resets at: {reset_time}"
            msg += " Please wait and try again."
            logger.warning(msg)
            raise RateLimitError(msg, reset_time)

        if check_auth_error(stderr):
            msg = (
                "GitHub authentication failed or token expired. "
                "Please run 'gh auth login' to re-authenticate."
            )
            logger.error(msg)
            raise AuthenticationError(msg)

        is_not_found = "HTTP 404" in stderr or "Not Found" in stderr
        if quiet_not_found and is_not_found:
            logger.debug(f"API call to {endpoint} returned 404: {stderr}")
        elif quiet_forbidden and "HTTP 403" in stderr:
            why = _forbidden_class(stderr)
            if why == "permission":
                logger.info(f"API call to {endpoint} returned 403 (expected "
                            "without access; reported as unmeasured)")
            else:
                logger.warning(f"API call to {endpoint} returned 403 ({why}); "
                               "reported as unmeasured")
        else:
            logger.error(f"API call to {endpoint} failed: {stderr}")
        raise GitHubAPIError(f"API call failed: {stderr}")

    return result.stdout


def _forbidden_class(stderr: str) -> str:
    if "SAML" in stderr:
        return "SAML SSO enforcement"
    if "IP allow list" in stderr:
        return "IP allow list"
    if re.search(r"admin rights|permission|not accessible", stderr):
        return "permission"
    return "unrecognised 403"


def run_gh_raw(
    args: list[str],
    timeout: int = SUBPROCESS_TIMEOUT_EXTENDED,
) -> tuple[int, bytes, str]:
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            timeout=timeout,
        )
        logger.debug(
            "gh %s — exit=%s, response %d bytes",
            " ".join(args)[:80],
            proc.returncode,
            len(proc.stdout),
        )
        return proc.returncode, proc.stdout, proc.stderr.decode(errors="replace")
    except subprocess.TimeoutExpired:
        logger.error(f"gh command timed out after {timeout}s: {' '.join(args)}")
        return -1, b"", f"Timeout after {timeout} seconds"


def is_zip_payload(data: bytes) -> bool:
    return data.startswith(b"PK")


def is_log_pending(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in PENDING_LOG_MARKERS)


def validate_repo_format(repo: str) -> tuple[bool, str]:
    if "/" not in repo:
        return False, "Repository must be in 'owner/repo' format (missing '/')"

    parts = repo.split("/")
    if len(parts) != 2:
        return False, f"Repository must be in 'owner/repo' format (found {len(parts)} parts separated by '/')"

    owner, name = parts

    if not owner:
        return False, "Repository owner cannot be empty"

    if not name:
        return False, "Repository name cannot be empty"

    if not REPO_NAME_PATTERN.match(owner):
        return False, f"Invalid owner name '{owner}': must contain only letters, numbers, dashes, underscores, or dots"

    if not REPO_NAME_PATTERN.match(name):
        return False, f"Invalid repository name '{name}': must contain only letters, numbers, dashes, underscores, or dots"

    return True, ""


def check_repo_is_org(owner: str, repo: str) -> tuple[bool, str]:
    stdout = run_gh_api(f"repos/{owner}/{repo}", jq_filter=".owner.type")
    owner_type = stdout.strip().strip('"')
    if not owner_type:
        raise GitHubAPIError(
            f"Could not determine owner type for {owner}/{repo}. "
            "The API returned an empty response."
        )
    return owner_type == "Organization", owner_type


def normalize_line_endings(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n")
