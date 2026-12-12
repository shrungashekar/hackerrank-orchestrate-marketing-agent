#!/usr/bin/env python3
"""Evidence-first, deterministic campaign planner for the December challenge.

The planner uses only the kickoff files. Historical records are filtered at the
request cutoff, linked by their declared IDs, and retained in a JSONL trace.
It deliberately leaves budget unallocated where evidence or economics are not
good enough to support a booking.
"""
from __future__ import annotations

import csv
import json
import math
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "dataset"
OUT_HEADER = [
    "case_id", "allocations_json", "unallocated_budget_usd",
    "decision_metrics_json", "creative_recommendations_json",
    "comparisons_json", "evidence_refs_json", "rationale",
]
DBS = {
    "scopes": "case_scopes.sqlite",
    "ads": "ads.sqlite",
    "delivery": "delivery_report.sqlite",
    "outcomes": "outcome_reports.sqlite",
    "secondary": "secondary_reports.sqlite",
    "limits": "ad_limits.sqlite",
    "ab": "ab_tests.sqlite",
    "video": "video_segment_metrics.sqlite",
}


def connect(name: str) -> sqlite3.Connection:
    path = (DATA / DBS[name]).resolve()
    # mode=ro prevents accidental mutation of kickoff databases.
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def money(value: float) -> float:
    return round(float(value) + 1e-9, 2)


def json_cell(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class EvidenceStore:
    def __init__(self) -> None:
        self.db = {name: connect(name) for name in DBS}
        for conn in self.db.values():
            conn.row_factory = sqlite3.Row
        self.ads = {r["ad_id"]: dict(r) for r in self.db["ads"].execute("SELECT * FROM ads")}
        self.briefs = {
            p.stem: p.read_text(encoding="utf-8")
            for p in (DATA / "campaign_briefs").glob("*.md")
        }

    def query(self, db: str, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db[db].execute(sql, args)]

    def close(self) -> None:
        for conn in self.db.values():
            conn.close()

    def request_evidence(self, req: dict[str, str]) -> dict[str, Any]:
        case_id, campaign_id, cutoff = req["case_id"], req["campaign_id"], req["as_of"]
        scopes = self.query("scopes", "SELECT * FROM case_scopes WHERE case_id=? ORDER BY scope_id", (case_id,))
        deliveries: list[dict[str, Any]] = []
        for scope in scopes:
            ds = self.query(
                "delivery",
                "SELECT * FROM delivery_report WHERE scope_id=? AND delivery_date<=? ORDER BY delivery_date,delivery_id",
                (scope["scope_id"], cutoff),
            )
            for d in ds:
                ad = self.ads.get(d["ad_id"])
                if not ad:
                    continue
                d["ad"] = ad
                # Client deliveries are candidates. Peer records remain reference
                # evidence and cannot be accidentally funded.
                if ad["ad_source"] == "campaign" and ad["campaign_id"] == campaign_id:
                    deliveries.append(d)
        candidate_ids = [d["delivery_id"] for d in deliveries]
        # Questions sometimes cite an archive delivery explicitly. Retrieve it
        # as context, while keeping it outside the eligible allocation set.
        cited_ids = set(re.findall(r"\bdelivery_\d+\b", req["question"]))
        context_deliveries: dict[str, dict[str, Any]] = {}
        for did in cited_ids:
            found = self.query("delivery", "SELECT * FROM delivery_report WHERE delivery_id=? AND delivery_date<=?", (did, cutoff))
            if found:
                d = found[0]
                d["ad"] = self.ads.get(d["ad_id"])
                context_deliveries[did] = d
        seed_ids = sorted(set(candidate_ids) | set(context_deliveries))
        # If a relevant completed comparison includes other deliveries, retrieve
        # all of its visible arms so the finding covers both sides.
        ab = self.query("ab", "SELECT * FROM ab_tests WHERE reported_on<=? ORDER BY comparison_id,arm_id,delivery_id", (cutoff,))
        seed_set = set(seed_ids)
        cmp_ids = {x["comparison_id"] for x in ab if x["delivery_id"] in seed_set}
        ab = [x for x in ab if x["comparison_id"] in cmp_ids]
        compare_ids = {x["delivery_id"] for x in ab}
        for did in compare_ids - seed_set:
            found = self.query("delivery", "SELECT * FROM delivery_report WHERE delivery_id=? AND delivery_date<=?", (did, cutoff))
            if found:
                d = found[0]
                d["ad"] = self.ads.get(d["ad_id"])
                context_deliveries[did] = d
        context_ids = sorted(set(context_deliveries))
        all_ids = sorted(set(candidate_ids) | set(context_ids))
        outcomes = self._latest_reports("outcomes", "outcome_reports", all_ids, "event", req["success_event"], cutoff, "reported_on")
        secondary = self._latest_reports("secondary", "secondary_reports", all_ids, "metric", req["secondary_metric"], cutoff, "reported_on")
        limits = self.query(
            "limits",
            "SELECT * FROM ad_limits WHERE reported_on<=? AND effective_on<=? ORDER BY reported_on,limit_id",
            (cutoff, cutoff),
        )
        limits_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        scope_ids = {s["scope_id"] for s in scopes}
        for lim in limits:
            if lim["scope_id"] in scope_ids:
                limits_by_pair[(lim["scope_id"], lim["ad_id"])].append(lim)
        video = self.query("video", "SELECT * FROM video_segment_metrics WHERE reported_on<=? ORDER BY segment_start_ms", (cutoff,))
        video = [x for x in video if x["delivery_id"] in set(all_ids)]
        return {
            "request": req,
            "brief": self._brief_for_campaign(campaign_id),
            "scopes": scopes,
            "deliveries": deliveries,
            "context_deliveries": list(context_deliveries.values()),
            "outcomes": outcomes,
            "secondary": secondary,
            "limits": limits_by_pair,
            "ab": ab,
            "video": video,
        }

    def _latest_reports(self, db: str, table: str, dids: list[str], key: str,
                        value: str, cutoff: str, datecol: str) -> dict[str, dict[str, Any]]:
        if not dids:
            return {}
        marks = ",".join("?" for _ in dids)
        sql = f"SELECT * FROM {table} WHERE delivery_id IN ({marks}) AND {key}=? AND {datecol}<=? ORDER BY delivery_id,{datecol},report_id"
        result: dict[str, dict[str, Any]] = {}
        for row in self.query(db, sql, (*dids, value, cutoff)):
            result[row["delivery_id"]] = row
        return result

    def _brief_for_campaign(self, campaign_id: str) -> str:
        for text in self.briefs.values():
            if f"`{campaign_id}`" in text:
                return text
        return ""


def report_settlement_status(row: dict[str, Any], cutoff: str) -> str:
    """Classify a report at the publication and settlement cutoffs.

    A NULL settlement date means no separate settlement date is required;
    value completeness is checked by metric_status. A future dated settlement
    remains pending. Reports published after the decision cutoff are unusable.
    """
    reported_on = row.get("reported_on")
    if not reported_on or reported_on > cutoff:
        return "unavailable"
    settles_on = row.get("settles_on")
    if not settles_on:
        return "confirmed"
    return "confirmed" if settles_on <= cutoff else "pending"


def aggregate_settlement_status(rows: list[dict[str, Any]], cutoff: str,
                                complete: bool = True) -> str:
    if not rows:
        return "unavailable"
    states = {report_settlement_status(row, cutoff) for row in rows}
    if not complete:
        states.add("unavailable")
    return next(iter(states)) if len(states) == 1 else "mixed"


def metric_status(rows: list[dict[str, Any]], field: str, exists: bool,
                  complete: bool = True, cutoff: str | None = None) -> str:
    """Return a metric status based on the request cutoff, not report date.

    A published row with no separate settlement date is confirmed when its
    metric value is present. A dated row is confirmed only once its settlement
    date is at or before the cutoff; absent values remain unavailable.
    """
    if not exists or not rows:
        return "unavailable"
    cutoff = cutoff or "0000-00-00"
    states = []
    for row in rows:
        state = report_settlement_status(row, cutoff)
        states.append("unavailable" if state == "confirmed" and row.get(field) is None else state)
    confirmed = sum(state == "confirmed" for state in states)
    if complete and confirmed == len(rows):
        return "confirmed"
    if confirmed:
        return "partial_window"
    if "pending" in states:
        return "pending"
    if "unknown" in states:
        return "unknown"
    return "unavailable"


def report_status_details(rows: list[dict[str, Any]], field: str, cutoff: str) -> list[dict[str, Any]]:
    return [{
        "source_id": row.get("report_id"),
        "publication_status": "published",
        "settlement_status": report_settlement_status(row, cutoff),
        "value_available": row.get(field) is not None,
    } for row in rows]


def signed_unit_terms(question: str) -> dict[str, dict[str, Any]]:
    """Extract signed per-unit economics as explicit value-to-ad pairs.

    Parsing is limited to a signed contribution sentence. Each amount must be
    followed by one ad ID before the next amount, unless the sentence expressly
    says that the same amount applies to both/each named ads. Ambiguous or
    conflicting pairings are omitted rather than propagated to other ads.
    """
    result: dict[str, dict[str, Any]] = {}
    ambiguous: set[str] = set()
    amount_re = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)")
    ad_re = re.compile(r"\bad_\d+\b", re.I)
    sentences = re.split(r"(?<=[.!?])\s+", question)
    for sentence_index, sentence in enumerate(sentences):
        if not (re.search(r"\bsigned\b", sentence, re.I)
                and re.search(r"\bcontribution\b", sentence, re.I)
                and re.search(r"\bper\s+(?:qualifying\s+)?(?:unit|order|outcome|basket)\b", sentence, re.I)):
            continue
        amounts = list(amount_re.finditer(sentence))
        if not amounts:
            continue
        basis = incentive_basis(sentence)
        if (basis == "unspecified" and sentence_index + 1 < len(sentences)
                and re.search(r"\b(?:these|those)\s+amounts?\b", sentences[sentence_index + 1], re.I)):
            basis = incentive_basis(sentences[sentence_index + 1])
        for index, amount in enumerate(amounts):
            end = amounts[index + 1].start() if index + 1 < len(amounts) else len(sentence)
            segment = sentence[amount.end():end]
            ad_ids = list(dict.fromkeys(m.group(0) for m in ad_re.finditer(segment)))
            # Also support the explicit inverse form: "ad_09 ... $22 per unit".
            if not ad_ids:
                start = amounts[index - 1].end() if index else 0
                prefix = sentence[start:amount.start()]
                ad_ids = list(dict.fromkeys(m.group(0) for m in ad_re.finditer(prefix)))
            share = bool(re.search(r"\b(?:both|each|same)\b", segment, re.I))
            if not ad_ids or (len(ad_ids) > 1 and not share):
                ambiguous.update(ad_ids)
                continue
            value = float(amount.group(1).replace(",", ""))
            for current_ad in ad_ids:
                prior = result.get(current_ad)
                if prior and prior["unit_value"] != value:
                    ambiguous.add(current_ad)
                else:
                    result[current_ad] = {
                        "unit_value": value,
                        "incentive_basis": basis,
                    }
    for current_ad in ambiguous:
        result.pop(current_ad, None)
    return result


