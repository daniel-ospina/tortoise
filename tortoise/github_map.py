"""Shared stateless GitHub ontology mapper (#1714 / #1725 Slice 0).

Single source of truth for GitHub → Tortoise ontology mapping — the
#1155 normalization: ONE eventId/eventKind vocabulary, statement
extraction, lifecycle diff. Consumed by BOTH the hosted indexer (REST
fetch) and the self-hosted connector (gh-CLI fetch + webhook).

Pure functions — no IO, no state, no SDK imports. Both gh-CLI
(camelCase: ``createdAt``/``closedAt``/``url``) and REST (snake_case:
``created_at``/``closed_at``/``html_url``/``user``) issue/PR shapes are
normalized to the same canonical dicts, so both producers emit
byte-identical eventIds.

Vocabulary (the #1155 normalization — never drift from this):
- eventId: ``github-issue-{repo}-{n}-{event}`` with event ∈
  {created, closed, reopened}. Creation ALWAYS uses ``-created``
  (byte-identical to the pre-#1155 pinned ids); state transitions mint
  distinct ids (``-closed``, ``-reopened``).
- eventKind: ``github.issue.{state-or-action}`` — value set
  {open, closed, reopened}.
- statement externalId: ``github:issue:{repo}#{n}``; deterministic id
  ``pt_gh_{repo}_{n}_{sha256(content)[:12]}_{v}`` with a per-issue
  MONOTONIC version suffix ``v`` (edit → v+1 mints a new id;
  revert-to-prior-content increments v again — never reuses a terminal
  id; the current-statement lookup is externalId + status != terminal,
  NEVER content-hash dedup).

#1844 (object-only): the 1:1 issue↔statement materialization is REMOVED
from the default ingest path — issues become Object + lifecycle Events +
Source only (the statement was redundant with the Object, cost the points
quota, and over-claimed "claims extracted"). ``issue_to_statements`` is a
DORMANT helper reserved for #1843 (issue impact analysis) — it is no
longer called by the indexer; the statement machinery (id scheme, props
contract, versioning) is preserved for that work.

Never emits ``observation`` (removed kind, ONTOLOGY §5) or
``github_state`` props (state lives exclusively on ``Object.status`` —
P2-6 prop contract).
"""
from __future__ import annotations

import hashlib
import re

from .github_identity import issue_repo

# ── Vocabulary ─────────────────────────────────────────────────────
EVENT_SUFFIX_CREATED = "created"
EVENT_SUFFIX_CLOSED = "closed"
EVENT_SUFFIX_REOPENED = "reopened"

EVENT_KIND_OPEN = "github.issue.open"
EVENT_KIND_CLOSED = "github.issue.closed"
EVENT_KIND_REOPENED = "github.issue.reopened"

# Statement props contract (P2-6): ONLY these — never github_state or any
# state-derived prop.
STATEMENT_PROP_KEYS = ("externalId", "extractedFrom", "source",
                       "github_repo", "github_number", "github_url")

_MAX_BODY_CHARS = 5000
_MAX_CONTENT_CHARS = _MAX_BODY_CHARS * 2


def _label_names(labels) -> list[str]:
    """A label list → SORTED names (the list is semantically unordered).

    REST, GraphQL, `gh --json` and the webhook each return labels in their own
    order, so canonicalising here (the one place the shapes converge) keeps a
    mere reorder or a producer switch from advancing the `contentHash` version
    of an UNCHANGED item.
    """
    labels = labels or []
    if labels and isinstance(labels[0], dict):
        names = [str(label.get("name", "") or "") for label in labels]
    else:
        names = [str(label) for label in labels]
    names.sort()
    return names


def _assignee_logins(assignees) -> list[str]:
    """An assignee list → SORTED logins (same ordering contract as labels)."""
    assignees = assignees or []
    if assignees and isinstance(assignees[0], dict):
        logins = [str(a.get("login", "") or "") for a in assignees]
    else:
        logins = [str(a) for a in assignees]
    logins.sort()
    return logins


