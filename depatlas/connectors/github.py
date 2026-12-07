"""GitHub connector (SPEC.pdf section 4.1, "Code store connectors": GitHub).

Downloads a repository's contents via the GitHub REST API's zipball
endpoint and extracts them into a local cache directory, so the existing
language parsers can run against the result unchanged -- this connector's
only job is "get the code onto disk," matching the "Repository Fetcher
(clone / stream / cache layer)" box in SPEC.pdf's architecture diagram.

Deliberately uses the REST API + zip download rather than shelling out to
`git clone`, so this project has no dependency on git being installed or
on PATH -- the same "keep runtime dependencies minimal" principle behind
choosing tree-sitter over a Node-based JS parser.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import zipfile
from pathlib import Path

import requests

from depatlas.gitinfo import write_sha

GITHUB_API_BASE = "https://api.github.com"
TOKEN_ENV_VAR = "DEPATLAS_GITHUB_TOKEN"


class GitHubConnectorError(Exception):
    """Raised when the GitHub API can't be reached or returns an error."""


def _auth_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def get_token() -> str:
    """Read the GitHub token from the environment (SPEC.pdf section 9's
    config convention: token_env: DEPATLAS_GITHUB_TOKEN). Never accepts
    a token as a CLI argument or writes one to disk (SPEC.pdf section 12:
    "Auth credential storage: Environment variables only -- never
    written to disk").
    """
    token = os.environ.get(TOKEN_ENV_VAR)
    if not token:
        raise GitHubConnectorError(
            f"No GitHub token found. Set the {TOKEN_ENV_VAR} environment variable."
        )
    return token


def fetch_repo(owner: str, repo: str, token: str, cache_dir: Path, ref: str = "HEAD") -> Path:
    """Download `owner/repo` at `ref` (default: the repo's default branch)
    as a zip via the GitHub API, extract it under cache_dir, and return
    the path to the extracted repo's root directory.

    Re-downloads and overwrites the cached copy on every call -- there's
    no partial-update/diff logic here, matching the "one-time setup,
    always current" spirit from SPEC.pdf's vision: each scan should
    reflect the current remote state, not a possibly-stale local cache.
    """
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/zipball/{ref}"

    try:
        response = requests.get(url, headers=_auth_headers(token), timeout=30)
    except requests.RequestException as exc:
        raise GitHubConnectorError(f"Failed to reach GitHub API: {exc}") from exc

    if response.status_code == 404:
        raise GitHubConnectorError(f"Repo '{owner}/{repo}' not found (or token lacks access).")
    if response.status_code == 401:
        raise GitHubConnectorError("GitHub token is invalid or expired.")
    if response.status_code != 200:
        raise GitHubConnectorError(
            f"GitHub API returned {response.status_code} for {owner}/{repo}: {response.text[:200]}"
        )

    extract_root = Path(cache_dir) / f"{owner}__{repo}"
    # Start from an empty folder every time. GitHub's wrapper folder is
    # named after the commit SHA, so without this each new commit would
    # leave an extra sibling folder behind -- and scans of different
    # commits would get different paths, which silently breaks diffs.
    if extract_root.exists():
        shutil.rmtree(extract_root)
    extract_root.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
        zf.extractall(extract_root)
        # GitHub archives carry the full commit SHA in the zip comment (as
        # `git archive` does). Use it when it looks like one; otherwise fall
        # back to the short SHA in the wrapper folder's name.
        comment = zf.comment.decode("ascii", errors="ignore").strip()
        full_sha = comment if re.fullmatch(r"[0-9a-f]{40}", comment) else None

    # GitHub's zipball wraps everything in a single top-level folder
    # named like "owner-repo-<short-sha>" -- resolve down into it so
    # callers get the actual repo root, not the wrapper folder.
    inner_dirs = [p for p in extract_root.iterdir() if p.is_dir()]
    if len(inner_dirs) == 1:
        # Rename the SHA-named wrapper to a stable name so the same repo
        # always has the same path across commits (edge identity in the
        # diff engine includes the file path).
        # The wrapper is named "owner-repo-<short sha>"; keep the SHA.
        sha = full_sha or inner_dirs[0].name.rsplit("-", 1)[-1]
        stable = extract_root / repo
        if inner_dirs[0] != stable:
            inner_dirs[0].rename(stable)
        write_sha(stable, sha)
        return stable
    write_sha(extract_root, full_sha)  # recorded (possibly empty), never inherited
    return extract_root


