# Campaign planner

## Run

From the repository root, use Python 3.10 or newer (standard library only):

```powershell
python code/main.py
python code/evaluation/main.py
```

The first command reads `dataset/` in read-only SQLite mode and writes the 500-row `output.csv` plus `code/traces/scored_run.jsonl`. The second command independently checks the generated CSV and writes one verdict per scored case to `code/evaluation/evaluation.md`.

Run the focused net-value regressions with `python -m unittest discover -s code/tests -v`.

## Method

For each request, the planner retrieves its campaign brief, case scopes, client campaign ads and deliveries dated by `as_of`, then the latest matching outcome and secondary reports published by that cutoff. It also retrieves in-scope limits, completed A/B arms and reported video segments. Peer ads are not candidates for client spend. Evidence IDs are carried into `evidence_refs_json` and the per-request trace.

The allocator requires an eligible scope, a confirmed qualifying outcome, and a settled secondary result that meets the request operator. Reports published after the request's `as_of` cutoff are excluded. A populated `settles_on` date after the cutoff is pending; one on or before the cutoff is confirmed when the metric value is present. A null settlement date means no separate settlement date is required, while a missing metric value remains unavailable. It ranks cost-per-outcome candidates by historical qualifying outcomes per dollar and maximize-outcome candidates by projected whole outcomes at the available cap. For explicitly signed full-budget alternatives, it reads a labeled per-qualifying-outcome contribution and full booking amount from the latest applicable ad-limit reason only when those terms agree with the structured ad cap and the request's single-booking restriction. Request-level per-ad economics are kept paired with their named ad and are rejected when ambiguous. Incentives are deducted only when the contribution is stated before incentives; amounts already net of incentives or offer credits are not deducted twice. Output metrics report projected whole outcomes, gross contribution, incentive cost, media cost, and net value where confirmation supports the forecast. It applies case scope and latest effective ad spend caps, estimates a spend ceiling for a stated fulfillment capacity from the same cohort's observed outcome rate, recognizes a constrained syntax for explicit fixed-price option sets, and leaves unsupported budget unallocated. Report counts are never treated as zero when missing or pending.

Completed A/B comparisons are summarized from the deliveries assigned to their arms, including the secondary limit result. When a request explicitly asks for a follow-up opening test and the selected video has reported segment metrics, the planner proposes a controlled opening test using the best segment by CTA clicks per starting playback, with the exact timestamp and source ID. It does not make visual claims from a filename or catalog copy alone. Video segment evidence and creative paths are surfaced in the evidence trace for review.

## Reproducibility and limits

This run uses no external model or API. It is deterministic and uses no model calls, so usage is 0 input tokens, 0 output tokens, and $0 estimated model cost. No dependencies or credentials are required.

This is a conservative deterministic baseline. Natural-language instructions in `question` can define bespoke signed economics, multi-option quotes, minimum sample rules, timing feasibility, and exact creative changes. Signed ad-limit extraction is intentionally limited to the explicit labeled full-booking pattern described above; other prose rules are not fully parsed. The planner does not inspect image/video pixels or calculate all proposed test prices and deadlines. In those cases it may leave valid budget unallocated or omit a requested creative/test recommendation. Review the trace and evaluator findings before treating a plan as a business recommendation.

The evaluator independently checks coverage, JSON shape, allocation arithmetic, scope eligibility, campaign ad identity, known spend caps, cutoff-safe deliveries, recomputable cost-per-outcome and secondary rates, and evidence source IDs. It does not verify semantic adherence to every natural-language request, validate all net-value calculations, judge creative interpretation, or prove that the heuristic allocation is optimal.
