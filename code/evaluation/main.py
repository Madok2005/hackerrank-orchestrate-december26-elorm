

#!/usr/bin/env python3
"""End-to-end evals: evidence retrieved, calculations and comparisons, decision limits.

The checks query the databases directly rather than reusing the agent's tools.
Verdicts: PASS, REVIEW (rules hold, but the request has a term the agent does not model), FAIL.
"""
import copy, csv, json, re, sqlite3, sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from main import DATA, ROOT, run

TABLES = {"ad_limits": "limit_id", "ab_tests": "comparison_id", "outcome_reports": "report_id",
          "secondary_reports": "report_id", "video_segment_metrics": "segment_report_id",
          "delivery_report": "delivery_id", "case_scopes": "scope_id", "ads": "ad_id"}
UNMODELLED = {r"complete block|signed amount": "indivisible block pricing",
              r"projected": "forecast request", r"at most once|buy each option": "purchase-once options",
              r"clearance|crop": "artwork clearance condition"}


def query(table, where="1", args=()):
    con = sqlite3.connect(f"file:{DATA / (table + '.sqlite')}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(f"select * from {table} where {where}", args)]
    con.close()
    return rows


def index():
    return {t: {} for t in TABLES} | {t: _by(query(t), k) for t, k in TABLES.items()}


def _by(rows, key):
    out = {}
    for r in rows:
        out.setdefault(r[key], []).append(r)
    return out


DB = index()


def check_evidence(case, p, trace):
    out, as_of = [], case["as_of"]
    refs = [e["source_id"] for e in json.loads(p["evidence_refs_json"])]
    retrieved = {i for call in trace for i in call["returned"]}
    if not any(c["tool"] == "get_brief" and c["returned"] for c in trace) or case["campaign_id"] not in refs:
        out.append("client brief not retrieved or cited")
    for ref in refs:
        if ref in (case["case_id"], case["campaign_id"]):
            continue
        if ref not in retrieved:
            out.append(f"{ref} cited but never retrieved")
        rows = next((DB[t][ref] for t in TABLES if ref in DB[t]), None)
        if rows is None:
            out.append(f"{ref} does not exist")
        elif any(r.get("reported_on", "") > as_of or r.get("delivery_date", "") > as_of for r in rows):
            out.append(f"{ref} is dated after the cutoff")
        elif "scope_id" in rows[0] and rows[0].get("case_id", case["case_id"]) != case["case_id"]:
            if "case_id" in rows[0]:
                out.append(f"{ref} belongs to another case")
    return out


def recompute(case, ad, sid):
    """Spend, outcomes and secondary counts, straight from the databases."""
    spend = outcomes = num = den = 0
    for d in (r for rows in DB["delivery_report"].values() for r in rows):
        if d["ad_id"] != ad or d["scope_id"] != sid or d["delivery_date"] > case["as_of"]:
            continue
        spend += d["spend_usd"]
        for table, field, name in (("outcome_reports", "event", case["success_event"]),
                                   ("secondary_reports", "metric", case["secondary_metric"])):
            rows = query(table, f"delivery_id=? and {field}=? and reported_on<=? order by reported_on desc limit 1",
                         (d["delivery_id"], name, case["as_of"]))
            row = rows[0] if rows else {}
            if table == "outcome_reports":
                outcomes = None if outcomes is None or row.get("count") is None else outcomes + row["count"]
            elif num is None or row.get("numerator") is None:
                num = None
            else:
                num, den = num + row["numerator"], den + row["denominator"]
    return spend, outcomes, num, den


def check_reasoning(case, p):
    out = []
    for m in json.loads(p["decision_metrics_json"]):
        ad, sid = m["ad_variant_id"], m["scope"]["scope_id"]
        spend, outcomes, num, den = recompute(case, ad, sid)
        if abs(spend - m["spend_usd"]) > 0.01 or outcomes != m["qualifying_outcomes"]:
            out.append(f"{ad}/{sid} primary inputs do not match the reports")
        rate = round(100 * num / den, 2) if num is not None and den else None
        if rate != m["secondary"]["value"]:
            out.append(f"{ad}/{sid} secondary rate does not match the reports")
    for c in json.loads(p["comparisons_json"]):
        if c["status"] == "proposed":
            if "estimated_cost_usd" in c and c["fits_budget"] != (c["estimated_cost_usd"] <= float(p["unallocated_budget_usd"])):
                out.append("test budget fit is wrong")
            continue
        rows = [r for r in DB["ab_tests"].get(c["comparison_id"], []) if r["reported_on"] <= case["as_of"]]
        if not set(c["arms"]) <= {r["arm_id"] for r in rows}:
            out.append(f"{c['comparison_id']} arms not visible at cutoff")
            continue
        notes = " ".join(r["assignment_method"] for r in rows)
        ads = [DB["ads"][DB["delivery_report"][r["delivery_id"]][0]["ad_id"]][0] for r in rows]
        differs = sum(len({a[k] for a in ads}) > 1 for k in ("ad_copy", "cta", "media_path"))
        flagged = re.search("Not reliable|whole ads only", c["finding"])
        unreliable = re.search(r"expansion|overlap|cannot clear|no cross-list|unlinked|still open", notes, re.I)
        if (differs > 1 or unreliable) and not flagged:
            out.append(f"{c['comparison_id']} claims more than its design supports")
        for r in rows:
            d = DB["delivery_report"][r["delivery_id"]][0]
            if d["ad_id"] not in c["finding"] or r["delivery_id"] not in c["finding"]:
                out.append(f"{c['comparison_id']} finding omits {r['delivery_id']}")
    return out


def check_decision(case, p):
    out, budget = [], float(case["budget_usd"])
    alloc = json.loads(p["allocations_json"])
    if abs(sum(a["allocation_usd"] for a in alloc) + float(p["unallocated_budget_usd"]) - budget) > 0.01:
        out.append("budget does not reconcile")
    totals = Counter()
    for a in alloc:
        ad, sid, usd = a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]
        totals[sid] += usd
        scope = next((s for s in DB["case_scopes"].get(sid, []) if s["case_id"] == case["case_id"]), None)
        if not scope or scope["eligible"] != 1 or usd <= 0:
            out.append(f"{sid} not eligible")
            continue
        if scope["max_spend_usd"] is not None and totals[sid] > scope["max_spend_usd"]:
            out.append(f"{sid} over scope cap")
        lim = query("ad_limits", "scope_id=? and ad_id=? and reported_on<=? and effective_on<=? order by effective_on desc, reported_on desc limit 1",
                    (sid, ad, case["as_of"], case["as_of"]))
        if lim and lim[0]["max_spend_usd"] is not None and usd > lim[0]["max_spend_usd"]:
            out.append(f"{ad} over ad cap")
        _, _, num, den = recompute(case, ad, sid)
        limit = float(case["secondary_limit_pct"])
        if num is None or not den or (100 * num / den > limit if case["secondary_operator"].startswith("<") else 100 * num / den < limit):
            out.append(f"{ad}/{sid} has no passing secondary result")
    shared = re.search(r"shared cap covers (ad_\d+) and (ad_\d+)", case["question"])
    versions = [(d, float(v)) for d, v in re.findall(r"shared cap published and effective on (\S+) (?:was|is) \$([\d.]+\d)", case["question"]) if d <= case["as_of"]]
    if shared and versions and sum(a["allocation_usd"] for a in alloc if a["ad_variant_id"] in shared.groups()) > max(versions)[1]:
        out.append("over the shared cap")
    return out


