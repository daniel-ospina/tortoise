"""#10354 — the cold pack-catalog compile is not pure-Python YAML bound.

Measured on a fresh process (the hosted-e2e lane's FIRST ``POST /v1/points``
on a new tenant graph): the cold kind-index compile parsed the 8 shipped pack
manifests **43 times** with ``yaml.safe_load`` (the pure-Python ``SafeLoader``)
and took **2.18 s of a 3.64 s** first write — inside
``mcp_auth._TRANSPORT_WAIT_BOUND_S`` (10 s), which the same write breached on
loaded runners (``tests/e2e/hosted/test_01_signup_provision.py:48`` -> 504,
2026-12-16 and 2026-12-17 runs). The write itself is ~0.25 s warm.

Two behavioural facts are pinned here:

1. ``pack_registry.load_pack_yaml`` (the SAFE loader the catalog is parsed
   with) returns EXACTLY what ``yaml.safe_load`` returns on every shipped
   manifest — the fast loader is only worth having when it is semantically the
   same parser.
2. A cold ``compile_kind_index_spec()`` parses each catalog manifest at most
   three times and NEVER through the pure-Python ``yaml.safe_load``. Before
   #10354 it re-read and re-parsed the same file in four separate loops (43
   parses for 8 files); ``compile_value_brief`` parsed each file once for the
   namespace map and again for its kinds and granularity loops, and
   ``compile_kind_index_spec`` then loaded the whole registry a second time.
"""
from __future__ import annotations

import yaml

from tortoise import value_extractor
from tortoise.pack_registry import default_packs_dir, load_pack_yaml


def _shipped_manifests():
    manifests = sorted(default_packs_dir().glob("*/manifest.yaml"))
    assert manifests, "the shipped pack catalog is empty — the assertion below would be vacuous"
    return manifests


def test_load_pack_yaml_equals_safe_load_on_the_shipped_catalog():
    """The fast SAFE loader must parse the shipped catalog to the same body."""
    for mf in _shipped_manifests():
        text = mf.read_text()
        assert load_pack_yaml(text) == yaml.safe_load(text), mf


def test_cold_kind_index_compile_parses_each_manifest_at_most_three_times(monkeypatch):
    """A cold catalog compile: bounded parses, and none through pure-Python YAML."""
    import tortoise.pack_registry as pack_registry

    manifests = _shipped_manifests()
    texts = {mf.read_text() for mf in manifests}
    parses: dict[str, int] = {}
    original = pack_registry.load_pack_yaml

    def _counting_load(text: str):
        key = text[:120]
        parses[key] = parses.get(key, 0) + 1
        return original(text)

    monkeypatch.setattr(pack_registry, "load_pack_yaml", _counting_load)
    # value_extractor imports load_pack_yaml from pack_registry INSIDE the
    # compile (call-time lookup), so the pack_registry patch covers it too.

    def _forbidden_safe_load(*_a, **_k):
        raise AssertionError(
            "the catalog compile parsed a manifest through pure-Python "
            "yaml.safe_load (#10354)")

    monkeypatch.setattr(yaml, "safe_load", _forbidden_safe_load)
    # Clearing the process memos reproduces the COLD compile the first request
    # of a process pays.
    value_extractor._KIND_SPEC_CACHE.clear()
    value_extractor._KIND_SECTION_CACHE.clear()

    spec = value_extractor.compile_kind_index_spec()

    assert spec, "the cold compile produced no kind index"
    assert parses, "the compile parsed no catalog manifest — the spy saw nothing"
    assert set(parses) <= {t[:120] for t in texts}
    worst = max(parses.values())
    assert worst <= 3, (
        f"a catalog manifest was parsed {worst} times in ONE cold compile "
        f"(total parses: {sum(parses.values())} over {len(texts)} manifests)"
    )