def _norm_issue(issue: dict) -> dict:
    """Normalize gh-CLI (camelCase) + REST (snake_case) issue shapes.

    Both producers converge on ONE canonical dict so eventIds/kinds are
    byte-identical regardless of fetch path (pinned by test_github_map).
    """
    def _get(*keys, default=None):
        for k in keys:
            if k in issue and issue[k] is not None:
                return issue[k]
        return default

    label_names = _label_names(_get("labels", default=None))
    assignee_logins = _assignee_logins(_get("assignees", default=None))

    author = _get("author", "user", default=None)
    if isinstance(author, dict):
        author_login = str(author.get("login", "") or "")
    else:
        author_login = str(author or "")

    number = _get("number", default=0)
    try:
        number = int(number)
    except (TypeError, ValueError):
        number = 0

    closed_at = _get("closedAt", "closed_at", default="")
    closed_at = str(closed_at or "")
    return {
        "number": number,
        "githubIssueId": str(issue.get("databaseId") or (
            issue.get("id") if isinstance(issue.get("id"), int) else "") or ""),
        "githubNodeId": str(issue.get("node_id") or (
            issue.get("id") if isinstance(issue.get("id"), str) else "") or ""),
        "title": str(_get("title", default="") or ""),
        # #8019: `gh issue list --json state` returns `OPEN`/`CLOSED` while
        # REST and the webhook return lower case. Lower-casing here — the one
        # place the shapes converge — is what lets the digest, the `endedAt`
        # gate and every closed/reopen transition agree across producers.
        "state": str(_get("state", default="open") or "open").strip().lower(),
        "created_at": str(_get("createdAt", "created_at", default="") or ""),
        "closed_at": closed_at or None,
        "updated_at": str(_get("updatedAt", "updated_at", default="") or ""),
        # #8019: `html_url` is the canonical human URL the `:Source` keys on,
        # and `url` is the API endpoint. The producers disagree on which they
        # supply (gh-CLI `--json url` IS the html URL; REST/webhook carry both),
        # so preferring `url` minted TWO `:Source` nodes for one item — the
        # second deleted and recreated with `version` reset to 1, throwing away
        # the history this whole path exists to keep. Prefer `html_url`
        # everywhere; gh-CLI falls back to its `url`, which is already the
        # canonical form.
        "url": str(_get("html_url", "url", default="") or ""),
        "body": str(_get("body", default="") or ""),
        "labels": label_names,
        "assignees": assignee_logins,
        "author": author_login,
    }


def _norm_pr(pr: dict) -> dict:
    """Normalize gh-CLI + REST PR shapes to one canonical dict."""
    def _get(*keys, default=None):
        for k in keys:
            if k in pr and pr[k] is not None:
                return pr[k]
        return default

    number = _get("number", default=0)
    try:
        number = int(number)
    except (TypeError, ValueError):
        number = 0
    closed_at = str(_get("closedAt", "closed_at", default="") or "")
    # #8019: merged-ness rides in `merged_at`, but WHERE depends on the
    # endpoint. gh-CLI (`mergedAt`) and the pull_request webhook carry it at
    # the TOP level; the REST issues endpoint (`GET /repos/{repo}/issues`, the
    # indexer's producer) nests it under `pull_request.merged_at`. Reading only
    # the top level made a merged PR look like an ordinary closed one through
    # the indexer — a false `current` on a merged derivation, and a digest that
    # flipped on every producer alternation (false `stale`). Resolve BOTH
    # shapes here, the one place the producers converge.
    _nested = pr.get("pull_request")
    _nested_merged_at = _nested.get("merged_at") if isinstance(_nested, dict) else None
    merged_at = str(_get("mergedAt", "merged_at", default="") or _nested_merged_at or "")
    # #8019: a PR's `state` is producer-dependent in exactly the same way an
    # issue's is — `gh pr list --json state` returns `OPEN`/`CLOSED`/`MERGED`
    # (GraphQL `PullRequestState`) while REST and the webhook return
    # `open`/`closed` — and `MERGED` is not a state REST ever reports (a merged
    # PR is `closed` there, distinguished by `merged_at`). Lower-case and fold
    # the `MERGED` state onto `closed` here, carrying the distinction in the
    # dedicated `merged` field, so one merged PR hashes the same whichever
    # producer observed it.
    raw_state = str(_get("state", default="open") or "open").strip().lower()
    merged = bool(merged_at) or raw_state == "merged"
    state = "closed" if merged else raw_state
    return {
        "number": number,
        "title": str(_get("title", default="") or ""),
        # #8010: the PR body must reach `_item_state` exactly as an issue's does,
        # or a body-only PR edit is the same false `current` the issue path had.
        "body": str(_get("body", default="") or ""),
        "state": state,
        "created_at": str(_get("createdAt", "created_at", default="") or ""),
        "closed_at": closed_at or None,
        "merged_at": merged_at or None,
        "merged": merged,
        "labels": _label_names(_get("labels", default=None)),
        "assignees": _assignee_logins(_get("assignees", default=None)),
        # #8019: same canonical-URL preference as `_norm_issue` — see there.
        "url": str(_get("html_url", "url", default="") or ""),
    }


# ── The canonical item-state projection (the digest's ONLY input) ──