def incentive_basis(text: str) -> str:
    if re.search(r"\b(?:before|prior to)\b.{0,35}\b(?:incentives?|offer credits?)\b", text, re.I):
        return "before"
    if (re.search(r"\b(?:after|net of|including|inclusive of)\b.{0,35}\b(?:incentives?|offer credits?)\b", text, re.I)
            or re.search(r"\balready reflect\w*\b.{0,50}\boffer credits?\b", text, re.I)):
        return "after"
    return "unspecified"


def signed_unit_value(question: str, ad_id: str) -> float | None:
    """Return only an unambiguous signed value explicitly paired with ad_id."""
    terms = signed_unit_terms(question).get(ad_id)
    return float(terms["unit_value"]) if terms else None


def request_unit_economics(request: dict[str, str], ad_id: str) -> dict[str, Any] | None:
    incentive_text = request.get("incentive_cost_usd", "")
    try:
        request_incentive = float(incentive_text) if incentive_text.strip() else 0.0
    except (TypeError, ValueError):
        return None
    if request.get("outcome_value_usd", "").strip():
        try:
            return {"unit_value": float(request["outcome_value_usd"]),
                    "incentive": request_incentive, "incentive_basis": "request_field"}
        except (TypeError, ValueError):
            return None
    terms = signed_unit_terms(request["question"]).get(ad_id)
    if not terms:
        return None
    basis = terms["incentive_basis"]
    if basis == "after":
        incentive = 0.0
    elif basis == "before" or request_incentive == 0:
        incentive = request_incentive
    else:
        # Never guess whether the request incentive is already in the signed
        # contribution amount.
        return None
    return {"unit_value": terms["unit_value"], "incentive": incentive,
            "incentive_basis": basis}


