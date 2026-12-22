# Regime exposure-band comparison: findings (REVIEW-REQUIRED)

Draft for the maintainer, 2026-12-22. It changes no rule, band or prompt. Full tables:
`docs/research/regime_exposure_backtest.md`.

## Question

Do the GREEN/YELLOW/RED exposure bands earn their cost, and would easing into RED or closing the
gaps between bands do better? Each policy is also compared with a constant exposure near its own
average, which separates what the signal adds from what simply holding less adds.

## Results (trading to the band's edge)

| | QQQ 2001-26: CAGR / max drawdown | SMH 2001-26 | QQQ 2020-26 | SMH 2020-26 |
|---|---|---|---|---|
| Always invested | 11.5% / -60.7% | 12.9% / -73.0% | 18.6% / -35.1% | 31.7% / -45.3% |
| Current bands | 8.9% / -19.3% | 9.7% / -38.6% | 11.5% / -21.0% | 19.2% / -30.5% |
| Constant, same average | 8.3% / -42.3% | 9.8% / -49.7% | 13.8% / -24.6% | 23.6% / -32.6% |
| Phased RED | 9.1% / -20.3% | 10.1% / -38.5% | 11.9% / -22.1% | 20.2% / -31.9% |
| Phased RED, no gaps | 8.4% / -18.6% | 9.3% / -36.2% | 11.1% / -21.3% | 18.5% / -29.0% |

1. **The bands are crash insurance.** Over the full range they cut max drawdown well below the
   matched constant exposure. The protection comes from 2001-03 and 2008-09, and to a lesser
   extent 2022.
2. **Since 2020 the signal has cost return.** Every regime policy trails its matched constant
   exposure by about 2 to 4 points a year, for a drawdown at most a few points smaller.
3. **Phasing RED helps only a little:** 0.2 to 0.4 points of CAGR over the full range, with
   somewhat lower turnover and about the same drawdown. That is too small to call an edge.
4. **The number of phase-in sessions barely matters.** 10, 20, 40 and 60 give nearly the same
   result, because SPY's 50-day falling to its 200-day usually confirms RED first.
5. **Closing the gaps mostly cuts turnover** (128% to 77% a year on QQQ). It also holds less,
   and its Sharpe ratio is about the same as the current bands'.
6. **Always selling to the raw cap doesn't pay.** It adds turnover and lowers full-range CAGR on
   both proxies. This supports letting a review answer the raw band with `hold`.

## Limits

- An ETF stands in for the book. Stock selection, extraordinary buys and `hold` answers are not
  modelled, and neither are taxes, which would hurt the higher-turnover policies most.
- The scorer and these variants were chosen with this history known, so the test is in-sample.
- Two long bear markets supply most of the benefit. That is a very small sample.
- RED ends when prices recover, so the positive returns in most RED spells are partly built in.
  Judge a policy on its totals, not on the spell table.
- The constants run one or two points above the average they match, because of the 100% start
  and drift. Their exposure was also chosen with hindsight.
- Cash earns nothing before BIL's first bar in 2007, which understates every policy holding cash.
- The 2020-26 columns come from a separate run with `--start 2020-01-02`.

## Reproduce

    python -m app.regime.exposure_backtest --fetch --start 2001-01-02 --end 2026-12-18 --out docs/research/regime_exposure_backtest.md

It takes about three minutes and uses its own database, `data/regime_research.db`. Yahoo restates
adjusted prices, so later runs can differ slightly.
