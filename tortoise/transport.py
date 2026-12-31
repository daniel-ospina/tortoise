"""Neutral transport-context module (#1987 Task 6/8).

A zero-import module (stdlib only) defining the selfhost-transport signal
for the ask lane's metering/budget exemptions — a dedicated ContextVar
channel that both ``tortoise.sdk``/``tortoise.metering``/``tortoise.quota``
and the MCP auth layer can import without a cycle (``mcp_auth`` imports
``tortoise.sdk``, so ``sdk``/``metering``/``quota`` cannot import
``tortoise.mcp_auth``).

Why a dedicated flag (not the org_id VALUE, not ``_transport_mode``):

  * hosted org ids are RAW — only graph names are ``org_``-prefixed
    (``graph_name = f\"org_{org_id}\"``, hosted_api.py) — so a hosted org
    legitimately named \"selfhost\" delivers the IDENTICAL org_id value to
    the identical call site; keying the exemption on the value cannot
    distinguish hosted from selfhost.
  * the existing ``_transport_mode`` ContextVar is set to ``\"http\"`` on BOTH
    the hosted MCP path AND the selfhost MCP path — it cannot distinguish
    them either.

The flag is set True ONLY by the selfhost HTTP MCP transport
(``TransportModeMiddleware.dispatch`` — a named Task 8 deliverable on
``tortoise/mcp_auth.py``), the only selfhost transport whose org_id is
truthy (\"selfhost\"). The stdio bootstrap and the selfhost REST handler
rely on ``not org_id`` (org_id=None) and do NOT need the flag.
"""
from __future__ import annotations

from contextvars import ContextVar

#: True while a SELFHOST HTTP MCP transport is serving the request. Read by
#: ``record_ask_usage`` (tortoise/metering.py) and the shared ask budget
#: helper (tortoise/quota.py) alongside ``not org_id`` as the exemption
#: condition. Set ONLY by selfhost transport code.
_selfhost_transport: ContextVar[bool] = ContextVar("_selfhost_transport",
                                                   default=False)

#: True while a LOCAL stdio MCP transport is serving the request (#17544,
#: AD6c). Set by ``tortoise.mcp_server.main()`` before ``mcp.run()`` so the SDK
#: write-refresh seam (``sdk._mark_dirty`` -> ``_write_refresh``) can run its
#: bounded post-commit local EP pass for self-hosted CLI users. A neutral
#: ContextVar for the same reason as ``_selfhost_transport``: ``tortoise.sdk``
#: cannot import ``tortoise.mcp_auth``.
_stdio_transport: ContextVar[bool] = ContextVar("_stdio_transport",
                                                default=False)
