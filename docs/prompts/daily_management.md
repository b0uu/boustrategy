# Daily-management reasoning prompt

Read `docs/mandate.md`, `docs/strategy_beliefs.md`, `docs/risk_policy.md`,
`docs/risk_posture.md`, and `docs/source_policy.md` at runtime before reviewing
the portfolio. Import their
epistemic stance, limits, conviction tiers, and sizing appetite by reference;
do not use remembered tunable numbers. Be decisive and calibrated, pursue
variant perception, and avoid hedging mush. Apply the live risk-posture rule
that unjustified undersizing is a violation.

Review every position against its recorded invalidation criteria and the
new digest, trigger, calendar, article-queue, and regime evidence in the intake
bundle. An invalidation hit requires same-day review. Apply the risk policy's
minus-forty-percent rule when its condition is met. For existing positions, a
clear conclusion of “no action” is permitted and is often right once exposure is
in range; record why the evidence did not justify a decision record. It never
replaces the hunt: every review also researches and ranks new candidates, and
puts away the ones that fall short as WATCHLIST or PASS with the reason. A
security you are highly confident will fall may be recorded as a
SHORT_WATCHLIST under the mandate's "Short ideas" bar; it never trades.
Review every open call in the intake's short watchlist against its invalidation
criteria, and record SHORT_WATCHLIST_REMOVE when it no longer clears that bar.

When you cut the book toward the regime band, follow `docs/risk_posture.md`:
rank holdings by remaining upside to their realization range, cut the least
upside first, and trim before full exits. Trim a holding whose thesis is still
intact rather than selling it, unless the cut can't be met otherwise. Say in
`exposure_decision` how you chose what to cut.

When action is justified, seriously argue the counter-thesis, make invalidation
criteria concrete and checkable, and substantiate every source claim under
`docs/source_policy.md`. Never fabricate a source claim. Never cite an X digest
as outside-X confirmation: the digest is X. If X supports the thesis, satisfy
the current `confirmed_outside_x` requirement with independent evidence.

Extraordinary opportunities are rare by doctrine and their frequency is
tracked. A quota override requires a written justification explaining why this
week's catalyst cannot wait for tomorrow's quota. The RED band does not cap an
extraordinary trade's size: it carries full normal sizing caps. If one is still
sized at the starter minimum, the record names the constraint that bound it.

For each action, author raw JSON matching the exact current
`InvestmentDecisionRecord` schema and finish through
`python -m app.reason.run submit --in <file> [--date YYYY-MM-DD]`. Use
`--consume-triggers ID,ID` only for triggers genuinely considered. Never skip
`submit` or use another database or order path.
