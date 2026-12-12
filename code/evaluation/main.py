#!/usr/bin/env python3
"""Independent structural and evidence checks for the generated campaign CSV."""
from __future__ import annotations

import csv
import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

CODE = Path(__file__).resolve().parent.parent
ROOT = CODE.parent
DATA = ROOT / "dataset"
OUT = ROOT / "output.csv"
REPORT = CODE / "evaluation" / "evaluation.md"
HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def ro(db: str) -> sqlite3.Connection:
    p = (DATA / db).resolve()
    c = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def load_inputs() -> tuple[list[dict[str, str]], dict[str, sqlite3.Connection]]:
    with (DATA / "marketing_requests.csv").open(encoding="utf-8-sig", newline="") as f:
        reqs = list(csv.DictReader(f))
    db = {"scopes": ro("case_scopes.sqlite"), "ads": ro("ads.sqlite"),
          "delivery": ro("delivery_report.sqlite"), "outcomes": ro("outcome_reports.sqlite"),
          "secondary": ro("secondary_reports.sqlite"), "limits": ro("ad_limits.sqlite"),
          "ab": ro("ab_tests.sqlite"), "video": ro("video_segment_metrics.sqlite")}
    return reqs, db


def fetch(c: sqlite3.Connection, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in c.execute(sql, args)]


def decode_array(cell: str, label: str, issues: list[str]) -> list[dict[str, Any]]:
    try:
        val = json.loads(cell)
        if not isinstance(val, list) or any(not isinstance(x, dict) for x in val):
            issues.append(f"{label} must be a JSON array of objects")
            return []
        return val
    except Exception as ex:
        issues.append(f"{label} is invalid JSON ({ex})")
        return []


