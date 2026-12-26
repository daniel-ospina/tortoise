#!/usr/bin/env bash
# tortoise-hook-version: 1
# Tortoise session capture for Devin CLI — Stop hook (#2124).
#
# Devin CLI's local SQLite store has no documented public schema, whereas its
# documented lifecycle hooks hand us both sides of every turn on stdin:
#   * UserPromptSubmit → {session_id, prompt_id, prompt} (spooled by volunteer-turn.sh devin)
#   * Stop             → {session_id, prompt_id, stop_hook_active, last_assistant_message}
#
# This hook appends the assistant turn to a per-session JSONL spool file
# (`$TORTOISE_DEVIN_SPOOL_DIR/<slug>-<sha256[:12]>.jsonl`, default
# `~/.tortoise/devin-turns/`, mode 0600) that `tortoise sessions import
# --harness devin <file>` parses cleanly.
#
# Fail-open contract: NEVER print to stdout (Devin interprets non-empty Stop
# stdout / exit 2 as a block/retry decision) and ALWAYS exit 0.
set -euo pipefail

case "${TORTOISE_CAPTURE:-}" in
  0|[Ff][Aa][Ll][Ss][Ee]|[Nn][Oo]|[Oo][Ff][Ff]) exit 0 ;;
esac
case "${TORTOISE_CAPTURE_CONSENT:-}" in
  0|[Ff][Aa][Ll][Ss][Ee]|[Nn][Oo]|[Oo][Ff][Ff]) exit 0 ;;
esac

PY3="$(command -v python3 || true)"
[ -z "$PY3" ] && exit 0

"$PY3" -c '
import sys
sys.path[:] = [p for p in sys.path if p not in ("", ".")]
import datetime, hashlib, json, os, re
from pathlib import Path

raw = sys.stdin.read()
if not raw or not raw.strip():
    raise SystemExit(0)
try:
    d = json.loads(raw)
except Exception:
    raise SystemExit(0)
if not isinstance(d, dict):
    raise SystemExit(0)

# Respect local ~/.tortoise/settings.json capture.harnesses.devin=false
try:
    settings_path = Path.home() / ".tortoise" / "settings.json"
    if settings_path.is_file():
        sdoc = json.loads(settings_path.read_text(encoding="utf-8"))
        cap = sdoc.get("capture") if isinstance(sdoc, dict) else None
        harnesses = cap.get("harnesses") if isinstance(cap, dict) else None
        if isinstance(harnesses, dict) and harnesses.get("devin") is False:
            raise SystemExit(0)
except SystemExit:
    raise
except Exception:
    pass

text = d.get("last_assistant_message")
if not isinstance(text, str) or not text.strip():
    raise SystemExit(0)

sid_raw = d.get("session_id") or d.get("sessionId") or "unknown"
sid = str(sid_raw).replace("\r", "").replace("\n", "").replace("\x00", "").strip()[:256] or "unknown"
pid_raw = d.get("prompt_id") or d.get("promptId") or ""
pid = str(pid_raw).replace("\r", "").replace("\n", "").replace("\x00", "").strip()[:256]

spool_override = os.environ.get("TORTOISE_DEVIN_SPOOL_DIR", "").strip()
spool_dir = Path(spool_override) if spool_override else (Path.home() / ".tortoise" / "devin-turns")
spool_dir.mkdir(parents=True, exist_ok=True)
try:
    os.chmod(spool_dir, 0o700)
except OSError:
    pass

slug = re.sub(r"[^A-Za-z0-9._-]+", "_", sid).lstrip("._-")[:80].rstrip("._-") or "session"
digest = hashlib.sha256(sid.encode("utf-8")).hexdigest()[:12]
out_path = spool_dir / f"{slug}-{digest}.jsonl"

rec = {
    "session_id": sid,
    "prompt_id": pid,
    "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    "role": "assistant",
    "text": text.strip(),
}
line = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
fd = os.open(str(out_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
try:
    os.write(fd, line)
finally:
    os.close(fd)
' >/dev/null 2>&1 || true

exit 0