def extract_signed_booking_terms(reason: str, limit: dict[str, Any],
                                request: dict[str, str], cap: float) -> dict[str, float] | None:
    """Read only an explicitly signed, per-outcome contribution and full block.

    The wording and structured cap must agree. Incidental dollar amounts in a
    reason (for example media caps or historical spend) are never treated as
    contribution without the labeled contribution sentence.
    """
    if not re.search(r"\bsigned\b", reason, re.I):
        return None
    if not re.search(r"full[- ]budget alternatives|full booking|reservations are full", request["question"], re.I):
        return None
    if not re.search(r"at most one|use at most one", request["question"], re.I):
        return None
    amount_match = re.findall(r"\bfull\s+\$\s*([\d,]+(?:\.\d{1,2})?)\s+booking\b", reason, re.I)
    value_match = re.findall(
        r"\bcontribution\s+is\s+\$\s*([\d,]+(?:\.\d{1,2})?)\s+per\s+qualifying\s+(?:order|outcome|unit|basket)\b",
        reason, re.I,
    )
    # Conflicting or missing labeled terms are ambiguous and therefore unusable.
    if len(amount_match) != 1 or len(value_match) != 1:
        return None
    amount = float(amount_match[0].replace(",", ""))
    contribution = float(value_match[0].replace(",", ""))
    if limit.get("max_spend_usd") is None or abs(float(limit["max_spend_usd"]) - amount) > 0.01:
        return None
    if abs(cap - amount) > 0.01 or amount > float(request["budget_usd"]) + 0.01:
        return None
    if not re.search(r"before\s+the\s+per[- ](?:order|outcome)\s+incentive", reason, re.I):
        return None
    try:
        incentive = float(request["incentive_cost_usd"])
    except (TypeError, ValueError):
        return None
    if incentive < 0:
        return None
    return {"unit_value": contribution, "booking_amount": amount, "incentive": incentive}


def full_booking_restriction(question: str) -> bool:
    """Recognize the explicit single, full-budget alternative instruction."""
    return bool(re.search(r"reservations are full[- ]budget alternatives", question, re.I)
                and re.search(r"use at most one", question, re.I))


def latest_pair_limits(e: dict[str, Any], scope_id: str, ad_id: str) -> list[dict[str, Any]]:
    rows = e["limits"].get((scope_id, ad_id), [])
    # Only keep latest records per pair. Earlier rows may explicitly be superseded.
    return rows[-1:] if rows else []


def build_candidates(e: dict[str, Any]) -> list[dict[str, Any]]:
    req = e["request"]
    scope_map = {s["scope_id"]: s for s in e["scopes"]}
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for d in e["deliveries"]:
        grouped[(d["scope_id"], d["ad_id"])].append(d)
    candidates = []
    for (sid, adid), ds in grouped.items():
        scope = scope_map[sid]
        ad = ds[0]["ad"]
        outrows = [e["outcomes"].get(d["delivery_id"]) for d in ds]
        secrows = [e["secondary"].get(d["delivery_id"]) for d in ds]
        outs = [x for x in outrows if x]
        secs = [x for x in secrows if x]
        outcome_status = metric_status(outs, "count", bool(outs), len(outs) == len(ds), req["as_of"])
        secondary_status = metric_status(secs, "numerator", bool(secs), len(secs) == len(ds), req["as_of"])
        spend = sum(float(d["spend_usd"] or 0) for d in ds)
        outcomes = sum(int(x["count"]) for x in outs if x.get("count") is not None)
        num = sum(int(x["numerator"]) for x in secs if x.get("numerator") is not None)
        den = sum(int(x["denominator"]) for x in secs if x.get("denominator") is not None)
        secondary_counts_complete = (len(secs) == len(ds) and all(
            x.get("numerator") is not None and x.get("denominator") is not None for x in secs))
        secondary_observed = 100.0 * num / den if den > 0 and secondary_counts_complete else None
        if secondary_status == "confirmed" and (den == 0 or not secondary_counts_complete):
            secondary_status = "unavailable"
        sec_value = secondary_observed if secondary_status == "confirmed" else None
        primary_name = req["objective"]
        economics = request_unit_economics(req, adid)
        unit_value = economics["unit_value"] if economics else None
        incentive = economics["incentive"] if economics else 0.0
        if req["objective"] == "cost_per_outcome":
            primary_value = spend / outcomes if outcomes > 0 and outcome_status == "confirmed" else None
            primary_unit = "USD"
        elif req["objective"] == "max_confirmed_outcomes":
            primary_value = outcomes if outcome_status == "confirmed" else None
            primary_unit = "outcomes"
        else:
            primary_value = (outcomes * (unit_value - incentive) - spend) if unit_value is not None and outcome_status == "confirmed" else None
            primary_unit = "USD"
        primary_status = outcome_status
        if req["objective"] == "cost_per_outcome" and outcome_status == "confirmed" and outcomes == 0:
            primary_status = "unavailable"
        if req["objective"] == "net_value" and unit_value is None and outcome_status == "confirmed":
            primary_status = "unavailable"
        operator = req["secondary_operator"]
        limit = float(req["secondary_limit_pct"])
        meets = None if sec_value is None else (sec_value <= limit if operator == "<=" else sec_value >= limit)
        current_limits = latest_pair_limits(e, sid, adid)
        ad_spend_cap = min((float(x["max_spend_usd"]) for x in current_limits if x.get("max_spend_usd") is not None), default=None)
        remaining_capacity = min((int(x["remaining_capacity"]) for x in current_limits if x.get("remaining_capacity") is not None), default=None)
        scope_cap = float(scope["max_spend_usd"]) if scope.get("max_spend_usd") is not None else 0.0
        cap = min(scope_cap, ad_spend_cap) if ad_spend_cap is not None else scope_cap
        # Fulfillment capacity is a unit cap. Translate it to a conservative
        # spend ceiling only from this same delivery cohort's observed outcome
        # rate; a zero capacity means no bookable spend.
        if remaining_capacity is not None:
            if remaining_capacity == 0:
                cap = 0.0
        ids = [d["delivery_id"] for d in ds]
        # Candidate needs complete primary evidence, and must pass a measured
        # secondary guardrail. Unknown safety evidence is deliberately not a pass.
        evidence_ok = scope["eligible"] == 1 and outcome_status == "confirmed" and secondary_status == "confirmed" and meets is True
        if req["objective"] == "net_value" and primary_value is None:
            evidence_ok = False
        if req["objective"] == "cost_per_outcome" and (outcomes <= 0 or primary_value is None):
            evidence_ok = False
        rate = outcomes / spend if spend > 0 else 0.0
        if remaining_capacity is not None and remaining_capacity > 0 and rate > 0:
            cap = min(cap, remaining_capacity / rate)
        signed_terms = None
        signed_terms = None
        if req["objective"] == "net_value" and unit_value is None and len(current_limits) == 1:
            signed_terms = extract_signed_booking_terms(
                str(current_limits[0].get("reason") or ""), current_limits[0], req, cap)
            if signed_terms:
                unit_value = signed_terms["unit_value"]
                incentive = signed_terms["incentive"]
                economics = {"unit_value": unit_value, "incentive": incentive,
                             "incentive_basis": "before"}
                primary_value = outcomes * (unit_value - incentive) - spend if outcome_status == "confirmed" else None
                primary_status = outcome_status if primary_value is not None else primary_status
                evidence_ok = (scope["eligible"] == 1 and outcome_status == "confirmed"
                               and secondary_status == "confirmed" and meets is True)
        planning_cap = min(cap, float(req["budget_usd"]))
        forecast_outcomes = math.floor(rate * planning_cap + 1e-9) if outcome_status == "confirmed" else None
        forecast_net_value = ((forecast_outcomes * (unit_value - incentive) - planning_cap)
                              if unit_value is not None and outcome_status == "confirmed" and forecast_outcomes is not None else None)
        forecast_gross_value = (forecast_outcomes * unit_value
                                if unit_value is not None and outcome_status == "confirmed" and forecast_outcomes is not None else None)
        forecast_incentives = (forecast_outcomes * incentive
                               if unit_value is not None and outcome_status == "confirmed" and forecast_outcomes is not None else None)
        if cap <= 0:
            evidence_ok = False
        if req["objective"] == "max_confirmed_outcomes" and (forecast_outcomes is None or forecast_outcomes <= 0):
            evidence_ok = False
        if req["objective"] == "net_value" and (forecast_net_value is None or forecast_net_value <= 0):
            evidence_ok = False
        candidates.append({
            "ad_id": adid, "scope_id": sid, "scope": scope, "ad": ad,
            "deliveries": ds, "delivery_ids": ids, "spend": spend,
            "outcomes": outcomes, "primary_name": primary_name,
            "primary_value": primary_value, "primary_unit": primary_unit,
            "outcome_status": outcome_status,
            "primary_observed_value": (spend / outcomes if req["objective"] == "cost_per_outcome" and outcomes > 0 else
                                       outcomes * (unit_value - incentive) - spend if req["objective"] == "net_value" and unit_value is not None else
                                       outcomes if req["objective"] == "max_confirmed_outcomes" else None),
            "primary_status": primary_status, "secondary_value": sec_value,
            "secondary_observed_value": secondary_observed,
            "secondary_status": secondary_status, "secondary_num": num,
            "secondary_den": den, "secondary_limit": limit,
            "secondary_operator": operator, "meets_limit": meets,
            "cap": cap, "planning_cap": planning_cap, "limits": current_limits, "rate": rate,
            "remaining_capacity": remaining_capacity,
            "evidence_ok": evidence_ok, "outcome_reports": outs,
            "secondary_reports": secs,
            "unit_value": unit_value, "incentive": incentive,
            "unit_economics": economics,
            "outcome_settlement_status": aggregate_settlement_status(outs, req["as_of"], len(outs) == len(ds)),
            "secondary_settlement_status": aggregate_settlement_status(secs, req["as_of"], len(secs) == len(ds)),
            "forecast_outcomes": forecast_outcomes, "forecast_net_value": forecast_net_value,
            "forecast_gross_value": forecast_gross_value,
            "forecast_incentives": forecast_incentives,
            "signed_terms": signed_terms,
            "full_booking_required": full_booking_restriction(req["question"]),
        })
    return candidates


