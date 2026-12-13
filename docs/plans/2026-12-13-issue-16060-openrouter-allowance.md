<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16060#issuecomment-7676779314 -->
<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->
<!-- doc_status: live -->
# OpenRouter allowance alerts for #16060

Use `executing-plans` after independent review. The epistemic team owns this change.

The [owner decision](https://github.com/daniel-ospina/tortoise/issues/16060#issuecomment-7676737335)
calls for a warning at $100 and an urgent alert at $50 of remaining key allowance.
The scheduled workflow will run the existing monitor separately for each provider,
with independent failure outcomes, private state and delivery identifiers. The
OpenRouter invocation reads only its own key metadata. Keep the existing DeepSeek
defaults, runtime billing incidents and spending limits unchanged. Account credits
remain outside the scope of this check.

### Integration Surface Map

| Boundary | Flow | Verification | Failure cases |
|---|---|---|---|
| OpenRouter key API | Authenticated GET to `/api/v1/key` | Parse finite USD limits and remaining allowance with the standard library | Missing, unlimited, invalid, exhausted, inaccessible and timed-out keys |
| Private R2 storage | Read and write one object per provider | Repeat polls against isolated state, then simulate a monthly reset | Duplicate alerts, cross-provider interference, lost recovery |
| Telegram and Resend | Outbound private alerts | Capture both requests at the transport boundary | Partial delivery, replay, misleading account wording |
| GitHub Actions | Scheduled and manual invocations | Validate workflow and run both commands with simulated endpoints | Failed first poll, public disclosure, dry-run writes |

### Verification Plan

Use Python 3.12 in the private test lane. First run the new behavior test against
the unchanged code. Then run `python tools/test_lane.py run -- tests/test_provider_balance.py -q`
and check bare-interpreter imports, workflow validation and dry-run output.
No browser, SQL, or live notification delivery is involved.

### Wiring

| Consumer | Change |
|---|---|
| `.github/workflows/provider-balance-watch.yml` | Retain the schedule and concurrency group. Allow both polls to finish independently and bind each provider key only to its polling step. |
| `tortoise/provider_balance.py` | Select the fetcher and USD thresholds at the CLI, reuse the existing monitor, and identify the provider in failure messages, private alerts and state. |
| `tortoise/email_notify.py`, `tortoise/notify.py`, `tortoise/operator_alert.py` | Preserve the shared mail functions and constants. |
| `docs/ops/registry-backup-dr.md` | Explain key allowance, monthly recovery, and missing-cap handling. |

### Task 1 — Monitor the backup key

**Intent** — Warn operators before the backup reaches its spending limit.

**Acceptance** — With a finite key, crossing $100 and $50 triggers one alert per
channel for each crossing. Continued low readings stay quiet and recovery rearms
the alerts. A failure of either poll leaves the other operational. Public output
contains no balances, recipient addresses or credentials.

**Files** — Update the workflow, monitor and runbook above. Exercise the behavior
in `tests/test_provider_balance.py`. Write the behavior test first, implement the
provider selection and failure handling, wire the schedule, then run the checks.

### Review Scope Contract
**Class:** ops-infra

- R1 — Incorrect units or missing cap creates a false alert. Verify exact thresholds, zero, explicit null and malformed responses separately.
- R2 — One provider suppresses the other. Simulate simultaneous crossings, independent state, reset and failed authentication.
- R3 — Channel retries duplicate notifications. Verify each delivery and retry across consecutive runs.
- R4 — A manual drill sends messages or publishes sensitive values. Check outbound operations and captured logs with sentinel secrets and balances.

Keep unrelated billing policies, account credentials and customer-facing routing
out of scope. Each risk needs observable evidence before release.
