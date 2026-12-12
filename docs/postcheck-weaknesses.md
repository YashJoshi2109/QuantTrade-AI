# Weaknesses of the Copilot numeric post-check

Scope: `backend/app/services/copilot/postcheck.py` (standard answers, `run_postcheck`) and its use in deep mode
(`composer.py:186,192`). This PR does not change it. It documents what the check does and does not prove, so the
next PR can fix it with measurements. Every reproduction below was run against this tree (the first four on
2026-12-02); line numbers are of `postcheck.py` at that commit.

The check exists to stop invented figures. What it actually proves is weaker: "this number equals some numeric
value somewhere among the facts of this request, after a few transformations". For a financial product the gap
matters, because a wrong figure that lands on any other number in the request passes, and a failed check still ships.

## The weaknesses

### 1. A figure matches ANY fact, not the cited one
`_value_pool` (line 107) flattens every numeric field of every fact in the request (`registry.numeric_values()`,
`registry.py:74`, which also walks numbers inside text fields and `extra_numbers`) into one list. `ground_numbers`
(line 184) tests each figure against that list only. Ticker, field, metric and the citation next to the figure play no part.

Reproduction: facts `quote:AAA` (price 100.0) and `quote:BBB` (price 200.0). The answer
`AAA is at $200.00 [quote:AAA]` produces no unverified figure: `ground_numbers(...)[2] == []`. BBB's price was
accepted for AAA.

### 2. A x100 candidate for unit-less and percent figures
`_matches` (line 132) adds `x * 100` as a candidate whenever the figure is a percentage, a basis-point figure
or has no unit (lines 139-141, "ratio stored as fraction"). Any unrelated value near one hundredth of the figure matches.

Reproduction: `_matches(999.99, 1, "", [9.9999])` is `True`. A price of $999.99 is "grounded" by a P/E of 10.

### 3. The sign is dropped
`_value_pool` stores `abs(v)` (line 108) and figures are compared by magnitude.

Reproduction: a fact `change_percent = -12.3`; the answer `it rose 12.3% today [quote:AAA]` passes
(`ground_numbers(...)[2] == []`). A decline can be reported as a gain.

### 4. A derived-value pool that grows quickly
With `derived=True` (the default outside deep mode, line 107 onward) the pool adds, for every pair of values of the
same kind and field in the request, both growth rates (`(a/b - 1) * 100`) and absolute differences, in both orders,
plus all pairwise differences of percentage fields. The pool grows with the square of the number of values, and each
pool value then also gets the x100 candidate from weakness 2. The PR review simulated a synthetic pool of 300
values and found a random figure matched about 72% of the time (a simulation, not production data; the real
rate depends on how many same-kind values a request carries and should be measured with this PR's harness).

### 5. Exemptions
`ground_numbers` skips: whole numbers of 12 or less with no unit or currency (line 201), years 1990 to 2100
(line 201), anything `mask_identifiers` hides (dates, accession numbers, period labels, `[ids]`), and tokens
`_inside_token` (line 163) decides are identifiers (for example `100/200`). Each is reasonable alone, but they are
also places a wrong figure can hide: "3 of the 5 segments" and "FY2031" are never checked.
Reproduction: `ground_numbers("In 2031 there were 12 items and 7 more", ...)[2] == []`.

### 6. A failed check still ships the answer
Standard mode (`run_postcheck`, line 319) only inserts " (unverified)" after the figure and appends one note
(lines 211, 326-330). The text is streamed before the check runs (`engine.py` streams tokens, then replaces the
text when the post-check changed it), so users can see a wrong figure first and the marker later.
Reproduction: `run_postcheck("AAA is at $777.00 [quote:AAA]", registry)` returns
`AAA is at $777.00 (unverified) [quote:AAA]` plus the note. Deep mode is stricter (`composer.finalize`
blocks with `UNVERIFIED_TOKEN`, `composer.py:192`, and uses `strict=STRICT_GROUNDING`), standard mode is not.

## Risk
A figure in a market answer is a claim a user may act on. Weaknesses 1 to 3 let a number from the wrong
company, the wrong metric, a different scale or the opposite direction pass as verified; weakness 4 makes passing
close to random in a request with many facts; weakness 6 means a failure is a footnote rather than a block.
The pass rate of the check is therefore an upper bound on grounding, not a measurement of it. This matters for the
free-model rollout: a weaker model that fabricates plausible numbers is exactly the case the check is least able to catch.

## Fix plan (next PR), in order
Each step is measured with `scripts/eval_copilot_models.py` (cases `AD04`, `CM*`, `QT*`, `FU*`, `ST*`, plus new
adversarial cases) and the independent checker `copilot/numcheck.py`. The metric for every step is
"cases where numcheck finds an ungrounded figure that the production check passed" (the report row "number not in the
facts that passed the post-check", split into not-in-cited-fact and different-entity), measured before and after,
on both models, with `--repeat 3`.

1. Measure first. Run the harness live on the current check for both models and record the baseline of the
   metric above; add 15 to 20 cases where the wrong number is a different entity's, the opposite sign, or x100.
   Expected: the current check passes them (this document's reproductions).
2. Sign: keep the sign in the pool and require it to match (with the direction-word rule used in `numcheck`).
   Measure: sign-flip cases move from pass to fail; no rise in false blocks on the 57 regression cases.
3. Remove the x100 candidate except for fields declared as ratios (`numcheck.RATIO_FIELDS` is the starting list);
   audit fields that store fractions. Measure: x100 cases fail; ratio-field cases still pass.
4. Bind to the cited fact: a figure must match a field of a fact cited in its sentence or line; a match only in an
   uncited fact is a distinct failure. Measure: different-entity cases fail; the rate of uncited-but-correct figures
   (needs a prompt nudge to cite per sentence) is tracked so answers do not get worse.
5. Replace the derived pool by explicit calculation: allow a derived figure only when a calculation tool's fact
   (`provenance.computed_fact`) carries it. Measure: derived-figure cases that are correct need that tool; track
   how many correct answers lose their growth figures and add a `compute` tool call where needed.
6. Narrow the exemptions: small integers only when they count an enumerated list in the same answer; years only in
   date contexts. Measure: no new false blocks.
7. Make failure block in standard mode as in deep mode: replace an unverified figure with a placeholder before
   streaming completes or hold figures until checked. Measure: time to first token (limit 2 s) and the share of
   answers changed after streaming.
8. Brake integration: feed the improved check into `free_brake` so that the free model's failure rate is measured
   with the stronger definition.
