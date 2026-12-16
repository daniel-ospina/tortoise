"""A TEST-LOCAL pack-declared MECHANISM, for suites whose subject is the warning.

⛔ Why this exists (#15195). Several suites pin the MECHANISM leg of the
three-layer model (#9963/#7852) by writing an operator whose `label` is a pack
relation that DECLARES a contradicting mechanism, and they used the shipped
`product-strategy:competesWith` row as that example. #15195 RETIRED that row's
binding (`docs/architecture/CHOICE-SETS.md` §8): competition is a charged SET, so
the word stays declared but binds no mechanism — and a test whose example is the
one row the product deliberately stopped binding is asserting a fact about the
manifest, not about the warning it is named for.

So the declaration is supplied HERE, per test, through the registry seam the door
already reads (`tortoise.pack_registry.declared_mechanisms`, imported
function-locally inside `TortoiseSDK._create_operator`). The behaviour under test —
*a pack relation's own `mechanism` is authoritative for its predicate, and a write
that disagrees is warned* — is unchanged and still exercised; only the SUBJECT of
the example moved off a row that no longer declares one.

ONE home, because a second copy of this patch is how one suite starts declaring a
mechanism the door no longer resolves the same way.
"""
from __future__ import annotations

import contextlib


@contextlib.contextmanager
def pack_declares(label: str, mechanism: str):
    """Declare ``label`` as ``mechanism`` for the duration of the block.

    The patched reader delegates to the REAL one and only ADDS an entry for
    ``label``, so every other declaration (the shipped rows, the closed semantics
    map) answers exactly as it does in production. The source string names the
    relation and says it is test-local, so a failure message cannot be mistaken
    for a claim about a manifest.
    """
    import tortoise.pack_registry as pack_registry

    real = pack_registry.declared_mechanisms
    source = f"the pack relation {label!r} (test-local declaration)"

    def _patched(*args, **kwargs):
        found = list(real(*args, **kwargs))
        if kwargs.get("label") == label and (mechanism, source) not in found:
            found.append((mechanism, source))
        return found

    pack_registry.declared_mechanisms = _patched
    try:
        yield
    finally:
        pack_registry.declared_mechanisms = real
