"""#5058 — the PRE-FIX arm, for the "the new tests red before the fix" claim.

Run it against a checkout of the parent commit (a clean worktree there):

    git worktree add --detach /tmp/prefix-5058 1d950e84ec4df
    cd /tmp/prefix-5058 && python3 /path/to/docs/evidence/5058/prefix_probe.py

Measured output on 2026-11-29 (HEAD~1 = 1d950e84ec4df):

    PRE-FIX known route  -> cost_usd= 0.0 calls_without_cost= 1 cost_source= None
    PRE-FIX unknown route-> cost_usd= 0.0 calls_without_cost= 1 cost_source= None

Both cases are the SAME value, which is the defect in one line: a paid call and
a call we cannot price were indistinguishable, and ``cost_source`` did not
exist. ``tests/test_5058_provider_silent_cost.py`` asserts ``> 0.0`` for the
first and ``is None`` for the second, so both assertions red on this commit.
"""
import sys

# The probe must import the PARENT commit's tree, so the path is inserted
# before the import that depends on it (E402 is the point here, not an
# oversight).
sys.path.insert(0, "/tmp/prefix-5058")

from tortoise import extractor_v2 as v2  # path inserted above

print("module:", v2.__file__)


def rollup(*calls):
    stats = {}
    for kw in calls:
        v2._accumulate_call_cost(stats, **kw)
    llm = {"calls":0,"retries":0,"truncated":0,"deadline_aborts":0}
    v2._rollup_llm(llm, stats, "s1")
    return llm

known = rollup(dict(prompt_tokens=24599, completion_tokens=2892, cost_usd=None,
                    provider="deepseek-direct", model="deepseek-v4-flash",
                    cache_hit_tokens=16256))
unknown = rollup(dict(prompt_tokens=24599, completion_tokens=2892, cost_usd=None,
                      provider="some-route", model="some-unlisted-model",
                      cache_hit_tokens=0))
print("PRE-FIX known route  -> cost_usd=", repr(known["cost_usd"]),
      "calls_without_cost=", known["calls_without_cost"],
      "cost_source=", known.get("cost_source"))
print("PRE-FIX unknown route-> cost_usd=", repr(unknown["cost_usd"]),
      "calls_without_cost=", unknown["calls_without_cost"],
      "cost_source=", unknown.get("cost_source"))
