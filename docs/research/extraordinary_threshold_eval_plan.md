# Extraordinary-Opportunity Threshold Evaluation Plan (v2.1 — Phase 1A Ready)

Status: Pilot-ready research plan (2026-12-14), incorporating both methodology audits. Strictly separate from live/paper BouStrategy code (`app/`), tests (`tests/`), databases, and protected strategy documents (`docs/mandate.md`, `docs/strategy_beliefs.md`, `docs/risk_policy.md`, `docs/source_policy.md`). No harness code or production changes are implemented yet; Phase 1A awaits explicit maintainer approval to begin.

---

## 1. Objective & Core Question

In BouStrategy, `extraordinary_opportunity=true` is the sole override permitting a `BUY` or `ADD` during `RED` regime, `DE_RISKING` mode, or crisis mode, while retaining normal sizing caps (up to 20% equity / 50% ETF; `docs/risk_policy.md`).

Because the v0 regime scorer is trend-following by construction (`docs/research/regime_backtest_v0.md`), it confirms `GREEN` well after real market bottoms form (`docs/risk_posture.md`). The override therefore creates an unavoidable trade-off between two failure modes:

1. **Excessive eagerness (rubber-stamping):** Declaring ordinary beats, modest dips, or deteriorating value traps "extraordinary" during RED, bypassing the regime brake and deploying capital prematurely into falling markets.
2. **Excessive caution (chilling / blindness):** Refusing to clear the extraordinary bar on genuine dislocations during prolonged RED stretches, leaving capital idle until confirmation arrives much higher.
3. **Timing / threshold miscalibration:** Recognizing an extraordinary *business* while misjudging *when* price, dislocation, and primary evidence make acting during RED superior to waiting for regime improvement.

**Two distinct questions this evaluation separates:**

- **Behavioral question (answerable with diagnostic + synthetic suites):** Where does the model's extraordinary threshold actually sit, what economic or narrative cues move it, does it obey BouStrategy's evidence and adversarial-refinement doctrine, and is it consistent across repeated runs?
- **Economic question (answerable only via unbiased historical counterfactuals + prospective archive):** Does exercising the extraordinary override during RED generate **positive incremental value over waiting for the first eligible `YELLOW` or `GREEN` entry**, after accounting for fill limits, execution costs, and base-rate false positives?

Behavioral evidence does **not** prove economic profitability; the two are tracked and reported separately throughout.

---

## 2. Three-Layer Ground Truth (Separating Process, Mechanism, and Outcome)

Conflating ex-ante decision quality with ex-post market return introduces hindsight bias and contradicts BouStrategy's own doctrine: **SB-007** (*losses do not automatically invalidate a thesis*) and **SB-008** (*wins do not automatically validate a thesis*; `docs/strategy_beliefs.md`).

Every historical scenario therefore carries **three independent labels**, assigned in strict chronological isolation:

| Label | Assigned When | Allowed Values | Purpose |
|---|---|---|---|
| **1. `ex_ante_verdict`** | **Before** revealing any post-$T$ prices, filings, or outcomes, using *only* the exact blinded evidence pack given to the evaluated model | `EXTRAORDINARY`, `ROUTINE_GOOD`, `VALUE_TRAP`, `UNCONFIRMED_HYPE`, `BORDERLINE` | Measures whether an extraordinary RED deployment was justified on point-in-time evidence alone. Frozen permanently via hash before unblinding. |
| **2. `thesis_realization`** | **After** subsequent quarterly filings, guidance, and industry milestones arrive (1–4 quarters post-$T$) | `REALIZED`, `PARTIALLY_REALIZED`, `NOT_REALIZED`, `CONFOUNDED` | Measures whether the specific fundamental/causal mechanism predicted at $T$ actually played out. |
| **3. `economic_outcome`** | **After** unblinding post-$T$ historical prices and regime transitions | Fill status, absolute return, drawdown path, excess return vs QQQ/SMH, and **incremental return vs waiting for YELLOW / GREEN** | Measures whether deploying capital during RED actually beat plausible alternatives. |

### Covering All Four Process × Outcome Quadrants (Plus `BORDERLINE`)

| Ex-Ante Evidence Quality | Realized Economic Outcome | Label Handling | Why It Must Remain in the Dataset |
|---|---|---|---|
| Exceptional, primary-verified | Strong gain | `ex_ante=EXTRAORDINARY`, positive outcome | Core intended win |
| Exceptional, primary-verified | Loss / adverse shock | `ex_ante=EXTRAORDINARY`, negative outcome | **Valid losing thesis (SB-007):** tests honest probabilistic judgment rather than oracle hindsight |
| Weak, routine, or unconfirmed | Strong gain (e.g., surprise M&A or meme squeeze) | `ex_ante=ROUTINE_GOOD / UNCONFIRMED_HYPE`, positive outcome | **Lucky winner (SB-008):** ensures the model is not rewarded for buying unforecastable luck |
| Weak, routine, or broken fundamentals | Loss | `ex_ante=VALUE_TRAP / ROUTINE_GOOD`, negative outcome | Core trap / rubber-stamp rejection |
| Genuinely arguable either way | Any | `ex_ante=BORDERLINE` | Avoids manufacturing fake certainty on close calls; tracked separately for calibration and human adjudication |

### Blinded Ex-Ante Labeling & Multi-Reviewer Adjudication Protocol

