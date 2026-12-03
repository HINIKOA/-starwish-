import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import config, db, semantic, stars


class RecallQualityTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="starwish-recall-quality-")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        paths = patch.multiple(config, SOUL_DIR=root, CONFIG_PATH=root / "config.json", DB_PATH=root / "soul.db",
                               STATE_PATH=root / "state.json", EVENTS_PATH=root / "events.jsonl",
                               ARCHIVE_DIR=root / "archive", SNAPSHOT_DIR=root / "snapshots")
        paths.start()
        self.addCleanup(paths.stop)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("STARWISH_WATCH_CODEX_ONLY_SESSION", None)
        config.CONFIG_PATH.write_text(json.dumps({"memory": {"semantic": False}}), encoding="utf-8")

    def add(self, text, **kw):
        return stars.add_star(text, classify=False, **kw)["id"]

    def test_low_evidence_does_not_recall_or_bump(self):
        ids = [self.add("云杉书院每天校对手稿，译本按编号复核。"),
               self.add("鸭子常在水边觅食。"),
               self.add("纸灯读书会制定了边读边划线的规则。")]
        for q in ("云像鸭子吗？", "鸭子会做光合作用吗？", "木卫三的轨道周期是多少？"):
            with self.subTest(query=q):
                r = stars.recall(q, 180)
                self.assertEqual((r["items"], r["used_tokens"], r["text"]), ([], 0, ""))
        self.assertTrue(stars.search("云像鸭子吗？"), "Panel search still allows exploratory fuzzy hits.")
        self.assertEqual([stars.get_star(i)["recall_count"] for i in ids], [0, 0, 0])

    def test_exact_mixed_and_focused_cjk_queries_still_match(self):
        coffee = self.add("主人每天早上喝冰美式咖啡，不加糖。")
        atlas = self.add("Project Atlas 的上线日期定在 12 月 15 日。")
        coriander = self.add("主人讨厌香菜。")
        self.add("星际导航会有新规则。")
        for q, expected in (("咖啡", coffee), ("Atlas 上线", atlas), ("主人讨厌什么菜", coriander)):
            with self.subTest(query=q):
                self.assertEqual(stars.recall(q, 180, bump=False)["items"][0]["id"], expected)

    def test_work_boundary_and_ambiguous_subject(self):
        main = self.add("《松汀邮局》约定：雨夜回执系蓝绳。")
        side = self.add("《松汀邮局外传》约定：雨夜回执系白绳。")
        for q, expected in (("《松汀邮局》回执系什么绳？", main),
                            ("《松汀邮局外传》回执系什么绳？", side)):
            r = stars.recall(q, 160, bump=False)
            self.assertEqual([x["id"] for x in r["items"]], [expected])
        ambiguous = stars.recall("雨夜回执系什么绳？", 150, bump=False)
        self.assertEqual(ambiguous.get("reason"), "competing_work_titles")
        self.assertEqual(ambiguous["items"], [])
        self.assertEqual(stars.recall("《松汀邮局》冷核聚变推进器是什么？", 180, bump=False)["items"], [])

    def test_semantic_only_hit_stays_but_at_floor_is_not_enough(self):
        coat = self.add("我在低温天气穿羽绒服。")
        distractor = self.add("新书上周正式出版。")
        with (patch.object(semantic, "active", return_value=("small", "fixture", "")),
              patch.object(semantic, "min_sim", return_value=0.50)):
            with patch.object(semantic, "search", return_value={coat: 0.71, distractor: 0.505}):
                r = stars.recall("保暖外套推荐", 180, bump=False)
                self.assertEqual([x["id"] for x in r["items"]], [coat])
            with patch.object(semantic, "search", return_value={distractor: 0.505}):
                self.assertEqual(stars.recall("保暖外套推荐", 180, bump=False)["items"], [])

    def test_budget_checks_actual_emitted_text_including_explicit_zero(self):
        for i in range(5):
            self.add(f"青石测温实验 #{i}：用同一支探针在校准后重复测水温，记录误差和每一轮的对照条件。")
        for budget in (0, 1, 8, 45, 70, 120, 220):
            with self.subTest(budget=budget):
                r = stars.recall("青石测温实验", budget, bump=False)
                self.assertEqual(r["budget_tokens"], budget)
                self.assertEqual(r["used_tokens"], db.estimate_tokens(r["text"]))
                self.assertLessEqual(r["used_tokens"], budget)
        self.assertTrue(stars.recall("青石测温实验", 70, bump=False)["items"])

    def test_adaptive_literal_query_skips_vectors_but_paraphrase_keeps_them(self):
        config.update_config({"memory": {"retrieval_policy": "adaptive", "semantic": True}})
        atlas = self.add("Project Atlas 的上线日期定在 12 月 15 日。")
        coat = self.add("我在低温天气穿羽绒服。")
        with (patch.object(semantic, "active", return_value=("small", "fixture", "")),
              patch.object(semantic, "min_sim", return_value=0.50),
              patch.object(semantic, "search", return_value={coat: 0.72}) as vector):
            trace = {}
            r = stars.recall("Project Atlas", 180, bump=False, trace=trace)
            self.assertEqual([item["id"] for item in r["items"]], [atlas])
            self.assertEqual(trace["reason"], "unambiguous_literal")
            vector.assert_not_called()
            trace = {}
            r = stars.recall("保暖外套推荐", 180, bump=False, trace=trace)
            self.assertEqual([item["id"] for item in r["items"]], [coat])
            self.assertEqual(trace["route"], "hybrid")
            self.assertTrue(vector.call_args.kwargs["local_only"])

    def test_adaptive_does_not_use_a_remote_vector_service(self):
        config.update_config({"memory": {"retrieval_policy": "adaptive", "semantic": True}})
        with (patch.object(semantic, "active", return_value=("api", "remote", "")),
              patch.object(semantic, "search") as vector):
            trace = {}
            r = stars.recall("保暖外套推荐", 180, bump=False, trace=trace)
            self.assertEqual(r["items"], [])
            self.assertEqual(trace["reason"], "local_semantic_unavailable")
            vector.assert_not_called()

    def test_adaptive_requires_exact_identifiers_and_fact_evidence_not_topic_similarity(self):
        config.update_config({"memory": {"retrieval_policy": "adaptive", "semantic": True}})
        wrong_revision = self.add("Nimbus-12-beta 的发布费用是 65 元，编号必须保留。")
        right_revision = self.add("Nimbus-12 的发布费用是 90 元，发票保留一周。")
        same_work = self.add("《河灯旅店》客房钥匙放在门口柜台。")
        other_work = self.add("《河灯旅店外传》客房设备的通行码是 TEST-7201。")
        generic = self.add("天文馆拟复核这批透镜的工位记录，设备方案下周会上说明。")
        with (patch.object(semantic, "active", return_value=("small", "fixture", "")),
              patch.object(semantic, "min_sim", return_value=0.5),
              patch.object(semantic, "search", return_value={sid: 0.83 for sid in
                           (wrong_revision, right_revision, same_work, other_work, generic)})):
            for query, expected in (
                ("Nimbus-12 的发布费用是多少？", [right_revision]),
                ("Nimbus-13 的发布费用是多少？", []),
                ("《河灯旅店》客房设备的通行码是什么？", []),
                ("《河灯旅店外传》客房设备的通行码是什么？", [other_work]),
                ("天文馆设备的检定周期是多少？", []),
            ):
                with self.subTest(query=query):
                    result = stars.recall(query, 240, bump=False)
                    self.assertEqual([item["id"] for item in result["items"]], expected)

        calibration = self.add("天文馆设备的检定周期为 30 天，到期复核。")
        result = stars.recall("天文馆设备的检定周期是多少？", 240, bump=False)
        self.assertEqual([item["id"] for item in result["items"]], [calibration])

    def test_session_filter_precedes_lexical_and_vector_top_k_and_detail(self):
        import numpy as np

        hidden = self.add("Project Atlas: off-scope.", source="watch:codex", session="other-session")
        visible = self.add("Project Atlas: in scope.", source="watch:codex", session="this-session")
        with patch.dict(os.environ, {"STARWISH_WATCH_CODEX_ONLY_SESSION": "this-session"}):
            r = stars.recall("Project Atlas", 180, bump=False, limit_candidates=1)
            self.assertEqual([item["id"] for item in r["items"]], [visible])
            self.assertIsNone(stars.recall_detail(hidden, bump=False))
            self.assertEqual(stars.recall_detail(visible, bump=False)["id"], visible)
            with db.get_conn() as conn:
                conn.executemany("INSERT INTO embeddings(star_id, model, vec) VALUES (?, 'fixture', ?)",
                                 [(hidden, np.array([1, 0], dtype="float32").tobytes()),
                                  (visible, np.array([0.8, 0.6], dtype="float32").tobytes())])
                with (patch.object(semantic, "active", return_value=("small", "fixture", "")),
                      patch.object(semantic, "min_sim", return_value=0.5),
                      patch.object(semantic, "embed", return_value=[np.array([1, 0], dtype="float32")])):
                    sims = semantic.search(conn, "test", config.load_config(), limit=1, scope_ids={visible})
                    self.assertEqual(set(sims), {visible})

    def test_no_fts_fallback_does_not_treat_sql_wildcards_as_terms(self):
        self.add("Project Atlas 的上线日期定在 12 月 15 日。")
        with patch.object(db, "FTS_OK", False):
            self.assertEqual(stars.recall("%_", 180, bump=False)["items"], [])
            self.assertTrue(stars.recall("Project Atlas", 180, bump=False)["items"])

    def test_mcp_fallback_is_also_within_the_explicit_budget(self):
        from mcp_server import recall

        self.add("青石测温实验使用校准过的热电偶。")
        for limit in (0, 1, 12, 70):
            for query in ("青石测温实验", "无相关档案"):
                with self.subTest(query=query, limit=limit):
                    self.assertLessEqual(db.estimate_tokens(recall(query, limit)), limit)

    def test_assistant_tool_and_index_share_the_recall_scope(self):
        from app import agent

        visible = self.add("纸灯工程的上线时间是星期四。", tags=["范围内"], source="watch:codex", session="target")
        hidden = self.add("纸灯工程的上线时间是星期五。", tags=["范围外"], source="watch:codex", session="other")
        config.update_config({"memory": {"recall_budget_default": 170}})
        with patch.dict(os.environ, {"STARWISH_WATCH_CODEX_ONLY_SESSION": "target"}):
            view = stars.recall_index()
            self.assertEqual(view["count"], 1)
            self.assertNotIn("范围外", view["text"])
            got = agent.run_tool("search_memory", {"query": "纸灯工程", "limit": 1})
            self.assertEqual([row["id"] for row in got["results"]], [visible])
            self.assertEqual(got["results"][0]["provenance"]["root_id"], visible)
            self.assertLessEqual(db.estimate_tokens(json.dumps(got, ensure_ascii=False)), 170)
            self.assertEqual(agent.run_tool("search_memory", {"query": ""})["results"], [])
        self.assertEqual([stars.get_star(i)["recall_count"] for i in (visible, hidden)], [0, 0])
