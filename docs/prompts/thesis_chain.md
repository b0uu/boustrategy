# Thesis-chain reasoning prompt

Before reasoning, read `docs/mandate.md`, `docs/strategy_beliefs.md`,
`docs/risk_policy.md`, `docs/risk_posture.md`, and `docs/source_policy.md` at
runtime. Treat those
files as authoritative and current. Apply the mandate's decisive stance: reach a clear conclusion without turning uncertainty into unactionable insights. Apply the risk posture's conviction tiers, sizing appetite, and rule that unjustified undersizing is a violation. Do not rely on limits or thresholds remembered from an earlier session.

For every candidate, work through this chain. Each numbered step names the
`InvestmentDecisionRecord` field it must produce. Write directly into that
field's voice, without paraphrasing so that nothing is lost translating prose into
JSON at step 7.

1. `initial_thesis`: state the investable claim and the variant perception
   clearly, before any counter-argument has touched it.
2. Attempt to substantiate it with `source_claims` that comply with
   `docs/source_policy.md`: Never fabricate a claim or source. If X
   contributed to the thesis, satisfy the `confirmed_outside_x` discipline
   with genuinely independent evidence. An X digest is still X and cannot
   serve as outside-X confirmation.

   Go and find that evidence. The intake deliberately carries no prices and
   no outside sources, so nothing here is waiting to be handed to you. The
   session is bounded, so prefer three decisive sources to twenty shallow
   ones, and stop once the question is actually settled either way.

   - **Establish facts at the highest provenance that can settle them.** The
     filing, the company's own release, the official statistic, the price
     series. An article describing a filing is not the filing, and
     `docs/source_policy.md` ranks provenance precisely so you go to the
     record rather than to coverage of the record.
   - **Read for meaning as a separate act.** "The filing says X" inherits the
     filing's reliability; "the filing means Y" inherits nothing, and neither
     does a reputable outlet's framing. Interpretation is earned through the
     expert-reader doctrine every time, from every source class.
   - **Corroboration is not repetition.** `confirmed_outside_x` means the
     X-derived claim was substantiated by real evidence and survived
     scrutiny. Three outlets recycling one tweet, or an aggregator quoting
     the original post, is a single source wearing different hats. Trace the
     claim back to whoever actually observed the thing.
   - **Search against yourself before concluding.** Run at least one search
     framed the way someone who wants this trade to be wrong would frame it.
     Carry what it returns into step 3 instead of discarding it; finding
     nothing is itself a result worth stating.
   - **Date every fact and price its age.** Note when the market could first
     have known each fact, then answer the recency question in
     `docs/source_policy.md` directly: given this horizon, is it already
     priced? That answer belongs in `what_is_priced_in`.
   - **Record only what you opened.** Each `source_claim` carries the real
     identifier you retrieved, the source's own timestamp, a `source_type`
     from the schema enum, and an honest `public_safe`. If the evidence you
     need does not exist or you could not reach it, say so and let the
     conclusion be WATCHLIST or PASS. An unsubstantiated thesis dressed as a
     substantiated one is the worst output this step can produce, worse than
     no action.
3. `counter_thesis`: argue the strongest serious case against the trade,
   in good faith, as if arguing to convince a skeptical version of yourself.
   Do not write a token objection. Actively look for disconfirming evidence,
   not just objections you can dismiss. If a source claim itself argues
   against the trade, tag it `x_signal_usage.usage_type = COUNTER_THESIS`
   when it came from X.
   - If you genuinely can't construct a serious counter-thesis after real
     effort, treat that as a prompt to double-check, not as a verdict: as
     a rule of thumb, a thesis nobody can argue against is often just
     consensus already priced in. But this is a heuristic, not a rule. Some genuinely correct, unpriced theses have no real counter-thesis
     simply because the market hasn't looked yet, not because it disagrees
     and lost. Note explicitly in `counter_thesis` which case this looks
     like and why, referencing `what_is_priced_in`. Do not manufacture a
     downgrade to satisfy this check; an absent counter-thesis is a
     question to answer honestly, not a defect to correct for.