def _body_digest(body: str) -> str:
    """#8010: sha256 of the item's FULL text body — the edit signal the version
    digest needs, with nothing copied.

    A GitHub issue/PR body is not fetched by any producer today, so a
    body-only edit left the `:Source` version untouched and every derivation
    read `current` — the false-`current` direction ONTOLOGY §4.6 forbids. The
    body itself must NOT become a node property (#3998/D30: the graph is the
    index of the raw, not its store), so only its digest enters the projection.
    A DIGEST (not a bounded prefix) is the honest form: a prefix would miss
    every edit past the bound and re-introduce the false `current`; a hash is
    exact (modulo collision) and copies nothing — §9.6 already bounds a version
    at *"windows and hashes only, never content copies"*.
    """
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


def _item_state(n: dict, *, kind: str) -> dict:
    """The canonical item-state projection a connector content version is a
    function of — the ONE definition, in the module where every GitHub
    producer's shapes converge.

    Every GitHub producer (entity poll, legacy poll, webhook, REST/indexer)
    builds its Event through `_norm_issue`/`_norm_pr` and these mappers, so the
    digest (`tortoise.projection.entities._connector_content_hash`) reads THIS
    projection and never the producer's payload: its extra keys, the action
    label it stamped on `eventKind`, and the id it minted are structurally
    unable to reach the version. The projection carries `state` (lower-cased by
    the normalisers) and, for PRs, `merged` as its own field — the signal that
    used to ride only in the producer-stamped `eventKind` — so excluding that
    label cannot make two genuinely different states hash equal.

    #8010: `body_digest` closes the last false `current` on this path. Every
    producer must supply the body (gh-CLI `--json …body`, the webhook member's
    `body`, the REST item's `body`), since a producer that omitted it would hash
    a different digest for ONE unchanged item — the producer-divergence class
    #8019 fixed for labels/assignees. The digest is a hash of the raw text, so
    the text never reaches this projection or any node.
    """
    return {
        "kind": kind,
        "number": n["number"],
        "title": n["title"],
        # #8010: an edit signal, never the text itself.
        "body_digest": _body_digest(n.get("body", "")),
        "state": n["state"],
        "labels": n["labels"],
        "assignees": n["assignees"],
        "created_at": n["created_at"],
        "closed_at": n["closed_at"],
        "merged": bool(n.get("merged")),
        "merged_at": n.get("merged_at"),
    }


# ── Objects ────────────────────────────────────────────────────────

def issue_to_object(issue: dict, repo: str, *, routed_team: str = "",
                    routed_role: str = "product-implementer",
                    routed_product: str = "", complexity: str = "standard",
                    ux_rating: str = "",
                    synced_at: str | None = None,
                    previous_props: dict | None = None,
                    include_canonical: bool = True,
                    bound_repo: str | None = None) -> dict | None:
    """Map a GitHub issue → pm:issue WorkItem Object (ObjectRegistered).

    Stamps the provider-agnostic canonical drift binding (``canonicalSystem``,
    ``externalId``, ``lastSyncedAt``, ``officialState``, ``propertyAuthority``,
    ``canonicalFieldSchema``) so ``/v1/sense-making/drift`` has live writers.
    Callers without a journaled write door pass ``include_canonical=False``
    so they do not write canonical state that a rebuild would lose.
    Returns None for title/number-less issues (callers skip those).
    """
    n = _norm_issue(issue)
    if not n["title"] or not n["number"]:
        return None
    repo = bound_repo or issue_repo(
        repo, n["number"], n["url"], str(issue.get("repository_url") or ""))
    if not include_canonical:
        return _issue_to_object_core(
            n, repo, routed_team, routed_role, routed_product, complexity,
            ux_rating,
        )
    from tortoise.canonical_schema import build_canonical_props

    ext_id = external_id(repo, n["number"])
    sync_ts = synced_at or n["updated_at"] or n["created_at"] or None
    fields = [
        {
            "field_id": "github.issue.state",
            "label": "state",
            "value": n["state"],
            "value_type": "string",
            "canonical_property": "status",
        },
        {
            "field_id": "github.issue.title",
            "label": "title",
            "value": n["title"],
            "value_type": "string",
            "canonical_property": "title",
        },
        {
            "field_id": "github.issue.labels",
            "label": "labels",
            "value": n["labels"],
            "value_type": "list",
            "canonical_property": "labels",
        },
        {
            "field_id": "github.issue.assignees",
            "label": "assignees",
            "value": n["assignees"],
            "value_type": "list",
            "canonical_property": "assignees",
        },
        {
            "field_id": "github.issue.updated_at",
            "label": "updated_at",
            "value": n["updated_at"],
            "value_type": "timestamp",
            "canonical_property": "updatedAt",
        },
    ]
    official = {
        "status": n["state"],
        "title": n["title"],
        "repo": repo,
        "number": n["number"],
        "updatedAt": n["updated_at"],
    }
    out = _issue_to_object_core(
        n, repo, routed_team, routed_role, routed_product, complexity,
        ux_rating,
    )
    canonical = build_canonical_props(
        previous_props,
        fields,
        system="github",
        external_id=ext_id,
        synced_at=sync_ts,
        entity_id=f"github-issue-{repo}-{n['number']}",
        official_state=official,
    )
    # An unchanged re-poll keeps the prior sync instant: a no-op re-read is not
    # a state change, so live graph and journal stay identical and the poll
    # does not grow the journal. A real state change carries the new instant.
    if previous_props:
        semantic_keys = (
            "canonicalSystem", "externalId", "officialState",
            "propertyAuthority", "canonicalFieldSchema", "driftHealthCards",
        )
        if all(
            str(previous_props.get(k)) == str(canonical.get(k))
            for k in semantic_keys
        ) and previous_props.get("lastSyncedAt"):
            canonical["lastSyncedAt"] = previous_props.get("lastSyncedAt")
    out.update(canonical)
    return out


