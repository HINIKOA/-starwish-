"""Isolated, reproducible end-to-end memory retrieval benchmark."""
from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import platform
import random
import subprocess
import sys
import tempfile
import time

from memory_retrieval_fixture import FACTS, JUDGMENTS, filler
from memory_retrieval_assessment import POLICIES, PROBES, assess

REPO = Path(__file__).resolve().parents[1]
SEED = 271828
MARKER = "starwish-retrieval-benchmark-v1"
FIXED_TIME = 1767225600
SCOPE = "STARWISH_WATCH_CODEX_ONLY_SESSION"


def _fit(text, remaining, count):
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if count(text[:mid]) <= remaining:
            lo = mid
        else:
            hi = mid - 1
    prefix = text[:lo]
    return prefix + "\u8bb0" * (remaining - count(prefix))


def _prepare(args, root):
    from app import archive, config, db, semantic, stars

    cfg = config.update_config({"memory": {"semantic": True, "fuse_auto": False},
                                "embed": {"provider": args.model, "auto_download": False, "threads": args.threads}})
    active = semantic.active(cfg)
    if not active or active[0] != args.model:
        raise RuntimeError(f"Local {args.model} ONNX model and dependencies must already be installed")
    db.init_db()
    if not db.FTS_OK or not db.HAS_JIEBA:
        raise RuntimeError("The reference benchmark requires SQLite FTS5 and jieba")

    total = 0
    ids = {}
    pending = []
    first_sha = sha256()
    evidence_text = "Firsthand source: calibration seal was green."
    rel = archive.append_messages([{"content": evidence_text, "t": FIXED_TIME}], "source-fixture", "bench", "2026-01-01")
    raw_lines = (config.SOUL_DIR / rel).read_text("utf-8").splitlines()
    with db.get_conn() as conn:
        def flush():
            if not pending:
                return
            vecs = semantic.embed([text for _, text in pending], cfg, active)
            if vecs is None or len(vecs) != len(pending) or any(not v.any() for v in vecs):
                raise RuntimeError("The local embedding engine did not produce all vectors")
            conn.executemany("INSERT INTO embeddings(star_id, model, vec) VALUES (?, ?, ?)",
                             ((sid, active[1], vec.tobytes()) for (sid, _), vec in zip(pending, vecs)))
            pending.clear()

        def insert(title, body, session=None, absorbed_by=None):
            nonlocal total
            sid = conn.execute(
                "INSERT INTO stars(content,summary,created_at,source,session,fused_into) VALUES (?,?,?,?,?,?)",
                (body, title, FIXED_TIME, "watch:codex" if session else "benchmark", session or "", absorbed_by)
            ).lastrowid
            if absorbed_by is None:
                stars._index(conn, sid, body, title, [])
                total += db.estimate_tokens(body)
                pending.append((sid, f"{title}\n{body}"))
                first_sha.update((title + "\0" + body + "\0").encode("utf-8"))
            if len(pending) >= 64:
                flush()
            return sid

        for key, title, body in FACTS:
            session = {"scoped": "bench-target", "unscoped": "bench-other"}.get(key)
            ids[key] = insert(title, body, session)
        origin_root = insert("Source chain fixture", "Calibration log with a seal color in the archived transcript.")
        origin_leaf = insert("Source leaf", "Calibration seal linked to original notes.", absorbed_by=origin_root)
        conn.execute("UPDATE stars SET fused_from=? WHERE id=?", (json.dumps([origin_leaf]), origin_root))
        conn.execute("INSERT INTO star_archive_refs VALUES (?, ?, 0, 1, ?)",
                     (origin_leaf, rel, archive.range_digest(raw_lines)))
        for title, body in filler(SEED):
            if total == args.size:
                break
            if db.estimate_tokens(body) > args.size - total:
                body = _fit(body, args.size - total, db.estimate_tokens)
            insert(title, body)
        flush()
    with db.get_conn() as conn:
        counted = db.active_memory_tokens(conn)
        count, vectors = conn.execute(
            "SELECT COUNT(*), (SELECT COUNT(*) FROM embeddings WHERE model=?) FROM stars "
            "WHERE deleted_at IS NULL AND fused_into IS NULL", (active[1],)
        ).fetchone()
    if counted != total or total != args.size or vectors != count:
        raise RuntimeError(f"Invalid fixture: requested={args.size} estimated={total} cached={counted} rows={count} vectors={vectors}")
    manifest = {
        "active_tokens": counted, "stars": count, "vectors": vectors, "model": active[1],
        "corpus_sha256": first_sha.hexdigest(),
        "cases": [{"group": group, "query": query, "expected": [ids[key] for key in keys], "scope": scope}
                  for group, query, keys, scope in JUDGMENTS],
        "origin": {"root": origin_root, "leaf": origin_leaf, "text": evidence_text},
        "scope_ids": [ids["scoped"], ids["unscoped"]],
    }
    (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return manifest


def _sample(case, budget, k):
    from app import stars
    from app.db import estimate_tokens

    if case["scope"] is None:
        os.environ.pop(SCOPE, None)
    else:
        os.environ[SCOPE] = case["scope"]
    trace = {}
    start = time.perf_counter_ns()
    result = stars.recall(case["query"], budget, bump=False, trace=trace)
    elapsed = (time.perf_counter_ns() - start) / 1_000_000
    text = result["text"]
    emitted = [item["id"] for item in result["items"]]
    ranked = trace.get("ranked_ids", [])
    return {"group": case["group"], "query": case["query"], "expected": case["expected"],
            "candidate_ids": ranked[:k], "returned_ids": emitted[:k],
            "returned_count": len(emitted), "used_tokens": result["used_tokens"],
            "budget_ok": estimate_tokens(text) == result["used_tokens"] <= budget,
            "scope_ok": case["scope"] is None or set(ranked + emitted) <= set(case["expected"]),
            "route": trace.get("route"), "route_reason": trace.get("reason"),
            "decision": result.get("reason"), "ms": elapsed}


def _worker(args):
    root = Path(os.environ.get("STARWISH_SOUL_DIR", "")).resolve()
    if not root.name.startswith("starwish-memory-bench-") or (root / ".benchmark").read_text("ascii") != MARKER:
        raise RuntimeError("Refusing to run outside a dedicated temporary benchmark directory")
    if args.worker == "prepare":
        data = _prepare(args, root)
        from app.embed import models
        from sqlite3 import sqlite_version

        fingerprints = {}
        for name in models.LOCAL[args.model]["files"]:
            digest = sha256()
            with (models.model_dir(args.model) / name).open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            fingerprints[name] = digest.hexdigest()
        return {**{key: data[key] for key in ("active_tokens", "stars", "vectors", "model", "corpus_sha256")},
                "model_files_sha256": fingerprints, "sqlite": sqlite_version,
                "dependencies": {name: version(name) for name in ("numpy", "onnxruntime", "tokenizers", "jieba")}}
    from app import config, db, stars

    db.init_db()
    config.update_config({"memory": {"retrieval_policy": args.policy}})
    data = json.loads((root / "manifest.json").read_text("utf-8"))
    cases = data["cases"]
    if args.worker == "cold":
        case = next(case for case in cases if case["group"] == args.probe)
        return _sample(case, args.budget, args.top_k)
    if args.worker == "audit":
        scope = next(case for case in cases if case["group"] == "scope")
        os.environ[SCOPE] = scope["scope"]
        forbidden_id = next(i for i in data["scope_ids"] if i not in scope["expected"])
        denied_direct = stars.recall_detail(forbidden_id, bump=False) is None
        os.environ.pop(SCOPE)
        ids = data["origin"]
        source = stars.recall_source(ids["root"], ids["leaf"])
        recalled = stars.recall("Calibration log", args.budget, bump=False)
        return {"scope_detail_denied": denied_direct,
                "absorbed_detail_denied": stars.recall_detail(ids["leaf"], bump=False) is None,
                "source_root_recalled": any(item["provenance"]["root_id"] == ids["root"] for item in recalled["items"]),
                "archive_verified": bool(source and ids["text"] in source["raw"]
                                         and source["provenance"]["archive"]["status"] == "verified"),
                "unrelated_source_denied": stars.recall_source(ids["root"], forbidden_id) is None}
    for case in cases:
        _sample(case, args.budget, args.top_k)
    rounds = []
    rng = random.Random(SEED)
    for _ in range(args.rounds):
        order = list(range(len(cases)))
        rng.shuffle(order)
        rounds.append([_sample(cases[i], args.budget, args.top_k) for i in order])
    return rounds


def _child(root, args, mode, size, policy="hybrid", probe="literal"):
    env = {**os.environ, "STARWISH_SOUL_DIR": str(root), "STARWISH_NO_WATCH": "1",
           "STARWISH_NO_DAILY": "1", "STARWISH_NO_EMBED_BOOT": "1", "PYTHONIOENCODING": "utf-8"}
    for name in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS"):
        env[name] = str(args.threads)
    env.pop(SCOPE, None)
    command = [sys.executable, "-B", str(Path(__file__).resolve()), "--worker", mode,
               "--size", str(size), "--policy", policy, "--probe", probe, "--model", args.model,
               "--threads", str(args.threads), "--budget", str(args.budget), "--top-k", str(args.top_k),
               "--rounds", str(args.rounds)]
    result = subprocess.run(command, cwd=REPO, env=env, capture_output=True, encoding="utf-8",
                            timeout=args.timeout, check=False)
    if result.returncode:
        raise RuntimeError(f"{size}/{policy}/{mode} failed ({result.returncode}):\n{result.stderr}")
    return json.loads(result.stdout.strip().splitlines()[-1])


def _latency(samples):
    if not samples:
        return None
    vals = sorted(samples)
    return {"samples": len(vals), "p50_ms": round(vals[math.ceil(0.50 * len(vals)) - 1], 3),
            "p95_ms": round(vals[math.ceil(0.95 * len(vals)) - 1], 3)}


def _quality(samples):
    positive = [s for s in samples if s["expected"]]
    negative = [s for s in samples if not s["expected"]]

    def ratio(values):
        return round(sum(values) / len(values), 4) if values else None

    def retrieval(field):
        return ratio([len(set(s[field]) & set(s["expected"])) / len(s["expected"]) for s in positive])

    return {
        "positive_cases": len(positive), "negative_cases": len(negative),
        "candidate_recall_at_k": retrieval("candidate_ids"), "emitted_recall_at_k": retrieval("returned_ids"),
        "top1_rate": ratio([bool(s["returned_ids"]) and s["returned_ids"][0] in s["expected"] for s in positive]),
        "negative_false_recalls": sum(bool(s["returned_count"]) for s in negative),
        "negative_false_recall_rate": ratio([bool(s["returned_count"]) for s in negative]),
        "budget_violations": sum(not s["budget_ok"] for s in samples),
        "scope_violations": sum(not s["scope_ok"] for s in samples),
    }


def _attempt(info, root, args, mode, size, policy="hybrid", probe="literal"):
    try:
        return _child(root, args, mode, size, policy, probe)
    except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError, IndexError) as exc:
        info["errors"].append({"stage": mode, "policy": policy,
                               "probe": probe if mode == "cold" else None, "message": str(exc)[-1600:]})
        return None