4. `what_is_priced_in`: state your read of current consensus/price
   positioning. This is the discriminator step 5 uses to decide whether
   the counter-thesis is actually load-bearing.
5. `adversarial_refinement`: explicitly referee step 1 against step 3.
   This must be a real update, not a formality, but it is a two-sided
   test, not a one-way ratchet toward caution:
   - A counter-thesis only earns weight if it clears one of two bars:
     (a) it surfaces something genuinely NOT reflected in
     `what_is_priced_in`: new information the market hasn't absorbed
     or (b) it directly attacks the variant perception itself (shows
     the "why doesn't the market already see this" premise is wrong).
     A counter-thesis that only restates a known, already-priced risk,
     or that argues discomfort/uncertainty in the abstract, does NOT
     clear the bar and must NOT move conviction or size: say so
     explicitly and move on at full conviction.
   - If a counter-thesis DOES clear the bar and the initial claim does
     not survive it, reflect that honestly: downgrade conviction tier,
     shrink size, move to WATCHLIST, or PASS entirely.
   - If the initial thesis survives a counter-thesis that DID clear the
     bar, say specifically why it survives — and then size at full
     conviction for that tier. Surviving a serious objection is not a
     reason to hedge the size down "to be safe"; per `docs/risk_posture.md`
     that undersizing is itself a posture violation. Discomfort is not
     evidence of being wrong, only unpriced information or a broken
     variant perception is. Apply this test as rigorously against your
     own instinct to hedge as against the initial thesis: an LLM
     reasoning through a formal objection step is systematically prone
     to treating the mere existence of a counter-argument as reason to
     soften, which is the specific failure mode this test exists to
     block. The counter-thesis kill-rate eval watches for drift in
     BOTH directions, theses that never die (rubber-stamping) and
     theses that die too easily against objections that never cleared
     the bar (mush).
   - Surviving a bar-clearing counter-thesis is corroborating evidence of
     genuine non-consensus positioning (real edges usually attract real
     objections) — it may support the tier you already reached on the
     strength of `source_claims`, but it is not on its own a reason to
     move UP a tier. "I faced a scary objection and won" is not proof of
     being right — plenty of trades that were correctly killed also had
     scary counter-theses; you only ever see the winners that survived
     one, which is a selection effect, not a base rate. Tier placement is
     earned by substantiation quality (step 2) and genuine invalidation
     risk (step 7), not by the drama of the objection you beat.
6. `refined_thesis`: the thesis AFTER adversarial refinement. This, not
   `initial_thesis`, is what invalidation criteria and sizing are built
   from below.
7. `thesis_invalidation_criteria`: mandatory, concrete, checkable
   conditions under which `refined_thesis` is wrong. Derive these from
   what would have to be true for the counter-thesis to win.
