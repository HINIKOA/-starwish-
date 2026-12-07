"""Opt-in lifecycle probes using an existing test model and a disposable soul.

Run with python -m tests.memory_lifecycle_live --model-config <isolated config.json>.
Only synthetic text is sent to the model. Credentials and replies are not reported.
"""

import argparse
import copy
import json
import os
import tempfile
import traceback
import uuid
from pathlib import Path
from unittest.mock import patch


def report(name, **data):
    print(json.dumps({"probe": name, **data}, ensure_ascii=False), flush=True)


def run(donor):
    from fastapi.testclient import TestClient

    from app import agent, config, context, core, maintenance, stars, upstream
    from app.core.store import write_core
    from app.db import get_conn, read_events
    from app.evolve import review
    from app.server import app

    with patch.object(config, "CONFIG_PATH", donor):
        model = config.load_config()
    cfg = copy.deepcopy(config.DEFAULT_CONFIG)
    cfg["llm"].update(model["llm"], compact_tokens=2400, context_tokens=24000, timeout=75)
    cfg["evolve"].update(enabled=False, nudge_interval=3, approval="always", review_memory=False)
    cfg["embed"]["enabled"] = False
    cfg["proxy"].update(inject=True, log_to_archive=False)
    ready = context.main_ready(cfg)
    with patch.object(config, "load_config", side_effect=lambda: copy.deepcopy(cfg)):
        report("model-readiness", chat=ready, maintenance=maintenance.llm_ready())
        if not ready:
            return False

        nonce = lambda prefix: f"{prefix}-{uuid.uuid4().hex[:10].upper()}"
        core_code, star_code, archived = nonce("CORE"), nonce("STAR"), nonce("LOCK")
        native_counts = lambda: memory_counts(get_conn)

        with TestClient(app) as client:
            seed = core.load_core()
            seed["sections"]["owner"]["content"] = f"本验收的虚构登记口令是 {core_code}。"
            write_core(seed)
            fact = f"《叶脉剧场》的梅雨天坐标是 {star_code}。"
            star = stars.add_star(fact, classify=False)
            ask = "请给出虚构登记口令以及《叶脉剧场》的梅雨天坐标。缺失则写未知，不要猜。只回答两个值。"

            def proxy(text, inject=True):
                return client.post(
                    "/v1/chat/completions",
                    json={"model": cfg["llm"]["model"], "messages": [{"role": "user", "content": text}]},
                    headers={"x-starwish-session": nonce("NEW"), "x-starwish-inject": "1" if inject else "0"},
                )

            def reply(r):
                return r.json()["choices"][0]["message"].get("content") or "" if r.status_code == 200 else ""

            wire = []
            build = upstream.build

            def check_wire(*args, **kwargs):
                url, headers, payload = build(*args, **kwargs)
                content = json.dumps(payload, ensure_ascii=False)
                wire.append([code in content for code in (core_code, star_code)])
                return url, headers, payload

            with patch.object(upstream, "build", new=check_wire):
                off, on = proxy(ask, False), proxy(ask)
                star_only = proxy("《叶脉剧场》的梅雨天坐标是什么？只写坐标，不要猜。")
            recalled = str(star["id"]) in on.headers.get("x-starwish-recalled", "").split(",")
            controls = off.status_code == on.status_code == 200
            transport_pass = controls and recalled and wire[:2] == [[False, False], [True, True]]
            injection_pass = transport_pass and core_code in reply(on) and (
                star_code in reply(on) or star_code in reply(star_only)) and not any(
                    x in reply(off) for x in (core_code, star_code))
            report("fresh-proxy-injection", passed=injection_pass, recall_id=recalled,
                   transport_pass=transport_pass, outbound_canaries=wire,
                   star_in_saved_summary=star_code in star["summary"],
                   core_in_positive=core_code in reply(on), star_in_positive=star_code in reply(on),
                   star_in_separate_query=star_code in reply(star_only),
                   canary_in_negative=any(x in reply(off) for x in (core_code, star_code)),
                   status=[off.status_code, on.status_code, star_only.status_code])

            cfg["evolve"]["enabled"] = True
            dialogues = [
                "我用三次纸本星标卡盘点，先按标题拼字把重复卡叠起来，结果漏掉了同题但不同馆藏编号的卡。这个方法为什么不可靠？",
                "我重做过了：先遮住标题，按馆藏编号归组；再用馆藏楼层核对，双人独立复核。后来发现一件例外：借展卡须查借展簿，不可归入本馆重复项。这样的话，第一遍怎样检查最稳？",
                "这回按编号、楼层、借展簿、双人签名四关再清点，终于三批都与样本清单吻合。以后做纸本星标卡盘点还是这个流程。请帮我把刚才出错的原因用两句话说明。",
            ]
            statuses = []
            for prompt in dialogues:
                r = proxy(prompt)
                s = client.get("/api/evolve/status").json()
                statuses.append((r.status_code, s.get("iters_since_skill"), s.get("last_review") is not None))
            idle = review.wait_idle(90)
            s = client.get("/api/evolve/status").json()
            result = s.get("last_review") or {}
            pending = client.get("/api/skills/pending").json()
            before = {x["name"] for x in client.get("/api/skills").json()}
            proposal_ops = [(x.get("pending_id"), x.get("name")) for x in result.get("skills") or []
                            if x.get("op") == "create" and x.get("staged")]
            qualified = False
            applied = False
            for pid, name in proposal_ops:
                match = next((x for x in pending if x.get("id") == pid), None)
                if not match or name in before or name is None:
                    continue
                contents = json.dumps(match, ensure_ascii=False)
                if not all(w in contents for w in ("编号", "借展")):
                    continue
                qualified = True
                approval = client.post(f"/api/skills/pending/{pid}/approve")
                subsequent = client.get(f"/api/skills/{name}")
                applied = (approval.status_code == subsequent.status_code == 200
                           and all(w in subsequent.json().get("content", "") for w in ("编号", "借展")))
                break
            counter_pass = statuses[:2] == [(200, 1, False), (200, 2, False)] and statuses[2][:2] == (200, 0)
            skill_pass = (counter_pass and idle and bool(result.get("ok")) and result.get("turns") == 3
                          and qualified and applied)
            report("background-skill-review", passed=skill_pass, counters=statuses, idle=idle,
                   review_ok=result.get("ok"), turns=result.get("turns"), staged=result.get("staged"),
                   proposed_then_approved=qualified and applied)
            cfg["evolve"]["enabled"] = False

            before_memory = native_counts()
            first = client.post("/api/agent/chat", json={
                "text": f"虚构叙事练习《密柜页册》有一条验收用设定：密柜验印是 {archived}。"
                        "本次只讨论虚构设定，不存为星或核心。只回复收到，不要重复编号。"})
            if first.status_code != 200 or not first.json().get("ok"):
                report("agent-compact-history", passed=False, first_request_status=first.status_code)
                return False
            info = None
            for i in range(1, 6):
                filler = ("石墙被雨水浸湿，木架在窗边留下一道阴影。河堤的值班人清点纸页后离开。"
                          "檐角渐渐亮起来，但远处仍旧没有钟声。") * 13
                r = client.post("/api/agent/chat", json={"text": f"第 {i} 段练习，只回复收到：\n{filler}"})
                if r.status_code != 200 or not r.json().get("ok"):
                    break
                info = r.json().get("compacted")
                if info:
                    break
            path = agent.history_path()
            disk = json.loads(path.read_text("utf-8")) if path.exists() else []
            summary = [m for m in disk if str(m.get("content", "")).startswith(context.SUMMARY_TAG)]
            summarized = any(archived in m["content"] for m in summary)
            original_gone = not any(m["role"] == "user" and archived in m["content"] for m in disk)
            disk_restart = False

        # New application lifespan, no previous client or in-memory conversation.
        with TestClient(app) as reopened:
            h = reopened.get("/api/agent/history").json().get("history", [])
            disk_restart = (h == disk)
            after_memory = native_counts()
        jobs_seen = any(e.get("type") == "context_compact" for e in read_events(100))
        compact_pass = bool(info and info["by_llm"] and info["after"] < info["before"] and summarized
                            and original_gone and disk_restart and jobs_seen)
        report("agent-compact-history", passed=compact_pass, compact=info, summary_retained=summarized,
               older_message_removed=original_gone, reload_matches=disk_restart,
               event_logged=jobs_seen, changed_long_term_memory=after_memory != before_memory)
        return injection_pass and skill_pass and compact_pass


def memory_counts(get_conn):
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM stars").fetchone()[0]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-config", type=Path, required=True)
    args = parser.parse_args()
    if not args.model_config.is_file():
        parser.error("model configuration not found")
    with tempfile.TemporaryDirectory(prefix="starwish-memory-lifecycle-") as tmp:
        os.environ.update(STARWISH_SOUL_DIR=tmp, STARWISH_NO_EMBED_BOOT="1", STARWISH_NO_WATCH="1",
                          STARWISH_NO_SCHEDULER="1", STARWISH_NO_DAILY="1")
        for key in ("STARWISH_WATCH_CODEX_ONLY_SESSION", "STARWISH_CODEX_DELEGATION_SOURCE",
                    "STARWISH_CODEX_DELEGATION_TARGET"):
            os.environ.pop(key, None)
        try:
            passed = run(args.model_config.resolve())
        except Exception as exc:
            tail = traceback.extract_tb(exc.__traceback__)[-5:]
            report("runtime-error", error_type=type(exc).__name__,
                   frames=[f"{Path(frame.filename).name}:{frame.lineno}" for frame in tail])
            passed = False
        raise SystemExit(0 if passed else 1)