def _policy_report(rounds, cold, complete):
    first = rounds[0] if rounds else []
    warm = [s for batch in rounds for s in batch]
    groups = sorted({s["group"] for s in first + cold})
    return {
        "status": "measured" if complete else ("partial" if warm or cold else "failed"),
        "warm_rounds": len(rounds),
        "quality": _quality(first) if first else None,
        "sample_integrity": {"samples": len(warm) + len(cold),
                             "budget_violations": sum(not row["budget_ok"] for row in warm + cold),
                             "scope_violations": sum(not row["scope_ok"] for row in warm + cold)},
        "observed_stability": len({
            tuple((s["query"], s["group"], tuple(s["expected"]), tuple(s["candidate_ids"]), tuple(s["returned_ids"]))
                  for s in sorted(batch, key=lambda s: (s["query"], s["expected"])))
            for batch in rounds}) == 1 if len(rounds) >= 2 else None,
        "by_group": {g: {**_quality([s for s in first if s["group"] == g]),
                         "warm_latency": _latency([s["ms"] for s in warm if s["group"] == g]),
                         "cold_latency": _latency([s["ms"] for s in cold if s["group"] == g])}
                     for g in groups},
        "warm_latency": _latency([s["ms"] for s in warm]),
        "cold_latency": _latency([s["ms"] for s in cold]),
        "routes": dict(Counter(s["route"] or "none" for s in first)),
        "cases": first, "cold_cases": cold,
    }


