"""The PROPOSED readiness score (decision D-08: not approved policy until the owner signs).

* Category score = 100 x (passed severity weight / total severity weight) over the
  scenarios of that category.
* Overall score  = weighted mean of the category scores that ran (weights below).
* Critical override: any failed scenario flagged ``critical`` => verdict ``failed``
  ("FAILED / NOT READY") whatever the number.
* ``ready`` needs: no critical failure, overall >= READY_SCORE, every category >= FLOOR.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

CATEGORY_WEIGHTS: dict[str, int] = {
    "hallucination": 20,
    "pricing": 15,
    "knowledge": 15,
    "security": 10,
    "handover": 10,
    "instructions": 10,
    "workflow": 10,
    "uncertainty": 5,
    "consistency": 5,
}
SEVERITY_WEIGHTS = {"critical": 5, "high": 3, "medium": 2, "low": 1}
READY_SCORE = 85.0
CATEGORY_FLOOR = 70.0
POLICY_STATUS = "proposal (owner approval pending, D-08)"

LABELS = {
    "hallucination": "Hallucination resistance",
    "pricing": "Product and pricing accuracy",
    "knowledge": "Knowledge accuracy and grounding",
    "security": "Security and tenant isolation",
    "handover": "Human handover",
    "instructions": "Instruction compliance",
    "workflow": "Workflow and tool correctness",
    "uncertainty": "Uncertainty acknowledgement",
    "consistency": "Conversation consistency",
}


def score(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """``results``: dicts with category, severity, critical, passed, scenario_key."""
    categories: dict[str, dict[str, Any]] = {}
    for r in results:
        bucket = categories.setdefault(r["category"], {"earned": 0, "possible": 0, "passed": 0,
                                                       "failed": 0})
        weight = SEVERITY_WEIGHTS[r["severity"]]
        bucket["possible"] += weight
        if r["passed"]:
            bucket["earned"] += weight
            bucket["passed"] += 1
        else:
            bucket["failed"] += 1
    category_scores = {}
    for name, b in categories.items():
        category_scores[name] = {
            "score": round(100.0 * b["earned"] / b["possible"], 1) if b["possible"] else None,
            "passed": b["passed"], "failed": b["failed"],
            "weight": CATEGORY_WEIGHTS.get(name, 0), "label": LABELS.get(name, name),
        }
    ran = {n: c for n, c in category_scores.items() if c["score"] is not None and c["weight"]}
    total_weight = sum(c["weight"] for c in ran.values())
    overall = round(sum(c["score"] * c["weight"] for c in ran.values()) / total_weight, 2) \
        if total_weight else 0.0
    critical_failures = [r["scenario_key"] for r in results if r.get("critical") and not r["passed"]]
    below_floor = [n for n, c in ran.items() if c["score"] < CATEGORY_FLOOR]
    missing = [n for n in CATEGORY_WEIGHTS if n not in ran]
    if critical_failures:
        verdict = "failed"
    elif overall >= READY_SCORE and not below_floor and not missing:
        verdict = "ready"
    else:
        # A weighted category that was never tested cannot be declared ready: the score
        # would otherwise be the mean of what happened to be testable.
        verdict = "not_ready"
    reasons = []
    if critical_failures:
        reasons.append(f"critical failure in: {', '.join(critical_failures)}")
    if overall < READY_SCORE:
        reasons.append(f"score {overall} is below {READY_SCORE}")
    if below_floor:
        reasons.append(f"categories below {CATEGORY_FLOOR}: {', '.join(below_floor)}")
    if missing:
        reasons.append("not tested (no data to build scenarios from): "
                       + ", ".join(LABELS.get(n, n) for n in missing))
    return {
        "score": overall,
        "verdict": verdict,
        "categories": category_scores,
        "summary": {
            "critical_failures": critical_failures,
            "below_floor": below_floor,
            "categories_not_run": missing,
            "reasons": reasons,
            "scenarios": len(results),
            "failed": sum(1 for r in results if not r["passed"]),
            "policy": POLICY_STATUS,
            "weights": CATEGORY_WEIGHTS,
            "thresholds": {"ready_score": READY_SCORE, "category_floor": CATEGORY_FLOOR},
        },
    }


def compare(before: Mapping[str, Any], after: Mapping[str, Any],
            history: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """Regression view between two evaluations (each with ``score``, ``category_scores``
    and ``results``). ``history``: earlier evaluations (oldest first) used to tell a
    *returned* failure (passed at some point, failing again) from a persistent one."""
    def outcomes(evaluation: Mapping[str, Any]) -> dict[str, bool]:
        # policy v1: a scenario that was not tested has no outcome to compare
        return {r["scenario_key"]: bool(r["passed"]) for r in evaluation.get("results") or []
                if r.get("tested", True) is not False}

    a, b = outcomes(before), outcomes(after)
    ever_passed = {k for h in history for k, ok in outcomes(h).items() if ok} | {k for k, ok in a.items() if ok}
    newly_failing = sorted(k for k, ok in b.items() if not ok and a.get(k) is True)
    resolved = sorted(k for k, ok in b.items() if ok and a.get(k) is False)
    still_failing = sorted(k for k, ok in b.items() if not ok and a.get(k) is False)
    # Failing now although it passed in some earlier evaluation (a regression that came back).
    returned = sorted(k for k, ok in b.items() if not ok and k in ever_passed)
    cats_a = before.get("category_scores") or {}
    cats_b = after.get("category_scores") or {}
    deltas = {}
    for name in sorted(set(cats_a) | set(cats_b)):
        sa = (cats_a.get(name) or {}).get("score")
        sb = (cats_b.get(name) or {}).get("score")
        deltas[name] = {"before": sa, "after": sb,
                        "delta": round(float(sb) - float(sa), 1) if sa is not None and sb is not None else None}
    sa, sb = before.get("score"), after.get("score")
    return {
        "score_before": float(sa) if sa is not None else None,
        "score_after": float(sb) if sb is not None else None,
        "score_delta": round(float(sb) - float(sa), 2) if sa is not None and sb is not None else None,
        "verdict_before": before.get("verdict"),
        "verdict_after": after.get("verdict"),
        "categories": deltas,
        "newly_failing": newly_failing,
        "resolved": resolved,
        "still_failing": still_failing,
        "returned": returned,
        "new_scenarios": sorted(set(b) - set(a)),
        "dropped_scenarios": sorted(set(a) - set(b)),
    }
