---
title: "agent-infra Setup and Farm-Drift Checks"
type: engineering
domain: platform
doc_status: live
created: 2026-12-19
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: agent-infra setup, scripts symlink, farm drift, harness pin
aboutObjects: tools/link_agent_infra_scripts.py, AGENTS.md, premise-labs/agent-infra
---

# `agent-infra` Setup and Farm-Drift Checks

Operational reference moved out of `AGENTS.md` so universal agent instructions stay compact and readable without truncation.

## Prerequisite

`AGENT_INFRA_PATH` must be set in your shell profile (for example `~/.zshrc`). The auto-sync extension, pre-commit version gate, and bootstrap CLI require it. Verify with:

```bash
echo "$AGENT_INFRA_PATH"
```

See the `premise-labs/agent-infra` README (Prerequisites section) for initial setup.

## Repo `scripts/` Pointer

`scripts/` is gitignored rather than committed because a symlink blob cannot hold `$AGENT_INFRA_PATH` and a committed absolute path breaks on other machines (issue `#9475`). Materialise and verify it per machine:

```bash
uv run python tools/link_agent_infra_scripts.py              # create/repair scripts/ -> $AGENT_INFRA_PATH/scripts
uv run python tools/link_agent_infra_scripts.py --check      # exit 0 = resolves, 1 = missing/dangling/wrong target, 2 = no checkout
uv run python tools/link_agent_infra_scripts.py --pin-check  # exit 0 = matches pin or no pin, 1 = drift, 2 = cannot verify
```

`--check` checks whether the symlink resolves (and prints a `!` note if the checkout lags the recorded pin at `$HARNESS_PIN` or `${CELL_HOME:-$HOME}/.pi/agent/state/HARNESS-PIN`). `--pin-check` turns that drift into a pass/fail verdict. Run them on separate lines; combining `--check --pin-check` exits `2`.

## Checking the Executed Farm (`~/.pi/agent/scripts`)

Neither command above grades `~/.pi/agent/scripts`, which is the copied directory the fleet executes at runtime (updated only by `agent-infra`'s installer).

- Run `scripts/check-farm-drift.sh` from an `agent-infra` checkout to grade `$CELL_HOME/.pi/agent/scripts` directly.
- Re-deploy only from a checkout **at the recorded pin**; advancing the pin alone leaves the copied farm stale.
- Watch for misleading green signals:
  - `pi-bootstrap/setup.sh` exits non-zero only on checker exit `1`; exit `2` (cannot verify), exit `3` (unfixable by deploy), or a missing checker still end with `Done!`.
  - `cell-install.sh` compares copied files against its resolved checkout, not against the pin.
  - Passing a `--dest` rooted at `$HOME` on a `CELL_HOME`-rooted box grades the wrong copy.
  - `harness-apply-pass.sh` (`PREDICATE 4`) is itself a copied file; an old copy skips the check silently, and `harness-apply.log` records `action=farm-drift` only on drift (absence proves nothing).
  - If a Pi session refuses the script as `script-indirection` (`agent-infra#3173`), treat that as unverified rather than clean.
- Do not mirror farm-drift logic inside `tortoise` — `agent-infra` is its single owner.