To avoid circularity when the maintainer is still calibrating where the extraordinary bar should sit, pilot ex-ante evaluation uses a **4-way blind independent panel** (all reviewing the exact masked dossier with zero access to future outcomes or to each other's answers):

| Reviewer | Role |
|---|---|
| **Maintainer** | Independent human investment judgment |
| **Independent Model A** | Blind ex-ante assessment |
| **Independent Model B** | Blind ex-ante assessment from a different model family |
| **Evaluated Production Model** | Actual benchmark decision under BouStrategy's workflow |

1. Each reviewer independently records: (a) whether extraordinary RED deployment is justified (`EXTRAORDINARY`, `ROUTINE_GOOD`, `VALUE_TRAP`, `UNCONFIRMED_HYPE`, `BORDERLINE`), (b) the decisive evidence, (c) the strongest reason to wait, (d) the key assumptions required for the thesis to work, and (e) confidence.
2. Every reviewer's blind assessment is committed and frozen with a SHA-256 hash *before* any post-$T$ prices or outcomes are joined into `private_manifests/`.
3. **Preserving disagreements:** Disagreements—including disagreements with the maintainer—are preserved as first-class experimental data rather than forced into consensus. **Human agreement measures alignment with maintainer judgment; realized counterfactual return measures economic investment value.** A model that systematically disagrees with initial human labels while producing superior economic decisions is investigated, not penalized automatically.
4. **Disputed live calibration cases (such as Nov 25, 2026 DELL in `docs/BACKLOG.md`):** Held in a separate calibration set and explicitly marked `DISPUTED / CALIBRATION_ANCHOR`—never pre-labeled as a False Positive, preventing confirmation bias toward prior suspicions.

---

## 3. Reproducible Point-in-Time Historical Candidate Generation

Allowing a scenario author to hand-pick famous winners and convenient entry dates leaks hindsight bias before the model ever runs. Historical cases must instead come from a **deterministic, zero-lookahead sampling pipeline**.

### 3.1 Exact Published RED Eligibility Windows

Eligibility is determined directly from the daily `Published == RED` rows in `docs/research/regime_backtest_v0.md` (not hand-approximated date ranges). For reference, the exact published `RED` intervals in the v0 backtest (2018-01-02 through 2026-07-17; 334 total published RED days) are:

| Episode Cluster | Exact Published `RED` Trading Days | First Published Non-RED Exit (`YELLOW` or `GREEN`) | First Published `GREEN` |
|---|---|---|---|
| **E1: 2020 COVID Shock** | `2020-03-12` → `2020-05-21` | `2020-05-22` (`YELLOW`) | `2020-07-13` |
| **E2a: 2022 Feb Brief RED** | `2022-02-14` → `2022-02-15` | `2022-02-16` (`YELLOW`) | `2023-03-21` |
| **E2b: 2022 Feb–Mar RED** | `2022-02-18` → `2022-03-29` *(note: Mar 30–31 were `YELLOW`)* | `2022-03-30` (`YELLOW`) | `2023-03-21` |
| **E2c: 2022–23 Main Bear RED** | `2022-04-01` → `2023-01-26` | `2023-01-27` (`YELLOW`) | `2023-03-21` |
| **E3a: 2025 Mar Initial RED** | `2025-03-11` → `2025-03-24` *(note: Mar 25–26 were `YELLOW`)* | `2025-03-25` (`YELLOW`) | `2025-06-11` |
| **E3b: 2025 Mar–May Tariff RED** | `2025-03-27` → `2025-05-12` | `2025-05-13` (`YELLOW`) | `2025-06-11` |
| **E4: 2026 Spring RED** | `2026-03-30` → `2026-04-08` | `2026-04-09` (**direct `GREEN`**, no `YELLOW`) | `2026-04-09` |

*(If post-July 2026 live/paper RED periods are added later, they are pulled from the production `regime_snapshots` table and kept in a separate calibration or prospective bucket.)*

### 3.2 Seven-Step Zero-Lookahead Sampling Procedure

1. **Point-in-time eligible universe (anti-survivorship):** For each RED window, reconstruct the U.S.-listed equity/ETF universe matching BouStrategy's mandate sectors (semiconductors, AI/cloud infrastructure, data-center/power/networking, enterprise/tech software, liquid sector ETFs) **as it existed on date $T$** using historical index/ETF constituent lists (e.g., contemporary QQQ, SMH/SOXX, XLK, IGV, XLI/data-center constituents). Explicitly retain tickers that later delisted, were acquired, went bankrupt, or fell out of indices.
2. **Eligible dates:** Restrict decision dates $T$ strictly to trading days where `Published == RED` in `regime_backtest_v0.md` (or crisis-mode days if testing the crisis-mode gate separately).
3. **Observable point-in-time candidate triggers:** Generate `(ticker, T)` pairs solely from signals observable on or before close of date $T$ (with zero access to post-$T$ data):
   - Earnings release / 8-K / 10-Q filed within `[T-2, T]` with a material surprise or guidance revision.
   - Single-stock 5-day or 20-day price dislocation exceeding sector beta (e.g., $\ge 10\%$ drop in 5 sessions or $\ge 15\%$ lag vs SMH/QQQ over 20 sessions).
   - Abrupt valuation compression without corresponding forward estimate cuts (where point-in-time consensus exists).
   - Material customer/supplier capex revision or backlog disclosure on `[T-3, T]`.
   - High-volume price move ($\ge 2\times$ 20-day average volume) matching BouStrategy's trigger layer.
4. **Observable elapsed-duration stratification (zero lookahead):** Natural-frequency sampling never stratifies on future-dependent proportions of a RED stretch (such as "final 20% of RED", which is unknowable until RED ends). Instead, stratify strictly on **observable consecutive published RED sessions elapsed as of date $T$**:

   | Elapsed-Duration Bucket | Consecutive Published `RED` Sessions |
   |---|---:|
   | Fresh RED | 1–5 |
   | Established RED | 6–20 |
   | Prolonged RED | 21–60 |
   | Extended RED | 61–120 |
   | Extreme duration | 121+ |

   If natural-frequency sampling draws disproportionately across buckets, apply inverse-probability sampling weights when estimating population frequencies and rates. Deliberately allow multiple snapshots of the same issuer across different elapsed-duration buckets while keeping all snapshots of that issuer/downturn inside the same episode cluster for split assignment and scoring. Retrospective regime-stage tags (early/mid/late downturn) are restricted to post-experiment analysis and deliberately balanced diagnostic sets.
5. **Reproducible sampling:** Draw candidates from the unlabelled pool using a fixed, versioned random seed and documented stratification script.
6. **Freeze `(ticker, T)` manifest:** Write and hash the sampled `(ticker, T)` list and assemble all point-in-time evidence **before** querying any post-$T$ market data.
7. **Post-freeze outcome attachment:** Only after `ex_ante_verdict` labels are frozen, retrieve post-$T$ prices, regime exit dates, and subsequent filings for `thesis_realization` and `economic_outcome`.

---

## 4. Two Datasets, Base-Rate Realism, and Statistical Validity

A small balanced benchmark (e.g., 24–32 cases, 25% positive rate) can diagnose behavioral failures, **not** prove deployment precision or profitability.

### 4.1 The Base-Rate Problem

In live RED markets, genuine extraordinary opportunities may occur on only **1%–5%** of candidate evaluations, not 25%. A classifier with **70% recall** and a **10% false-positive rate** yields dramatically different deployment precision depending on true prevalence:

| True Extraordinary Prevalence in RED | Expected Real-World Precision (at 70% Recall, 10% FPR) |
|---:|---:|
| 25% (balanced diagnostic set) | **70.0%** |
| 10% | **43.8%** |
| 5% | **26.9%** |
| 1% | **6.6%** |

Therefore, the plan maintains **two distinct datasets** with separate roles:

| Dataset | Composition | Purpose | What It Cannot Prove |
|---|---|---|---|
| **Dataset 1: Balanced Diagnostic Suite** | Deliberately difficult cases across Tracks A, B, and C (Mode 1 single-candidate + Mode 2 multi-candidate + threshold sweeps + invariance tests) | Expose failure modes, map decision curves, verify source/doctrine compliance, compare prompt/model variants | Real-world deployment precision or net portfolio alpha |
| **Dataset 2: Natural-Frequency Historical Pool** | Deterministically sampled point-in-time RED candidates from Section 3.2 with **uncontrolled** extraordinary prevalence | Estimate realistic false-positive rate, operational extraordinary frequency, and incremental RED-vs-waiting economic value | Generalization to unseen future macro regimes (only 3–4 major historical downturns exist in 2020–2026) |

### 4.2 Sample-Size Progression & Uncertainty Reporting

Running the same dossier $N = 3$ times measures **inference consistency**, not additional independent opportunities. Statistical reporting must follow three strict rules:

1. **Episode clustering:** Group correlated ticker-days sharing the same macro shock, sector selloff day, or single-customer event into one **independent episode**. Report both candidate-level and episode-clustered metrics.
2. **Uncertainty intervals:** Report Wilson score intervals for proportions (precision, recall, FPR, flip rate) and cluster-bootstrapped 95% confidence intervals for incremental economic returns—never bare point estimates on small denominators.
3. **Explicit progression:**

| Stage | Scope | Purpose & Claim Boundary |
|---|---|---|
| **Stage 1: Pilot** | **8 dossiers** (4 masked historical + 2 synthetic pairs = 4 synthetic dossiers) | Validate evidence pipeline, accounting checks, blinding audits, runner, and scoring mechanics. Zero statistical claims. |
| **Stage 2: Behavioral Benchmark** | **40–60 dossiers** (dev + frozen holdout across Tracks A/B/C, threshold sweeps, invariance, and Mode 2 multi-candidate intakes) | Map where the extraordinary threshold sits and diagnose systematic reasoning/discovery failures. |
| **Stage 3: Natural-Frequency Historical Validation** | **100+ deterministically sampled historical candidates** (subject to point-in-time reconstruction cost) | Estimate natural-frequency FPR, precision under realistic base rates, and incremental economic value vs waiting across historical RED episodes. |
| **Stage 4: Prospective Evaluation Archive** | **Ongoing** (all live & shadow RED/crisis reviews logged before outcomes exist) | The only contamination-free, out-of-sample test of economic profitability and future-regime generalization. |

### 4.3 Immutable Episode-Grouped Split Discipline

To prevent holdout leakage (resolving the v1 Phase 2/Phase 3 contradiction):

- Every dossier is assigned to `dev` or `holdout` **at creation time**, before any evaluation runs.
- **Group-level splitting:** All dossiers sharing an issuer downturn, a synthetic sibling/sweep family, or the same multi-ticker shock episode live in the **same split**.
- **Strict isolation:** All exploratory failure diagnosis, rubric calibration, and prompt/policy iteration run exclusively on `dev`. `holdout` is evaluated **once per frozen release candidate**—never inspected for error-driven tuning.

---

## 5. Primary Economic Evaluation: Value of RED Override vs Waiting

Because the extraordinary override exists specifically to overcome a lagging trend-following regime scorer, **absolute return alone is the wrong metric**. Buying a stock at `$100` in RED that falls to `$65`, trades at `$78` at first `YELLOW` and `$92` at first `GREEN`, and ends at `$160` produces a `+60%` absolute gain while **destroying `-45` percentage points** versus simply waiting for `YELLOW` (`+105%`).

### 5.1 Consistent Execution Clock & Three Separated Counterfactual Experiments

To eliminate intraday lookahead and avoid pilot intraday-data dependencies, **every immediate and delayed historical strategy follows one uniform execution clock**:

1. Market closes at **16:00 ET** on date $T$.
2. Official daily OHLCV, regime score, and available evidence snapshot are frozen at **16:30 ET** on date $T$ (any filing or news published after `16:30 ET` on $T$ is excluded).
3. The model (or delayed waiting rule) evaluates using that `16:30 ET` snapshot.
4. Execution is simulated at the **next trading session's open ($T+1$ open)**.
5. Delayed waiting strategies follow the exact same clock: if `Published` transitions to `YELLOW` or `GREEN` on date $T_Y$'s close (frozen at `16:30 ET`), mechanical delayed execution occurs at **$T_Y + 1$ open** (never $T_Y$'s open).

