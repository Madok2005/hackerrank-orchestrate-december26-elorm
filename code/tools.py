"""The agent's tools. Every call is logged, so the evaluator can see what was retrieved."""
import math, re, sqlite3
from collections import defaultdict
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "dataset"


def load(table):
    con = sqlite3.connect(f"file:{DATA / (table + '.sqlite')}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(f"select * from {table}")]
    con.close()
    return rows


def group(rows, key):
    out = defaultdict(list)
    for r in rows:
        out[r[key]].append(r)
    return out


def latest(rows, as_of):
    visible = [r for r in rows if r["reported_on"] <= as_of]
    return max(visible, key=lambda r: r["reported_on"]) if visible else None


# Notes in the experiment export that break or weaken a comparison.
BROKEN = {r"audience expansion|replenish": "one arm was refilled outside the assignment roster",
          r"household overlap|cannot clear": "arm populations may overlap",
          r"no cross-list": "repeat participants cannot be ruled out",
          r"unlinked roster": "replay accounts skipped the eligibility check",
          r"check .*still open": "outcome verification was still open at booking"}
EXTRA = {r"CTA difference": "CTA", r"destination\.|different advertised": "destination",
         r"different languages": "language"}


class Tools:
    def __init__(self):
        self.scopes = group(load("case_scopes"), "case_id")
        self.ads = {a["ad_id"]: a for a in load("ads")}
        self.deliveries = group(load("delivery_report"), "scope_id")
        self.delivery = {d["delivery_id"]: d for rows in self.deliveries.values() for d in rows}
        self.outcomes = group(load("outcome_reports"), "delivery_id")
        self.secondary = group(load("secondary_reports"), "delivery_id")
        self.limits = group(load("ad_limits"), "scope_id")
        self.ab = group(load("ab_tests"), "comparison_id")
        self.segments = group(load("video_segment_metrics"), "delivery_id")
        self.briefs = {}
        for path in sorted((DATA / "campaign_briefs").glob("*.md")):
            text = path.read_text(encoding="utf-8")
            found = re.search(r"campaign_\d+", text)
            if found:
                self.briefs[found.group()] = (path.name, text)
        self.log = []

    def _record(self, tool, args, ids):
        self.log.append({"tool": tool, "args": args, "returned": ids})

    def get_brief(self, campaign_id):
        name, text = self.briefs.get(campaign_id, (None, ""))
        fields = dict(re.findall(r"\*\*(Primary metric|Qualifying outcome|Total budget|Testing allowance|Decision deadline)\*\* (.+)", text))
        self._record("get_brief", {"campaign_id": campaign_id}, [name] if name else [])
        return fields

    def get_scopes(self, case_id):
        rows = sorted(self.scopes.get(case_id, []), key=lambda s: s["scope_id"])
        self._record("get_scopes", {"case_id": case_id}, [s["scope_id"] for s in rows])
        return rows

    def list_ads(self, scope_id, campaign_id, as_of):
        by_ad = defaultdict(list)
        for d in self.deliveries.get(scope_id, []):
            ad = self.ads.get(d["ad_id"])
            if d["delivery_date"] <= as_of and ad and ad["ad_source"] == "campaign" and ad["campaign_id"] == campaign_id:
                by_ad[d["ad_id"]].append(d["delivery_id"])
        self._record("list_ads", {"scope_id": scope_id, "as_of": as_of}, sorted(by_ad))
        return sorted(by_ad.items())

    def query_performance(self, case, ad_id, delivery_ids):
        """Pool the reports visible at the cutoff for one ad."""
        as_of = case["as_of"]
        m = dict(spend=0.0, outcomes=0, num=0, den=0, refs=[], primary="confirmed", secondary="confirmed")
        for d in delivery_ids:
            m["spend"] += self.delivery[d]["spend_usd"]
            o = latest([r for r in self.outcomes.get(d, []) if r["event"] == case["success_event"]], as_of)
            s = latest([r for r in self.secondary.get(d, []) if r["metric"] == case["secondary_metric"]], as_of)
            if o is None or o["count"] is None:
                m["primary"] = "pending" if o else "unavailable"
            else:
                m["outcomes"] += o["count"]
                m["refs"].append((o["report_id"], f"{o['count']} qualifying outcomes for {ad_id} ({d})"))
            if s is None or s["numerator"] is None:
                m["secondary"] = "pending" if s else "unavailable"
                if s:
                    m["refs"].append((s["report_id"], f"Secondary count pending for {ad_id}, expected {s['settles_on']}"))
            else:
                m["num"] += s["numerator"]
                m["den"] += s["denominator"]
                m["refs"].append((s["report_id"], f"{s['numerator']} of {s['denominator']} over {s['window_days']} days for {ad_id}"))
        if m["secondary"] == "confirmed" and not m["den"]:
            m["secondary"] = "unavailable"
        confirmed = m["secondary"] == "confirmed"
        m["rate"] = round(100 * m["num"] / m["den"], 2) if confirmed else None
        limit = float(case["secondary_limit_pct"])
        ok = {"<=": lambda a: a <= limit, ">=": lambda a: a >= limit,
              "<": lambda a: a < limit, ">": lambda a: a > limit}[case["secondary_operator"]]
        m["meets"] = ok(100 * m["num"] / m["den"]) if confirmed else None
        self._record("query_performance", {"ad_id": ad_id, "deliveries": delivery_ids, "as_of": as_of},
                     [r for r, _ in m["refs"]])
        return m

    def get_ad_limit(self, scope_id, ad_id, as_of):
        rows = [r for r in self.limits.get(scope_id, []) if r["ad_id"] == ad_id
                and r["reported_on"] <= as_of and r["effective_on"] <= as_of]
        row = max(rows, key=lambda r: (r["effective_on"], r["reported_on"])) if rows else None
        self._record("get_ad_limit", {"scope_id": scope_id, "ad_id": ad_id, "as_of": as_of},
                     [row["limit_id"]] if row else [])
        return row

    def inspect_creative(self, ad_id):
        """Copy, CTA and media file. Pixels and audio are not interpreted."""
        ad = self.ads[ad_id]
        path = DATA / ad["media_path"] if ad["media_path"] else None
        kind = "text only" if not path else ("video" if path.suffix == ".mp4" else "image")
        self._record("inspect_creative", {"ad_id": ad_id}, [ad_id])
        return {"copy": ad["ad_copy"] or "", "cta": ad["cta"] or "", "media": ad["media_path"], "kind": kind,
                "media_found": bool(path and path.is_file())}

    def segment_metrics(self, delivery_ids, as_of):
        rows = [s for d in delivery_ids for s in self.segments.get(d, []) if s["reported_on"] <= as_of
                and s["cta_clicks"] is not None and s["playbacks_at_start"]]
        self._record("segment_metrics", {"deliveries": delivery_ids}, [s["segment_report_id"] for s in rows])
        return rows

    def get_comparisons(self, scope_ids, as_of):
        out = []
        for cid, rows in sorted(self.ab.items()):
            rows = [r for r in rows if r["reported_on"] <= as_of
                    and self.delivery[r["delivery_id"]]["scope_id"] in scope_ids]
            if len(group(rows, "arm_id")) >= 2:
                out.append((cid, rows))
        self._record("get_comparisons", {"scopes": sorted(scope_ids), "as_of": as_of}, [c for c, _ in out])
        return out

    def assess_comparison(self, case, cid, rows):
        """Decide what a completed comparison can support, using its notes and the served ads."""
        arms = sorted(group(rows, "arm_id").items())
        notes = " ".join(r["assignment_method"] + " " + r["changed_element"] for r in rows)
        results = []
        for arm, arm_rows in arms:
            ids = sorted(r["delivery_id"] for r in arm_rows)
            ad_id = self.delivery[ids[0]]["ad_id"]
            results.append((arm, ad_id, ids, self.query_performance(case, ad_id, ids), self.inspect_creative(ad_id)))
        first = results[0][4]
        fields = [("ad copy", "copy"), ("CTA", "cta"), ("media", "media")]
        varied = [n for n, k in fields if any(r[4][k] != first[k] for r in results[1:])]
        same = [n for n, _ in fields if n not in varied]
        for pattern, name in EXTRA.items():
            if re.search(pattern, notes, re.I) and name not in varied:
                varied.append(name)
        broken = [why for pattern, why in BROKEN.items() if re.search(pattern, notes, re.I)]
        multi = len(varied) > 1 or bool(re.search(r"changed in both", notes))

        lines = []
        for arm, ad_id, ids, m, _ in results:
            primary = f"{m['outcomes']} outcomes on ${m['spend']:g}" if m["primary"] == "confirmed" else f"primary {m['primary']}"
            second = (f"{m['num']}/{m['den']} = {m['rate']}% ({'meets' if m['meets'] else 'fails'} limit)"
                      if m["rate"] is not None else f"secondary {m['secondary']}")
            lines.append(f"{arm} ({ad_id}, {', '.join(ids)}): {primary}; {second}.")
        if broken:
            lines.append("Not reliable for a creative claim: " + "; ".join(broken) + ".")
        elif multi:
            lines.append("Compares whole ads only: more than one element differs, so no single element gets credit.")
        elif len(results) == 2 and all(r[3]["primary"] == "confirmed" for r in results):
            a, b = results[0][3], results[1][3]
            # Rough Poisson check on outcomes per dollar.
            scale = a["spend"] / b["spend"] if b["spend"] else 1
            spread = math.sqrt(a["outcomes"] + b["outcomes"] * scale ** 2)
            noisy = not spread or abs(a["outcomes"] - b["outcomes"] * scale) / spread < 1.96
            lines.append("The gap in outcomes per dollar is within chance at these counts, so treat it as directional."
                         if noisy else "The gap in outcomes per dollar is larger than chance alone would easily produce.")
        else:
            lines.append("No settled two-arm contrast on the primary metric.")
        held = same + ([] if broken else ["audience", "placement"])
        return {"status": "analyzed", "comparison_id": cid, "arms": [a for a, _ in arms],
                "varied": varied or [rows[0]["changed_element"]], "held_fixed": held,
                "finding": " ".join(lines)}
