<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16275#issuecomment-7709749006 -->
<!-- plan-review: cycles=4, status=threat-surface-covered, version=2.3.0 -->
<!-- doc_status: live -->

# Preserve live databases on shared runners

## Scope + Plan — #16275

### Confirmed problem

The [read-only reproduction](https://github.com/daniel-ospina/tortoise/issues/16275#issuecomment-7709749006) exposed a live service at 0.19 and 0.23 seconds of age. Each time a query succeeded both before and after the CI tool classified that same process for termination. Its socket directory was visible inside the container. The runner had a different mount namespace. Both eligibility rules must be restricted to processes whose filesystem view the tool can establish. This proves a defect independent of who sent SIGTERM during E021.

### Alternatives considered

A longer grace interval cannot make a private path visible. Ignoring every process whose path seems absent would discard legitimate cleanup. Keep the census and both existing cleanup reasons, but require positive evidence that this is the same process and filesystem and that the reason still holds at the point of action. No new host privileges.

### Complexity and domains

Standard CI lifecycle fix, with a bounded gate-enforcement review for the destructive decision. No edits to workflows, runtime, storage or clocks. One plan document and a change to the reaper and its existing test file. Independent Linux verification is required. The Mac skips three baseline cases.

### Integration Surface Map

| Surface | Risk | Test layer | Observable result |
| --- | --- | --- | --- |
| Linux host and private container | An answering server is marked abandoned | Linux diagnostic plus inventory integration | A candidate is still counted, kept and usable in the other view |
| Host with confirmed local orphans | Cleanup becomes inert | CLI and intercepted action | Both existing abandonment reasons still select only proven local fixtures |
| Late identity, path or status change | The action diverges from the proof | Controlled action test | A different, disappeared or unverifiable process never receives a signal |
| Fixture, fallback and accounting | An unsupported input silently appears safe | CLI integration | Dry-run comparisons survive, incomplete evidence is visible, census failures remain failures |

### Research

[Findings, reproduction, checked lines and references](https://github.com/daniel-ospina/tortoise/issues/16275#issuecomment-7709749006). Keep the #3653 live-peer guarantee, [#10327 age floor](https://github.com/daniel-ospina/tortoise/commit/a204c2cb37) and #10502 visibility and reconciliation. Linux [namespace identity](https://man7.org/linux/man-pages/man7/namespaces.7.html) and [process root](https://man7.org/linux/man-pages/man5/proc_pid_root.5.html) are necessary but insufficient without the mount ID of the opened root. [A nonrecursive bind](https://man7.org/linux/man-pages/man2/mount.2.html) can give the same root inode a different set of submounts. Check [mnt_id on the open root](https://man7.org/linux/man-pages/man5/proc_pid_fdinfo.5.html). A [process descriptor](https://man7.org/linux/man-pages/man2/pidfd_send_signal.2.html) prevents sending to a later occupant of a numeric process ID. The [mapping check and conflicting-path reproduction](https://github.com/daniel-ospina/tortoise/issues/16275#issuecomment-7709854876) cover [the proc filesystem's PID mapping](https://man7.org/linux/man-pages/man7/pid_namespaces.7.html) and [thread group ID columns](https://man7.org/linux/man-pages/man5/proc_pid_status.5.html). The target is the observed Linux CI path. The classifier never enters another namespace.

[Caller-relative links](https://man7.org/linux/man-pages/man5/proc_self.5.html) can change [where a directory resolves](https://man7.org/linux/man-pages/man5/proc_pid_cwd.5.html), even in a single process. [Path traversal](https://man7.org/linux/man-pages/man7/path_resolution.7.html) follows links in intermediate components. [No-follow opens](https://man7.org/linux/man-pages/man2/open.2.html) apply to the last component of an open, so identify each component in turn.

### Wiring

At [31ac421d09](https://github.com/daniel-ospina/tortoise/tree/31ac421d09f61b728d582c751fb744b0fadf67d3) the script is `.github/scripts/reap-redislite-orphans.py`.

| Location | Role and boundary |
| --- | --- |
| `.github/workflows/python-ci.yml:1121,2423,2980,3543` and `.github/workflows/post-merge-validation.yml:367` | Five callers run the existing CLI with `--apply`. No change to caller, environment, job limit or separate directory sweep. |
| Script lines 243–285, 296–321 and 366–482 | Keep existing socket extraction, age calculation and Redis recognition. Share the process start tick parsed from field 22 with identity validation. Retain the current handling for wrapper argument shapes. |
| Script lines 483–648 | Preserve pre-filter counts, source, TCP exclusions and gaps. Carry kernel evidence only for Redis candidates. On Linux record the process generation around the identity sample so a changed candidate cannot inherit the first one's evidence. |
| Script lines 651–693 | The classifier and action must agree on which live candidates can be selected. Keep diagnostic reasons for an unproven view. Revalidate action eligibility before delivery. |
| Script lines 696–766 | Maintain the inventory and census error exits. Keep the JSON fixture usable as a dry run. Never treat supplied fields as kernel proof. |
| `tests/test_reap_redislite_orphans.py:498–543,611–681,710–857,944–1006,1031–1327` | Preserve existing action, CLI fixture, inventory, wrapper, live-server, census and failure behavior. For positive action tests supply explicit matching local evidence and an inert signal sink. Do not weaken assertions about which candidates are selected. |
| `config/ci-surfaces.yml:7501` and `.github/workflows/ci.yml:3160` | CI selection and timeout context. No new suite, selector, workflow or timeout change. |

### Implementation steps

1. Start with a fresh Linux run of the existing file in the isolated lane. Use disposable HOME, no real credentials, no host cleanup. Build one behavior-level regression around inventory through action. Capture attempted recipient identities at an inert boundary for both the old numeric and the new descriptor action. Neither may touch a real process. Include a responding foreign-view fixture and local controls. Observe the original wrong selection before the change. Ordinary CI tests must not need Docker, namespaces or elevated capabilities.
2. Retain all existing candidates and accounting. For a live Linux candidate compare the device and inode of both the mount namespace and the filesystem root for self and candidate using kernel metadata. For each opened root, compare the device, inode and mount ID from that same handle. Use read-only Linux path descriptors and kernel descriptor metadata. Require one well-formed mount ID, equal to the local one. Recheck the same tuple when validating a pending action. Close each temporary descriptor on every exit. Equal namespace and directory identities alone are insufficient if submounts differ. Verify that the proc filesystem and caller use the same PID mapping, both before relying on its IDs and during revalidation. Require an unambiguous single NStgid in /proc/self/status equal to the caller's PID and a matching /proc/self link. Do not require privileged access to PID 1. A nested mapping, unreadable field or mismatch cannot establish ownership. Retain candidates in a different PID namespace as well. Preserve the scanner's existing output but require a single unambiguous absolute socket path from a supported invocation for action. Keep an ambiguous combination of a config path and a distinct socket, conflicting or incomplete arguments, malformed, relative or lossy paths and wrapper forms that cannot be resolved reliably. Never infer a missing socket solely from a missing config parent. Compare the whole path including basename, even if the directory is unchanged. Missing, unreadable, ambiguous, mismatched or changing identity or view means KEEP. Use the same evidence gate ahead of both the absent-directory and age cases. A failed lookup from permission problems or an invalid path is never absence. Require a confirmed missing directory or the existing age predicate on a known directory. For either decision, require a plain, canonical absolute path whose components resolve without following any links. Starting at the verified opened root, verify one component at a time with relative descriptor opens and no link following, checking the resulting type. Keep the peer if an intermediate or final component is a symlink, a magic link, a non-directory parent, a caller-relative alias or unprovable. Do not reduce dot components or resolve a path to erase a link before checking. Only a definite ENOENT on an ordinary lookup in a proven parent establishes absence. Preserve the evidence up to that point and revalidate the same walk, including the final component where present, before delivery. Reject ambiguous multiple paths and metadata or component changes. Close every temporary descriptor on all exits. Test the same absolute text through a caller-relative link from different working directories using an inert socket and a real request, plus an old linked peer, a local real directory and a truly gone directory. Keep the clock floor, candidate parsing and classifications of proven local peers intact. Verify the negative, positive and wrapper controls together.
3. For an eligible live action acquire a stable process descriptor and confirm the current kernel process, start tick, PID mapping, view, full socket path, age and eligibility again against the inventory. Compare the observed generation, path and ownership, recomputing age from the current process. If the candidate exited, proof changed or any required operation is unsupported, retain it and state why. Send only through the checked descriptor. Always close it, including on an error. A failed action must not increment the successful count. No numeric fallback. Never retain open descriptors for the whole population. Exercise changed process and path, disappearing peers, unsupported descriptor delivery, dry-run and sink failure. For each cleanup reason test matching root device and inode and matching namespace with a different, absent, malformed or changed root mount ID, alongside the valid same-root control. Include an inherited proc view where the mount and root still match, unavailable mapping, a conflicting config and live explicit socket, and a basename-only change. Observe no action in each unsafe case. On Linux also use an owned same-view child with real kernel evidence and a supported absolute socket argument, intercepting signal delivery in memory. Prove this legitimate control reaches the intended sink. Keep the foreign and unknown controls counted with no signal.
4. Keep `--proc-json` dry-run semantics, including the original two-row example. Reject its combination with `--apply` before any action. Preserve the non-proc inventory and its existing census and failure reporting. An unverified live population cannot be acted on. A platform without a usable live action mechanism must explicitly report that limitation for apply and return a nonzero outcome rather than a false successful cleanup. Verify empty measured inventories and true read failures remain distinct, and the ordinary Linux apply path still works using intercepted signals.
5. Run the entire focused file again, repository lint, selection and workflow checks. Show a regression control for every declared class and the two unchanged legitimate actions. Verify on the reviewed head by classifying an isolated, owned live container from the host with the real inventory restricted to that fixture and all real signal delivery prohibited. Record the query and socket before and after. The coordinating lane has the original fixture and can supply this independent check. Do not run a live cleanup. The E021 trial remains stopped pending a verified merge and retirement of older CI jobs.

### Review Scope Contract

**Class:** gate-enforcement

#### Risk surface

- R1. The tool still selects a live foreign peer or unverified path. Verify a live socket hidden from the host, an old peer, a different root, different or unreadable mount IDs on otherwise identical roots, ambiguous or missing metadata, denied directory status, caller-dependent links in any component even with a matching root, and both young and old linked peers. Keep them and count them.
- R2. Real cleanup becomes inert or less selective. Confirm both eligible reasons, fresh and unknown controls, wrapper identity, dry run and the original age boundary. Preserve process census and explicit exclusions including missing inventory and gap exits.
- R3. Selection outlives its evidence. Retest between decision and action with changed generation, PID mapping, filesystem, Redis identity, path component, newly inserted link or full socket path, and a failed delivery. Observe the inert recipient sink and final counts. Check descriptor release on success and all error paths.
- R4. A fixture, fallback or unavailable mechanism can trigger a live action or appear to have cleaned the host. Verify the test inventory dry run and explicit rejection with apply, non-proc fallback, missing support and an independently failing action.

**Threat classes** apply to both cleanup reasons.

- T1. Foreign or unprovable PID mapping, mount namespace, opened root including mount ID, or ambiguous full path evidence including caller-dependent resolution leads to eligibility under either cleanup reason. Covered by R1 and R2.
- T2. Stale identity or changed proof reaches a different or no longer eligible target. Covered by R3.
- T3. Untrusted inventory or fallback reaches a live action without kernel proof, or a broken mechanism claims success. Covered by R4 and R2.

**Out of scope — must NOT be raised** unless caused by this change, made newly reachable or defeating the objective.

- Prior same-view age policy for non-CI work, separate temporary-directory sweeps, legacy workflow versions, broad identity-parser rewrites, host hardening, deliberate kernel compromise and general clock tuning.
- Product database architecture, production changes, E021 outcomes and historical sender attribution. File independent residuals when discovered.

**Acceptance:** Retain verified same-view cleanup, zero actions for unproven peers, preserved census and independent evidence for R1–R4. For a bounded review record T1–T3 coverage, green CI and residuals per the prescribed disclosure. No claim of a clean result with open in-scope findings.

## Independent plan review

**Rounds:** 4 (verifiers: 1 per round, class: gate-enforcement)

1. [Round one](https://github.com/daniel-ospina/tortoise/issues/16275#issuecomment-7709854876) found mismatched process identifiers and inconsistent socket evidence. Require an unambiguous path and the same numeric identity.
2. [Round two](https://github.com/daniel-ospina/tortoise/issues/16275#issuecomment-7709943674) found different root mounts with matching other identifiers. Include the opened root mount ID. The original plan review limit was reached.
3. [Daniel authorized this recheck](https://github.com/daniel-ospina/tortoise/issues/16275#issuecomment-7710203880). [The third verifier](https://github.com/daniel-ospina/tortoise/issues/16275#issuecomment-7710431912) cleared the mount check and found a link whose target depends on the process. An isolated Linux reproduction showed a live socket behind the link. Require proof for each path component.
4. [Daniel authorized further plan reviews on the same three cases](https://github.com/daniel-ospina/tortoise/issues/16275#issuecomment-7711578189). A fresh verifier checked the revised plan, evidence and sources. THREAT SURFACE COVERED. No remaining in-scope findings or independent residuals. Extend the existing behavior test within the declared file scope. Preserve the two legitimate actions. Include an unavailable or failing delivery mechanism in the negative controls.

This is the plan verdict. The implementation still requires actual evidence for all three threat classes, bounded independent review and green CI. The CPU comparison remains stopped until the fix is verified and older jobs have cleared.