def candidate_score(c: dict[str, Any], objective: str) -> float:
    if not c["evidence_ok"]:
        return float("-inf")
    if objective == "cost_per_outcome":
        return c["rate"]  # larger outcome/$ is better; reciprocal cost has same ordering
    if objective == "max_confirmed_outcomes":
        # With signed placement caps/quotes, compare expected integer outcomes
        # for the actual available block rather than only a per-dollar rate.
        return math.floor(c["rate"] * c["planning_cap"] + 1e-9)
    if c["unit_value"] is None:
        return float("-inf")
    if c.get("full_booking_required"):
        return c["forecast_net_value"] if c["forecast_net_value"] is not None else float("-inf")
    return (c["forecast_net_value"] / c["planning_cap"]
            if c["forecast_net_value"] is not None and c["planning_cap"] > 0
            else float("-inf"))


def comparison_objects(e: dict[str, Any]) -> list[dict[str, Any]]:
    req = e["request"]
    delivery_map = {d["delivery_id"]: d for d in (e["deliveries"] + e["context_deliveries"])}
    by_cmp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in e["ab"]:
        by_cmp[row["comparison_id"]].append(row)
    result = []
    for cmp_id, rows in by_cmp.items():
        arms: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            arms[row["arm_id"]].append(row)
        arm_names, findings, varied, fixed = [], [], set(), set()
        for arm_id, members in sorted(arms.items()):
            arm_names.append(arm_id)
            delivery_ids = [m["delivery_id"] for m in members]
            ds = [delivery_map[d] for d in delivery_ids if d in delivery_map]
            out = [e["outcomes"].get(did) for did in delivery_ids]
            sec = [e["secondary"].get(did) for did in delivery_ids]
            out = [x for x in out if x]
            sec = [x for x in sec if x]
            outcome_complete = len(out) == len(delivery_ids) and all(x.get("count") is not None for x in out)
            secondary_complete = len(sec) == len(delivery_ids) and all(x.get("numerator") is not None and x.get("denominator") not in (None, 0) for x in sec)
            outcome_status = metric_status(out, "count", bool(out), outcome_complete, req["as_of"])
            secondary_status = metric_status(sec, "numerator", bool(sec), secondary_complete, req["as_of"])
            n = sum(int(x["count"]) for x in out if x.get("count") is not None)
            s = sum(float(d["spend_usd"] or 0) for d in ds)
            nums = sum(int(x["numerator"]) for x in sec if x.get("numerator") is not None)
            dens = sum(int(x["denominator"]) for x in sec if x.get("denominator") is not None)
            rate = 100 * nums / dens if dens and secondary_status == "confirmed" else None
            op = req["secondary_operator"]
            limit = float(req["secondary_limit_pct"])
            passes = None if rate is None else (rate <= limit if op == "<=" else rate >= limit)
            if outcome_status == "confirmed":
                outcome_result = f"{n} confirmed qualifying outcomes"
            elif outcome_status == "unavailable":
                outcome_result = "qualifying outcome report unavailable"
            elif outcome_complete:
                outcome_result = f"{n} published qualifying outcomes; settlement {outcome_status}"
            else:
                outcome_result = f"published outcome reports incomplete; settlement {outcome_status}"
            if rate is not None:
                secondary_result = f"{rate:.2f}%"
            elif secondary_status == "unavailable":
                secondary_result = "unavailable"
            elif secondary_complete:
                secondary_result = f"not confirmed (settlement {secondary_status}; published {nums}/{dens})"
            else:
                secondary_result = f"not confirmed (settlement {secondary_status}; published counts incomplete)"
            findings.append(f"{arm_id}: deliveries {', '.join(delivery_ids)}; spend ${s:.2f}; {outcome_result}; cost/outcome {'$%.2f' % (s/n) if n and outcome_status == 'confirmed' else 'undefined'}; secondary {secondary_result}; limit {op}{limit:g}% pass={passes}.")
            for m in members:
                varied.add(m["changed_element"])
                fixed.update(x.strip() for x in m["held_fixed"].split(",") if x.strip())
        result.append({
            "status": "analyzed", "comparison_id": cmp_id, "arms": arm_names,
            "varied": sorted(varied), "held_fixed": sorted(fixed),
            "finding": " ".join(findings),
        })
    return result


