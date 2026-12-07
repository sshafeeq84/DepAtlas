"""scan-all over a whole account: listing, filters, expansion, --list-only."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests
from click.testing import CliRunner

from depatlas.cli.main import PARSERS, SIGNATURE_EXTRACTORS, cli
from depatlas.connectors import codecommit as cc
from depatlas.connectors import github as gh
from depatlas.orgdiscovery import RepoFilters, filter_repos, parse_filters
from depatlas.orgscan import load_org_config, scan_all

NOW = datetime(2026, 11, 25, tzinfo=timezone.utc)


def _repo(name, **kw):
    return {"name": name, "full_name": f"acme/{name}", "size": 10, **kw}


# ---- filters ----


def test_defaults_skip_archived_forks_disabled_and_empty():
    repos = [
        _repo("live"), _repo("old", archived=True), _repo("fork", fork=True),
        _repo("off", disabled=True), _repo("empty", size=0),
    ]
    kept, skipped = filter_repos(repos, RepoFilters(), NOW)
    assert [r["name"] for r in kept] == ["live"]
    assert dict(skipped) == {"old": "archived", "fork": "fork", "off": "disabled", "empty": "empty"}


def test_include_exclude_topics_and_recency():
    old = (NOW - timedelta(days=400)).isoformat()
    new = (NOW - timedelta(days=5)).isoformat()
    repos = [
        _repo("svc-a", topics=["service"], pushed_at=new),
        _repo("svc-b", topics=["lib"], pushed_at=new),
        _repo("svc-c", topics=["service"], pushed_at=old.replace("+00:00", "Z")),
        _repo("docs-site", topics=["service"], pushed_at=new),
        _repo("tool", topics=["service"], pushed_at=new),
    ]
    f = RepoFilters(include=("svc-*", "docs-*"), exclude_repos=("docs-*",), topics=("service",), pushed_within_days=365)
    kept, skipped = filter_repos(repos, f, NOW)
    assert [r["name"] for r in kept] == ["svc-a"]
    reasons = dict(skipped)
    assert reasons["svc-b"] == "no matching topic"
    assert reasons["svc-c"].startswith("not pushed in")
    assert reasons["docs-site"] == "in exclude_repos"
    assert reasons["tool"] == "not matched by include"


def test_include_is_case_insensitive_and_archived_can_be_kept():
    kept, _ = filter_repos([_repo("Payments", archived=True)], RepoFilters(include=("payments",), skip_archived=False), NOW)
    assert len(kept) == 1


@pytest.mark.parametrize(
    "entry",
    [{"include": 5}, {"skip_forks": "yes"}, {"pushed_within_days": 0}, {"pushed_within_days": "30"}, {"topics": [1]}],
)
def test_bad_filters_are_rejected(entry):
    with pytest.raises(ValueError):
        parse_filters(entry, "cfg")


# ---- connectors ----


class _Resp:
    def __init__(self, status=200, data=None, next_url=None, text=""):
        self.status_code, self._data, self.text = status, data or [], text
        self.links = {"next": {"url": next_url}} if next_url else {}
        self.content = b""

    def json(self):
        return self._data


def test_github_list_follows_pagination(monkeypatch):
    pages = {
        "https://api.github.com/orgs/acme/repos": _Resp(data=[{"name": "a"}], next_url="https://api.github.com/p2"),
        "https://api.github.com/p2": _Resp(data=[{"name": "b"}]),
    }
    monkeypatch.setattr(requests, "get", lambda url, headers=None, params=None, timeout=None: pages[url])
    assert [r["name"] for r in gh.list_repos("acme", "t")] == ["a", "b"]


def test_github_list_falls_back_to_a_user(monkeypatch):
    def fake(url, headers=None, params=None, timeout=None):
        return _Resp(404) if "/orgs/" in url else _Resp(data=[{"name": "mine"}])

    monkeypatch.setattr(requests, "get", fake)
    assert [r["name"] for r in gh.list_repos("someone", "t")] == ["mine"]


@pytest.mark.parametrize("status,words", [(401, "invalid"), (403, "refused"), (500, "500")])
def test_github_list_errors_are_clear(monkeypatch, status, words):
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(status, text="x"))
    with pytest.raises(gh.GitHubConnectorError, match=words):
        gh.list_repos("acme", "t")


def test_github_list_unknown_account(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(404))
    with pytest.raises(gh.GitHubConnectorError, match="not found"):
        gh.list_repos("ghost", "t")


def test_codecommit_list():
    class Paginator:
        def paginate(self):
            yield {"repositories": [{"repositoryName": "a"}]}
            yield {"repositories": [{"repositoryName": "b"}]}

    class Client:
        def get_paginator(self, op):
            assert op == "list_repositories"
            return Paginator()

    assert cc.list_repos(Client()) == [{"name": "a"}, {"name": "b"}]


# ---- config ----


def _cfg(tmp_path, body):
    p = tmp_path / "org.yaml"
    p.write_text(body)
    return p


def test_org_entries_load(tmp_path):
    repos, _ = load_org_config(_cfg(tmp_path, """
