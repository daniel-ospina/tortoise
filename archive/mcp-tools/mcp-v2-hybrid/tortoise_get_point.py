# Archived mcp-tool `tortoise_get_point` — REMOVED from the product surface (#11609).
#
# batch:   mcp-v2-hybrid
# reason:  removed by the MCP v2 hybrid 2-layer surface (#17543, AD-6/AD-6b/AD-6e/AD-6g/AD-6h); clean break with actionable replacement error, archived for recoverability
# source:  tortoise/tool_registry.py @ 385aa763e7e730313026041fc4dfc3ead9943d4e
#
# This file IS the source of record. To restore: copy each block below back into the
# file named in ITS OWN `verbatim from <path>` banner (one symbol can span more than
# one file), then run `uv run python tools/archive_surface.py check` (which fails
# while `archive/` and the live surface disagree).
#
# ⛔ NOT part of the product: not importable from `tortoise`, not served over MCP, and
#    not pointed at by any retired-forward name. Do not import this file.

ARCHIVED_KIND = 'mcp-tool'
ARCHIVED_SYMBOL = 'tortoise_get_point'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_get_point",
        id="surface.get_point",
        # #12941: an ARMED deployment (`TORTOISE_RECORD_SERVE`) adds two things a
        # client cannot infer from the pre-#12941 sentence: a found node names
        # the store that answered (`servedFrom` / `fallbackReason`), and an
        # answer no reachable store could SEE is a dict carrying
        # `residency: "not-hot"` rather than an empty one (#7952). ⛔ `{}` does
        # NOT mean "we checked and it is not there": it is an ESTABLISHED
        # absence when the record answered, and it is also what an `off`
        # deployment with the marker unarmed returns — an empty answer that says
        # NOTHING about whether the node exists (the pre-#12941 shape). So
        # `if result:` separates an empty answer from a found node and NOTHING
        # MORE: the marker shape is a TRUTHY dict carrying no node properties,
        # so a write-verification that stops at `if result:` reports a node this
        # store could not see as a successful write. It must ALSO read
        # `result.get("id")` or refuse the `residency` marker
        # (`tortoise/sdk.py::get_point` states the same rule for the SDK shape,
        # and the two must not disagree).
        # ⚠️ The LIVE canonical tool is `tortoise_get_entity` (this name is its
        # RETIRED alias); its description is the owner-approved surface text and
        # is NOT edited here.
        description=("Get a single Point by ID. Returns all properties, or empty dict "
                     "(with TORTOISE_RECORD_SERVE armed: found answers name the store "
                     "via servedFrom/fallbackReason, and an answer the store could not "
                     "see carries residency=\"not-hot\" instead of being empty)."),
        risk="read",
        http_policy=True,
        sdk_method="_get_point",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_get_point(id: str) -> dict:
    """Get a single Point by ID. Returns all properties, or empty dict.
    Alias → get(id, type='point') (epic #888 W3).

    ⚠️ ARMED MODES (`TORTOISE_RECORD_SERVE`) change what an ABSENT answer looks
    like, in one direction only: a node that does not exist still returns `{}`,
    while an answer the store could not SEE returns a dict carrying
    `residency: "not-hot"`. That is deliberate — `not-hot` is never an empty
    answer (#7952), and a found node additionally names the store that answered
    (`servedFrom` / `fallbackReason`). With `TORTOISE_RECORD_SERVE` unset the
    seam is never consulted — but `TORTOISE_RESIDENCY` arms the marker
    SEPARATELY, so on a cache that declares itself PARTIAL and does not cover
    the id this door answers `{"residency": "not-hot"}` where pre-#12941 it
    answered `{}` (#7952). Neither flag is set by default.

    #12941 — THIS DOOR HONOURS `TORTOISE_RECORD_SERVE`. The read runs through
    `TortoiseSDK.get_point(..., served_out=...)`, the opt-in caller-facing form
    of the one seam (`tortoise/record_serve.py`), so an agent that writes and
    then verifies does not read back ABSENT: the record answers when the cache
    is cold (`off` mode, the default, is unchanged). The store that answered is
    named on the response — `servedFrom` / `fallbackReason` — and an answer the
    store could not see carries `residency: "not-hot"` instead of an empty dict
    (#7952). The MCP lane already carries the record tenant ambiently
    (`mcp_auth._record_tenant_scope`, installed by `OrgResolutionMiddleware`
    since #9192/#10025/#10046), which is why this door can consult the record at
    all — `record_serve`'s `internal-accessor` exclusion was written when it
    could not.

    ⛔ AN ARMED ABSENCE STILL RETURNS `{}` (#12941 review P0-1). The seam's
    attribution is NOT merged into an answer that found nothing: this tool's
    contract is "properties, or empty dict", and a verifier written as
    `if out: my write landed` would read a TRUTHY attribution dict for a node
    that does not exist as a success — the same wrong answer this issue removes,
    inverted. So an absence the RECORD established (`servedFrom: record`, or a
    `record-miss` fallback) returns `{}` exactly as `off` mode does; only a
    `not-hot` answer — which is NOT an absence claim, and must never read as an
    empty one (#7952) — returns a non-empty dict, carrying the marker and the
    reason. The full attribution for an established absence stays available to
    SDK callers through the `served_out` sink, which is caller-owned and cannot
    be confused with the node.

    ⛔ OWNERSHIP OF THE OUT-DICT. `served_out` is filled by the seam and merged
    into a FOUND answer, and there the attribution WINS over a stored property
    of the same name: a caller that cannot tell a fallback from stored data
    would have exactly the invisible fallback this seam forbids (the
    reserved-name rule `hosted_api.get_point` states). In `off` mode with no
    marker armed the dict is empty, so the response is the pre-#12941 shape
    exactly.
    """
    return _read_point_served(id)
