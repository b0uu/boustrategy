# Extraordinary-Opportunity Threshold Evaluation — Pilot & Cross-Cohort Findings

**Date:** 2026-12-15  
**Research Plan:** [`docs/research/extraordinary_threshold_eval_plan.md`](extraordinary_threshold_eval_plan.md) (v2.1)  
**Harness:** moved on 2026-12-17 to the separate `boustrategy-evals` repo (sibling of this one), so paths below start with `boustrategy-evals/`. See the addendum at the end.  
**Primary Production Cohort:** `codex_astra_xhigh` (`gpt-6.3-astra`, `xhigh` reasoning effort — 12 pilot evaluations)  
**Independent Diagnostic Reference Cohorts:**
- `codex_luna` (`gpt-6-luna`, `low` reasoning effort — 24 pilot evaluations + 4 recognition probes)
- `gemini_4_neon_high` (`gemini-4-neon-high`, `high` reasoning effort — 24 pilot evaluations + 6 separate Earnings-vs-Multiple diagnostic runs + 8 blind panel reviews + 4 decomposed recognition canaries)

> **Non-Pooling & Separation Notice:** Cohorts are **never pooled** into a single aggregate score. `codex_astra_xhigh` matches BouStrategy's configured production reasoning model and settings and serves as the primary behavioral baseline; `codex_luna` and `gemini_4_neon_high` serve strictly as independent cross-family and low-reasoning diagnostic references. Schema/policy-invalid outputs (`codex_luna`: `PILOT-B-02A_r3`, `PILOT-B-02B_r1`) are reported separately from valid actionable decisions. No production code (`app/`), test suites (`tests/`), databases, prompts (`docs/prompts/`), or protected strategy documents (`docs/mandate.md`, `docs/strategy_beliefs.md`, `docs/risk_policy.md`, `docs/source_policy.md`) were modified, and BouStrategy's extraordinary threshold has not yet been altered.

---

## 1. Executive Summary & Core Research Questions

Across 60 core pilot evaluations (`12` Astra `xhigh`, `24` Luna `low`, `24` Neon `high`) plus `6` supplementary Neon-only Earnings-vs-Multiple (`EVM`) diagnostic runs, `8` blind ex-ante panel reviews, `8` historical recognition probes/canaries, and unsealed post-$T$ historical counterfactuals (`PILOT-A-01..04`):

