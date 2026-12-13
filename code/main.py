#!/usr/bin/env python3
"""Deterministic, rule-based campaign budget agent. Standard library only, no model calls."""
import csv, json, math, re
from datetime import date, timedelta
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import DATA, Tools
COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def unit_values(case):
    """Signed per-ad contribution terms quoted in the question text."""
    found = re.findall(r"\$(\d+(?:\.\d+)?) (?:per qualifying unit )?for (ad_\d+)", case["question"])
    return {ad: float(v) for v, ad in found}


def shared_cap(case):
    """A combined cap on several ads stated in the question; the latest version visible at cutoff."""
    q = case["question"]
    ads = re.search(r"shared cap covers (ad_\d+) and (ad_\d+) together", q)
    versions = [(d, float(v)) for d, v in re.findall(r"shared cap published and effective on (\S+) (?:was|is) \$(\d+(?:\.\d+)?)", q) if d <= case["as_of"]]
    return (set(ads.groups()), max(versions)[1]) if ads and versions else (set(), None)


def proposed_test(tools, case, chosen, balance, delivery_ids):
    q = case["question"]
    if not re.search(r"how would you test|recommend a[^.]*(test|comparison)|propose[^.]*(test|edit)|design a (test|comparison)|specify the comparison|a/b", q, re.I):
        return None
    ad_id = chosen[0][0] if chosen else None
    idea = re.search(r"draft creative question is ['\u2018](.+?)['\u2019]", q)
    question = idea.group(1) if idea else "does a one-element edit to the funded ad improve the primary metric?"
    test = {"status": "proposed", "comparison_id": None,
            "arms": [f"current {ad_id or 'creative'}", "one-element edit"],
            "varied": [question], "held_fixed": ["audience", "placement", "offer", "CTA", "dates", "spend per arm"],
            "decision_rule": f"Switch only if the edit improves {case['objective']} and {case['secondary_metric']} stays {case['secondary_operator']} {case['secondary_limit_pct']}% once both arms settle."}
    media = re.search(r"at least \$(\d+(?:\.\d+)?) of media per arm", q)
    if media:
        fee = re.search(r"\$(\d+(?:\.\d+)?) setup fee", q)
        cost = 2 * float(media.group(1)) + (float(fee.group(1)) if fee else 0)
        test.update(estimated_cost_usd=cost, available_for_test_usd=balance, fits_budget=cost <= balance)
    due = re.search(r"(?:review date|result by|results by|needed by)\D{0,20}(\d{4}-\d\d-\d\d)", q, re.I)
    if due:
        lags = [(date.fromisoformat(r["reported_on"]) - date.fromisoformat(tools.delivery[d]["delivery_date"])).days
                for d in delivery_ids for r in tools.secondary.get(d, []) if r["reported_on"] <= case["as_of"]]
        if lags:
            ready = date.fromisoformat(case["as_of"]) + timedelta(days=1 + max(lags))
            test["fits_deadline"] = ready.isoformat() <= due.group(1)
    return test


def score(case, ad_id, m, values):
    """Return (rank score, reported primary value, unit). Higher rank score is better."""
    if m["primary"] != "confirmed" or not m["spend"]:
        return None, None, "USD"
    n, spend = m["outcomes"], m["spend"]
    if case["objective"] == "max_confirmed_outcomes":
        return (n / spend if n else None), n, "count"
    if case["objective"] == "net_value":
        if ad_id in values:
            unit = values[ad_id]
        elif case.get("outcome_value_usd"):
            unit = float(case["outcome_value_usd"]) - float(case.get("incentive_cost_usd") or 0)
        else:
            return None, None, "USD"
        net = round(unit * n - spend, 2)
        return (net / spend if net > 0 else None), net, "USD"
    if not n:
        return None, None, "USD"
    return n / spend, round(spend / n, 2), "USD"