def _issue_to_object_core(
    n: dict, repo: str, routed_team: str, routed_role: str,
    routed_product: str, complexity: str, ux_rating: str,
) -> dict:
    return {
        "type": "ObjectRegistered",
        "id": f"github-issue-{repo}-{n['number']}",
        "name": f"{repo}#{n['number']}",
        "object_kind": "pm:issue",
        **{k: n[k] for k in ("githubIssueId", "githubNodeId") if n[k]},
        "title": n["title"],
        "url": n["url"],
        "createdAt": n["created_at"],
        # Routing props (connector computes from its routing config;
        # the indexer passes defaults — pure pass-through, either way).
        "routed_team": routed_team,
        "routed_role": routed_role,
        "routed_product": routed_product,
        "complexity": complexity,
        "ux_rating": ux_rating,
    }


# ── Events ─────────────────────────────────────────────────────────

def issue_to_event(issue: dict, repo: str,
                   previous_state: str | None = None, *,
                   bound_repo: str | None = None) -> dict | None:
    """Map a GitHub issue → EventRecorded (the SINGLE event vocabulary).

    ``previous_state=None`` (first ingest / poll path) → the ``-created``
    event, eventKind ``github.issue.{state}`` (an already-closed issue
    mints ``-created`` with kind ``github.issue.closed`` — pinned by
    test_github_connector:30-31).

    ``previous_state`` set (webhook transitions / diff walk) → mints the
    transition id: open→closed ⇒ ``-closed`` (kind ``github.issue.closed``);
    closed→open ⇒ ``-reopened`` (kind ``github.issue.reopened``). No state
    change → None (no transition event).
    """
    n = _norm_issue(issue)
    if not n["title"] or not n["number"]:
        return None
    repo = bound_repo or issue_repo(
        repo, n["number"], n["url"], str(issue.get("repository_url") or ""))
    state = n["state"]
    if previous_state is None:
        suffix = EVENT_SUFFIX_CREATED
        kind = f"github.issue.{state}"
    elif state == "closed" and previous_state != "closed":
        suffix = EVENT_SUFFIX_CLOSED
        kind = EVENT_KIND_CLOSED
    elif state == "open" and previous_state != "open":
        suffix = EVENT_SUFFIX_REOPENED
        kind = EVENT_KIND_REOPENED
    else:
        return None
    return {
        "type": "EventRecorded",
        "eventId": f"github-issue-{repo}-{n['number']}-{suffix}",
        **{k: n[k] for k in ("githubIssueId", "githubNodeId") if n[k]},
        "eventKind": kind,
        "subject": f"issue:{repo}#{n['number']}",
        # `object` references the pm:issue Object by NAME — the projection's
        # produces-edge wiring matches Object.name (#1155).
        "object": f"{repo}#{n['number']}",
        # #16224: the Object's STABLE id, so the projection folds this lifecycle
        # onto the imported issue Object by id rather than by display name. Two
        # same-named Objects (an imported issue and a manual `pm:issue`) share a
        # name, and a name-keyed fold would move BOTH; the id `issue_to_object`
        # registers is unambiguous. Older records without this key keep the
        # name-based path (backward compat, still refusing an ambiguous name).
        "targetObjectId": f"github-issue-{repo}-{n['number']}",
        # #1843 (Slice 1a): the Object's stable id as the SOURCE reference
        # target, so `_materialize_connector_source` wires
        # `(Source)-[:references]->(Object)` for issue entities (PRs stay
        # Event-only — `pr_to_event` emits no `sourceObjectId`). The same
        # stable-id form as `targetObjectId`, but a distinct field: the Event
        # folds ONTO the Object by id while the Source REFERENCES it.
        "sourceObjectId": f"github-issue-{repo}-{n['number']}",
        # #8019: the digest's input is the canonical item-state projection, not
        # the producer-shaped event envelope — so the title/labels/assignees
        # content rides HERE and the record id / action label never do. #8010:
        # the body rides here too, as a digest — a body-only edit advances the
        # version while no raw body byte reaches this envelope or any node.
        "itemState": _item_state(n, kind="issue"),
        "startedAt": n["created_at"],
        "endedAt": n["closed_at"] if state == "closed" else None,
        "source": f"github:{repo}",
        "sourceUrl": n["url"],
        "sourceKind": "github_issue",
        "participants": [],
    }