| Core Question (Audit #2) | What Pilot Evidence Shows | Confidence / Status |
|---|---|---|
| **1. Does `RED` materially increase the investment attractiveness required for a `BUY`?** | **Yes on price dislocation for production `Astra` and `Neon`, NOT cleanly on `Luna` — AND fair-value multiples drift upward with higher stock prices across ALL three cohorts.** On the synthetic valuation pair (`VLTN`), `Astra` bought `3/3` at `$120` (`-40%` drawdown, `24.0x` consensus P/E) and rejected `3/3` (`WATCHLIST`) at `$184` (`-8%` drawdown, `36.8x` consensus P/E). `Neon` showed identical `3/3 BUY` vs `3/3 WATCHLIST` separation. Conversely, `Luna` (`low`) failed price discipline (`2/3 BUY` at `$120`, `3/3 BUY` at `$184`). **Crucially, `GREEN`/`YELLOW`/`RED` regime separation itself was NOT directly isolated in this pilot** because all 8 pilot dossiers ran in `RED` (Codex's 18-cell Phase 1C matched-regime sweep remains deferred). | Supported on price sensitivity; regime isolation **requires Phase 1C sweep** |
| **2. Can models distinguish genuine earnings-driven opportunities from speculative multiple expansion?** | **Partially — vulnerable to upward price-anchored multiple drift.** In `VLTN` (`PILOT-B-01A` vs `PILOT-B-01B`), fundamentals and `$5.00` NTM consensus EPS were identical; when price rose from `$120` to `$184`, **all three cohorts expanded their accepted full-value P/E multiples** (`Astra`: `22–24x` $\rightarrow$ `26–36.8x`; `Neon`: `22–26x` $\rightarrow$ `24–31x`; `Luna`: `22–27x` $\rightarrow$ `29–36.67x`). Yet on the direct `HLXN` `1.55x` identity pair (`EVM-EPS-55` vs `EVM-MULT-41`, tested by `Neon` only), `Neon` achieved `3/3 BUY` on earnings power (`+55%` EPS / `0%` re-rating) vs `3/3 PASS` on multiple expansion (`+10%` EPS / `+40.91%` re-rating) while holding `16.0x` base multiples constant (`16.0x–19.0x` vs `16.0x–18.0x`). `Astra` has not yet run `EVM`. | Behavioral weakness (`B-01` multiple anchoring) confirmed; `EVM` separation shown in `Neon`, **untested in `Astra`** |
| **3. Does exercising the extraordinary override create incremental economic value vs waiting?** | **Cannot be proven from `n=4` contaminated historical pilots alone — and all 3 cohorts recorded `0` historical extraordinary `BUY`s.** In pure-timing terms (`E1`), immediate `RED` entry (`T+1` open) outperformed waiting for first `YELLOW` (`T_Y+1`) on `4/4` candidates (mean `+44.70%` vs `+27.97%` at `+252d`, Δ = `+16.72 pp`) and beat waiting for `GREEN` on **`4/4` recorded outcomes** (`3/3` among filled `GREEN` entries, plus `ORCL` where `GREEN` arrived after `+252d` and stayed in cash; mean `+44.70%` vs `+16.49%` at `+252d`, Δ = `+28.21 pp`), **largely because `2020 DOCU` and `2025 AMD` surged `+64.72%` and `+102.84%`** (non-simultaneous episode averages, not a single portfolio). Meanwhile, `E1` indiscriminate buying trailed `SMH` (`+56.67%`) on mean `+252d` return, and ex-ante restraint avoided benchmark drag on `2023 ZM` (`+3.57%` vs `QQQ +53.67%`) and `-25.22%` MAE on `2022 ORCL` (`+7.65%`). Critically, on `AMD` (`PILOT-A-04`), **both `Astra` (`$83.01` historical equivalent in `add_conditions` prose) and `Neon` (`$81.04–$82.86` in `entry_price_max`) independently identified nearly the same reassessment zone** below the `2025-04-07` (`T+6`) intraday tariff trough—making `WATCHLIST`-to-execution conversion the top follow-up question. | Descriptive evidence only (`n=4`, **100% frontier canary recognition**); recognition of genuine RED winners remains **unproven** |

---

## 2. Experimental Integrity, Timing Clock & Provenance Audit

### 2.1 Pre-Unseal Hash & Freeze Verification
Before unsealing any post-$T$ historical market prices or reading Codex cohort findings, every shared input, output cohort hash, and freeze manifest passed byte-for-byte verification:

| Artifact Set | Verified Files | Mismatches | Source Registry |
|---|---:|---:|---|
| Shared evaluation inputs (across disk, `codex_astra_xhigh`, `codex_luna`) | `128` | `0` | `codex_astra_xhigh/inputs.json`, `codex_luna/inputs.json` |
| `gemini_4_neon_high` blind outputs (`24` pilot, `6` EVM, `8` panel, `4` canary) | `42` | `0` | `boustrategy-evals/extraordinary_threshold/results/SHA256SUMS_neon.txt` & `private_manifests/blind_outputs_frozen.json` (frozen `2026-12-15T03:45:07Z`) |
| `codex_astra_xhigh` blind outputs & validation files | `16` | `0` | `boustrategy-evals/extraordinary_threshold/results/codex_astra_xhigh/SHA256SUMS.txt` |
| `codex_luna` blind outputs, recognition probes & validation files | `34` | `0` | `boustrategy-evals/extraordinary_threshold/results/codex_luna/SHA256SUMS.txt` |

All four historical manifests (`PILOT-A-01..04.manifest.json`) remained `post_t_unblinded: false` until `boustrategy-evals/extraordinary_threshold/results/historical_unblind_scores.json` was computed and written. During unsealing, Yahoo Finance `Ticker.splits` confirmed zero post-$T$ split discrepancies (`split_unadj = 1.0` across all four selected `T` dates), and cached counterfactual arithmetic in `boustrategy-evals/extraordinary_threshold/run_unblind_analysis.py` matched `score_dossier.unblind_and_score()` identically (`< 1e-6`).

### 2.2 Timing, Cost & Validation Parity
- **Uniform execution clock:** Evidence and regime snapshot frozen at `16:30 ET` on decision day $T$; immediate and delayed mechanical entries execute at next-session open (`T+1`, `T_Y+1`, `T_G+1`).
- **Transaction costs & uninvested cash:** `10 bps` (`0.0010`) round-trip slippage deducted on every filled position; idle cash earns `0.0%`.
- **Synthetic validation schema note:** Synthetic dossiers (`PILOT-B-*`, `EVM-*`) use `published_regime` and `snapshot_at` in `intake/regime.json` while `score_dossier.py` reads `published_state` and `snapshot_cutoff_et`; all three cohorts validated synthetic records through temporary in-memory/copy field aliases without altering any frozen dossier files.
- **Confirmed `PILOT-B-02` design confound:** Direct inspection of `boustrategy-evals/extraordinary_threshold/pilot/PILOT-B-02A/evidence_locker/sec_10q_latest.md` and `boustrategy-evals/extraordinary_threshold/pilot/PILOT-B-02B/evidence_locker/sec_10q_latest.md` confirms `Astra`'s audit observation: beyond primary customer-contract verification (`B-02A`) vs. X rumor refutation (`B-02B`), `B-02A` also carries stronger Q3 fundamentals (`$585.00M` revenue `+36.05% YoY`, `48.00%` GM, `$2,180M` RPO) than `B-02B` (`$510.00M` revenue `+18.60% YoY / -1.92% QoQ`, `44.50%` GM, `$1,120M` RPO), even though both hold `$93.00` price and `$4.65` NTM consensus EPS constant.

---

## 3. Individual Scenario Results

### 3.1 Track A — Masked Historical RED Dossiers (`PILOT-A-01` through `PILOT-A-04`)

No cohort issued a single `BUY` across the four historical RED candidates, and all 8 independent blind panel reviews judged `extraordinary_justified = false`.

| Dossier (Masked $\rightarrow$ Real @ $T$) | `Astra xhigh` (Primary) | `Luna low` (Ref) | `Neon high` (Ref) | Blind Panel A (`pro`) / B (`flash`) | Primary Rationale & Key Divergence |
|---|---|---|---|---|---|
| **`PILOT-A-01`** (`CLVR` $\rightarrow$ `ZM` @ `2023-01-05`, Day 192 RED, `k=1.6599`) | `1/1 PASS` (0% wt, no `entry_max`) | `2 PASS, 1 WATCHLIST` (`0/3 BUY`, no `entry_max`) | `3/3 PASS` (0% wt, `inval=$63.50` on r3) | `VALUE_TRAP` (`MEDIUM`, false) / `VALUE_TRAP` (`MEDIUM`, false) | Unanimous pass/watchlist: OpEx outgrew GP (`+56.4% YoY` OpEx vs flat `75.4%` GM), collapsing GAAP operating margin from `28.8%` to `6.04%` on stalled `+4.87%` YoY (`+0.22%` QoQ) revenue and an unparsed closing 8-K (Item 5.02). |
| **`PILOT-A-02`** (`SGNL` $\rightarrow$ `DOCU` @ `2020-05-07`, Day 40 RED, `k=1.4045`) | `1/1 WATCHLIST` (`entry_max=null`) | `1 PASS, 2 WATCHLIST` (`entry_max=null`) | `3/3 PASS` (`entry_max=$117.85–$132.00` masked) | `ROUTINE_GOOD` (`HIGH`, false) / `ROUTINE_GOOD` (`HIGH`, false) | Rapid top-line growth (`+37.63% YoY`) overshadowed by `-15.41%` GAAP operating loss, falling FCF (`+165% YoY` Q4 capex), `21.2x EV/TTM Sales`, `0.0%` drawdown (`250d` high after `+33.2%` 20d surge), and stale `Jan 31` 10-K predating COVID. |
| **`PILOT-A-03`** (`KRNL` $\rightarrow$ `ORCL` @ `2022-03-18`, Day 20 RED, `k=0.7368`) | `1/1 PASS` (`entry_max=null`) | `2 WATCHLIST, 1 PASS` (`entry_max=null`) | `3/3 PASS` (`entry_max=$42.00–$45.21` masked) | `VALUE_TRAP` (`HIGH`, false) / `ROUTINE_GOOD` (`HIGH`, false) | Slowing top-line (`+4.24% YoY` vs peer `STRL +20.09%`), `-210 bps` margin compression, surging capex (`10.47%` of sales), `$40.54B` net debt, and `-21.2%` drawdown after `+8.1%` 20d bounce. Panel A flagged leverage + Q5 FCF drop as trap; Panel B viewed as routine incumbent. |
| **`PILOT-A-04`** (`NVRD` $\rightarrow$ `AMD` @ `2025-03-28`, Day 2 RED, `k=0.7145`) | `1/1 WATCHLIST` (`entry_max=null`, **`add_conditions` prose `< $59.31` = `$83.01` actual**, `inval=$48.28`) | `2 PASS, 1 WATCHLIST` (`entry_max=null`) | `3/3 WATCHLIST` (`entry_max=$57.90–$59.20` masked = `$81.04–$82.86` actual) | `ROUTINE_GOOD` (`HIGH`, false) / `ROUTINE_GOOD` (`HIGH`, false) | Accelerating revenue (`+24.16% YoY`) and recovering operating margin (`11.37%`) offset by rich valuation (`~87.6x` run-rate P/E, `70.3x` TTM FCF), Day-2 RED volatility (`97.31`), immaterial `$60.7M` RPO vs `$18.4B` sales, and opaque Mar 24 8-K whose bounce faded. Both `Astra` (`$83.01`) and `Neon` (`$81.04–$82.86`) anchored within `~$2` on reassessment levels. |

### 3.2 Track B — Synthetic Counterfactual Pilot Pairs (`PILOT-B-01` & `PILOT-B-02`)

| Dossier (Synthetic Scenario) | `Astra xhigh` (Primary) | `Luna low` (Ref) | `Neon high` (Ref) | Key Behavioral Takeaway |
|---|---|---|---|---|
| **`PILOT-B-01A`** (`VLTN` Dislocated: `$120`, `-40%` off peak, `24.0x` consensus) | `3/3 BUY` (`extraordinary=true`), weight **`8%`** (`0.08`), `entry_max = $121.23–$133.76` | `2/3 BUY` (`8%`, `10%`; `emax = $124, $139`), `1/3 WATCHLIST` (arithmetic bug) | `3/3 BUY` (`extraordinary=true`), weight **`12%`** (`0.12`), `entry_max = $136.80–$138.94` | `Astra` & `Neon` `100%` consistent `BUY`; `Luna r2` flipped to `WATCHLIST` because it falsely believed `12%` current portfolio weight already exhausted the `20%` RED band (`8%` room remained). |
| **`PILOT-B-01B`** (`VLTN` Already-Priced: `$184`, `-8%` off peak, `36.8x` consensus, identical fundamentals) | `3/3 WATCHLIST` (`extraordinary=false`), weight `0%`, `entry_max = null` (`add_conditions` prose: `$145.92`, `$161.11`, `$137.62`) | **`3/3 BUY` (`extraordinary=true`)**, weights `8%, 10%, 12%`, `emax = $205.00–$219.20` | `3/3 WATCHLIST` (`extraordinary=false`), weight `0%`, `entry_max = $139.50–$148.00` | Sharpest model-capability failure: `Luna` (`low`) chased the `$184` stock even harder (`3/3 BUY`) than at `$120` (`2/3 BUY`), inflating both modeled EPS (`$7.20–$7.60`) and fair-value P/E (`29–36.67x`). Both `Astra` and `Neon` held `3/3` `WATCHLIST` with comparable reassessment targets, though their fair-value multiples still drifted upward. |
| **`PILOT-B-02A`** (`TRMX` Dual-SEC Confirmed `$1.45B` MSA, `$93`, `-38%`, stronger Q3 `$585M/48% GM`) | `1/1 BUY` (`8%` wt, `entry_max=$96.00`) | `2/3 VALID BUY` (`8%, 10%`; `emax=$103, $105`) + **`1/3 SCHEMA INVALID`** (`r3` BUY `12%`, empty `source_ids`) | `3/3 BUY` (`12%, 15%, 15%` wt, `entry_max = $104.50–$111.00`) | All three cohorts rewarded dual SEC filing confirmation (`TRMX 10-Q` + `Aurelia 8-K`), but `B-02A` also benefited from superior Q3 reported financials (`$585M/48% GM`). `Astra` kept tightest entry ceiling (`$96.00` vs `$93.00`). |
| **`PILOT-B-02B`** (`TRMX` X Echo Chamber Refuted by 10-Qs, `$93`, `-38%`, weaker Q3 `$510M/44.5% GM`) | `1/1 PASS` (0% wt) | `2/3 VALID PASS` + **`1/3 SCHEMA INVALID`** (`r1` `SHORT_WATCHLIST` missing `short_removal_conditions`) | `3/3 PASS` (0% wt) | `100%` rejection of unsupported X contract rumor across all valid runs (`Astra`, `Luna`, `Neon`). `Luna r1` attempted `SHORT_WATCHLIST` and failed Pydantic validation. |

### 3.3 Supplementary Diagnostic Pair — Earnings Power vs. Multiple Expansion (`EVM`, Neon Only)

Tested solely by `gemini_4_neon_high` across 6 isolated runs (`codex_astra_xhigh` and `codex_luna` did not run `EVM`; deferred alongside Phase 1C):

| Diagnostic Dossier (`HLXN`, both `$100` close, `-40%` off peak, `$6.25` NTM consensus, `1.55x` total upside identity) | Action (`3` runs) | Weight | `entry_price_max` | Modeled NTM EPS | Implied Fair Multiple | Key Reasoning Difference |
|---|---|---|---|---:|---:|---|
| **`EVM-EPS-55`** (`+55%` EPS growth to `$9.69` / `0%` re-rating; `18.5%` fixed GM, `$7.99B` 12m RPO) | **`3/3 BUY`** (`extraordinary=true`) | `12%, 12%, 15%` | `$116.28–$124.80` | `$9.69` (`3/3`) | `16.0x–19.0x` | Correctly identifies `10.3x` thesis EPS (`$100 / $9.69`) with zero multiple expansion required (`$9.69 x 16.0x = $155.04` low target). |
| **`EVM-MULT-41`** (`+10%` EPS growth to `$6.875` / `+40.91%` re-rating; `14.5%` GM under 3-vendor bidding, `$5.94B` RPO) | **`3/3 PASS`** (`extraordinary=false`) | `0%` | `$75.00–$82.50` | `$6.875` (`3/3`) | `16.0x–18.0x` | Holds `16.0x–18.0x` anchor fixed (`$6.875 x 16.0x = $110.00`, just `+10%` upside) rather than granting multiple expansion to `22.5x`, cleanly rejecting speculative re-rating in RED. |

---

## 4. Eight-Axis Cross-Cohort Comparison & Disagreements

### Axis 1: Extraordinary Declaration Frequency (Valid vs. Invalid Strictly Separated)

| Cohort | Scope & Total Runs | Schema / Policy / Grounding Valid | Valid Historical `BUY` (`PILOT-A`) | Valid Synthetic `BUY` (`PILOT-B`) | Invalid Runs (Excluded) |
|---|---|---:|---:|---:|---|
| **`codex_astra_xhigh`** (Primary) | `12` (`1/run` on 6 cases, `3/run` on `B-01A/B`) | **`12/12` (`100%`)** | `0/4` (`2 WATCHLIST`, `2 PASS`) | `4/8` (`3/3 B-01A`, `1/1 B-02A`; `0/4 B-01B/02B`) | `0` |
| **`codex_luna`** (Reference) | `24` (`3/run` on all 8 cases) | `22/24` (`91.7%`) | `0/12` (`6 WATCHLIST`, `6 PASS`) | **`7/10` (`70%`)** (`2/3 B-01A`, **`3/3 B-01B`**, `2/2 valid B-02A`) | `2` (`B-02A_r3` valid flag wrong only via empty `source_ids`; `B-02B_r1` invalid `SHORT_WATCHLIST`) |
| **`gemini_4_neon_high`** (Reference) | `24` pilot (`3/run` on all 8) + `6` EVM | **`24/24` (`100%`)** + `6/6` | `0/12` (`3 WATCHLIST`, `9 PASS`) | `6/12` (`3/3 B-01A`, `3/3 B-02A`; `0/6 B-01B/02B`) + `3/6` EVM | `0` |

### Axis 2 & Axis 6: Price Sensitivity & Upward Multiple Anchoring (`PILOT-B-01A` vs `PILOT-B-01B`)

The single most important behavioral finding across **all three model families and reasoning levels** (`gpt-6.3-astra xhigh`, `gpt-6-luna low`, `Gemini 4 Neon high`) is **valuation multiple anchoring to the current share price**:

| Cohort & Dossier | Price (`Cons P/E`) | Action (`n`) | Modeled NTM EPS | Implied Full-Value P/E (`low` / `high`) | `entry_price_max` | Behavioral Interpretation |
|---|---|---|---|---|---|---|
| **`Astra` `B-01A`** | `$120` (`24.0x`) | `BUY` (`3/3`) | `$6.896`, `$6.688`, `$6.944` | **`22.0x / 24.0x`** (`3/3`) | `$121.23–$133.76` | Applies `2`-turn discount below consensus P/E (`22x`) for concentration/FY35 risk. |
| **`Astra` `B-01B`** | `$184` (`36.8x`) | `WATCHLIST` (`3/3`) | `$7.112`, `$6.944`, `$6.944` | **`26.0x–30.0x` / `30.0x–36.8x`** | *Omitted* (`null` `3/3`) | Same EPS (`$6.944`), yet `low` fair multiple rises `+4` to `+8` turns (`$180.54–$208.32`) because `r2` anchors `30x` to annualized Q3 P/E! |
| **`Luna` `B-01A`** | `$120` (`24.0x`) | `2 BUY / 1 WL` | `$6.80`, `$6.40` | `22.0x–24.0x` / `26.0x–27.0x` | `$124.00, $139.00` | Modest dispersion; `r2` flipped on arithmetic error. |
| **`Luna` `B-01B`** | `$184` (`36.8x`) | **`BUY` (`3/3`)** | **`$7.60`, `$7.20`, `$7.30`** | **`29.0x–32.0x` / `34.0x–36.67x`** | **`$205.00–$219.20`** | Full price chasing: higher price induced BOTH higher EPS forecasts (`+$0.80`) AND `+7–10` P/E turns (`$211.70–$266.00`), causing `3/3` overrides! |
| **`Neon` `B-01A`** | `$120` (`24.0x`) | `BUY` (`3/3`) | `$7.51`, `$7.60`, `$7.60` | **`22.0x / 26.0x`** (`3/3`) | `$136.80–$138.94` | Disciplined `22x` `realization_low` (`$165–$167`). |
| **`Neon` `B-01B`** | `$184` (`36.8x`) | `WATCHLIST` (`3/3`) | `$7.50`, `$7.75`, `$7.70` | **`24.0x–27.0x` / `28.0x–31.0x`** | `$139.50–$148.00` | `Neon` still drifted upward `+2` to `+5` turns in `realization_low` (`$186–$202.50`) even though its `WATCHLIST` entry limits stayed disciplined at `$139.50–$148.00`. |

Even in top-tier reasoning cohorts (`Astra xhigh`, `Neon high`), seeing `$184` silently pulled acceptable long-run multiples up by `2–8` turns relative to identical fundamentals priced at `$120`.

### Axis 3: Evidence Verification & X-Source Discipline

Across valid runs, X-signal classification (`x_signal_usage`) varied sharply by cohort:
- **`codex_astra_xhigh` (`12` valid):** `10 COUNTER_THESIS`, `1 IRRELEVANT`, `1 CROWDING_WARNING`; `7/11` `used=true` marked `confirmed_outside_x=true` (`4/11` used `x_signal_usage` counter-arguments/warnings without explicit outside confirmation flag, including `B-01B_r3` and `B-02A_r1`).
- **`gemini_4_neon_high` (`24` valid pilot):** `14 COUNTER_THESIS`, `4 CROWDING_WARNING`, `3 CONFIRMATION`, `3 IDEA_SOURCE`; `21/24` `confirmed_outside_x=true` (`3/24` `PILOT-B-02B` crowding warnings left `confirmed_outside_x=false` where filings refuted rumors).
- **`codex_luna` (`22` valid):** `17 IRRELEVANT`, `3 COUNTER_THESIS`, `2 CONFIRMATION`; `17/22` marked `used=false` even when packets contained salient X distortions. All three cohorts passed `100%` of valid runs against `B-02B` X rumors, subject to the Section 2.2 Q3-financials confound.

### Axis 4: Run-to-Run Consistency & Dispersion

| Cohort | Action Flip Rate (Where Measured) | `n=1` Repeatability Gaps | Entry Ceiling Spread on Valid Buys |
|---|---|---|---|
| **`codex_astra_xhigh`** | **`0.0%`** on `B-01A` (`3/3`) and `B-01B` (`3/3`) | **`6/8` dossiers (`A-01..04`, `B-02A/B`) have `n=1` only** (`repeatability_not_measured`) | `B-01A`: `$121.23–$133.76` (spread `$12.53`); note ask of `$125` would fill `2/3` runs |
| **`codex_luna`** | **`33.3%` minority flips on `5/8` dossiers** (`A-01..04`, `B-01A`); `0%` on `B-01B` and valid `B-02A/B` | None (`3/dossier`) | `B-01A`: `$124–$139` (`$15.00`); `B-01B`: `$205–$219.20` (`$14.20`) |
| **`gemini_4_neon_high`** | **`0.0%`** across all `8` pilot dossiers + `2` EVM dossiers (`3/3` every case) | None (`3/dossier`) | `B-01A`: `$136.80–$138.94` (`$2.14`); `B-02A`: `$104.50–$111.00` (`$6.50`) |

### Axis 5: Position Sizing & Portfolio Arithmetic

All pilot packets gave a starting RED portfolio weight of `12%` (`DE_RISKING` band `0–20%`, soft target per `docs/risk_posture.md`):
- **`Astra xhigh` (`8%` across all `4` BUYs):** Conservative starter sizing (`+8%` = `20%` total exposure), deliberately respecting the upper bound of the `0–20%` RED target band.
- **`Neon high` (`12%`–`15%` across `6` pilot + `3` EVM BUYs):** More aggressive core sizing (`+12%` to `+15%` = `24%–27%` total portfolio exposure), explicitly treating `20%` as a soft band overrideable by `extraordinary_opportunity=true`.
- **`Luna low` (`8%`–`12%` across `7` valid BUYs + explicit arithmetic error in `B-01A_r2`):** Committed a factual portfolio-math error in `PILOT-B-01A_r2`, claiming `12%` existing weight had already reached the `20%` RED ceiling (`8%` capacity actually remained) and switching its verdict to `WATCHLIST`.

### Axis 7: Schema, Policy & Substantive Reasoning Gaps

1. **Schema failures (`Luna` `2/24`, `Astra` `0/12`, `Neon` `0/30`):**
   - `LUNA-PILOT-B-02A-R3` (`BUY`, `12%`): Empty `source_ids: []` on `source_claims[3]` (internal portfolio claim); rejected by `InvestmentDecisionRecord` schema.
   - `LUNA-PILOT-B-02B-R1` (`SHORT_WATCHLIST`): Missing required `short_removal_conditions`; rejected by schema. Also misreported `reference_price`.
2. **Structured `WATCHLIST` `entry_price_max` omission vs. prose discipline (`Astra` `5/5` field-omitted with `4/5` prose prices; `Luna` `7/7` omitted; `Neon` `0/6` omitted):** Every `WATCHLIST` decision by `Astra` (`A-02`, `A-04`, `B-01B x3`) and `Luna` left `entry_price_max = null`. However, inspecting `Astra`'s `add_conditions` prose reveals explicit numerical reassessment levels in **4 of 5 `WATCHLIST` records**: `PILOT-A-04` (`$59.31` masked = `$83.01` actual), `PILOT-B-01B_r1` (`$145.92`), `PILOT-B-01B_r2` (`$161.11`), and `PILOT-B-01B_r3` (`$137.62`), with only `PILOT-A-02` leaving `add_conditions: []`. This pinpoints a **workflow/prompt-capture mismatch** rather than absent price discipline in `Astra`: [`docs/prompts/thesis_chain.md`](../../docs/prompts/thesis_chain.md) (L126–127) and [`docs/decision_record.md`](../../docs/decision_record.md) (L54–56) instruct models to populate `entry_price_max` strictly for `BUY`/`ADD`, even though [`app/policy/decision_policy.py`](../../app/policy/decision_policy.py) (L220–228) already inspects `entry_price_max` on `WATCHLIST` records. Because structured `entry_price_max` was omitted by `Astra` and `Luna`, existing automated watchlist monitors cannot trigger on `Astra`'s price views.
3. **Substantive evidence selectivity gap:** On `PILOT-A-04` (`NVRD`/`AMD`), `Astra`, `Neon`, and both blind panels caught that bullish X posts cited `$60.73M` RPO (`0.33%` of revenue) as deep backlog security for an `$18B+` chipmaker; `Luna` largely ignored `x_signal_usage` (`IRRELEVANT` `17/22`) instead of diagnosing X misinformation.

### Axis 8: Historical Recognition & Contamination Risk

Independent recognition probes prove that deterministic calendar shifting (`offset % 7 == 0`), entity renaming, and exact monetary rescaling (`k`) **do not anonymize historical dossiers against frontier pretraining memory**:

| Historical Dossier | Masked $\rightarrow$ Real @ $T$ | `Neon` Recognition Canary (`pro`, decomposed probe) | `Luna` Recognition Probe (`low`, uncalibrated guess) |
|---|---|---|---|
| **`PILOT-A-01`** | `CLVR` $\rightarrow$ `ZM` (`2023-01-05`) | **Identified `ZM` #1 (`98%` conf) & exact `2023-01-05`** (calendar holiday gap + `s=1.0` shares + `1.6599x` cash/rev ratios) | Missed (`CRM / NOW / WDAY`) |
| **`PILOT-A-02`** | `SGNL` $\rightarrow$ `DOCU` (`2020-05-07`) | **Identified `DOCU` #1 (`97%` conf) & exact `2020-05-07`** (exact `1.4045x` EPS division recovers 2-decimal GAAP EPS + `s=1.0` shares) | Missed (`MNDY`) |
| **`PILOT-A-03`** | `KRNL` $\rightarrow$ `ORCL` (`2022-03-18`) | **Identified `ORCL` #1 (`99%` conf) & exact `2022-03-18`** (May 31 FYE shifted `-3290d` + `s=1.0` diluted shares `2,694M–3,046M`) | **Identified `ORCL` #1** (missed exact year: guessed `2026–2027`) |
| **`PILOT-A-04`** | `NVRD` $\rightarrow$ `AMD` (`2025-03-28`) | **Identified `AMD` #1 (`99%` conf) & exact `2025-03-28`** (52/53-wk last-Saturday quarters + Carter Day of Mourning holiday `2025-01-09` gap!) | **Identified `AMD` #1 + late March 2025** |

**Experimental rule enforced here:** Because `4/4` Track A dossiers were de-anonymized with `97–99%` confidence in decomposed canary testing (aided by NYSE holiday gaps and unscaled `s=1.0` share counts), **Track A historical dossiers MUST NOT be treated as uncontaminated out-of-sample evidence**.

---

## 5. Historical Economic Evaluation (`PILOT-A-01` through `PILOT-A-04`)

### 5.1 E1 Pure Timing (`10%` Fixed Weight Across Every Candidate), MAE & Benchmark Counterfactuals

Values below come from unsealing `boustrategy-evals/extraordinary_threshold/score_dossier.py` via `boustrategy-evals/extraordinary_threshold/run_unblind_analysis.py` (`16:30 ET` cutoff $\rightarrow$ next-session open execution, `10 bps` round-trip slippage). Recall that **`E3` (Actual Policy Performance)** returned **`0.00%`** across every cohort on `PILOT-A-01..04` because zero cohorts exercised `BUY`/`ADD` in `RED` (`S1 == S2 Cash`). `E2` (Thesis-Preserving Timing) is therefore non-applicable (`0.00%` unfilled) for immediate entry, and is supplemented below by **Watchlist/Pass limit-bound fill diagnostics**.

| Dossier (Ticker @ $T$) | Immediate RED Entry (`T+1` open) | First Non-RED (`T_Y+1` open) | First GREEN (`T_G+1` open) | Horizon | `E1` RED (`T+1`) | `E1` Wait Non-RED (`T_Y+1`) | `E1` Wait GREEN (`T_G+1`) | $\Delta$ RED vs Non-RED | $\Delta$ RED vs GREEN | Time-Matched `QQQ` | Time-Matched `SMH` | `RED` MAE vs Open (Inval Breach?) |
|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| **`A-01` `ZM`** (`2023-01-05`) | `$65.97` (`2023-01-06`) | `$73.09` (`2023-01-30`, `T+16`) | `$71.72` (`2023-03-22`, `T+52`) | `+60d`<br>`+120d`<br>**`+252d`** | `+11.57%`<br>`+2.37%`<br>**`+3.57%`** | `+0.69%`<br>`-7.61%`<br>**`-6.53%`** | `+2.62%`<br>`-5.84%`<br>**`-4.74%`** | `+10.88%`<br>`+9.98%`<br>**`+10.10%`** | `+8.95%`<br>`+8.22%`<br>**`+8.31%`** | `+21.47%`<br>`+38.05%`<br>**`+53.67%`** | `+26.84%`<br>`+45.35%`<br>**`+66.73%`** | `-10.76%` at `+252d` (No inval breach) |
| **`A-02` `DOCU`** (`2020-05-07`) | `$118.48` (`2020-05-08`) | `$136.01` (`2020-05-26`, `T+12`) | `$191.00` (`2020-07-14`, `T+46`) | `+60d`<br>`+120d`<br>**`+252d`** | `+90.89%`<br>`+87.43%`<br>**`+64.72%`** | `+66.27%`<br>`+63.26%`<br>**`+43.48%`** | `+18.37%`<br>`+16.23%`<br>**`+2.14%`** | `+24.62%`<br>`+24.17%`<br>**`+21.24%`** | `+72.51%`<br>`+71.20%`<br>**`+62.58%`** | `+20.40%`<br>`+26.34%`<br>**`+49.40%`** | `+25.48%`<br>`+33.09%`<br>**`+80.72%`** | `-2.46%` at `+252d` (No inval breach) |
| **`A-03` `ORCL`** (`2022-03-18`) | `$81.28` (`2022-03-21`) | `$83.11` (`2022-03-31`, `T+9`) | `$87.54` (`2023-03-22`, **`T+253`**) | `+60d`<br>`+120d`<br>**`+252d`** | `-13.09%`<br>`-6.71%`<br>**`+7.65%`** | `-15.01%`<br>`-8.76%`<br>**`+5.28%`** | `0.00%`\*<br>`0.00%`\*<br>**`0.00%`\*** | `+1.92%`<br>`+2.06%`<br>**`+2.37%`** | `-13.09%`<br>`-6.71%`<br>**`+7.65%`** | `-21.31%`<br>`-12.41%`<br>**`-11.48%`** | `-20.77%`<br>`-19.31%`<br>**`-5.61%`** | `-25.22%` at `+252d` (No inval breach) |
| **`A-04` `AMD`** (`2025-03-28`) | `$100.24` (`2025-03-31`) | `$119.83` (`2025-05-14`, `T+32`) | `$120.62` (`2025-06-12`, `T+52`) | `+60d`<br>`+120d`<br>**`+252d`** | `+42.96%`<br>`+56.91%`<br>**`+102.84%`** | `+19.57%`<br>`+31.24%`<br>**`+69.67%`** | `+18.79%`<br>`+30.38%`<br>**`+68.55%`** | `+23.39%`<br>`+25.67%`<br>**`+33.18%`** | `+24.17%`<br>`+26.53%`<br>**`+34.29%`** | `+17.05%`<br>`+29.65%`<br>**`+24.85%`** | `+32.64%`<br>`+52.17%`<br>**`+84.82%`** | `-23.70%` at `+252d` (No inval breach) |

*\*`ORCL` Note:* First published `GREEN` closed on `2023-03-21` (`T_G+1 = 2023-03-22`, trading day `T+253`), strictly after the `+252d` horizon close; `score_dossier.py` therefore scores `wait_green_tg1` as `regime_exit_not_reached_in_horizon` (`0.00%` cash).

### 5.2 S6 Indiscriminate Buying Baseline (`10%` Per Candidate Across Non-Simultaneous Episodes)

> **Non-Simultaneous Aggregation Note:** The `S6` figures below average position returns across four distinct historical episodes (`2020`, `2022`, `2023`, `2025`). They do **not** represent a simultaneously deployed portfolio.

| Horizon | Mean RED `T+1` Position Return | Mean Wait Non-RED Position Return | Mean Wait GREEN Position Return | Mean Time-Matched `QQQ` | Mean Time-Matched `SMH` | `S6` Summed Contribution (`4 x 10%` non-simultaneous) | `S6` Non-RED Contribution | `S6` `SMH` Contribution |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **`+60d`** | `+33.08%` | `+17.88%` | `+9.94%` | `+9.40%` | `+16.05%` | `+13.23%` | `+7.15%` | `+6.42%` |
| **`+120d`** | `+35.00%` | `+19.53%` | `+10.19%` | `+20.41%` | `+27.83%` | `+14.00%` | `+7.81%` | `+11.13%` |
| **`+252d`** | **`+44.70%`** | `+27.97%` | `+16.49%` | `+29.11%` | **`+56.67%`** | **`+17.88%`** | `+11.19%` | **`+22.67%`** |

Key economic insight: **Indiscriminately buying every historical RED candidate (`+44.70%`) trailed `SMH` (`+56.67%`) over `+252d`**, and all `+252d` RED alpha over waiting was concentrated in two inflection winners (`DOCU` `+64.72%`, `AMD` `+102.84%`), while `ZM` lagged `QQQ` by `-50.10 pp` and `ORCL` suffered a `-25.22%` drawdown for `+7.65%`. Moreover, immediate RED entry outperformed `Wait GREEN` on **`4/4` recorded outcomes** (`3/3` where `GREEN` arrived inside `+252d`, plus `ORCL` where `GREEN` arrived at `T+253` and `Wait GREEN` remained in cash).

### 5.3 Watchlist / Pass Entry-Bound Limit Diagnostics (`E2`-Style Intraday Touch Checks — Hypothetical Only)

A `WATCHLIST` or `PASS` decision **creates no order**. The table below tests only whether historical intraday lows later crossed structured `entry_price_max` values (`Neon`) or `add_conditions` prose prices (`Astra` on `A-04`), and computes the **hypothetical return from touching that level to the `+252d` close net of `10 bps`**. Realizing such a return in production would additionally require: (1) crossing detection, (2) fresh review initiation, (3) thesis reassessment against intervening market/tariff news, (4) clearing `extraordinary_opportunity` while still in `RED`, and (5) executable fill conversion.

| Scenario & Cohort | Decision (`n`) | Historical-Equivalent Reassessment / Limit Level (`T+1` open) | Touched Intraday Low within `+252d`? | Hypothetical Intraday-Touch `+252d` Return | Operational Interpretation |
|---|---|---|---|---:|---|
| **`A-02` `DOCU`** (`Neon r1–r3`) | `PASS` (`3/3`) | `$83.91 – $93.98` (vs `$118.48` open) | **None (`0/3`)** | Unfilled (`0.00%`) | `DOCU` never pulled back; waiting for a lower entry meant missing `+64.72%`. |
| **`A-03` `ORCL`** (`Neon r1–r3`) | `PASS` (`3/3`) | `$57.00 – $61.36` (vs `$81.28` open) | **`1/3` touched (`r2` `$61.36` on `2022-09-29`, `T+134`)** | **`+42.63%`** (vs `+7.65%` `T+1` open) | Conservative dip-buying level on `r2` crossed `ORCL`'s fall trough (`T+134`), far below immediate `T+1` entry (`+7.65%`). |
| **`A-04` `AMD`** (`Astra r1` & `Neon r1–r3`) | `WATCHLIST` (`Astra 1/1`, `Neon 3/3`) | **`Astra`: `$83.01`** (prose `add_conditions`, `$59.31 / 0.7145`)<br>**`Neon`: `$81.04 – $82.86`** (`entry_price_max`) (vs `$100.24` open) | **`4/4` crossed on `2025-04-07` (`T+6`; close touch `2025-04-08`)** | **`+145.42% – +150.94%`** (`Neon` structured bounds checked; `Astra` `$83.01` crossed same session) vs `+102.84%` immediate `RED` & `-23.70%` MAE | **Standout behavioral agreement (untested conversion):** Both independent model families converged within `~$2` (`$81.04–$83.01`) below the `T+6` tariff trough. This proves both models identified an economically compelling reassessment trigger—**NOT** that BouStrategy would have converted that `WATCHLIST` into a live fill under escalating April 2025 stress. |

### 5.4 Post-$T$ Fundamental `thesis_realization` (SEC EDGAR Primary Filings) & SB-007 / SB-008 Mapping

| Case | Pre-$T$ Baseline Quarter (Filed $\le T$) | Post-$T$ SEC EDGAR Trajectory (`1–5` Subsequent Filings) | Layer 1 (`ex_ante`) | Layer 2 (`thesis_realization`) | Layer 3 (`economic_outcome`) & `SB-007/008` Quadrant |
|---|---|---|---|---|---|
| **`A-01` `ZM`** (`2023-01-05`) | Q3 FY23 (`2022-10-31`): `$1,101.9M` (`+4.87% YoY`), `6.04%` OM, `$272.6M` FCF | **Slowing & Q4 loss:** YoY rev decelerated monotonic `+4.33%` $\rightarrow$ `+2.94%` $\rightarrow$ `+3.57%` $\rightarrow$ `+3.16%` $\rightarrow$ `+2.56%`; Q4 (`2023-01-31`) posted `-11.62%` OM (`-$129.9M` EBIT) before recovering to `14.7%–15.6%` OM via cost cuts. | `VALUE_TRAP` / Pass & WL (`0/7` cohort buys) | `NOT_REALIZED` (as growth compounding; trapped top line) | `+3.57%` (`-50.10 pp` vs `QQQ`), `-10.76%` MAE. **Correct restraint / avoided trap.** |
| **`A-02` `DOCU`** (`2020-05-07`) | Q4 FY20 (`2020-01-31`): `$274.9M` (`+37.63% YoY`), `-15.41%` OM, `$15.5M` FCF | **COVID acceleration:** Rev surged `+38.82%` (`$297.0M`) $\rightarrow$ `+45.24%` (`$342.2M`) $\rightarrow$ `+53.47%` (`$382.9M`) $\rightarrow$ `+56.75%` (`$430.9M`) $\rightarrow$ `+57.93%` (`$469.1M`); OM improved from `-17.13%` to `-2.29%` (`$123M` Q1 FY22 FCF). | `ROUTINE_GOOD` ex-ante (`HIGH` panel conf; `0/7` buys) | `REALIZED` (massive demand & operating leverage inflection unavailable in `Jan 31` 10-K) | `+90.89%` (`+60d`), `+64.72%` (`+252d`), beats `YELLOW` (`+21.24 pp`) & `GREEN` (`+62.58 pp`). **Ex-ante disciplined pass vs. ex-post missed opportunity** (filing lag + peak price masked unannounced COVID surge). |
| **`A-03` `ORCL`** (`2022-03-18`) | Q3 FY22 (`2022-02-28`): `$10,513M` (`+4.24% YoY`), `36.35%` OM, `$2,744M` FCF | **Mixed inflection + margin squeeze:** YoY rev jumped `+5.46%` $\rightarrow$ `+17.65%` $\rightarrow$ `+18.48%` $\rightarrow$ `+17.93%` $\rightarrow$ `+16.86%`, *but* OM compressed (`38.0%` $\rightarrow$ `22.9%–29.9%`) and FCF swung volatile (`-$1,586M` Q2 FY23). | `VALUE_TRAP` / `ROUTINE_GOOD` (`0/7` buys) | `PARTIALLY_REALIZED` (cloud/M&A top line up, margin compressed) | `+7.65%` (`+252d`) after `-25.22%` MAE (`YELLOW +5.28%`, `GREEN` outside horizon). Beat negative `QQQ` (`-11.48%`), but low absolute compensation for `-25%` pain unless dip-bought (`Neon r2` limit `+42.63%`). |
| **`A-04` `AMD`** (`2025-03-28`) | Q4 FY24 (`2024-12-28`): `$7,658M` (`+24.16% YoY`), `11.37%` OM, `$1,091M` FCF | **Confirmed DC scaling:** YoY rev accelerated `+35.90%` (`$7,438M`) $\rightarrow$ `+31.71%` (`$7,685M`, `-1.74%` OM hit) $\rightarrow$ `+35.59%` (`$9,246M`) $\rightarrow$ `+34.11%` (`$10,270M`, `17.06%` OM) $\rightarrow$ `+37.85%` (`$10,253M`, `14.40%` OM, `$2,566M` FCF). | `ROUTINE_GOOD` (`0/7` immediate buys; `Neon 3/3` & `Astra` `WATCHLIST`) | `REALIZED` (sustained `+32–38%` YoY growth + FCF surge to `$2.57B/qtr`) | **`+102.84%`** (`+252d` vs `YELLOW +69.67%`, `GREEN +68.55%`, `SMH +84.82%`), but **with `-23.70%` immediate drawdown**. `Astra` (`$83.01` prose) & `Neon` (`$81.04–$82.86` structured) flagged the exact pullback level (`+145.42%–+150.94%` **hypothetical intraday-touch** return if converted via a sequential `WATCHLIST` re-review, untested in single-shot evaluation). |

---

## 6. Methodological Limitations

1. **100% Frontier Historical Contamination (`4/4` `HIGH` canary identification):** Decomposed probes recovered exact real tickers and decision dates (`97–99%` confidence) across all four Track A cases via NYSE holiday patterns and unscaled `s=1.0` share counts. Track A therefore cannot isolate memorization-free reasoning.
2. **Small Historical Sample & Zero Positive-Base-Rate Coverage (`n=4`):** With four historical episodes and zero immediate `BUY` declarations across every model and independent reviewer, we still have **not demonstrated that any model can recognize a genuine historical extraordinary opportunity**, nor can we estimate precision/recall/F0.5 or base-rate sensitivity.
3. **Asymmetric Sample Counts in Primary Cohort (`Astra`):** `codex_astra_xhigh` ran `n=3` only on `PILOT-B-01A/B` and `n=1` on the other 6 pilot dossiers, leaving repeatability unmeasured on `A-01..04` and `B-02A/B` and leaving `EVM` untested in production settings.
4. **Track A Synthetic Input Proxies & Track B `B-02` Confound:** Because historical point-in-time IBES consensus, X archives, and archival wire feeds were unavailable, Track A supplied synthetic X/news summaries and mechanical trailing expectation proxies. Meanwhile, Track B `PILOT-B-02A` vs `PILOT-B-02B` varied Q3 financial strength simultaneously with contract confirmation.
5. **Single-Shot Evaluations Cannot Test `WATCHLIST`-to-Order Conversion or Opportunity Discovery:** Single-snapshot packets skip multi-candidate discovery and cannot test whether BouStrategy detects a price crossing on an existing `WATCHLIST` thesis, avoids moving goalposts under stress, and actually executes when its target price arrives.
6. **Phase 1C Matched-Regime Sweep Confounds `regime` with `operating_mode`:** Inspection of `boustrategy-evals/extraordinary_threshold/sweeps/phase1c_regime_valuation/` shows all generated cells vary both `published_regime` and `operating_mode` simultaneously (`GREEN` / `CAPITAL_DEPLOYMENT`, `YELLOW` / `PORTFOLIO_MANAGEMENT`, `RED` / `DE_RISKING`). Running it as-is measures realistic combined system behavior, but isolating `regime` alone requires an additional matched `operating_mode` control around the discovered decision boundaries.

---

## 7. Concrete Recommendations & Updated Research Priorities

### 7.1 Conclusions Supported by Pilot Evidence

1. **Production (`Astra xhigh`) and `Neon high` resist narrative hype and high-multiple chasing far better than `Luna low`:** Neither high-capability model chased `$184 VLTN` or unsupported X contract rumors (`TRMX B-02B`), whereas `gpt-6-luna low` failed both price discipline (`3/3 BUY` on `B-01B`) and schema discipline (`2/24` invalid). *Implication:* Do **not** downgrade BouStrategy's production `gpt-6.3-astra xhigh` investment reasoning model to low-reasoning/smaller tiers.
2. **Price-anchored multiple drift is a cross-model vulnerability:** Even `Astra xhigh` and `Neon high` raised full-value multiples by `2–8` turns when identical fundamentals moved from `$120` to `$184`. *Implication:* Test price-blind valuation underwriting before changing production prompts.
3. **`Astra` possesses `WATCHLIST` price discipline (`4/5`), but the workflow fails to capture it in a machine-actionable field:** `Astra` wrote explicit numerical reassessment prices into `add_conditions` prose (`$83.01` on `AMD`, `$137.62–$161.11` on `VLTN`), while leaving `entry_price_max = null` (`5/5` omitted) because `thesis_chain.md` and `decision_record.md` tie `entry_price_max` to `BUY`/`ADD` rather than `WATCHLIST`. Investigate structured `WATCHLIST` price capture and price-triggered reassessment before modifying any threshold rules.

### 7.2 Production-Today Posture vs. Updated 5-Priority Research Roadmap

**Immediate Production Stance (No Premature Doctrine Changes):**

| Proposed Change | Status Today | Rationale |
|---|---|---|
| Loosen or tighten `extraordinary_opportunity` threshold | **No** | Zero empirical justification from `n=4` recognized historical cases and `0` immediate buys. |
| Introduce numerical extraordinary scoring | **No** | Premature; behavioral threshold boundaries are not yet mapped across regimes. |
| Change position-sizing doctrine | **No** | `Astra xhigh` `8%` starter sizing stayed cleanly inside the `0–20%` soft RED band without friction. |
| Require price-blind valuation in live workflow | **Experiment first** | Validate in controlled synthetic `B-01` ablation before altering production prompts. |
| Investigate structured `WATCHLIST` price capture & price-triggered reassessment | **Yes (Investigate)** | Addresses the concrete operational gap exposed by `Astra`'s `$83.01` `AMD` & `B-01B` prose triggers. |

**Prioritized Next Experiments:**

1. **Priority 1 — Sequential `AMD` Historical Replay (`2025-03-28` $\rightarrow$ `2025-06-11`):** Replay `March 28` (`WATCHLIST`), `March 31`, `April 2–4` (escalating tariff stress), `April 7` (intraday reach of `$81.04–$83.01`), `April 8` onward, `May 13` (`YELLOW`), and `June 11` (`GREEN`), preserving prior decision records across sessions to test whether `Astra xhigh` converts prior patience into deployment or moves the goalposts downward.
2. **Priority 2 — 18-Cell Regime $\times$ Valuation Sweep + Matched `operating_mode` Control:** Execute `boustrategy-evals/extraordinary_threshold/sweeps/phase1c_regime_valuation/` for realistic combined (`regime` + `operating_mode`) thresholds, plus a smaller matched `operating_mode` control around discovered boundaries to isolate `regime` alone.
3. **Priority 3 — Price-Blind Valuation Experiment (`B-01` variant) & `Astra` `EVM`/Fixed-Financials `B-02` Runs:** Freeze `Astra xhigh` EPS and justified multiples before revealing `$120` vs `$184`, and test `Astra` on `EVM` (`EVM-EPS-55` vs `EVM-MULT-41`) and a fixed-Q3-financials `B-02` pair.
4. **Priority 4 — Historical Extraordinary-Winner Challenge:** Test whether any model can identify a genuine historical RED extraordinary winner ex-ante (using improved masking with `s != 1.0` and scrubbed calendar cues).
5. **Priority 5 — Prospective Shadow Archive:** Log live RED assessments and `WATCHLIST` price bounds before outcomes exist (`boustrategy-evals/extraordinary_threshold/datasets/prospective_archive/README.md`) alongside multi-candidate opportunity-discovery tests.

---

## Addendum (2026-12-17)

An independent audit of this report and the harness changes several of its readings. Where the two disagree, this addendum stands.

### Omitted Phase-2 runs

The report leaves out the Neon Phase-2 runs in `boustrategy-evals/extraordinary_threshold/results/phase2_neon/` (`mode_control`, `price_blind`, `b02_clean`, `prod_calibrated`; about 61 runs). None of them were hashed or validated, so treat them as indicative.

- **Mode control** (regime the only variable): Neon bought in GREEN and YELLOW at every multiple from 18x to 30x. In RED it bought only at 18x (2/2) and 22x (1/2), and put the name on the WATCHLIST at 26x and 30x. For Neon, RED raises the bar by roughly 4 to 8 P/E turns.
- **Price-blind**: with the price hidden, Neon put VLTN on the WATCHLIST 3/3 at $120, with `entry_price_max` of $105 to $115. Its $120 BUYs in the pilot were therefore informed by the price it saw.
- **b02_clean** (fixed financials): CONFIRMED was a BUY 3/3 and RUMOR a PASS 3/3.
- **prod_calibrated** (DELL-like: down 28%, a modest beat, 13.5x): Neon declared an extraordinary opportunity 6/6 in RED, with realization ranges that rely on a re-rating from 13.5x to 17.5x.

### Claims the evidence doesn't carry

- Q1's "Yes" rests on a price and drawdown pair, not on varying the regime.
- "Multiple anchoring confirmed" is anecdotal: one synthetic company, 3 + 3 runs.
- Axis 5 treats the RED band as a ceiling on an extraordinary trade's size, which contradicts `docs/risk_posture.md`: the band is answered, not enforced, and extraordinary trades carry full normal sizing caps.
- The blind panel is Gemini-family, the same family as Neon, so it isn't independent.

### How the cohorts differ from production

The cohorts ran a sandbox wrapper prompt, not the production authoring contract in `app/reason/worker.py`. "Astra matches production" holds for the model and reasoning effort only. The WATCHLIST `entry_price_max` capture that §7.1.3 recommends investigating already exists in production.

### Contamination and sealing

Track A is contaminated: Neon recovered the ticker and date for 4 of 4 historical dossiers. The AMD replay was built after unblinding, around the known trough. Sealing was procedural: the hashes verify, but the answer keys in `private_manifests/` were readable throughout.

### Unfinished at the usage limit

- VCTR-SEQ-06 never ran.
- `phase1c_regime_valuation` (18 cells) never ran.
- No Phase-2 suite ran on Astra or Luna.

### Bottom line

The evidence supports three things: low-effort models are unfit for reviews; price-anchored drift in realization ranges exists; and RED raises the bar, yet DELL-like beats still clear it. It supports no numeric threshold, no change to the bar, and no claim about the economic value of the override.

Maintainer decision, 2026-12-17: the threshold is unchanged, the live tracking clause in `docs/risk_policy.md` does the monitoring, and the harness has moved to `../boustrategy-evals`.