def review_notes(case):
    return [why for pattern, why in UNMODELLED.items() if re.search(pattern, case["question"], re.I)]


def evaluate(case, p, trace):
    result = {"evidence": check_evidence(case, p, trace), "reasoning": check_reasoning(case, p),
              "decision": check_decision(case, p)}
    notes = review_notes(case)
    verdict = "FAIL" if any(result.values()) else "REVIEW" if notes else "PASS"
    return verdict, result, notes


def mutation_tests(cases, plans, traces):
    """Break good plans on purpose; each check must notice."""
    case, plan, trace = next(x for x in zip(cases, plans, traces) if x[1]["allocations_json"] != "[]")

    def broken(column, edit):
        bad = copy.deepcopy(plan)
        value = json.loads(bad[column])
        edit(value)
        bad[column] = json.dumps(value)
        return bad

    tests = {
        "overspend": ("decision", broken("allocations_json", lambda v: v[0].update(allocation_usd=10 ** 6))),
        "invented source": ("evidence", broken("evidence_refs_json", lambda v: v.append({"source_id": "outcome-report_999999", "detail": "x"}))),
        "wrong count": ("reasoning", broken("decision_metrics_json", lambda v: v[0].update(qualifying_outcomes=-1))),
    }
    return {name: bool(evaluate(case, bad, trace)[1][area]) for name, (area, bad) in tests.items()}


def pairs(cell):
    return {(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in json.loads(cell)}


def read_traces(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line)["tool_calls"] for line in f]


def main():
    trace_path = ROOT / "code" / "traces.jsonl"
    cases, plans = run(DATA / "marketing_requests.csv", ROOT / "output.csv", trace_path)
    traces = read_traces(trace_path)
    results = [evaluate(*x) for x in zip(cases, plans, traces)]
    tmp = HERE / "sample_predictions.csv"
    _, sample = run(DATA / "sample_marketing_requests.csv", tmp)
    tmp.unlink()
    with open(DATA / "sample_output.csv", newline="", encoding="utf-8") as f:
        gold = {r["case_id"]: r for r in csv.DictReader(f)}
    wrong = [p["case_id"] for p in sample if pairs(p["allocations_json"]) != pairs(gold[p["case_id"]]["allocations_json"])]
    counts = Counter(v for v, _, _ in results)
    caught = mutation_tests(cases, plans, traces)
    summary = [f"Scored cases: {len(results)}. PASS {counts['PASS']}, REVIEW {counts['REVIEW']}, FAIL {counts['FAIL']}.",
               f"Sample allocations matching the worked plans exactly: {len(sample) - len(wrong)} of {len(sample)} (rules were tuned on these).",
               f"Deliberately broken plans caught: {sum(caught.values())} of {len(caught)} ({', '.join(caught)})."]
    lines = ["# Evaluation", "", *summary, "",
             "PASS means the checks below held. It does not show the plan is optimal. Images and video are not interpreted,",
             "and the comparison check looks for overclaiming from known design problems only.", "",
             "| case_id | verdict | evidence | reasoning | decision | notes |", "|---|---|---|---|---|---|"]
    for case, plan, (verdict, r, notes) in zip(cases, plans, results):
        cell = lambda area: "; ".join(r[area]) or "ok"
        note = ("Not modelled: " + ", ".join(notes) + ". ") if notes else ""
        lines.append(f"| {case['case_id']} | {verdict} | {cell('evidence')} | {cell('reasoning')} | {cell('decision')} | {note}{plan['rationale']} |")
    (HERE / "evaluation.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(summary))
    for area in ("evidence", "reasoning", "decision"):
        print(area, Counter(re.sub(r"\S+[_-]\d+\S*", "#", m) for _, r, _ in results for m in r[area]).most_common(5))


if __name__ == "__main__":
    main()