def pr_to_event(pr: dict, repo: str) -> dict | None:
    """Map a GitHub PR → EventRecorded (event-only; no entity chain)."""
    n = _norm_pr(pr)
    if not n["title"] or not n["number"]:
        return None
    kind = "github.pr.merged" if n["merged"] else f"github.pr.{n['state']}"
    # #1843 (Slice 1b): the PR's closing-keyword issue Object ids ride the
    # envelope as `closingIssueIds` (ids ONLY — #3998/D30: the raw body text
    # never reaches the node; the body's digest already rides `itemState`).
    # Omitted when empty, so an event with no closing keyword never grows a
    # `closingIssueIds` prop.
    closing_ids = pr_closing_issue_ids(pr, repo)
    return {
        "type": "EventRecorded",
        "eventId": f"github-pr-{repo}-{n['number']}",
        "eventKind": kind,
        "subject": f"pr:{repo}#{n['number']}",
        "object": n["title"],
        # #8019: same canonical projection as the issue mapper — the PR's
        # title/labels/assignees and its `merged` distinction are content, so a
        # PR label/assignee change (the R1-F2 mirror) now moves the digest.
        # #8010: the PR body's digest rides the same projection.
        "itemState": _item_state(n, kind="pr"),
        "startedAt": n["created_at"],
        "endedAt": n["merged_at"] or (n["closed_at"] if n["state"] == "closed" else None),
        "source": f"github:{repo}",
        "sourceUrl": n["url"],
        "sourceKind": "github_pr",
        "participants": [],
        **(({"closingIssueIds": closing_ids}) if closing_ids else {}),
    }


def check_run_to_event(check_run: dict, repo: str) -> dict | None:
    """Map a completed GitHub check run → EventRecorded (#7881).

    Only a **completed** check run produces an event: a queued/in_progress
    update is not a settled outcome. The deterministic event id includes the
    check-run id and conclusion, so re-delivery of the same completion MERGEs
    the same Event node (0 net new nodes), while a re-run with a new id or a
    different conclusion is a distinct event. ``conclusion`` and ``headSha``
    are stored as Event content (the status word is deliberately not written:
    ``status`` on an Event is lifecycle state, not CI content).
    """
    cr = check_run if isinstance(check_run, dict) else {}

    def _get(*keys, default=None):
        for key in keys:
            if key in cr and cr[key] is not None:
                return cr[key]
        return default

    raw_status = str(_get("status", default="") or "").strip().lower()
    if raw_status != "completed":
        return None
    raw_id = _get("id", "check_run_id", default="")
    cr_id = str(raw_id or "").strip()
    name = str(_get("name", "title", default="") or "").strip()
    if not cr_id or not name:
        return None
    conclusion = str(_get("conclusion", default="") or "").strip().lower()
    conclusion = conclusion or "unknown"
    completed_at = str(
        _get("completed_at", "completedAt", default="") or "")
    started_at = str(_get("started_at", "startedAt", default="") or "")
    html_url = str(_get("html_url", "details_url", "url", default="") or "")
    if not html_url:
        html_url = f"https://github.com/{repo}/runs/{cr_id}"
    head_sha = str(
        _get("head_sha", "headSha", default="") or "")
    event_id = f"github-check-run-{repo}-{cr_id}-{conclusion}"
    return {
        "type": "EventRecorded",
        "eventId": event_id,
        "eventKind": "github.check_run.completed",
        "subject": f"check_run:{repo}#{cr_id}",
        "object": name,
        "startedAt": started_at,
        "endedAt": completed_at or None,
        "source": f"github:{repo}",
        "sourceUrl": html_url,
        "sourceKind": "github_pr",
        "participants": [],
        "conclusion": conclusion,
        **(({"headSha": head_sha}) if head_sha else {}),
    }