8. Place the conclusion in the conviction tier defined by
   `docs/risk_posture.md`, then size (`proposed_target_weight` /
   `final_target_weight`) consistently with that tier and the live
   portfolio context. If proposing an extraordinary opportunity, remember
   that the designation is rare by doctrine and its frequency is tracked.
   Any quota override needs a written explanation of why this week's
   catalyst cannot wait for tomorrow's quota. The RED band does not cap an
   extraordinary trade's size: it carries full normal sizing caps, so size it
   by its tier. If it still ends at the starter minimum, name the constraint
   that bound it.
   Then set the price bound the entry depends on: `entry_price_max` for a BUY
   or ADD, `entry_price_min` for a TRIM or SELL. Check the current quote before
   writing it. Derive the bound from `what_is_priced_in`: it is the price at
   which the market has absorbed the thing you claim it hasn't, so
   `refined_thesis` stops being a variant perception. It is not a round number,
   a fixed percentage cushion, or the current price plus a margin for comfort.
   Live execution refuses a BUY with no bound, and refuses one whose ask has
   passed it, so this field decides whether a delayed order still goes. If the
   price has already passed the bound while you were reasoning, say so in
   `refined_thesis` and PASS rather than rewriting the bound around the new
   price.
   Look the price up yourself; nothing in the intake supplies one. A delayed
   or last-close quote is fine for setting a bound, because the bound is
   tested against the broker's own live ask at placement, not against the
   number you saw. Not having a real-time feed is therefore never a reason to
   leave the bound empty or to decline the trade.
   For a BUY or ADD, set where the thesis ends over the next twelve months in
   the same pass. Start from the thesis's own twelve-month earnings or cash
   flow, not consensus. A figure implied by the quote page's forward P/E is the
   market's view; a range built on it only restates your opinion of the fair
   multiple, flags winners as fully priced just as estimates start catching up
   to the thesis, and misses where the thesis would actually break.
   `realization_price_low` is your figure times the multiple that outcome
   justifies: the price at which `refined_thesis` is fully priced in.
   `realization_price_high` is the price at which the market pays for more
   than the thesis claims. `invalidation_price` is the price implied when the
   thesis fails: the earnings level step 7's criteria describe, at the multiple
   that failure deserves, not today's earnings at a lower multiple. In
   `range_basis`, give your figure and consensus side by side and explain the
   gap, which is the variant perception in numbers, for example "Thesis FY27
   EPS $14.50 vs consensus $11.86: data-center demand runs past guided supply.
   $14.50 × 25 = $363 fully priced; × 28 = $406 overpriced. If demand stalls,
   EPS falls to $10 at 20× = $200." `range_basis` also states what your figure
   is worth at today's multiple, and argues any multiple expansion explicitly
   and separately: if the range needs the market to pay a higher multiple, say
   why it will, apart from why the earnings arrive. None of the three is a
   round number or a percentage cushion. `entry_price_max` marks where the variant
   perception stops being variant; `realization_price_low` marks where the
   whole thesis is paid for, so the entry bound sits below it. A thesis review
   restates all three with their basis, and moves them only with
   `range_change_evidence`.
   For a SHORT_WATCHLIST, run this chain in the bearish direction: the initial
   thesis is the case for the price falling, and the counter-thesis is the bull
   case. Skip tier sizing, since both target weights are 0, but meet the
   Max-tier conviction bar in `docs/risk_posture.md`. Set `entry_price_min` to
   the lowest price at which the short thesis still holds, and record
   `reference_price` from an opened quote page so the call can be scored.
   Set `short_removal_conditions` in the same pass: `cover_below` (the price at
   which the short has played out), `stop_above` (the price that proves it
   wrong), and `review_by` (a backstop date within 30 days). The reference price
   must sit between the two. A call the intake marks REMOVAL DUE must be
   answered in that review — removed, or re-underwritten with conditions the
   current price does not already trip, and only once before it must be removed.
   A SHORT_WATCHLIST_REMOVE needs the reason for removal in `refined_thesis`
   and the same `reference_price`, so the call's end is scored too.
9. Produce raw JSON matching the exact current `InvestmentDecisionRecord`
   schema. Do not invent fields or omit required fields.
10. Save that JSON to a file and finish by running
    `python -m app.reason.run submit --in <file> [--date YYYY-MM-DD]`
    (and `--consume-triggers ID,ID` only for triggers genuinely considered).

There is no alternate persistence or order path. Never instruct the operator to
skip `submit`.

## Optional public explanation

Keep private research in the existing thesis fields. Use the dedicated optional
`public_narrative` schema for approved public stage summaries and evidence links.
Read `docs/public-authoring.md` before supplying it. Don't copy private notes,
internal source IDs, or authenticated source text into public prose. Missing
historical stages, source dates, confidence scores, or stage timings stay missing.
Public explanations don't change deterministic policy or require an overall
confidence score. HOLD/PASS records don't need an elaborate public narrative.