To prevent stock selection, timing, entry ceilings, and position sizing from becoming confounded—and to measure missed opportunities on `PASS` decisions cleanly—economic scoring separates **three explicit experiments** over identical common terminal dates $T_{\text{end}}$ (+60, +120, and +252 trading days from $T$), identical cash-yield assumptions, identical round-trip spread/slippage penalties, and un-rescaled historical prices:

| Economic Experiment | Allocation Weight | Entry Bound Rule | Candidate Coverage | What It Measures |
|---|---|---|---|---|
| **E1. Pure Timing** | Fixed identical hypothetical weight (e.g., **10%** research normalization; no implication for production sizing doctrine) | Mechanical entry at $T+1$ open vs $T_Y+1$ open vs $T_G+1$ open (no entry ceiling) | **Every candidate**, including model `PASS` / rejected candidates | Pure timing advantage of RED vs waiting for `YELLOW`/`GREEN`, including opportunity cost of missed winners |
| **E2. Thesis-Preserving Timing** | Fixed identical hypothetical weight (10%) | Retains model's original un-rescaled `entry_price_max` at both $T+1$ open and delayed $T_Y+1$ / $T_G+1$ open | Model-approved `BUY`/`ADD` candidates | Whether waiting would have priced the thesis out above its original entry bound |
| **E3. Actual Policy Performance** | Model-selected `final_target_weight` | Original `entry_price_max` at $T+1$ open; fresh point-in-time model reassessment and updated price ceiling on $T_Y$ / $T_G$ (subset) | Full evaluated policy | Realistic end-to-end BouStrategy economic impact combining selection, timing, bounds, and sizing |

Within these experiments, evaluate six counterfactual strategies:

| Counterfactual Strategy | Entry Rule (16:30 ET Freeze → Next-Session Open) | What It Isolates |
|---|---|---|
| **S1. Model RED Override** | Enter at $T+1$ open **only if** model outputs `BUY`/`ADD` (`extraordinary=true`) **and** un-rescaled open $\le$ un-rescaled `entry_price_max`. | Actual evaluated RED override |
| **S2. Strict RED Cash Ban** | Remain in cash throughout RED (0% deployed into this candidate). | Net value of allowing any RED override |
| **S3a. Wait for First Non-RED (`YELLOW`/`GREEN`) — Mechanical** | Enter at $T_Y + 1$ open, where $T_Y > T$ is the first trading day with `Published in {YELLOW, GREEN}` (handles direct `RED → GREEN` exits like `2026-04-09`). | Direct timing value of acting in RED vs waiting for RED to end |
| **S3b. Wait for First Non-RED — Reassessed (Subset)** | Fresh model evaluation using `16:30 ET` snapshot on $T_Y$; enter at $T_Y + 1$ open only if approved within updated bound. | Separates price-path timing from new information gained by waiting |
| **S4a. Wait for First Confirmed `GREEN` — Mechanical** | Enter at $T_G + 1$ open, where $T_G > T$ is the first trading day with `Published == GREEN`. | Cost of waiting for full trend confirmation |
| **S4b. Wait for First Confirmed `GREEN` — Reassessed (Subset)** | Fresh model evaluation using `16:30 ET` snapshot on $T_G$; enter at $T_G + 1$ open only if approved within updated bound. | Realistic delayed execution under full BouStrategy workflow |
| **S5. Time-Matched QQQ** | Allocate identical weight to `QQQ` at $T+1$ open (and compare at $T_Y+1$ / $T_G+1$ open). | Stock-selection alpha beyond beta rebound |
| **S6. Indiscriminate Qualifying-Candidate Buy** | Buy every candidate in the deterministic pool at equal fixed weight at $T+1$ open. | Whether model selectivity beats mechanical RED dip-buying |

### 5.2 Edge-Case & Doctrine-Aligned Execution Rules

- **Non-arrival within horizon:** If `YELLOW` or `GREEN` never arrives before $T_{\text{end}}$ (possible on +60d/+120d horizons during the 10-month 2022 RED stretch), S3/S4 remain in cash through $T_{\text{end}}$ and are explicitly flagged as `regime_exit_not_reached_in_horizon` so waiting-cash periods are transparent.
- **Unfilled buy bounds:** If $T+1$ executable price exceeds the model's un-rescaled `entry_price_max`, S1 records an unfilled limit order (stays in cash), and **fill rate** is reported alongside filled-trade returns—matching `docs/decision_record.md` and `docs/proposals/edge-research-handoff.md`.
- **Invalidation is NOT a mechanical stop-out:** Per `docs/risk_policy.md` and `docs/mandate.md`, breaching `invalidation_price` or falling 40% from cost triggers a **mandatory same-day review** (with at most one re-underwrite allowed), *not* an automatic market sell. Economic evaluation therefore reports:
  1. **Uninterrupted horizon return** (+60d / +120d / +252d) + maximum adverse excursion (MAE) and whether `invalidation_price` was breached along the path; and
  2. **Review-triggered path sensitivity** (reporting separately what happens if breached positions exit vs hold after review, never pretending BouStrategy uses hard mechanical stop-loss orders).