repos:
  - github_org: acme
    exclude_repos: [docs-*]
    team: "@acme/all"
  - codecommit_account: true
    region: eu-west-1
"""))
    assert [(r.kind, r.target) for r in repos] == [("github_org", "acme"), ("codecommit_account", "account")]
    assert repos[0].filters.exclude_repos == ("docs-*",) and repos[0].team == "@acme/all"
    assert repos[1].label == "codecommit_account:eu-west-1"


@pytest.mark.parametrize(
    "body,match",
    [
        ("repos:\n  - github_org: acme/x\n", "account name"),
        ("repos:\n  - github_org: acme\n    name: foo\n", "name"),
        ("repos:\n  - github_org: acme\n    github: a/b\n", "exactly one"),
        ("repos:\n  - codecommit_account: false\n", "must be true"),
        ("repos:\n  - github_org: acme\n    skip_forks: maybe\n", "skip_forks"),
    ],
)
def test_bad_org_entries(tmp_path, body, match):
    with pytest.raises(ValueError, match=match):
        load_org_config(_cfg(tmp_path, body))


# ---- end to end through the real connectors, with a faked GitHub ----


def _zip(wrapper, files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(f"{wrapper}/{name}", text)
        zf.comment = b"c" * 40
    return buf.getvalue()


ARCHIVES = {
    "acme/auth": _zip("acme-auth-abc1234", {
        "pyproject.toml": '[project]\nname = "auth-service"\n',
        "auth_lib/__init__.py": "",
        "auth_lib/m.py": "def login(u):\n    return u\n",
    }),
    "acme/pay": _zip("acme-pay-abc1234", {
        "pyproject.toml": '[project]\nname = "pay-service"\n',
        "pay_app/__init__.py": "",
        "pay_app/m.py": "import auth_lib\n",
        ".github/CODEOWNERS": "* @acme/payments\n",
    }),
}
LISTING = [
    _repo("auth"), _repo("pay"), _repo("legacy", archived=True), _repo("forked", fork=True), _repo("empty", size=0),
]


@pytest.fixture
def fake_github(monkeypatch):
    calls = {"zip": []}

    def fake_get(url, headers=None, params=None, timeout=None):
        if url.endswith("/orgs/acme/repos"):
            return _Resp(data=LISTING)
        repo = url.split("/repos/")[1].split("/zipball")[0]
        calls["zip"].append(repo)
        r = _Resp()
        r.content = ARCHIVES[repo]
        return r

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setenv("DEPATLAS_GITHUB_TOKEN", "t")
    return calls


def test_scan_all_scans_every_repo_of_the_org(tmp_path, fake_github):
    cfg = _cfg(tmp_path, "cache_dir: cache\nrepos:\n  - github_org: acme\n")
    report = scan_all(cfg, tmp_path / "g.db", PARSERS, SIGNATURE_EXTRACTORS)
    assert not report.failures
    assert sorted(i["name"] for i in report.scanned) == ["auth-service", "pay-service"]
    assert sorted(fake_github["zip"]) == ["acme/auth", "acme/pay"]  # filtered repos never downloaded
    assert {w for _, w in report.skipped} == {"archived", "fork", "empty"}
    assert report.without_ownership == ["auth-service"]  # pay has CODEOWNERS, auth has nothing


def test_explicit_entry_wins_over_the_org_listing(tmp_path, fake_github):
    cfg = _cfg(tmp_path, "cache_dir: cache\nrepos:\n  - github: acme/pay\n    team: '@acme/pay-team'\n  - github_org: acme\n")
    report = scan_all(cfg, tmp_path / "g.db", PARSERS, SIGNATURE_EXTRACTORS)
    assert not report.failures
    assert fake_github["zip"].count("acme/pay") == 1  # not downloaded twice


def test_list_only_fetches_nothing(tmp_path, fake_github):
    cfg = _cfg(tmp_path, "repos:\n  - github_org: acme\n    exclude_repos: [auth]\n")
    report = scan_all(cfg, tmp_path / "g.db", PARSERS, SIGNATURE_EXTRACTORS, list_only=True)
    assert report.listed == ["github:acme/pay"]
    assert fake_github["zip"] == []
    assert not (tmp_path / "g.db").exists()


def test_cli_list_only_output(tmp_path, fake_github):
    cfg = _cfg(tmp_path, "repos:\n  - github_org: acme\n")
    r = CliRunner().invoke(cli, ["scan-all", "--config", str(cfg), "--db", str(tmp_path / "g.db"), "--list-only"])
    assert r.exit_code == 0, r.output
    assert "2 repo(s) would be scanned" in r.output and "github:acme/auth" in r.output
    assert "github_org:acme/legacy: archived" in r.output


def test_a_failed_listing_blocks_the_export(tmp_path, monkeypatch):
    monkeypatch.setenv("DEPATLAS_GITHUB_TOKEN", "t")
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(403, text="rate limited"))
    cfg = _cfg(tmp_path, "repos:\n  - github_org: acme\n")
    out = tmp_path / "graph.json"
    r = CliRunner().invoke(cli, ["scan-all", "--config", str(cfg), "--db", str(tmp_path / "g.db"), "--export", str(out)])
    assert r.exit_code == 1
    assert "github_org:acme" in r.output and not out.exists()


def test_missing_team_data_is_called_out(tmp_path, fake_github):
    cfg = _cfg(tmp_path, "cache_dir: cache\nrepos:\n  - github_org: acme\n    include: [auth]\n")
    r = CliRunner().invoke(cli, ["scan-all", "--config", str(cfg), "--db", str(tmp_path / "g.db")])
    assert r.exit_code == 0, r.output
    assert "no CODEOWNERS" in r.output and "NEW_CROSS_TEAM_DEPENDENCY" in r.output


# ---- personal accounts: private repos need the token's own listing ----


def _router(routes, seen):
    """A fake requests.get that answers by URL path and records what was asked."""

    def fake(url, headers=None, params=None, timeout=None):
        path = url.replace("https://api.github.com", "")
        seen.append((path, dict(params or {})))
        return routes.get(path, _Resp(404))

    return fake


def test_own_account_lists_private_repos(monkeypatch):
    seen = []
    routes = {
        "/user": _Resp(data={"login": "Me"}),
        "/user/repos": _Resp(data=[{"name": "pub", "private": False}, {"name": "secret", "private": True}]),
        "/users/me/repos": _Resp(data=[{"name": "pub", "private": False}]),
    }
    monkeypatch.setattr(requests, "get", _router(routes, seen))
    notes = []
    repos = gh.list_repos("me", "t", notes)
    assert [r["name"] for r in repos] == ["pub", "secret"]
    assert ("/user/repos", {"per_page": 100, "affiliation": "owner"}) in seen
    assert not any(path == "/users/me/repos" for path, _ in seen)
    assert notes == []


def test_another_users_account_is_public_only_and_says_so(monkeypatch):
    seen = []
    routes = {
        "/user": _Resp(data={"login": "me"}),
        "/users/other/repos": _Resp(data=[{"name": "pub"}]),
    }
    monkeypatch.setattr(requests, "get", _router(routes, seen))
    notes = []
    assert [r["name"] for r in gh.list_repos("other", "t", notes)] == ["pub"]
    assert len(notes) == 1 and "public" in notes[0] and "'me'" in notes[0]
    assert not any(path == "/user/repos" for path, _ in seen)


def test_unknown_token_owner_falls_back_to_public_with_a_note(monkeypatch):
    routes = {"/user": _Resp(403), "/users/me/repos": _Resp(data=[{"name": "pub"}])}
    monkeypatch.setattr(requests, "get", _router(routes, []))
    notes = []
    assert [r["name"] for r in gh.list_repos("me", "t", notes)] == ["pub"]
    assert len(notes) == 1 and "private repos need a token that belongs to me" in notes[0]


def test_an_organisation_never_asks_who_the_token_is(monkeypatch):
    seen = []
    routes = {"/orgs/acme/repos": _Resp(data=[{"name": "a"}])}
    monkeypatch.setattr(requests, "get", _router(routes, seen))
    assert [r["name"] for r in gh.list_repos("acme", "t")] == ["a"]
    assert [path for path, _ in seen] == ["/orgs/acme/repos"]


def test_an_invalid_token_is_reported_when_checking_who_it_is(monkeypatch):
    routes = {"/user": _Resp(401)}
    monkeypatch.setattr(requests, "get", _router(routes, []))
    with pytest.raises(gh.GitHubConnectorError, match="invalid"):
        gh.list_repos("me", "t")


def test_list_only_shows_the_public_only_note(tmp_path, monkeypatch):
    monkeypatch.setenv("DEPATLAS_GITHUB_TOKEN", "t")
    routes = {
        "/user": _Resp(data={"login": "someone-else"}),
        "/users/acme-user/repos": _Resp(data=[_repo("x")]),
    }
    monkeypatch.setattr(requests, "get", _router(routes, []))
    cfg = _cfg(tmp_path, "repos:\n  - github_org: acme-user\n")
    r = CliRunner().invoke(cli, ["scan-all", "--config", str(cfg), "--db", str(tmp_path / "g.db"), "--list-only"])
    assert r.exit_code == 0, r.output
    assert "note:" in r.output and "only acme-user's public repos" in r.output
    report = scan_all(cfg, tmp_path / "g.db", PARSERS, SIGNATURE_EXTRACTORS, list_only=True)
    assert len(report.notes) == 1
