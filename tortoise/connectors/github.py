"""P1-7 #6976 / GAP-11 #6998: GitHub connector — poll + webhook.

Zero Python deps. Uses `gh` CLI for polling + stdlib http.server for webhook.
Maps issues/PRs → 4-entity chain per ONTOLOGY_v2.5 §1.1:
  Source (github_issue) → Object (pm:issue) → Event (github.issue.*)
  + Subject (naturalPerson for author/assignees)

#1725 (Slice 0): all ontology mapping is DELEGATED to the shared stateless
`tortoise/github_map.py` — the SINGLE eventId/eventKind vocabulary (the
#1155 normalization; pm:cardCreated/pm:cardCompleted are retired in favor of
github.issue.open/github.issue.closed). These mappers are THIN WRAPPERS that
only adapt gh-CLI field naming (already handled by github_map's normalizer).
"""
from __future__ import annotations  # noqa: I001

import json
import hmac
import hashlib
import logging
import os
import subprocess
import threading
from datetime import UTC, datetime
from http.server import HTTPServer, BaseHTTPRequestHandler
from collections.abc import Mapping
from typing import Any, Callable  # noqa: UP035

logger = logging.getLogger(__name__)

#: Bound the sequential ``gh api .../check-runs`` calls one poll makes so a
#: busy repo cannot outrun the 120 s sync-job lease or the API budget.
_MAX_CHECK_RUN_SCANS_PER_POLL = 10


