# Archived sdk-method `index_sources_from_directory` — REMOVED from the product surface (#11609).
#
# batch:   mcp-v2-hybrid
# reason:  replaced by the MCP v2 hybrid 2-layer surface (#17543, AD-6/AD-6b/AD-6e/AD-6g/AD-6h); clean break archived for recoverability
# source:  tortoise/sdk.py @ 047afff6939f648ed500c70b70a9d48ac376c075
#
# This file IS the source of record. To restore: copy each block below back into the
# file named in ITS OWN `verbatim from <path>` banner (one symbol can span more than
# one file), then run `uv run python tools/archive_surface.py check` (which fails
# while `archive/` and the live surface disagree).
#
# ⛔ NOT part of the product: not importable from `tortoise`, not served over MCP, and
#    not pointed at by any retired-forward name. Do not import this file.

ARCHIVED_KIND = 'sdk-method'
ARCHIVED_SYMBOL = 'index_sources_from_directory'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/sdk.py'
ARCHIVED_AT = '047afff6939f648ed500c70b70a9d48ac376c075'

# ── verbatim from tortoise/sdk.py ──

    def index_sources_from_directory(self, directory: str, *,
                                     file_type: str = "auto",
                                     corpus_name: str | None = None,
                                     extract_metadata: bool = True,
                                     llm_model: str | None = "gpt-5-mini",
                                     embedding_repair_backoff: float | None = None,
                                     progress_file: str | None = None) -> dict:
        """Read files off disk and register each as a source (row 15).

        Absorbs `index_directory`, `index_sessions` and `ingest_corpus`
        (bridge-table Part A: `index_sources_from_directory` <- 3 tools,
        "none — dispatch is by argument"). **Nothing is extracted** — this is
        the indexer, not `mine_knowledge_from_directory`; the distinction the
        beta doc calls unmissable is the one between these two names.

        `file_type` is the discriminator the members collapse onto:
        `auto` | `agent_session` | `meeting` | `doc`. The two legacy members
        are exactly two of those values — `index_sessions` indexed
        `agent_session`, `ingest_corpus` indexed `doc` — and both were
        self-declared DEPRECATED in favour of the unified `auto` walk this
        name now fronts. Routing them through ONE walker is the point of the
        retirement: the legacy branches carried a documented flag-semantics
        divergence (`_ingest_corpus` computed session embeddings even with
        `extract_metadata=False`, while the unified path short-circuits them),
        and a caller that keeps the old name keeps the old behaviour only
        through the retired MCP tool's own frozen body.

        Batched and resumable: `progress_file` is realpath-bounded and
        `embedding_repair_backoff` bounds the repair retries. See
        `_index_directory` for the return envelope and the #329 path bounds.
        """
        return self._index_directory(
            directory, file_type=file_type, corpus_name=corpus_name,
            extract_metadata=extract_metadata, llm_model=llm_model,
            embedding_repair_backoff=embedding_repair_backoff,
            progress_file=progress_file)
