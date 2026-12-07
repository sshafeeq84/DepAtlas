"""`depatlas scan-all`: scan many repos into one graph.

The config file lists the repos (YAML):

    repos:
      - github: acme/payments
      - github: acme/orders
        ref: main                  # default: the repo's default branch
        name: orders-service       # default: inferred from the code
        team: "@acme/orders-team"  # used when CODEOWNERS gives no team
        language: [java]           # default: detected
        exclude: [legacy/]         # optional; skipped in this repo only
      - path: ./services/*         # local folders; a glob is one service each
      - codecommit: billing
        region: eu-west-1
      - github_org: acme           # every repo of an organisation (or user), filtered
        exclude_repos: [docs-*]    # see orgdiscovery.py for the filters
      - codecommit_account: true   # every repo in the region
        region: eu-west-1
    ownership_manifest: teams.yaml # optional depatlas.yaml (name -> team)
    exclude: ["generated/", "*.pb.java"]   # optional; skipped in every repo
    cache_dir: .depatlas/cache     # optional

It runs in two passes, because a repo can only be linked to the others once
all of them are known: first every repo is fetched and described (name and
import names -> the registry), then each is scanned against the registry
of all the others. One bad repo does not stop the rest; failures are
collected and reported.
"""

from __future__ import annotations

import glob
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import yaml

from depatlas.connectors.codecommit import fetch_repo as fetch_codecommit_repo
from depatlas.connectors.codecommit import list_repos as list_codecommit_repos
from depatlas.connectors.codecommit import get_client as get_codecommit_client
from depatlas.connectors.github import fetch_repo as fetch_github_repo
from depatlas.connectors.github import get_token
from depatlas.connectors.github import list_repos as list_github_repos
from depatlas.discovery import (
    DiscoveredService,
    build_manifest,
    describe_service,
    find_codeowners,
)
from depatlas.orgdiscovery import RepoFilters, filter_repos, parse_filters
from depatlas.ownership.manifest import parse_ownership_manifest
from depatlas.workflow import resolve_languages, run_scan


@dataclass
class OrgRepo:
    label: str  # how the user wrote it, for messages
    kind: str  # github | codecommit | path
    target: str
    ref: str = "HEAD"
    region: str = "us-east-1"
    name: str | None = None
    team: str | None = None
    languages: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    filters: RepoFilters | None = None  # set on github_org / codecommit_account entries


ORG_KINDS = ("github_org", "codecommit_account")


@dataclass
class OrgScanReport:
    scanned: list[dict] = field(default_factory=list)  # {"name","repo","edges"}
    failures: list[tuple[str, str]] = field(default_factory=list)  # (label, reason)
    registry: list[dict] = field(default_factory=list)
    listed: list[str] = field(default_factory=list)  # repos found by org entries
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (repo, why it was filtered out)
    without_ownership: list[str] = field(default_factory=list)  # no CODEOWNERS and no team
    notes: list[str] = field(default_factory=list)  # things to know about how repos were listed


