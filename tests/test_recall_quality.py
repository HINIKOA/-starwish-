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

    def test_fact_recall_rejects_the_wrong_field_and_subject_in_both_routes(self):
        nominal = self.add("银湾影厅包场票票面是捌拾元，背面盖章。")
        other = self.add("银湾影城包场票折后实付陆拾元。")
        before_discount = self.add("银湾影厅包场票折前实付柒拾元，折后价格待确认。")
        query = "银湾影厅包场票折后实付多少？"
        with (patch.object(semantic, "active", return_value=("small", "fixture", "")),
              patch.object(semantic, "min_sim", return_value=0.50),
              patch.object(semantic, "search", return_value={nominal: 0.92, other: 0.90, before_discount: 0.88})):
            result = stars.recall(query, 240)
        self.assertEqual((result["items"], result["used_tokens"], result["text"]), ([], 0, ""))
        self.assertEqual([stars.get_star(sid)["recall_count"] for sid in (nominal, other, before_discount)], [0, 0, 0])

        paid = self.add("银湾影厅包场票折后实际支付了伍拾圆整。")
        self.assertEqual([row["id"] for row in stars.recall(query, 240, bump=False)["items"]], [paid])

    def test_fact_recall_checks_period_and_keeps_partial_answer(self):
        self.add("青湾工坊本月纸墨支出：七十二。")
        self.add("青湾工坊上月灯油支出：三十。")
        question = "青湾工坊本月灯油支出是多少？"
        self.assertEqual(stars.recall(question, 240, bump=False)["items"], [])

        correct = self.add("青湾工坊本月灯油支出：二十八。")
        query = "青湾工坊本月灯油支出是多少，退款手续费是多少？"
        self.assertEqual([row["id"] for row in stars.recall(query, 240, bump=False)["items"]], [correct])

        free = self.add("青湾工坊明确免收退款手续费。")
        self.assertEqual({row["id"] for row in stars.recall(query, 240, bump=False)["items"]}, {correct, free})

    def test_fact_recall_does_not_mistake_place_or_schedule_for_a_value(self):
        self.add("莲溪车站退票窗口在东厅，工作日照常开放。")
        self.add("莲溪车站售票窗口在下午六点关门。")
        self.add("沉木巡检记录每月归档，巡检负责人尚未公布。")
        self.add("沉木巡检负责人仍为空白。")
        for query in ("莲溪车站退票窗口几点关门？", "沉木巡检负责人叫什么？"):
            with self.subTest(query=query):
                self.assertEqual(stars.recall(query, 240, bump=False)["items"], [])
        closing = self.add("莲溪车站退票窗口下午五点半关门。")
        lead = self.add("沉木巡检负责人是周宁。")
        for query, expected in (("莲溪车站退票窗口几点关门？", closing), ("沉木巡检负责人叫什么？", lead)):
            with self.subTest(query=query):
                self.assertEqual([row["id"] for row in stars.recall(query, 240, bump=False)["items"]], [expected])

    def test_fact_recall_requires_explicit_tax_total(self):
        query = "星津采办本季度采购发票含税总额是多少？"
        self.add("星津采办本季度采购发票金额是1500元，税额另核算。")
        self.add("星津采办本季度采购发票不含税总额是1600元。")
        self.add("星津采办本季度采购发票未含税金额：1630元。")
        self.assertEqual(stars.recall(query, 240, bump=False)["items"], [])

        total = self.add("星津采办本季度采购发票价税合计：1850元。")
        self.assertEqual([row["id"] for row in stars.recall(query, 240, bump=False)["items"]], [total])

    def test_fact_recall_accepts_equivalent_value_phrasing(self):
        cases = (
            ("锦泉茶楼雅间折后实付多少？", "锦泉茶楼雅间收条：优惠后交了八十八元。"),
            ("呈丰码头东门服务窗口几点关门？", "呈丰码头东门服务窗口办公时间截止到17:40。"),
            ("桔舟车站退票窗口几点关门？", "桔舟车站退票窗口关闭时间为夜里七点半。"),
            ("藤雾书库的借阅回执要保存多久？", "藤雾书库的借阅回执留存期是十八个月。"),
            ("从杉谷广场游客中心到公交站步行多久？", "杉谷广场游客中心到公交站走路要6分钟。"),
        )
        for question, text in cases:
            with self.subTest(question=question):
                sid = self.add(text)
                self.assertEqual([r["id"] for r in stars.recall(question, 240, bump=False)["items"]], [sid])

    def test_colloquial_replacement_cost_requires_the_service_and_document(self):
        self.add("澄井艺术中心校园借阅证挂失费17元。")
        self.add("澄井艺术中心访客证补办费26元。")
        self.add("澄井艺术中心的入场票35元，校园借阅证补办须现场登记。")
        questions = ("澄井艺术中心补一张校园借阅证得花几块钱？",
                     "澄井艺术中心的校园借阅证补办要掏多少？")
        for query in questions:
            self.assertEqual(stars.recall(query, 240, bump=False)["items"], [])
        fee = self.add("澄井艺术中心补领校园借阅证每本收费二十五元。")
        for query in questions:
            self.assertEqual([r["id"] for r in stars.recall(query, 240, bump=False)["items"]], [fee])

    def test_colloquial_deposit_preserves_role_location_and_inherited_subject(self):
        self.add("蘅沙剧园北厅排练间预留金300元。")
        self.add("蘅沙剧园西厅排练间押金310元。")
        self.add("蘅沙剧园西厅道具柜预留金320元。")
        self.add("蘅沙剧园西厅排练间另行登记但北厅排练间预留金340元。")
        self.add("流岩剧园西厅排练间预留金330元。")
        ticket = self.add("蘅沙剧园入场票票面价80元。")
        query = "蘅沙剧园西厅排练间预留金是好多钱？"
        compound = "蘅沙剧园票面价多少，以及西厅排练间预留金是好多钱？"
        self.assertEqual(stars.recall(query, 240, bump=False)["items"], [])
        self.assertEqual([r["id"] for r in stars.recall(compound, 240, bump=False)["items"]], [ticket])
        deposit = self.add("蘅沙剧园西厅排练间预留金需要交280元。")
        self.assertEqual([r["id"] for r in stars.recall(query, 240, bump=False)["items"]], [deposit])
        self.assertEqual({r["id"] for r in stars.recall(compound, 240, bump=False)["items"]}, {ticket, deposit})

    def test_fact_recall_checks_date_object_window_and_event(self):
        cases = (
            ("溪弯诊所3月17日的挂号手续费是多少？",
             "溪弯诊所3月16日的挂号手续费10元。", "溪弯诊所3月17号挂号手续费为18元。"),
            ("林声化验室的取样记录要保存多久？",
             "林声化验室的交接记录保存三年。", "林声化验室的取样记录留存两年。"),
            ("新坝大厅东门领证窗口晚上几点关门？",
             "新坝大厅西门领证窗口晚上七点关门。", "新坝大厅东门领证窗口前台截止至18:20。"),
            ("青岚声学馆的机房噪声上限多少分贝？",
             "青岚声学馆的内厅噪声上限45分贝。", "青岚声学馆机房限值60分贝。"),
            ("微砾剧社这次停演要赔多少？",
             "微砾剧社上次停演需要赔偿四十元。", "微砾剧社本次停演需赔二十元。"),
        )
        for question, decoy, answer in cases:
            with self.subTest(question=question):
                self.add(decoy)
                self.assertEqual(stars.recall(question, 240, bump=False)["items"], [])
                sid = self.add(answer)
                self.assertEqual([r["id"] for r in stars.recall(question, 240, bump=False)["items"]], [sid])

    def test_fact_recall_does_not_drop_gate_at_punctuation_or_weekend(self):
        self.add("云径茶社票面标价为36元，退款手续费待定。")
        self.add("云径茶厂超时费每小时5元。")
        self.add("渔岸陶坊工作日活动每个小时收60元。")
        self.add("朴沙站今年每月填表一次，去年巡检6次。")
        for question in ("云径茶社超时费怎么收，以及退款手续费多少？",
                         "渔岸陶坊周末活动每个小时收多少钱？", "朴沙站今年要巡检几次？"):
            with self.subTest(question=question):
                self.assertEqual(stars.recall(question, 240, bump=False)["items"], [])
        count = self.add("朴沙站今年巡检4次。")
        self.assertEqual([r["id"] for r in stars.recall("朴沙站今年要巡检几次？", 240, bump=False)["items"]], [count])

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

    def test_structured_literal_uses_raw_evidence_without_vectors(self):
        self.add("prefix: fan:pwm=170%/retry#04")
        self.add("other status", tags=["70%/retry"])
        right = self.add("Status: FAN:PWM=70%/RETRY#04")
        version = self.add("deployment notes", summary="Release V0.12.8.")
        self.add("Release v0.12.80 and v0.12.8.1")
        self.add("Release v0.12.8-rc1")
        cases = (
            ("70%/retry", [right]),
            ("fan:pwm=70%/retry#04", [right]),
            ("fan:pwm=70%/retry#05", []),
            ("v0.12.8", [version]),
            ("v0.12", []),
            ("retry=7", []),
        )
        with patch.object(semantic, "search") as vector:
            for policy in ("hybrid", "adaptive"):
                config.update_config({"memory": {"retrieval_policy": policy, "semantic": True}})
                for query, expected in cases:
                    with self.subTest(policy=policy, query=query):
                        trace = {}
                        result = stars.recall(query, 180, bump=False, limit_candidates=1, trace=trace)
                        self.assertEqual([row["id"] for row in result["items"]], expected)
                        self.assertEqual(trace["reason"], "structured_literal")
                        self.assertEqual(trace["ranked_ids"], expected)
            vector.assert_not_called()

    def test_adaptive_structured_literal_respects_scope_and_active_rows_before_limit(self):
        config.update_config({"memory": {"retrieval_policy": "adaptive"}})
        spec = dict(source="watch:codex", session="target")
        self.add("release v1.4.2", source="watch:codex", session="other")
        removed = self.add("removed record v1.4.2", **spec)
        fused = self.add("fused record v1.4.2", **spec)
        parent = self.add("parent release note", **spec)
        visible = self.add("published record v1.4.2", **spec)
        with db.get_conn() as conn:
            conn.execute("UPDATE stars SET deleted_at=1 WHERE id=?", (removed,))
            conn.execute("UPDATE stars SET fused_into=? WHERE id=?", (parent, fused))
        with (patch.dict(os.environ, {"STARWISH_WATCH_CODEX_ONLY_SESSION": "target"}),
              patch.object(db, "FTS_OK", False)):
            result = stars.recall("v1.4.2", 180, bump=False, limit_candidates=1)
        self.assertEqual([row["id"] for row in result["items"]], [visible])

    def test_adaptive_structured_literal_does_not_take_over_natural_questions(self):
        config.update_config({"memory": {"retrieval_policy": "adaptive", "semantic": True}})
        row = self.add("The control board alarm 70%/retry means a broken fan.")
        with (patch.object(semantic, "active", return_value=("small", "fixture", "")),
              patch.object(semantic, "min_sim", return_value=0.50),
              patch.object(semantic, "search", return_value={row: 0.71}) as vector):
            trace = {}
            result = stars.recall("What triggers 70%/retry?", 180, bump=False, trace=trace)
            self.assertEqual([item["id"] for item in result["items"]], [row])
            self.assertEqual(trace["route"], "hybrid")
            vector.assert_called_once()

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