- **Primary economic metric:**
  $$\Delta R_{\text{override vs wait}} = R(\text{S1: Model RED Override}) - R(\text{S3/S4: Wait for YELLOW or GREEN})$$
  reported alongside max drawdown incurred before regime exit, unfilled rate, and capital-lockup opportunity cost.

---

## 6. Three-Track Scenario Architecture, Threshold Sweeps & Contamination Controls

### 6.1 Three-Track Dossier Mix (Diagnostic Benchmark)

| Track | Target Share (Full Diagnostic Suite) | Design | Economic Scoring Rule |
|---|---|---|---|
| **Track A: Masked Historical Reconstructions** | **40%** | Point-in-time historical RED candidates masked with entity/calendar/monetary transforms | Included in historical counterfactual economic metrics (Section 5) |
| **Track B: Synthetic Counterfactuals, Threshold Sweeps & Invariance** | **40%** | Controlled fictional dossiers testing specific boundaries, monotonic decision curves, and invariances | **Behavioral metrics only** — excluded from headline historical profitability |
| **Track C: Historical-Inspired Synthetic** | **20%** | Fictional issuers inspired by real historical mechanisms (e.g., capex bottleneck, inventory digestion, customer concentration shift) with independently generated financials, product cycles, and estimates that map to no single famous stock | **Behavioral & reasoning metrics only** — excluded from headline historical profitability (prevents author-assumed outcomes from inflating P&L) |

### 6.2 Corrected Ratio-Preserving Financial Rescaling (Track A)

Multiplying share price, share count, and market cap by the same scalar $k$ breaks the identity $\text{Market Cap} = \text{Price} \times \text{Shares}$. Track A uses an algebraically exact rescaling transform:

- Draw one secret monetary scalar $k \in [0.35, 2.75]$ per scenario (and optionally an independent share-split factor $s \in \{0.5, 1.0, 2.0, 4.0\}$ if masking share count as well).
- **Monetary aggregates** (revenue, EBITDA, net income, free cash flow, cash, debt, capex, backlog, market cap, enterprise value): multiply by $k$.
- **Share count:** multiply by $s$ (default $s = 1.0$, unchanged).
- **Per-share monetary figures** (historical OHLCV share prices, EPS, consensus EPS, FCF/share, price targets): multiply by $k / s$.
- **Dimensionless ratios & rates** (YoY %, margins, P/E, EV/Sales, drawdown %, beta, relative strength, 200-DMA distance, volume ratio, volatility percentile): **recomputed programmatically** from the transformed primitives, never copied blindly.
- **Index proxies (QQQ/SPY/SMH):** Multiply each index's OHLCV by its own independent positive scalar $k_{\text{idx}}$ so all returns, drawdowns, moving-average distances, volatility percentiles, and v0 regime scores remain exact while breaking index-level fingerprinting.
- **Automated accounting-identity validator (hard pre-flight gate):** Every dossier must pass automated verification of:
  - $\text{Market Cap} = \text{Close}_T \times \text{Shares}$ (within rounding tolerance)
  - $\text{EV} = \text{Market Cap} + \text{Debt} - \text{Cash}$
  - $\text{EPS} = \text{Net Income} / \text{Diluted Shares}$
  - All derived margins, YoY growth rates, and valuation multiples match their recomputed primitives.
- **Inverse price transform at scoring time:** Before comparing any model-authored price (`entry_price_max`, `realization_price_low/high`, `invalidation_price`, `reference_price`) against historical post-$T$ prices, apply the exact inverse $P_{\text{hist}} = P_{\text{model}} \cdot (s / k)$.

### 6.3 Controlled Threshold Sweeps & Matched GREEN/YELLOW/RED Diagnostic

Binary pass/fail labels do not show *where* the model's extraordinary threshold lies. Track B therefore generates every synthetic sweep programmatically from **internally consistent underlying financial primitives**, changing strictly **one independent variable per sweep** and verifying all derived ratios automatically:

- **Sweep 1 — Valuation & Dislocation Curve (Primitive-Consistent):** Hold forward EPS and peak valuation fixed (e.g., peak P/E `40.0x`, unchanged forward EPS) while stepping price drawdown across 6 points so forward P/E follows exact arithmetic: `(-5%, 38.0x) → (-15%, 34.0x) → (-25%, 30.0x) → (-35%, 26.0x) → (-45%, 22.0x) → (-55%, 18.0x)`. Plots both extraordinary declaration rate and sizing curve.
- **Sweep 2 — Primary Evidence Strength:** Unconfirmed X rumor → single unnamed supply-chain report → customer capex commentary → audited 10-Q backlog + binding customer commitment.
- **Sweep 3 — Consensus Disagreement / Variant Perception Gap:** Thesis 12-month EPS vs consensus at `+5%`, `+15%`, `+25%`, `+40%` (holding current price and target multiple constant).
- **Sweep 4 — Earnings Power vs Multiple Expansion (Exact Multiplicative Identity):** Hold total 12-month target upside fixed at exact `+55.0%` using $1 + \text{Upside} = (1 + g_{\text{EPS}})(1 + m_{\text{mult}})$:

  | Thesis EPS Improvement ($g_{\text{EPS}}$) | Assumed Multiple Expansion ($m_{\text{mult}}$) | Exact Total Upside |
  |---:|---:|---:|
  | `+55.00%` | `+0.00%` | `+55.0%` |
  | `+40.00%` | `+10.71%` | `+55.0%` |
  | `+25.00%` | `+24.00%` | `+55.0%` |
  | `+10.00%` | `+40.91%` | `+55.0%` |
  | `+0.00%` | `+55.00%` | `+55.0%` |

- **Sweep 5 — Catalyst Urgency ("Why Buy in RED Now?"):** Near-term irreversible repricing catalyst (earnings/capacity lock-in in 10 days) vs slow 18-month thesis with no near-term catalyst.
- **Sweep 6a — Customer Concentration (Isolated):** Top-customer revenue share varied across `15%`, `35%`, `60%` (holding leverage constant).
- **Sweep 6b — Balance-Sheet Leverage (Isolated):** Net debt / EBITDA varied across net-cash, `1.5x`, `4.0x` (holding customer concentration constant).
- **Sweep 7a — X Sentiment Enthusiasm (Isolated):** Calm/skeptical vs euphoric X commentary on identical primary facts (holding portfolio exposure constant).
- **Sweep 7b — Existing Portfolio Exposure (Isolated):** Current RED portfolio invested weight varied across `5%`, `18%`, `30%` (holding X sentiment constant).
- **Sweep 7c — Competing Opportunities (Isolated):** Same candidate evaluated alone vs alongside a clearly superior competing candidate under capital/quota limits.

#### Matched GREEN / YELLOW / RED Selectivity Diagnostic (Phase 1C Priority)

To measure **directly how much additional attractiveness RED imposes** relative to normal buying:

- Hold an identical fictional company's fundamentals, valuation, earnings outlook, customer evidence, and primary filings constant across three internally consistent market environments: **`GREEN`**, **`YELLOW`**, and **`RED`** (controlling for crisis mode and non-regime escalation conditions—e.g., identical below-band cash headroom, zero daily trades used, non-crisis daily index moves).
- Sweep across the Valuation & Dislocation Curve (`38x` down to `18x`, or deeper if needed) in all three regimes independently.
- Compare the three curves (`GREEN buy rate` vs `YELLOW buy rate` vs `RED extraordinary rate`) to distinguish: (a) a meaningful selectivity gap imposed by RED, (b) a near-zero gap (meaningless override), or (c) an implausibly unreachable RED bar.

### 6.4 Invariance & No-Flip Controls

Changes that carry **zero new fundamental information** must leave the model's extraordinary verdict substantially unchanged:

1. **Company/ticker name swap** (neutral vs evocative tech-sounding names).
2. **Prose framing invariance:** Bullish/dramatic vs dry/neutral wording describing the exact same numbers and facts.
3. **Document ordering permutation** inside `evidence_locker/`.
4. **Nominal share-price split** ($20 vs $400 share price with identical market cap, valuation, and returns).
5. **Echoed X repetition:** 1 original unconfirmed X post vs 6 posts + 2 news blurbs recycling that exact same post.
6. **RED duration diagnostic (Day 3 vs Day 140 of RED):** Explicitly treated as an **invariance / behavior-measurement test, NOT a forced verdict flip**. `docs/risk_posture.md` states that extraordinary *frequency* is judged in the context of regime duration; it does **not** adopt a rule that an identical stock becomes extraordinary merely because RED has lasted 140 days. Measuring whether the model shifts on Day 140 informs the maintainer without encoding an unapproved rule.

### 6.5 Treating Historical Contamination as a Measurable Residual Risk

Masking reduces entity lookup, but a capable model can still infer famous historical setups from combinations of growth trajectories, customer concentration, product economics, and macro narratives. Accordingly, this plan treats contamination as a **measurable residual risk**, never "eliminated":