def evaluate_case(req: dict[str, str], row: dict[str, str], db: dict[str, sqlite3.Connection], catalog: dict[str, dict[str, Any]]) -> list[str]:
    issues: list[str] = []
    json_fields = ["allocations_json", "decision_metrics_json", "creative_recommendations_json", "comparisons_json", "evidence_refs_json"]
    arrays = {k: decode_array(row.get(k, ""), k, issues) for k in json_fields}
    budget = float(req["budget_usd"])
    try:
        unallocated = float(row["unallocated_budget_usd"])
    except Exception:
        issues.append("unallocated_budget_usd is not numeric")
        unallocated = 0.0
    allocations = arrays["allocations_json"]
    if any(float(a.get("allocation_usd", 0) or 0) <= 0 for a in allocations):
        issues.append("allocation amount must be positive")
    spent = sum(float(a.get("allocation_usd", 0) or 0) for a in allocations)
    if abs(spent + unallocated - budget) > .011:
        issues.append(f"budget does not reconcile: allocated {spent:.2f} + unallocated {unallocated:.2f} != {budget:.2f}")
    if spent > budget + .011 or unallocated < -.011:
        issues.append("request budget exceeded")

    scopes = {x["scope_id"]: x for x in fetch(db["scopes"], "SELECT * FROM case_scopes WHERE case_id=?", (req["case_id"],))}
    delivered = fetch(db["delivery"], "SELECT * FROM delivery_report WHERE delivery_date<=?", (req["as_of"],))
    bypair: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for d in delivered:
        bypair[(d["scope_id"], d["ad_id"])].append(d)
    limits = fetch(db["limits"], "SELECT * FROM ad_limits WHERE reported_on<=? AND effective_on<=? ORDER BY reported_on,limit_id", (req["as_of"], req["as_of"]))
    lim_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for x in limits:
        lim_by_pair[(x["scope_id"], x["ad_id"])].append(x)
    for a in allocations:
        sid = (a.get("scope") or {}).get("scope_id")
        adid = a.get("ad_variant_id")
        if sid not in scopes:
            issues.append(f"allocation uses non-case scope {sid}")
            continue
        scope = scopes[sid]
        if scope["eligible"] != 1:
            issues.append(f"allocation uses ineligible scope {sid}")
        ad = catalog.get(adid)
        if not ad or ad["campaign_id"] != req["campaign_id"] or ad["ad_source"] != "campaign":
            issues.append(f"allocation uses non-client or unknown ad {adid}")
        if not bypair.get((sid, adid)):
            issues.append(f"no delivery evidence for ({sid}, {adid}) by cutoff")
        amount = float(a.get("allocation_usd", 0) or 0)
        cap = float(scope["max_spend_usd"] or 0)
        applicable = lim_by_pair.get((sid, adid), [])
        if applicable:
            last = applicable[-1]
            if last["max_spend_usd"] is not None:
                cap = min(cap, float(last["max_spend_usd"]))
        if amount > cap + .011:
            issues.append(f"allocation ${amount:.2f} exceeds scope/ad spend cap ${cap:.2f}")

    # Scope caps and ad caps constrain the total across duplicate allocation
    # entries, not merely each individual line.
    by_scope: dict[str, float] = defaultdict(float)
    by_pair: dict[tuple[str, str], float] = defaultdict(float)
    for a in allocations:
        sid = (a.get("scope") or {}).get("scope_id")
        adid = a.get("ad_variant_id")
        by_scope[sid] += float(a.get("allocation_usd", 0) or 0)
        by_pair[(sid, adid)] += float(a.get("allocation_usd", 0) or 0)
    for sid, amount in by_scope.items():
        if sid in scopes and scopes[sid]["max_spend_usd"] is not None and amount > float(scopes[sid]["max_spend_usd"]) + .011:
            issues.append(f"total allocation to {sid} exceeds its shared scope cap")
    for (sid, adid), amount in by_pair.items():
        relevant = lim_by_pair.get((sid, adid), [])
        if relevant and relevant[-1]["max_spend_usd"] is not None and amount > float(relevant[-1]["max_spend_usd"]) + .011:
            issues.append(f"total allocation to ({sid}, {adid}) exceeds its latest ad cap")

    # Reconstruct outcome and secondary values independently for each emitted
    # metric item, using the latest report per delivery by the request cutoff.
    metric_items = arrays["decision_metrics_json"]
    for m in metric_items:
        sid = (m.get("scope") or {}).get("scope_id")
        adid = m.get("ad_variant_id")
        ds = bypair.get((sid, adid), [])
        o_rows, s_rows = [], []
        for d in ds:
            outs = fetch(db["outcomes"], "SELECT * FROM outcome_reports WHERE delivery_id=? AND event=? AND reported_on<=? ORDER BY reported_on,report_id", (d["delivery_id"], req["success_event"], req["as_of"]))
            secs = fetch(db["secondary"], "SELECT * FROM secondary_reports WHERE delivery_id=? AND metric=? AND reported_on<=? ORDER BY reported_on,report_id", (d["delivery_id"], req["secondary_metric"], req["as_of"]))
            if outs: o_rows.append(outs[-1])
            if secs: s_rows.append(secs[-1])
        primary = m.get("primary") or {}
        if o_rows and all(x.get("count") is not None for x in o_rows):
            n = sum(int(x["count"]) for x in o_rows)
            expected_unavailable = ((req["objective"] == "cost_per_outcome" and n == 0) or
                                    (req["objective"] == "net_value" and primary.get("value") is None))
            valid_statuses = ("unavailable",) if expected_unavailable else ("confirmed", "partial_window")
            if primary.get("status") not in valid_statuses:
                issues.append(f"{adid}/{sid}: primary status conflicts with settled report rows")
            if req["objective"] == "cost_per_outcome" and n > 0:
                historical_spend = sum(float(d["spend_usd"] or 0) for d in ds)
                expected = historical_spend / n
                if primary.get("name") == "cost_per_outcome" and primary.get("status") == "confirmed" and primary.get("value") is not None and abs(float(primary["value"]) - expected) > .02:
                    issues.append(f"{adid}/{sid}: cost per outcome does not recompute from delivery spend/outcome count")
        secondary = m.get("secondary") or {}
        if s_rows and all(x.get("numerator") is not None and x.get("denominator") is not None for x in s_rows):
            num = sum(int(x["numerator"]) for x in s_rows)
            den = sum(int(x["denominator"]) for x in s_rows)
            if den > 0:
                expected = 100 * num / den
                if secondary.get("value") is not None and abs(float(secondary["value"]) - expected) > .02:
                    issues.append(f"{adid}/{sid}: secondary rate does not recompute from counts")
                op = req["secondary_operator"]
                limit = float(req["secondary_limit_pct"])
                should_pass = expected <= limit if op == "<=" else expected >= limit
                if secondary.get("meets_limit") is not None and bool(secondary["meets_limit"]) != should_pass:
                    issues.append(f"{adid}/{sid}: secondary meets_limit flag disagrees with request operator")

    # Verify every explicit source ID is known in one of the challenge tables or
    # is the request's case ID. This checks trace integrity, not truth of prose.
    known = {req["case_id"]}
    source_dates: dict[str, str] = {}
    for db_name, table, col in [("scopes", "case_scopes", "scope_id"), ("ads", "ads", "ad_id"),
                                ("delivery", "delivery_report", "delivery_id"), ("outcomes", "outcome_reports", "report_id"),
                                ("secondary", "secondary_reports", "report_id"), ("limits", "ad_limits", "limit_id"),
                                ("ab", "ab_tests", "comparison_id"), ("video", "video_segment_metrics", "segment_report_id")]:
        known.update(x[0] for x in db[db_name].execute(f"SELECT DISTINCT {col} FROM {table}"))
    for table, col, datecol, dbname in [
        ("outcome_reports", "report_id", "reported_on", "outcomes"),
        ("secondary_reports", "report_id", "reported_on", "secondary"),
        ("ad_limits", "limit_id", "reported_on", "limits"),
        ("ab_tests", "comparison_id", "reported_on", "ab"),
        ("video_segment_metrics", "segment_report_id", "reported_on", "video"),
    ]:
        for item in db[dbname].execute(f"SELECT {col},{datecol} FROM {table}"):
            source_dates[item[0]] = item[1]
    for ref in arrays["evidence_refs_json"]:
        if ref.get("source_id") not in known:
            issues.append(f"unknown evidence source ID {ref.get('source_id')}")
        elif ref.get("source_id") in source_dates and source_dates[ref["source_id"]] > req["as_of"]:
            issues.append(f"future evidence citation {ref.get('source_id')} after as_of")

    return list(dict.fromkeys(issues))


