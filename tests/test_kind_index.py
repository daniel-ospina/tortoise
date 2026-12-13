"""Kind-index tests (issue #1695, Task 3): content-addressed persisted
kind-embedding index. Stub-encoder lane (fixed numpy fixture vectors — no
torch, no model); the real-embedder smoke subset lives in
tests/test_kind_classifier.py.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise.kind_index import (
    KindIndex,
    _clear_index_cache,
    cache_key_for,
)
from tortoise.value_extractor import compile_kind_index_spec


@pytest.fixture(autouse=True)
def _isolated_cache():
    """Cross-test isolation: the module-level memos must not leak built
    indexes / kind-specs between tests (persist/load/missing-file pins)."""
    from tortoise.value_extractor import _clear_kind_spec_cache

    _clear_index_cache()
    _clear_kind_spec_cache()
    yield
    _clear_index_cache()
    _clear_kind_spec_cache()


class StubEncoder:
    """Deterministic fixture encoder: fixed seeded vectors (8-dim), one row
    per text. Records call counts for the memoization pins."""

    def __init__(self) -> None:
        self.calls = 0

    def encode(self, texts):
        self.calls += 1
        rng = np.random.default_rng(42)
        return rng.standard_normal((len(texts), 8)), False


@pytest.fixture(scope="module")
def spec():
    return compile_kind_index_spec()


class TestKindIndexBuild:
    def test_build_uses_spec_kinds(self, spec):
        idx = KindIndex.build(spec, encoder=StubEncoder(), persist=False)
        assert list(idx.kind_names) == sorted(spec)
        assert len(idx) == len(spec)
        assert idx.vectors.shape == (len(spec), 8)

    def test_core_vocabulary_included(self, spec):
        """A core bit is classifiable: core:Project is in the candidate set."""
        assert "core:Project" in spec
        assert spec["core:Project"]["section"] == "objects"

    def test_pack_kinds_carry_synonyms_examples(self, spec):
        """The kindDefs FULL key set rides through (the D0-2 refinement)."""
        assert "product-strategy:product" in spec
        assert spec["product-strategy:product"]["examples"]  # Tortoise/El Dato
        assert "dev:issue" in spec
        assert "ticket" in spec["dev:issue"]["synonyms"]
        assert spec["dev:issue"]["nearMisses"]

    def test_spec_surface_embeds_synonyms_and_examples(self, spec):
        txt = spec["product-strategy:product"]["text"]
        assert "examples:" in txt and "Tortoise" in txt
        txt2 = spec["dev:issue"]["text"]
        assert "synonyms:" in txt2 and "ticket" in txt2

    def test_section_derived_from_pack_declarations(self, spec):
        """The per-type candidate restriction needs correct sections:
        eventKinds land in "events", object/document kinds in "objects";
        pack pointKinds are NOT classifiable (points = statement only,
        FIX A) — point-only kinds never appear in the spec."""
        # #15643 retired `product-strategy:architecture` (it supplied no identity
        # criterion) and replaced it with these two, both on the object axis. The
        # old label is ABSENT from the spec because it is not a declared kind — the
        # classifier is never offered it, and stored rows are reached through
        # `LEGACY_KIND_ALIASES` on the read path instead.
        assert spec["product-strategy:component"]["section"] == "objects"
        assert spec["product-strategy:interface"]["section"] == "objects"
        assert "product-strategy:architecture" not in spec
        assert spec["core:Project"]["section"] == "objects"
        assert spec["core:decision"]["section"] == "events"
        # synthesized declared kinds (FIX L): event/doc kinds without a
        # kindDef ride through with the derived section
        assert spec["pm:cardCreated"]["section"] == "events"
        assert spec["dev:apiSpec"]["section"] == "objects"
        # `dev:risk` used to be the absence example here. #15683 (owner ruling
        # 2026-12-09) moved it pointKind → objectKind for the same reason #7848
        # moved `requirement`: it is a hazard that is MANAGED, not a belief that
        # is weighed (likelihood is the EP confidence, not a field). So it is
        # CLASSIFIABLE now — a risk can be linked (ownedBy, causes→incident, the
        # requirement it threatens) instead of sitting inert. While it was a
        # pointKind it was never offered at all: extraction's points section is
        # `statement` only, so nothing could emit or read it.
        assert spec["dev:risk"]["section"] == "objects"
        # point-only kinds are absent (never classifiable) — pin a kind that
        # still exists on the point axis (`dev:requirement` is no longer a
        # declared point kind: #7848 made `requirement` an Object kind declared
        # by product-strategy, so asserting its absence would be vacuous)
        # #15147 S11 MOVED the pin: `product-strategy:jobToBeDone` used to be
        # the absence example here, and it is now a declared OBJECT kind — so it
        # is CLASSIFIABLE, which is the whole point of the promotion. Pinned
        # both ways: a kind that is still point-only stays absent, and the
        # promoted one is present on the object axis.
        assert "dev:technicalDebt" not in spec
        assert spec["product-strategy:jobToBeDone"]["section"] == "objects"
        assert spec["product-strategy:useCase"]["section"] == "objects"

    def test_points_section_contains_only_statement(self, spec):
        """FIX A candidate/write-gate alignment: the index's "points"
        section must contain ONLY "statement" — pack pointKinds are NOT
        classifiable (point classification is trivial per the design doc),
        so a point item can never be assigned a pack point kind."""
        points = {k: md for k, md in spec.items()
                  if md.get("section") == "points"}
        assert set(points) == {"statement"}
        assert "dev:technicalDebt" not in spec
        assert "pm:estimate" not in spec
        # bug moved pointKind → objectKind (problem family): it IS classifiable
        # now, as an object kind
        assert spec["dev:bug"]["section"] == "objects"

    def test_declared_kinds_without_kinddefs_synthesized(self, spec):
        """FIX L: declared-but-kindDefs-less pack kinds (dev:apiSpec,
        marketing:keyword, pm:kanbanBoard, ALL 8 pm eventKinds, ...) are in
        the candidate set — the classifier can't assign a kind that isn't
        in the index, and nearMisses refs to it would resolve to ∅.
        Synthesized entries are name-only; an existing kindDefs entry is
        never clobbered."""
        assert spec["dev:apiSpec"]["section"] == "objects"
        # #7848: `deployment` is core's EVENT kind; dev no longer re-declares it
        # as an objectKind, so NO `dev:deployment` entry is synthesized — this
        # REDs if the deformation returns. Core sections it as an event.
        assert "dev:deployment" not in spec
        assert spec["core:deployment"]["section"] == "events"
        # #15715 (#15783): dev:api is kindDef-less under product-strategy:interface
        # so it is suppressed from the classify-later kNN index.
        assert "dev:api" not in spec
        assert spec["marketing:keyword"]["section"] == "objects"
        assert spec["marketing:contentCalendar"]["section"] == "objects"
        assert spec["pm:kanbanBoard"]["section"] == "objects"
        # #2767: `milestone` is a CORE event kind, not a pm object kind — so
        # pm contributes no `pm:milestone` entry. There is deliberately no
        # bare-`milestone` assertion here: the only bare key the index emits is
        # the point kind `statement` (measured), so asserting the absence of a
        # bare `milestone` could never fail.
        assert "pm:milestone" not in spec
        for ek in ("cardCreated", "cardMoved", "sprintStarted",
                   "sprintCompleted", "stepStarted", "stepCompleted",
                   "gatePassed", "gateBlocked"):
            assert spec[f"pm:{ek}"]["section"] == "events", ek
            assert spec[f"pm:{ek}"]["description"] == "", ek
            assert spec[f"pm:{ek}"]["synonyms"] == [], ek
        # `marketing:contentBrief` is a documentKind (its genre axis) — #7848
        # removed the second, pointKind declaration. Document kinds section as
        # objects; FIX A skips point-only kinds regardless.
        assert spec["marketing:contentBrief"]["section"] == "objects"
        # a kindDefs entry is never clobbered by the synthesis
        assert spec["dev:issue"]["description"]
        assert spec["dev:issue"]["text"] != "dev:issue"


class TestPersistLoad:
    def test_round_trip(self, spec, tmp_path):
        idx = KindIndex.build(spec, encoder=StubEncoder(), persist=True, cache_dir=tmp_path)
        path = idx.persist(cache_dir=tmp_path)
        assert path.exists()
        loaded = KindIndex.load(spec, cache_dir=tmp_path)
        assert loaded is not None
        assert loaded.kind_names == idx.kind_names
        assert loaded.vectors.shape == idx.vectors.shape
        assert loaded.metadata == idx.metadata
        np.testing.assert_allclose(loaded.vectors, idx.vectors)

    def test_cache_key_rotates_on_spec_change(self, spec):
        key_a = cache_key_for(spec)
        mutated = dict(spec)
        mutated["core:Project"] = {
            "text": "changed",
            "section": "objects",
            "description": "x",
            "synonyms": [],
            "examples": [],
            "nearMisses": [],
        }
        key_b = cache_key_for(mutated)
        assert key_a != key_b  # a pack/core change rotates the index

    def test_missing_file_returns_none(self, spec, tmp_path):
        assert KindIndex.load(spec, cache_dir=tmp_path) is None

    def test_degraded_npz_load_returns_none(self, spec, tmp_path):
        """A persisted index built while the embedder was DOWN (the stored
        degraded flag) must never load — the classifier rebuilds in-process
        so a degraded npz can't load forever after the embedder recovers
        (cycle-3 P2 degraded-npz stickiness)."""
        idx = KindIndex.build(spec, encoder=StubEncoder(), persist=False)
        idx.degraded = True
        path = idx.persist(cache_dir=tmp_path)
        assert path.exists()
        assert KindIndex.load(spec, cache_dir=tmp_path) is None

    def test_persisted_file_is_gitignored_dir(self, spec):
        from tortoise.kind_index import DEFAULT_CACHE_DIR

        assert "kind_index" in str(DEFAULT_CACHE_DIR)

    def test_load_pops_degraded_memo_entry(self, monkeypatch, tmp_path):
        """FIX-N: a DEGRADED index memoized in-process (embedder down during
        a default-encoder build) is POPPED on load — treated as a miss so a
        recovered embedder rebuilds good (persist=True). The disk guard
        cannot cover the memo path; without this, every classify_items would
        fail-open for the process lifetime."""
        import tortoise.kind_index as ki

        state = {"up": False}

        class FakeDefault:
            def encode(self, texts):
                rng = np.random.default_rng(1)
                return rng.standard_normal((len(texts), 4)), not state["up"]

        monkeypatch.setattr(ki, "_DefaultEncoder", FakeDefault)
        monkeypatch.setattr(ki, "DEFAULT_CACHE_DIR", tmp_path)
        spec = compile_kind_index_spec()
        state["up"] = False
        idx = KindIndex.build(spec, persist=False)
        assert idx.degraded is True, "embedder down → degraded build"
        key = cache_key_for(spec)
        _memo = ki._INDEX_CACHE.get(key)
        assert _memo is not None
        assert _memo.degraded is True
        state["up"] = True
        assert KindIndex.load(spec) is None, \
            "a memoized degraded index is popped + treated as a miss"
        assert ki._INDEX_CACHE.get(key) is None, \
            "the degraded entry must not survive the load"
        good = KindIndex.build(spec, persist=True)
        assert good.degraded is False, "recovery rebuilds good"


class TestNearest:
    def test_returns_top_k_in_order(self, spec):
        idx = KindIndex.build(spec, encoder=StubEncoder(), persist=False)
        # first kind's own vector → it must be the top-1 candidate
        v = idx.vectors[0]
        top = idx.nearest(v, k=5)
        assert len(top) == 5
        assert top[0][0] == idx.kind_names[0]
        assert all(top[i][1] >= top[i + 1][1] for i in range(4))

    def test_restrict_filters_candidates(self, spec):
        idx = KindIndex.build(spec, encoder=StubEncoder(), persist=False)
        v = idx.vectors[0]
        restrict = ["core:Project", "core:plan", "core:goal"]
        top = idx.nearest(v, k=2, restrict=restrict)
        assert all(k in restrict for k, _ in top)
        assert len(top) == 2

    def test_near_misses_resolves_bare_refs(self, spec):
        idx = KindIndex.build(spec, encoder=StubEncoder(), persist=False)
        nms = idx.near_misses("dev:issue")
        # the manifest declares nearMisses: [code] — resolves to dev:code
        assert any(k.endswith(":code") for k in nms)


class TestMemoizationAndLazy:
    def test_stub_builds_never_memoized(self, spec):
        """An injected stub encoder changes the vector space — its builds
        must never be memoized (a stub build must not shadow a production
        index under the same spec key, or vice versa)."""
        enc = StubEncoder()
        KindIndex.build(spec, encoder=enc, persist=False)
        KindIndex.build(spec, encoder=enc, persist=False)
        assert enc.calls == 2  # fresh build each time (no memo for stubs)

    def test_default_encoder_build_memoized(self, spec, monkeypatch):
        """The PRODUCTION (default-encoder) build is load-once memoized."""
        import tortoise.kind_index as ki
        calls = {"n": 0}

        class FakeDefault:
            def encode(self, texts):
                calls["n"] += 1
                rng = np.random.default_rng(1)
                return rng.standard_normal((len(texts), 4)), False

        monkeypatch.setattr(ki, "_DefaultEncoder", FakeDefault)
        KindIndex.build(spec, persist=False)
        KindIndex.build(spec, persist=False)
        assert calls["n"] == 1  # second default build hits the memo

    def test_import_has_no_torch(self):
        """Lazy-import guard: importing tortoise.kind_index must not pull
        torch/sentence-transformers into the process. Checked in a SUBPROCESS
        so earlier modules in this pytest process can't contaminate it."""
        import subprocess
        import sys as _sys

        code = (
            "import tortoise.kind_index, sys; "
            "assert 'sentence_transformers' not in sys.modules, "
            "'sentence_transformers imported by kind_index'; "
            "assert 'torch' not in sys.modules, 'torch imported by kind_index'"
        )
        subprocess.run([_sys.executable, "-c", code], cwd=Path(__file__).parent.parent, check=True)

    def test_gitignored_cache_dir(self, spec):
        """The persisted index lives under the repo's gitignored data dir."""
        from tortoise.kind_index import DEFAULT_CACHE_DIR

        gitignore = (Path(__file__).parent.parent / ".gitignore").read_text()
        assert "data/kind_index/" in gitignore
        assert DEFAULT_CACHE_DIR.name == "kind_index"
        assert DEFAULT_CACHE_DIR.parent.name == "data"

    def test_kind_spec_parsed_once_and_clear_hook(self, monkeypatch, tmp_path):
        """compile_kind_index_spec is load-once per process per RESOLVED
        packs_dir (Task 3 deliverable — per-session classifier construction
        must not re-read + YAML-parse every pack manifest); the clear hook
        forces a re-parse. The memo is KEYED by the resolved dir: a
        custom-dir call never poisons the default-dir memo and vice versa
        (cycle-3 P2 unkeyed memo)."""
        import tortoise.pack_registry as pr
        from tortoise.value_extractor import (
            _clear_kind_spec_cache,
            compile_kind_index_spec,
        )

        _clear_kind_spec_cache()
        calls = {"n": 0}
        orig = pr.PackRegistry.load_all

        def counting_load_all(self):
            calls["n"] += 1
            return orig(self)

        monkeypatch.setattr(pr.PackRegistry, "load_all", counting_load_all)
        spec_a = compile_kind_index_spec()
        first = calls["n"]
        assert first >= 2  # compile_value_brief + the kindDefs pass
        spec_b = compile_kind_index_spec()
        assert calls["n"] == first, \
            "a second default-dir call must hit the memo (no manifest re-parse)"
        assert spec_a == spec_b
        # custom dir → SEPARATE memo slot (resolved-path key): the custom
        # call parses its own (empty) dir, and the default-dir memo is
        # untouched by it — no cross-dir poisoning.
        other_dir = tmp_path / "packs"
        other_dir.mkdir()
        spec_custom = compile_kind_index_spec(other_dir)
        assert calls["n"] > first, \
            "a custom-dir call parses its own manifests (separate memo slot)"
        assert spec_custom != spec_a, \
            "the custom dir (no packs) yields only the core vocabulary"
        after_custom = calls["n"]
        spec_a2 = compile_kind_index_spec()
        assert spec_a2 == spec_a
        assert calls["n"] == after_custom, \
            "the default-dir memo is untouched by the custom-dir call"
        _clear_kind_spec_cache()
        compile_kind_index_spec()
        assert calls["n"] > first, "clear hook must force a re-parse"