# Safety bound for listing: 100 repos per page x this many pages.
MAX_LIST_PAGES = 100


def _get_pages(
    url: str, params: dict | None, token: str, owner: str, missing_ok: bool = False
) -> list[dict] | None:
    """All pages of a listing. Returns None when the first page is a 404 and
    `missing_ok` is set (the caller then tries something else)."""
    results: list[dict] = []
    for _ in range(MAX_LIST_PAGES):
        try:
            response = requests.get(url, headers=_auth_headers(token), params=params, timeout=30)
        except requests.RequestException as exc:
            raise GitHubConnectorError(f"Failed to reach GitHub API: {exc}") from exc
        if response.status_code == 404 and missing_ok and not results:
            return None
        if response.status_code == 401:
            raise GitHubConnectorError("GitHub token is invalid or expired.")
        if response.status_code == 403:
            raise GitHubConnectorError(
                f"GitHub refused to list '{owner}' (rate limit, or the token lacks access): "
                f"{response.text[:200]}"
            )
        if response.status_code == 404:
            raise GitHubConnectorError(f"'{owner}' not found (or token lacks access).")
        if response.status_code != 200:
            raise GitHubConnectorError(
                f"GitHub API returned {response.status_code} listing {owner}: {response.text[:200]}"
            )
        results.extend(response.json())
        next_url = response.links.get("next", {}).get("url")
        if not next_url:
            return results
        url, params = next_url, None  # the next link already carries the query
    raise GitHubConnectorError(
        f"'{owner}' has more than {MAX_LIST_PAGES * 100} repos; list them explicitly instead."
    )


def _token_login(token: str) -> str | None:
    """The login the token belongs to, or None if GitHub will not say."""
    try:
        response = requests.get(f"{GITHUB_API_BASE}/user", headers=_auth_headers(token), timeout=30)
    except requests.RequestException as exc:
        raise GitHubConnectorError(f"Failed to reach GitHub API: {exc}") from exc
    if response.status_code == 401:
        raise GitHubConnectorError("GitHub token is invalid or expired.")
    if response.status_code != 200:
        return None
    data = response.json()
    login = data.get("login") if isinstance(data, dict) else None
    return login if isinstance(login, str) else None


def list_repos(owner: str, token: str, notes: list[str] | None = None) -> list[dict]:
    """Every repo of a GitHub organisation or user, as the API describes them:
    name, full_name, archived, fork, disabled, size, pushed_at, topics, private.

    - An organisation: every repo the token can see, private ones included.
    - The user the token belongs to: the repos they own, private ones included
      (GitHub's public listing for a user would leave those out).
    - Any other user: public repos only, and a line is added to `notes`.

    Follows pagination. Repos the token cannot see are simply not listed, so a
    short list can mean missing access rather than missing repos.
    """
    if notes is None:
        notes = []
    repos = _get_pages(
        f"{GITHUB_API_BASE}/orgs/{owner}/repos", {"per_page": 100, "type": "all"}, token, owner, missing_ok=True
    )
    if repos is not None:
        return repos
    login = _token_login(token)
    if login and login.lower() == owner.lower():
        return _get_pages(
            f"{GITHUB_API_BASE}/user/repos", {"per_page": 100, "affiliation": "owner"}, token, owner
        ) or []
    if login:
        notes.append(
            f"'{owner}' is a user account and the token belongs to '{login}', so only {owner}'s "
            "public repos are listed."
        )
    else:
        notes.append(
            f"'{owner}' is a user account and GitHub did not say whose token this is, so only "
            f"{owner}'s public repos are listed; private repos need a token that belongs to {owner}."
        )
    return _get_pages(
        f"{GITHUB_API_BASE}/users/{owner}/repos", {"per_page": 100, "type": "owner"}, token, owner
    ) or []