def proposed_comparison(req: dict[str, str], candidates: list[dict[str, Any]],
                       chosen: list[dict[str, Any]], available: float) -> dict[str, Any] | None:
    q = req["question"]
    low = q.casefold()
    asks_for_test = any(x in low for x in ["propose", "suggest", "follow-up test", "test next", "creative test", "what to test next"])
    if not asks_for_test:
        return None
    # Echo a test dimension explicitly named by the account request. These are
    # vocabulary matches only; they do not assert what an unseen asset contains.
    dimensions = [
        "delivery promise callout", "opening shot", "opening scene", "opening", "image framing",
        "product availability", "availability", "headline", "language", "offer", "CTA",
        "call to action", "video length", "shorter cut", "video cut", "copy", "framing", "message",
    ]
    element = next((x for x in dimensions if x.casefold() in low), None)
    if not element:
        return None
    base = next((c for c in chosen if c["ad"].get("media_path")), None)
    if base is None:
        base = next((c for c in candidates if c["evidence_ok"]), None)
    if base is None:
        return None
    held = [f"{base['scope'].get('region')} audience", f"{base['scope'].get('platform')} / {base['scope'].get('channel')} placement", "offer", "existing copy"]
    if element.casefold() not in {"cta", "call to action", "copy"}:
        held.append(f"CTA ({base['ad'].get('cta') or 'current CTA'})")
    if element.casefold() != "language" and base["scope"].get("language"):
        held.append(f"ad language ({base['scope']['language']})")
    if req["objective"] == "cost_per_outcome":
        rule = f"Adopt the changed {element} only if the settled cost per {req['success_event']} improves and {req['secondary_metric']} meets {req['secondary_operator']} {req['secondary_limit_pct']}%."
    elif req["objective"] == "net_value":
        rule = f"Adopt the changed {element} only if settled net value improves and {req['secondary_metric']} meets {req['secondary_operator']} {req['secondary_limit_pct']}%."
    else:
        rule = f"Adopt the changed {element} only if settled qualifying outcomes increase and {req['secondary_metric']} meets {req['secondary_operator']} {req['secondary_limit_pct']}%."
    result: dict[str, Any] = {
        "status": "proposed", "comparison_id": None,
        "arms": [f"current {base['ad_id']}", f"same ad with {element} changed"],
        "varied": [element], "held_fixed": held, "decision_rule": rule,
    }
    per_arm = re.search(r"\$\s*([\d,]+(?:\.\d{1,2})?)\s*(?:-\s*|\s+)per[- ]arm", q, re.I)
    fee = re.search(r"\$\s*([\d,]+(?:\.\d{1,2})?)\s+(?:one-time\s+)?fees?", q, re.I)
    if per_arm:
        estimate = 2 * float(per_arm.group(1).replace(",", "")) + (float(fee.group(1).replace(",", "")) if fee else 0.0)
        result.update({"estimated_cost_usd": round(estimate, 2), "available_for_test_usd": round(available, 2), "fits_budget": estimate <= available + .001})
    return result


def creative_recommendations(req: dict[str, str], proposal: dict[str, Any] | None,
                             chosen: list[dict[str, Any]], e: dict[str, Any]) -> list[dict[str, Any]]:
    if not proposal:
        return []
    element = proposal["varied"][0]
    if "opening" not in element.casefold():
        return []
    for c in chosen:
        if ".mp4" not in c["ad"].get("media_path", "").casefold():
            continue
        ids = {d["delivery_id"] for d in c["deliveries"]}
        segments = [s for s in e["video"] if s["delivery_id"] in ids and s["cta_clicks"] is not None and s["playbacks_at_start"] > 0]
        if not segments:
            continue
        best = max(segments, key=lambda s: (s["cta_clicks"] / s["playbacks_at_start"], s["cta_clicks"], -s["segment_start_ms"]))
        start = int(best["segment_start_ms"] / 1000)
        end = int(best["segment_end_ms"] / 1000)
        stamp = f"{start // 60:02d}:{start % 60:02d}–{end // 60:02d}:{end % 60:02d}"
        return [{
            "ad_variant_id": c["ad_id"], "element": "video opening", "reference": stamp,
            "proposed_change": f"Test opening with the segment from {stamp}; hold the remaining creative elements fixed.",
            "reason": (f"The request calls for an opening test. This reported segment had {best['cta_clicks']} CTA clicks "
                      f"from {best['playbacks_at_start']} playbacks at its start; judge the edit on settled qualifying outcomes and the secondary limit."),
            "source_id": best["segment_report_id"],
        }]
    return []


def evidence_references(e: dict[str, Any], candidates: list[dict[str, Any]]) -> list[dict[str, str]]:
    refs: dict[str, str] = {}
    def add(sid: str | None, detail: str) -> None:
        if sid:
            refs[sid] = detail
    r = e["request"]
    add(r["case_id"], f"Request budget ${float(r['budget_usd']):.2f}; evidence cutoff {r['as_of']}; secondary limit {r['secondary_operator']} {r['secondary_limit_pct']}%.")
    for c in candidates:
        add(c["scope_id"], f"{c['scope']['region']} / {c['scope']['audience']}; eligible={c['scope']['eligible']}; scope cap={c['scope']['max_spend_usd']}.")
        add(c["ad_id"], f"Catalog creative for {c['ad']['brand']}; CTA={c['ad']['cta']}; media path={c['ad']['media_path'] or 'unavailable'}.")
        for d in c["deliveries"]:
            add(d["delivery_id"], f"{c['ad_id']} delivery on {d['delivery_date']}; spend ${d['spend_usd']:.2f}; {d['impressions']} impressions and {d['clicks']} clicks.")
        for x in c["outcome_reports"]:
            state = report_settlement_status(x, r["as_of"])
            add(x.get("report_id"), f"{x['event']} published count={x['count']} reported {x['reported_on']}; settlement={state}; {x.get('measurement_definition') or 'outcome snapshot'}.")
        for x in c["secondary_reports"]:
            state = report_settlement_status(x, r["as_of"])
            add(x.get("report_id"), f"{x['metric']} published {x['numerator']}/{x['denominator']} over {x['window_days']} days; reported {x['reported_on']}; settlement={state}.")
        for x in c["limits"]:
            add(x.get("limit_id"), f"Ad/scope limit effective {x['effective_on']}: max spend={x['max_spend_usd']}, capacity={x['remaining_capacity']}; {x['reason']}")
    for d in e["context_deliveries"]:
        ad = d.get("ad") or {}
        add(d["delivery_id"], f"Question-cited or comparison delivery for ad {d['ad_id']} ({ad.get('brand', 'unknown')}) on {d['delivery_date']}; scope {d['scope_id']}; spend ${d['spend_usd']:.2f}.")
        out = e["outcomes"].get(d["delivery_id"])
        sec = e["secondary"].get(d["delivery_id"])
        if out: add(out.get("report_id"), f"{out['event']} published count={out['count']} reported {out['reported_on']}; settlement={report_settlement_status(out, r['as_of'])}.")
        if sec: add(sec.get("report_id"), f"{sec['metric']} published {sec['numerator']}/{sec['denominator']} over {sec['window_days']} days; reported {sec['reported_on']}; settlement={report_settlement_status(sec, r['as_of'])}.")
    for x in e["ab"]:
        add(x["comparison_id"], f"Completed comparison arm {x['arm_id']}; changed={x['changed_element']}; fixed={x['held_fixed']}.")
    for x in e["video"]:
        add(x["segment_report_id"], f"Video segment {x['segment_start_ms']}–{x['segment_end_ms']} ms; start plays={x['playbacks_at_start']}, end plays={x['playbacks_at_end']}, CTA clicks={x['cta_clicks']}.")
    return [{"source_id": k, "detail": v} for k, v in refs.items()]