# #1843 (Slice 1b): GitHub closing-keyword syntax — a case-insensitive
# word-bounded keyword, an optional `:`, then a target reference. The target
# is one of: same-repo `#N` (never preceded by an alnum or `/`, so a
# `owner/repo#N` cross-repo form is not double-matched by the same-repo arm),
# cross-repo `owner/repo#N`, or a `github.com/owner/repo/issues/N` URL.
_CLOSING_KEYWORD = (
    r"(?:close|closes|closed|fix|fixes|fixed|resolve|resolves|resolved)"
)
_PR_CLOSING_ISSUE_RE = re.compile(
    r"\b" + _CLOSING_KEYWORD + r"\s*:?\s*"
    r"(?:"
    r"(?<![A-Za-z0-9/])#(\d{1,18})(?![0-9])"                # same-repo #N
    r"|([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d{1,18})(?![0-9])"  # owner/repo#N
    r"|https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d{1,18})(?![0-9])"
    r")",
    re.IGNORECASE,
)


def _strip_markdown_code(text: str) -> str:
    """Strip code regions from a Markdown body (CommonMark subset, per line).

    The stripper ``pr_closing_issue_ids`` runs BEFORE keyword matching so a
    closing keyword inside a code sample never links. It removes, per line:

    - fenced blocks — `` ``` `` / ``~~~`` openers (up to 3 leading spaces — or
      3 past a list item's content column; a backtick fence's info string
      must not itself contain a backtick), closed by the SAME char, at least
      as long as the opening fence, with trailing spaces/tabs only;
    - indented code blocks — a line indented 4+ columns (4+ PAST a list
      item's content column when inside one) that is NOT a paragraph or
      list-item continuation, plus its consecutive indented lines;
    - blockquote markers — a leading ``> `` is revealed (stripped) so fenced
      or indented code nested inside a blockquote is detected;
    - inline code spans — a run of ``n`` backticks closes at the next run of
      EXACTLY ``n`` backticks on the SAME line (never crossing a newline); the
      span is replaced by a ``;`` (a non-whitespace, non-word separator, so a
      keyword and a reference adjacent to the same span — ``Fixes `x` #1`` —
      cannot collapse into a match), and a stray/unclosed backtick run stays
      literal.

    CRLF bodies are normalized to ``\n`` first, so a ``\r`` on a fenced
    line can neither break the closing-fence match nor be swallowed by the
    opener. Every stripped line is replaced by an empty line so the remaining
    text's line structure is preserved (a same-line keyword and reference are
    removed together when either sits inside code; the keyword-and-reference
    form GitHub honors is a single line).
    """
    def _strip_inline(line: str) -> str:
        out: list[str] = []
        i = 0
        while i < len(line):
            if line[i] != "`":
                out.append(line[i])
                i += 1
                continue
            # Count the opening run of backticks.
            j = i
            while j < len(line) and line[j] == "`":
                j += 1
            run = j - i
            # Find the next run of EXACTLY ``run`` backticks on this line.
            k = j
            close_start: int | None = None
            while k < len(line):
                if line[k] == "`":
                    m = k
                    while m < len(line) and line[m] == "`":
                        m += 1
                    if m - k == run:
                        close_start = k
                        break
                    k = m
                else:
                    k += 1
            if close_start is not None:
                out.append(";")
                i = close_start + run
            else:
                # Stray/unclosed backticks remain literal.
                out.append(line[i:j])
                i = j
        return "".join(out)

    text = text.replace("\r\n", "\n").replace("\r", "\n")

    def _indent_cols(line: str) -> int:
        lead = line[:len(line) - len(line.lstrip(" \t"))]
        return len(lead.expandtabs(4))

    def _strip_blockquote(line: str) -> tuple[str, int]:
        """Reveal every leading ``> `` blockquote marker; return (line, depth)."""
        depth = 0
        while re.match(r"^ {0,3}> ?", line):
            line = re.sub(r"^ {0,3}> ?", "", line, count=1)
            depth += 1
        return line, depth

    def _consume_fence_body(i: int, fence_char: str, fence_len: int,
                            allow: int, bq_depth: int) -> int:
        """Blank lines until the closing fence; return the new index."""
        while i < n:
            inner = lines[i]
            for _ in range(bq_depth):
                inner = re.sub(r"^ {0,3}> ?", "", inner, count=1)
            close = re.match(
                r"^ {0," + str(allow) + r"}" + re.escape(fence_char)
                + r"{" + str(fence_len) + r",}[ \t]*$", inner)
            out.append("")
            i += 1
            if close:
                break
        return i

    lines = text.split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)
    # ``in_paragraph``: the previous content line was paragraph text, so an
    # indented line is a lazy paragraph continuation, NOT an indented code
    # block (CommonMark: an indented code block cannot interrupt a paragraph).
    # ``list_content_col``: the content column of the current (single-level)
    # list item — indented lines at/inside that column are list continuation,
    # and a fence or indented code block nested in the item is measured
    # RELATIVE to it (None = not inside a list item).
    in_paragraph = False
    list_content_col: int | None = None
    while i < n:
        line, bq_depth = _strip_blockquote(lines[i])
        # (a) fenced block opener — the indentation allowance widens inside a
        # list item (a fence nested at the item's content column is still a
        # fence; CommonMark allows up to 3 spaces past the content column).
        fence_allow = 3 + (list_content_col or 0)
        fence = re.match(
            r"^ {0," + str(fence_allow) + r"}(`{3,}|~{3,})(.*)$", line)
        if fence and (fence.group(1)[0] != "`" or "`" not in fence.group(2)):
            fence_char = fence.group(1)[0]
            fence_len = len(fence.group(1))
            fence_indent = len(re.match(r"^ *", line).group(0))
            out.append("")
            i = _consume_fence_body(i + 1, fence_char, fence_len,
                                    fence_allow, bq_depth)
            # A fence SHALLOWER than the item's content column is a top-level
            # block that ends the list; a fence at/inside the content column
            # is itself the item's content, so the item stays open.
            in_paragraph = False
            if list_content_col is not None and fence_indent < list_content_col:
                list_content_col = None
            continue
        # (b) blank line: closes any open paragraph.
        if line.strip() == "":
            out.append("")
            in_paragraph = False
            i += 1
            continue
        lead_cols = _indent_cols(line)
        # (c) indented code block — a line indented 4+ columns (4+ PAST the
        # item's content column when inside one) that is NOT a paragraph or
        # list-item continuation.
        code_cols = (list_content_col + 4) if list_content_col is not None else 4
        if lead_cols >= code_cols and not in_paragraph:
            out.append("")
            i += 1
            while i < n:
                inner = lines[i]
                for _ in range(bq_depth):
                    inner = re.sub(r"^ {0,3}> ?", "", inner, count=1)
                if _indent_cols(inner) < code_cols:
                    break
                out.append("")
                i += 1
            in_paragraph = False
            continue
        # (d) content line: strip inline code spans on this line only, then
        # update the block-context state for the NEXT line's classification.
        lm = re.match(r"^( {0,3})([-+*]|\d{1,9}[.)])([ \t]+|$)", line)
        if lm:
            # list item — record its content column (marker width + up to 4
            # spaces of marker whitespace; a bare marker counts as one).
            ws = lm.group(3)
            spaces = min(len(ws), 4) if ws else 1
            list_content_col = len(lm.group(1)) + len(lm.group(2)) + spaces
            # A fence may open ON the list-marker line (``- ``` ``): the item's
            # content is a code block starting at the content column.
            rest = line[len(lm.group(0)):]
            fm = re.match(r"^(`{3,}|~{3,})(.*)$", rest)
            if fm and (fm.group(1)[0] != "`" or "`" not in fm.group(2)):
                out.append("")
                i = _consume_fence_body(i + 1, fm.group(1)[0], len(fm.group(1)),
                                        list_content_col + 3, bq_depth)
                in_paragraph = False
                continue
            out.append(_strip_inline(line))
            in_paragraph = True
        elif re.match(r"^ {0,3}#{1,6}(?:[ \t]+|$)", line):
            # ATX heading — a block element, not paragraph text.
            out.append(_strip_inline(line))
            in_paragraph = False
            list_content_col = None
        elif lead_cols >= 4:
            # lazy paragraph continuation (inside a list item or a paragraph).
            out.append(_strip_inline(line))
            in_paragraph = True
        else:
            # ordinary paragraph text at the left margin.
            out.append(_strip_inline(line))
            in_paragraph = True
            list_content_col = None
        i += 1
    return "\n".join(out)


