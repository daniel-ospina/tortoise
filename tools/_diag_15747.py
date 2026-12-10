"""Temp diagnostic — where does the mock's entity go under the new grounding gate?"""
import os, tempfile, json
os.environ.setdefault("TORTOISE_SESSION_LLM_MOCK", "1")
from tortoise.sdk import TortoiseSDK

d = tempfile.mkdtemp()
sdk = TortoiseSDK(os.path.join(d, "q.db"))
try:
    rec = sdk._capture_session([{"role": "user", "content": "okay"}], session_id="diag_s1")
    print("KEYS:", sorted(rec.keys()))
    for k in ("admission", "admission_warnings", "warnings", "demoted"):
        if k in rec:
            print(f"--- {k} ---")
            print(json.dumps(rec[k], indent=2, default=str)[:3000])
finally:
    sdk.close()
