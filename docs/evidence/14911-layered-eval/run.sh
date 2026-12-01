#!/usr/bin/env bash
# #14911 — the one way to run the layered eval.
#
# Shape inherited from `docs/evidence/14691-noise-validation/run.sh` on purpose: NO
# box-bound path and NO credential store is baked in, so the run reproduces anywhere
# the prerequisites are met.
#
# Prerequisites:
#   TORTOISE_DB_URI   the private lane FalkorDB URI. This lane used its own container
#                     (`uv run python tools/test_lane.py uri`) — never the shared
#                     6379 instance, never `live-v5`. The runner writes only to a
#                     per-tier graph it mints itself (`t14911_<profile>_<tier>`, the
#                     prefix asserted in `graph_name()`), and it refuses a URI whose
#                     OWN graph is `live-v5`. The two guards answer different
#                     questions on purpose: a private lane's URI legitimately ends
#                     in `tortoise_test_matrix`, so a prefix rule applied to the URI
#                     would refuse every correct lane (see `refusable_uri`).
#   DEEPSEEK_API_KEY  the extraction LLM credential — required ONLY by a real
#                     `run_tiers.py` run (`--probe-jev`/`--reindex` need none). `score_tiers.py` makes no model call at all.
#                     Never read from a file by this script.
# Optional:
#   TORTOISE_VENV     interpreter root (default: <worktree>/.venv)
#
# Usage:
#   ./run.sh run_tiers.py                 # the whole two-pack run
#   ./run.sh run_tiers.py --profile core --only T-easy
#   ./run.sh score_tiers.py               # pure function of out/, no key, no graph
set -euo pipefail

WT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"   # worktree root
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"          # this bundle
VENV="${TORTOISE_VENV:-$WT/.venv}"
PY="$VENV/bin/python"

if [ ! -x "$PY" ]; then
  echo "no interpreter at $PY — set TORTOISE_VENV" >&2
  exit 1
fi

export PYTHONPATH="$WT"
export TORTOISE_DB_URI="${TORTOISE_DB_URI:?set TORTOISE_DB_URI (see header)}"

cd "$WT"

# The script argument may be a bare filename (run from this directory) or a path
# relative to the worktree root. Resolve the bare form FIRST, so the credential
# check below and the interpreter both see the same argv.
if [ $# -gt 0 ] && [ ! -e "$1" ] && [ -e "$HERE/$1" ]; then
  SCRIPT="$HERE/$1"
  shift
  set -- "$SCRIPT" "$@"
fi

# The credential belongs to the phase that makes the LLM call, not to the driver:
# the scorer must be runnable with no key at all.
case " $* " in *" --probe-jev "*|*" --reindex "*) NEEDS_LLM=0 ;; *) NEEDS_LLM=1 ;; esac
if [ "$(basename "${1:-}")" = "run_tiers.py" ] && [ "$NEEDS_LLM" = 1 ]; then
  export DEEPSEEK_API_KEY="${DEEPSEEK_API_KEY:?set DEEPSEEK_API_KEY — this script reads no credential store}"
fi

exec "$PY" "$@"