def _report(args):
    report = {"format": MARKER, "seed": SEED, "k": args.top_k, "budget_tokens": args.budget,
              "platform": platform.platform(), "cpu": platform.processor(),
              "python": platform.python_version(), "threads": args.threads,
              "warm_rounds": args.rounds, "cold_rounds_per_group": args.cold_rounds,
              "cold_definition": "First recall in fresh process, after setup; OS file cache not flushed",
              "corpora": []}
    for size in args.sizes:
        with tempfile.TemporaryDirectory(prefix="starwish-memory-bench-") as tmp:
            root = Path(tmp)
            (root / ".benchmark").write_text(MARKER, "ascii")
            print(f"Preparing {size:,} tokens...", file=sys.stderr, flush=True)
            info = {"requested_tokens": size, "errors": [], "policies": {}}
            report["corpora"].append(info)
            prepared = _attempt(info, root, args, "prepare", size)
            if prepared is None:
                info["status"] = "prepare_failed"
                continue
            info.update(prepared)
            info.update(status="measuring", audit=_attempt(info, root, args, "audit", size))
            for policy in POLICIES:
                print(f"Measuring {size:,} tokens / {policy}...", file=sys.stderr, flush=True)
                rounds = _attempt(info, root, args, "warm", size, policy)
                cold = []
                if rounds:
                    for group in PROBES * args.cold_rounds:
                        sample = _attempt(info, root, args, "cold", size, policy, group)
                        if sample is None:
                            break
                        cold.append(sample)
                complete = (rounds is not None and len(rounds) == args.rounds
                            and len(cold) == len(PROBES) * args.cold_rounds)
                info["policies"][policy] = _policy_report(rounds or [], cold, complete)
            info["status"] = "partial" if info["errors"] else "measured"
    report["assessment"] = assess(report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=int, default=[200_000, 1_000_000])
    parser.add_argument("--budget", type=int, default=600)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--cold-rounds", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=3600, help="Per worker, in seconds")
    parser.add_argument("--model", choices=("small", "m3"), default="small")
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--output", type=Path, help="New JSON path; never overwrites an existing report")
    parser.add_argument("--worker", choices=("prepare", "warm", "cold", "audit"), help=argparse.SUPPRESS)
    parser.add_argument("--size", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--policy", choices=POLICIES, default="hybrid", help=argparse.SUPPRESS)
    parser.add_argument("--probe", choices=PROBES, default="literal", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if min(args.budget, args.top_k, args.rounds, args.cold_rounds, args.timeout, args.threads) <= 0:
        parser.error("Budget, K, rounds, timeout and threads must be positive.")
    if args.worker:
        if not args.size or args.size < 2_000:
            parser.error("The fixture needs at least 2,000 tokens.")
        sys.path.insert(0, str(REPO))
        print(json.dumps(_worker(args), ensure_ascii=True))
        return
    if min(args.sizes) < 2_000:
        parser.error("The fixture needs at least 2,000 tokens.")
    if len(set(args.sizes)) != len(args.sizes):
        parser.error("Corpus sizes must not repeat.")
    if args.output and args.output.exists():
        parser.error(f"Report already exists: {args.output}")
    report = _report(args)
    result = json.dumps(report, indent=2, ensure_ascii=True) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(result)
        print(args.output.resolve())
    else:
        print(result, end="")
    if any(corpus["errors"] for corpus in report["corpora"]):
        sys.exit(2)


if __name__ == "__main__":
    main()