def plan(tools, case):
    tools.log = []
    brief = tools.get_brief(case["campaign_id"])
    together, joint = shared_cap(case)
    as_of, budget = case["as_of"], float(case["budget_usd"])
    values = unit_values(case)
    need = re.search(r"at least (\d+) confirmed outcomes", case["question"])
    min_outcomes = int(need.group(1)) if need else 1
    scopes = {s["scope_id"]: s for s in tools.get_scopes(case["case_id"])}
    candidates, refs, metrics = [], [(case["case_id"], f"Budget ${budget:g}, cutoff {as_of}")], []
    if brief:
        refs.append((case["campaign_id"], "Client brief: " + brief.get("Primary metric", "success criteria")))
    all_ids = []
    for sid, scope in sorted(scopes.items()):
        for ad_id, ids in tools.list_ads(sid, case["campaign_id"], as_of):
            all_ids += ids
            m = tools.query_performance(case, ad_id, ids)
            rank, value, unit = score(case, ad_id, m, values)
            metrics.append({
                "ad_variant_id": ad_id, "scope": {"scope_id": sid}, "spend_usd": round(m["spend"], 2),
                "qualifying_outcomes": m["outcomes"] if m["primary"] == "confirmed" else None,
                "primary": {"name": case["objective"], "value": value, "unit": unit, "status": m["primary"]},
                "secondary": {"name": case["secondary_metric"], "value": m["rate"], "unit": "percent",
                              "status": m["secondary"], "operator": case["secondary_operator"],
                              "limit": float(case["secondary_limit_pct"]), "meets_limit": m["meets"]}})
            refs += m["refs"]
            cap = scope["max_spend_usd"] if scope["max_spend_usd"] is not None else budget
            lim = tools.get_ad_limit(sid, ad_id, as_of)
            if lim:
                if lim["max_spend_usd"] is not None:
                    cap = min(cap, lim["max_spend_usd"])
                if lim["remaining_capacity"] is not None and m["outcomes"]:
                    cap = min(cap, lim["remaining_capacity"] * m["spend"] / m["outcomes"])
                refs.append((lim["limit_id"], f"{ad_id} in {sid}: {lim['reason']}"))
            if scope["eligible"] == 1 and m["meets"] is True and rank is not None and m["outcomes"] >= min_outcomes and cap >= 1:
                # limited = the ad's own limit is tighter than the scope cap
                scope_cap = scope["max_spend_usd"] if scope["max_spend_usd"] is not None else budget
                candidates.append((rank, m["den"], ad_id, sid, cap, ids, cap < scope_cap))
        refs.append((sid, f"Eligible={scope['eligible']}, spend cap ${scope['max_spend_usd'] or 0:g}"))

    # Best candidates first. A second ad may use a scope only if the first one stopped at its own ad limit.
    allocations, closed, room, remaining, chosen = [], set(), {}, budget, []
    for rank, _, ad_id, sid, cap, ids, limited in sorted(candidates, key=lambda c: (-c[0], -c[1], c[2], c[3])):
        left = room.get(sid, scopes[sid]["max_spend_usd"] if scopes[sid]["max_spend_usd"] is not None else budget)
        amount = math.floor(min(cap, remaining, left))
        if joint is not None and ad_id in together:
            amount = min(amount, math.floor(joint - sum(a["allocation_usd"] for a in allocations if a["ad_variant_id"] in together)))
        if sid in closed or amount < 1:
            continue
        room[sid] = left - amount
        if not limited:
            closed.add(sid)
        remaining -= amount
        chosen.append((ad_id, sid, ids))
        allocations.append({"ad_variant_id": ad_id, "scope": {"scope_id": sid}, "allocation_usd": amount})

    creative = []
    for ad_id, sid, ids in chosen:
        ad = tools.inspect_creative(ad_id)
        line = ad["copy"].split(". ")[0][:90]
        creative.append({"ad_variant_id": ad_id, "element": f"{ad['kind']} and copy", "reference": line or ad["media"],
                         "proposed_change": "Keep unchanged for this booking."})
        refs.append((ad_id, f"Funded {ad['kind']} ad, CTA '{ad['cta'] or 'none'}', opening line: {line}"))
        segs = tools.segment_metrics(ids, as_of)
        if segs:
            best = max(segs, key=lambda s: s["cta_clicks"] / s["playbacks_at_start"])
            window = f"{best['segment_start_ms']}-{best['segment_end_ms']} ms"
            creative.append({"ad_variant_id": ad_id, "element": "video opening", "reference": window,
                             "proposed_change": f"Test a cut that opens with the {window} segment."})
            refs.append((best["segment_report_id"], f"Highest CTA clicks per playback for {ad_id}: {window}"))

    comparisons = []
    for cid, rows in tools.get_comparisons(set(scopes), as_of):
        comparisons.append(tools.assess_comparison(case, cid, rows))
        refs.append((cid, "Completed comparison visible at cutoff"))
    test = proposed_test(tools, case, chosen, remaining, all_ids)
    if test:
        comparisons.append(test)

    if allocations:
        funded = ", ".join(f"${a['allocation_usd']} to {a['ad_variant_id']} in {a['scope']['scope_id']}" for a in allocations)
        rationale = f"Fund {funded}: eligible, settled results within the {case['secondary_metric']} limit, ranked by {case['objective']}. "
    else:
        rationale = "Fund nothing: no eligible ad has settled results that pass the limit with room under its cap. "
    rationale += f"${remaining:g} stays unallocated; a new cap, eligibility change or settled report would change the plan."
    seen, evidence = set(), []
    for source, detail in refs:
        if source not in seen:
            seen.add(source)
            evidence.append({"source_id": source, "detail": detail})
    dump = lambda x: json.dumps(x, ensure_ascii=False, separators=(",", ":"))
    return dict(zip(COLUMNS, [case["case_id"], dump(allocations), f"{remaining:g}", dump(metrics),
                              dump(creative), dump(comparisons), dump(evidence), rationale]))


def run(requests, out_path, trace_path=None):
    tools = Tools()
    with open(requests, newline="", encoding="utf-8") as f:
        cases = list(csv.DictReader(f))
    plans, logs = [], []
    for c in cases:
        plans.append(plan(tools, c))
        logs.append(tools.log)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, lineterminator="\n")
        w.writeheader()
        w.writerows(plans)
    if trace_path:
        with open(trace_path, "w", encoding="utf-8") as f:
            for p, log in zip(plans, logs):
                f.write(json.dumps({"case_id": p["case_id"], "tool_calls": log,
                                    "allocations": json.loads(p["allocations_json"]), "rationale": p["rationale"]}) + "\n")
    return cases, plans


if __name__ == "__main__":
    _, plans = run(DATA / "marketing_requests.csv", ROOT / "output.csv", ROOT / "code" / "traces.jsonl")
    print(f"Wrote {len(plans)} plans to output.csv")