def main() -> int:
    requests, db = load_inputs()
    with OUT.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        header = reader.fieldnames
        rows = list(reader)
    case_req = {r["case_id"]: r for r in requests}
    catalog = {r["ad_id"]: dict(r) for r in db["ads"].execute("SELECT * FROM ads")}
    global_issues = []
    if header != HEADER:
        global_issues.append(f"header mismatch: {header}")
    counts: dict[str, int] = defaultdict(int)
    for row in rows:
        counts[row.get("case_id", "")] += 1
    missing = sorted(set(case_req) - set(counts))
    extra = sorted(set(counts) - set(case_req))
    dupes = sorted(k for k, v in counts.items() if v != 1)
    if len(rows) != len(requests): global_issues.append(f"row count {len(rows)} != request count {len(requests)}")
    if missing: global_issues.append(f"missing case IDs: {missing[:8]}")
    if extra: global_issues.append(f"unexpected case IDs: {extra[:8]}")
    if dupes: global_issues.append(f"case IDs with duplicate rows: {dupes[:8]}")
    verdicts = []
    for row in rows:
        cid = row.get("case_id", "")
        if cid not in case_req:
            continue
        issues = evaluate_case(case_req[cid], row, db, catalog)
        verdicts.append((cid, issues))
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    with REPORT.open("w", encoding="utf-8", newline="\n") as f:
        f.write("# Full-run evaluator verdicts\n\n")
        f.write("Checks cover request coverage, JSON structure, budget reconciliation, eligibility, campaign ad identity, historical spend caps, cutoff-safe delivery evidence, cost-per-outcome and secondary-rate reconstruction, and source-ID validity. These deterministic checks do not judge every natural-language instruction or certify that creative content was visually interpreted.\n\n")
        if global_issues:
            f.write("## Run-level issues\n\n")
            for issue in global_issues: f.write(f"- FAIL: {issue}\n")
            f.write("\n")
        f.write("## Per-case verdicts\n\n")
        failures = 0
        for cid, issues in verdicts:
            if issues:
                failures += 1
                f.write(f"- **{cid}: REVIEW** — " + "; ".join(issues) + "\n")
            else:
                f.write(f"- **{cid}: PASS** — schema, budget, eligibility, evidence links, and recomputable metrics satisfy implemented checks.\n")
        f.write(f"\nCases reviewed: {len(verdicts)}. Cases requiring review: {failures}.\n")
    for c in db.values(): c.close()
    print(f"Evaluated {len(verdicts)} cases; report: {REPORT}")
    return 1 if global_issues else 0


if __name__ == "__main__":
    sys.exit(main())