def _exclude_list(value, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{where}: 'exclude' must be a list of path patterns")
    return tuple(v for v in value if v.strip())


def load_org_config(path: Path) -> tuple[list[OrgRepo], dict]:
    """The repos and settings in a scan-all config file."""
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"Could not read {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("repos"), list) or not data["repos"]:
        raise ValueError(f"{path} must have a non-empty 'repos:' list")

    repos: list[OrgRepo] = []
    base = Path(path).resolve().parent
    for index, entry in enumerate(data["repos"], start=1):
        where = f"{path}, repos entry {index}"
        if not isinstance(entry, dict):
            raise ValueError(f"{where}: expected a mapping like '- github: owner/repo'")
        kinds = [k for k in ("github", "codecommit", "path", *ORG_KINDS) if k in entry]
        if len(kinds) != 1:
            raise ValueError(
                f"{where}: give exactly one of github, codecommit, path, github_org or codecommit_account"
            )
        kind = kinds[0]
        target = "account" if kind == "codecommit_account" else str(entry[kind])
        if kind == "github_org" and ("/" in target or not target.strip()):
            raise ValueError(f"{where}: github_org must be an account name like 'acme', got '{target}'")
        if kind in ORG_KINDS and entry.get("name"):
            raise ValueError(f"{where}: 'name' cannot be used with {kind} (it covers many repos)")
        if kind == "codecommit_account" and entry[kind] in (False, None):
            raise ValueError(f"{where}: codecommit_account must be true")
        if kind == "github" and "/" not in target:
            raise ValueError(f"{where}: github must be 'owner/repo', got '{target}'")
        language = entry.get("language") or []
        if isinstance(language, str):
            language = [language]
        repo_exclude = _exclude_list(entry.get("exclude"), where)
        common = dict(
            exclude=repo_exclude,
            ref=str(entry.get("ref", "HEAD")),
            region=str(entry.get("region", "us-east-1")),
            name=entry.get("name"),
            team=entry.get("team"),
            languages=tuple(language),
        )
        if kind == "path":
            pattern = target if Path(target).is_absolute() else str(base / target)
            matches = sorted(Path(m) for m in glob.glob(pattern) if Path(m).is_dir())
            if not matches:
                raise ValueError(f"{where}: no folder matches '{target}'")
            if common["name"] and len(matches) > 1:
                raise ValueError(f"{where}: 'name' cannot be used with a pattern matching several folders")
            for match in matches:
                repos.append(OrgRepo(label=f"path:{match}", kind="path", target=str(match), **common))
        elif kind in ORG_KINDS:
            label = f"github_org:{target}" if kind == "github_org" else f"codecommit_account:{common['region']}"
            repos.append(
                OrgRepo(label=label, kind=kind, target=target, filters=parse_filters(entry, where), **common)
            )
        else:
            repos.append(OrgRepo(label=f"{kind}:{target}", kind=kind, target=target, **common))

    settings = {
        "exclude": _exclude_list(data.get("exclude"), str(path)),
        "ownership_manifest": (
            str(base / data["ownership_manifest"]) if data.get("ownership_manifest") else None
        ),
        "cache_dir": str(base / data["cache_dir"]) if data.get("cache_dir") else None,
    }
    return repos, settings


def _codecommit_client(state: dict, region: str):
    if ("cc", region) not in state:  # one client per region, not one per repo
        state[("cc", region)] = get_codecommit_client(region)
    return state[("cc", region)]


def expand_orgs(
    repos: list[OrgRepo],
    state: dict,
    log: Callable[[str], None],
    notes_out: list[str] | None = None,
) -> tuple[list[OrgRepo], list[tuple[str, str]], list[tuple[str, str]]]:
    """Replace each github_org / codecommit_account entry with the repos it
    lists, after filtering. Returns (repos, failures, skipped). A repo that is
    also listed explicitly (or by an earlier org entry) is scanned once, with
    the explicit settings.
    """
    seen = {(r.kind, r.target.lower()) for r in repos if r.kind in ("github", "codecommit")}
    out: list[OrgRepo] = []
    failures: list[tuple[str, str]] = []
    skipped: list[tuple[str, str]] = []
    for repo in repos:
        if repo.kind not in ORG_KINDS:
            out.append(repo)
            continue
        try:
            log(f"Listing {repo.label}...")
            if repo.kind == "github_org":
                state.setdefault("token", get_token())
                notes: list[str] = []
                listed = list_github_repos(repo.target, state["token"], notes)
                for note in notes:
                    log(f"  note: {note}")
                    if notes_out is not None:
                        notes_out.append(note)
                kind = "github"
            else:
                listed = list_codecommit_repos(_codecommit_client(state, repo.region))
                kind = "codecommit"
            kept, dropped = filter_repos(listed, repo.filters or RepoFilters())
            skipped.extend((f"{repo.label}/{name}", why) for name, why in dropped)
            added = 0
            for item in kept:
                target = item.get("full_name") or item["name"]
                if (kind, target.lower()) in seen:
                    continue
                seen.add((kind, target.lower()))
                out.append(
                    OrgRepo(
                        label=f"{kind}:{target}", kind=kind, target=target, ref=repo.ref,
                        region=repo.region, team=repo.team, languages=repo.languages,
                        exclude=repo.exclude,
                    )
                )
                added += 1
            log(f"  {added} repo(s) to scan, {len(dropped)} filtered out")
        except Exception as exc:  # a failed listing means an incomplete graph: report it
            failures.append((repo.label, str(exc)))
            log(f"  failed: {exc}")
    return out, failures, skipped


def _fetch(repo: OrgRepo, cache_dir: Path, state: dict) -> tuple[Path, str]:
    """(local folder, stable repo key) for a repo, downloading if remote."""
    if repo.kind == "path":
        path = Path(repo.target).resolve()
        return path, str(path)
    if repo.kind == "github":
        state.setdefault("token", get_token())
        owner, name = repo.target.split("/", 1)
        return fetch_github_repo(owner, name, state["token"], cache_dir, repo.ref), f"github:{repo.target}"
    client = _codecommit_client(state, repo.region)
    specifier = repo.ref if repo.ref != "HEAD" else ""
    return fetch_codecommit_repo(repo.target, client, cache_dir, specifier), f"codecommit:{repo.target}"


def scan_all(
    config_path: Path,
    db_path: Path,
    parsers: dict,
    extractors: dict,
    cache_dir: Path | None = None,
    log: Callable[[str], None] = lambda message: None,
    list_only: bool = False,
) -> OrgScanReport:
    repos, settings = load_org_config(config_path)
    cache = cache_dir or (Path(settings["cache_dir"]) if settings["cache_dir"] else Path(".depatlas/cache"))
    org_teams = (
        parse_ownership_manifest(Path(settings["ownership_manifest"]))
        if settings["ownership_manifest"]
        else {}
    )
    report = OrgScanReport()
    state: dict = {}

    repos, listing_failures, report.skipped = expand_orgs(repos, state, log, report.notes)
    report.failures.extend(listing_failures)
    if list_only:  # show what would be scanned; fetch nothing
        report.listed = [r.label for r in repos]
        return report

    # Pass 1: fetch and describe every repo.
    fetched: list[tuple[OrgRepo, Path, str, DiscoveredService]] = []
    used_names: dict[str, str] = {}
    for repo in repos:
        try:
            log(f"Fetching {repo.label}...")
            path, key = _fetch(repo, cache, state)
            service = describe_service(path, name=repo.name, exclude=settings["exclude"] + repo.exclude)
            service.path = key
            if service.name in used_names:
                raise ValueError(
                    f"service name '{service.name}' is already used by {used_names[service.name]}; "
                    "set 'name:' for one of them in the config"
                )
            used_names[service.name] = repo.label
            fetched.append((repo, path, key, service))
        except Exception as exc:  # one bad repo must not stop the others
            report.failures.append((repo.label, str(exc)))
            log(f"  failed: {exc}")
    report.registry = [service.to_dict() for *_, service in fetched]

    # Pass 2: scan each against all the others.
    for repo, path, key, service in fetched:
        try:
            known_services, known_endpoints, warnings = build_manifest(service.name, report.registry)
            for warning in warnings:
                log(f"warning: {service.name}: {warning}")
            teams = dict(org_teams)
            if repo.team:
                teams[service.name] = repo.team
            codeowners = find_codeowners(path)
            languages = resolve_languages(path, repo.languages, parsers, lambda m: None)
            result = run_scan(
                path,
                key,
                known_services,
                known_endpoints,
                languages,
                parsers,
                extractors,
                db_path,
                codeowners_path=codeowners,
                manifest_teams=teams or None,
                ownership_inputs_supplied=bool(codeowners or service.name in teams),
                alerts_enabled=False,
                exclude=settings["exclude"] + repo.exclude,
            )
            if not (codeowners or service.name in teams):
                report.without_ownership.append(service.name)
            report.scanned.append({"name": service.name, "repo": key, "edges": len(result.edges)})
            log(f"Scanned {service.name}: {len(result.edges)} edge(s)")
        except Exception as exc:
            report.failures.append((repo.label, str(exc)))
            log(f"  failed to scan {repo.label}: {exc}")
    return report