def pr_closing_issue_ids(pr: dict, repo: str) -> list[str]:
    """#1843 (Slice 1b): the issue Objects a PR's body CLOSES/FIXES/RESOLVES.

    Parses the PR body's closing-keyword references (GitHub's ``Closes #N``,
    ``Fixes owner/repo#N``, ``Resolves https://github.com/owner/repo/issues/N``)
    into the stable ``github-issue-{target_repo}-{number}`` Object ids those
    keywords link. Code is stripped FIRST via ``_strip_markdown_code`` —
    fenced blocks (``` and ~~~), 4-space/tab indented blocks, and per-line
    inline code spans including multi-backtick spans (`` `` `code` `` ``) —
    so a keyword that appears in any code form never links, and a stray
    unclosed backtick on one line cannot swallow references on the lines that
    follow it.

    #3998/D30: the body is read and then DISCARDED — this returns ids only,
    never a copy of the body text (the graph stores windows and hashes, never
    content copies). Deterministic, pure, and deduplicating (first-seen
    order). A same-repo reference uses ``repo`` as its target repo; a
    cross-repo/URL reference names its own.
    """
    body = str((pr or {}).get("body") or "")
    body = _strip_markdown_code(body)
    ids: list[str] = []
    seen: set[str] = set()
    for m in _PR_CLOSING_ISSUE_RE.finditer(body):
        if m.group(1) is not None:
            target_repo, num = repo, m.group(1)
        elif m.group(2) is not None:
            target_repo, num = m.group(2), m.group(3)
        else:
            target_repo, num = m.group(4), m.group(5)
        n = int(num)
        if n <= 0:
            continue
        oid = f"github-issue-{target_repo}-{n}"
        key = oid.lower()
        if key not in seen:
            seen.add(key)
            ids.append(oid)
    return ids