def parse_fixed_options(question: str) -> bool:
    q = question.lower()
    return any(x in q for x in ["no partial", "indivisible booking", "full-budget alternatives", "book at most one complete block", "one fixed media booking", "one of the two current fixed media bookings"])


def parse_explicit_option_set(req: dict[str, str], candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Read explicit fixed-price alternatives from prose without campaign IDs."""
    question = req["question"]
    qlow = question.lower()
    if "options" not in qlow or not ("fixed" in qlow or "cannot be prorated" in qlow):
        return []
    pattern = re.compile(
        r"\$\s*([\d,]+(?:\.\d{1,2})?)\s+on\s+"
        r"(?:(?P<place>[A-Za-z][A-Za-z -]{0,28}?)\s+)?"
        r"(?P<ad>ad_\d+)"
        r"(?:\s+in\s+(?P<place2>[A-Za-z][A-Za-z -]{0,28}?))?"
        r"\s+for\s+(?P<outcomes>\d+)(?:\s+qualifying\s+(?:orders|outcomes|units|claims|downloads|publishes|workflows))?",
        re.I,
    )
    matches = list(pattern.finditer(question))
    if len(matches) < 2:
        return []
    options: dict[str, dict[str, Any]] = {}
    for index, match in enumerate(matches):
        sent_start = max(question.rfind(".", 0, match.start()), question.rfind("!", 0, match.start()), question.rfind("?", 0, match.start())) + 1
        prefix = question[sent_start:match.start()]
        label = prefix.rsplit(":", 1)[0].strip() if ":" in prefix else ""
        if not label:
            return []
        # A second price in the same labeled sentence belongs to the same
        # bundle. The next sentence starts a new option regardless of label.
        key = label.casefold()
        option = options.setdefault(key, {"label": label, "components": []})
        clause_end = question.find(".", match.end())
        if clause_end < 0:
            clause_end = len(question)
        clause = question[match.end():clause_end]
        place = (match.group("place2") or match.group("place") or "").strip(" ,")
        comp = {"amount": float(match.group(1).replace(",", "")), "ad_id": match.group("ad"),
                "region": place, "outcomes": int(match.group("outcomes")),
                "uninstalls": None, "installs": None}
        # When the option itself states a secondary numerator and denominator,
        # retain those counts for its projected guardrail calculation.
        secondary_match = re.search(r"from\s+(\d+)\s+installs?\s+with\s+(\d+)\s+(?:expected\s+)?uninstalls?", clause, re.I)
        if secondary_match:
            comp["installs"] = int(secondary_match.group(1))
            comp["uninstalls"] = int(secondary_match.group(2))
        option["components"].append(comp)

    # Some bundles give projected secondary counts in their following sentence.
    for option in options.values():
        if "bundle" not in option["label"].casefold():
            continue
        follow = re.search(r"\b(?:the\s+)?bundle\s+projects?\s+([^.]*)", question, re.I)
        if not follow:
            continue
        text = follow.group(1)
        counts = list(re.finditer(r"(\d+)\s+uninstalls?\s+from\s+(\d+)\s+([A-Za-z][A-Za-z -]*?)\s+installs?", text, re.I))
        for cm in re.finditer(r"\band\s+(\d+)\s+from\s+(\d+)\s+([A-Za-z][A-Za-z -]*?)\s+installs?", text, re.I):
            counts.append(cm)
        for cm in counts:
            num, den, region = int(cm.group(1)), int(cm.group(2)), cm.group(3).strip()
            target = next((c for c in option["components"] if c["region"].casefold() == region.casefold()), None)
            if target:
                target["uninstalls"], target["installs"] = num, den

    complete: list[dict[str, Any]] = []
    scopes = {c["scope_id"]: c["scope"] for c in candidates}
    for option in options.values():
        resolved = []
        valid = True
        for comp in option["components"]:
            matches_for_component = [c for c in candidates if c["ad_id"] == comp["ad_id"] and
                                     (not comp["region"] or c["scope"].get("region", "").casefold() == comp["region"].casefold())]
            matches_for_component = [c for c in matches_for_component if c["scope"].get("eligible") == 1]
            if len(matches_for_component) != 1:
                valid = False
                break
            candidate = matches_for_component[0]
            if not candidate["evidence_ok"]:
                valid = False
                break
            if comp["amount"] > candidate["cap"] + 0.001:
                valid = False
                break
            if candidate["remaining_capacity"] is not None and comp["outcomes"] > candidate["remaining_capacity"]:
                valid = False
                break
            resolved.append((comp, candidate))
        if not valid or not resolved:
            continue
        price = sum(x[0]["amount"] for x in resolved)
        if price > float(req["budget_usd"]) + 0.001:
            continue
        if any(x[0]["installs"] is None or x[0]["uninstalls"] is None for x in resolved):
            continue
        installs = sum(x[0]["installs"] for x in resolved)
        uninstalls = sum(x[0]["uninstalls"] for x in resolved)
        if installs <= 0:
            continue
        rate = 100 * uninstalls / installs
        limit = float(req["secondary_limit_pct"])
        op = req["secondary_operator"]
        if not (rate <= limit if op == "<=" else rate >= limit):
            continue
        market_cap = re.search(r"(\d+(?:\.\d+)?)%\s+(?:uninstall\s+)?cap\s+in\s+every\s+funded\s+market", question, re.I)
        if market_cap:
            per_market = float(market_cap.group(1))
            if any((100 * c[0]["uninstalls"] / c[0]["installs"] > per_market) for c in resolved):
                continue
        total_outcomes = sum(x[0]["outcomes"] for x in resolved)
        if req["objective"] == "cost_per_outcome":
            score = total_outcomes / price
        elif req["objective"] == "max_confirmed_outcomes":
            score = total_outcomes
        else:
            score = 0.0
            for comp, candidate in resolved:
                economics = request_unit_economics(req, comp["ad_id"])
                if economics is None:
                    valid = False
                    break
                score += comp["outcomes"] * (economics["unit_value"] - economics["incentive"]) - comp["amount"]
            if not valid:
                continue
        complete.append({"label": option["label"], "components": resolved, "price": price,
                         "outcomes": total_outcomes, "installs": installs,
                         "uninstalls": uninstalls, "secondary_rate": rate, "score": score})
    return complete


def build_plan(e: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    req = e["request"]
    budget = float(req["budget_usd"])
    candidates = build_candidates(e)
    ordered = sorted(candidates, key=lambda c: (candidate_score(c, req["objective"]), c["ad_id"], c["scope_id"]), reverse=True)
    fixed_choice = parse_fixed_options(req["question"]) or full_booking_restriction(req["question"])
    allocations: list[dict[str, Any]] = []
    chosen: list[dict[str, Any]] = []
    remaining_scope: dict[str, float] = {s["scope_id"]: max(0.0, float(s["max_spend_usd"] or 0)) for s in e["scopes"]}
    left = budget
    explicit_options = parse_explicit_option_set(req, candidates)
    if explicit_options:
        selected_option = max(explicit_options, key=lambda o: (o["score"], o["label"]))
        fixed_choice = True
        for comp, c in selected_option["components"]:
            amount = comp["amount"]
            allocations.append({"ad_variant_id": c["ad_id"], "scope": {"scope_id": c["scope_id"]}, "allocation_usd": money(amount)})
            chosen.append(c)
            remaining_scope[c["scope_id"]] = max(0.0, remaining_scope[c["scope_id"]] - amount)
            left = max(0.0, left - amount)
        option_note = (f" Selected the signed option '{selected_option['label']}' from the request: "
                       f"{selected_option['outcomes']} projected outcomes at ${selected_option['price']:.2f}; "
                       f"projected secondary rate {selected_option['secondary_rate']:.2f}% ({selected_option['uninstalls']}/{selected_option['installs']}).")
    else:
        selected_option = None
        option_note = ""
    for c in ([] if selected_option else ordered):
        if not c["evidence_ok"] or left <= 0:
            continue
        cap = min(c["cap"], remaining_scope.get(c["scope_id"], 0.0), left)
        if cap <= 0:
            continue
        # A signed indivisible booking can be funded only at its full quoted cap.
        indivisible = (c.get("full_booking_required") or
                       any("indivisible" in str(x.get("reason", "")).lower() for x in c["limits"]))
        amount = c["cap"] if indivisible else cap
        if amount > left + 0.001 or amount > remaining_scope.get(c["scope_id"], 0.0) + 0.001:
            continue
        allocations.append({"ad_variant_id": c["ad_id"], "scope": {"scope_id": c["scope_id"]}, "allocation_usd": money(amount)})
        chosen.append(c)
        remaining_scope[c["scope_id"]] = max(0.0, remaining_scope[c["scope_id"]] - amount)
        left = max(0.0, left - amount)
        if fixed_choice:
            break

    metrics = []
    selected_components = ({(c["scope_id"], c["ad_id"]): (comp, c)
                            for comp, c in selected_option["components"]}
                           if selected_option else {})
    for c in candidates:
        secondary_output_status = "unavailable" if c["secondary_status"] == "unknown" else c["secondary_status"]
        sec = {
            "name": req["secondary_metric"], "value": round(c["secondary_value"], 4) if c["secondary_value"] is not None else None,
            "unit": "percent", "status": secondary_output_status, "operator": c["secondary_operator"],
            "limit": c["secondary_limit"], "meets_limit": c["meets_limit"],
        }
        if c["secondary_status"] != "confirmed":
            sec["publication_status"] = "published" if c["secondary_reports"] else "unavailable"
            sec["settlement_status"] = c["secondary_settlement_status"]
            if c["secondary_observed_value"] is not None:
                sec["published_value"] = round(c["secondary_observed_value"], 4)
        primary_output_status = "unavailable" if c["primary_status"] == "unknown" else c["primary_status"]
        primary = {"name": c["primary_name"], "value": round(c["primary_value"], 4) if c["primary_value"] is not None else None,
                   "unit": c["primary_unit"], "status": primary_output_status}
        if c["outcome_status"] != "confirmed":
            primary["publication_status"] = "published" if c["outcome_reports"] else "unavailable"
            primary["settlement_status"] = c["outcome_settlement_status"]
            if c["primary_observed_value"] is not None:
                primary["published_value"] = round(c["primary_observed_value"], 4)
        m = {"ad_variant_id": c["ad_id"], "scope": {"scope_id": c["scope_id"]},
             "spend_usd": money(c["spend"]),
             "qualifying_outcomes": c["outcomes"] if c["outcome_status"] == "confirmed" else None,
             "primary": primary, "secondary": sec}
        if c["outcome_status"] != "confirmed" and c["outcome_reports"]:
            m["published_qualifying_outcomes"] = c["outcomes"]
        if c["secondary_reports"]:
            m["secondary"]["numerator"] = c["secondary_num"]
            m["secondary"]["denominator"] = c["secondary_den"]
        if req["objective"] == "max_confirmed_outcomes":
            m["projected_outcomes_at_cap"] = c["forecast_outcomes"]
        if req["objective"] == "net_value" and c["forecast_net_value"] is not None:
            m["projected_outcomes_at_cap"] = c["forecast_outcomes"]
            m["projected_gross_value_usd_at_cap"] = money(c["forecast_gross_value"])
            m["projected_incentives_usd_at_cap"] = money(c["forecast_incentives"])
            m["projected_media_cost_usd_at_cap"] = money(c["planning_cap"])
            m["projected_net_value_usd_at_cap"] = money(c["forecast_net_value"])
        selected_component = selected_components.get((c["scope_id"], c["ad_id"]))
        if selected_component:
            comp, _ = selected_component
            m["selected_option"] = selected_option["label"]
            m["projected_outcomes"] = comp["outcomes"]
            m["projected_secondary"] = {
                "name": req["secondary_metric"], "value": round(100 * comp["uninstalls"] / comp["installs"], 4),
                "unit": "percent", "numerator": comp["uninstalls"], "denominator": comp["installs"],
                "operator": req["secondary_operator"], "limit": float(req["secondary_limit_pct"]),
            }
        metrics.append(m)

    comparisons = comparison_objects(e)
    proposal = proposed_comparison(req, candidates, chosen, left)
    if proposal:
        comparisons.append(proposal)
    # No creative claim is fabricated from catalog text or filenames. A future
    # creative recommendation can be added only after inspecting the referenced
    # asset and grounding the proposed element in case evidence.
    creatives = creative_recommendations(req, proposal, chosen, e)
    refs = evidence_references(e, candidates)
    for c in candidates:
        if c["unit_economics"]:
            for ref in refs:
                if ref["source_id"] == req["case_id"]:
                    ref["detail"] += (f" Signed per-unit economics for {c['ad_id']}: "
                                       f"${c['unit_value']:.2f}, incentive basis={c['unit_economics']['incentive_basis']}, "
                                       f"deduction=${c['incentive']:.2f}.")
                    break
    if selected_option:
        for ref in refs:
            if ref["source_id"] == req["case_id"]:
                ref["detail"] += (f" Selected signed option '{selected_option['label']}': ${selected_option['price']:.2f}, "
                                   f"{selected_option['outcomes']} projected qualifying outcomes, "
                                   f"secondary {selected_option['uninstalls']}/{selected_option['installs']}.")
    objective_label = {
        "cost_per_outcome": "lower cost per qualifying outcome",
        "net_value": "positive net contribution after media cost",
        "max_confirmed_outcomes": "more qualifying outcomes per dollar",
    }.get(req["objective"], req["objective"])
    if allocations:
        rationale = (f"Funded {len(allocations)} eligible placement(s) with confirmed qualifying outcomes and a measured secondary result meeting the request limit. "
                     f"Placements were ranked against {objective_label}; ${left:.2f} remains because available evidence and caps did not support additional spend." + option_note)
        if req["objective"] == "net_value":
            for c in chosen:
                if c["forecast_net_value"] is not None:
                    rationale += (f" {c['ad_id']} at {c['scope'].get('region')}: {c['forecast_outcomes']} projected whole outcomes; "
                                  f"gross ${c['forecast_gross_value']:.2f} less incentives ${c['forecast_incentives']:.2f} "
                                  f"and media ${c['planning_cap']:.2f} gives net ${c['forecast_net_value']:.2f}.")
        if proposal:
            rationale += f" A follow-up {proposal['varied'][0]} test is proposed; the result should meet the stated decision rule."
    else:
        if req["objective"] == "net_value":
            economic_candidates = [c for c in candidates if c["scope"].get("eligible") == 1
                                   and c["secondary_status"] == "confirmed" and c["meets_limit"] is True]
            if economic_candidates and all(c["unit_value"] is not None and c["primary_status"] == "confirmed"
                                           for c in economic_candidates):
                rationale = "No allocation: every eligible placement with settled primary and secondary evidence has non-positive projected net value at its validated booking amount. The request budget remains unallocated."
            else:
                states = {c["outcome_status"] for c in candidates if c["scope"].get("eligible") == 1}
                secondary_states = {c["secondary_status"] for c in candidates if c["scope"].get("eligible") == 1}
                if "unknown" in states or "pending" in states or "unknown" in secondary_states or "pending" in secondary_states:
                    rationale = "No allocation: published outcome or secondary reports are pending or have unknown settlement status, so a confirmed result and settled limit pass cannot be established. The request budget remains unallocated."
                else:
                    rationale = "No allocation: signed per-outcome economics or confirmed eligible performance could not be validated from the available request and source records. The request budget remains unallocated."
        else:
            rationale = "No allocation: the available evidence did not establish a confirmed qualifying result and measured secondary-limit pass for an eligible placement within its caps. The request budget remains unallocated."
    row = {
        "case_id": req["case_id"],
        "allocations_json": json_cell(allocations),
        "unallocated_budget_usd": f"{money(left):.2f}",
        "decision_metrics_json": json_cell(metrics),
        "creative_recommendations_json": json_cell(creatives),
        "comparisons_json": json_cell(comparisons),
        "evidence_refs_json": json_cell(refs),
        "rationale": rationale,
    }
    trace = {
        "case_id": req["case_id"], "campaign_id": req["campaign_id"], "as_of": req["as_of"],
        "objective": req["objective"], "scope_ids": [s["scope_id"] for s in e["scopes"]],
        "retrieved_reference_delivery_ids": [d["delivery_id"] for d in e["context_deliveries"]],
        "comparison_ids": sorted({x["comparison_id"] for x in e["ab"]}),
        "video_segment_ids": [x["segment_report_id"] for x in e["video"]],
        "evidence_source_ids": [x["source_id"] for x in refs],
        "eligible_candidate_count": sum(c["evidence_ok"] for c in candidates),
        "candidates": [{"ad_id": c["ad_id"], "scope_id": c["scope_id"], "delivery_ids": c["delivery_ids"],
                        "spend": money(c["spend"]), "outcomes": c["outcomes"], "primary_value": c["primary_value"],
                        "primary_status": c["primary_status"], "secondary_value": c["secondary_value"],
                        "secondary_status": c["secondary_status"], "meets_limit": c["meets_limit"],
                        "outcome_settlement_status": c["outcome_settlement_status"],
                        "secondary_settlement_status": c["secondary_settlement_status"],
                        "outcome_reports": report_status_details(c["outcome_reports"], "count", req["as_of"]),
                        "secondary_reports": report_status_details(c["secondary_reports"], "numerator", req["as_of"]),
                        "unit_economics": c["unit_economics"],
                        "cap": c["cap"], "eligible_to_allocate": c["evidence_ok"],
                        "signed_terms": c["signed_terms"], "projected_outcomes": c["forecast_outcomes"],
                        "projected_gross_value": c["forecast_gross_value"],
                        "projected_incentives": c["forecast_incentives"],
                        "projected_media_cost": c["planning_cap"],
                        "projected_net_value": c["forecast_net_value"]} for c in candidates],
        "allocations": allocations, "unallocated_budget_usd": money(left),
    }
    return row, trace


def run(request_path: Path | None = None, output_path: Path | None = None, trace_path: Path | None = None) -> int:
    request_path = request_path or DATA / "marketing_requests.csv"
    output_path = output_path or ROOT / "output.csv"
    trace_path = trace_path or Path(__file__).resolve().parent / "traces" / "scored_run.jsonl"
    requests = read_csv(request_path)
    store = EvidenceStore()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    rows, traces = [], []
    try:
        for req in requests:
            evidence = store.request_evidence(req)
            row, trace = build_plan(evidence)
            rows.append(row)
            traces.append(trace)
    finally:
        store.close()
    with output_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=OUT_HEADER, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    with trace_path.open("w", encoding="utf-8", newline="\n") as f:
        for trace in traces:
            f.write(json.dumps(trace, ensure_ascii=False, separators=(",", ":")) + "\n")
    print(f"Wrote {len(rows)} rows to {output_path}")
    print(f"Wrote {len(traces)} evidence traces to {trace_path}")
    return len(rows)


if __name__ == "__main__":
    run()
