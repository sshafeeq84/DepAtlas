"""Which repos of a whole account to scan.

`scan-all` can be pointed at a GitHub organisation (or user) or a CodeCommit
account instead of an explicit repo list. Listing is the easy part; the
filters decide what is worth scanning. Defaults skip what is almost never a
live service: archived repos, forks, disabled repos and empty ones.

    - github_org: acme
      include: ["svc-*", "*-service"]   # name patterns; default: every repo
      exclude_repos: [".github", "docs-*"]
      skip_archived: true               # default true
      skip_forks: true                  # default true
      pushed_within_days: 365           # default: no limit
      topics: [service]                 # keep repos with any of these topics
    - codecommit_account: true          # every repo in the region
      region: eu-west-1
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


@dataclass(frozen=True)
class RepoFilters:
    include: tuple[str, ...] = ("*",)
    exclude_repos: tuple[str, ...] = ()
    skip_archived: bool = True
    skip_forks: bool = True
    pushed_within_days: int | None = None
    topics: tuple[str, ...] = ()


def _str_list(value, key: str, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{where}: '{key}' must be a list of strings")
    return tuple(v for v in value if v.strip())


def _flag(value, default: bool, key: str, where: str) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{where}: '{key}' must be true or false")
    return value


def parse_filters(entry: dict, where: str) -> RepoFilters:
    """The filter settings of one org entry, validated."""
    days = entry.get("pushed_within_days")
    if days is not None and (isinstance(days, bool) or not isinstance(days, int) or days <= 0):
        raise ValueError(f"{where}: 'pushed_within_days' must be a positive whole number")
    return RepoFilters(
        include=_str_list(entry.get("include"), "include", where) or ("*",),
        exclude_repos=_str_list(entry.get("exclude_repos"), "exclude_repos", where),
        skip_archived=_flag(entry.get("skip_archived"), True, "skip_archived", where),
        skip_forks=_flag(entry.get("skip_forks"), True, "skip_forks", where),
        pushed_within_days=days,
        topics=tuple(t.lower() for t in _str_list(entry.get("topics"), "topics", where)),
    )


def _matches(name: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(name.lower(), p.lower()) for p in patterns)


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def filter_repos(
    repos: list[dict], filters: RepoFilters, now: datetime | None = None
) -> tuple[list[dict], list[tuple[str, str]]]:
    """(kept, skipped) where skipped is [(repo name, reason)]. Works on the
    dicts the connectors return; fields a source does not have (CodeCommit
    has no archived/fork/topics) are simply not filtered on.
    """
    now = now or datetime.now(timezone.utc)
    kept: list[dict] = []
    skipped: list[tuple[str, str]] = []
    for repo in sorted(repos, key=lambda r: r["name"].lower()):
        name = repo["name"]
        reason = None
        if not _matches(name, filters.include):
            reason = "not matched by include"
        elif _matches(name, filters.exclude_repos):
            reason = "in exclude_repos"
        elif repo.get("disabled"):
            reason = "disabled"
        elif filters.skip_archived and repo.get("archived"):
            reason = "archived"
        elif filters.skip_forks and repo.get("fork"):
            reason = "fork"
        elif repo.get("size") == 0:
            reason = "empty"
        elif filters.topics and not (
            {t.lower() for t in repo.get("topics") or []} & set(filters.topics)
        ):
            reason = "no matching topic"
        elif filters.pushed_within_days is not None:
            pushed = _parse_time(repo.get("pushed_at"))
            if pushed is not None and pushed < now - timedelta(days=filters.pushed_within_days):
                reason = f"not pushed in {filters.pushed_within_days} days"
        if reason:
            skipped.append((name, reason))
        else:
            kept.append(repo)
    return kept, skipped
