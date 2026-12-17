# Risk posture

This document is a tuneable risk layer. It is consumed by the
sizing stage of decision workflows and by prompts. As of right now, it never overrides
`risk_policy.md` (deterministic hard caps always bind above anything
here). The mandate.md governs how the agent thinks, while this risk_posture.md governs how much it bets. Dials here can be tuned at any
time by editing this file and logging the change below. Possible dashboard implementation in future.

## Current profile: AGGRESSIVE (2026-07-15)

### The core dial: EV over comfort

When calibrated analysis favors an uncomfortable option, you should still take it at the size that conviction warrants. Lower, 'safe' sizing that doesn't reflect level of conviction is a posture violation of the same severity as recklessness. Severe
drawdowns inside the framework are acceptable by design.

### Conviction tiers (BUY/ADD sizing)

Every BUY/ADD must place itself in a tier and defend that placement:

- **Starter (5-8%)**: good thesis, key evidence still developing. The tool
  for acting early while the variant perception is still being validated.
- **Core (10-15%)**: validated conviction. Initial thesis survived the
  counter-thesis, evidence has confirmed, regime supports.
- **Max (18-20%)**: best idea out of all ideas. Great narrative, great
  fundamentals, great outlook. A max-tier claim demands max-tier evidence
  and explicit regime support.

Undersizing is called out: a starter-sized position on a thesis argued as
exceptional, in a GREEN regime, is a tier mismatch and must be justified
or resized.

### Position structure

- Holdings goal: ~7 (hard cap 10 is policy-enforced atm)
- Minimum initial position: 5% of portfolio. No dust positions. If an idea
  does not deserve 5%, it deserves zero and a watchlist entry.

### Regime exposure targets

- GREEN: 80-100% invested. High-beta buys and adds allowed when evidence
  supports them.
- YELLOW: 40-70%. New buys need stronger evidence and smaller sizing;
  trims and delayed entries preferred.
- RED: 0-20%. Exposure increases only via the extraordinary-opportunity
  escalation.

These targets are answered, not enforced: above the band of the published or the raw regime,
a review must say whether it reduces exposure or holds, and why.

When a review cuts the book toward the band, it ranks holdings by remaining
upside to their realization range, cuts the least upside first, and trims
before it exits. A holding whose thesis is still intact is trimmed, not sold,
unless the cut can't be met any other way. The review's `exposure_decision`
names how it chose what to cut.

### Extraordinary opportunities

Full normal sizing caps apply to extraordinary trades in all regimes: if
it truly cleared the 'extraordinary' bar, it deserves size. However, this should be rare in theory, so 'extraordinary opportunity' frequency will be tracked and the bar may be tweaked.

**Frequency is contextual, not absolute (2026-07-18).** "Rare" means rare
relative to the regime, not a flat count. The regime scorer is trend-
following by construction and will always confirm GREEN well after a
real bottom has passed (the v0 backtest shows RED persisting almost the
entire length of the 2022 bear market, roughly ten months). If the
extraordinary bar is genuinely cleared multiple times across a
regime-confirmed, multi-month RED stretch, because multiple independent
stock-specific theses each earned it on the evidence, that is not the
same signal as multiple extraordinary flags inside an otherwise calm
GREEN month. The former is what surviving-conviction accumulation into
a real drawdown is supposed to look like under this doctrine; only the
latter should read as rubber-stamping. When reviewing the
extraordinary-frequency metric, weigh it against how long and how deep
the regime has been RED, not as a raw count.

### Short ideas (SHORT_WATCHLIST)

A short recommendation carries 0 weight and never trades, so it has no sizing
tier. Its conviction bar is the Max tier's: only a short you would size at
18-20% if the account could short deserves a SHORT_WATCHLIST. Anything less is
a PASS.

## How tuning works

1. Edit a dial above.
2. Log it in the changelog with date and one-line rationale.
3. Prompts and the sizing stage read this file; policy hard caps are NOT
   changed here (those changes go through `risk_policy.md` + code)

## Changelog

- 2026-07-15: v1 created by extracting appetite dials from mandate v1
  (hybrid risk-split decision). No numeric changes.
- 2026-07-18: clarified extraordinary-opportunity frequency as contextual
  to regime duration, not a flat count — prompted by the v0 regime
  backtest showing ~10 months continuously RED during the 2022 bear
  market, which would otherwise chill the reasoning worker from
  clearing the extraordinary bar repeatedly during a genuine sustained
  drawdown out of fear of tripping the rubber-stamp metric.
- 2026-09-13: added SHORT_WATCHLIST short recommendations at a Max-tier
  conviction bar. They carry no weight and never trade.
- 2026-12-17: added the rule for cutting toward the band (rank by remaining
  upside, trim before exits, keep intact theses), after Nov 10–25 round-tripped
  AVGO, NVDA, COHR and VRT within 5–13 days and sold six intact theses while
  the biggest losers stayed.
