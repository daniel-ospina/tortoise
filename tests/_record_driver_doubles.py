"""Test-only connection shapes that positively model a psycopg2 connection.

#18007: `record_projection._apply_tenant_scope` now takes the one-round-trip
combined prologue (#14524) ONLY for a connection positively identified as
psycopg2 by inheritance (its MRO names a psycopg2 base class). An
application-defined `connection_factory` subclass is recognised; psycopg3,
PGlite and any unknown/non-psycopg2 driver keep the legacy two-statement
prologue.

A recorder fake that pins the combined prologue therefore has to carry the same
driver base as the production connection it stands in for. Plain classes in
test modules are unknown drivers now. The base below models only the driver
identity the production check reads (a base class whose defining module is
`psycopg2.extensions`), without importing the C extension or inheriting its
read-only descriptors (`closed`, `autocommit`, …) that the recorders shadow.
"""
from __future__ import annotations


class _Psycopg2Base:
    """Stand-in for `psycopg2.extensions.connection` in a double's MRO."""


_Psycopg2Base.__module__ = "psycopg2.extensions"
_Psycopg2Base.__name__ = "connection"
_Psycopg2Base.__qualname__ = "connection"


class Psycopg2ConnectionDouble(_Psycopg2Base):
    """A DB-free connection double that identifies as a psycopg2 connection."""
