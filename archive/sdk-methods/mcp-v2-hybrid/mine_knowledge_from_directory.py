# Archived sdk-method `mine_knowledge_from_directory` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'mine_knowledge_from_directory'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/sdk.py'
ARCHIVED_AT = '047afff6939f648ed500c70b70a9d48ac376c075'

# ── verbatim from tortoise/sdk.py ──

    def mine_knowledge_from_directory(self, directory: str, *,
                                      extract_entities: bool = True,
                                      progress_file: str | None = None,
                                      model: object = None,
                                      event_log_path: str | None = None) -> dict:
        """The same for a FOLDER of files, each mined by its own type (row 17).

        Absorbs `mine_corpus` (bridge-table Part A:
        `mine_knowledge_from_directory` <- 1 tool). It is the **batch form of
        `mine_knowledge_from_session`**, not a kind of indexing — which is why
        it is its own row instead of an `file_type` value on
        `index_sources_from_directory`: that name registers sources and
        extracts nothing, this one extracts and is the expensive call. The
        reply is `_mine_corpus`'s, unchanged.
        """
        return self._mine_corpus(
            directory, extract_entities=extract_entities,
            progress_file=progress_file, model=model,
            event_log_path=event_log_path)
