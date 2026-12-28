"""Embedding-based cross-vocabulary concept matching for Tortoise.

Different sources use different words for the same concepts. Term-index matching
finds 0 cross-lens connections; embeddings bridge that gap.

Threshold calibration (BAAI/bge-small-en-v1.5, measured 2026-08-21 for #1349):
    near-duplicate paraphrases ....... 0.89+   (NEAR_DUPLICATE_THRESHOLD = 0.89)
    dedup review band ................ 0.84    (DEDUP_REVIEW — sdk.py, T14)
    dedup auto-merge band ............ 0.94    (DEDUP_AUTO_MERGE — sdk.py, T14)
    cross-vocabulary paraphrase band . 0.72+   (DEFAULT_THRESHOLD = 0.72)
    unrelated / noise floor ........... below the 0.72 default band

Thresholds are model-specific — recalibrate when swapping the embedder.
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import math
import os
import struct
import threading
import time

import numpy as np

from . import (
    embed_gate,  # #5008: the S5 EMBED gate (which rows earn a vector)
    embed_seam,  # #14186: the ONE embedder seam (inprocess|worker|external)
)
from .env_truthy import env_flag  # #4097: the declared truthy contract
from .exceptions import FAILURE_KINDS, EmbedderUnavailableError  # #4861: the REQUIRED contract
from .heavy_imports import (  # #5718: the ONE heavy-import lock + its helpers
    import_sentence_transformer,
    import_tfidf_vectorizer,
    import_torch,
)
from .ids import content_hash
from .stored_form import is_verbatim


def _embedder_warmup_enabled() -> bool:
    """`TORTOISE_EMBEDDER_WARMUP` — the engine-init warm-up opt-in (default ON).

    #4097: the single resolution point (``EmbeddingModel.start_warm_up`` calls it),
    through the declared truthy contract; ``0``/``false``/``no``/``off`` opt out.

    #7809: this same flag also gates the HOSTED lifespan pre-warm
    (``tortoise.hosted_api._lifespan``), so ``TORTOISE_EMBEDDER_WARMUP=0``
    keeps both the SDK engine-init warm-up AND the hosted background load out.
    """
    return env_flag("TORTOISE_EMBEDDER_WARMUP", True)

logger = logging.getLogger(__name__)

# #5718: the ONE lock that serializes the heavy torch / sklearn / scipy imports,
# and the lock-taking helpers that own every heavy import in this package, live
# in ``tortoise.heavy_imports`` (a leaf module — see its docstring for the race,
# for why the invariant is symmetric, and for its machine check). The two
# helpers this module calls are imported above; every other call site imports
# its helper directly from ``tortoise.heavy_imports``.

# The active embedder — single source of truth for the production model id.
# #1349 embedder-selection swap (2026-08-21): bge-small replaces
# all-MiniLM-L6-v2 as the default (evidence gate: recall +15.7%, p=0.0005;
# HNSW spot-check cleared). Rotating the embedder = editing this line.
EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
#: #4194: the model's vector width, in ONE place. The Point HNSW index is
#: created with this width (tortoise/projection/__init__.py) and the vector leg
#: requires it, so a stored vector of any other length is not a near-miss — it
#: is a broken leg. The STORE declares this width to the write path
#: (``FalkorProjection.required_embedding_dim``), which routes through
#: :func:`encode_for_store` / :func:`encode_batch_for_store` — those degrade a
#: wrong-width row to ``None`` (fail-soft, LOGGED) rather than handing it to
#: ``vecf32``. A store with no vector index (the embedded brute-force lane)
#: declares ``None`` — it has no width to enforce, so the encoder's own width
#: governs.
EMBEDDING_DIM = 384
# Supply-chain pin (VULN-001, security review): resolved HF commit at bake time
# (2026-08-21). A mutable tag would silently serve tampered weights.
EMBEDDING_MODEL_REVISION = "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a"


def embedding_identity() -> tuple[str | None, str | None]:
    """The (model, revision) identity of the vectors the active embedder makes.

    #5004: the journal stores an embedding alongside THIS identity, so a replay
    can restore the recorded vector verbatim (R1, `docs/durability-posture.md`
    §3/§14.1 O1: the embedding STORES, it is not regenerated) and treat a
    model change as an explicit, recorded decision instead of a silent
    re-encode that yields a different graph.

    Resolved at CALL time, not import time, so a test (or a future operator
    swap) that rebinds the module constants is reflected by both the writer
    that stamps the identity and the replay that compares against it.
    """
    return EMBEDDING_MODEL, EMBEDDING_MODEL_REVISION


#: Defensive bound on a journalled vector's length. The writer emits exactly
#: `EMBEDDING_DIM`; a hand-edited/corrupt record must not make a rebuild
#: materialise an unbounded list. Far larger than any real width.
_MAX_JOURNALLED_VECTOR_LEN = 8192

#: #5277: bound on the diagnostic string kept in ``EmbeddingModel._last_error``.
#: A backstop only — the REQUIRED branch stores the short ``failure_kind``
#: instead, because ``EmbedderUnavailableError`` interpolates ``last_error``
#: into its own message and storing that re-nests the whole prior chain.
_MAX_LAST_ERROR_LEN = 500


# ── #10296: the embedder's intra-op thread pin ──────────────────────────────
#
# torch's intra-op pool defaults to ``nproc``, and for the calls THIS module
# makes — a handful of short texts, one call per point/turn — that default is
# not merely wasteful, it is 100x+ SLOWER, because the pool's barrier/sync cost
# dominates a forward pass this small. Measured 2026-10-31 on an 8-core x86_64
# box (a re-run of the benchmark #10296 carries), BAAI/bge-small:
#
#     threads   one 29-char text   one 32 x 200-word batch
#     1         45.3 ms           21.05 s
#     2         224.3 ms          18.47 s
#     4         2874.8 ms         24.05 s
#     8         5715.5 ms         17.04 s   <- torch's default here
#
# So the single-thread pool is the best or near-best choice in BOTH regimes
# (within ~20% of the fastest bulk time, and 126x faster on the short call the
# write path actually makes), and the cost stops scaling with how busy the host
# is — which is the property that failed CI: on the contended self-hosted pool
# one embedding cost seconds, every `tests/test_capture_session.py` item ran
# 40-90s instead of ~0.5s, and the REQUIRED `test-slow (e)` leg spent its whole
# 40m watchdog inside the embedding forward pass with 120 of 857 nodeids done
# (#10296; the same kill on main at run 40796571501).
#
# A bulk lane (backfill, longmem eval) can still widen the pool with
# ``TORTOISE_EMBED_THREADS`` — the pin is a DEFAULT, not a ceiling.
EMBED_THREADS_ENV = "TORTOISE_EMBED_THREADS"
#: The measured default. ONE thread; see the table above for why not ``nproc``.
EMBED_DEFAULT_INTRA_OP_THREADS = 1
#: BLAS-level siblings of the intra-op pool. ``torch.set_num_threads`` covers
#: the intra-op pool in THIS process; these cover the guard/child processes
#: (``tests/test_embedded_concurrency.py`` relies on the same trio, #10333) and
#: any library that sizes its own pool from the environment at import time.
_EMBED_THREAD_ENV_VARS = ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS")
#: What was actually applied, for :meth:`EmbeddingModel.status` — #10296 asks
#: for the pin to be OBSERVABLE so a later "why is CI slow" investigation does
#: not have to rediscover it.
_embed_thread_pin: dict | None = None


def resolve_embed_threads() -> tuple[int, str]:
    """``(threads, source)`` — the operator's pin, else the measured default.

    ``TORTOISE_EMBED_THREADS`` is read per call (not frozen at import) so a
    test, an operator or a bulk lane can retarget it; an unparseable or <1
    value is REFUSED with a warning and falls back to the default rather than
    silently disabling the pin (a ``set_num_threads(0)`` raises deep inside
    torch and would present as a load failure).

    This is the RESOLVER; what makes the lever reach torch is
    :func:`ensure_embed_threads` calling it on every encode (it re-pins when the
    resolved count no longer matches the applied one). Reading the env here and
    nowhere else would leave the lever load-time only.
    """
    raw = os.environ.get(EMBED_THREADS_ENV)
    if raw is not None and raw.strip():
        try:
            value = int(raw.strip())
        except ValueError:
            value = 0
        if value >= 1:
            return value, "env"
        logger.warning(
            "%s=%r is not a positive integer — using the measured default of %d"
            " thread(s)", EMBED_THREADS_ENV, raw, EMBED_DEFAULT_INTRA_OP_THREADS)
    return EMBED_DEFAULT_INTRA_OP_THREADS, "default"


def pin_embed_threads() -> dict:
    """Pin torch's intra-op pool (and its BLAS env) at embedder init.

    ⛔ Not *once*: this is the INITIAL pin. :func:`ensure_embed_threads`
    re-pins it on any later encode where ``TORTOISE_EMBED_THREADS`` resolves to
    a different count, so the operator lever is not load-time only (the
    docstring that said the lever was per-call while the encode path kept
    reading a frozen record was the #10010 review's P3-2).

    Returns ``{"threads", "source", "previous", "env_vars"}`` (``previous``
    is ``None`` when torch could not be imported, which is the designed
    zero-dependency path — the pin is then recorded as not applied rather than
    reported as applied). Never raises: a load that cannot pin its threads must
    still load.

    Implemented with ``torch.set_num_threads`` rather than environment alone
    because torch is already imported by the time sentence-transformers is
    built, so the env is too late for THIS process's intra-op pool; the env is
    still set (``setdefault``, so an operator's own value wins) for the BLAS
    trees and for any child process spawned later.

    ⛔ This call pins the LOAD thread, which is not where the forward passes
    run — see :func:`ensure_embed_threads` for the measured per-thread
    behaviour and the per-encode re-assert.

    **What the vendor does and does not promise** (the citation #10010's review
    asked for, because the re-assert rests on it and an uncited premise is what
    the next reader trusts): the ``torch.set_num_threads`` page
    (<https://docs.pytorch.org/docs/2.15/generated/torch.set_num_threads.html>,
    fetched 2026-10-31) says only *"Sets the number of threads used for intraop
    parallelism on CPU"* plus the warning that it *"must be called before
    running eager, JIT or autograd code"* — it promises **no** scope, and in
    particular does not guarantee the count is one process-wide value. It
    cannot be assumed either way, so it is MEASURED (see
    :func:`ensure_embed_threads`), and the re-assert is what makes the pin
    independent of the answer.
    """
    global _embed_thread_pin
    threads, source = resolve_embed_threads()
    previous: int | None = None
    applied = False
    try:
        torch = import_torch()
        previous = int(torch.get_num_threads())
        if previous != threads:
            torch.set_num_threads(threads)
        applied = True
    except Exception as e:  # noqa: BLE001, RUF100 — a pin must never fail a load
        logger.info("embedder intra-op thread pin skipped (torch unavailable): %s", e)
    env_set: list[str] = []
    for var in _EMBED_THREAD_ENV_VARS:
        if os.environ.get(var) in (None, ""):
            os.environ[var] = str(threads)
            env_set.append(var)
    record = {
        "threads": threads,
        "source": source,
        "previous": previous,
        "applied": applied,
        "env_vars": env_set,
    }
    _embed_thread_pin = record
    if applied:
        logger.info(
            "embedder intra-op threads pinned to %d (was %s, source=%s) — "
            "%s overrides for a bulk lane (#10296)",
            threads, previous, source, EMBED_THREADS_ENV)
    return record


def embed_thread_pin() -> dict | None:
    """The last applied pin, or ``None`` before the embedder was loaded."""
    return _embed_thread_pin


def ensure_embed_threads() -> None:
    """Re-assert the pin on THIS thread, immediately before a forward pass.

    ⛔ ``torch.set_num_threads`` is **not** one process-wide scalar, and the
    vendor docs do not claim it is: the ``set_num_threads`` page
    (<https://docs.pytorch.org/docs/2.15/generated/torch.set_num_threads.html>,
    fetched 2026-10-31) says only *"Sets the number of threads used for intraop
    parallelism on CPU"* and that it *"must be called before running eager, JIT
    or autograd code"* — no scope sentence either way. So this is MEASURED.
    torch 2.13.0+cu130, main thread set to 2, then a worker:

        worker sets 1  -> worker reads 1, a NEW thread spawned INSIDE the
                          worker reads 1, and the main thread still reads 2

    (reproduce with the two-thread probe in
    ``tests/test_embeddings.py::test_the_thread_pin_is_not_one_process_wide_scalar``).
    Two readings follow, and both are load-bearing here: the count a forward
    pass uses follows the CALLING thread's own context (so a thread that set
    its own count keeps it), and a new thread inherits its CREATOR's count
    rather than the process-global one — which is why there is no "correct"
    single value to write at load time only.

    The load runs on a WORKER thread (``EmbeddingModel.__init__``), so pinning
    only there is exactly the kind of "applied, but not where it matters" fix
    #10296 is about: the forward pass runs on whichever thread calls ``encode``.

    So every encode site calls this first. When the count already matches it is
    an env read plus two C calls and a no-op; when the operator has moved
    ``TORTOISE_EMBED_THREADS`` since the load it ALSO retargets the applied pin
    and republishes it (``status()`` reads it) — because a lever that only
    reaches torch at load time is not the lever this module documents, and an
    operator who widened it on a slow bulk lane would otherwise watch the
    observable pin keep reporting the old value. It never raises (a pin must
    never fail a write).
    """
    global _embed_thread_pin
    record = _embed_thread_pin
    threads, source = resolve_embed_threads()
    try:
        torch = import_torch()
        if record is not None and record.get("threads") != threads:
            # The lever moved AFTER the load. Republish the applied pin and
            # refresh ONLY the env vars this pin owns (``pin_embed_threads``
            # records the ones it set) — a var the operator set themselves is
            # deliberately not in that list and is never overwritten.
            previous = int(torch.get_num_threads())
            owned = list(record.get("env_vars") or ())
            for var in owned:
                os.environ[var] = str(threads)
            _embed_thread_pin = record = {
                "threads": threads,
                "source": source,
                "previous": previous,
                "applied": True,
                "env_vars": owned,
            }
            logger.info(
                "embedder intra-op threads retargeted to %d (was %s, source=%s)"
                " — %s is re-read on every encode, not only at load (#10296)",
                threads, previous, source, EMBED_THREADS_ENV)
        if int(torch.get_num_threads()) != threads:
            torch.set_num_threads(threads)
    except Exception as e:  # noqa: BLE001, RUF100 — never fail an encode
        logger.debug("embedder thread pin not re-asserted on this thread: %s", e)


#: The payload key that records the WIDTH a journalled vector's text was
#: written at (#11821 P0). ``f32`` means "every element is stored at the
#: float32 the embedder produced, printed as the shortest decimal that rounds
#: back to it"; ``f64`` means "left at its own width" — a caller-owned
#: (``embedding_verbatim``) or PRESERVED (``embedding_preserved``) vector, which
#: this seam must never narrow (#5004 round-7: a caller vector keeps its RAW
#: form).
#:
#: ⛔ ABSENT MEANS "PRE-CHANGE / FOREIGN RECORD", never an error. Every journal
#: written before #11821 carries a widened float64 list and no marker, and a
#: reader must keep replaying it exactly as it always did — the marker is a
#: recorded FACT about the text, not a precondition for reading it.
#:
#: It is a DESCRIPTION of the payload, exactly like ``embedding_model`` /
#: ``embedding_revision`` / ``embedding_text_hash`` / ``embedding_preserved``:
#: never a node property, never a record column, and refused from callers in
#: every one of the homes those declarations live in
#: (`projection.entities._POINT_HANDLED`, which is where
#: `embedding_model`/`embedding_revision`/`embedding_text_hash` and
#: `embedding_preserved` are declared BY NAME — ⛔ cited by CONSTANT, never by
#: line number: two integers (`:2375`, `:2390`) were carried here and went stale
#: twice, once before the change that wrote them and once after (#11859).
#: `_META_KEYS` is NOT one of those homes for the identity keys: it holds only
#: `embedding_width` of this family. The rest —
#: `projection.entities._META_KEYS`, `record_projection`'s record-meta set,
#: `consistency._EXCLUSION_REASONS`, `mcp_server._SERVER_MANAGED_PROPS`,
#: `sdk._sanitize_props`, `api.EventAPI.add_point`'s forged-key refusal, and
#: `record_projection.TURNS_SNAPSHOT_OPTIONAL_KEYS` for the carrier — eight in
#: all, each pinned somewhere that can redden).
JOURNAL_VECTOR_WIDTH_KEY = "embedding_width"
#: The vector is stored at the embedder's own float32, shortest round-trip text.
JOURNAL_VECTOR_WIDTH_F32 = "f32"
#: The vector is stored at whatever width its owner wrote — untouched.
JOURNAL_VECTOR_WIDTH_F64 = "f64"
#: Payload marker on a re-emitted snapshot that deliberately OMITS the duplicate
#: vector (``PointPromoted``, #17426). The creating record owns the vector and
#: its attestation; replay preserves the existing node's vector instead of
#: re-encoding (an absent key with no marker is a legacy record and recomputes).
JOURNAL_EMBEDDING_OMITTED_KEY = "embedding_omitted"


def shortest_float32_vector(vector: list[float]) -> list[float] | None:
    """``vector`` as the float64s whose text is the shortest float32 round trip.

    #11821 P0: the journal wrote 21.9 chars/float because the embedder's
    **float32** output was widened to float64 and printed at float64's shortest
    repr (17 significant digits). The extra digits are a property of the
    conversion, not of the vector — so the value is stored at the precision it
    was produced at, and the TEXT is what gets smaller.

    WHY THE VALUE IS QUANTISED, and not just the text (the decisive reason):
    :func:`json.dumps` prints ``float.__repr__``, and there is no hook for it —
    the C and Python encoders both call it directly, so a ``float`` subclass's
    ``__repr__`` is IGNORED (measured: ``json.dumps([F(0.1)])`` → ``[0.1]``, not
    the subclass's text). Formatting at the printer would therefore need a
    private-API encoder AND would leave the payload holding 17-digit values
    while the journal holds 9 — so a LIVE write and a REPLAY of the same record
    would put different numbers in the record's ``embedding`` jsonb. Quantising
    here keeps the invariant exact instead of "equal at the store's width":
    ``json.loads(journal_text)["embedding"] == payload["embedding"]``, bit for bit.

    The returned floats are the float64s whose ``repr`` IS the shortest decimal
    that rounds back to the same float32, so every consumer sees:

    * the same float32 bits as the input (``struct``/``vecf32`` equality), and
    * a decimal text ~44 % shorter (measured on the pinned 384-d corpus:
      across #11821 P0: 8,414 B → 4,689 B, 21.9 → 12.2 chars/float (value + separators).

    ⛔ **NOT interchangeable with `stored_form.narrow_to_stored_width`**, and a
    reader must not swap one for the other. Both agree on the float32; they
    differ on what they RETURN. `narrow_to_stored_width` returns the binary
    widening — `0.1` → `0.10000000149011612`, 17 digits, what the engine holds
    — and it is the right answer for a COMPARISON between the record and the
    cache (#8615). This returns the SHORTEST DECIMAL for that float32 — `0.1`
    — which is the right answer for the journal's TEXT, and is deliberately
    OFF the float32 grid as a float64 (it must narrow to it).

    ``None`` means **this vector is NOT OURS to narrow**, and the caller must
    then leave the values ALONE and declare the width ``f64``. That is ONE
    question with three shapes, and they are one test — *is every element
    already a float32?*:

    * **over-range** (``1e300``) → the cast saturates to ``inf``;
    * **under-range** (``1e-300``) → the cast collapses to ``0.0``, destroying
      an element and recording the zero as the embedder's own;
    * **off-grid in range** (``0.1234567890123``, ``16777217.0`` which would
      silently lose a unit, ``1e-50``) → the cast rounds somebody's digits away.

    A value that IS a float32 subnormal (``float(np.float32(1e-45))``) is on the
    grid and DOES narrow; the literal ``1e-45`` (and ``0.1``, whose widening is
    ``0.10000000149011612``) is not, so hand over the widening, not the literal.

    ⛔ THE GRID CHECK IS THE OWNERSHIP TEST, and that is why it is primary. A
    vector a caller supplied reaches this seam WITHOUT `embedding_verbatim` on at
    least one path — `EventAPI.add_point(fields=…)` refuses that marker as a
    forged key and never mints it (the only marker that door mints is the WIDTH)
    — so "the marker is absent" is not evidence that the vector is ours. "Off the
    embedder's float32 grid" is:
    `encode_batch_for_store` returns ``vec.tolist()`` of a float32 array, so
    nothing our embedder emits can be off it.
    """
    values = [float(x) for x in vector]
    if not values:
        return []
    # Range FIRST, in plain Python: the numpyd cast below would otherwise emit
    # a `RuntimeWarning` ("overflow encountered in cast") — and the natural
    # suppression (`warnings.catch_warnings`) mutates PROCESS-GLOBAL filter
    # state on a path the SDK documents as concurrently written (#5612), where
    # two interleaved blocks can leave an `ignore` entry behind for the life of
    # the process. Refusing before the cast needs no suppression at all.
    f32_max = float(np.finfo(np.float32).max)
    if any(abs(value) > f32_max for value in values):
        return None
    # …then: is every element EXACTLY what a float32 widens to? (`nan` fails
    # here, since `nan != nan`.) This is the ownership test, not a tolerance.
    as_f32 = np.asarray(values, dtype=np.float32)
    if not np.array_equal(as_f32.astype(np.float64),
                          np.asarray(values, dtype=np.float64)):
        return None
    # `str` of a numpy float32 is the shortest decimal that round-trips to that
    # float32 (Dragon4 `unique=True` printing), and `float()` of it is therefore
    # the float64 whose own `repr` is that same short text — one step, no search.
    candidates = [float(str(np.float32(value))) for value in values]
    # Fail CLOSED on a numpy printing contract change (a shorter render that no
    # longer round-trips would silently narrow to a DIFFERENT float32): the
    # candidates must still be the same float32 as the input.
    if not np.array_equal(np.asarray(candidates, dtype=np.float32), as_f32):
        return None
    return candidates


def omit_journal_embedding(payload: dict) -> dict:
    """Drop a re-emitted snapshot's duplicate vector and declare the omission."""
    for key in ("embedding", JOURNAL_VECTOR_WIDTH_KEY,
                "embedding_model", "embedding_revision",
                "embedding_text_hash", "embedding_preserved"):
        payload.pop(key, None)
    payload[JOURNAL_EMBEDDING_OMITTED_KEY] = True
    return payload


def stamp_journal_embedding(payload: dict, *, creating: bool,
                            omit_embedding: bool = False) -> dict:
    """#5004: normalise and stamp a point payload's embedding + its identity.

    THE single seam both journal producers use (`TortoiseSDK._emit_event`,
    `EventAPI._point`, and the capture turn loop), so they cannot drift.

    **PRESENCE IS OWNERSHIP.** A producer that owns the field sets
    ``payload["embedding"]`` (to the vector, or to ``None`` when it genuinely
    has none) BEFORE calling. The key being present is what tells the replay
    "the journal owns this field for this id — do NOT recompute" — which is how
    a re-capture made while the embedder is unavailable keeps its PRESERVED
    vector, instead of the replay inventing a new one (round-3 review). A key
    that is ABSENT means a legacy/foreign record, where recomputation is the
    only available behaviour.

    R1 (`docs/durability-posture.md` → *Derived properties that are
    STORED, not recomputed*: the design source is
    `docs/architecture/STORAGE-ARCHITECTURE.md` §3/§14.1 O1, landed via #5016)
    is that the
    embedding STORES —
    it is not regenerated on replay, because a re-embed is a RE-RUN: its output
    depends on model identity, revision and tokenizer, none of which the
    journal used to carry. So the payload carries the vector VERBATIM plus the
    identity it was computed under, and a replay restores it rather than
    silently producing a different graph from the same journal.

    ``creating`` gates the ATTESTATION, not the vector. `creating=True` stamps
    `embedding_text_hash` plus the model identity, because a creating event's
    vector was computed from the content in the same write. `creating=False`
    (a non-creating snapshot) stamps NO identity, because that vector may
    predate a model change and the record cannot attest its origin.

    ``omit_embedding=True`` is the #17426 shape for `PointPromoted`: the
    creating record owns the vector, so the duplicate array is dropped and
    :data:`JOURNAL_EMBEDDING_OMITTED_KEY` tells replay to preserve the existing
    node's vector (and never re-encode it). Historical rows that still carry
    `embedding` keep restoring it verbatim.

    **THE VECTOR'S WIDTH IS DECLARED HERE (#11821 P0).** The embedder emits
    **float32**; widening it to float64 and printing float64's shortest repr is
    a property of the CONVERSION, not more information (`float64(f32(x))`
    stores nothing the model produced), and it cost 21.9 chars/float — 8,414 B
    of a 9,176 B creating record. So a vector this seam knows is OURS is stored
    at float32 (see :func:`_stamp_journal_vector_width` and
    :func:`shortest_float32_vector`) and the payload says which width it got,
    in :data:`JOURNAL_VECTOR_WIDTH_KEY`. A CALLER-owned or PRESERVED vector is
    never narrowed — it declares ``f64`` and keeps its raw form (#5004
    round-7) — and a record written before this change carries no marker at
    all, which readers must keep accepting.

    Mutates and returns *payload*. A vector that cannot be normalised to a
    finite numeric list is replaced with ``None`` (the field stays OWNED) with
    a warning — never silently, and never allowed to reach the engine's
    `vecf32()` after a wipe: a journal record is a FILE (hand-editable,
    truncatable, writable by an older build), and `json` round-trips
    `NaN`/`Infinity` and unbounded ints by default.
    """
    if omit_embedding:
        return omit_journal_embedding(payload)
    if "embedding" not in payload:
        return payload
    raw = payload.get("embedding")
    vec: list[float] | None = None
    if raw is not None:
        # Accept ANY non-string iterable: the producers hand over a list, but a
        # graph read-back (`t.embedding` after a `vecf32` write, #5004 round-3)
        # can arrive as a numpy array or a driver vector type. A `dict` is not
        # a sequence of numbers and a `str` is a sequence of CHARACTERS —
        # both are refused rather than silently transposed.
        if isinstance(raw, (str, bytes, dict)):
            _drop_journalled_embedding(payload, "not a numeric sequence")
            return payload
        try:
            items = list(raw)
        except TypeError:
            _drop_journalled_embedding(payload, "not a numeric sequence")
            return payload
        if not items:
            _drop_journalled_embedding(payload, "empty")
            return payload
        if len(items) > _MAX_JOURNALLED_VECTOR_LEN:
            _drop_journalled_embedding(payload, "implausibly long")
            return payload
        vec = []
        for x in items:
            try:
                f = float(x)
            except (TypeError, ValueError, OverflowError):
                _drop_journalled_embedding(payload, "non-numeric element")
                return payload
            if not math.isfinite(f):
                _drop_journalled_embedding(payload, "non-finite element")
                return payload
            vec.append(f)
    payload["embedding"] = vec
    _stamp_journal_vector_width(payload)
    if (vec is not None and creating
            and not is_verbatim(payload)
            # #5004 round-3: a re-capture that did NOT encode a vector (the
            # embedder was unavailable) PRESERVES the node's existing one. The
            # vector may have been computed by a DIFFERENT model, so attesting
            # the ACTIVE one would record a false origin — and if the original
            # capture record is gone (retention, a journal enabled mid-stream)
            # the model change becomes SILENT, which is the failure R1 forbids.
            and not payload.get("embedding_preserved")):
        # Only a CREATING event may attest the vector's origin: its vector was
        # computed from the content in the same write.
        model, revision = embedding_identity()
        payload["embedding_model"] = model
        payload["embedding_revision"] = revision
        # #8488 scope 1 (schema A′, owner ruling #8932): the vector is computed
        # from ``embeddingText`` (the enriched text) when the node carries one,
        # so the hash attests THAT text — the text the vector describes — not
        # the raw ``content``. Absent (flag OFF, or a non-enriched Point) the
        # hash keeps its pre-#8488 meaning: ``content_hash(content)``.
        content = payload.get("embeddingText") or payload.get("content")
        if isinstance(content, str) and content:
            payload["embedding_text_hash"] = content_hash(content)
    else:
        # A RE-EMITTED snapshot (PointPromoted/…) carries the node's existing
        # vector, which may predate a model change — stamping the CURRENT
        # identity would mis-attest it. Drop both the text-hash and the
        # identity; the creating record owns the attestation, and the replay
        # restores this vector verbatim without claiming an origin. With NO
        # vector there is nothing to attest at all.
        payload.pop("embedding_text_hash", None)
        payload.pop("embedding_model", None)
        payload.pop("embedding_revision", None)
    return payload


def _is_shortest_f32_text(vector) -> bool:
    """Is ``vector`` already in THIS seam's own ``f32`` output form?

    #11835 review (P0): the idempotence arm above returned on the `f32` MARKER
    alone, so any payload carrying a stale marker kept it whatever its text
    said. This is the verification that makes the arm's claim true: it asks the
    text, not the marker, whether the values are the ``f32`` form — i.e. the
    shortest decimals that round back to the float32 each element widens to.

    Three answers, and only one of them is ``True``:

    * a non-numeric SEQUENCE (a ``str``, ``bytes`` or ``dict``) or an element
      that is not a finite number → ``False``: the seam never writes one, so no
      width it declared can describe it;
    * an element float32 cannot HOLD → ``False``: the narrowing never produces
      one (the check is ``struct.pack``, not a comparison with
      ``finfo(float32).max`` — see the comment on it);
    * every element the shortest float32 round trip of its own bits →
      ``True``.

    ``False`` is a FAIL-CLOSED answer everywhere it is used: the caller
    re-decides the width from the values, and an un-narrowable vector comes
    back ``f64`` with its values untouched — never a declaration its text does
    not earn.
    """
    # Refused for the same reason `stamp_journal_embedding` refuses them a few
    # lines up (``isinstance(raw, (str, bytes, dict))`` →
    # `_drop_journalled_embedding`): a `str` is a sequence of CHARACTERS and a
    # `dict` a sequence of KEYS, and `bytes` is an iterable of INTS
    # `[1.0, 2.0]` — reading any of them as numbers would answer "is every
    # element a float32" about the wrong thing, in the PERMISSIVE direction.
    if isinstance(vector, (str, bytes, dict)):
        return False
    try:
        values = [float(x) for x in vector]
    except (TypeError, ValueError, OverflowError):
        return False
    if not values:
        # An empty vector is representable at every width, and the narrowing
        # leaves it empty — `shortest_float32_vector` agrees (`[]`).
        return True
    for value in values:
        if not math.isfinite(value):
            return False
        # ⛔ THE RANGE GATE IS `struct.pack`, NOT A COMPARISON WITH THE BINARY
        # MAXIMUM. Two reasons, both measured: (1) the numpy float32 cast
        # returns `inf` outside the range and emits a `RuntimeWarning`, which
        # cannot be suppressed without mutating process-global filter state
        # (see :func:`shortest_float32_vector` on why that is refused) — where
        # `struct.pack` raises instead; (2) the largest float32's shortest
        # DECIMAL (`3.4028235e38`) is GREATER than
        # `finfo(float32).max` (`3.4028234663852886e38`) as a float64, so a
        # binary-max gate rejects this seam's OWN output for that one value,
        # falls through, and flips its declaration back to `f64` — re-opening
        # the idempotence bug this arm exists to close.
        try:
            struct.pack("<f", value)
        except OverflowError:
            return False
    # Widen each element to the float32 it names (in range, so the cast cannot
    # warn), then ask the module's own quantiser for the canonical text of
    # those bits. Equality with the payload is the whole test — and it keeps
    # ONE definition of "the shortest float32 form" (this function is a
    # READER of the quantiser, not a second spelling of it).
    widened = [float(np.float32(value)) for value in values]
    return shortest_float32_vector(widened) == values


def _stamp_journal_vector_width(payload: dict) -> None:
    """#11821 P0: narrow an OWN vector to float32 and DECLARE the width.

    Runs inside :func:`stamp_journal_embedding`, after the vector has been
    normalised to a finite numeric list and BEFORE the attestation branch — the
    object it mutates is the payload the journal will serialise and the replay
    will decode, so live and replay read one set of values.

    THREE OUTCOMES, and each one is a decision rather than a fallthrough:

    1. **No vector** (``None``, or the key absent — a foreign record) → no
       marker. There is nothing whose width could be declared.
    2. **A caller-owned or PRESERVED vector** (``embedding_verbatim`` /
       ``embedding_preserved``) → ``f64``, values UNTOUCHED. This is #5004
       round-7's rule read at the width rather than at the engine
       (``projection.FalkorProjection._rebuild_all_replay``'s ``embedding_verbatim`` restore
       guard: *"a CALLER-owned vector must keep its RAW form. `vecf32()` is the
       ONE form it must not take"* — the graph-only id's only restorer), and the
       storage form the same flag picks
       (``projection/entities.py::_upsert_point_props``: ``CASE WHEN
       $embedding_verbatim THEN $embedding ELSE vecf32($embedding)``, flag set by
       ``TortoiseSDK.create_point``'s ``_create_map["embedding_verbatim"]``).
       So a caller-owned vector is one the store must not re-encode — and this
       stamp must not either. That is
       the reason the marker exists at all: without it a later
       base64/width migration could narrow exactly the population the journal
       promised to keep raw, silently. The marker is stamped HERE, in the same
       PR as the narrowing, so that population is never unnamed.
    3. **A vector our embedder produced** → narrowed (see
       :func:`shortest_float32_vector`) and declared ``f32``.

    Which is correct for a NON-creating snapshot too (``OperatorPromoted`` &c.;
    ``PointPromoted`` omits the vector via ``JOURNAL_EMBEDDING_OMITTED_KEY``):
    the store writes ``vecf32($embedding)`` for every non-verbatim vector
    (`stored_form.node_statement`), so a non-verbatim vector the writer hands
    over is ALREADY on the float32 grid — narrowing it keeps the float32 bits
    the store holds AND shortens the text. The declaration is not, however, the
    only thing that moves: the payload's float64 becomes the shortest decimal
    for those bits, which is **not** a no-op on the value — see below.

    ⛔ IT IS NOT A NO-OP ON THE VALUE (#11835 review round 3, F1). The
    payload's float64 is REWRITTEN to the shortest decimal for those bits —
    `0.001230153371579945` (the store's widening) becomes `0.0012301534` — which
    is deliberately OFF the grid as a float64, exactly as
    :func:`shortest_float32_vector` says. So the journal's record and the node's
    `vecf32` widening still DIFFER as float64, and the record↔cache comparison
    must keep narrowing the truth side (`stored_form.narrow_to_stored_width` —
    `consistency._as_f32`, #8615). **That narrowing is not redundant; deleting it
    reports `field_mismatches` for every faithfully replayed vector.**
    """
    raw = payload.get("embedding")
    if raw is None:
        payload.pop(JOURNAL_VECTOR_WIDTH_KEY, None)
        return
    # The VERBATIM half is read through `stored_form.is_verbatim`, the module
    # that owns "may this vector be narrowed?" for the store — so this function
    # is a READER of that decision, not a second spelling of it. The second arm
    # is genuinely this seam's own: `embedding_preserved` marks a vector copied
    # from a PREVIOUS capture (which may be anyone's), and the turn carrier does
    # not carry the verbatim marker, so it is the only signal there.
    if is_verbatim(payload) or payload.get("embedding_preserved"):
        payload[JOURNAL_VECTOR_WIDTH_KEY] = JOURNAL_VECTOR_WIDTH_F64
        return
    # IDEMPOTENT (#11835 review, P3) — and VERIFIED, never trusted
    # (#11835 review, P0). Re-deciding an ALREADY-NARROWED vector would find
    # its values OFF the float32 grid (they are the round-tripping decimals, not
    # the widened float32s) and flip the declaration to `f64` while leaving the
    # values unchanged: a payload stating a width its text does not have, which
    # is the one thing the marker exists to prevent. Measured before the guard:
    # stamp twice -> `f32` then `f64`, values byte-identical.
    #
    # ⛔ BUT THE MARKER ALONE IS NOT PROOF, and the earlier justification of
    # this arm ("callers are refused `f32` at every home, so a payload that
    # already declares it holds THIS function's own output") is FALSE.
    # `_forged` refuses a caller who PASSES the marker; it cannot see a marker
    # left STALE by a vector replaced after the stamp was written. `EventAPI`
    # had exactly such a home — `_point` stamped its server vector, then
    # `p.update(fields)` swapped in the caller's, then this seam re-stamped —
    # and it now pops the marker between the swap and the re-stamp
    # (`api.add_point`, #11835 review F2). ⛔ THIS ARM MUST NOT DEPEND ON EVERY
    # SUCH DOOR REMEMBERING TO: `_emit_event`'s `id=`/`**extra` branch takes a
    # record whose `embedding_width` is not in `_RESERVED_ENVELOPE_PROPS` or
    # `_RESERVED_EMIT_CALL_PROPS`, so a caller-named marker still arrived here
    # intact and was honoured over off-grid values (measured at 5e590ab625, and
    # closed by this verification). So the arm asks the only question that makes
    # its claim true, of the text actually in the payload: is this already the
    # shortest float32 round-trip of its own bits? If it is, nothing to do
    # (idempotence). If it is not, the marker does not describe this text — fall
    # THROUGH and re-decide it from the values.
    #
    # The verbatim arm is checked FIRST on purpose: a preserved vector must
    # always re-declare `f64`, even if a stale `f32` rode in beside it.
    if (payload.get(JOURNAL_VECTOR_WIDTH_KEY) == JOURNAL_VECTOR_WIDTH_F32
            and _is_shortest_f32_text(raw)):
        return
    narrowed = shortest_float32_vector(raw)
    if narrowed is None:
        # Not representable at float32 (an out-of-range or hand-edited value):
        # leave it exactly as written and say so. A `None` here is never
        # "narrow it anyway" — it is "this is not ours to narrow".
        payload[JOURNAL_VECTOR_WIDTH_KEY] = JOURNAL_VECTOR_WIDTH_F64
        return
    payload["embedding"] = narrowed
    payload[JOURNAL_VECTOR_WIDTH_KEY] = JOURNAL_VECTOR_WIDTH_F32


def _drop_journalled_embedding(payload: dict, why: str) -> None:
    """Drop an unusable vector to an OWNED `None` and SAY SO.

    The key stays present on purpose: the producer observed this field, so the
    replay must not recompute it (see `stamp_journal_embedding` above). A
    silent drop is indistinguishable from "there was never a vector", which is
    exactly the divergence #5004 removes.
    """
    payload["embedding"] = None
    payload.pop("embedding_text_hash", None)
    payload.pop("embedding_model", None)
    payload.pop("embedding_revision", None)
    # #11821: no vector, no width. Leaving a stale marker beside an OWNED
    # `None` would describe a payload that has nothing to describe.
    payload.pop(JOURNAL_VECTOR_WIDTH_KEY, None)
    logger.warning(
        "journal: dropping an unusable embedding on Point %s (%s) — the field "
        "stays journal-owned as None, so the replay will NOT invent a vector "
        "(#5004)", payload.get("id"), why)

# #1349: thresholds are model-specific — recalibrated for bge-small from
# tests/fixtures/labeled_pairs.jsonl (tools/calibrate_thresholds --model
# bge-small, measured 2026-08-21): DEFAULT = p25(paraphrase band),
# NEAR_DUPLICATE = p5(near-dup band).
NEAR_DUPLICATE_THRESHOLD = 0.89
DEFAULT_THRESHOLD = 0.72

# #4028: the OPT-IN retrieval relevance floor (cosine) for the vector leg.
# NOT a default — see the measured reason below. Set
# TORTOISE_VECTOR_MIN_SIMILARITY to a value (this constant is the calibrated
# starting point) to enable it; unset → no floor (the pre-#4028 behaviour).
#
# Below this, a nearest-neighbour hit carries no relevance signal. It is
# distinct from DEFAULT_THRESHOLD above (the symmetric PARAPHRASE band, two
# short sentences about the same thing); this is the asymmetric
# QUERY->DOCUMENT noise ceiling, which sits lower.
#
# Calibration: bge-small-en-v1.5 (the pinned EMBEDDING_MODEL). On
# tests/fixtures/labeled_pairs.jsonl the UNRELATED band tops out at 0.580
# (37/37 below 0.60) while every paraphrase pair is >= 0.653 — a clean
# separation on that fixture.
#
# ⛔ WHY IT IS NOT DEFAULT-ON: that clean separation does NOT survive the
# query->document retrieval shape, where the bands OVERLAP. Two independent
# real measurements: the LongMemEval-v2 fixture's gold hits run down to
# 0.461 (median 0.693) against non-gold hard negatives up to 0.795, and a
# real relevant pair at 0.536 (query "Which programming language does this
# person prefer for coding?" -> "I really enjoy building side projects with
# Elixir these days.") sits BELOW the 0.580 unrelated ceiling. No floor can
# both drop the #4028 residue (observed up to 0.606) and keep those answers,
# so defaulting it on turns real reads empty (it fails
# tests/test_longmem_runner.py::test_vector_strategy_verified_in_eval_path).
# #4028's own store defect is a DATA defect (test residue), fixed by
# tools/purge_test_residue.py; this knob is defence-in-depth for an operator
# who has measured their own corpus.
#
# Recalibrate when the embedder is swapped (same rule as the thresholds
# above).
VECTOR_RELEVANCE_FLOOR = 0.60

# #4055: marks the thread running a BACKGROUND (pre-warm) one-time load, so
# ``EmbeddingModel.__init__`` can tell it apart from a request-triggered load
# and keep it off the wait-bound seams' setup clock. Set by
# ``EmbeddingModel.background_load()``.
_background_load_tls = threading.local()

# #4055 (P2): the REQUEST that OWNS the one-time load, as an opaque identity
# token. A request's transport seam binds a fresh token here BEFORE it spawns
# the task that runs the handler, so the handler — and every ``asyncio.to_thread``
# / ``contextvars.copy_context()`` hand-off it dispatches through — reads the
# SAME token. ``EmbeddingModel.__init__`` stamps it next to the load's clock,
# and the wait-bound probe admits only a load whose owner IS the request whose
# wait is being bounded. A time window (``started >= reference``) is NOT enough:
# in a multi-request process it admits ANY load started after this request
# arrived, including a concurrent request's — which that request, not this one,
# is waiting on. ``default=None`` keeps the unarmed path to one cheap ``get()``.
_request_load_owner: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "tortoise_request_load_owner", default=None)


@contextlib.contextmanager
def request_load_owner(owner: object):
    """Bind ``owner`` as the current request's one-time-load owner.

    Used by both transport seams (REST ``hosted_api.WaitBoundMiddleware`` and
    MCP ``mcp_server._await_under_mcp_wait_bound``): the seam enters this
    context, creates the task that runs the handler, and exits — the task
    copies the bound token, the seam keeps a reference to compare against.
    Restoring the previous value on exit keeps the binding from leaking into
    the caller's later work (e.g. the MCP seam runs inside a longer-lived
    dispatch).
    """
    token = _request_load_owner.set(owner)
    try:
        yield
    finally:
        _request_load_owner.reset(token)


def current_load_owner() -> object | None:
    """The owner token bound to the current context, or ``None``."""
    return _request_load_owner.get()


class EmbeddingModel:
    """Lazy-loaded embedding model singleton.

    Loads BAAI/bge-small-en-v1.5 (384-dim, EMBEDDING_MODEL) via
    sentence-transformers. Model loading runs in a worker thread bounded by
    ``_LOAD_TIMEOUT_S`` — 300 s, derived from the MEASURED cold cost on the
    production box (#13674; see that constant for the arithmetic).

    In the hosted Docker image the model is pre-downloaded at build time
    (Dockerfile.hosted) and the embedder's cold IMPORT + weights are paid at
    container start, before ``exec`` (entrypoint.sh ``_prewarm_embedder``,
    #13674) — so the in-process load that follows is the WARM construct
    (measured 39.3 s, not 156.5 s of imports). ⛔ That boot pre-warm is a
    PAGE-CACHE warmer in its own process: it cannot hand the loaded model to
    the server, so this class still loads it — the promise the docstring used to
    make ("pre-warmed at container start … the first API request never hits a
    cold start") was never true of the old in-app-only warm-up and is stated
    accurately here now.

    Failures are NOT permanent — the next get() call creates a fresh instance
    and retries — but a FAILED attempt is RECLAIMED before that retry (#13674):
    a join timeout used to abandon its loader thread and start a fresh one after
    the cooldown while the old one was still importing, and those CONCURRENT
    allocations — not the 432 MB model — are the 3.66 GB that got the hosted
    process OOM-killed. One attempt runs at a time, process-wide.

    Embeddings are OPTIONAL — unless a process armed
    ``TORTOISE_EMBEDDING_MODEL_REQUIRED``: point creation never depends on them,
    and the non-retrieval seams (semantic dedup #880, pairwise similarity and
    cross-lens matching #399) degrade to deterministic TF-IDF. That flag's ONE
    exception is the READ path, which raises
    :class:`~tortoise.exceptions.EmbedderUnavailableError` instead of returning
    a keyword-only result it cannot label (#4861).
    """
    _instance: "EmbeddingModel | None" = None  # noqa: UP037
    _model = None
    _lock = threading.Lock()
    # ── #13674: the load bound, DERIVED from the measured cold cost ────────
    # MEASURED 2026-11-19 on the production box (`tortoise-y4mjjq`,
    # cpu_kind=shared, 2 cpus, 4096 MB) with the revision the image bakes:
    #
    #     import torch                                            24.1 s
    #     from sentence_transformers import SentenceTransformer   132.4 s
    #     imports alone, before one weight is read                156.5 s
    #     full construct, warm page cache                          39.3 s
    #     RSS after the load                                        432 MB
    #
    # A COLD load is therefore ≈ 156.5 + 39.3 = 195.8 s. The previous 90.0 s
    # (#1349, from a ~57 s figure on a warm cache) was 2.2x BELOW the cold
    # cost, so every attempt on a cold box timed out — and each timeout used to
    # abandon an importer and start another.
    #
    # 300.0 ≈ 195.8 s x 1.53 (299.6, rounded to the declared bound), i.e. 104.2 s
    # (53 %) of headroom over the measured
    # cold cost for the contention the same box shows while serving traffic (the
    # 39.3 s warm figure was IDLE; the intra-op pin stays 1, #10296, so a live
    # box has no spare thread). It is the same number the hosted lifespan
    # pre-warm already passed explicitly, so there is now ONE declared bound
    # rather than a 90 s default nobody used on the hosted path and a 300 s
    # literal beside it. `tests/test_13674_embedder_load_bound_and_reclaim.py`
    # pins the derivation, so a future "tidy" back toward 90 fails.
    #
    # ⛔ `status()["load_timeout_s"]` publishes this value and the load's own
    # elapsed time, so a slow load is visible BEFORE it becomes a timeout — the
    # class of failure #1349 could not see.
    _LOAD_TIMEOUT_S = 300.0
    _FAIL_COOLDOWN_S = 60.0  # negative cache: skip retry for 60s after a failed load
    # ── #13674: reclaim-before-retry state (see `get()` / `__init__`) ──────
    #: The loader thread of the most recent attempt. While it is ALIVE the
    #: process must not start a second one: a timed-out attempt KEEPS ALLOCATING
    #: (its import is 156.5 s and the join may have abandoned it at any point),
    #: so a second attempt is a second copy of torch + the model — the measured
    #: path from 432 MB to the 3.66 GB kill.
    _load_attempt_thread: "threading.Thread | None" = None  # noqa: UP037
    #: Set when an attempt's caller gave up (join timeout). The loader reads it
    #: AFTER constructing the model and releases instead of publishing it, so an
    #: overrun cannot leave a model that nothing will ever adopt.
    _load_attempt_abandoned: "threading.Event | None" = None  # noqa: UP037
    #: ``time.monotonic()`` at the start of the last attempt, and the elapsed
    #: time of the last attempt that FINISHED (either outcome). Both are
    #: observability, published by :meth:`status`.
    _load_started_at: float | None = None
    _load_elapsed_s: float | None = None
    #: The bound THIS attempt was started with (``get(load_timeout=…)`` may
    #: override the class default). Recorded with the attempt so a diagnosis
    #: quotes the bound that actually applies — the class default is what the
    #: warning used to interpolate, which stated `300s` for an attempt a caller
    #: had bounded at 30 s (#13819 review F3).
    _load_attempt_timeout_s: float | None = None
    _last_failed_at: float | None = None
    # (B) #2952 explicit warm-up state — see warm_up()/start_warm_up()/status().
    _WARM_UP_LOCK = threading.Lock()
    _warm_up_thread: threading.Thread | None = None
    _warm_up_started = False
    _last_error: str | None = None
    #: Why the last load attempt failed: "not_installed" (designed absence —
    #: INFO) vs "load_failed"/"load_timeout" (real degrade — WARNING).
    _last_failure_kind: str | None = None
    # #4055: the one-time load's wall clock. The transport wait-bound seams
    # (``mcp_auth.await_under_wait_bound``) read these to keep process
    # INITIALIZATION out of a caller's wait budget — the bound measures the
    # request's own wait, not the one-time setup that happens to sit inside it.
    # ``_one_time_setup_started_at`` is ``time.monotonic()`` at the load's
    # start; the Event is set for the load's duration and cleared when the load
    # returns or its join timeout expires. (The daemon load THREAD can outlive
    # that clear — ``t.join(timeout=…)`` abandons it — so the Event tracks the
    # ATTEMPT, which is the thing charged to a request.) ``_one_time_setup_owner``
    # is the requesting REQUEST's identity token (``request_load_owner``) —
    # identity, not a clock window, is what attributes the load to a request.
    # All three are advisory reads: a stale value can only mis-time one
    # exemption poll.
    _one_time_setup_started_at: float | None = None
    _one_time_setup_owner: object | None = None
    _one_time_setup_in_progress = threading.Event()

    @classmethod
    def _embedder_required(cls) -> bool:
        """``TORTOISE_EMBEDDING_MODEL_REQUIRED`` — the fail-loud opt-in (OFF).

        #4861: resolved through the declared truthy contract (#4097), like every
        other flag here, so ``0``/``false``/``no``/``off`` also opt out. UNSET →
        :meth:`get` returns ``None`` exactly as before, so dev and hosted
        behaviour cannot drift: the contract is off by default and reversible.
        """
        return env_flag("TORTOISE_EMBEDDING_MODEL_REQUIRED", False)

    @classmethod
    def _unavailable(cls, *, context: str, kind: str | None = None) -> None:
        """The single exit for "no model": ``None``, or raise when REQUIRED.

        #4861 — every ``None`` exit in :meth:`get` returns through here, so its
        three exits (the outer and in-lock negative caches, and the transient
        load failure) cannot drift apart: a REQUIRED process fails by name, at
        the point of use, instead of silently running keyword-only while a
        green run and a runner-down run stay indistinguishable.

        ``failure_kind`` is carried through unchanged so the two cases stay
        distinguishable — ``not_installed`` (the environment never had the
        embedder) vs ``load_failed`` / ``load_timeout`` (it had it and the load
        broke). A REQUIRED process does not accept ``not_installed`` as an
        excuse: "designed absence" is only designed for a process that did not
        ask for the embedder.

        ``kind`` (#13528) lets a caller that has ALREADY resolved the cause —
        :meth:`await_read_ready_reason`, whose decline is its own reason
        because the load it declined to wait for is still IN FLIGHT and has
        therefore recorded no failure — say it on the refusal. ``None`` keeps
        the historical read of that field, so every existing exit is unchanged.

        ⛔ THE TWO FIELDS ARE NOT THE SAME VOCABULARY (#13528 review P1-1).
        ``kind`` arrives in the LEG-TRACE terms (``absent_reason``'s), while
        ``failure_kind`` is the CLOSED set :class:`EmbedderUnavailableError`
        defines (``not_installed`` / ``load_failed`` / ``load_timeout`` /
        ``model_unavailable``). Passing the trace term straight through made an
        ARMED process refuse with ``failure_kind="no_embedder"`` — a kind that
        set does not contain, and precisely the designed-absence term #5275
        forbids an armed refusal from carrying. The mapping below is that
        translation, in ONE place, so a caller never has to know it exists and
        the two vocabularies cannot be conflated again: a reason already in the
        vocabulary passes through unchanged, a trace-only word yields the kind
        that WAS recorded, and only when nothing was recorded is
        ``model_unavailable`` the honest answer.
        """
        if not cls._embedder_required():
            return None
        failure_kind = None
        if kind is not None:
            failure_kind = cls._as_failure_kind(kind)
        raise EmbedderUnavailableError(
            failure_kind=(failure_kind or cls._last_failure_kind
                          or "model_unavailable"),
            model=EMBEDDING_MODEL,
            revision=EMBEDDING_MODEL_REVISION,
            last_error=cls._last_error,
            context=context,
        )

    @classmethod
    def _as_failure_kind(cls, reason: str) -> str:
        """Translate a LEG-TRACE reason into ``failure_kind`` (#13528 review P1-1).

        The trace and the refusal answer different questions, and this module is
        the only place that knows both vocabularies. ``no_embedder`` is the
        trace word for the designed absence, so the CAUSE is whatever kind was
        recorded — ``not_installed`` in the missing-extra state the word is
        published for. A reason outside the vocabulary names no cause OF ITS OWN
        (``load_in_flight`` is the read's own decline, not a failure), so the
        kind that WAS recorded is the operator's answer whenever there is one —
        a load that broke since the decline is exactly that case — and only when
        nothing was recorded is the contract's documented ``model_unavailable``
        fallback the honest answer.

        A reason already IN the vocabulary is returned unchanged (no translation
        needed). The ``get()`` exits are preserved by a different mechanism:
        each passes ``kind=None``, so this function never runs on them — which
        is why the historical ``failure_kind`` values cannot drift here.

        ⛔ THE DICT'S UNCONDITIONAL ``no_embedder -> not_installed`` ARM IS
        DELIBERATELY GONE (#13543 review). It translated the designed-absence
        word whatever had been recorded, so a ``no_embedder`` decline with
        NOTHING recorded claimed ``not_installed`` — asserting that the extra is
        absent, a fact no producer had recorded. A TRACE WORD is not evidence of
        a cause; the recorded kind is. The ``not_installed``-RECORD route is
        unaffected — ``absent_reason()`` publishes ``no_embedder`` for it and the
        recorded-cause arm translates that record back to ``not_installed``, pinned
        end-to-end by ``test_a_designed_absence_is_refused_with_not_installed``. The
        route where NOTHING was recorded is the deliberate change declared RIGHT
        HERE: it answers ``model_unavailable``, not an assertion that the extra is
        absent, and it is pinned by
        ``test_the_translation_keeps_a_recorded_cause_for_a_trace_only_reason``.

        ⛔ THE SECOND BEHAVIOUR CHANGE, RECORDED HERE BECAUSE IT IS NOT THE ONE
        THE ``no_embedder`` NOTE NAMES. ``main`` published an UNMAPPED reason as
        ITSELF (``_READ_DECLINE_FAILURE_KIND.get(kind, kind)``), so
        ``_unavailable(kind="encode_failed")`` put ``failure_kind="encode_failed"``
        on the wire — a value outside the closed set the class documents, and
        indistinguishable from a newly added kind. That arm exists on ``main``
        only for a caller that has not been written yet; with this rule it cannot
        be reached at all. It is pinned by
        ``tests/test_embedding_model_required.py::
        test_an_unmapped_trace_reason_is_never_published_as_itself``, which is the
        row #13543's comment asks for: without it, a future refactor that
        special-cased only ``no_embedder``/``load_in_flight`` and restored the
        pass-through for everything else would re-open the trap silently.
        """
        if reason in FAILURE_KINDS:
            return reason
        recorded = cls._last_failure_kind
        return recorded if recorded in FAILURE_KINDS else "model_unavailable"

    @classmethod
    def absent_reason(cls) -> str:
        """The leg-trace reason for a ``None`` returned by :meth:`get` (#5275).

        ``get()`` returns ``None`` from one of three exits and records WHY in
        ``_last_failure_kind``: ``not_installed`` (the environment never had
        the embedder — a designed absence) vs ``load_failed`` / ``load_timeout``
        (it had it and the load broke). The read path
        used to stamp every origin with the single ``no_embedder`` term (the
        *designed-absence* reason), so a **present-but-broken** embedder
        (``load_failed`` / ``load_timeout``) was indistinguishable from one the
        environment never had — the conflation the adjacent R3 (#1542) D4
        comment forbids.

        Only a failure this process actually observed is attributed: with no
        recorded load attempt (``_last_failed_at`` unset) the process has no
        attributable failure to report and the term stays ``no_embedder``.
        ``not_installed`` also keeps ``no_embedder`` — that IS the designed
        absence the term names.
        """
        if cls._last_failed_at is None:
            return "no_embedder"
        kind = cls._last_failure_kind
        return "no_embedder" if not kind or kind == "not_installed" else kind

    @classmethod
    def load_attempt_snapshot(cls) -> tuple[bool, float | None, float]:
        """ONE consistent read of the in-flight attempt: ``(in_flight, elapsed_s,
        bound_s)`` (#13819 review F1).

        Every reader used to take its own reading of the thread. ``status()`` in
        particular read it once for ``load_in_progress`` and then AGAIN (through
        a helper) for ``load_in_progress_s``, so a loader that died between the
        two reads published ``load_in_progress: true`` beside
        ``load_in_progress_s: null``: a pair no state of the machine produces, on
        the very instrument #13674 exists to make readable. This snapshot is the
        ONLY reader, so the published fields are one reading, not two.

        ⛔ It reads THREE class attributes (thread, start clock, bound) and takes
        no lock (it must not: ``get()`` holds ``cls._lock`` for the whole load,
        so a locked read here would park ``/health`` up to the bound). The reads
        are therefore consistent only because the PUBLISHER writes them in the
        FULL REVERSE order — ``_load_attempt_timeout_s``, then
        ``_load_started_at``, then ``_load_attempt_thread`` (see ``__init__``) —
        so a thread this function can see always already has its own start time
        and its own bound. Reading the fields in the other order, dropping one
        field from the writer's sequence, or reordering either side restores a
        torn pair (a live thread beside the PREVIOUS attempt's clock or bound).
        """
        thread = cls._load_attempt_thread
        started = cls._load_started_at
        bound = cls._load_attempt_timeout_s
        if bound is None:
            bound = cls._LOAD_TIMEOUT_S
        if thread is None or not thread.is_alive():
            return (False, None, bound)
        if started is None:
            return (True, None, bound)
        return (True, max(0.0, time.monotonic() - started), bound)

    @classmethod
    def load_attempt_in_flight(cls) -> bool:
        """True while a load ATTEMPT's loader thread is still running (#13674).

        The BOOLEAN view of :meth:`load_attempt_snapshot`. ⛔ NO production
        caller: ``get()`` reads the snapshot itself, so this exists for the
        suite's assertions and to keep the guard's predicate nameable — it is
        about the THREAD, not about ``_instance``: the whole defect is that the
        two disagree — ``get()`` clears ``_instance`` on a timeout while the
        abandoned loader keeps importing, so a retry saw "no instance" and
        allocated again.

        ⛔ The reclaim guard does NOT call this: it takes one snapshot and uses
        that for both its condition and the line it logs, so the two cannot
        disagree about whether the attempt was alive.
        """
        return cls.load_attempt_snapshot()[0]

    @classmethod
    def _describe_load_attempt(cls, snapshot: "tuple[bool, float | None, float] | None" = None) -> str:  # noqa: UP037
        """One line naming the in-flight attempt, for the reclaim refusal.

        The elapsed time is the whole diagnosis: an attempt at 4 s is early in
        its 156.5 s import and worth waiting for; one at 290 s of a 300 s bound
        is about to be abandoned. Read-only.

        It reads BOTH numbers from one :meth:`load_attempt_snapshot` so this
        warning and the value ``status()`` publishes cannot state two different
        numbers for one attempt — and the bound it quotes is the attempt's OWN
        (``get(load_timeout=…)`` may override the class default), not
        ``_LOAD_TIMEOUT_S`` (#13819 review F3).

        ``snapshot`` lets a caller that has ALREADY taken one pass it in, so the
        guard's CONDITION and the text it logs come from the same read — taking
        a second read there could log "STILL RUNNING (elapsed unknown)" about a
        thread that died in between (#13819 review, F1's class on the log path).
        """
        _in_flight, elapsed, bound = (snapshot if snapshot is not None
                                      else cls.load_attempt_snapshot())
        if elapsed is None:
            return f"elapsed unknown, bound {bound:.0f}s"
        return f"elapsed {elapsed:.1f}s of its {bound:.0f}s bound"

    @classmethod
    def get(cls, load_timeout: float | None = None) -> "EmbeddingModel | None":  # noqa: UP037
        """Get or create the singleton. Returns None if model unavailable.

        Loads the model in a worker thread bounded by ``_LOAD_TIMEOUT_S``
        (300 s, derived from the measured cold cost — see that constant). In the
        hosted Docker image the model is pre-downloaded at build time
        (Dockerfile.hosted) and the embedder's cold import is paid at container
        start, before ``exec`` (``entrypoint.sh`` ``_prewarm_embedder``,
        #13674), so the load that follows is the WARM construct; the
        background pre-warm below still loads it inside the app. Unlike the old
        implementation, we do NOT permanently self-disable — a transient failure
        (OOM from a competing process, slow I/O) is retried on the next call,
        and a FAILED attempt is reclaimed before that retry (#13674).

        Args:
            load_timeout: Override ``_LOAD_TIMEOUT_S``. The lifespan pre-warm
                takes the default (it used to pass its own 300.0 literal beside
                a 90.0 product default — two numbers for one load; #13674 left
                ONE declared bound), and request paths use the default too.

        Raises:
            EmbedderUnavailableError: when ``TORTOISE_EMBEDDING_MODEL_REQUIRED``
                is truthy and the model cannot be loaded (#4861). That raise is
                the flag's whole point — an armed process must not be handed a
                keyword-only result it cannot tell apart from hybrid retrieval.
                UNSET (the default), every exit still returns ``None`` and the
                caller degrades exactly as before.
        """
        timeout = load_timeout if load_timeout is not None else cls._LOAD_TIMEOUT_S
        now = time.monotonic()
        if cls._instance is None and cls._last_failed_at is not None and \
                (now - cls._last_failed_at) < cls._FAIL_COOLDOWN_S:
            # Negative cache (code-review P2, #399): a load just failed — return
            # None immediately instead of blocking up to the bound per request
            # in a degraded environment (offline dev, cold CI, OOM). Retry after
            # the cooldown window via the normal "retries on next get()" path.
            return cls._unavailable(context="negative cache, load failed within cooldown")
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    # #2952 (B) P1 review fix: re-check the negative cache
                    # INSIDE the lock. A caller that passed the outer check
                    # before a concurrent load (engine-init warm-up!) recorded
                    # its failure would otherwise start a SECOND full load,
                    # defeating the once-only warm-up and double-blocking the
                    # first query. The failure timestamp is written under this
                    # same lock, so the re-check is race-safe.
                    now_locked = time.monotonic()
                    if cls._last_failed_at is not None and \
                            (now_locked - cls._last_failed_at) < cls._FAIL_COOLDOWN_S:
                        return cls._unavailable(
                            context="negative cache (in-lock), load failed within cooldown")
                    # ── #13674: RECLAIM BEFORE RETRYING ────────────────────
                    # A previous attempt timed out and its loader thread is
                    # STILL RUNNING (importing torch, building the model). Its
                    # memory is not dead yet — it is being allocated right now.
                    # Starting a second attempt here is how one slow load became
                    # 3.66 GB of concurrent copies; the measured model is
                    # 432 MB. Refuse the second allocation and let the FIRST
                    # attempt finish (it releases itself on completion, see
                    # ``__init__``); the cooldown then brings the next retry.
                    attempt = cls.load_attempt_snapshot()
                    if attempt[0]:
                        cls._last_failure_kind = "load_timeout"
                        cls._last_failed_at = time.monotonic()
                        logger.warning(
                            "embedder: a previous load attempt is STILL RUNNING "
                            "(%s) — refusing to start a second one (#13674: "
                            "concurrent attempts, not the 432 MB model, are what "
                            "reached 3.66 GB). The in-flight attempt releases "
                            "itself when it finishes; the next get() retries "
                            "after the %.0fs cooldown.",
                            # The SAME reading that decided to refuse (#13819
                            # review): a second snapshot here could log "still
                            # running (elapsed unknown)" about a thread that died
                            # between the two reads.
                            cls._describe_load_attempt(snapshot=attempt),
                            cls._FAIL_COOLDOWN_S,
                        )
                        return cls._unavailable(
                            context="a previous load attempt is still running "
                                    "(#13674 reclaim-before-retry)")
                    cls._instance = cls(load_timeout=timeout)
        model = cls._instance._model if (cls._instance and cls._instance._model) else None
        if model is None and cls._instance is not None:
            # Transient load failure (timeout/OOM) — clear the instance so the
            # NEXT get() call retries (code-review P2 fix, #160). Previously
            # the timed-out instance was cached forever, making the failure
            # permanent despite the docstring claiming retry.
            with cls._lock:
                cls._instance = None
                cls._model = None
                cls._last_failed_at = time.monotonic()
        if model is not None:
            # #2952: a healthy model clears the prior failure state so
            # status() never reports a stale failure_kind next to
            # available=True (P2 review fix).
            cls._last_failure_kind = None
            cls._last_error = None
        if model is None:
            # #4861: the transient-failure exit — the last of the three exits,
            # and the one a REQUIRED runner hits when the load itself broke.
            return cls._unavailable(context="load failed (timeout/OOM)")
        return model

    @classmethod
    def warm_up(cls, *, load_timeout: float | None = None) -> bool:
        """(B) #2952 — explicitly probe/load the embedder ONCE at init.

        Best-effort and non-fatal: returns True when the model is available,
        False when the vector leg cannot run. NEVER raises. The point is to
        surface a load failure *at init* (one clear WARNING) instead of
        letting it masquerade as a per-query ``_FAIL_COOLDOWN_S`` gap — the
        cooldown itself is unchanged (the model is still retried on a later
        ``get()`` call; this is not sticky-off).

        The failure is declared, not silent: ``status()`` reports the state
        and ``tortoise.search_engine.declared_degraded_read(leg_trace)`` marks
        the resulting single-leg reads.
        """
        try:
            # #4055: a warm-up is BACKGROUND process setup, not a request's
            # work — it must never stamp the wait-bound cold-setup clock.
            with cls.background_load():
                model = cls.get(load_timeout=load_timeout)
        except Exception as exc:  # noqa: BLE001, RUF100 — warm-up is non-fatal
            # #5277: ``_unavailable`` interpolates ``_last_error`` into the
            # EmbedderUnavailableError message, so storing that message here
            # re-nests the ENTIRE prior chain on every warm-up cycle — the
            # stored string grows without bound and is re-emitted on every
            # later raise/log. Keep the cause short: the failure kind for the
            # REQUIRED refusal, and a bounded ``Type: message`` otherwise.
            if isinstance(exc, EmbedderUnavailableError):
                cls._last_error = f"{type(exc).__name__}: {exc.failure_kind}"
            else:
                cls._last_error = f"{type(exc).__name__}: {exc}"[:_MAX_LAST_ERROR_LEN]
            logger.warning(
                "embedder warm-up raised — the vector leg is unavailable and "
                "single-leg (keyword-only) reads must be declared (#2952): %s",
                exc, exc_info=True,
            )
            return False
        if model is None:
            kind = cls._last_failure_kind or "model_unavailable"
            cls._last_error = kind
            if kind == "not_installed":
                # Designed zero-dependency path (embeddings extra absent) —
                # INFO, matching the loader's own contract; not a new degrade.
                logger.info(
                    "embedder warm-up: sentence-transformers not installed "
                    "(designed) — vector leg unavailable; keyword-only reads "
                    "must be declared (#2952)."
                )
            else:
                logger.warning(
                    "embedder warm-up FAILED (%s) — the vector leg will not "
                    "run until a later retry succeeds; a keyword-only read is "
                    "NOT hybrid retrieval and must be declared (#2952).",
                    kind,
                )
            return False
        cls._last_error = None
        cls._last_failure_kind = None
        return True

    @classmethod
    def start_warm_up(cls, *, load_timeout: float | None = None
                      ) -> threading.Thread | None:
        """(B) #2952 — non-blocking, once-per-process warm-up for engine init.

        Spawns a daemon thread that calls :meth:`warm_up` so client/engine
        init never blocks on the ~57s cold BAAI/bge-small-en-v1.5 load while
        still surfacing the outcome once (the same posture as the hosted
        ``_lifespan`` pre-warm, #545). Idempotent: repeated calls after the
        first return the existing thread (or None when it already finished).

        Opt out with ``TORTOISE_EMBEDDER_WARMUP=0`` (tests disable it — a
        background load would race explicit embedder stubs). Returns None
        when disabled or already started.
        """
        if not _embedder_warmup_enabled():
            return None
        with cls._WARM_UP_LOCK:
            if cls._warm_up_started:
                t = cls._warm_up_thread
                return t if (t is not None and t.is_alive()) else None
            cls._warm_up_started = True
            thread = threading.Thread(
                target=cls._warm_up_worker, args=(load_timeout,),
                name="tortoise-embedder-warmup", daemon=True,
            )
            cls._warm_up_thread = thread
            thread.start()
            return thread

    @classmethod
    def _warm_up_worker(cls, load_timeout: float | None) -> None:
        """Daemon-thread body — never lets a warm-up failure escape."""
        try:
            cls.warm_up(load_timeout=load_timeout)
        except Exception:  # noqa: BLE001, RUF100 — a daemon thread must not raise
            logger.debug("embedder warm-up worker failed", exc_info=True)

    # ── #13224: a WRITE must never block on a COLD embedder ───────────────

    @classmethod
    def await_write_ready(cls, budget: float) -> bool:
        """True when the model is loaded — waiting at most ``budget`` s (#13224).

        Thin boolean wrapper over :meth:`await_write_ready_reason`, which is the
        ONE predicate: a caller that only needs the verdict must not re-derive
        the cause, and a caller that reports the cause must not re-derive the
        verdict. See there for the full contract.
        """
        return cls.await_write_ready_reason(budget) is None

    @classmethod
    def await_write_ready_reason(cls, budget: float) -> str | None:
        """``None`` when the model is loaded — else WHY, waiting at most ``budget`` s (#13224).

        ⛔ THE ANSWER IS A CAUSE, NOT A BOOLEAN (#13229 review F2). There are five
        distinct reasons a bounded write declines, and they need OPPOSITE operator
        responses: install the extra / repair a broken load / retry later / wait
        longer / re-encode once the BACKING answers (``backing_cold``, #14186 — the
        encoder is another process, so nothing here needs warming). Collapsing
        them into one ``False`` forced the decline's one log
        line to assert a cause and a wait that had not happened — measured: a
        designed absence (``not_installed``, the DOCUMENTED default install)
        reported "still COLD … after waiting 0.25s" when nothing was waited and no
        encoder existed to backfill with. Same-state-different-severity was the
        second symptom: ``warm_up()`` deliberately logs INFO for that state
        (#2952) while this path logged WARNING.

        ⛔ THE DEFECT THIS EXISTS TO REMOVE. ``get()`` blocks its caller for up
        to ``_LOAD_TIMEOUT_S`` (300 s since #13674; 90 s when this was written)
        while the model loads, and during a warm
        window it blocks on ``cls._lock`` for the WHOLE load — the caller's own
        ``load_timeout`` cannot bound it, because the time is spent waiting for
        a lock another thread holds, not in its own join. The hosted lifespan
        pre-warm is a DAEMON THREAD and does not gate readiness, so a container
        that has just started serves writes while the model is still loading and
        the first write pays the load ON ITS OWN REQUEST THREAD.

        MEASURED (#13224, 2026-11-17): ``EmbeddingModel.get()`` on an already
        downloaded ``bge-small`` cache is **13.5 s** on a warm dev box; the
        recorded cold figure is ~57 s on a contended machine (#1349). The
        transport wait bound is ``mcp_auth._TRANSPORT_WAIT_BOUND_S`` = **10 s**,
        so ``POST /v1/subjects`` — whose fold embeds the row
        (``projection/entities.py::_upsert_subject``) — returned **504 at
        18.4 s** and then **200 at 22.9 s** once the load landed, while
        ``POST /v1/points`` (1.1 s) and ``POST /v1/objects`` (1.4 s) were fast
        because by then the embedder was WARM. The cost was never the write: an
        in-process subject create is 8-10 ms warm and 27-32 ms inside the
        hosted handler (measured, same run).

        So the answer is a BOUNDED WAIT, not a removal: a write kicks the load
        (``start_warm_up``, idempotent) and waits ``budget`` for it, then writes
        its row **without a vector** rather than stalling the request. That is
        the degradation every writer already handles — ``encode_for_row``
        documents ``None`` as "this row carries no vector", ``#5008``'s gate
        produces it by policy, and ``graph-scripts/backfill_embeddings.py``
        restores it — so nothing new is traded: what IS traded is that rows
        written inside the cold window are not vector-searchable until a
        backfill, in exchange for a create that cannot exceed the budget.

        ⛔ ``TORTOISE_EMBEDDER_WARMUP=0`` (the test/dev opt-out) keeps the
        PRE-#13224 behaviour EXACTLY **for an ``inprocess`` backing**: with no
        background lane to kick, this returns ``None`` and the caller's ``get()``
        loads synchronously as it always did, so a test that relies on a write
        producing a vector is unaffected. ⛔ That promise does NOT extend to
        ``worker``/``external`` (review P2, cycle 5): the seam precondition is
        decided ABOVE the opt-out, so a write bound to a booting worker still
        answers ``backing_cold`` with the flag off. It must — with the encoder
        elsewhere the flag is a statement about a LOCAL background lane that this
        process does not have, and honouring it would send the create into the
        seam to pay the worker's 600 s boot.
        """
        # ⛔ THIS DECISION IS MADE ABOVE BOTH LOCAL FAST PATHS (review P1, cycle
        # 4). It used to sit below them, so in any process holding a LOADED local
        # model it never ran: that process answered READY while the worker was
        # booting, `encode_for_row` went on into the seam, and the create paid the
        # worker's 600 s start-up — the very charge this gate exists to refuse.
        # Both fast paths below are statements about a LOCAL encoder
        # (`_model is not None` = it is warm here; `TORTOISE_EMBEDDER_WARMUP=0` =
        # nobody hands a load to a background lane), so neither is an answer to
        # "does the encoder this write will use live in this process". And the
        # state is reachable, not theoretical: the lever is re-read per call
        # (documented retargeting without a restart), and
        # `entity_resolver`/`cross_lens` reach `EmbeddingModel.get()` directly,
        # which loads the local model even under `worker`.
        if not embed_seam.write_encodes_in_process():
            if embed_seam.write_backing_booting():
                # Kick a background boot so an independent write worker is
                # actually constructed and started; a bounded write still
                # declines rather than waiting on it (#16528 review P3).
                embed_seam.kick_write_backing_boot()
                return _WRITE_DECLINE_BACKING_COLD
            return None
        inst = cls._instance
        if inst is not None and inst._model is not None:
            return None
        # ⛔ THE OPT-OUT IS DECIDED FIRST (#13229 review F1). "No background lane
        # ⇒ nothing to bound" is a statement about the CONFIGURATION, so it does
        # not depend on WHY a previous load failed — yet with the flag off and
        # either of the two arms below true, this used to return ``False`` and the
        # write then skipped ``encode_for_store`` → ``compute_embedding``
        # entirely. That is not "no vector either way": ``compute_embedding`` is
        # a REPLACEABLE seam (an ``EncodeCache``, a test stub), so a replacement
        # that CAN produce a vector silently stopped being consulted for the four
        # derived-entity folds — in exactly the two states where the embedder is
        # not warm, which is the case the bound exists for. The arms below buy
        # "don't pay the budget" and the opt-out already returns ready, so
        # hoisting costs nothing and restores the documented contract.
        if not _embedder_warmup_enabled():
            # No background lane to hand the load to — preserve the synchronous
            # contract (#13224: the bound must never change dev/test behaviour,
            # and `tests/conftest.py` pins this flag off for the whole suite).
            return None
        # ⛔ A DESIGNED ABSENCE IS PERMANENT BY CONTRACT (#2952): with the
        # `embeddings` extra absent the model can never load, so neither waiting
        # nor retrying can help. This is the DOCUMENTED DEFAULT install (a plain
        # `uv sync` is keyword-only), so answering instantly here is what keeps
        # the bound from adding 0.25 s to every write on it.
        if cls._last_failure_kind == "not_installed":
            return _WRITE_DECLINE_NOT_INSTALLED
        now = time.monotonic()
        if cls._last_failed_at is not None and \
                (now - cls._last_failed_at) < cls._FAIL_COOLDOWN_S:
            return _WRITE_DECLINE_FAIL_COOLDOWN
        # Idempotent: a no-op while the lifespan pre-warm is already running,
        # and the thing that starts one when a write is first past the post.
        if cls.start_warm_up() is None:
            # ⛔ NOTHING IS IN FLIGHT AND THE ONCE-PER-PROCESS ATTEMPT IS SPENT.
            # `start_warm_up` latches (`_warm_up_started`), so without this arm a
            # failed load charges the full budget to EVERY subsequent write while
            # never re-trying — measured on a failing `__init__`: three calls at
            # 0.250 s each, load attempts still 1. Re-arm ONE background attempt
            # and decline without waiting, so the retry's answer is ready for the
            # next write and no write pays for a load that cannot make progress.
            cls._rearm_warm_up()
            return _WRITE_DECLINE_ATTEMPT_SPENT
        deadline = now + max(0.0, budget)
        while True:
            inst = cls._instance
            if inst is not None and inst._model is not None:
                return None
            now = time.monotonic()
            if cls._last_failed_at is not None and \
                    (now - cls._last_failed_at) < cls._FAIL_COOLDOWN_S:
                return _WRITE_DECLINE_FAIL_COOLDOWN
            remaining = deadline - now
            if remaining <= 0:
                return _WRITE_DECLINE_BUDGET_EXPIRED
            time.sleep(min(_WRITE_READY_POLL_S, remaining))

    @classmethod
    def _rearm_warm_up(cls) -> None:
        """Allow exactly one fresh background load attempt (#13224).

        `start_warm_up` is deliberately once-per-process; a write path that only
        ever asks it therefore never re-tries a load that FAILED, so a transient
        failure (OOM, resource starvation) would disable embedding for the whole
        process with no way back. Clearing the latch under the lock it is read
        under lets the next `start_warm_up()` spawn one attempt — never more than
        one, and never on the caller's thread.
        """
        with cls._WARM_UP_LOCK:
            if cls._warm_up_thread is not None and cls._warm_up_thread.is_alive():
                return
            cls._warm_up_started = False

    @classmethod
    def await_read_ready_reason(cls, budget: float) -> str | None:
        """``None`` when the model is loaded — else WHY the read declines it (#13528).

        The READ-side twin of :meth:`await_write_ready_reason`, and the same
        answer shape for the same reason (#13229 review F2): the caller needs a
        CAUSE, not a boolean, because the four states need opposite operator
        responses (install the extra / repair a load / retry later / wait
        longer). The one difference is the SHAPE of the answer: it is the
        LEG-TRACE term the read publishes next to the ones already there
        (``absent_reason``'s vocabulary, plus ``load_in_flight`` for the state
        that has recorded no failure), NOT the write path's private decline
        tokens — and ``_unavailable`` translates that term into the
        ``failure_kind`` set on the refusal, so one string never serves two
        fields (#13528 review P1-1).

        ⛔ THE DEFECT THIS EXISTS TO REMOVE (#13528). ``get()`` blocks its caller
        for the WHOLE one-time load, and when the load is already in flight it
        blocks on ``cls._lock`` — which the loading thread holds ACROSS
        ``__init__`` — so the caller's own ``load_timeout`` cannot bound it (the
        time is spent waiting for a lock, not in its own join). Measured on the
        hosted box: ``GET /v1/search`` and ``POST /v1/context`` answered 504 with
        ``stage=embed_get`` at t=11.52 s against an 8 s bound.

        ⛔ AND IT IS NOT ONE REQUEST'S LATENCY, IT IS THE LANE. The read runs on
        8 daemon workers (``monitoring.CONTROL_PLANE_READ_WORKERS``, reached
        through ``hosted_api._read_offload``). A blocking ``get()`` parks each of
        them in that lock for the whole load, so the reads QUEUED behind them pay
        the wait a second time before their first stage mark — which is what the
        ``pre_handler: 9295.0`` in the measurement was, and why an 8-worker lane
        failed reads that had not started yet.

        So the answer is a BOUNDED WAIT, not a removal (the identical trade
        #13224 made for writes): a read kicks the load (``start_warm_up``,
        idempotent — a no-op while the lifespan pre-warm is already running),
        waits ``budget`` for it, and then reads WITHOUT the dense leg rather than
        stalling. The degradation is already a declared one every consumer of the
        vector leg handles — the leg trace records ``ran=False`` with this reason
        and ``search_engine.declared_degraded_read`` marks the read — so nothing
        new is traded: what IS traded is that reads inside the cold window are
        keyword-only, in exchange for a read that cannot be parked behind setup
        it did not trigger.

        ⛔ ``TORTOISE_EMBEDDER_WARMUP=0`` (the declared test/dev opt-out) keeps
        the PRE-#13528 behaviour EXACTLY: with no background lane to kick there is
        nothing to bound, so this returns ``None`` and the caller's ``get()``
        loads synchronously as it always did. ``tests/conftest.py`` pins that flag
        off for the whole suite, so every existing retrieval test keeps its
        synchronous path and cannot be raced by a background load — and a lane
        that opts out of the warm-up does not silently stop producing vectors.

        This does NOT re-open #4055. That ruling is about the wait bound not
        CHARGING process initialization to a request, and it is untouched (and
        unaffected): with the acquire bounded, a read never creates a
        request-owned load, so there is no cold setup of its own to exempt — the
        exemption is preserved in ``hosted_api._read_offload`` for the seams that
        still can create one. Declining setup is the same principle applied one
        step earlier: neither charged, and now not waited for either.
        """
        # ⛔ ORDERED LIKE THE WRITE BOUND (review P1, cycle 4): the seam question
        # is about WHERE the encoder lives, so it precedes both local fast paths
        # — the write side was measurably wrong below them, and keeping the two
        # ladders in the same order is what stops the next edit from reproducing
        # that on this side. Both arms here answer READY, so this is ordering for
        # the reader's sake rather than a behaviour change: a read that declined
        # on a booting backing would have to change BOTH of these together.
        # ⛔ AND THIS METHOD IS NOT THE BOUND THAT ACTUALLY RUNS (review P3). The
        # live read path asks the seam FIRST: `sdk` computes
        # ``_seam_remote = backing != inprocess`` and takes the seam branch
        # (``encode_query``) BEFORE this ladder, so on `worker`/`external` no
        # caller reaches this method at all. The guard is therefore DEFENCE IN
        # DEPTH for a future caller — do not delete the `_seam_remote` branch
        # believing this method covers it: that branch is what keeps a read from
        # calling ``EmbeddingModel.get()`` unconditionally.
        if not embed_seam.encodes_in_process():
            return None
        inst = cls._instance
        if inst is not None and inst._model is not None:
            return None
        # ⛔ THE OPT-OUT IS DECIDED FIRST, exactly as #13224 decided it on the
        # write side: "no background lane ⇒ nothing to bound" is a statement
        # about the CONFIGURATION, so it must not depend on WHY the model is not
        # warm — otherwise the opt-out would only hold in some states and the
        # pre-#13528 synchronous contract would silently not apply in the
        # others.
        if not _embedder_warmup_enabled():
            return None
        # A DESIGNED ABSENCE IS PERMANENT BY CONTRACT (#2952): with the
        # `embeddings` extra absent the model can never load, so neither waiting
        # nor retrying can help — answering instantly is what keeps the budget
        # from costing 0.25 s on every read of the DOCUMENTED DEFAULT install.
        if cls._last_failure_kind == "not_installed":
            return cls.absent_reason()
        now = time.monotonic()
        if cls._last_failed_at is not None and \
                (now - cls._last_failed_at) < cls._FAIL_COOLDOWN_S:
            return cls.absent_reason()
        # Idempotent: a no-op while the lifespan pre-warm is already running, and
        # the thing that starts one when a read is first past the post.
        if cls.start_warm_up() is None:
            # Nothing is in flight and the once-per-process attempt is spent
            # (``start_warm_up`` latches). Re-arm ONE background attempt — the
            # same arm the write path takes — so a load that failed for a
            # transient reason is retried, and SPAWN it before answering, which
            # is what makes the answer honest (#13528 review P2-2).
            #
            # ⛔ Answering ``absent_reason()`` here was wrong: with
            # ``_last_failed_at`` unset that returns ``no_embedder``, the
            # DESIGNED-ABSENCE term, for a state where nothing was ever absent —
            # a load was merely not running and is now restarting. That is the
            # same conflation this whole method exists to close, one arm over.
            # With the attempt re-armed and started the truthful term is
            # ``load_in_flight``; only a lane that cannot start one at all (the
            # warm-up switched off underneath us) falls back to
            # ``absent_reason()``.
            cls._rearm_warm_up()
            if cls.start_warm_up() is not None:
                return _READ_DECLINE_LOAD_IN_FLIGHT
            return cls.absent_reason()
        deadline = now + max(0.0, budget)
        while True:
            inst = cls._instance
            if inst is not None and inst._model is not None:
                return None
            now = time.monotonic()
            # A load that FAILED inside the budget has a recorded cause, and
            # reporting the recorded one beats reporting the wait: the operator
            # needs "the load broke", not "I waited and gave up".
            if cls._last_failed_at is not None and \
                    (now - cls._last_failed_at) < cls._FAIL_COOLDOWN_S:
                return cls.absent_reason()
            remaining = deadline - now
            if remaining <= 0:
                return _READ_DECLINE_LOAD_IN_FLIGHT
            time.sleep(min(_WRITE_READY_POLL_S, remaining))

    @classmethod
    def loaded(cls) -> bool:
        """True iff the model is already warm — never blocks, never loads."""
        inst = cls._instance
        return inst is not None and inst._model is not None

    # ── #4055: the one-time setup's clock, read by the wait-bound seams ────

    @classmethod
    @contextlib.contextmanager
    def background_load(cls):
        """Mark the one-time embedder load on this thread as BACKGROUND setup.

        A pre-warm (``warm_up`` / the hosted ``_prewarm_embeddings`` thread) is
        process initialization that NO request owns. A load started inside this
        context therefore does NOT stamp the one-time-setup clock the wait-bound
        seams read (#4055): a request that merely overlaps a pre-warm is waiting
        on init it did not trigger, so it must not be granted the cold-setup
        exemption. Without this, the hosted lifespan pre-warm leaks into the
        next request and turns a genuine breach into a false success.
        """
        previous = getattr(_background_load_tls, "active", False)
        _background_load_tls.active = True
        try:
            yield
        finally:
            _background_load_tls.active = previous

    @classmethod
    def one_time_setup_in_progress(cls) -> bool:
        """True while a one-time embedder load attempt is running."""
        return cls._one_time_setup_in_progress.is_set()

    @classmethod
    def one_time_setup_started_at(cls) -> float | None:
        """``time.monotonic()`` when the last load attempt began, or ``None``."""
        return cls._one_time_setup_started_at

    @classmethod
    def one_time_setup_deadline(cls) -> float | None:
        """When the in-flight load attempt must stop, on the mono clock.

        ``_one_time_setup_started_at`` + the ACTIVE ``_LOAD_TIMEOUT_S`` — read
        per call, not frozen, so the test lane's raised budget (#6960, 270.0)
        bounds the drain the same way it bounds the load.
        """
        started = cls._one_time_setup_started_at
        return None if started is None else started + cls._LOAD_TIMEOUT_S

    @classmethod
    def one_time_setup_owned_and_started_since(
        cls, reference: float, owner: object | None,
    ) -> bool:
        """True only while a load OWNED by ``owner`` is IN FLIGHT and started
        at/after ``reference``.

        Three conjuncts, each closing a distinct false positive:

        * ``in_progress`` — the load must still be RUNNING. A load that started
          during the wait but finished BEFORE the deadline is setup this request
          is no longer waiting on; its overrun belongs to the request's own work,
          so re-arming the bound would credit the request with someone else's
          (already finished) setup (P1).
        * ``started >= reference`` — an older load the request merely overlapped
          (a background pre-warm is excluded even earlier, by stamping nothing).
        * ``owner`` identity — in a multi-request process a concurrent request's
          load started after this request arrived satisfies the time window but
          is NOT this request's setup; only the request that actually triggered
          the load may be exempted (P2).
        """
        if owner is None:
            return False
        if not cls._one_time_setup_in_progress.is_set():
            return False
        if cls._one_time_setup_owner is not owner:
            return False
        started = cls._one_time_setup_started_at
        return started is not None and started >= reference

    @classmethod
    def status(cls) -> dict:
        """(C) #2952 — the DECLARED embedder availability state.

        A read surface that could not run its vector leg can report this
        instead of silently presenting a keyword-only result as hybrid:
        ``{"model", "available", "state" ∈ ready|cooldown|unavailable,
        "last_error", "cooldown_remaining_s"}``. Read-only, no side effects.

        #13674 adds the three fields that make the LOAD BOUND and the elapsed
        load time OBSERVABLE, so a slow load is visible before it becomes a
        timeout (the #1349 failure class, which no surface could see):
        ``load_timeout_s`` (the bound this process applies), ``load_elapsed_s``
        (the last attempt that FINISHED, either outcome, ``None`` before any
        attempt) and ``load_in_progress`` (a loader thread is alive — including
        an ABANDONED one, the state the reclaim guard refuses a second attempt
        in).

        ``load_in_progress_s`` is the field that makes the bound observable
        WHILE it is still a bound: the seconds the in-flight attempt has been
        running, ``None`` when none is. ``load_in_progress`` alone cannot
        distinguish 4 s from 290 s of a 300 s budget, which is the one reading an
        operator needs BEFORE the timeout decides for them.

        ⛔ ``load_timeout_s`` is the bound this PROCESS applies
        (``_LOAD_TIMEOUT_S``), NOT necessarily the bound the attempt in flight
        runs under: ``get(load_timeout=…)`` may override the latter, and
        ``load_in_progress_s`` is then a fraction of a different bound — so
        compare the elapsed against the bound the attempt ACTUALLY ran under,
        not against this process-wide default (see ``_describe_load_attempt``).
        On the shipped path the two are the same, because the pre-warm takes the
        default (#13819 review F3, #13841 review).
        """
        instance = cls._instance
        model = instance._model if instance is not None else None
        # Taken BEFORE the dict is built, and used for both fields: see the
        # `load_in_progress` note below.
        _attempt_in_flight, _attempt_elapsed_s, _ = cls.load_attempt_snapshot()
        remaining = 0.0
        if cls._last_failed_at is not None:
            remaining = max(
                0.0, cls._FAIL_COOLDOWN_S - (time.monotonic() - cls._last_failed_at))
        if model is not None:
            state = "ready"
        elif remaining > 0.0:
            state = "cooldown"
        else:
            state = "unavailable"
        return {
            "model": EMBEDDING_MODEL,
            "available": model is not None,
            "state": state,
            "last_error": cls._last_error,
            "failure_kind": cls._last_failure_kind,
            "cooldown_remaining_s": round(remaining, 3),
            # #10296: the intra-op pin the load applied (``None`` before any
            # load attempt). Observable on purpose — a "why is this host slow"
            # investigation reads it here instead of rediscovering torch's
            # default, which cost a required slow leg its whole watchdog.
            "threads": embed_thread_pin(),
            # #13674: the bound, the last attempt's elapsed time, and whether
            # an attempt (possibly ABANDONED) is still running. `state` alone
            # cannot show "a load is 280 s into a 300 s bound" — this can.
            "load_timeout_s": cls._LOAD_TIMEOUT_S,
            "load_elapsed_s": (None if cls._load_elapsed_s is None
                               else round(cls._load_elapsed_s, 3)),
            # ⛔ ONE snapshot feeds both fields (#13819 review F1): reading the
            # thread twice let it die between the reads and publish
            # `load_in_progress: true` with `load_in_progress_s: null`.
            "load_in_progress": _attempt_in_flight,
            # #13674: HOW FAR IN, not merely WHETHER. See this docstring.
            "load_in_progress_s": (None if _attempt_elapsed_s is None
                                   else round(_attempt_elapsed_s, 3)),
        }

    @classmethod
    def _reset(cls) -> None:
        """Test hook — clear cached instance and failure cooldown."""
        with cls._lock:
            cls._instance = None
            cls._model = None
            cls._last_failed_at = None
        with cls._WARM_UP_LOCK:
            cls._warm_up_thread = None
            cls._warm_up_started = False
            cls._last_error = None
            cls._last_failure_kind = None
        # #4055: drop the one-time-setup clock too — a test that resets the
        # embedder must not leave a stale "load in progress" that exempts the
        # NEXT test's wait bound.
        cls._one_time_setup_started_at = None
        cls._one_time_setup_owner = None
        cls._one_time_setup_in_progress.clear()
        # #13674: the reclaim state belongs to an attempt, so a reset must drop
        # it too — but only what is STALE. A live loader thread cannot be
        # "reset" away, and clearing its reference would hide an abandoned
        # importer from the guard that refuses a second attempt.
        #
        # ⛔ A thread that is NO LONGER ALIVE is a different case, and leaving
        # its reference behind is the leak the review caught (F5): the guard
        # reads the thread, so a finished attempt left recorded makes the next
        # `get()` (or the next reset+attempt in a fresh test) see "still
        # running" forever. Clear the whole attempt on a dead thread; keep it
        # while it is alive.
        #
        # ⛔ UNDER THE SAME LOCK the attempt is PUBLISHED under (`get()` holds
        # it across the `cls(load_timeout=…)` call, i.e. across `__init__`'s
        # write). Clearing outside it left a window in which a reset could read
        # a thread published-but-not-yet-started (`is_alive()` False), drop the
        # record, and leave a LIVE loader with no reference: the reclaim guard
        # disarmed, and the block reporting `load_in_progress: false` while a
        # loader runs — a silent FALSE NEGATIVE on the instrument #13674 exists
        # to make truthful. (The torn `true`/`null` pair this snapshot also
        # prevents is a different mechanism: the thread DYING between two
        # separate reads, one for each published field.)
        with cls._lock:
            attempt = cls._load_attempt_thread
            if attempt is None or not attempt.is_alive():
                cls._load_attempt_thread = None
                cls._load_attempt_abandoned = None
                cls._load_started_at = None
                cls._load_attempt_timeout_s = None
        cls._load_elapsed_s = None
        # #13224: re-arm the cold-write latch, so a test that resets the
        # embedder to observe a cold window gets its own line rather than
        # inheriting a previous test's already-reported state.
        _rearm_cold_write_report()

    def __init__(self, load_timeout: float | None = None):
        timeout = load_timeout if load_timeout is not None else self._LOAD_TIMEOUT_S
        # #4055: a BACKGROUND pre-warm must not stamp the setup clock a
        # wait-bound seam reads (``background_load``), or an unrelated request
        # that merely overlaps the pre-warm would be exempted.
        background = bool(getattr(_background_load_tls, "active", False))
        result: dict = {"model": None}
        # #13674: THIS attempt's abandon signal. A FRESH Event per attempt, not
        # a shared class attribute: a stale set left by a previous attempt would
        # make a healthy load discard its own model.
        abandoned = threading.Event()
        _attempt_started_at = time.monotonic()

        def _load():
            # #10296: pin the intra-op pool BEFORE the encoder is built or
            # asked to forward. Inside its own try/except (``pin_embed_threads``
            # never raises, but a hostile monkeypatched module must not turn a
            # thread pin into a load failure — the load is what matters).
            try:
                pin_embed_threads()
            except Exception:  # noqa: BLE001, RUF100
                logger.debug("embedder thread pin failed", exc_info=True)
            try:
                SentenceTransformer = import_sentence_transformer()
                loaded = SentenceTransformer(
                    EMBEDDING_MODEL, revision=EMBEDDING_MODEL_REVISION)
            except ImportError as e:
                # Distinct the DESIGNED absence (package not installed — INFO)
                # from an import-time failure inside an installed dependency
                # chain (real degrade — WARNING) (#2952 P2 review fix).
                import importlib.util
                try:
                    spec = importlib.util.find_spec("sentence_transformers")
                except Exception:  # noqa: BLE001, RUF100 — a probe must never
                    spec = object()  # raise; treat unknown as a real failure
                if spec is None:
                    # Designed zero-dependency path — INFO, no traceback noise.
                    logger.info("sentence-transformers not installed — embeddings degrade")
                    type(self)._last_failure_kind = "not_installed"
                else:
                    logger.warning(
                        "sentence-transformers import failed — embeddings "
                        "degrade: %s", e, exc_info=True,
                    )
                    type(self)._last_failure_kind = "load_failed"
                result["model"] = None
                return
            except Exception as e:  # noqa: BLE001, RUF100
                # #880: a load failure (e.g. LocalEntryNotFoundError when the
                # model is missing under HF_HUB_OFFLINE) is a real degrade —
                # warn with traceback so it stays observable (#330 contract).
                logger.warning(
                    "sentence-transformers unavailable — embeddings degrade: %s",
                    e, exc_info=True,
                )
                type(self)._last_failure_kind = "load_failed"
                result["model"] = None
                return
            # ── #13674: RELEASE A MODEL NOBODY WILL ADOPT ──────────────────
            # The caller's join timed out, so this instance was discarded by
            # ``get()``. Publishing the model into ``result`` would keep it
            # (and its torch allocations) alive in a closure with no reader;
            # dropping the last reference here releases it NOW instead. That,
            # plus the one-attempt-at-a-time guard in ``get()``, is what bounds
            # RSS: without the guard, this attempt and a retry would both be
            # resident.
            if abandoned.is_set():
                elapsed = time.monotonic() - _attempt_started_at
                del loaded
                logger.info(
                    "embedder: an OVERRUN load attempt finished after %.1fs "
                    "(bound %.0fs) — released rather than retained, so RSS "
                    "does not carry a model nothing will adopt (#13674)",
                    elapsed, timeout,
                )
                return
            result["model"] = loaded

        t = threading.Thread(target=_load, daemon=True, name="tortoise-embedder-load")
        # #13674: PUBLISH the attempt before the join. ``get()`` reads this to
        # refuse a second attempt while an abandoned importer is still alive,
        # and ``status()`` publishes it as ``load_in_progress``. Set on the
        # class BEFORE ``t.start()`` so the guard can never see a window where a
        # running thread is not yet recorded.
        #
        # ⛔ THE WRITE ORDER IS A FULL REVERSE OF THE READER'S, AND IT IS
        # LOAD-BEARING (#13841 review). ``load_attempt_snapshot()`` is a
        # LOCK-FREE reader — it may not take ``cls._lock``, because ``get()``
        # holds that lock for the whole load and ``/health`` would then block up
        # to the bound — and it reads ``_load_attempt_thread``, then
        # ``_load_started_at``, then ``_load_attempt_timeout_s``. So the writer
        # must publish bound → clock → thread: once a reader can see this
        # attempt's thread, its own start time AND its own bound are already
        # visible. Written the other way round, a reader preempted between its
        # reads could pair a LIVE thread with the PREVIOUS attempt's start (a
        # huge elapsed) or with ``None`` — publishing ``load_in_progress: true``
        # beside ``load_in_progress_s: null`` — or with the previous attempt's
        # bound (or ``None``, the 300 s default), the #13819 F3 misdirection. Do
        # not reorder these lines without also reordering the reader;
        # `test_the_attempts_clock_is_published_before_its_thread` reds.
        # #13819 review F3: the bound THIS attempt runs under, so the reclaim
        # warning quotes it rather than the class default.
        type(self)._load_attempt_timeout_s = timeout
        type(self)._load_started_at = _attempt_started_at
        type(self)._load_attempt_thread = t
        type(self)._load_attempt_abandoned = abandoned
        # #4055: stamp the attempt BEFORE the join so a wait-bound seam on the
        # event loop can see it while this thread blocks here, and clear it in
        # a ``finally`` so the stamp cannot outlive the join timeout. A
        # background pre-warm stamps nothing (it is not any request's setup).
        if not background:
            type(self)._one_time_setup_started_at = _attempt_started_at
            # #4055 (P2): stamp WHO triggered this load — the request's owner
            # token, propagated into this (possibly worker) context by the
            # seam's ``request_load_owner`` binding. ``None`` when nothing is
            # bound: a load no request owns is never exempted.
            type(self)._one_time_setup_owner = current_load_owner()
            type(self)._one_time_setup_in_progress.set()
        try:
            t.start()
            t.join(timeout=timeout)
            if t.is_alive():
                # ── #13674: ABANDON, and make the abandonment RECLAIM ───────
                # Model load timed out. Do NOT permanently self-disable: in the
                # hosted container the model is pre-downloaded and warmed at
                # boot (entrypoint.sh), so this path means transient resource
                # starvation (OOM, competing process).
                #
                # Two statements make the retry safe, and both matter:
                #  1. ``abandoned.set()`` tells the still-running loader to DROP
                #     the model it is about to finish building, so an overrun
                #     leaves nothing resident (see ``_load``).
                #  2. ``_load_attempt_thread`` stays pointing at the live thread,
                #     so ``get()`` refuses to start a second attempt until this
                #     one exits. That guard — not the drop — is what bounds RSS:
                #     a cold import is 156.5 s and a 60 s cooldown retry used to
                #     start a SECOND importer beside it.
                abandoned.set()
                type(self)._load_elapsed_s = time.monotonic() - _attempt_started_at
                # ⛔ LOG THE BOUND THAT ACTUALLY FIRED (#13674). This line used
                # to interpolate ``self._LOAD_TIMEOUT_S``, the CLASS default —
                # so a caller that passed a longer window was told the default
                # had been exceeded. Production logged "exceeded 90.0s" for a
                # 300 s join, which sent the investigation at the wrong number.
                logger.warning(
                    "Embedding model load exceeded the %.1fs bound (elapsed "
                    "%.1fs) — returning None; the abandoned attempt is NOT "
                    "reclaimed until it exits, and no second attempt will "
                    "start before then (#13674).",
                    timeout, type(self)._load_elapsed_s,
                )
                type(self)._last_failure_kind = "load_timeout"
                self._model = None
                return
            self._model = result["model"]
            type(self)._load_elapsed_s = time.monotonic() - _attempt_started_at
            if self._model is not None:
                # #13674: the observable success line — elapsed against the
                # bound, so a load creeping toward its bound is visible in the
                # log BEFORE it becomes a timeout.
                logger.info(
                    "embedder: load OK in %.1fs of a %.0fs bound (%.0f%% of "
                    "budget) — the dense leg is available",
                    type(self)._load_elapsed_s, timeout,
                    100.0 * type(self)._load_elapsed_s / timeout if timeout else 0.0,
                )
        finally:
            type(self)._one_time_setup_in_progress.clear()

    def encode(self, texts: list[str], batch_size: int = 32,
               show_progress_bar: bool = False):
        """Encode texts to embeddings. Returns numpy array or None.

        ``show_progress_bar`` is accepted and FORWARDED so this signature
        matches the ``SentenceTransformer.encode`` it delegates to (#5321).

        Callers do NOT reach the encoder through here — they call :meth:`get`,
        which returns the loaded inner model itself (so their
        ``show_progress_bar=False`` binds there and the model branch runs).
        This method is for an explicitly held instance; its previous signature
        rejected the very kwarg the inner encoder takes, and reading THAT
        signature is what produced #5321's false "all dense legs degrade to
        TF-IDF" diagnosis.
        """
        if self._model is None:
            return None
        ensure_embed_threads()
        return self._model.encode(
            texts, batch_size=batch_size, show_progress_bar=show_progress_bar)


#: The ONE word budget every write-side embedder truncates within
#: (:func:`compute_embedding` / :func:`compute_embeddings` default to it).
EMBED_WORD_BUDGET = 512


def _truncate_for_embedding(content: str, max_tokens: int) -> str:
    """The ONE stored-text composition used by every write-side embedder.

    Word-truncation to ``max_tokens`` before encoding prevents OOM. Shared by
    :func:`compute_embedding` and :func:`compute_embeddings` so the batched
    and single forms can never compose a different string for the same input
    (#4194).
    """
    return " ".join(content.split()[:max_tokens])


def compute_embeddings(
    texts: list[str], max_tokens: int = EMBED_WORD_BUDGET,
) -> list[list[float] | None]:
    """Batched form of :func:`compute_embedding` — SAME embedder, per text.

    Returns one entry per input text: a vector of the ENCODER's own width, or
    ``None`` where the model is unavailable / the encode failed. This exists so
    a whole capture window can be embedded in ONE model call instead of one per
    turn (#4194) without forking the embedder: it routes through the same
    ``EmbeddingModel`` singleton, the same :func:`_truncate_for_embedding`
    composition and the same un-normalised model output as
    :func:`compute_embedding`, so a batched vector and a single vector are
    byte-identical for the same text.

    ⛔ The width a STORE can hold is the INDEX's constraint, and there is no
    index on the embedded FalkorDBLite lane (brute-force
    ``vec.euclideanDistance`` is dimension-agnostic), so this generic encoder
    does not apply one — see :func:`encode_batch_for_store`, which the store's
    write paths call. Enforcing :data:`EMBEDDING_DIM` here silently NULLed
    every vector for a non-384 encoder on the index-less lane, and the
    cross-lens candidate pool filters on ``p.embedding IS NOT NULL`` — the
    #4280 regression (``tests/test_cross_lens_candidates.py``).

    ⛔ This is a widely-REPLACED seam (``tools/longmem_eval/encode_cache.py``
    and the longmem eval doubles swap the function itself), so it keeps its
    narrow ``(texts, max_tokens)`` call shape on purpose: a caller-side width
    keyword would raise ``TypeError`` inside every replacement and be swallowed
    by the write paths' ``except Exception`` — the same fail-open in a new
    place.
    """
    if not texts:
        return []
    return _encode_truncated_batch(texts, max_tokens)


def _encode_truncated_batch(
        texts: list[str], max_tokens: int,
) -> list[list[float] | None]:
    """Shared body of :func:`compute_embeddings` and the deferred write queue.

    Truncates every text to ``max_tokens``, encodes through the seam, meters
    the call, and keeps the #5275 armed refusal on a non-inprocess backing.
    Shared so the synchronous fold and the opt-in async queue encode the SAME
    text with the SAME metering/refusal contract (#16529).
    """
    # ⛔ #14186: only the IN-PROCESS backing needs the local model resolved here.
    # It is the same singleton the seam's in-process backing will use, and the
    # unavailability check below must keep the exact pre-#14186 shape (one
    # ``get()``, one skip note, ``[None] * n``) so nothing about the default
    # posture moved. A worker or external backing carries its OWN encoder, so
    # demanding a local one would make the seam unable to move the embedder out
    # of this process at all — the whole point of the issue.
    if (embed_seam.resolve_write_backing() == embed_seam.BACKING_INPROCESS
            and EmbeddingModel.get() is None):
        _note_embed_skip(len(texts))
        return [None] * len(texts)
    try:
        truncated = [_truncate_for_embedding(t, max_tokens) for t in texts]
    except Exception:
        return [None] * len(texts)
    try:
        _t0 = time.perf_counter()
        # ⛔ #14186: the encode now goes through the seam. For the in-process
        # backing this is byte-for-byte the pre-#14186 call (the backing does
        # ``EmbeddingModel.get()`` + ``ensure_embed_threads()`` +
        # ``model.encode(list)`` with no kwargs, which is what stood here), so
        # the default posture and every existing double keep working. A worker
        # or external backing answers from its own encoder and ``model`` is
        # never consulted.
        vecs = embed_seam.encode_texts(truncated)
    except embed_seam.WriteEmbedBudgetExceeded:
        # Bounded live DERIVED write exceeded WRITE_EMBED_ENCODE_BUDGET_S
        # (#16675): propagate to `encode_for_row` so the decline is recorded
        # once on all three channels without tripping `#5275` `_unavailable`.
        raise
    except Exception as exc:
        # An encode that RAISED produced no model work, so it is counted as
        # ``skipped`` rather than silently counted as neither — otherwise the
        # figure (0 calls, 0 skipped) is indistinguishable from "no encode was
        # ever attempted", which is exactly the ambiguity ``skipped`` exists to
        # remove (#4488 failure-mode table).
        _note_embed_skip(len(texts))
        # ⛔ #5275 STILL BINDS ON THE WRITE PATH (#14186 review F2). Before the
        # seam, ``EmbeddingModel.get()`` was this path's only exit and it returns
        # through ``_unavailable``, which RAISES in an armed process. A worker or
        # external backing never calls ``get()`` at all, so an armed process whose
        # worker or endpoint is dead fell through to a silent ``[None] * n``: no
        # vectors stored and NO refusal named — the #2985 shape this PR closes on
        # the READ path, left open here. Name it in the same terms.
        # The in-process backing is deliberately unchanged: its absence exit
        # already reaches ``_unavailable`` through ``get()`` above, so routing a
        # plain encode failure through it would move behaviour no finding covers.
        if embed_seam.resolve_write_backing() != embed_seam.BACKING_INPROCESS:
            EmbeddingModel._unavailable(
                context=(
                    f"write: the embed seam declined on the "
                    f"{embed_seam.resolve_write_backing()} write backing "
                    f"({type(exc).__name__}: {exc})")[:400],
                kind=EmbeddingModel.absent_reason())
        return [None] * len(texts)
    # ⛔ The measurement call sits OUTSIDE every value-guarding ``try``: a
    # measurement fault must never discard a batch of successfully computed
    # vectors — the #4280 shape recorded in this function's own docstring, where
    # a guard that raises inside the try silently NULLs the dense leg.
    _note_embed_encode(truncated, time.perf_counter() - _t0)
    if vecs is None or len(vecs) != len(texts):
        return [None] * len(texts)
    try:
        # ⛔ ``vector_to_list``, not ``vec.tolist()`` (#14186): the seam returns
        # plain float lists, and ``.tolist()`` on a list raises ``AttributeError``
        # — inside THIS try, whose handler returns ``[None] * n``. That would
        # discard a whole batch of successfully computed vectors, the same
        # fail-open shape as above. Accepting both shapes is strictly safer than
        # requiring the one a given encoder happens to return.
        return [embed_seam.vector_to_list(vec) for vec in vecs]
    except Exception:
        return [None] * len(texts)


def encode_deferred_texts(
        texts: list[str], max_tokens: int = EMBED_WORD_BUDGET,
) -> list[list[float]] | None:
    """Encode one deferred write-queue batch with the sync path's contract.

    Shares :func:`_encode_truncated_batch` with :func:`compute_embeddings`:
    the same word-budget truncation, the same metering, and the same #5275
    armed refusal on a worker/external write backing. Returns ``None`` when
    any row produced no vector (the queue's "encode declined" arm) rather than
    a partially-``None`` batch.
    """
    if not texts:
        return []
    rows = _encode_truncated_batch(list(texts), max_tokens)
    if any(row is None for row in rows):
        return None
    return [row for row in rows if row is not None]


def _note_embed_encode(texts: list[str], elapsed_s: float) -> None:
    """Record one real encode against the active tally (#4488). TOTAL.

    Measured AROUND the encoder call only — building ``truncated`` and the
    ``tolist`` copy are not model work, and bundling them would make the figure
    a function of the batch shape rather than of the encode. The import is LAZY
    so this module stays import-order-independent and the unarmed path pays one
    function call, not a module import.
    """
    try:
        from .embed_metering import note_encode
        note_encode(texts=len(texts), chars=sum(len(t) for t in texts),
                    wall_ms=elapsed_s * 1000.0)
    except Exception:
        pass


def _note_embed_skip(n: int) -> None:
    """Record encode attempts that ran NO model work (embedder unavailable).

    Kept distinct from the counted encodes on purpose: a silently-zero figure
    must not be readable as "the embedder ran and produced nothing" (#4488).
    """
    try:
        from .embed_metering import note_skip
        note_skip(n)
    except Exception:
        pass


#: #4280: width mismatches already warned about, keyed ``(expected_dim, actual)``.
#: A width misconfiguration drops EVERY row, so an unlatched warning storms a
#: bulk write (one line per Point); the signal is the first occurrence of each
#: distinct mismatch.
_WIDTH_MISMATCH_WARNED: set[tuple[int | None, int]] = set()


def _degrade_to_width(
    vectors: list[list[float] | None], expected_dim: int | None,
) -> list[list[float] | None]:
    """Drop the rows a store of width ``expected_dim`` cannot hold (#4280).

    ``None`` means the caller's store has NO width-fixing vector index, so the
    encoder's own width governs and nothing is dropped. A dropped row becomes
    ``None`` (the node is still written; the read path declares the leg
    impaired) and is LOGGED once per distinct ``(expected_dim, actual)`` — a
    silent drop is indistinguishable from "the leg ran and found nothing",
    which is exactly how #4280 hid (fail-open).
    """
    if expected_dim is None:
        return list(vectors)
    out: list[list[float] | None] = []
    dropped = 0
    widths: set[int] = set()
    for row in vectors:
        if row is not None and len(row) != expected_dim:
            dropped += 1
            widths.add(len(row))
            out.append(None)
        else:
            out.append(row)
    if dropped:
        fresh = {(expected_dim, w) for w in widths} - _WIDTH_MISMATCH_WARNED
        if fresh:
            _WIDTH_MISMATCH_WARNED.update(fresh)
            logger.warning(
                "embedder returned %d/%d row(s) whose width != the store's "
                "required %d — those vectors are NOT stored (the dense leg "
                "degrades to keyword-only for them). Rotating the embedder "
                "requires re-embedding the store. (Warned once per distinct "
                "mismatch.)",
                dropped, len(vectors), expected_dim,
            )
    return out


def encode_for_store(
    content: str, expected_dim: int | None,
) -> list[float] | None:
    """Encode ONE text through the seam, degraded to the STORE's width (#4280).

    The store-scoped wrapper the Point write paths use:
    ``expected_dim`` is ``FalkorProjection.required_embedding_dim``
    (:data:`EMBEDDING_DIM` when the store has a Point HNSW index, ``None`` on
    the index-less embedded brute-force lane). It calls the
    :func:`compute_embedding` SEAM — the module global, so an installed
    ``EncodeCache`` still intercepts — and then applies the width the store
    declared.

    ⛔ The seam is called with the ONE positional argument its replacements
    declare (``compute_embedding(content)``; the encoder's own 512-word cap) and
    this helper takes no ``max_tokens``: several in-repo doubles are
    ``lambda content: ...``, and a second positional argument would raise
    ``TypeError`` inside them — swallowed by the write paths'
    ``except Exception`` into the same silent no-vector degrade #4280 is about.
    """
    vec = compute_embedding(content)
    return _degrade_to_width([vec], expected_dim)[0]


#: #13224: how long a WRITE path will wait for a COLD embedder before writing
#: the row without a vector. MEASURED: `EmbeddingModel.get()` is 13.5 s on a warm
#: model cache and ~57 s cold (#1349) — two orders of magnitude above this — so
#: the budget is not a fraction of a load, it is the most a create may spend on
#: setup it did not trigger (the ``#4055`` principle: process INITIALIZATION must
#: not be charged to a request's wait budget). The public target for this path is
#: p95 < 1 s (#13224), and a warm encode is 25-43 ms, so 0.25 s leaves the whole
#: steady-state path unchanged. Raised only by a test that wants to observe the
#: wait; never by an operator (a bigger number just moves the stall back).
WRITE_EMBED_BUDGET_S = 0.25

#: #16675: how long a LIVE ``bounded=True`` DERIVED entity write may wait inside
#: ``embed_seam.encode_texts`` (write-lane queue wait + encode) once the model is
#: warm before storing the row without a vector. Steady-state warm encodes take
#: 25-43 ms (~35-60x below this bound), whereas under host CPU steal / capture
#: write-lane contention on live-v4 (queue_ms p95 5.5s, encode_ms p95 22.6s) an
#: unbounded synchronous write encode stalled every ``tortoise_create_entity``
#: past the 10 s transport wait bound (504). Only applies to ``bounded=True``
#: non-replay callers; Point truth vectors (``bounded=False``, #5004) and replays
#: remain unbounded.
WRITE_EMBED_ENCODE_BUDGET_S = 1.5

#: #13229 review F2 — the DISTINCT reasons a bounded write declines.
#: They are not interchangeable: a designed absence needs the extra installed, a
#: failed load needs the cause repaired, a spent attempt needs a later write,
#: only one actually waited, and one is not even THIS process's encoder (#14186).
#: `await_write_ready_reason` is the ONE predicate that decides them;
#: `_note_cold_write` reports the one it was handed.
_WRITE_DECLINE_NOT_INSTALLED = "not_installed"
_WRITE_DECLINE_FAIL_COOLDOWN = "fail_cooldown"
_WRITE_DECLINE_ATTEMPT_SPENT = "attempt_spent"
_WRITE_DECLINE_BUDGET_EXPIRED = "budget_expired"
#: #14186: the encoder is served by ANOTHER process (``worker`` / ``external``).
#: Not a cold LOCAL load and not the same repair: nothing here needs warming, the
#: row is declined so the create keeps #13224's promise, and the vector is
#: recomputed by `graph-scripts/backfill_embeddings.py` once the backing answers.
_WRITE_DECLINE_BACKING_COLD = "backing_cold"
#: #16675: the encoder IS warm, and a live ``bounded=True`` DERIVED write hit
#: ``WRITE_EMBED_ENCODE_BUDGET_S`` waiting on a contended/throttled write lane.
_WRITE_DECLINE_ENCODE_BUDGET_EXPIRED = "encode_budget_expired"

#: Poll interval for the bounded wait above — small enough that a model that
#: becomes ready mid-budget is used, coarse enough not to spin (<= 25 wakeups).
_WRITE_READY_POLL_S = 0.01

#: #13528: how long a READ will wait for a COLD embedder before answering
#: without its dense leg. The read-side twin of ``WRITE_EMBED_BUDGET_S``, and
#: deliberately the same number for the same reason: a warm ``get()`` is the
#: fast path (no load, no lock) and a warm encode is 25-43 ms, while the load it
#: would otherwise wait for is 13.5 s on a warm model cache and ~57 s cold
#: (#13224/#1349) — two orders of magnitude above this, so the steady state is
#: untouched and the budget is a ceiling on a WAIT, never on the vector.
#:
#: ⛔ What it protects is not one request's latency but the READ LANE. The read
#: runs on 8 daemon workers (``monitoring.CONTROL_PLANE_READ_WORKERS``); the
#: blocking ``get()`` parks every one of them in ``EmbeddingModel._lock`` for the
#: whole load, so the reads behind them queue — which is what the 7.2-9.3 s
#: ``pre_handler`` in the #13528 measurement actually was. It sits far below the
#: lane's own 8 s wait bound (``CONTROL_PLANE_READ_TIMEOUT_S``) because a budget
#: near that would just move the stall behind a different number.
READ_EMBED_BUDGET_S = 0.25

#: #13528 — how a READ declines the embedder. ``load_in_flight`` is the state
#: nothing in this module could express before: a load is RUNNING (started by the
#: lifespan pre-warm, or re-armed here), the read waited its budget and gave up.
#: It is a LEG-TRACE term (``absent_reason``'s vocabulary), because that is where
#: a read publishes its decline, next to the terms already there.
#:
#: ⛔ IT IS DELIBERATELY NOT ``load_timeout`` (#13528 review P2-1).
#: ``__init__`` records ``load_timeout`` when the load ATTEMPT ran out of its
#: ``_LOAD_TIMEOUT_S`` and ``absent_reason()`` publishes that — a load that
#: BROKE. This one did not break; it is still running and may well succeed on the
#: next read. The two need opposite operator responses ("repair a broken load"
#: vs "read again in a moment"), so one word cannot mean both — the same rule that
#: kept ``embed_get`` and ``embed_encode`` apart on #10893.
_READ_DECLINE_LOAD_IN_FLIGHT = "load_in_flight"

#: The ``EmbedderUnavailableError.failure_kind`` vocabulary is declared by its
#: owner (``exceptions.FAILURE_KINDS``) and imported above — never re-typed here,
#: or this module becomes the second hand copy of a vocabulary it translates into
#: (the drift class ``MEMORY.md`` records under ``[vocab]``).

def _in_replay_scope() -> bool:
    """True when this fold is a journal REPLAY, not a live door (#13224).

    ⛔ WHY THE BOUND MUST NOT REACH REPLAY. An entity's vector is DERIVED IN THE
    FOLD and rides no journal record (`_upsert_subject` / `_upsert_object` /
    `_upsert_document` / the Event fold all RECOMPUTE it from the payload text),
    so `derived = replay(journal)` only holds while live and replay make the same
    encode decision. A budget that made replay timing-dependent would give two
    rebuilds of one journal DIFFERENT graphs — the rowvectors a cold rebuild's
    first seconds do not get — which is the §2.0 divergence the rebuild engines
    exist to rule out. Live may decline (its row is the one a request is waiting
    on, and its vector is repairable from the graph); replay may not.

    ⛔ READ THE WINDOW, NOT THE INNERMOST LANE. `projection.replay_window_open()`
    is depth-based (`_REPLAY_WINDOW_DEPTH`, raised by
    `_handle_only_write_scope(..., replay=True)`, which is what
    `_replay_write_scope()` returns) because the lane reasons live in ONE
    ContextVar and an INNER scope SHADOWS the outer one — the same trap
    that function's own docstring documents for `#9553`. ⛔ It is NOT the other
    depth: `_RAW_QUERY_CLOSED_DEPTH` answers "is the public raw-query lane
    closed?", which is true for every HANDLE-ONLY lane including an eviction.
    MEASURED on the previous
    shape of this function, which compared `_CACHE_WRITE_AUTHORIZED` against
    `_REPLAY_WRITE_LANE` directly: inside an open replay window, nesting
    `_graph_metadata_write_scope("schema-ddl")`,
    `_prewipe_restore_write_scope(...)`, `_prewipe_synthetic_write_scope(...)` or
    `edges._structural_edge_write_scope()` each read `False` — so the bound
    re-engaged and a rebuild's first seconds wrote derived rows without vectors,
    which is exactly the live/replay divergence the paragraph above forbids. The
    depth is inherited by every nested lane and cannot be cleared by one, so it
    answers the question this function actually asks.

    Fail-safe: a read that raises, or a projection import that fails, is treated
    as REPLAY — the bound stays off, so the failure direction is "embed anyway",
    never "drop a vector".
    """
    try:
        from tortoise.projection import replay_window_open
        return replay_window_open()
    except Exception:  # noqa: BLE001, RUF100 — import faults and raising probes must not decide
        return True


#: The two LEGS a bounded write belongs to — they have DIFFERENT repairs, so
#: the count is never summed across them (#13417).
BOUNDED_SCOPE_GRAPH_FOLD = "graph_fold"
BOUNDED_SCOPE_RECORD_DERIVATION = "record_derivation"


def embed_gate_allows(content: object) -> bool:
    """#16529: would ``encode_for_row`` admit this text past the `#5008` EMBED gate?

    The gate's ONE enforcement point stays `encode_for_row` (pinned by
    `tests/test_embed_gate_5008.py::test_the_EMBED_flag_is_read_at_the_submission_seam_only`),
    and the flag itself is read at ONE site, :func:`embed_gate.admit`, which both
    `encode_for_row` and this pre-submission question call — so the deferred
    write-embedding path never defers an encode the synchronous seam would
    refuse, and does not open a second flag read.
    """
    if not (isinstance(content, str) and content):
        return False
    return embed_gate.admit(content) is None


def encode_for_row(
    content: str,
    expected_dim: int | None,
    *,
    bounded: bool = False,
    bounded_scope: str = BOUNDED_SCOPE_GRAPH_FOLD,
) -> list[float] | None:
    """The EMBED-gated submission step for a WRITTEN row (#5008).

    This is the one place a write path asks *"should this row carry a
    vector?"*. :func:`encode_for_store` stays the raw, dim-declaring primitive
    (reads, backfills and repairs call it directly and are **not** gated); the
    graph writers call this instead, so the predicate is enforced at exactly
    one seam and a new writer cannot re-inherit the unenforced state that
    `#5008` is about — the same reasoning `vector_write` uses for the
    clear-then-set invariant.

    Exactly two outcomes:

    * **``EMBED``** (the default, and the whole behaviour while
      ``TORTOISE_EMBED_GATE`` is unset) ⇒ :func:`encode_for_store`.
    * **``NO-EMBED``** ⇒ ``None``. The row is still written; it simply carries
      no vector. Every caller already treats ``None`` as "this write produced
      no vector" — the arms that PRESERVE a stored vector on null are why a
      re-write does not resurrect rent, and the arms that WIPE (a content edit)
      are why a node never holds a vector for text it no longer carries.

    The decision is logged (`info`) with the **shared** rule id, so a
    draft-and-run over real rows can be counted from the log before the flag is
    trusted — the measurement `#5008` asks for, without a new stats channel in
    the projection.

    ⚠️ **Live/replay parity** holds for the GATE above: its verdict is a pure
    function of the TEXT, and live and replay encode the same text, so gating
    both sides (they both call this seam) cannot make one carry a vector the
    other does not — the `#5004` divergence class.

    ⛔ **The `#13224` bound below is NOT text-pure, and is scoped so that it
    never decides what a REPLAY computes.** Its outcome is a function of
    *process state* (is a load in flight? how long has this write been waiting?),
    so an unscoped bound would make two rebuilds of ONE journal disagree on the
    rows a cold replay's first minute folds — the `§2.0` divergence the rebuild
    engines exist to rule out. Two mechanisms keep that from happening, and
    both are load-bearing: `bounded` defaults to **False** (record-TRUTH callers
    — the Point journal stamp under `PRESENCE IS OWNERSHIP`, `#5004` — must
    never take an `None` for a slow embedder, because a cold `None` there is
    recorded as an explicit CLEAR that a rebuild reproduces and no graph-side
    backfill can reach it), and a `bounded=True` call is suppressed inside a
    replay WINDOW — `_in_replay_scope()`, which asks
    `projection.replay_window_open()` (depth-based, inherited by every nested
    lane) rather than comparing the innermost lane, because an inner lane SHADOWS
    the replay's reason while the replay is still running. So a fold's decision is
    timing-free on both sides. The DERIVED-entity folds are the only
    opt-in: `_upsert_subject` / `_upsert_object` / the document and Event arms
    recompute their vector from the payload text, so a live decline is
    repairable from the graph and `derived = replay(journal)` still holds.

    ⚠️ **The decline is COUNTED, not merely logged (#13417).** Every bounded
    decline increments `monitoring.metrics()["derived_embed_declines"]` under
    the LEG it belongs to and the cause it declined for, because §17.2 requires
    that the truth↔derived divergence the bound creates be checkable, and
    `#13156` rules out inferring it from the read side (a budget-cancelled dense
    leg reads like a slow store). The count is emitted from THIS seam rather
    than from each caller, so a new writer cannot leave it behind — the same
    reason the gate lives here.

    ⛔ **`bounded_scope` is a CALLER's fact, not this seam's**, and it is
    required because the seam cannot infer it: the two legs are repaired
    differently. `graph_fold` (the four folds, the default) is repaired by
    `graph-scripts/backfill_embeddings.py`; `record_derivation`
    (`record_writer.derived_embedding_columns`, #13220) leaves the RECORD's
    `embedding` column NULL, and that tool reads graph nodes — it would report
    zero residual over this population. The seam also cannot see whether the row
    already held a vector, so `graph_fold` counts a cold RE-write that stored the
    SAME text and lost nothing — which is why it is an upper bound and not a row
    count. ⛔ The OTHER limit this paragraph used to state is now closed at the
    fold (`#13451`): for `Event`/`Document`, whose folds rewrite their text on
    match, a re-write of CHANGED text used to leave a STALE vector the null-only
    repair read CLEAN over — those two folds now call
    `vector_write.clear_stale_embedding`, so the declined encode lands the row at
    `embedding IS NULL`, which that repair DOES collect. ⛔ Only when an encode was
    ATTEMPTED: every arm that skips it keeps a stale vector (an index-path
    `suppress_embedding` document re-write, an `:Event` re-emit whose composed
    text becomes EMPTY, a guarded/meeting rewrite over an existing one), tracked
    as `#15945`.
    `monitoring.DERIVED_EMBED_DECLINE_COUNT` states each of these limits; its repair
    reading is exact for `embedding IS NULL`, and is NOT a proof of "no
    divergence here" (this seam cannot see the same-text case above).

    ⚠️ **Deliberately NOT routed through here**, so the boundary is written
    down rather than inferred: `encode_batch_for_store` (the session TURN
    writers — a `Turn` is not an extracted row, and the batched form has one
    vector per windowed turn, not per candidate), and
    `graph-scripts/backfill_embeddings.py` (the re-encode tool, whose job is to
    RESTORE vectors — gating it would make it unable to restore one).
    """
    verdict = embed_gate.admit(content)
    if verdict is not None:
        # Log ONLY the shared rule id: verdict["reason"] embeds a snippet of the
        # row text, which CodeQL reports as clear-text logging of sensitive data.
        logger.info(
            "embed gate: no vector for this row — [%s]",
            verdict["rule_id"],
        )
        return None
    # ⛔ #13224: BOUND the wait for a cold embedder — ONLY for a caller that
    # opted in AND only on a LIVE door. `get()` (reached through
    # `encode_for_store`) blocks up to `_LOAD_TIMEOUT_S` for the load and, during
    # a warm window, on `_lock` for the load another thread is running — so a
    # write issued while the hosted lifespan pre-warm was still loading stalled
    # its own request past the transport wait bound (504 at 18.4 s, measured).
    # MEASURED dominant cost on this path: 13.5 s warm-cache model load vs 25-43
    # ms per encode, on a create whose own fold is 8-10 ms.
    #
    # ⛔ `bounded` DEFAULTS TO FALSE, so every existing caller — the Point
    # journal stamp, the legacy replay recompute, the turn writer, every
    # extraction lane — keeps the pre-#13224 contract EXACTLY. Only the
    # DERIVED-entity folds opt in, because their vector is recomputed on replay
    # and therefore repairable from the graph; a record-TRUTH vector (a Point's,
    # stamped by `stamp_journal_embedding` with PRESENCE IS OWNERSHIP, #5004)
    # must never be dropped, since a cold `None` there is recorded as an explicit
    # CLEAR that a rebuild reproduces and no graph-side backfill can reach.
    if bounded and not _in_replay_scope():
        decline = EmbeddingModel.await_write_ready_reason(WRITE_EMBED_BUDGET_S)
        if decline is not None:
            # Visible, not silent, on THREE channels — they answer different
            # questions and none is redundant: the metering term (#4488) counts
            # "no model work ran" per org; the counter (#13417) counts the WRITES
            # that stored no vector — the LEG and the cause, on
            # `monitoring.metrics()`, and an UPPER BOUND on rows the dense leg is
            # missing rather than a row count (a cold re-write of an
            # already-embedded row with the SAME text counts and loses nothing;
            # a CHANGED-text re-write used to leave a stale vector the null-only
            # repair read clean over, and since #13451 the two folds that can
            # move their text clear the vector instead WHEN AN ENCODE WAS
            # ATTEMPTED — so that case is now a NULL the repair collects, while
            # an arm that skips the encode still leaves the stale one (`#15945`));
            # and
            # the line below explains once per process PER CAUSE what the two
            # numbers mean — a bulk write must not storm the log with one line
            # per row, and the cause travels with the line so the one entry an
            # operator reads names what actually happened (#13229 review F2).
            _note_embed_skip(1)
            _note_vectorless_write(bounded_scope, decline)
            _note_cold_write(WRITE_EMBED_BUDGET_S, reason=decline)
            return None
        try:
            with embed_seam.write_encode_budget(WRITE_EMBED_ENCODE_BUDGET_S):
                return encode_for_store(content, expected_dim)
        except embed_seam.WriteEmbedBudgetExceeded:
            _note_embed_skip(1)
            _note_vectorless_write(
                bounded_scope, _WRITE_DECLINE_ENCODE_BUDGET_EXPIRED)
            _note_cold_write(
                WRITE_EMBED_ENCODE_BUDGET_S,
                reason=_WRITE_DECLINE_ENCODE_BUDGET_EXPIRED)
            try:
                from .derived_embedding import _ENCODE_BUDGET_DECLINED
                declined_set = _ENCODE_BUDGET_DECLINED.get()
                if declined_set is not None:
                    declined_set.add(content)
            except Exception:
                pass
            return None
    return encode_for_store(content, expected_dim)


def _note_vectorless_write(scope: str, reason: str) -> None:
    """Count the WRITE this bounded decline leaves without a vector (#13417).

    TOTAL, and every occurrence — unlike `_note_cold_write`, which is latched to
    one line per process per cause so a bulk write cannot storm the log. The log
    line explains WHAT happened; this counter is the number an operator can
    alert on, and a number that only moves once per process cannot answer "how
    many rows is the dense leg missing?".

    Imported lazily so this module stays import-order-independent and an unarmed
    process pays one function call, not a module import (the
    `_note_embed_encode` shape). A measurement fault must NEVER fail a write, so
    this is swallowed: monitoring is an observation, not a dependency.

    ⛔ It does NOT count `#5008`'s gate declines — those are a DESIGNED absence
    (identifier-only text), permanent and unrepairable — nor a post-bound refusal
    (a wrong-width store, or an encoder that raised). Both are permanent and
    operator-actionable in a different way, and parking either beside a real cold
    window would make the channel's non-zero value unattributable. See
    `monitoring.DERIVED_EMBED_DECLINE_COUNT` for the full boundary and for the
    two limits this seam cannot see.
    """
    try:
        from .monitoring import record_derived_embed_decline
        record_derived_embed_decline(scope, reason)
    except Exception:
        pass


def _note_cold_write(budget: float, *, reason: str) -> None:
    """Log ONCE per process PER CAUSE that a row was written without a vector.

    The metering term above counts every occurrence; this line explains what the
    count MEANS, because "skipped" alone cannot distinguish a cold window from a
    designed absence or a broken load (the #4488 ambiguity). That distinction is
    the whole point, so ``reason`` — the value ``await_write_ready_reason``
    returned — selects the message AND the severity (#13229 review F2):

    * ``not_installed`` — a DESIGNED absence (the ``embeddings`` extra is not
      installed, the documented default install). Nothing was waited, no encoder
      exists in this process, and retrying cannot help ⇒ **INFO**, matching
      ``warm_up()``'s own recorded contract for this state (#2952). The repair is
      to install the extra, then re-encode.
    * ``fail_cooldown`` — a load attempt FAILED inside ``_FAIL_COOLDOWN_S`` ⇒
      WARNING; the repair starts with the load (the ``embedder warm-up FAILED``
      line), and only then does a backfill have an encoder to run.
    * ``attempt_spent`` — the once-per-process attempt is spent and nothing is in
      flight ⇒ WARNING; a fresh background attempt was re-armed, and this write
      did NOT wait.
    * ``budget_expired`` — a load is genuinely in flight and the budget ran out ⇒
      WARNING; the only cause where a wait happened, so the only one that names
      the budget it waited.
    * ``backing_cold`` — the encoder is served by another process (``worker`` /
      ``external``, #14186) and that backing is mid-BOOT ⇒ **INFO**. Nothing local
      was waited for or loaded: the create kept #13224's promise instead of
      paying the boot, and the repair is a backfill once the backing answers (no
      install, no load to fix). A WARM remote backing is not this cause — it
      answers ready and the encode goes through the seam.

    Latched per cause on module state rather than a counter so a bulk write costs
    at most one line per cause, and re-armed by `EmbeddingModel._reset()` (tests)
    so a later window is reportable again.

    ⛔ The repair named here is the graph-side one, and it is truthful only for
    the DERIVED-entity vectors this bound is scoped to: `_upsert_subject` and
    friends recompute from the payload text, so re-encoding the graph row needs no
    record change. A Point's vector rides the record and is deliberately never
    dropped here — see `encode_for_row`'s `bounded` note.
    """
    global _COLD_WRITE_REPORTED
    if reason in _COLD_WRITE_REPORTED:
        return
    _COLD_WRITE_REPORTED.add(reason)
    if reason == _WRITE_DECLINE_NOT_INSTALLED:
        logger.info(
            "embedder is NOT INSTALLED (designed zero-dependency path, #2952) — "
            "this DERIVED entity row was stored WITHOUT a vector because no "
            "encoder exists in this process (#13224). Nothing was waited and no "
            "retry can help: install the `embeddings` extra "
            "(`uv sync --extra embeddings`) and then re-encode graph rows with "
            "`graph-scripts/backfill_embeddings.py` if the dense leg is wanted. "
            "Further occurrences are counted on embed metering's `skipped` term, "
            "not logged.",
        )
        return
    if reason == _WRITE_DECLINE_FAIL_COOLDOWN:
        logger.warning(
            "the embedder's last load attempt FAILED within the last %.0fs — this "
            "DERIVED entity row was stored WITHOUT a vector (#13224) and this "
            "write did not wait for a load that cannot succeed yet. Repair the "
            "load first (see the `embedder warm-up FAILED` line); once the vector "
            "leg returns, re-encode the graph row with "
            "`graph-scripts/backfill_embeddings.py`. Further occurrences are "
            "counted on embed metering's `skipped` term, not logged.",
            EmbeddingModel._FAIL_COOLDOWN_S,
        )
        return
    if reason == _WRITE_DECLINE_ATTEMPT_SPENT:
        logger.warning(
            "the once-per-process embedder load attempt is already spent and "
            "nothing is in flight — this DERIVED entity row was stored WITHOUT a "
            "vector (#13224). No wait happened: one fresh background attempt was "
            "re-armed for a later write, instead of charging this one for a load "
            "that cannot make progress. Re-encode the graph row with "
            "`graph-scripts/backfill_embeddings.py` once the vector leg returns. "
            "Further occurrences are counted on embed metering's `skipped` term, "
            "not logged.",
        )
        return
    if reason == _WRITE_DECLINE_BACKING_COLD:
        from tortoise import embed_seam as _seam

        logger.info(
            "the encoder is served by the %r embed backing and is not warm YET "
            "— this DERIVED entity row was stored WITHOUT a vector (#14186, "
            "#13224). Nothing local was loaded and nothing was waited: charging "
            "the backing's boot to this create is what #4055/#13224 forbid. "
            "Re-encode the graph row with "
            "`graph-scripts/backfill_embeddings.py` once the backing answers. "
            "Further occurrences are counted on embed metering's `skipped` "
            "term, not logged.",
            _seam.resolve_write_backing(),
        )
        return
    if reason == _WRITE_DECLINE_ENCODE_BUDGET_EXPIRED:
        logger.warning(
            "embed write lane exceeded its %.2fs budget — this DERIVED entity "
            "row was stored WITHOUT a vector (#16675) so the write could "
            "return within the transport wait bound. The row is visible to "
            "lexical and direct reads; re-encode missing vectors with "
            "`graph-scripts/backfill_embeddings.py` / "
            "`tools/record_vector_backfill.py`. Further occurrences are "
            "counted on embed metering's `skipped` term and "
            "`derived_embed_declines`, not logged.",
            budget,
        )
        return
    logger.warning(
        "embedder is still COLD — this DERIVED entity row was stored WITHOUT a "
        "vector after waiting %.2fs (#13224). The row is visible to every "
        "reader; the dense leg will not find it until "
        "`graph-scripts/backfill_embeddings.py` re-encodes it. Further "
        "occurrences are counted on embed metering's `skipped` term, not logged.",
        budget,
    )


#: #13224: one-line-per-CAUSE latch for `_note_cold_write` — see there.
_COLD_WRITE_REPORTED: set[str] = set()


def _rearm_cold_write_report() -> None:
    """Test/reset hook for the #13224 cold-write latch."""
    _COLD_WRITE_REPORTED.clear()


def encode_batch_for_store(
    texts: list[str], expected_dim: int | None,
) -> list[list[float] | None]:
    """Batched :func:`encode_for_store` — one model call, same width guard.

    The batch length is enforced against the input: the turn writers index the
    result per windowed turn, so a REPLACEMENT of the seam that returns a short
    batch would otherwise raise ``IndexError`` inside the capture loop — after
    the Session write — and leave a partial session. A short batch degrades to
    no vector per text, which the writers already handle.
    """
    vecs = compute_embeddings(texts)
    if len(vecs) != len(texts):
        logger.warning(
            "embedder returned %d row(s) for %d text(s) — no vector is "
            "stored for this batch (#4280).", len(vecs), len(texts),
        )
        return [None] * len(texts)
    return _degrade_to_width(vecs, expected_dim)


def compute_embedding(content: str, max_tokens: int = EMBED_WORD_BUDGET) -> list[float] | None:
    """Compute embedding for a single text. Returns the model's vector or None.

    Truncates to max_tokens before encoding to prevent OOM.
    Returns None if model unavailable or encoding fails. The WIDTH is the
    encoder's own — a store that has a width-fixing vector index applies its
    own constraint via :func:`encode_for_store` (#4280).

    Delegates to :func:`compute_embeddings` so the single and batched forms
    share one composition and can never diverge (#4194).
    """
    return compute_embeddings([content], max_tokens)[0]


def embedding_is_warm() -> bool:
    """Whether an embedder is already loaded — never triggers a cold load."""
    inst = EmbeddingModel._instance
    return inst is not None and getattr(inst, "_model", None) is not None


#: Stable reference for callers that must distinguish a test/injected double
#: from the real (potentially cold-loading) ``compute_embedding`` seam.
_ORIGINAL_COMPUTE_EMBEDDING = compute_embedding


def _encode(texts: list[str]) -> tuple[np.ndarray, bool]:
    """Encode texts → (vectors, degraded). degraded=True ⇒ TF-IDF fallback.

    Routes through the EmbeddingModel singleton (EMBEDDING_MODEL, the
    bge-small embedder) — never
    re-instantiates the model per call (#399: find_cross_source_matches and
    search_points used to reload the 90MB model on EVERY call). Falls back to
    deterministic sklearn TF-IDF when the model is unavailable. Embeddings stay
    optional: callers must tolerate degraded output (degraded=True).
    """
    if not texts:
        return np.zeros((0, 0)), False
    if embed_seam.resolve_backing() == embed_seam.BACKING_EXTERNAL:
        try:
            vecs = embed_seam.encode_read_texts(
                texts, timeout_s=embed_seam.resolve_timeout_s())
            if (vecs is not None and len(vecs) == len(texts)
                    and all(row is not None for row in vecs)):
                arr = np.asarray(vecs, dtype=np.float64)
                if (arr.ndim == 2 and arr.shape[0] == len(texts)
                        and arr.shape[1] > 0 and np.isfinite(arr).all()):
                    return arr, False
        except Exception:  # noqa: BLE001, RUF100
            logger.warning(
                "seam embedding encode failed — TF-IDF fallback", exc_info=True)
    else:
        try:
            model = EmbeddingModel.get()
        except EmbedderUnavailableError:
            # #5277: ``_encode`` is a NON-RETRIEVAL surface — semantic dedup
            # (#880), pairwise similarity and cross-lens candidate generation
            # (#399) — and its contract above is to degrade to deterministic
            # TF-IDF, never to refuse. The REQUIRED flag exists so a *retrieval*
            # result cannot be misread as hybrid; it must not hard-fail every
            # non-retrieval caller. The read path resolves the embedder WITHOUT
            # this handler (``search_points`` → ``fallback_tfidf``), so #5275's
            # named refusal still propagates there.
            model = None
        if model is not None:
            try:
                ensure_embed_threads()
                vecs = model.encode(texts, show_progress_bar=False)
                if vecs is not None and len(vecs) > 0:
                    arr = np.asarray(vecs, dtype=np.float64)
                    if np.isfinite(arr).all():
                        return arr, False
            except Exception:  # noqa: BLE001, RUF100
                logger.warning("embedding encode failed — TF-IDF fallback", exc_info=True)
    try:
        TfidfVectorizer = import_tfidf_vectorizer()
        return TfidfVectorizer().fit_transform(texts).toarray(), True
    except (ValueError, ImportError):
        # Empty / stopword-only vocabulary or sklearn missing — nothing to
        # match; return a zero matrix so cosine similarity is 0 and no
        # candidates emerge. Embeddings stay OPTIONAL (#399 contract).
        return np.zeros((len(texts), 1)), True


def cosine_similarity_matrix(vectors: np.ndarray) -> np.ndarray:
    """Normalized dot product = cosine similarity. Pure numpy.

    Handles zero-norm rows (all-zero vectors) by leaving them at 0 similarity.
    """
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    v = vectors / norms
    return v @ v.T


def find_cross_source_matches(
    points: dict[str, dict],
    threshold: float = NEAR_DUPLICATE_THRESHOLD,
) -> list[dict]:
    """Find points from different speakers that describe the same concept.

    Backward-compatible wrapper (speaker-keyed) over the shared encode +
    cosine pipeline (#399). Use find_cross_lens_matches (tortoise/cross_lens.py)
    for lens/source-keyed matching.

    The default keeps the #399 issue-spec near-dup-ONLY semantics: it tracks
    NEAR_DUPLICATE_THRESHOLD (0.89 for bge-small) so a model swap cannot
    silently admit loose paraphrases into this conservative wrapper (#1349
    T14 — was the hand-pinned 0.75 MiniLM literal).

    Args:
        points: point_id → {content, speaker, ...} from fold()
        threshold: cosine similarity threshold (0.0 to 1.0)

    Returns:
        List of {"src": id, "dst": id, "similarity": float, "speakers": [sp1, sp2]}
    """
    ids = list(points)
    texts = [points[i]["content"] for i in ids]
    speakers = [points[i].get("speaker", "unknown") for i in ids]

    vectors, _ = _encode(texts)
    sim = cosine_similarity_matrix(vectors)

    matches = []
    n = len(ids)
    for i in range(n):
        for j in range(i + 1, n):
            if speakers[i] == speakers[j]:
                continue
            if sim[i, j] >= threshold:
                matches.append({
                    "src": ids[i],
                    "dst": ids[j],
                    "similarity": float(sim[i, j]),
                    "speakers": [speakers[i], speakers[j]],
                })

    return matches


def search_points(
    query: str,
    points: list[dict],
    *,
    threshold: float = 0.3,
    limit: int = 10,
    force_sparse: bool = False,
) -> list[dict]:
    """Semantic search over Points. Returns ranked [{id, content, similarity, snippet}, ...].

    #2678: ``force_sparse=True`` PINS the sklearn TF-IDF leg — the embedder is
    not resolved at all, so the scorer is the deterministic token-overlap one
    even when an embedder is cached. Default-``False`` keeps the #399 dual mode
    (``EmbeddingModel.get`` decides), which is what production tiers and their
    tests pin.

    Callers that NAME a sparse strategy (the retrieval eval's ``tfidf`` arm,
    any isolation harness) must pass ``True``: otherwise the label lies about
    the scorer that produced the ranking, and the same arm silently becomes a
    second semantic arm whenever the embedder happens to be cached (#2678).
    """
    if not points:
        return []

    ids = [p["id"] for p in points]
    texts = [p["content"] for p in points]

    # #399: route through the EmbeddingModel singleton (never re-instantiate
    # the model per call). Degraded mode preserves LEGACY TF-IDF semantics
    # (code-review P2): fit on DOCUMENTS ONLY, transform the query separately —
    # jointly fitting on [query] + texts lets the query enter the vocabulary,
    # shifting idf and silently reordering results (verified: ~2% reorders,
    # ~38% threshold changes at 0.3 on random corpora).
    #
    # #2678: force_sparse skips the resolution ENTIRELY rather than resolving
    # and ignoring the model — resolving it would load an embedder in a process
    # that asked for the token-overlap scorer, and under
    # TORTOISE_EMBEDDING_MODEL_REQUIRED=1 it would raise the #5275 refusal for a
    # caller that never wanted the dense leg.
    dense_vecs = None
    if not force_sparse and embed_seam.resolve_backing() == embed_seam.BACKING_EXTERNAL:
        try:
            vecs = embed_seam.encode_read_texts([query, *texts])
            if (vecs is not None and len(vecs) == len(texts) + 1
                    and all(row is not None for row in vecs)):
                arr = np.asarray(vecs, dtype=np.float64)
                if (arr.ndim == 2 and arr.shape[0] == len(texts) + 1
                        and arr.shape[1] > 0 and np.isfinite(arr).all()):
                    dense_vecs = (arr[0], arr[1:])
        except Exception as exc:  # noqa: BLE001, RUF100
            logger.warning(
                "seam embedding encode failed — TF-IDF fallback", exc_info=True)
            EmbeddingModel._unavailable(
                context=(
                    f"read: search_points seam encode failed on the "
                    f"{embed_seam.resolve_backing()} backing "
                    f"({type(exc).__name__}: {exc})")[:400],
                kind=EmbeddingModel.absent_reason())
        else:
            if dense_vecs is None:
                EmbeddingModel._unavailable(
                    context=(
                        f"read: search_points seam encode returned no usable "
                        f"vectors on the {embed_seam.resolve_backing()} backing"
                    )[:400],
                    kind=EmbeddingModel.absent_reason())
    elif not force_sparse:
        model = EmbeddingModel.get()
        if model is not None:
            try:
                # #10010 review P3: the re-assert belongs at EVERY encode site, not
                # only the three that got it — this one is reached through the
                # production read path (`search_engine.fallback_tfidf`), and the
                # count follows the CALLING thread's own context, so a caller
                # thread that never ran `pin_embed_threads` would run this forward
                # pass at torch's default `nproc` (#10296's 100x+ case). One env
                # read plus two C calls when the count already matches.
                ensure_embed_threads()
                vecs = np.asarray(model.encode([query] + texts, show_progress_bar=False),  # noqa: RUF005
                                  dtype=np.float64)
                if np.isfinite(vecs).all():
                    dense_vecs = (vecs[0], vecs[1:])
            except Exception:  # noqa: BLE001, RUF100
                dense_vecs = None
    if dense_vecs is not None:
        query_vec, doc_vecs = dense_vecs
    else:
        # #2678: this is the deterministic SPARSE leg — content ∪ search_keys
        # (∪ quote, #11682) was already applied by the caller's
        # ``point_index_text`` where required.
        try:
            TfidfVectorizer = import_tfidf_vectorizer()
            tv = TfidfVectorizer()
            doc_vecs = tv.fit_transform(texts).toarray()
            query_vec = tv.transform([query]).toarray()[0]
        except (ValueError, ImportError):
            # Empty/stopword-only vocabulary or sklearn missing — nothing to
            # search (legacy: raised ValueError, caught by fallback_tfidf → []).
            return []

    norms = np.linalg.norm(doc_vecs, axis=1, keepdims=True)
    norms[norms == 0] = 1
    doc_vecs_n = doc_vecs / norms
    q_norm = np.linalg.norm(query_vec)
    q_norm = q_norm if q_norm > 0 else 1
    query_vec_n = query_vec / q_norm

    sims = doc_vecs_n @ query_vec_n.T

    # #16914: which raw arm produced ``similarity`` — the dense embedder
    # cosine (``vector``) or the sklearn TF-IDF cosine (``fts``). Fallback
    # tiers label and floor a hit by the arm that actually scored it.
    score_arm = "vector" if dense_vecs is not None else "fts"
    results = []
    for i, sim in enumerate(sims):
        # #16914/#15555: a zero-similarity row is not a match — prune it before
        # the limit cut so non-matches never pad a page.
        if sim <= 0.0 or sim < threshold:
            continue
        content = texts[i]
        results.append({
            "id": ids[i],
            "content": content,
            "similarity": float(sim),
            "snippet": content[:200] if len(content) > 200 else content,
            "score_arm": score_arm,
        })

    results.sort(key=lambda r: r["similarity"], reverse=True)
    return results[:limit]
