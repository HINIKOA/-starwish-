from copy import deepcopy
import unittest

from tools.memory_retrieval_assessment import AUDIT_KEYS, POLICIES, PROBES, SIZES, assess


def case(group, query, expected, candidates, returned):
    return {"group": group, "query": query, "expected": expected, "candidate_ids": candidates,
            "returned_ids": returned, "returned_count": len(returned)}


def report():
    cases = [
        case("literal", "exact", [1], [1], [1]),
        case("substring", "punctuation", [2], [2], [2]),
        case("paraphrase", "alternate wording", [3], [3], [3]),
        case("negative", "unknown", [], [], []),
    ]
    complete = {
        "status": "measured", "cases": cases, "warm_rounds": 2, "observed_stability": True,
        "warm_latency": {"samples": 8, "p95_ms": 100}, "cold_latency": {"samples": 4, "p95_ms": 200},
        "sample_integrity": {"samples": 12, "budget_violations": 0, "scope_violations": 0},
        "quality": {"negative_false_recalls": 0, "emitted_recall_at_k": 1},
        "by_group": {probe: {"cold_latency": {"samples": 1}} for probe in PROBES},
    }
    for group, metric, value in (("literal", "top1_rate", 1), ("paraphrase", "emitted_recall_at_k", 1),
                                 ("negative", "negative_false_recall_rate", 0)):
        complete["by_group"][group][metric] = value
    groups = [{"requested_tokens": size, "status": "measured", "active_tokens": size, "vectors": 10, "stars": 10,
               "audit": {k: True for k in AUDIT_KEYS}, "policies": {p: deepcopy(complete) for p in POLICIES}}
              for size in SIZES]
    for group in groups:
        group["policies"]["adaptive"]["warm_latency"]["p95_ms"] = 80
    return {"corpora": groups}


class BenchmarkAssessmentTest(unittest.TestCase):
    def test_both_scales_required_and_limitations_remain_explicit(self):
        result = report()
        assessment = assess(result)
        self.assertEqual(assessment["benchmark_gate"], "passed")
        self.assertIn("live_rest_and_mcp_client", assessment["not_verified_by_this_benchmark"])
        result["corpora"].pop()
        self.assertEqual(assess(result)["benchmark_gate"], "untested")

    def test_partial_run_preserves_known_boundary_failure(self):
        result = report()
        adaptive = result["corpora"][1]["policies"]["adaptive"]
        adaptive.update(status="partial", cold_latency=None, observed_stability=None)
        adaptive["sample_integrity"]["scope_violations"] = 1
        checks = {check["check"]: check["status"] for check in assess(result)["by_size"]["1000000"]}
        self.assertEqual(checks["adaptive.scope_violations"], "failed")
        self.assertEqual(checks["adaptive.warm_and_cold_coverage"], "untested")
        self.assertEqual(checks["adaptive.budget_violations"], "untested")

    def test_new_unanswered_false_return_fails_even_if_average_is_unchanged(self):
        result = report()
        result["corpora"][0]["policies"]["adaptive"]["cases"][-1] = case("negative", "unknown", [], [5], [5])
        checks = {check["check"]: check for check in assess(result)["by_size"]["200000"]}
        self.assertEqual(checks["adaptive.no_regression.negative"]["regressed_queries"], ["unknown"])
        self.assertEqual(checks["adaptive.no_regression.negative"]["status"], "failed")

    def test_packing_failure_does_not_recommend_another_index(self):
        result = report()
        for corpus in result["corpora"]:
            corpus["policies"]["adaptive"]["cases"].append(case("summary", "what changed", [1, 2], [1, 2], [1]))
        diagnostic = assess(result)["specialized_retrieval"]["stage_summaries"]
        self.assertEqual(diagnostic["distinct_queries"], 1)
        self.assertEqual(diagnostic["status"], "inspect_packing_before_adding_an_index")
