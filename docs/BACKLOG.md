# Backlog

Open ideas, unbuilt features and open questions. Items that change a maintainer-owned strategy doc are drafts for the maintainer to approve, never edits an agent makes on its own.

## High

### Safe single auto-retry for `runner_failed`
- Status (2026-12-17): being planned together with "Retry live preparation inside the review window" as plan 059, "lost-slot recovery".
- The Nov 20 pre-close review failed during a Codex 503 outage. Occurrences need an explicit retry (`explicit_retry_required_or_run_complete`), so the review was lost.
- Proposal: one automatic retry when the attempt failed with `runner_failed`, produced no decision records, and the grace window is still open.
- Files: `app/reason/scheduler.py`, `app/storage/schedules.py`, `tests/reason/test_scheduler.py`.

### Authoring contract repeats the old range guidance
- `_AUTHORING_CONTRACT` in `app/reason/worker.py` restates the thesis chain's range step in its own words. It doesn't yet carry the 2026-12-17 rules: `range_basis` valuing the thesis figure at today's multiple with re-rating argued separately, the cut-toward-the-band ordering, or the uncapped extraordinary sizing. The prompt embeds those docs whole (`app/reason/runtime_prepare.py`), but the contract is the more direct instruction and now says less than they do.
- Proposal: align the contract's range paragraph with `docs/prompts/thesis_chain.md`, or point it there instead of restating it.
- Files: `app/reason/worker.py`.

## Medium

### Retry live preparation inside the review window
- Status (2026-12-17): part of plan 059, "lost-slot recovery", with the `runner_failed` retry above.
- On Dec 2 the pre-close prepare job ran once at 14:45 and failed at market preparation: `digester runs aren't complete: 2026-12-02-midday:exported, 2026-12-02-afternoon:exported`. Those two runs had stopped at the X budget guard (4,947 of the old 5,000 reads used) and were left at `exported`. d1974c7 at 14:55 marked them `failed`, and by 15:29 the digest counted as complete. Nothing re-ran preparation, so the review was skipped at 15:30 (`grace_expired`, waited on `intake`).
- d1974c7 fixes the budget-guard cause. The gap is that preparation for a slot runs only once: if the cause clears before the window closes, the review is still lost.
- Proposal: retry `ops/run-live-prepare.ps1` when a slot has no PREPARED run and its window is still open. For example, add a second trigger before the due time, or let the scheduler tick start preparation itself when the digest is complete but no intake exists.
- Files: `ops/run-live-prepare.ps1` and its scheduled tasks, `app/reason/scheduler.py`.

### Track the extraordinary-opportunity bar
- In one week of RED there have been two exception buys: NVDA on Nov 18 and DELL on Nov 25. DELL's justification ("record results, still cheap the next day") would fit most strong earnings beats.
- Leave the bar as is. Revisit once the RED stretch ends, per the tracking clause in `docs/risk_policy.md`.
- Status (2026-12-17): the offline threshold eval concluded (`docs/research/extraordinary_threshold_eval_findings.md`, see its addendum). It supports no numeric threshold and no change to the bar, so the threshold is unchanged and the live tracking clause does the monitoring. The harness now lives in the separate `boustrategy-evals` repo.

### Overall intake size budget (deferred)
- Status (2026-12-17): deferred by the maintainer.
- The intake can still grow without limit through a heavy digest day or many due holdings with X headlines. There's about 155 KB of room after e8de3f8.
- Proposal: a per-section byte budget with a stated truncation note, so an oversized intake degrades instead of skipping the review.
- Files: `app/reason/intake.py`, `app/reason/runtime_prepare.py`, `app/reason/codex_runner.py` (`MAX_PROMPT_BYTES`).

### Expire or drop the X article queue
- Decided 2026-12-17: stop enqueuing articles and drop the digest's "Article queue" section. In progress.
- Nothing resolves `x_article_queue`, which has 670 entries pending since 2026-07-20. The article reader it was built for never existed. The digest file still prints the whole queue in its "Article queue" section.
- Files: `app/x/` (digester and queue), `app/reason/intake.py`.

### Unattended reboots leave the agent offline
- Nov 11, 12 and 16 skips came from the agent being offline, including after an update restart.
- Decided 2026-12-17: set `NoAutoRebootWithLoggedOnUsers` and switch Windows Update to download-and-notify, then patch by hand. Auto-logon was rejected.
- Files: ops and Windows config only.

### "Updates" popup or tab for changes that affect reasoning (deferred)
- Status (2026-12-17): deferred by the maintainer.
- Requested by the maintainer on 2026-12-02. Changes that can shift how the agent reasons have no visible record next to the decisions they affect. Examples: roster accounts added, parked or re-tagged (such as `no-replies-to-others`), a new agent model or reasoning effort, prompt or policy logic changes, a new or dropped source.
- Proposal: an "Updates" tab or popup on the dashboard listing each such change with its date and a one-line summary, so a shift in decisions can be read against what changed.
- Open questions: which changes are logged automatically (for example `x_account_events` and note provenance already record some) and which are written by hand; and whether it appears on the public dashboard or only the operator view.
- Files: `app/public/`, `app/dashboard/`, `app/x/accounts.py` (account events), and possibly a new changes table.

### X API credit low-balance warning
- The Nov 19 digest failed when X credits ran out, and nothing warned beforehand.
- Proposal: a warning when the balance drops below a threshold.
- Files: `app/x/` client, ops notifications.

## Low

### Proposal amendments in `docs/proposals/`
- Five amendments to `docs/proposals/2026-11-05-drawdown-diagnosis-climate-markets.md` were offered earlier in the thread and not acted on. The file is untracked and maintainer-owned.

### Intake: crisis-off and stale triggers
- An earlier offer, not acted on: the intake should show when crisis mode turns off, and drop or flag stale pending triggers.
- Files: `app/reason/intake.py`, trigger storage.

### Regime redesign (deferred)
- On hold since 2026-11-05: the SMH backtest findings and proxy options A–D. The current scorer follows trends and lags (two-session confirmation), and it drove much of the Nov 10–25 turnover (see Done).
- Context: SPY needs to get back above its 200-day average (about $733) and hold for two sessions to leave RED, and QQQ is near the 20% drawdown that makes the drawdown component −4.
- Files: `app/regime/rules.py`, `docs/risk_posture.md` (draft only).

## Done

- **Challenger/swap gate at the holdings cap**: handled by plan 049b. `app/reason/worker.py` now runs the challenger flow when the book is full, and a swap must sell the holding outright.
- **Cutting toward the band** (Nov 10–25 turnover): `docs/risk_posture.md` and `docs/prompts/daily_management.md` now rank holdings by remaining upside, trim before exits, keep intact theses unless the cut can't be met otherwise, and name the choice in `exposure_decision` (2026-12-17).
- **Range basis splits EPS from re-rating** (DELL): `docs/prompts/thesis_chain.md` and `docs/decision_record.md` now require the thesis figure at today's multiple and a separate argument for any multiple expansion (2026-12-17).
- **An exception buy held to the minimum size by the band says so** (DELL): both prompts now say the RED band doesn't cap an extraordinary trade's size, and a starter-minimum extraordinary trade names the binding constraint (2026-12-17).
- **Outage notice coverage**: dropped as moot. The notice expired around Nov 20–21.