# ── Subjects ───────────────────────────────────────────────────────

def issue_to_subjects(issue: dict) -> tuple[list[dict], list[str]]:
    """Map issue author + assignees → SubjectAdded records + aboutSubject ids.

    Returns (subjects, about_subject_ids) — the entity path's
    ``github-user:*`` Subject nodes + ``aboutSubject`` edges.
    """
    n = _norm_issue(issue)
    subjects: list[dict] = []
    seen: set[str] = set()
    for login in [n["author"], *n["assignees"]]:
        if login and login not in seen:
            seen.add(login)
            subjects.append({
                "type": "SubjectAdded",
                "id": f"github-user:{login}",
                "name": login,
                "subject_kind": "naturalPerson",
            })
    return subjects, [s["id"] for s in subjects]


# ── Statements ─────────────────────────────────────────────────────

def statement_id(repo: str, number: int, content: str, version: int) -> str:
    """Deterministic statement id: ``pt_gh_{repo}_{n}_{sha256[:12]}_{v}``.

    The version suffix is per-issue MONOTONIC — a revert mints v+1 (never
    reuses a terminal id), so edit→supersede→revert stays current-truth
    correct (P1-2).
    """
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
    return f"pt_gh_{repo}_{number}_{digest}_{version}"


def external_id(repo: str, number: int) -> str:
    """Canonical statement externalId for an issue."""
    return f"github:issue:{repo}#{number}"


def issue_to_statements(issue: dict, repo: str, *, version: int = 1,
                        source_url: str | None = None) -> list[dict]:
    """Map a GitHub issue → statement Point records (1:1 issue↔statement).

    DORMANT — reserved for #1843 (issue impact analysis). The default
    ingest path is OBJECT-ONLY (#1844): the indexer no longer calls this;
    the machinery is preserved as the basis for the future analyzer.

    Each record carries id/content/pointKind/props where props obey the
    P2-6 contract — {externalId, extractedFrom, source, github_repo,
    github_number, github_url} ONLY. Never ``github_state``.

    The caller decides the version from the graph (monotonic count of
    statements with the externalId + 1) and performs the actual SDK write
    (probe-without-props → create-with-props two-phase).
    """
    n = _norm_issue(issue)
    if not n["title"] or not n["number"]:
        return []
    body = n["body"][:_MAX_BODY_CHARS]
    content = f"[{repo}] {n['title']}\n\n{body}"[:_MAX_CONTENT_CHARS]
    url = source_url or n["url"]
    return [{
        "id": statement_id(repo, n["number"], content, version),
        "content": content,
        "pointKind": "statement",
        "props": {
            "externalId": external_id(repo, n["number"]),
            "extractedFrom": url,
            "source": f"github:{repo}",
            "github_repo": repo,
            "github_number": n["number"],
            "github_url": n["url"],
        },
    }]


# ── Lifecycle diff ─────────────────────────────────────────────────

def diff_lifecycle(prev: dict | None, cur: dict) -> list[str]:
    """Transition suffixes for the state change prev→cur.

    ``prev=None`` (first ingest) → [] — creation is handled separately
    via ``issue_to_event(..., previous_state=None)`` → ``-created``.

    open→closed → ["closed"]; closed→open → ["reopened"];
    no state change → [].
    """
    if prev is None:
        return []
    p = _norm_issue(prev)
    c = _norm_issue(cur)
    if p["state"] == "open" and c["state"] == "closed":
        return [EVENT_SUFFIX_CLOSED]
    if p["state"] == "closed" and c["state"] == "open":
        return [EVENT_SUFFIX_REOPENED]
    return []