class TestIndexMemoIsBoundedAndThreadSafe:
    """#5339 review: the index memo is gate-keyed after #5163 (tenant-growable
    key space), and the classifier must never raise — so the cap must evict,
    and the evict-and-insert must be ATOMIC. The first cut's inline
    ``if len(d) >= cap: d.pop(next(iter(d)))`` was a check-then-act that could
    raise ``KeyError`` out of a never-raise path; nothing pinned it.
    """

    def test_memoize_index_evicts_the_lru(self, monkeypatch):
        import tortoise.kind_index as ki
        from tortoise._gate_memo import GateMemo

        monkeypatch.setattr(ki, "_INDEX_CACHE", GateMemo(maxsize=2))
        for k in ("a", "b"):
            ki._memoize_index(k, object())
        assert ki._INDEX_CACHE.get("a") is not None  # refresh a's recency
        ki._memoize_index("c", object())
        assert ki._INDEX_CACHE.get("b") is None, "the LRU entry must be evicted"
        assert ki._INDEX_CACHE.get("a") is not None
        assert ki._INDEX_CACHE.get("c") is not None
        assert len(ki._INDEX_CACHE) == 2

    def test_memoize_index_never_raises_under_concurrency(self, monkeypatch):
        import threading

        import tortoise.kind_index as ki
        from tortoise._gate_memo import GateMemo

        monkeypatch.setattr(ki, "_INDEX_CACHE", GateMemo(maxsize=4))
        errors: list[str] = []

        def worker(n: int) -> None:
            for i in range(2000):
                key = f"{n}-{i % 8}"
                ki._memoize_index(key, object())
                ki._INDEX_CACHE.get(key)

        def guarded(n: int) -> None:
            try:
                worker(n)
            except Exception as e:
                errors.append(repr(e))

        threads = [threading.Thread(target=guarded, args=(n,))
                   for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, f"_memoize_index raised under concurrency: {errors[:3]}"
        assert len(ki._INDEX_CACHE) <= 4

    def test_concurrent_persist_same_key_never_raises(self, spec, tmp_path):
        """A FIXED temp name made concurrent writers of the SAME key collide:
        the loser's ``replace`` hit an already-renamed source and raised
        ``FileNotFoundError`` out of ``build`` (measured when the memo-hit
        persist lost ``_INDEX_LOCK``'s incidental serialization). Each writer
        now gets its own O_EXCL uuid4 temp path (#5339 review)."""
        import threading

        idx = KindIndex.build(spec, encoder=StubEncoder(), persist=False)
        errors: list[str] = []

        def worker() -> None:
            try:
                for _ in range(10):
                    idx.persist(cache_dir=tmp_path)
            except Exception as e:
                errors.append(repr(e))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors, f"persist raised under concurrency: {errors[:3]}"
        written = tmp_path / f"{cache_key_for(spec)}.npz"
        assert written.exists()
        # No stray per-writer temps survive.
        assert not list(tmp_path.glob(".*.tmp.npz"))

    @pytest.mark.parametrize("umask,mode", [
        (0o022, 0o644),
        (0o077, 0o600),
        (0o002, 0o664),
    ])
    def test_persist_mode_is_the_kernel_umask_default(self, spec, tmp_path,
                                                      umask, mode):
        """#5339 review: the temp is created via ``os.open(..., 0o666)`` so the
        KERNEL applies the umask — the persisted index keeps the pre-#5339
        ``np.savez`` mode (``0o666 & ~umask``) instead of mkstemp's forced
        0600. The umask is never read on this path (an ``os.umask(0)`` dance
        races across the capture pool or leaks umask 0 on an interrupt)."""
        import os
        import stat as _stat

        idx = KindIndex.build(spec, encoder=StubEncoder(), persist=False)
        path = tmp_path / f"{cache_key_for(spec)}.npz"
        old_umask = os.umask(umask)
        try:
            idx.persist(cache_dir=tmp_path)
        finally:
            os.umask(old_umask)
        assert _stat.S_IMODE(path.stat().st_mode) == mode

    def test_persist_leaves_no_temp_when_the_save_raises(self, spec, tmp_path,
                                                        monkeypatch):
        """#5339 review: a raising save must leave no ``.tmp.npz`` behind and
        must not create the destination."""
        import numpy as np

        idx = KindIndex.build(spec, encoder=StubEncoder(), persist=False)

        def boom(*a, **k):
            raise RuntimeError("save failed")

        monkeypatch.setattr(np, "savez", boom)
        with pytest.raises(RuntimeError):
            idx.persist(cache_dir=tmp_path)
        assert not list(tmp_path.glob(".*.tmp.npz")), "a stray temp leaked"
        assert not (tmp_path / f"{cache_key_for(spec)}.npz").exists()

    def test_persist_never_mutates_the_process_umask(self, spec, tmp_path,
                                                    monkeypatch):
        """#5339 review (P1): the umask is process-global, so an
        ``os.umask(0)``/restore dance either races across the capture pool or
        leaks umask 0 on an interrupt. ``persist()`` must derive the mode from
        the kernel (``os.open(..., 0o666)``), never READ the umask — this pins
        the deletion, which the mode assertions alone cannot (the old dance and
        the kernel give the same modes)."""
        import os

        idx = KindIndex.build(spec, encoder=StubEncoder(), persist=False)
        calls: list[object] = []

        def recorder(mask=None):
            calls.append(mask)
            return 0o022

        monkeypatch.setattr(os, "umask", recorder)
        idx.persist(cache_dir=tmp_path)
        assert calls == [], f"persist() mutated the process umask: {calls}"


class TestPersistedSetIsBounded:
    """#7351: after #5163 the spec — and so the content-addressed FILENAME —
    varies per installed-namespace gate, and the gate space is tenant-growable
    (``pack_state.graph_kind_namespaces`` + an unvalidated ``objectKind``), so
    ``persist`` added one npz per distinct gate with nothing ever deleting one.
    These pin the retention policy: the directory is bounded at
    ``_MAX_PERSISTED_INDEXES`` least-recently-USED files, eviction is
    best-effort and never touches the file just written or an in-flight temp,
    and a read that loses its file to the sweep degrades to a miss instead of
    raising."""

    @staticmethod
    def _variant(spec: dict, n: int) -> dict:
        """A spec that differs from the base only in one kind's surface —
        i.e. a different gate's candidate set, and therefore a different
        content-addressed key."""
        variant = {k: dict(v) for k, v in spec.items()}
        key = "core:Project"
        variant[key] = dict(variant[key], text=f"{variant[key]['text']} #variant-{n}")
        return variant

    @classmethod
    def _seed(cls, spec, tmp_path, count, *, base_mtime=1_000_000.0):
        """``count`` distinct-key npz files, mtimes increasing with ``n``.
        Returns ``[(variant_spec, path)]`` oldest first. The default cap is
        16, so seeding never evicts."""
        import os

        seeded = []
        for n in range(count):
            variant = cls._variant(spec, n)
            idx = KindIndex.build(variant, encoder=StubEncoder(), persist=False)
            path = idx.persist(cache_dir=tmp_path)
            os.utime(path, (base_mtime + n, base_mtime + n))
            seeded.append((variant, path))
        return seeded

    def test_sweep_keeps_the_newest_and_unlinks_the_oldest(self, spec, tmp_path):
        import tortoise.kind_index as ki

        seeded = self._seed(spec, tmp_path, 5)
        evicted = ki._sweep_persisted_indexes(
            tmp_path, keep_path=seeded[-1][1], max_files=2)
        assert sorted(evicted) == sorted(p for _, p in seeded[:3])
        assert sorted(p.name for p in tmp_path.glob("*.npz")) == \
            sorted(p.name for _, p in seeded[3:])

    def test_sweep_is_a_noop_at_or_below_the_cap(self, spec, tmp_path):
        import tortoise.kind_index as ki

        seeded = self._seed(spec, tmp_path, 2)
        assert ki._sweep_persisted_indexes(
            tmp_path, keep_path=seeded[-1][1], max_files=2) == []
        assert all(p.exists() for _, p in seeded)

    def test_sweep_never_evicts_the_just_written_file(self, spec, tmp_path):
        """A coarse mtime granularity ties every file, so the victim is chosen
        by NAME — and the file the caller JUST persisted can land in that tail.
        Evicting it would make ``persist`` a no-op for a fresh key and re-embed
        on every call, which is strictly worse than holding one file over the
        cap."""
        import os

        import tortoise.kind_index as ki

        seeded = self._seed(spec, tmp_path, 3)
        # Force the tie AND put ``keep`` at the name-ordered tail, i.e. exactly
        # where the sweep would evict it if the guard were missing.
        keep = tmp_path / ("0" * 32 + ".npz")
        seeded[0][1].rename(keep)
        for path in [keep] + [p for _, p in seeded[1:]]:
            os.utime(path, (1_000_000.0, 1_000_000.0))
        evicted = ki._sweep_persisted_indexes(tmp_path, keep_path=keep, max_files=1)
        assert keep.exists(), "the file just written must never be evicted"
        assert keep not in evicted
        assert len(evicted) == 1, "the rank-2 file is still evicted for the cap"

    def test_sweep_never_touches_an_in_flight_temp(self, spec, tmp_path):
        """The per-writer save temp (dot-prefixed) is another writer's
        not-yet-renamed file: unlinking it would break its atomic ``replace``."""
        import tortoise.kind_index as ki

        seeded = self._seed(spec, tmp_path, 1)
        temp = tmp_path / f".{seeded[0][1].stem}.4242.deadbeef.tmp.npz"
        temp.write_bytes(b"in-flight")
        ki._sweep_persisted_indexes(tmp_path, keep_path=tmp_path / "other.npz",
                                    max_files=0)
        assert temp.exists(), "an in-flight temp was swept"
        assert not seeded[0][1].exists(), \
            "the real file beyond the cap must still be swept"

    def test_sweep_never_raises(self, spec, tmp_path, monkeypatch):
        """It runs on the capture write path — a cache must never break a
        write (missing dir, failing ``unlink``)."""
        import tortoise.kind_index as ki

        assert ki._sweep_persisted_indexes(tmp_path / "absent",
                                           keep_path=tmp_path / "x.npz",
                                           max_files=0) == []
        self._seed(spec, tmp_path, 2)

        def boom(self, *a, **k):
            raise PermissionError("read-only")

        monkeypatch.setattr(Path, "unlink", boom)
        assert ki._sweep_persisted_indexes(tmp_path,
                                           keep_path=tmp_path / "x.npz",
                                           max_files=0) == []

    def test_persist_bounds_the_directory(self, spec, tmp_path, monkeypatch):
        """The integration pin: N+1 distinct-gate persists leave at most N npz
        files, and the evicted ones are the least-recently-written."""
        import os

        import tortoise.kind_index as ki

        monkeypatch.setattr(ki, "_MAX_PERSISTED_INDEXES", 3)
        written = []
        for n in range(5):
            idx = KindIndex.build(self._variant(spec, n), encoder=StubEncoder(),
                                  persist=True, cache_dir=tmp_path)
            path = idx.persist(cache_dir=tmp_path)
            os.utime(path, (1_000_000.0 + n, 1_000_000.0 + n))
            written.append(path)
        assert len(list(tmp_path.glob("*.npz"))) == 3
        assert written[-1].exists()
        assert not written[0].exists() and not written[1].exists()

    def test_failed_save_evicts_nothing(self, spec, tmp_path, monkeypatch):
        """The sweep runs AFTER a successful ``replace`` only: a save that
        raises must not take a peer index down with it."""
        import numpy as np

        import tortoise.kind_index as ki

        seeded = self._seed(spec, tmp_path, 3)
        monkeypatch.setattr(ki, "_MAX_PERSISTED_INDEXES", 1)
        idx = KindIndex.build(self._variant(spec, 99), encoder=StubEncoder(),
                              persist=False)

        def boom(*a, **k):
            raise RuntimeError("save failed")

        monkeypatch.setattr(np, "savez", boom)
        with pytest.raises(RuntimeError):
            idx.persist(cache_dir=tmp_path)
        assert all(p.exists() for _, p in seeded), "a failed save evicted peers"

    def test_load_degrades_to_a_miss_when_the_file_vanished(
            self, spec, tmp_path, monkeypatch):
        """The sweep can unlink between ``exists()`` and the open: that is a
        miss (the caller rebuilds), never an exception out of the classifier."""
        import tortoise.kind_index as ki

        variant = self._variant(spec, 0)
        idx = KindIndex.build(variant, encoder=StubEncoder(), persist=False)
        assert idx.persist(cache_dir=tmp_path).exists()

        class _Vanished:
            @staticmethod
            def load(*a, **k):
                raise FileNotFoundError("evicted by a concurrent sweep")

        monkeypatch.setattr(ki, "np", _Vanished)
        assert KindIndex.load(variant, cache_dir=tmp_path) is None

    def test_load_refreshes_recency(self, spec, tmp_path):
        """A gate READ constantly but written once keeps its npz: the sweep
        evicts by least-recently-USED, so a load bumps the mtime that ranks it
        (otherwise a burst of new gates evicts the hot index and every boot
        re-embeds it — the exact cost the persisted set exists to avoid)."""
        import os

        seeded = self._seed(spec, tmp_path, 1)
        variant, path = seeded[0]
        os.utime(path, (1_000_000.0, 1_000_000.0))
        assert KindIndex.load(variant, cache_dir=tmp_path) is not None
        assert path.stat().st_mtime > 1_000_000.0
