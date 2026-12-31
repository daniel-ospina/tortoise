"""Resolve GitHub issue coordinates without renaming persisted graph anchors."""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from string import ascii_letters, digits
from typing import Any

from .ep_visibility import is_id_visible, resolve_visible_ids

_PREFIX = "github-issue-"
_REPO_CHARS = frozenset(ascii_letters + digits + "_.-")
_SCOPE = ("orgId", "graphId", "logicalSourceKey", "connectorId", "admissionScope")


def repo_key(repo: str) -> str:
    """Only GitHub owner/name is case-insensitive. Never fold arbitrary URLs."""
    owner, _, name = repo.partition("/")
    if owner and name and _REPO_CHARS.issuperset(owner) and _REPO_CHARS.issuperset(name):
        return repo.lower()
    return repo


def issue_repo(repo: str, number: int | str, url: str, repository_url: str = "") -> str:
    """Prefer GitHub's spelling only when the entire coordinate agrees."""
    api = "https://api.github.com/repos/"
    if repository_url.startswith(api) and repo_key(repository_url[len(api):]) != repo_key(repo):
        raise ValueError("Conflicting GitHub repository identity")
    prefix, suffix = "https://github.com/", f"/issues/{number}"
    if url.startswith(prefix) and url.endswith(suffix):
        candidate = url[len(prefix):-len(suffix)]
        if repo_key(candidate) == repo_key(repo):
            return candidate
        raise ValueError("Conflicting GitHub issue URL")
    return repo_key(repo)


def issue_bindings(proj, ids: Iterable[str], scope: Mapping[str, Any] | None = None
                   ) -> dict[str, dict]:
    """One graph-local probe per batch, including closed and legacy issues.

    Never choose between pre-existing duplicates or shadow a hidden holder
    with a new spelling. The caller must resolve conflicts before any fold.
    """
    keys = sorted({oid.lower() for oid in ids})
    if not keys:
        return {}
    visible = resolve_visible_ids()
    rows = proj.g.ro_query(
        "MATCH (o:Object) WHERE toLower(toStringOrNull(o.id)) IN $ids "
        "RETURN o.id, o.objectKind, o.url, o.createdAt, o.githubIssueId, "
        "o.githubNodeId, o.externalCoordinate, o.orgId, o.graphId, o.logicalSourceKey, o.connectorId, "
        "o.admissionScope", params={"ids": keys}).result_set
    out = {}
    for oid, kind, url, created, issue_id, node_id, coordinate, *ownership in rows:
        if not is_id_visible(oid, visible):
            raise PermissionError("GitHub issue outside import scope")
        if kind != "pm:issue" or not oid.startswith(_PREFIX) or oid.lower() in out:
            raise ValueError("Ambiguous GitHub issue identity")
        if scope and any(value and value != scope.get(key)
                         for key, value in zip(_SCOPE, ownership, strict=True)):
            raise PermissionError("GitHub issue outside import scope")
        if not scope and ownership[-1] not in (None, "", "org:default"):
            raise PermissionError("GitHub issue outside import scope")
        out[oid.lower()] = dict(id=oid, url=url, createdAt=created,
                                externalCoordinate=coordinate,
                                githubIssueId=issue_id, githubNodeId=node_id)
    return out


def resolve_issue(bindings: dict[str, dict], obj: Mapping[str, Any]) -> tuple[str, str]:
    """Return the exact stored repo spelling and Source URL for this issue."""
    oid = obj["id"]
    repo = oid[len(_PREFIX):].rsplit("-", 1)[0]
    old = bindings.get(oid.lower()) or dict(obj)
    for field in ("githubIssueId", "githubNodeId", "createdAt"):
        if old.get(field) and obj.get(field) and old[field] != obj[field]:
            raise ValueError("Conflicting GitHub issue identity")
    stored_repo = old["id"][len(_PREFIX):].rsplit("-", 1)[0]
    if repo_key(stored_repo) != repo_key(repo):
        raise ValueError("Conflicting GitHub repository identity")
    url = obj.get("url") or ""
    prior_url = old.get("url") or ""
    number = oid.rsplit("-", 1)[1]
    if (prior_url and url and prior_url != url
            and not all(u == f"https://github.com/{issue_repo(repo, number, u)}/issues/{number}"
                        for u in (prior_url, url))):
        raise ValueError("Conflicting GitHub issue URL")
    bindings[oid.lower()] = old
    return stored_repo, prior_url or url


def bind_records(bindings: dict[str, dict], records: Iterable[dict[str, Any]]) -> None:
    """Pin a connector's newly mapped records to the same persisted anchor."""
    for record in records:
        if record.get("object_kind") == "pm:issue":
            repo, url = resolve_issue(bindings, record)
            number = record["id"].rsplit("-", 1)[1]
            record.update(id=f"{_PREFIX}{repo}-{number}", name=f"{repo}#{number}", url=url)
            if record.get("canonicalSystem") == "github":
                record["externalId"] = f"github:issue:{repo}#{number}"
                state = json.loads(record["officialState"])
                if state.get("repo") != repo:
                    state["repo"] = repo
                    record["officialState"] = json.dumps(state, sort_keys=True, separators=(",", ":"))
        elif record.get("sourceKind") == "github_issue" and record.get("targetObjectId"):
            oid = record["targetObjectId"]
            repo, url = resolve_issue(bindings, {
                "id": oid, "url": record.get("sourceUrl"), "createdAt": record.get("startedAt"),
                "githubIssueId": record.get("githubIssueId"), "githubNodeId": record.get("githubNodeId"),
            })
            number = oid.rsplit("-", 1)[1]
            target = f"{_PREFIX}{repo}-{number}"
            record.update(eventId=target + record["eventId"][len(oid):],
                          subject=f"issue:{repo}#{number}", object=f"{repo}#{number}",
                          source=f"github:{repo}", targetObjectId=target,
                          sourceObjectId=target, sourceUrl=url)
