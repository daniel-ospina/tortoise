"""The embedding-writer register's own REFUSALS: a bad declaration must not silently win.

⚠️ THIS FILE IS THE SURVIVOR OF `#14948` (wave 2), not a new suite. It replaces
`tests/test_embed_writer_register.py` (5,526 lines, 54 tests, 148.13 s measured
locally), which pinned the DECLARATION TABLE, the instrument's discovery map, the
alias spellings its AST/regex walk cannot see, and one positive control per shape.
Those are pins on a census: they red when the walk is refactored and they name no
customer-visible defect.

What is kept is the register's own CONTRACT, because each of these is a refusal in
product code (`tortoise/embed_writer_register.py`, imported by
`tests/test_11641_runtime_vector_label.py` and read by
`tools/strip_graph_entity_vectors.py`):

* a duplicated key must RAISE — a plain dict comprehension would silently keep the
  second declaration, so the stale one survives a rewrite;
* `bypass` must never be a declarable class — an accepted exemption and an observed
  bypass cannot share a spelling;
* an undeclared writer must be a REFUSAL, never a default — a `.get()` that answers
  makes "no silent bypass" a claim the code cannot keep;
* a declaration with no seam, no owning issue, a bare function name, or an EMPTY
  register must be refused.

⚠️ What is NOT re-derived here: the per-writer `stores` labels at HEAD. That arm
(`test_every_declared_label_re_derives_at_this_head`, with its 35-entry
`LABEL_EVIDENCE` table) went with the suite. `tools/strip_graph_entity_vectors.py`
reads `stores` as its population and is fail-closed on an UNREADABLE or EMPTY
register, but not on UNDER-declaration — a writer dropped from one label's `stores`
while a sibling still declares that label keeps the population non-empty. That gap is
recorded on the tool and tracked as its own issue rather than re-pinned here.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tortoise import embed_writer_register as register  # noqa: E402
from tortoise.embed_writer_register import (  # noqa: E402
    CLASSES,
    EXEMPT,
    NO_LIVE_VECTOR,
    RECOGNISED_PRODUCER,
    DuplicateWriterDeclaration,
    UnknownWriterClass,
    UnclassifiedWriterKey,
    WriterClass,
)
from tools import dod_5090_probe as probe  # noqa: E402


def _record(
    cls: str = EXEMPT,
    reason: str = "`tortoise.z::_w` reads one",
    owner: str = "#11085",
    stores: tuple[str, ...] | str = NO_LIVE_VECTOR,
) -> WriterClass:
    return WriterClass(cls, reason, owner, stores)


def test_a_duplicate_declaration_raises_instead_of_the_last_one_winning() -> None:
    """D4: a duplicated declaration must not silently win."""
    key = "tortoise.z::_w"
    with pytest.raises(DuplicateWriterDeclaration) as excinfo:
        register.load([(key, _record()), (key, _record(RECOGNISED_PRODUCER))])
    assert key in str(excinfo.value)
    # …and the freeze is what raises it: a plain dict comprehension would keep the SECOND entry.
    assert register.load([(key, _record())])[key].cls == EXEMPT


def test_a_bypass_class_is_never_declarable() -> None:
    """`bypass` is a DEFECT the instrument can name — never a class a writer can hold."""
    assert "bypass" not in CLASSES
    assert probe.CENSUS_BYPASS not in CLASSES, (
        "the instrument's `bypass` class must never become declarable — an accepted "
        "exemption and an observed bypass cannot share a spelling")
    for bad in ("bypass", probe.CENSUS_BYPASS, "", "exmpt"):
        with pytest.raises(UnknownWriterClass):
            register.load([("tortoise.z::_w", _record(bad))])
    live = sorted({entry.cls for entry in register.EMBED_WRITER_CLASSES.values()})
    assert live == sorted(CLASSES), live


def test_an_undeclared_writer_is_a_refusal_not_a_default() -> None:
    """No fallback. A writer nobody declared must raise."""
    missing = "tortoise.sdk::_a_writer_nobody_declared"
    assert not register.is_declared(missing)
    assert register.EMBED_WRITER_CLASSES.get(missing) is None, (
        "a `.get()` that answers is a default, and a default makes 'no silent bypass' "
        "a claim the code cannot keep")
    with pytest.raises(UnclassifiedWriterKey) as excinfo:
        register.classify(missing)
    assert missing in str(excinfo.value)
    # The refusal's REMEDY is the only instruction the next declaration's author reads,
    # so it must name the field that is now REQUIRED. `stores` (#11492) is defaultless: a
    # remedy of `WriterClass(cls, reason, "#N")` raises a bare TypeError at import instead
    # of this register's designed, NAMED refusal.
    assert "stores" in str(excinfo.value), (
        f"the refusal tells an author how to declare a writer; `stores` is required, so "
        f"a remedy that omits it cannot be followed: {str(excinfo.value)!r}")
    assert register.undeclared([missing, *register.EMBED_WRITER_CLASSES]) == (missing,)


def test_a_declaration_without_a_seam_an_owner_or_a_key_is_refused() -> None:
    """`{class, reason, owner_issue, stores}` — a class with no seam behind it is a claim."""
    with pytest.raises(ValueError):
        register.load([("tortoise.z::_w", _record(reason="   "))])
    with pytest.raises(ValueError):
        register.load([("tortoise.z::_w", _record(owner="11085"))])
    with pytest.raises(ValueError):
        register.load([("_w", _record())])  # a bare function name is not an identity
    with pytest.raises(ValueError):
        register.load([])
