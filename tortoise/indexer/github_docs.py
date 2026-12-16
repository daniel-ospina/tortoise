"""GitHub ``docs/`` → staged corpus fetcher (#1726 / #1714 Slice 1).

Remote ``docs/`` folders become corpus documents (Sources only — NO claim
extraction; that is deferred follow-up #1724).

Phase 1 (fetch): Contents-API walk reusing the indexer httpx fetch pattern
(rate-limit backoff + pagination — ``GitHubIndexer._get``):
``GET /repos/{repo}/git/trees/{branch}?recursive=1`` (the GitHub recursion
cap's ``truncated`` flag is surfaced honestly in stats), filtered to
``docs/`` blobs, incremental **tree-by-sha** (an unchanged tree short-
circuits the whole walk), per-path **blob-sha dedup** (only changed blobs
are fetched — ``GET /repos/{repo}/git/blobs/{sha}``, base64 → UTF-8).

Phase 2 (stage): changed blobs are written under
``{TORTOISE_INGEST_BASE_DIR}/{org_id}/{repo}/...`` (org-partitioned —
org A blobs are never picked up by org B, T2-P2b). The staged corpus is
then ingested by the deterministic corpus pipeline (``index_directory`` —
``compute_file_hash`` dedup, ``derive_document_id``, classification), so an
unchanged re-ingest produces 0 new nodes (falsification (f)).

Input guards (T1-P16 + cycle-3, folded):
- **text-type guard**: binary / non-UTF-8 blobs are SKIPPED with an honest
  skipped count (never staged — the corpus pipeline is text-only).
- **max-blob-size constant**: oversized blobs are skipped BEFORE the fetch
  (the recursive-tree entry carries ``size``) with an honest skipped count.
- **atomic-or-reconciled staging**: per-file writes are atomic (temp +
  rename); a mid-walk failure cleans up THIS run's staged files (no half-
  fetched content for the next corpus pass) and the manifest is only
  updated on full success; files that disappear from the tree are removed
  on the next walk (reconciled — no stale files).

Fail-closed: the fetcher refuses to walk when ``TORTOISE_INGEST_BASE_DIR``
is unset (defense in depth — the hosted job is the primary tenant gate).
Every path segment written to disk is validated (no ``..`` / absolute
leak) — staging is server-owned by construction, never user-supplied.

Token scope: ``repo`` (covers the Contents API).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from tortoise.file_indexer import derive_document_id
from tortoise.indexer.github_indexer import (
    _GITHUB_API,
    GitHubFetchError,
    GitHubIndexer,
)

logger = logging.getLogger(__name__)

# Max staged blob size (input guard, T1-P16): a blob larger than this is
# skipped with an honest status — bounded well below TORTOISE_MAX_FILE_MB
# (50 MiB default) so the deterministic corpus pipeline's own size guard
# never trips on a file this fetcher staged.
MAX_DOCS_BLOB_BYTES = 1024 * 1024  # 1 MiB

# Path-segment validation for server-owned staging: org_id / repo
# segments must be conservative safe tokens (no traversal, no slashes).
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

# Branch fallback order (an explicit branch 404 → probe the defaults).
_BRANCH_FALLBACKS = ("master", "main")

# Approved opt-in repository path scopes for GitHub Docs indexing (#16034).
# Default stays strictly `docs/`; callers may opt into additional curated
# documentation surfaces without enabling an unrestricted repository scan.
DEFAULT_DOCS_PATH_SCOPES: tuple[str, ...] = ("docs",)
APPROVED_DOCS_PATH_SCOPES: tuple[str, ...] = ("docs", "readme", "adr", "handoffs")
_APPROVED_DOCS_PATH_SCOPE_SET: frozenset[str] = frozenset(APPROVED_DOCS_PATH_SCOPES)
_ADR_PREFIXES: tuple[str, ...] = ("adr/", "adrs/", "decisions/")
# Git tree modes for regular files; excludes symlinks (120000) and gitlinks (160000).
_REGULAR_FILE_MODES: frozenset[str] = frozenset({"100644", "100755"})


def normalize_docs_path_scopes(
    path_scopes: Iterable[str] | None = None,
) -> tuple[str, ...]:
    """Validate and canonicalize GitHub Docs path-selection scopes (#16034).

    * ``None`` → ``("docs",)`` (preserves the existing default scope).
    * An explicit sequence must name at least one member of
      :data:`APPROVED_DOCS_PATH_SCOPES`; unknown tokens, bare strings, or empty
      selections raise ``ValueError`` (fail-closed — never silently broadens to
      the full repository).
    * Returns a deduplicated tuple in canonical order so two equivalent scope
      sets compare equal for manifest short-circuiting and single-flight keys.
    """
    if path_scopes is None:
        return DEFAULT_DOCS_PATH_SCOPES
    if isinstance(path_scopes, (str, bytes)):
        raise ValueError(
            "path_scopes must be a sequence of scope names, not a bare string"
        )
    seen: set[str] = set()
    for raw in path_scopes:
        if not isinstance(raw, str):
            raise ValueError(
                f"invalid docs path scope {raw!r}; allowed: "
                f"{', '.join(APPROVED_DOCS_PATH_SCOPES)}"
            )
        token = raw.strip().lower()
        if token not in _APPROVED_DOCS_PATH_SCOPE_SET:
            raise ValueError(
                f"unknown docs path scope {raw!r}; allowed: "
                f"{', '.join(APPROVED_DOCS_PATH_SCOPES)}"
            )
        seen.add(token)
    if not seen:
        raise ValueError(
            "path_scopes must select at least one approved scope "
            f"({', '.join(APPROVED_DOCS_PATH_SCOPES)})"
        )
    return tuple(s for s in APPROVED_DOCS_PATH_SCOPES if s in seen)


def _path_matches_scopes(path: str, scopes: tuple[str, ...]) -> bool:
    """Return True iff a repo-relative POSIX tree path belongs to ``scopes``."""
    if not path or path.startswith("/") or ".." in Path(path).parts:
        return False
    if "docs" in scopes and path.startswith("docs/"):
        return True
    if "readme" in scopes and path == "README.md":
        return True
    if "adr" in scopes and path.startswith(_ADR_PREFIXES):
        return True
    return "handoffs" in scopes and path.startswith("handoffs/")


def _safe_segment(value: str, what: str) -> str:
    if not _SAFE_SEGMENT_RE.match(value):
        raise GitHubFetchError(
            f"unsafe {what} segment {value!r} for ingest staging (rejected)")
    return value


# Branch token for the tree URL (review P1-1): git refs may contain "/"
# (feature/x) but NEVER "..", "@{}", spaces, or control chars. "all" is the
# #1845 multi-branch marker handled by the caller, never a real ref.
# ⚠️ keep-in-sync with hosted_api._is_safe_branch — both guard the same
# client branch before URL interpolation (API layer + fetcher defense-in-
# depth); a charset change must land in BOTH.
_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{0,127}$")


def _safe_branch(branch: str) -> bool:
    """Git-ref-safe check for a branch interpolated into a GitHub URL.
    Rejects dot-segment traversal and git-ref-unsafe tokens (lossless —
    git refs can never contain "..")."""
    if not branch:
        return False
    if ".." in branch or "//" in branch:
        return False
    return bool(_SAFE_BRANCH_RE.match(branch))


class GitHubDocsIndexer(GitHubIndexer):
    """Contents-API docs fetcher: tree walk → changed-blob fetch → stage.

    Reuses ``GitHubIndexer``'s httpx fetch layer (``_get`` bounded
    retry-with-backoff on 429/5xx, terminal 401/403 ⇒ ``GitHubFetchError``).
    """

    # ── staging layout ─────────────────────────────────────────────

    @staticmethod
    def _ingest_base() -> str:
        """The server-owned sandbox root — fail-closed when unset."""
        raw = os.environ.get("TORTOISE_INGEST_BASE_DIR", "").strip()
        if not raw:
            raise GitHubFetchError(
                "TORTOISE_INGEST_BASE_DIR is not set — docs indexing "
                "requires a server-owned ingest sandbox; no staging writes "
                "performed")
        return os.path.realpath(os.path.expanduser(raw))

    @classmethod
    def org_root(cls, org_id: str) -> Path:
        """{base}/{org_id} — the org-partitioned ingest root.

        This is the CORPUS ROOT for the deterministic ingest: rel-paths
        embed ``{owner}/{repo}/docs/...`` so doc ids are REPO-UNIQUE (two
        repos with identical docs paths never share a Document node — the
        derive_document_id path-collision edge)."""
        base = cls._ingest_base()
        return Path(base) / _safe_segment(org_id, "org_id")

    @classmethod
    def _org_paths(cls, org_id: str, repo: str,
                    branch_label: str) -> tuple[Path, Path]:
        """(corpus_dir, manifest_path) under the org partition.

        #1845 (review P2-2): ALWAYS branch-qualified by the RESOLVED branch
        (branch_used after the main→master fallback). corpus_dir =
        {base}/{org_id}/{owner}/{repo}/{branch} — files at
        corpus_dir/docs/...; doc ids embed the branch so two branches with
        the same docs/ path never share a Document node, and a default walk
        vs "all branches" re-index of the same repo NEVER duplicates (same
        content → same resolved branch → same doc id). There is no legacy
        unqualified layout.

        manifest = {base}/{org_id}/.manifest/{owner}/{name}/{branch}.json
        (server-owned meta, OUTSIDE the indexed file set — non-md, ignored
        by the walk).
        """
        org = cls.org_root(org_id)
        parts = repo.split("/", 1)
        if len(parts) != 2:
            raise GitHubFetchError(f"invalid repo full-name {repo!r}")
        owner, name = parts
        _safe_segment(owner, "owner")
        _safe_segment(name, "repo")
        # Git branch names may contain `/` (feature/x) — collapse to a
        # safe filesystem segment (deterministic, collision-resistant:
        # a sha1 suffix only when the raw name is unsafe). The corpus
        # path must stay a single safe token: doc ids embed it, and
        # _safe_segment's no-slash rule would reject feature/x outright.
        if _SAFE_SEGMENT_RE.match(branch_label):
            safe_branch = branch_label
        else:
            safe_branch = re.sub(
                r"[^A-Za-z0-9._-]", "_", branch_label)
            safe_branch = f"{safe_branch}-{hashlib.sha1(branch_label.encode('utf-8')).hexdigest()[:8]}"
        return (org / owner / name / safe_branch,
                org / ".manifest" / owner / name / f"{safe_branch}.json")

    @staticmethod
    def _load_manifest(manifest_path: Path) -> dict:
        if not manifest_path.is_file():
            return {}
        try:
            with open(manifest_path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _write_manifest(manifest_path: Path, manifest: dict) -> None:
        """Atomic manifest write (temp + rename) — never a partial manifest
        for the next run to misread."""
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = manifest_path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(manifest, f, sort_keys=True)
        os.replace(tmp, manifest_path)

    # ── tree walk ──────────────────────────────────────────────────

    async def _get_tree(self, client, repo: str,
                        branch: str) -> tuple[dict, str, bool]:
        """Fetch the recursive tree for a branch (with fallback probes).

        Returns (tree_json, branch_used, fell_back). Both probes 404 ⇒
        GitHubFetchError (honest fail — the job reports it, never a silent
        empty walk). #1845 review P1-1: the branch is interpolated into the
        tree URL, so an unsafe branch (dot-segment traversal) is rejected
        HERE as defense-in-depth even though the API layer already
        allowlists it — the fetcher must never interpolate unvalidated
        input into a URL.
        """
        if not _safe_branch(branch):
            raise GitHubFetchError(
                f"unsafe branch {branch!r} for tree fetch (rejected)")
        candidates = [branch]
        for fb in _BRANCH_FALLBACKS:
            if fb not in candidates:
                candidates.append(fb)
        fell_back = False
        last_status = None
        for cand in candidates:
            url = (f"{_GITHUB_API}/repos/{repo}/git/trees/"
                   f"{cand}?recursive=1")
            r = await self._get(client, url)
            if r.status_code == 200:
                tree = r.json()
                if not tree.get("sha"):
                    raise GitHubFetchError(
                        f"tree response missing sha for {repo}@{cand}")
                return tree, cand, fell_back
            last_status = r.status_code
            fell_back = True
        raise GitHubFetchError(
            f"no usable branch for {repo} (branch {branch!r} → "
            f"{last_status})")

    @staticmethod
    def _docs_entries(
        tree: dict,
        *,
        path_scopes: Sequence[str] | None = None,
    ) -> list[dict]:
        """Recursive-tree regular-file blob entries matching ``path_scopes`` (path-sorted).

        Defaults to ``("docs",)`` when ``path_scopes`` is omitted. Rejects
        non-blob entries and non-regular git modes (e.g. symlinks ``120000``,
        submodules ``160000``) when ``mode`` is present.
        """
        scopes = normalize_docs_path_scopes(path_scopes)
        entries = []
        for e in tree.get("tree") or []:
            if e.get("type") != "blob":
                continue
            mode = e.get("mode")
            if mode is not None and str(mode) not in _REGULAR_FILE_MODES:
                continue
            path = e.get("path") or ""
            if not _path_matches_scopes(path, scopes):
                continue
            entries.append(e)
        return sorted(entries, key=lambda e: e.get("path", ""))

    # ── staging ────────────────────────────────────────────────────

    @staticmethod
    def _stage_path(corpus_dir: Path, entry_path: str) -> Path:
        """Corpus-relative target for a tree path — traversal-guarded.

        The tree path is split into segments and re-joined under the corpus
        dir; a ``..``/absolute segment or an out-of-root resolution is a
        hard error (defense in depth — the path originates from GitHub, but
        server-owned staging never trusts remote input).
        """
        if ".." in Path(entry_path).parts:
            raise GitHubFetchError(
                f"unsafe tree path {entry_path!r} (contains '..')")
        target = corpus_dir.joinpath(*Path(entry_path).parts)
        try:
            target.relative_to(corpus_dir)
        except ValueError:
            raise GitHubFetchError(
                f"tree path {entry_path!r} escapes the corpus dir") from None
        return target

    async def _fetch_blob(self, client, repo: str, entry: dict) -> bytes:
        """Fetch one blob (base64 → raw bytes)."""
        sha = entry.get("sha")
        if not sha:
            raise GitHubFetchError(f"blob entry missing sha: {entry}")
        r = await self._get(
            client, f"{_GITHUB_API}/repos/{repo}/git/blobs/{sha}")
        if r.status_code != 200:
            raise GitHubFetchError(
                f"GitHub blob fetch failed ({r.status_code}) for {repo} "
                f"{entry.get('path')}")
        payload = r.json()
        content = payload.get("content") or ""
        if payload.get("encoding") == "base64":
            try:
                return base64.b64decode(content)
            except (ValueError, TypeError) as e:
                raise GitHubFetchError(
                    f"blob base64 decode failed for {repo} "
                    f"{entry.get('path')}: {e}") from e
        return content.encode("utf-8") if isinstance(content, str) else content

    # ── top-level entry ────────────────────────────────────────────

    @classmethod
    def _staged_file_records(
        cls,
        *,
        org_root: Path,
        corpus_dir: Path,
        repo: str,
        branch_used: str,
        blobs: dict[str, str],
        changed_paths: set[str],
    ) -> list[dict[str, Any]]:
        """Build canonical staged-file descriptors for downstream extraction (#16034)."""
        records: list[dict[str, Any]] = []
        for rel_path, sha in sorted(blobs.items()):
            target = cls._stage_path(corpus_dir, rel_path)
            if not target.is_file():
                continue
            records.append({
                "repo": repo,
                "branch": branch_used,
                "path": rel_path,
                "blob_sha": sha,
                "staged_path": str(target),
                "doc_id": derive_document_id(target, org_root),
                "changed": rel_path in changed_paths,
            })
        return records

    async def walk_repo(self, org_id: str, repo: str, *,
                        branch: str = "main",
                        path_scopes: Sequence[str] | None = None) -> dict:
        """Fetch + stage ONE repo's selected documentation scopes under the org partition.

        Defaults to ``path_scopes=("docs",)`` (preserving existing behavior).
        Opt-in scopes (``"readme"``, ``"adr"``, ``"handoffs"``) are recorded in
        the manifest alongside ``tree_sha`` and ``branch`` so changing the
        selection on the same commit fetches newly included files and reconciles
        withdrawn scopes cleanly (#16034).

        #1845: the corpus + manifest are ALWAYS branch-qualified by the
        RESOLVED branch (branch_used after the main→master fallback), so
        doc ids stay BRANCH-UNIQUE and a later "all branches" re-index of
        the same repo never duplicates the default-walk docs (same content
        → same branch label → same doc id).

        Returns stats including ``path_scopes``, ``staged_files`` (canonical
        validated inventory for this walk), and ``changed_files`` (subset
        fetched and staged during this run). Raises ValueError for invalid
        ``path_scopes`` before any network/disk I/O, and GitHubFetchError on
        fetch/staging failure (leaving the prior manifest and files untouched).
        """
        scopes = normalize_docs_path_scopes(path_scopes)
        stats: dict[str, Any] = {
            "repo": repo, "branch": branch, "tree_sha": None,
            "tree_changed": True, "tree_truncated": False,
            "branch_fell_back": False, "docs_entries": 0,
            "blobs_fetched": 0, "blobs_unchanged": 0,
            "skipped_binary": 0, "skipped_oversized": 0,
            "files_staged": 0, "files_reconciled_removed": 0,
            "staged_corpus": "", "path_scopes": list(scopes),
            "staged_files": [], "changed_files": [], "errors": [],
        }
        client = await self._get_client()
        pending: list[tuple[Path, Path]] = []  # (temp, target) staged this run
        try:
            tree, branch_used, fell_back = await self._get_tree(
                client, repo, branch)
            stats["branch"] = branch_used
            stats["branch_fell_back"] = fell_back
            stats["tree_sha"] = tree.get("sha")
            org_root = self.org_root(org_id)
            # #1845: branch-qualified paths keyed on the RESOLVED branch
            # (see the docstring — always qualified, no legacy layout).
            corpus_dir, manifest_path = self._org_paths(
                org_id, repo, branch_label=branch_used)
            stats["staged_corpus"] = str(corpus_dir)
            manifest = self._load_manifest(manifest_path)
            manifest_blobs = manifest.get("blobs") or {}
            raw_manifest_scopes = manifest.get("path_scopes")
            try:
                manifest_scopes = (
                    normalize_docs_path_scopes(raw_manifest_scopes)
                    if raw_manifest_scopes is not None
                    else DEFAULT_DOCS_PATH_SCOPES
                )
            except ValueError:
                manifest_scopes = ()
            stats["tree_truncated"] = bool(tree.get("truncated"))
            entries = self._docs_entries(tree, path_scopes=scopes)
            stats["docs_entries"] = len(entries)

            # Fix 5 + #16034: never short-circuit a truncated tree (partial view)
            # or a changed path_scopes selection on the same commit, and confirm
            # every manifest-recorded file is still present on disk.
            if (not tree.get("truncated")
                    and tree.get("sha") == manifest.get("tree_sha")
                    and branch_used == manifest.get("branch")
                    and scopes == manifest_scopes
                    and all(self._stage_path(corpus_dir, p).is_file()
                            for p in manifest_blobs)):
                stats["tree_changed"] = False
                stats["staged_files"] = self._staged_file_records(
                    org_root=org_root,
                    corpus_dir=corpus_dir,
                    repo=repo,
                    branch_used=branch_used,
                    blobs=manifest_blobs,
                    changed_paths=set(),
                )
                await self._close()
                return stats

            kept: dict[str, str] = {}  # path -> sha we will keep staged on disk
            changed_paths: set[str] = set()
            for entry in entries:
                path = entry.get("path", "")
                sha = entry.get("sha")
                try:
                    size = int(entry.get("size") or 0)
                except (TypeError, ValueError):
                    size = 0
                # Fix 2a: oversized -> skip (NOT kept; stale file removed at
                # commit — never a staged file whose manifest sha was never
                # fetched).
                if size > MAX_DOCS_BLOB_BYTES:
                    stats["skipped_oversized"] += 1
                    continue
                target = self._stage_path(corpus_dir, path)
                # per-path blob-sha dedup — unchanged blob already staged on disk.
                if manifest_blobs.get(path) == sha and target.is_file():
                    stats["blobs_unchanged"] += 1
                    kept[path] = sha
                    continue
                data = await self._fetch_blob(client, repo, entry)
                # text-type guard: binary / non-UTF-8 blobs are skipped with
                # an honest count (never staged — the corpus pipeline is
                # text-only). NUL bytes catch UTF-8-decodable binary.
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    stats["skipped_binary"] += 1
                    continue
                if "\x00" in text:
                    stats["skipped_binary"] += 1
                    continue
                tmp = target.with_name(f".{target.name}.staging")
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(text)
                pending.append((tmp, target))
                kept[path] = sha
                changed_paths.add(path)
                stats["blobs_fetched"] += 1
                stats["files_staged"] += 1

            # ── COMMIT (only reached on full success) ──
            # 1. atomically move staged temp files into place.
            for tmp, target in pending:
                os.replace(tmp, target)
            # 2. remove stale files: any path the OLD manifest knew about that
            #    is no longer kept (deleted from tree, explicitly withdrawn via
            #    path_scopes, OR now skipped as oversized/binary) — Fix 2b.
            #    EXCEPT on a truncated tree: the recursive view is PARTIAL, so
            #    an IN-SCOPE path absent from the listing may simply sit beyond
            #    the truncation point — carry it forward instead of unlinking
            #    (never infer deletion from truncation; Fix 5 × 2b interaction).
            #    Paths belonging to an explicitly WITHDRAWN scope are still
            #    reconciled away so withdrawn files cannot leak into extraction.
            if tree.get("truncated"):
                for old_path, old_sha in manifest_blobs.items():
                    if old_path in kept:
                        continue
                    if _path_matches_scopes(old_path, scopes):
                        kept[old_path] = old_sha
                    else:
                        stale = self._stage_path(corpus_dir, old_path)
                        try:
                            if stale.is_file():
                                stale.unlink()
                                stats["files_reconciled_removed"] += 1
                        except OSError as e:
                            stats["errors"].append(
                                f"reconcile unlink {old_path}: {e}")
            else:
                for old_path in manifest_blobs:
                    if old_path in kept:
                        continue
                    stale = self._stage_path(corpus_dir, old_path)
                    try:
                        if stale.is_file():
                            stale.unlink()
                            stats["files_reconciled_removed"] += 1
                    except OSError as e:
                        stats["errors"].append(
                            f"reconcile unlink {old_path}: {e}")

            # Manifest only on FULL success — a failed run re-walks from the
            # old manifest (refetching everything changed since; idempotent).
            # ``kept`` records ONLY staged/unchanged paths — skipped blobs are
            # excluded so their stale files are reconciled next run.
            manifest = {
                "tree_sha": tree.get("sha"),
                "branch": branch_used,
                "path_scopes": list(scopes),
                "blobs": kept,
            }
            self._write_manifest(manifest_path, manifest)
            staged_files = self._staged_file_records(
                org_root=org_root,
                corpus_dir=corpus_dir,
                repo=repo,
                branch_used=branch_used,
                blobs=kept,
                changed_paths=changed_paths,
            )
            stats["staged_files"] = staged_files
            stats["changed_files"] = [f for f in staged_files if f["changed"]]
            await self._close()
            return stats
        except Exception as e:
            # Fix 1: on failure, discard ONLY the temp staging files; existing
            # corpus files + the manifest are left exactly as pre-run (a prior
            # successful corpus is never destroyed by a failed re-walk).
            for tmp, _target in pending:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError as ue:
                    logger.warning("docs staging cleanup failed for %s: %s",
                                   tmp, ue)
            await self._close()
            if isinstance(e, GitHubFetchError):
                raise
            raise GitHubFetchError(
                f"docs staging failed for {repo}: {e}") from e
