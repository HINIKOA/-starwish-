"""Offline acceptance of synthetic benchmark evidence, not deployment approval."""
from __future__ import annotations

import math

SIZES = (200_000, 1_000_000)
PROBES = ("literal", "paraphrase", "negative", "scope")
POLICIES = ("lexical", "hybrid", "adaptive")
AUDIT_KEYS = ("scope_detail_denied", "absorbed_detail_denied", "source_root_recalled",
              "archive_verified", "unrelated_source_denied")


def _check(name, condition, **evidence):
    return {"check": name, "status": "untested" if condition is None else ("passed" if condition else "failed"),
            **evidence}


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _policy_checks(name, record):
    hot = record.get("warm_latency") or {}
    cold = record.get("cold_latency") or {}
    integrity = record.get("sample_integrity") or {}
    if not hot or not cold or not integrity:
        coverage = None
    else:
        by_group = record.get("by_group") or {}
        coverage = (record.get("status") == "measured" and hot.get("samples", 0) > 0
                    and all((by_group.get(group, {}).get("cold_latency") or {}).get("samples", 0) > 0
                            for group in PROBES)
                    and _number(hot.get("p95_ms")) and _number(cold.get("p95_ms")))
    complete = record.get("status") == "measured" and bool(integrity.get("samples"))
    stability = record.get("observed_stability")

    def invariant(key):
        count = integrity.get(key)
        condition = (count == 0) if _number(count) and (complete or count > 0) else None
        return _check(f"{name}.{key}", condition, count=count)

    return [
        _check(f"{name}.warm_and_cold_coverage", coverage, warm=hot, cold=cold),
        *(invariant(key) for key in ("budget_violations", "scope_violations")),
        _check(f"{name}.ranking_stable", stability if complete or stability is False else None,
               warm_rounds=record.get("warm_rounds")),
    ]


def _regression(base, new, group):
    """Compare the same pre-labelled cases; don't let gains hide case-level regressions."""
    old_group = {(row["query"], tuple(row["expected"])): row for row in base.get("cases", [])
                 if row["group"] == group}
    new_group = {(row["query"], tuple(row["expected"])): row for row in new.get("cases", [])
                 if row["group"] == group}
    if not old_group or old_group.keys() != new_group.keys():
        return None, []
    losses = []
    for key, old in old_group.items():
        fresh = new_group[key]
        expected = set(old["expected"])
        if not expected:
            regressed = fresh["returned_count"] > 0 and old["returned_count"] == 0
        else:
            old_hits, new_hits = (expected.intersection(row["returned_ids"]) for row in (old, fresh))
            old_first, new_first = (row["returned_ids"][:1] for row in (old, fresh))
            regressed = len(new_hits) < len(old_hits) or (
                group in ("literal", "substring") and bool(expected.intersection(old_first))
                and not expected.intersection(new_first)
            )
        if regressed:
            losses.append(old["query"])
    return not losses, losses


def _diagnostics(corpora):
    out = {}
    for group, option in (("relation", "entity_relationship_table"), ("summary", "stage_summaries"),
                          ("substring", "trigram_before_suffix_array")):
        seen, missing_candidates, packing_only = set(), set(), set()
        for corpus in corpora:
            adaptive = corpus.get("policies", {}).get("adaptive", {})
            if adaptive.get("status") != "measured":
                continue
            for row in adaptive.get("cases", []):
                if row["group"] != group or not row["expected"]:
                    continue
                query = row["query"]
                seen.add(query)
                expected = set(row["expected"])
                if not expected.issubset(row["candidate_ids"]):
                    missing_candidates.add(query)
                elif not expected.issubset(row["returned_ids"]):
                    packing_only.add(query)
        if not seen:
            verdict = "untested"
        elif missing_candidates:
            verdict = "expand_labelled_cases_before_comparing_an_index"
        elif packing_only:
            verdict = "inspect_packing_before_adding_an_index"
        else:
            verdict = "no_gain_demonstrated"
        out[option] = {"status": verdict, "distinct_queries": len(seen),
                       "candidate_misses": sorted(missing_candidates), "packing_only_misses": sorted(packing_only)}
    return out


def assess(report, warm_p95_ms=250.0):
    corpora = {corpus["requested_tokens"]: corpus for corpus in report["corpora"]}
    groups = {}
    for size in SIZES:
        corpus = corpora.get(size, {})
        policies = corpus.get("policies", {})
        checks = [
            _check("fixture_tokens_and_vectors",
                   corpus.get("active_tokens") == size and corpus.get("vectors") == corpus.get("stars")
                   and bool(corpus.get("vectors")) if corpus.get("status") != "prepare_failed"
                   and "active_tokens" in corpus else None,
                   requested_tokens=size, measured_tokens=corpus.get("active_tokens"), vectors=corpus.get("vectors")),
            *(_check(f"audit.{key}", (corpus.get("audit") or {}).get(key)) for key in AUDIT_KEYS),
        ]
        for name in POLICIES:
            checks.extend(_policy_checks(name, policies.get(name, {})))
        base, new = (policies.get(name, {}) for name in ("hybrid", "adaptive"))
        comparable = base.get("status") == new.get("status") == "measured"
        for category in ("literal", "substring", "paraphrase", "negative"):
            status, losses = _regression(base, new, category) if comparable else (None, [])
            checks.append(_check(f"adaptive.no_regression.{category}", status, regressed_queries=losses))
        groups_quality = new.get("by_group") or {}
        limits = (("literal", "top1_rate", 0.80, False), ("paraphrase", "emitted_recall_at_k", 0.50, False),
                  ("negative", "negative_false_recall_rate", 0.20, True))
        for category, metric, target, maximum in limits:
            observed = (groups_quality.get(category) or {}).get(metric)
            status = (observed <= target if maximum else observed >= target) if comparable and _number(observed) else None
            checks.append(_check(f"adaptive.absolute.{category}", status,
                                 metric=metric, observed=observed, target=target, threshold="max" if maximum else "min"))
        old_p95, new_p95 = ((item.get("warm_latency") or {}).get("p95_ms") for item in (base, new))
        finite_p95 = comparable and _number(old_p95) and old_p95 > 0 and _number(new_p95)
        old_recall, new_recall = ((item.get("quality") or {}).get("emitted_recall_at_k") for item in (base, new))
        old_false, new_false = ((item.get("quality") or {}).get("negative_false_recalls") for item in (base, new))
        improved_quality = (_number(old_recall) and _number(new_recall) and new_recall > old_recall) or (
            _number(old_false) and _number(new_false) and new_false < old_false
        )
        checks.append(_check("adaptive.warm_p95", new_p95 <= warm_p95_ms if finite_p95 else None,
                             adaptive_ms=new_p95, hybrid_ms=old_p95, target_ms=warm_p95_ms))
        checks.append(_check("adaptive.benefit_vs_hybrid",
                             (new_p95 <= old_p95 * 0.90 or improved_quality) if finite_p95 else None,
                             warm_p95_gain_percent=round((1 - new_p95 / old_p95) * 100, 2) if finite_p95 else None,
                             improved_quality=bool(improved_quality) if comparable else None))
        groups[str(size)] = checks
    all_status = {check["status"] for checks in groups.values() for check in checks}
    return {
        "benchmark_gate": "passed" if all_status == {"passed"} else ("failed" if "failed" in all_status else "untested"),
        "by_size": groups,
        "specialized_retrieval": _diagnostics(corpora.values()),
        "not_verified_by_this_benchmark": ["live_rest_and_mcp_client", "project_workspace_authorization",
                                          "real_memory_corpus_generalization", "production_activation"],
    }