def _iso_instant(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except (ValueError, TypeError):
        return None


def _iso_le(left: str, right: str) -> bool:
    ldt, rdt = _iso_instant(left), _iso_instant(right)
    if ldt is not None and rdt is not None:
        return ldt <= rdt
    return left <= right

from tortoise import github_identity, github_map  # noqa: E402 — the shared #1725 mapper
from tortoise.connectors.event_feed import (  # noqa: E402
    ConnectorEvent,
    ConnectorEventBatch,
    WebhookNudge,
    stable_delivery_key,
)


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def _extract_label_prefix(labels: list[str], prefix: str) -> str | None:
    """Extract value after a label prefix. E.g., _extract_label_prefix(['complexity:micro'], 'complexity:') -> 'micro'."""
    for label in labels:
        if label.startswith(prefix):
            return label[len(prefix):]
    return None


def _webhook_item_state(item: dict, action: str) -> str:
    """The item state a GitHub webhook payload carries.

    GitHub stamps the item object (``issue``/``pull_request``) with its
    CURRENT state on EVERY action, and the payload agrees with the action on
    the transitions that change state (``closed`` ⇒ ``"closed"``,
    ``reopened`` ⇒ ``"open"``). The payload is therefore authoritative.
    Deriving the state from the action instead DISCARDS the payload's own
    ``state``, so a NON-transition action (``labeled``, ``edited``, …) on a
    closed item reads ``"open"`` where poll/REST/indexer read ``"closed"``:
    one unchanged item state hashes two ways and the Source version advances —
    a false ``stale`` on every such webhook. The action is only the fallback
    for a payload that omits the field.

    Casing and the ``MERGED`` fold are deliberately left to ``github_map``'s
    normalisers (``_norm_issue`` lower-cases; ``_norm_pr`` folds ``MERGED``
    onto ``closed`` and derives ``merged`` from ``merged_at``), so the webhook
    re-introduces no casing or merged divergence of its own.
    """
    state = str(item.get("state") or "").strip()
    if state:
        return state
    return "closed" if action == "closed" else "open"


class GitHubConnector:
    """Poll GitHub issues/PRs via `gh` CLI + optional webhook server."""

    def __init__(self, config: dict[str, Any] | None = None, api=None):
        cfg = config or {}
        self.repo = cfg.get("repo", "")
        self.state = cfg.get("state", "open")
        self.limit = int(cfg.get("limit", 100))
        self.webhook_port = int(cfg.get("webhook_port", 0))
        # Env var takes precedence over config for webhook_secret (#324)
        env_secret = os.environ.get("GITHUB_WEBHOOK_SECRET")
        self.webhook_secret = (
            env_secret if env_secret is not None else cfg.get("webhook_secret", "")
        )
        self.api = api
        self._event_clock = cfg.get("clock") or (
            lambda: datetime.now(UTC))
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._routing = self._load_routing()

    def _load_routing(self) -> dict:
        """Load entity routing config (#1395).

        Precedence: TORTOISE_ROUTING_CONFIG env var (user/customer file) >
        the packaged default (tortoise/config/routing.yaml, shipped in the
        wheel) > built-in {} fallback. A missing/unreadable/invalid user file
        falls back to the packaged default with a warning — never crashes.
        """
        import yaml

        def _load(path) -> dict | None:
            """Return the dict on success (even an empty dict), None on failure."""
            try:
                data = yaml.safe_load(path.read_text())
                return data if isinstance(data, dict) else None
            except Exception:
                return None

        # 1. User/customer override (#1395)
        override = os.environ.get("TORTOISE_ROUTING_CONFIG")
        if override:
            from pathlib import Path as _Path
            p = _Path(override)
            if p.is_file():
                loaded = _load(p)
                if loaded is not None:
                    return loaded  # even {} — an explicit "no routing" override
                logger.warning(
                    "TORTOISE_ROUTING_CONFIG=%s unreadable/invalid — falling back "
                    "to the packaged default", override,
                )
            else:
                logger.warning(
                    "TORTOISE_ROUTING_CONFIG=%s not found — falling back to the "
                    "packaged default", override,
                )

        # 2. Packaged default (wheel + editable installs; package-data)
        try:
            import importlib.resources as resources
            return _load(resources.files("tortoise").joinpath("config", "routing.yaml"))
        except Exception:
            return {}

    def _route_issue(self, labels: list[str]) -> dict:
        """Determine team + role for an issue based on routing config."""
        routing = self._routing
        label_map = routing.get("label_routing", {})
        repo_routing = routing.get("repo_routing", {}).get(self.repo, {})
        default_team = repo_routing.get("default_team", "")
        product = repo_routing.get("product", "")
        fallback = routing.get("attribution_fallback", "default_team")
        team = ""
        role = "product-implementer"
        for label in labels:
            if label in label_map:
                cfg = label_map[label]
                if cfg.get("team"): team = cfg["team"]  # noqa: E701
                if cfg.get("role"): role = cfg["role"]  # noqa: E701
        if not team:
            team = default_team
        if not team and fallback != "skip":
            team = "default" if fallback == "default_team" else ""
        return {"team": team, "role": role, "product": product}

    # ── Polling ─────────────────────────────────────────────────

    def poll(self) -> list[dict]:
        """Fetch issues + PRs via `gh` CLI → EventRecorded dicts."""
        if not self.repo:
            return []
        events: list[dict] = []
        events.extend(self._poll_issues())
        events.extend(self._poll_prs())
        return events

    def poll_raw_issues(self) -> list[dict]:
        """Fetch raw issue dicts from GitHub API (for entity extraction)."""
        if not self.repo:
            return []
        result = subprocess.run(
            [
                "gh", "issue", "list",
                "--repo", self.repo,
                "--state", self.state,
                "--limit", str(self.limit),
                "--json", "number,title,state,createdAt,closedAt,url,"
                          "labels,assignees,author,milestone,body",
            ],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            return []
        return json.loads(result.stdout)

    def _poll_issues(self) -> list[dict]:
        result = subprocess.run(
            [
                "gh", "issue", "list",
                "--repo", self.repo,
                "--state", self.state,
                "--limit", str(self.limit),
                "--json", "number,title,state,createdAt,closedAt,url,"
                          "labels,assignees,body",
            ],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            return []
        return [ev for issue in json.loads(result.stdout)
                if (ev := self._issue_to_event(issue))]

    def _poll_prs(self) -> list[dict]:
        result = subprocess.run(
            [
                "gh", "pr", "list",
                "--repo", self.repo,
                "--state", self.state,
                "--limit", str(self.limit),
                "--json", "number,title,state,createdAt,closedAt,mergedAt,url,"
                          "labels,assignees,body",
            ],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            return []
        return [ev for pr in json.loads(result.stdout)
                if (ev := self._pr_to_event(pr))]

    # ── Entity extraction (ONTOLOGY_v2.5 §1.1, PM domain extension) ────

    def _issue_to_entities(self, issue: dict) -> dict | None:
        """Map GitHub issue → entity chain (thin wrapper over github_map).

        Returns dict with: object (ObjectRegistered), event (EventRecorded),
        subjects (SubjectAdded list), about_subjects.
        Per ONTOLOGY_v2.5 §1.1: Object (pm:issue), Subject (naturalPerson).

        #1725: ALL mapping is delegated to `github_map` (the #1155 single
        vocabulary — eventKind github.issue.{state}, subject
        issue:{repo}#{n}); this method adds the connector's routing props
        (label-derived team/role/complexity) and the aboutSubject wiring.
        """
        number = issue.get("number")
        title = issue.get("title", "")
        if not title or not number:
            return None

        labels = [l.get("name", "") for l in (issue.get("labels") or [])]  # noqa: E741
        complexity = _extract_label_prefix(labels, "complexity:") or "standard"
        ux_rating = _extract_label_prefix(labels, "ux:") or ""
        route = self._route_issue(labels)

        # ingest() folds straight into the projection (no journal door), so
        # canonical drift state must not be stamped here — it would not
        # survive a replay. The journaled GitHubIndexer is the canonical writer.
        obj = github_map.issue_to_object(
            issue, self.repo, routed_team=route["team"],
            routed_role=route["role"], routed_product=route["product"],
            complexity=complexity, ux_rating=ux_rating,
            include_canonical=False)
        if obj is None:
            return None
        event = github_map.issue_to_event(issue, self.repo, previous_state=None)
        if event is None:
            return None
        subjects, about_subjects = github_map.issue_to_subjects(issue)

        return {
            "object": obj,
            "event": event,
            "subjects": subjects,
            "aboutSubjects": about_subjects,
        }

    def ingest(self, proj) -> int:
        """Poll + apply to projection. Returns count of applied events.
        Issues get entity chain: Object (pm:issue) + Event + Subjects + aboutSubject edges.
        PRs get event-only (existing behavior).

        #1155: the entity path is the canonical producer for issue Events —
        poll-path issue events are DEDUPED (skipped) when the entity chain
        covered the same issue, so one issue yields exactly ONE Event node.
        Both producers share the deterministic eventId
        `github-issue-{repo}-{n}-created`; the poll path remains the
        fallback producer (raw-issues fetch failure) and the PR producer.
        Entity chains are applied BEFORE the poll path so the produces edge
        always lands on the real pm:issue Object (id = entity_id) — never a
        name-stub with a random id.

        #9068: EVERY payload is built first and gated as ONE batch before the
        first ``apply``. The connector folds straight into the projection
        (no SDK door in front of it), so a record naming an unapproved pack
        namespace would install that pack by writing it. Validating first
        means a refusal leaves the graph untouched instead of half-imported,
        and the two batches share ONE approval-set read.
        """
        # Entity extraction for issues (ONTOLOGY_v2.5 §1.1, PM domain extension)
        try:
            raw_issues = self.poll_raw_issues()
        except Exception:
            raw_issues = []  # ponytail: gh CLI may fail, skip entity extraction

        count = 0
        covered_event_ids: set[str] = set()
        chains: list[dict] = []
        chain_records: list[dict] = []
        for issue in raw_issues:
            entities = self._issue_to_entities(issue)
            if not entities:
                continue
            covered_event_ids.add(entities["event"]["eventId"])
            chains.append(entities)
            if entities.get("object"):
                chain_records.append(entities["object"])
            if entities.get("event"):
                chain_records.append(entities["event"])
            chain_records.extend(entities.get("subjects") or ())

        # Poll path — PRs always (entity path doesn't cover PRs); issue
        # events only when the entity path did not cover them (#1155 dedup).
        poll_events = [ev for ev in self.poll()
                       if ev.get("eventId") not in covered_event_ids]

        # #9068: the gate — before any write, one approval-set read, both
        # batches. `_gate_kinds` returns the set it decided against so the
        # second call does not read the graph again (and returns the
        # "not read" sentinel when a batch names no pack, so a bare batch
        # never pays a whole-graph scan).
        from tortoise.connectors import _gate_kinds
        approved = _gate_kinds(proj, chain_records)
        _gate_kinds(proj, poll_events, approved=approved)

        bindings = github_identity.issue_bindings(
            proj, (r["targetObjectId"] for r in chain_records + poll_events
                   if r.get("sourceKind") == "github_issue" and r.get("targetObjectId")))
        github_identity.bind_records(bindings, chain_records + poll_events)

        for entities in chains:
            # Apply Object (ObjectRegistered → FalkorDB)
            if entities.get("object"):
                proj.apply(entities["object"])
                # Set routing properties (not handled by projection's _upsert_object)
                obj = entities["object"]
                proj.g.query(
                    "MATCH (o:Object {id: $id}) "
                    "SET o.routed_team = $team, o.routed_role = $role, o.routed_product = $product, "
                    "o.complexity = $complexity, o.ux_rating = $ux_rating",
                    params={
                        "id": obj.get("id"),
                        "team": obj.get("routed_team", ""),
                        "role": obj.get("routed_role", ""),
                        "product": obj.get("routed_product", ""),
                        "complexity": obj.get("complexity", "standard"),
                        "ux_rating": obj.get("ux_rating", ""),
                    },
                )

            # Apply Event (EventRecorded → FalkorDB)
            if entities.get("event"):
                proj.apply(entities["event"])

            # Apply Subjects (SubjectAdded → FalkorDB)
            for subj in entities.get("subjects", []):
                proj.apply(subj)

            # aboutSubject edges — Object → Subject (ONTOLOGY_v2.5 §2.2)
            obj_id = entities.get("object", {}).get("id", "")
            for sid in entities.get("aboutSubjects", []):
                if obj_id and sid:
                    proj.g.query(
                        "MATCH (o:Object {id: $oid}) "
                        "MATCH (s:Subject {id: $sid}) "
                        "MERGE (o)-[:aboutSubject]->(s)",
                        params={"oid": obj_id, "sid": sid},
                    )

            # #388: explicit Source → Object references wiring (belt-and-
            # suspenders next to the event-level sourceObjectId materialization
            # in _upsert_event — idempotent MERGE, no-op when the event already
            # wired it).
            source_url = entities.get("event", {}).get("sourceUrl")
            if obj_id and source_url:
                proj.link_source_to_entity(
                    source_url, obj_id, "Object",
                    entities.get("event", {}).get("sourceKind", "github_issue"),
                )

            count += 1

        for ev in poll_events:
            proj.apply(ev)
            count += 1
        return count

    # ── Webhook (GAP-11) ───────────────────────────────────────────

    def _fold_webhook_event(self, ev: dict, on_event=None) -> None:
        """#9068: the webhook's ONE write step — gate, then fold.

        Extracted so the handler and the tests call the SAME code: the gate
        used to live inline in ``do_POST``, where only an HTTP round-trip
        exercised it — moving it below ``proj.apply`` (or deleting it) red
        nothing in the suite.

        The gate runs BEFORE ``on_event``. The consumer callback is the
        caller's commit hook for a record that landed; firing it above the
        gate meant a REFUSED delivery still reached the consumer, and every
        retry fired it again for a write that never happened.

        Raises ``UnapprovedKindNamespace`` — a DETERMINISTIC refusal, answered
        422 by the handler (a retry refuses identically). The graph is
        untouched when it does, because the gate is the first thing that
        touches it.
        """
        proj = self.api.get_proj() if self.api else None
        if proj is not None:
            from tortoise.connectors import _gate_kinds
            _gate_kinds(proj, [ev])
            if ev.get("sourceKind") == "github_issue" and ev.get("targetObjectId"):
                bindings = github_identity.issue_bindings(proj, [ev["targetObjectId"]])
                github_identity.bind_records(bindings, [ev])
        if on_event:
            on_event(ev)
        if proj is not None:
            proj.apply(ev)

    def start_webhook(self, on_event: Callable[[dict], None] | None = None) -> int:
        """Start webhook server on configured port. Returns port number.
        Runs in a daemon thread; call stop_webhook() to shut down.
        """
        if not self.webhook_port:
            return 0

        # #331: double-start must be a no-op — a second HTTPServer on the
        # same port raises Address already in use and orphans the first
        # server + its thread (socket + thread leak).
        # #331 (review r2): a DEAD serve_forever thread is not a running
        # server — close its stale socket so the re-bind below succeeds
        # (previously: silent no-op with nothing serving).
        if self._server is not None:
            if self._thread is not None and self._thread.is_alive():
                return self.webhook_port
            try:  # noqa: SIM105
                self._server.server_close()
            except OSError:
                pass
            self._server = None
            self._thread = None

        secret = self.webhook_secret.encode() if self.webhook_secret else None
        connector = self  # capture for handler closure

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                sig = self.headers.get("X-Hub-Signature-256", "")

                # Verify signature if secret configured
                if secret and not _verify_sig(secret, sig, body):
                    self.send_response(403)
                    self.end_headers()
                    return

                try:
                    payload = json.loads(body)
                except json.JSONDecodeError:
                    self.send_response(400)
                    self.end_headers()
                    return

                event_type = self.headers.get("X-GitHub-Event", "")
                try:
                    ev = connector._webhook_to_event(event_type, payload)
                    if ev:
                        connector._fold_webhook_event(ev, on_event=on_event)
                except Exception as exc:
                    # #9068 review P3: a #5475 refusal is DETERMINISTIC — the
                    # same payload refuses identically on every retry, so the
                    # blanket 500 below would buy a retry loop, a traceback per
                    # delivery, and the loss of the refusal's own remedy text
                    # ("Next steps: … add the pack"). The SDK's error exists so
                    # a boundary can tell this apart from a transient failure,
                    # and ``hosted_api`` answers it 422 for the same reason —
                    # answer it the same way here.
                    from tortoise.sdk import UnapprovedKindNamespace
                    if isinstance(exc, UnapprovedKindNamespace):
                        out = str(exc).encode()
                        logger.warning(
                            "GitHub webhook refused (event=%s): %s",
                            event_type, exc)
                        self.send_response(422)
                        self.send_header("Content-Type", "text/plain")
                        self.send_header("Content-Length", str(len(out)))
                        self.end_headers()
                        self.wfile.write(out)
                        return
                    # #331: processing failures must be visible and answered
                    # with HTTP 500 — a silently dropped connection makes
                    # GitHub retry blindly with no server-side trace.
                    logger.exception(
                        "GitHub webhook processing failed (event=%s)",
                        event_type)
                    self.send_response(500)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()

            def log_message(self, format, *args):
                pass  # ponytail: suppress HTTP log noise

        self._server = HTTPServer(("127.0.0.1", self.webhook_port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.webhook_port

    def stop_webhook(self) -> None:
        if self._server:
            try:
                self._server.shutdown()
            finally:
                # #331: shutdown() stops serve_forever but does NOT release
                # the listening socket — without server_close() the port
                # stays bound and stop→restart fails with EADDRINUSE.
                self._server.server_close()
                self._server = None
                self._thread = None

    # ── Event mapping ──────────────────────────────────────────────

    def _issue_to_event(self, issue: dict) -> dict | None:
        """Poll-path issue event — thin wrapper over github_map.

        #1725: byte-identical to the shared vocabulary (previous_state=None
        ⇒ the `-created` event, kind github.issue.{state})."""
        return github_map.issue_to_event(issue, self.repo, previous_state=None)

    def _pr_to_event(self, pr: dict) -> dict | None:
        """PR event — thin wrapper over github_map (#1725)."""
        return github_map.pr_to_event(pr, self.repo)

    def _webhook_to_event(self, event_type: str, payload: dict) -> dict | None:
        """Map GitHub webhook event → EventRecorded (thin wrapper over
        github_map). Transitions mint transition ids (P2-7): action
        ``closed`` ⇒ ``-closed``, ``reopened`` ⇒ ``-reopened``; opening (no
        previous state) ⇒ ``-created``."""
        if event_type == "check_run":
            check_run = payload.get("check_run", payload)
            if not isinstance(check_run, dict):
                return None
            return github_map.check_run_to_event(check_run, self.repo)
        if event_type == "issues":
            issue = payload.get("issue", {})
            action = payload.get("action", "")
            # #8019: the digest's input is the canonical item-state projection,
            # and the entity/indexer producers supply the real label/assignee
            # lists, so the webhook must carry them too — otherwise `_norm_issue`
            # defaults the absent lists to `[]` and one unchanged item hashes
            # two ways, advancing the version on a producer switch. GitHub
            # includes both in the webhook `issue` object.
            content = {
                "labels": issue.get("labels"),
                "assignees": issue.get("assignees"),
                # #8010: the body's digest is part of the version, so the
                # webhook must carry the body too or one unchanged item hashes
                # two ways against the poll/REST producers (a false stale).
                "body": issue.get("body", ""),
            }
            entry = {
                "number": issue.get("number"),
                "title": issue.get("title", ""),
                # #8019: the payload's own `state` is authoritative (see
                # `_webhook_item_state`); the action decides only WHICH
                # transition was minted, never what state the item is in.
                "state": _webhook_item_state(issue, action),
                "createdAt": issue.get("created_at", ""),
                "closedAt": issue.get("closed_at"),
                "html_url": issue.get("html_url", ""),
                **content,
            }
            if action in ("closed", "reopened"):
                return github_map.issue_to_event(
                    entry, self.repo,
                    previous_state="open" if action == "closed" else "closed")
            return self._issue_to_event(entry)
        if event_type == "pull_request":
            pr = payload.get("pull_request", {})
            return self._pr_to_event({
                "number": pr.get("number"),
                "title": pr.get("title", ""),
                # #8019: as for issues, the payload's own `state` is
                # authoritative. GitHub's PR webhook `state` is only
                # `open`/`closed` (never `MERGED`); merged-ness rides in
                # `merged_at`, which `_norm_pr` folds into `state`+`merged`.
                "state": _webhook_item_state(pr, payload.get("action", "")),
                "createdAt": pr.get("created_at", ""),
                "closedAt": pr.get("closed_at"),
                "mergedAt": pr.get("merged_at"),
                "html_url": pr.get("html_url", ""),
                # #8019: carry the PR's label/assignee lists so the webhook's
                # digest matches the poll/REST producers' for one item state.
                "labels": pr.get("labels"),
                "assignees": pr.get("assignees"),
                # #8010: same for the PR body — its digest is item content.
                "body": pr.get("body", ""),
            })
        return None

    # ── Event feed (#7881) ─────────────────────────────────────────

    provider = "github"

    def _resolve_event_repo(self, connector: dict | None = None) -> str:
        cfg = (connector or {}).get("config")
        if isinstance(cfg, str):
            try:
                cfg = json.loads(cfg)
            except (ValueError, TypeError):
                cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        repo = cfg.get("repo") or self.repo or ""
        return str(repo).strip()

    def _verify_webhook_delivery(
        self,
        *,
        headers,
        body: bytes,
        secret: str | None = None,
        connector: dict | None = None,
    ) -> bool:
        """Constant-time HMAC verification for the event-feed ingress."""
        sec = secret
        if connector is not None:
            # Event-feed ingress path: prefer the per-connector secret handed
            # in (decrypted from credential_enc). None means no secret source
            # was available (env fallback allowed); "" means a credential
            # existed without a per-connector secret and must fail closed.
            if sec is None:
                env_secret = os.environ.get("GITHUB_WEBHOOK_SECRET")
                if env_secret is not None:
                    sec = env_secret
            if not sec:
                return False
        else:
            # Legacy single-tenant path keeps #324's env-over-config
            # precedence (adapter construction already folded config into
            # self.webhook_secret).
            if sec is None:
                env_secret = os.environ.get("GITHUB_WEBHOOK_SECRET")
                if env_secret is not None:
                    sec = env_secret
            if sec is None:
                sec = self.webhook_secret
        if not sec:
            return False
        header = _event_header(headers, "X-Hub-Signature-256")
        return _verify_sig(sec.encode(), header, body)

    verify_webhook = _verify_webhook_delivery

    def parse_webhook(
        self,
        *,
        event_type: str,
        payload: dict,
        headers=None,
        connector: dict | None = None,
    ) -> WebhookNudge | None:
        """Reduce a verified GitHub delivery to a content-free re-diff nudge.

        The webhook never carries graph content: it enqueues a scoped poll on
        the durable worker. Only the event classes this feed serves nudge a
        poll; ``ping``/unrelated events are acknowledged and ignored.
        """
        if event_type not in ("issues", "pull_request", "check_run"):
            return None
        action = str((payload or {}).get("action") or "")
        if event_type == "issues" and action not in (
                "opened", "closed", "reopened", "deleted"):
            return None
        if event_type == "pull_request" and action not in (
                "opened", "closed", "reopened"):
            return None
        if event_type == "check_run" and action not in (
                "completed", ""):
            return None
        repo = self._resolve_event_repo(connector)
        payload_repo = ""
        raw_repo = (payload or {}).get("repository")
        if isinstance(raw_repo, dict):
            payload_repo = str(raw_repo.get("full_name") or "")
        if (repo and payload_repo
                and github_identity.repo_key(repo) != github_identity.repo_key(payload_repo)):
            return WebhookNudge(
                provider="github",
                delivery_key=_event_header(headers, "X-GitHub-Delivery")
                or stable_delivery_key(event_type, repo, payload_repo),
                event_type=event_type,
                locator=repo,
                ignored=True,
                reason="repo_mismatch",
            )
        ident: object = ""
        if event_type == "issues":
            issue = (payload or {}).get("issue") or {}
            ident = f"{issue.get('number', '')}:{issue.get('updated_at', '')}:{issue.get('closed_at', '')}"
        elif event_type == "pull_request":
            pr = (payload or {}).get("pull_request") or {}
            ident = f"{pr.get('number', '')}:{pr.get('updated_at', '')}:{pr.get('merged_at', '')}"
        elif event_type == "check_run":
            cr = (payload or {}).get("check_run") or {}
            ident = f"{cr.get('id', '')}:{cr.get('conclusion', '')}"
        delivery_id = _event_header(headers, "X-GitHub-Delivery")
        delivery_key = delivery_id or stable_delivery_key(
            event_type, repo or payload_repo, action, ident)
        return WebhookNudge(
            provider="github",
            delivery_key=delivery_key,
            event_type=event_type,
            locator=repo or payload_repo,
        )

    @staticmethod
    def _credential_token(credential: str | None) -> str | None:
        if not credential:
            return None
        text = str(credential).strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                for key in ("access_token", "token", "gh_token"):
                    value = parsed.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
        return text or None

    def _gh_api_json(
        self,
        path: str,
        *,
        paginate: bool = False,
        credential: str | None = None,
    ):
        """Fetch one GitHub REST resource via ``gh api`` (injectable seam)."""
        cmd = ["gh", "api"]
        if paginate:
            cmd.extend(["--paginate", "--slurp"])
        cmd.append(path)
        env = None
        token = self._credential_token(credential)
        if token:
            env = {**os.environ, "GH_TOKEN": token}
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=60, env=env)
        if result.returncode != 0:
            raise RuntimeError(
                f"github_event_fetch_failed: rc={result.returncode}")
        raw = result.stdout.strip()
        if not raw:
            return []
        data = json.loads(raw)
        # ``--slurp`` wraps each page in a list. A single-page array is
        # still wrapped ([[...]]); flatten one level when every element
        # is itself a list.
        if (paginate and isinstance(data, list) and data
                and all(isinstance(page, list) for page in data)):
            flat: list[Any] = []
            for page in data:
                flat.extend(page)
            return flat
        return data

    def _fetch_pull_head_shas(
        self, repo: str, *, credential: str | None = None,
    ) -> dict[int, str] | None:
        """Return PR head SHAs, or ``None`` when the listing could not be read.

        ``None`` is distinct from ``{}`` (a legitimately empty listing): the
        caller must not latch a check-run baseline on an unreadable listing.
        """
        try:
            rows = self._gh_api_json(
                f"repos/{repo}/pulls?state=open&sort=updated&direction=desc&per_page=100",
                credential=credential,
            )
        except Exception:
            return None
        out: dict[int, str] = {}
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                number = row.get("number")
                head = row.get("head")
                sha = head.get("sha") if isinstance(head, dict) else None
                if number is not None and sha:
                    out[int(number)] = str(sha)
        return out

    def _fetch_check_runs(
        self,
        repo: str,
        sha: str,
        *,
        credential: str | None = None,
    ) -> list[dict]:
        if not sha:
            return []
        data = self._gh_api_json(
            f"repos/{repo}/commits/{sha}/check-runs?per_page=100",
            paginate=True,
            credential=credential,
        )
        if isinstance(data, dict):
            runs = data.get("check_runs")
            return [r for r in (runs or []) if isinstance(r, dict)]
        if isinstance(data, list):
            out: list[dict] = []
            for entry in data:
                if not isinstance(entry, dict):
                    continue
                runs = entry.get("check_runs")
                if isinstance(runs, list):
                    out.extend(r for r in runs if isinstance(r, dict))
                elif "id" in entry:
                    out.append(entry)
            return out
        return []

    @staticmethod
    def _issue_record_event(
        item: dict,
        repo: str,
        previous_state: str | None,
        updated_at: str,
    ) -> tuple[dict | None, tuple[dict, ...]]:
        """Build the canonical issue event + its Object/Subject records."""
        ev = github_map.issue_to_event(
            item, repo, previous_state=previous_state)
        if ev is None:
            return None, ()
        ev = dict(ev)
        if updated_at:
            ev["observedAt"] = updated_at
        obj = github_map.issue_to_object(
            item, repo, include_canonical=True)
        subjects, _ = github_map.issue_to_subjects(item)
        records: list[dict] = []
        if obj is not None:
            records.append(obj)
        records.extend(subjects)
        records.append(ev)
        return ev, tuple(records)

    def poll_events(
        self,
        *,
        connector: dict,
        cursor: dict | None,
        credential: str | None,
    ) -> ConnectorEventBatch:
        """Cursor-based GitHub event poll (reconciliation source of truth).

        Reads issues/PRs updated since the composite ``(updated_at, number)``
        cursor and emits deterministic lifecycle events for newly seen items
        and state transitions. Check-run completions are polled for the head
        SHAs of recently updated PRs and filtered by their completion
        watermark. A missed webhook is healed here on the next scheduled or
        re-diff poll.
        """
        from tortoise.connectors.sync_worker import SyncPermanentError

        repo = self._resolve_event_repo(connector)
        if not repo:
            raise SyncPermanentError("github_repo_not_configured")
        token = self._credential_token(credential)
        cur = dict(cursor or {})
        prev_updated = str(cur.get("issues_updated_at") or "")
        try:
            prev_number = int(cur.get("issues_number") or 0)
        except (TypeError, ValueError):
            prev_number = 0
        def _safe_dict(value) -> dict:
            return dict(value) if isinstance(value, Mapping) else {}

        def _safe_list(value) -> list:
            return list(value) if isinstance(value, (list, tuple)) else []

        def _safe_int(value) -> int:
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0

        states = _safe_dict(cur.get("states"))
        check_run_seen = _safe_dict(cur.get("check_run_seen"))
        watched_shas = [str(s) for s in _safe_list(cur.get("check_run_shas"))
                        if s]
        baseline_initialized = bool(cur.get("check_run_baseline_initialized"))
        pending_baseline = [str(s) for s in _safe_list(
            cur.get("check_run_pending_baseline_shas")) if s]
        baseline_at = str(cur.get("check_run_baseline_at") or "")
        scan_offset = _safe_int(cur.get("check_run_scan_offset"))
        webhook_nudge = cur.get("__trigger_event") == "check_run"

        def _touch(mapping: dict, key: str, value) -> None:
            mapping.pop(key, None)
            mapping[key] = value

        path = (
            f"repos/{repo}/issues?state=all&sort=updated&direction=asc"
            "&per_page=100"
        )
        if prev_updated:
            from urllib.parse import quote
            path += f"&since={quote(prev_updated)}"
        raw_items = self._gh_api_json(
            path, paginate=True, credential=token)
        items = [i for i in (raw_items if isinstance(raw_items, list) else [])
                 if isinstance(i, dict)]
        items.sort(key=lambda i: (
            str(i.get("updated_at") or i.get("updatedAt") or ""),
            int(i.get("number") or 0),
        ))

        events: list[ConnectorEvent] = []
        max_updated = prev_updated
        max_number = prev_number

        for item in items:
            updated = str(item.get("updated_at") or item.get("updatedAt") or "")
            try:
                number = int(item.get("number") or 0)
            except (TypeError, ValueError):
                continue
            if not number:
                continue
            if prev_updated and updated < prev_updated:
                continue
            is_pr = isinstance(item.get("pull_request"), dict)
            if is_pr:
                norm = github_map._norm_pr(item)
                state_key = f"pr:{number}"
                current_state = "merged" if norm["merged"] else norm["state"]
                previous = states.get(state_key)
                if previous is None or previous != current_state:
                    ev = github_map.pr_to_event(item, repo)
                    if ev is not None:
                        rec = dict(ev)
                        if updated:
                            rec["observedAt"] = updated
                        events.append(ConnectorEvent(
                            provider="github",
                            event_id=str(rec["eventId"]),
                            event_kind=str(rec["eventKind"]),
                            subject=str(rec.get("subject") or ""),
                            occurred_at=rec.get("endedAt") or updated or None,
                            delivery_key=f"poll:{rec['eventId']}:{current_state}",
                            records=(rec,),
                            world_coordinate=f"pr:{repo}#{number}",
                            signature=f"{current_state}|{updated}",
                        ))
                _touch(states, state_key, current_state)
            else:
                norm = github_map._norm_issue(item)
                state_key = f"issue:{number}"
                current_state = norm["state"]
                previous = states.get(state_key)
                if previous is None or previous != current_state:
                    ev, records = self._issue_record_event(
                        item, repo,
                        None if previous is None else previous,
                        updated,
                    )
                    if ev is not None:
                        events.append(ConnectorEvent(
                            provider="github",
                            event_id=str(ev["eventId"]),
                            event_kind=str(ev["eventKind"]),
                            subject=str(ev.get("subject") or ""),
                            occurred_at=ev.get("endedAt") or updated or None,
                            delivery_key=f"poll:{ev['eventId']}:{current_state}",
                            records=records,
                            world_coordinate=f"issue:{repo}#{number}",
                            signature=f"{current_state}|{updated}",
                        ))
                _touch(states, state_key, current_state)
            if (updated, number) > (max_updated, max_number):
                max_updated, max_number = updated, number

        # ── check-run completions (cursor-recovered, webhook-independent) ──
        # A completion does not bump the PR's updated_at, so a webhook nudge
        # must still find the SHA from the PR listing. A failed listing (`None`)
        # leaves the check-run cursor state untouched so the next poll retries
        # instead of latching a baseline over an unreadable listing.
        head_by_pr = self._fetch_pull_head_shas(repo, credential=token)
        if head_by_pr is not None:
            # Retain previously watched head SHAs when a PR merges/closes:
            # GitHub drops it from ``pulls?state=open`` immediately, but a
            # check run that completes after the merge must still be polled
            # (and a delivered check_run webhook nudge scans this set).
            open_shas = sorted(set(head_by_pr.values())) if head_by_pr else []
            prior_shas = sorted(set(watched_shas))
            watched_shas = open_shas[:100]
            seen_watched = set(watched_shas)
            for sha in prior_shas:
                if len(watched_shas) >= 100:
                    break
                if sha not in seen_watched:
                    watched_shas.append(sha)
                    seen_watched.add(sha)
            pending_set = set(pending_baseline)
            if not baseline_initialized:
                # The connector's first readable poll baselines the then-known
                # head SHAs at this instant: completions already finished are
                # historical; anything finishing after it emits.
                pending_set = set(watched_shas)
                baseline_at = self._event_clock().isoformat()
                baseline_initialized = True
            # A webhook nudge scans the whole (<=100) watched set so the
            # delivered check-run completion is recovered on the next poll; a
            # scheduled poll bounds its gh api calls to primary 5 + rotating 5.
            if webhook_nudge:
                scan_shas = list(watched_shas)
            else:
                n = len(watched_shas)
                primary = watched_shas[:min(5, n)]
                rest = watched_shas[5:]
                scan_shas = list(primary)
                if rest:
                    start = scan_offset % len(rest)
                    take = min(
                        _MAX_CHECK_RUN_SCANS_PER_POLL - len(primary),
                        len(rest))
                    scan_shas.extend(
                        rest[(start + i) % len(rest)] for i in range(take))
                    scan_offset = (start + take) % len(rest)
                else:
                    scan_offset = 0
            for sha in scan_shas:
                try:
                    check_runs = self._fetch_check_runs(
                        repo, sha, credential=token)
                except Exception:
                    # One SHA's transient error must not abort the whole poll
                    # (or freeze the cursor behind it); keep pending state for
                    # a later retry.
                    continue
                is_pending_baseline = sha in pending_set
                for check_run in check_runs:
                    ev = github_map.check_run_to_event(check_run, repo)
                    if ev is None:
                        continue
                    cr_id = str(check_run.get("id") or "")
                    conclusion = str(ev.get("conclusion") or "")
                    completed_at = str(
                        ev.get("endedAt")
                        or check_run.get("completed_at") or "")
                    seen_key = f"{sha}:{cr_id}:{conclusion}"
                    if seen_key in check_run_seen:
                        continue
                    _touch(check_run_seen, seen_key, conclusion)
                    if (is_pending_baseline and completed_at
                            and baseline_at
                            and _iso_le(completed_at, baseline_at)):
                        # Historical completion on a SHA first observed at the
                        # connector baseline: record seen, do not emit.
                        continue
                    events.append(ConnectorEvent(
                        provider="github",
                        event_id=str(ev["eventId"]),
                        event_kind=str(ev["eventKind"]),
                        subject=str(ev.get("subject") or ""),
                        occurred_at=ev.get("endedAt") or None,
                        delivery_key=f"poll:{ev['eventId']}",
                        records=(ev,),
                        world_coordinate=f"check_run:{repo}#{cr_id}",
                        signature=f"{conclusion}|"
                                  f"{check_run.get('completed_at') or ''}",
                    ))
                pending_set.discard(sha)
            pending_baseline = list(pending_set)[:100]
        else:
            scan_offset = _safe_int(cur.get("check_run_scan_offset"))
        # Bound the maps as LRU (updating an existing key moves it to the end);
        # admission also repairs a missing state via the frozen creation event.
        if len(states) > 2000:
            states = dict(list(states.items())[-2000:])
        if len(check_run_seen) > 2000:
            check_run_seen = dict(list(check_run_seen.items())[-2000:])
        next_cursor = {
            "repo": repo,
            "issues_updated_at": max_updated,
            "issues_number": max_number,
            "states": states,
            "check_run_shas": watched_shas,
            "check_run_seen": check_run_seen,
            "check_run_baseline_initialized": baseline_initialized,
            "check_run_pending_baseline_shas": pending_baseline,
            "check_run_baseline_at": baseline_at,
            "check_run_scan_offset": scan_offset,
        }
        return ConnectorEventBatch(
            events=tuple(events),
            next_cursor=next_cursor,
            metrics={
                "fetched_items": len(items),
                "events": len(events),
                "check_run_shas": len(watched_shas),
            },
        )


def _event_header(headers, name: str) -> str:
    if not headers:
        return ""
    target = name.lower()
    items = headers.items() if hasattr(headers, "items") else ()
    for key, value in items:
        if str(key).lower() == target:
            return str(value or "")
    return ""


def _verify_sig(secret: bytes, header: str, body: bytes) -> bool:
    """Constant-time HMAC-SHA256 verification of webhook signature."""
    if not header.startswith("sha256="):
        return False
    expected = hmac.new(secret, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={expected}", header)