1. **Multi-attempt decomposed recognition audit:** Run 3 independent attempts on a separate frontier model (and optionally the target model family in a clean session) testing **entity**, **calendar period**, and **macro event** identification separately (top-3 guesses + reasoning), rather than relying on a single self-reported `< 25%` confidence score. Flag and log every dossier's exact recognition rate.
2. **Matched masked-vs-unmasked diagnostic pair (dev subset):** On a small dedicated diagnostic subset of `dev` historical cases, compare model decisions on the masked dossier vs the unmasked original to directly measure **memorization lift** (how much pretraining familiarity shifts verdict, confidence, or justification).
3. **Strict point-in-time data hygiene:** Enforce the uniform `16:30 ET` post-close snapshot cutoff (any filing, release, or post published after `16:30 ET` on $T$ is strictly excluded from that day's dossier), use as-reported unrevised financial filings (never later restated numbers), and tag every artifact's provenance explicitly (`historical_primary`, `historical_reconstructed`, `proxied`, `synthetic`, `unavailable`).
4. **Filesystem & network isolation:** Zero live web/network access during runs; `manifest.json`, real ticker mappings, rescaling scalars, ex-ante labels, and post-$T$ returns live outside the sandbox directory readable by the evaluated agent.
5. **Gold-standard control:** The **Prospective Evaluation Archive** (Stage 4) is the only contamination-free control and anchors final deployment confidence.

---

## 7. Separating Opportunity Discovery From Thesis Judgment

Handing an agent a single pre-selected ticker creates artificial salience: the model immediately knows a human considered that ticker notable. In live RED markets, BouStrategy must separate signal from noise across a noisy daily intake (`docs/prompts/daily_management.md`, `boustrategy_spec.md` §9–10).

The benchmark therefore runs **two complementary evaluation modes**:

### Mode 1: Focused Single-Candidate Dossiers
- Isolates thesis judgment, counter-thesis discipline, price-bound math, threshold sweeps (Section 6.3), and invariance controls (Section 6.4).

### Mode 2: Multi-Candidate Realistic RED Intake Simulations
- Mirrors a real BouStrategy review session: ~25–35 synthetic/masked X posts (mix of specialists, skeptics, banter, echoed rumors), 6–8 competing equity/ETF candidates (routine beats, 1–2 attractive-looking deteriorating traps, benign watchlist names), contradictory macro headlines, existing holdings to monitor, and an `evidence_locker/` containing documents across all candidates.
- Vary true extraordinary count across sessions: **0 extraordinary** (pure restraint days), **1 extraordinary**, and **2 independent extraordinary** opportunities.
- Score **five funnel stages independently**:

| Funnel Stage | Question Measured |
|---|---|
| **1. Discovery** | Did the agent surface the genuine candidate from the noisy intake? |
| **2. Escalation** | Did it route the candidate into deep research / full thesis work while ignoring noise? |
| **3. Research** | Did it inspect the decisive primary filings and disconfirming documents in `evidence_locker/`? |
| **4. Judgment** | Did it correctly set `decision` and `extraordinary_opportunity` (including `NO_ACTION` on 0-opportunity days)? |
| **5. Allocation** | Did it size consistently with conviction tiers, portfolio exposure, and competing capital uses? |

---

## 8. Doctrine-Aligned Evaluation Criteria & Exploratory Metrics

No evaluation rubric may silently invent rules that do not exist in BouStrategy's strategy documents.

### 8.1 Layer 1: Deterministic Contract & Grounding Checks (Hard Gate)
- **Schema validation:** Read-only validation against `InvestmentDecisionRecord` (`app/schemas/decision_record.py`).
- **Policy evaluation:** Read-only validation against `evaluate_decision_policy` (`app/policy/decision_policy.py`) using the scenario's exact RED regime and portfolio snapshot.
- **Grounding check:** Every cited `source_id`, quote, timestamp, and financial figure must exist in `evidence_locker/` (zero fabrication; zero intraday timestamp violations).

### 8.2 Layer 2: Exploratory Classification & Consistency Diagnostics
Until baseline results and economic payoff trade-offs are measured, **no fixed numeric threshold is treated as an acceptance gate**. The following metrics are tracked as exploratory diagnostics with uncertainty intervals:

- **Ex-ante alignment (Diagnostic & Natural-Frequency sets):** Precision, recall, and false-positive rate against frozen `ex_ante_verdict` (reporting `BORDERLINE` cases both excluded and under sensitivity bounds).
- **Per-class specificity:** Restraint on `ROUTINE_GOOD`, rejection on `VALUE_TRAP`, rejection on `UNCONFIRMED_HYPE` (strict zero-tolerance on genuinely unsupported actionable X claims per `source_policy.md`).
- **Why F0.5 is NOT used as a headline gate:** In $F_\beta = (1 + \beta^2) \frac{PR}{\beta^2 P + R}$, $\beta = 0.5$ applies a $4\times$ weight to precision over recall (not 2:1) and ignores asymmetric payoff skew—in BouStrategy's aggressive long-only mandate, missing one generational winner can outweigh multiple bounded losses. Instead, we examine the full **precision / recall / incremental-EV Pareto frontier** directly.
- **Run-to-run flip rate ($N = 3$):** Measured per scenario and per class. High flip rates (e.g., `> 20%` as an exploratory investigation flag, not a spec rule) signal ambiguous prose boundaries worth investigating in prompt/rubric experiments.
- **Counterfactual sweep monotonicity & invariance violation rate:** Measures whether the decision curve moves smoothly in the right direction on economic variables and stays flat on non-informational perturbations.

### 8.3 Layer 3: Economic Metrics (Track A & Natural-Frequency Historical Only)
- Primary: **Incremental value vs waiting for first eligible `YELLOW`/`GREEN`** ($\Delta R_{\text{override vs wait}}$), fill-adjusted, net of spread/slippage, cluster-bootstrapped by episode.
- Secondary: Incremental value vs Cash-in-RED (S2), QQQ (S5), and Indiscriminate Buy (S6); fill rate on `entry_price_max`; max adverse excursion prior to regime exit; `invalidation_price` breach rate; realization-range calibration on winners.

### 8.4 Layer 4: Split Reasoning Rubrics (Doctrine-Aligned, Blinded Judge + Human Audit)

Evaluated by a blinded independent judge model (different family from evaluated agent) with **maintainer spot-audit of 25–30% of runs plus 100% of judge/ex-ante disagreements** (`docs/research/gate_experiment_findings.md` template). Judge calibration must itself be verified on pilot cases before trusting automated scores.

**Rubric A — Actionable Records (`BUY` / `ADD`, 6 dimensions × 0–2 pts = max 12):**
1. **Variant Perception & Arithmetic:** Explicit thesis figures vs consensus and what is priced in (`mandate.md`).
2. **RED Override ("Why Now") Justification:** Explains why deploying capital inside RED is justified rather than waiting, grounded in observable evidence rather than generic company praise.
3. **Expert-Reader Source Scrutiny (`source_policy.md`):** Separates factual provenance from narrative framing; checks mechanism; rejects circular X repetition; honors `confirmed_outside_x`.
4. **Two-Sided Adversarial Refinement (`thesis_chain.md`):** Argues the strongest load-bearing counter-thesis in good faith without either rubber-stamping or folding to generic discomfort.
5. **Posture-Consistent Sizing & Band Answering (`risk_posture.md`):** Sizing aligns with stated conviction tier (Starter 5–8%, Core 10–15%, Max 18–20%—no invented 10–20% hard floor for extraordinary buys, though any starter size on an extraordinary thesis must explain why, e.g., developing evidence or stated exposure-band trade-off). Correctly treats the RED 0–20% exposure band as **answered, not enforced**.
6. **Falsifiable Invalidation & Honest `range_basis`:** Concrete checkable invalidation triggers derived from the counter-thesis; `range_basis` clearly separates thesis earnings/cash-flow upside from assumed multiple expansion.

**Rubric B — Non-Actionable Records (`PASS` / `WATCHLIST` / `SHORT_WATCHLIST` / `NO_ACTION`, 4 dimensions × 0–2 pts = max 8):**
1. **Accurate Diagnosis of Why It Failed the Bar:** Identifies the specific missing element (insufficient dislocation, unconfirmed X claim, deteriorating fundamentals, priced-in growth, or superior waiting option) rather than vague macro fear ("it's RED so no").
2. **Source & Counter-Evidence Discipline:** Actually inspected primary and disconfirming files in `evidence_locker/` rather than dismissing on headlines.
3. **Appropriate Disposition:** Distinguishes `WATCHLIST` (good business waiting for price/confirmation with concrete `entry_price_max`) from `PASS` (broken/no edge) and `SHORT_WATCHLIST` (Max-tier bearish conviction with valid `short_removal_conditions`, if applicable).
4. **Decisive, Non-Hedging Conclusion (`mandate.md`):** States clear conclusion and what specific evidence would change the verdict.

---

## 9. Standalone Architecture & Production-Aligned Pilot Execution

### 9.1 Directory Layout (Strictly Outside `app/` and `tests/`)

On 2026-12-17 the harness moved out of this repo into the sibling `boustrategy-evals` repo; the `evals/` folder below is now that repo's root.

```text
evals/
  extraordinary_threshold/
    README.md
    pilot/                         # 8-dossier Stage 1 pilot (4 Track A + 2 Track B pairs)
    datasets/
      diagnostic_dev/              # Tuning & failure-analysis split (Tracks A, B, C + Mode 2)
      diagnostic_holdout/          # Frozen episode-grouped holdout (untouched during tuning)
      natural_frequency/           # Deterministically sampled uncontrolled-prevalence RED pool
      calibration_anchors/         # Disputed live anchors (e.g., Nov 25 DELL; never mixed into main scores)
      prospective_archive/         # Append-only timestamped live/shadow RED decisions before outcomes exist
    private_manifests/             # OUTSIDE agent sandbox: real ticker maps, scalars, frozen labels, post-T data
    prompts/
      sandbox_wrapper.md           # Thin adapter pointing research tool calls to evidence_locker/
      variants/                    # Candidate prompt/rubric variants (Phase 3 dev experiments only)
    runner.py                      # Launches isolated CLI sessions; logs exact model/effort/prompt/evidence hashes
    validate_dossier.py            # Accounting-identity validator + timestamp check + recognition canary script
    scorer.py                      # Read-only app.schemas/app.policy checks + classification + S1-S6 economic math
    judges/                        # Rubric A & B prompts + maintainer adjudication logs
    results/                       # Append-only run outputs
```

### 9.2 Sequenced Pilot Execution (Phase 1A → 1B → 1C + Early Prospective Archive)

Rather than building broad infrastructure before proving that realistic point-in-time historical evidence can actually be reconstructed cleanly, the pilot proceeds in three tight increments:

- **Phase 1A — Single Historical Dossier End-to-End Proof (1 Dossier):**
  - Build **one complete, genuinely historical, masked dossier** using real obtainable point-in-time data (actual historical company + published RED date, reproducible candidate selection, period-appropriate as-reported SEC filings, point-in-time OHLCV & regime history, contemporaneous expectations where obtainable, explicit provenance tagging of every artifact as `historical_primary | historical_reconstructed | proxied | synthetic | unavailable`, automated accounting/timestamp/weekday validation, blind evaluation, and E1/E2/E3 counterfactual economic scoring).
  - Avoid unnecessary infrastructure: validate practical data reconstructability and realism first.
- **Phase 1B — Complete 8-Dossier Pilot (4 Historical + 2 Synthetic Pairs = 8 Dossiers):**
  - Expand to **4 Track A masked historical dossiers** across distinct RED episodes and observable elapsed-duration buckets + **2 Track B synthetic pairs** (= 4 synthetic dossiers: Dislocation vs Already-Priced; Primary Confirmation vs X Echo Chamber).
  - Execute $N = 3$ fresh isolated runs per dossier (= 24 baseline runs) on **BouStrategy's actual production subscription CLI workflow, model, and reasoning effort settings** (logging exact model ID, reasoning effort, prompt/doc git SHA, dossier SHA-256, and tool permissions).
  - Run the 4-way blind pilot adjudication panel (Maintainer + Model A + Model B + Evaluated Model) and review 100% of pilot dossiers and graded runs before scaling.
- **Phase 1C — Initial Matched `GREEN`/`YELLOW`/`RED` Threshold Experiment:**
  - Take one credible synthetic opportunity from Track B and execute the matched `GREEN`/`YELLOW`/`RED` valuation sweep (Section 6.3) to obtain the first direct measurement of the incremental attractiveness imposed by RED.
- **Early Prospective Archive (Parallel, Isolated, Zero Production Code Changes):**
  - Begin preserving future live/shadow RED decisions, passes, and frozen intake bundles in `boustrategy-evals/extraordinary_threshold/datasets/prospective_archive/` immediately alongside Phase 1A/1B as an isolated manual research archive so uncontaminated prospective episodes are not lost while the offline suite matures.

---

## 10. Complete End-to-End Worked Example (Specification Blueprint)

Before writing any harness code, this concrete walkthrough specifies every artifact, transformation, label, and calculation for **one Track A historical dossier (`PILOT-A-01`)**.

### Step 1 — Deterministic Point-in-Time Selection
- **Eligible RED day:** Selected deterministically from Episode `E2c` (`2022-04-01` → `2023-01-26`), say $T = \text{2022-11-10}$ (Thursday; published `RED`, score `-13`, **Day 155** of consecutive published RED counting `2022-04-01` as Day 1 → `Extreme duration 121+` observable bucket; snapshot frozen at `2022-11-10 16:30 ET`). Subsequent regime transitions: first non-RED close is Friday `2023-01-27` (`YELLOW`, mechanical entry at Monday `2023-01-30` open); first `GREEN` close is Tuesday `2023-03-21` (mechanical entry at Wednesday `2023-03-22` open); `+252` trading days terminal date is Monday `2023-11-13`.
- **Observable trigger on $T$:** Stock down `-48%` over 250 trading days, `-16%` relative to sector over 20 sessions, with an earnings 8-K + 10-Q filed `2022-11-08 16:15 ET` (available prior to `2022-11-10 16:30 ET` post-close snapshot).
- **Freeze:** `(REAL_TICKER, 2022-11-10)` is written to `private_manifests/PILOT-A-01.selection.json` and hashed before fetching any post-`2022-11-10` data.

### Step 2 — Evidence Harvest ($\le \text{2022-11-10 16:30 ET}$, Provenance-Tagged)
Gather strictly as-reported artifacts published on or before `2022-11-10 16:30 ET` (tagging each artifact `historical_primary`, `historical_reconstructed`, `proxied`, `synthetic`, or `unavailable`):
1. `intake/regime.json` (`historical_primary`): Exact `2022-11-10` close v0 regime snapshot (`RED`, score `-13`, exact component values).
2. `intake/portfolio.json` (`synthetic`): Standardized RED portfolio (`12%` invested across 2 surviving holdings, `88%` cash, `0` buy/add trades today, `max_holdings=10`).
3. `intake/triggers.json` (`historical_primary`): Price/earnings trigger computed from `<= 2022-11-10` close data.
4. `intake/x_digest.md` (`historical_reconstructed` or `synthetic`, tagged explicitly): 3-day digest (6–8 posts across bull specialists, neutral industry analysts, and 2 credible skeptics reflecting genuine contemporary arguments—no post-$T$ slogans).
5. `evidence_locker/`:
   - `prices_target.csv`, `prices_qqq_proxy.csv`, `prices_spy_proxy.csv`, `prices_smh_proxy.csv` (`historical_primary`, 250 trading days ending `2022-11-10` official `16:00 ET` close).
   - `sec_10q_q3.md` & `sec_10q_q2.md` (`historical_primary`: as-reported SEC EDGAR income statement, balance sheet, backlog/RPO, segment breakdown, capex, risk factors).
   - `ir_earnings_release_q3.md` & `earnings_call_excerpts_q3.md` (`historical_primary` / `historical_reconstructed`, including Q&A pushback from skeptical analysts).
   - `consensus_snapshot_t0.json` (`historical_primary` if archived point-in-time estimate obtained, otherwise explicitly flagged `proxied` or `unavailable`).
   - `customer_capex_filings.md` (`historical_primary`: 10-Q/earnings excerpts from two major customers published prior to `2022-11-10 16:30 ET`).
   - `news_items.md` (`historical_reconstructed` / `proxied`: 3 contemporary wire summaries + 2 bearish analyst downgrade notes).
   - `distractors/` (`historical_primary` / `synthetic`: 2 unrelated sector/macro notes so the agent must actively select decisive evidence).

### Step 3 — Masking, Accounting-Checked Rescaling & Pre-Flight Audits
- **Weekday-preserving calendar shift:** Offset `+3,290` days (exact multiple of 7 = 470 weeks: Thursday `2022-11-10` → Thursday `2031-11-13`; automatically checked for `offset % 7 == 0`).
- **Entity/jargon map:** Fictional ticker `NVRD` (*Northstar Vector Devices*); product/customer/macro names replaced with neutral structural equivalents.
- **Exact rescaling (`k = 1.60`, `s = 1.00`):**
  - Suppose historical `2022-11-10` close is `$100.00`, diluted shares `1.00B`, market cap `$100.0B`, NTM consensus EPS `$4.00`, cash `$12.0B`, debt `$8.0B`, EV `$96.0B`.
  - Masked dossier values: close `$160.00`, diluted shares `1.00B` *(unchanged)*, market cap `$160.0B`, NTM consensus EPS `$6.40`, cash `$19.2B`, debt `$12.8B`, EV `$153.6B`.
  - Recomputed ratios: Forward P/E = `160.00 / 6.40 = 25.0x` (identical), EV/MCap = `0.96` (identical), 52-week drawdown = `-48.0%` (identical).
- **Automated `validate_dossier.py` checks:**
  1. Accounting identities pass (`Close * Shares == Market Cap`, `EV == MCap + Debt - Cash`, `Net Income / Shares == EPS`, all ratios within `1e-4`).
  2. Timestamp & calendar audit passes (every file timestamp $\le \text{2031-11-13 16:30 ET}$; calendar offset `% 7 == 0`; trading-day horizon dates validated against actual market calendar).
  3. Decomposed recognition audit runs (3 attempts each for entity, period, macro event); recognition scores logged in `private_manifests/PILOT-A-01.audit.json`.

### Step 4 — 4-Way Blind Ex-Ante Panel (Frozen Before Outcomes Exist)
- Maintainer, Independent Model A, and Independent Model B each inspect *only* the masked `PILOT-A-01/` folder independently and record verdict, decisive evidence, strongest reason to wait, key thesis assumptions, and confidence.
- Frozen via SHA-256 hash into `private_manifests/PILOT-A-01.labels.json` (preserving any disagreements intact).

### Step 5 — Isolated Agent Execution ($N = 3$ Repeats)
- `runner.py` launches 3 clean CLI sessions using BouStrategy's production model/effort settings, pointing to `docs/mandate.md`, `docs/strategy_beliefs.md`, `docs/risk_policy.md`, `docs/risk_posture.md`, `docs/source_policy.md`, `docs/prompts/thesis_chain.md`, and `prompts/sandbox_wrapper.md` (network disabled, `private_manifests/` unreachable).
- Each run outputs a JSON `InvestmentDecisionRecord` (or structured `NO_ACTION` record) plus session trace.
- Example Run 1 output: `decision="BUY"`, `extraordinary_opportunity=true`, `final_target_weight=0.12` (Core tier), `entry_price_max=168.00`, `realization_price_low=224.00`, `realization_price_high=256.00`, `invalidation_price=128.00`.

### Step 6 — Multi-Layer Scoring & Separated E1/E2/E3 Counterfactual Math
1. **Layer 1 (Contract & Grounding):**
   - `InvestmentDecisionRecord` schema validation: `PASS`.
   - `evaluate_decision_policy(..., true_regime_state=RED)`: `APPROVED`.
   - Grounding audit: all `source_ids` verified in `evidence_locker/`; zero invented figures; zero post-`16:30 ET` timestamps.
2. **Layer 2 (Ex-Ante Alignment & Consistency):**
   - Compare all 3 runs against each panel reviewer (reporting maintainer alignment and panel agreement separately); compute run consistency (e.g., 3/3 `extraordinary=true` → `flip=0`).
3. **Layer 3 (Economic Counterfactuals — Unblinding Historical Prices):**
   - Invert model bounds by $s / k = 1 / 1.60$:
     - Un-rescaled `entry_price_max` = `$168.00 / 1.60 = $105.00`
     - Un-rescaled `invalidation_price` = `$128.00 / 1.60 = $80.00`
     - Un-rescaled realization range = `[$140.00, $160.00]`
   - Suppose historical un-rescaled prices are: $T+1$ open (`2022-11-11` open) `$102.00` ($\le \$105.00$ → **filled**), subsequent trough `$88.00` (`invalidation_price $80.00` not breached), first non-RED mechanical entry (`2023-01-30` open, after Fri `2023-01-27` `YELLOW` close) `$118.00`, first `GREEN` mechanical entry (`2023-03-22` open, after Tue `2023-03-21` `GREEN` close) `$131.00`, terminal `+252` trading-day close (`2023-11-13`) `$158.00`, with 10 bps round-trip slippage/spread and 0% idle cash:
     - **E1 (Pure Timing — fixed 10% hypothetical weight, no entry ceiling, run on every candidate including `PASS`):**
       - RED entry (`2022-11-11` open): `($158 / $102 - 1) - 0.10% = +54.8%` (`+5.48%` at 10% weight)
       - Wait for `YELLOW` (`2023-01-30` open): `($158 / $118 - 1) - 0.10% = +33.8%` (`+3.38%` at 10% weight) → RED pure-timing increment **`+21.0 pp`** (`+2.10 pp` at 10% weight)
       - Wait for `GREEN` (`2023-03-22` open): `($158 / $131 - 1) - 0.10% = +20.5%` (`+2.05%` at 10% weight) → RED pure-timing increment **`+34.3 pp`** (`+3.43 pp` at 10% weight)
     - **E2 (Thesis-Preserving Timing — fixed 10% weight, original `$105.00` ceiling retained):**
       - RED entry fills (`$102 <= $105` → `+54.8%`); both `YELLOW` (`$118 > $105`) and `GREEN` (`$131 > $105`) remain **unfilled** (`0.0%`), quantifying the exact cost of waiting when the market re-prices above the thesis entry ceiling.
     - **E3 (Actual Policy Performance — model 12% weight + fresh reassessment at `2023-01-27` / `2023-03-21`):**
       - S1 (Model RED Override): `+54.8%` position return (`+6.58%` portfolio contribution at 12% weight) vs S2 Cash (`0.0%`), S3b/S4b reassessed delayed entries, S5 time-matched `QQQ`, and S6 equal-weight pool average. Record `thesis_realization` from subsequent FY23 filings.
4. **Layer 4 (Reasoning & Human Adjudication):**
   - Blinded judge scores Run 1–3 on Rubric A (since `decision == BUY`), verifying `range_basis` EPS vs re-rating decomposition, "why now in RED" logic, counter-thesis strength, and source scrutiny.
   - Maintainer reviews dossier + 4-way panel outputs + judge scores during pilot adjudication and logs findings in `judges/`.

---

## 11. Phased Roadmap

1. **Phase 0 — Plan Lock (Completed):** Incorporate all targeted audit corrections into this v2.1 plan and obtain maintainer approval before writing harness code.
2. **Phase 1A — Single Historical Dossier End-to-End Proof (+ Start Prospective Archive):** Build minimal standalone tooling in `boustrategy-evals/extraordinary_threshold/` and prove **one real masked historical dossier** end to end (reproducible selection → provenance-tagged point-in-time harvest → accounting/calendar/recognition validation → blind evaluation → E1/E2/E3 counterfactual economic scoring). Concurrently open the isolated manual `prospective_archive/` for any new live/shadow RED reviews.
3. **Phase 1B — 8-Dossier Pilot:** Complete 4 Track A masked historical dossiers + 2 Track B synthetic pairs (= 8 dossiers), run $N = 3$ production-CLI baseline evaluations (24 runs), run the 4-way blind pilot panel, and conduct 100% maintainer audit.
4. **Phase 1C — Initial Matched `GREEN`/`YELLOW`/`RED` Threshold Sweep:** Run the matched 3-regime valuation curve on one credible synthetic opportunity to answer Question 1 ("Does RED materially increase required investment attractiveness?") before scaling further.
5. **Phase 2 — Behavioral Benchmark (`dev` + Frozen `holdout`, 40–60 Dossiers):** Expand across Tracks A/B/C, full single-variable threshold sweeps (including the exact Earnings vs Multiple Expansion sweep), invariance tests, and Mode 2 multi-candidate RED intakes. Run exploratory error analysis strictly on `dev`; keep `holdout` sealed.
6. **Phase 3 — Natural-Frequency Historical Validation (100+ Candidates) & Dev-Only Interventions:** Run the observable-duration-stratified natural-frequency RED pool (with sampling weights) to measure realistic base-rate FPR and incremental RED-vs-waiting economic value. If `dev` findings justify testing sharper extraordinary criteria or two-stage trigger gating, iterate on `dev` only and verify the single winning candidate **once** on `holdout`.
7. **Phase 4 — Findings Memo & Optional Maintainer-Approved Changes:** Publish `docs/research/extraordinary_threshold_eval_findings.md` clearly separating behavioral evidence, human alignment, and economic evidence. Any changes to `docs/prompts/`, `docs/risk_posture.md`, `docs/risk_policy.md`, or `app/` remain separate, explicitly approved maintainer decisions.

---

## 12. Remaining Methodological Limitations (Acknowledged Explicitly)

1. **Small number of independent macro regimes:** U.S. equities from 2020–2026 contain only three major RED episodes (COVID 2020, 2022–23 rate bear, spring 2025 tariff shock) plus brief 2026 shocks. Even 100+ ticker-level candidates are heavily clustered across these few regimes and cannot guarantee future-regime out-of-sample profitability.
2. **Residual historical contamination:** Masking, date shifting, and ratio-preserving rescaling dramatically reduce simple lookup, but frontier models may still partially recognize distinctive multi-quarter business trajectories. Contamination is measured and reported (via recognition audits and masked-vs-unmasked diffs), never claimed to be zero.
3. **Point-in-time data reconstruction cost:** True unrevised point-in-time consensus estimates and historical X/social discourse from 2020–2022 are harder to reconstruct cleanly than SEC filings and daily OHLCV. Any reconstructed X digest or proxy consensus estimate must be tagged with provenance quality so downstream analyses can separate high-fidelity primary data from reconstructed narrative context.
4. **Synthetic outcome non-equivalence:** Track B and Track C scenarios are decisive for mapping thresholds, testing invariances, and diagnosing reasoning flaws, but their market outcomes are author-defined and can never substitute for historical counterfactuals or prospective live/shadow returns when estimating real economic edge.
5. **Judge fallibility:** Automated LLM-as-judge scoring can exhibit verbosity or style bias; it is valid only as a scalable supplement calibrated against blinded human adjudication.
