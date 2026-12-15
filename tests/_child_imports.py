"""Filtered child import roots shared by capture and disclosure child processes (#10012, #10060, #16339)."""

from __future__ import annotations

import os
import sys
import sysconfig

_STDLIB_TOP_LEVEL = frozenset(sys.stdlib_module_names)


def _stdlib_roots() -> frozenset[str]:
    """The interpreter's OWN stdlib directories — which contain `types.py` by definition.

    Without this the check below would classify the standard library as a shadow of
    itself and drop it from the child's PYTHONPATH (it did, on the first cut: the only
    entry filtered on a normal run was `/usr/lib/python3.12`).
    """
    roots = set()
    for key in ("stdlib", "platstdlib"):
        path = sysconfig.get_path(key)
        if path:
            roots.add(os.path.realpath(path))
    return frozenset(roots)


def _shadows_the_stdlib(directory: str) -> bool:
    """True when `directory` carries a top-level name that SHADOWS a stdlib module.

    A verbatim `sys.path` pass-through is not safe, because at test time `sys.path` also
    carries roots pytest inserted for COLLECTION rather than for import: a directory that
    holds test modules but no `__init__.py` (that is `tests/eval`, which CARRIED `types.py`
    until #10060 renamed it to `eval_types.py`; the shape is stated in the past tense
    because the file is gone, while the predicate itself stays general — any stdlib-named
    file at any root is still excluded)
    is put on `sys.path` verbatim. THIS process cannot see the damage — `types` is already
    in `sys.modules`, so nothing re-resolves it — but a fresh interpreter can, and it
    fails: at STARTUP in the interpreter CI uses (`pip install -e .` puts setuptools'
    editable finder in site-packages, so `site.addpackage` imports and reaches `types`
    before any user code runs), or, in a bare interpreter, on the first import chain
    that reaches `types` (`import yaml` -> ... -> `_weakrefset` ->
    `from types import GenericAlias`). Because several chains converge on `types`, the
    failure looks total rather than import-specific. Both shapes are measured below.

    ⚠️ WHICH mechanism fires depends on the child interpreter, and the ORIGINAL
    attribution here (`site` -> `importlib.util` -> `types` "before running a line
    of its own code") was RIGHT for CI; a later correction said the opposite
    outright and that correction was the error. MEASURED on CPython 3.12 with the
    real former shadow file restored as `types.py`:

    * an interpreter with setuptools' import-based editable install — what
      `pip install -e .` writes, this repo's layout forces, and every `python-ci`
      job that installs the package carries — dies at startup:
      `init_import_site: Failed to import the site
      module` -> `ImportError: cannot import name 'MappingProxyType' from
      partially initialized module 'types'`, exit 1;
    * a BARE interpreter exits 0 for `-c "pass"` and dies later, on the first
      import chain that reaches `types` (`import yaml`, via `_weakrefset`), with
      `GenericAlias` missing.

    The 2026-10-26 CI failure below is the STARTUP shape (`MappingProxyType`), not the
    import-chain one; the chain quoted above is what a bare child would hit.
    The remedy — rename — is the same either way.

    Measured 2026-10-26, CI `test (g)`: both `TestCliRender` pins went red on that line,
    while a single-file run of this module passes — collection of `tests/eval` is what puts
    the shadow on the path, so the harness was breaking its own children only in the full
    suite. Such a root is a collection artifact, not a dependency, so it is not exported.

    Only the top level is inspected (a shadow is only reachable at the top level), so this
    stays one `scandir` per root and never walks a tree. The interpreter's own stdlib dir is
    exempt: it holds `types.py` because that IS `types`, so exporting it is correct.
    """
    if os.path.realpath(directory) in _stdlib_roots():
        return False
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if name.endswith(".py"):
                    name = name[:-3]
                if name in _STDLIB_TOP_LEVEL:
                    return True
    except OSError:
        return False
    return False


def _exportable_roots() -> list[str]:
    """This process's import roots, minus any a child interpreter could not survive."""
    return [p for p in sys.path if p and not _shadows_the_stdlib(p)]
