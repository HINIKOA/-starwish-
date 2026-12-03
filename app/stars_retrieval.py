"""Evidence-gated candidate retrieval for model-facing memory recall."""
from __future__ import annotations

import json
import math
import re

from . import db, semantic

_TITLE = re.compile(r"《\s*([^《》]{1,60}?)\s*》")
_CJK = re.compile(r"[\u3400-\u9fff]+")
_WORDS = re.compile(r"[a-z0-9]+")
_TERMS = re.compile(r"[\u3400-\u9fff]{2,}|[a-z0-9]{2,}")
_FILLER = re.compile(
    r"改(?:规则|版)[前后]|什么时候|是什么意思|怎么回事|原来的|现在的|旧版本?|新版本?"
    r"|请问|主人|用户|什么|怎么|如何|为何|哪些|哪里|何时|是否|多少|当前|最新|原先|原来|以前|之前|现在"
    r"|[吗呢吧呀]|\b(?:what|when|where|who|how|is|are|the|of|and|for|please)\b", re.I
)
_GENERAL = {"规则", "约定", "记录", "情况", "设定", "含义", "内容", "要求", "意思", "是在", "是指", "一个", "它的", "里的"}
_VECTOR_MARGIN = 0.05
_IDENTIFIER = re.compile(r"(?<![a-z0-9_-])(?=[a-z0-9_-]*[0-9])[a-z][a-z0-9]*[-_][a-z0-9]+(?:[-_][a-z0-9]+)*(?![a-z0-9_-])")
_NUMBER = r"(?:\d+(?:[.．]\d+)?|[零〇一二两三四五六七八九十百千万亿]+)"
_FACT_SLOTS = (
    (re.compile(r"密码|口令|通行码"),
     re.compile(r"(?:密码|口令|通行码)\s*(?:是|为|设为|[:：=])\s*[^\s，。？?；;]{2,}")),
    (re.compile(r"(?:金额|保额|费用|价格|预算|售价).{0,10}(?:多少|几|何)"),
     re.compile(_NUMBER + r"\s*(?:元|块|美元|港币|欧元|人民币)|[¥￥$€]\s*\d")),
    (re.compile(r"(?:周期|时长|期限|耗时).{0,10}(?:多久|多少|几年|几天|几小时)"),
     re.compile(r"(?:周期|时长|期限|耗时)\s*(?:约为|大约|通常为|是|为|约|需|[:：=])?\s*"
                + _NUMBER + r"\s*(?:秒钟?|分钟?|小时|天|日|周|个月|月|年)(?!期)")),
)
_NON_ANSWER = re.compile(r"^(?:什么|多少|未知|不详|待定|未定|无记录|未记录)")


def work_titles(text: str) -> set[str]:
    return {value.strip().casefold() for value in _TITLE.findall(text) if value.strip()}


def _focus(query: str) -> str:
    return " ".join(_FILLER.sub(" ", _TITLE.sub(" ", query.casefold())).strip(" ？?。！!：:").split())


def _terms(focus: str) -> set[str]:
    return {term for term in db.query_terms(focus) if _TERMS.fullmatch(term) and term not in _GENERAL}


def _evidence(row, focus: str, terms: set[str], titles: set[str]) -> float:
    doc = " ".join((row["content"], row["summary"], row["tags"] or "")).casefold()
    doc_titles = work_titles(doc)
    if titles and doc_titles and not (titles & doc_titles):
        return 0.0
    literal = " ".join(doc.split())
    if focus and focus in literal:
        if _CJK.search(focus):
            if len(focus) > 1 or focus not in db.STOP_CHARS:
                return 1.0
        elif re.search(r"(?<![a-z0-9])" + re.escape(focus) + r"(?![a-z0-9])", literal):
            return 1.0
    if not focus:
        return 1.0 if titles & doc_titles else 0.0

    # Titles establish scope, not evidence that the requested detail exists.
    subject = _TITLE.sub(" ", doc)
    latin = set(_WORDS.findall(subject))
    matched = {term for term in terms if term in (latin if term.isascii() else subject)}
    ratio = len(matched) / len(terms) if terms else 0.0
    if ratio >= 0.5 or len(matched) >= 2:
        return 0.77 + 0.23 * ratio
    if titles & doc_titles:
        # With a precise work, a short focus such as the rope in a particular story can use one character.
        if matched or (len(focus) == 2 and _CJK.fullmatch(focus)
                       and any(ch not in db.STOP_CHARS and ch in subject for ch in focus)):
            return 0.79
    if any(len(term) >= (4 if term.isascii() else 3) for term in matched):
        return 0.78
    if any(run[i:i + 3] in subject for run in _CJK.findall(focus)
           for i in range(len(run) - 2) if not any(part in _GENERAL for part in (run[i:i + 2], run[i + 1:i + 3]))):
        return 0.78
    return 0.0


def _lexical_rows(conn, focus: str, terms: set[str], titles: set[str], limit: int, scope_ids: set[int] | None):
    search_text = " ".join((focus, *sorted(titles)))
    q = db.fts_query(search_text) or (
        db.fts_query(search_text, unigram=True) if len(search_text.strip()) == 1 else ""
    )
    scope_sql = " AND s.id IN (SELECT value FROM json_each(?))" if scope_ids is not None else ""
    scope_params = (json.dumps(sorted(scope_ids)),) if scope_ids is not None else ()
    if q and db.FTS_OK:
        return conn.execute(
            "SELECT s.id,s.content,s.summary,s.tags,bm25(stars_fts) AS distance FROM stars_fts f "
            "JOIN stars s ON s.id=f.rowid WHERE stars_fts MATCH ? AND s.deleted_at IS NULL AND s.fused_into IS NULL "
            f"{scope_sql} ORDER BY distance,s.id LIMIT ?", (q, *scope_params, limit)).fetchall()
    needles = list(dict.fromkeys([focus, *sorted(titles), *sorted(terms, key=lambda t: (-len(t), t))]))[:12]
    needles = [t for t in needles if t and (_CJK.search(t) or _WORDS.search(t))]
    if not needles:
        return []
    clauses = " OR ".join("(instr(lower(s.content),?)>0 OR instr(lower(s.summary),?)>0)" for _ in needles)
    return conn.execute(
        "SELECT s.id,s.content,s.summary,s.tags,0 AS distance FROM stars s WHERE s.deleted_at IS NULL "
        f"AND s.fused_into IS NULL AND ({clauses}){scope_sql} ORDER BY s.id LIMIT ?",
        (*[t for t in needles for _ in range(2)], *scope_params, limit)).fetchall()


def _plain_literal(query: str, focus: str, row) -> bool:
    # Skip vectors only for narrow literal lookups, never for questions or fuzzy coverage scores.
    if not 2 <= len(focus) <= 40 or focus != " ".join(query.casefold().split()):
        return False
    if any(ch in focus for ch in "?？。！!，,；;"):
        return False
    for field in ("content", "summary"):
        value = " ".join(row[field].casefold().split())
        if re.search(r"(?<![a-z0-9])" + re.escape(focus) + r"(?![a-z0-9])", value):
            return True
    return False


def _supports_requested_fact(text: str, slots) -> bool:
    for slot in slots:
        matches = slot.finditer(text)
        if not any(not _NON_ANSWER.match(re.split(r"[:：=]|设为|是|为", m[0], maxsplit=1)[-1].strip())
                   for m in matches):
            return False
    return True


def _adaptive_admission(query: str, titles: set[str]):
    """Constrain explicit references and typed fact requests independently of similarity."""
    identifiers = set(_IDENTIFIER.findall(query.casefold()))
    slots = [value for question, value in _FACT_SLOTS if question.search(query)]
    if not (identifiers or titles or slots):
        return None

    def admits(row):
        # Tags can help find candidates, but are not evidence of an answer.
        text = (row["content"] + "\n" + row["summary"]).casefold()
        return (identifiers.issubset(_IDENTIFIER.findall(text))
                and (not titles or bool(titles & work_titles(text)))
                and _supports_requested_fact(text, slots))

    return admits


def candidates(conn, query: str, cfg: dict, limit: int = 200, *,
               scope_ids: set[int] | None = None, trace: dict | None = None) -> dict[int, float]:
    if trace is None:
        trace = {}
    policy = (cfg.get("memory") or {}).get("retrieval_policy", "hybrid")
    if policy not in ("lexical", "adaptive", "hybrid"):
        policy = "hybrid"
    trace.update(policy=policy, route="none", lexical_candidates=0, semantic_candidates=0)
    if scope_ids is not None and not scope_ids:
        return {}
    focus, titles = _focus(query), work_titles(query)
    if not titles and not (_CJK.search(focus) or _WORDS.search(focus)):
        return {}
    terms = _terms(focus)
    rows = _lexical_rows(conn, focus, terms, titles, limit, scope_ids)
    admission = _adaptive_admission(query, titles) if policy == "adaptive" else None
    eligible = [(r, score) for r in rows
                if (admission is None or admission(r)) and (score := _evidence(r, focus, terms, titles)) > 0]
    best = min((r["distance"] for r, _ in eligible), default=0.0)
    # BM25 only orders evidence-backed hits; document length should not dominate close matches.
    scores = {r["id"]: strength * (0.94 + 0.06 * (r["distance"] / best if best < 0 else 1.0))
              for r, strength in eligible}
    trace.update(route="lexical", lexical_candidates=len(scores))
    if policy == "lexical":
        return scores
    if policy == "adaptive" and len(eligible) == 1 and len(rows) < limit and not titles \
            and _plain_literal(query, focus, eligible[0][0]):
        trace["reason"] = "unambiguous_literal"
        return scores
    try:
        if policy == "adaptive":
            active = semantic.active(cfg)
            if not active or active[0] not in ("small", "m3"):
                trace["reason"] = "local_semantic_unavailable"
                return scores
        trace["route"] = "hybrid"
        scope = {"scope_ids": scope_ids} if scope_ids is not None else {}
        if policy == "adaptive":
            scope["local_only"] = True
            scope["cache_matrix"] = True
        sims = semantic.search(conn, query, cfg, **scope)
        if sims:
            active = semantic.active(cfg)
            floor = semantic.min_sim(cfg, active[0] if active else "small")
            sims = {sid: sim for sid, sim in sims.items() if math.isfinite(sim)
                    and (sid in scores or sim >= min(1.0, floor + _VECTOR_MARGIN))}
            if admission is not None and sims:
                evidence = conn.execute(
                    "SELECT id, content, summary FROM stars WHERE deleted_at IS NULL AND fused_into IS NULL "
                    f"AND id IN ({','.join('?' * len(sims))})", tuple(sims)
                )
                allowed = {row["id"] for row in evidence if admission(row)}
                trace["semantic_rejected_by_evidence"] = len(sims) - len(allowed)
                sims = {sid: sim for sid, sim in sims.items() if sid in allowed}
            trace["semantic_candidates"] = len(sims)
            for sid, score in semantic.relevance(sims, cfg).items():
                scores[sid] = max(scores.get(sid, 0.0), score)
    except Exception:
        trace.update(route="lexical", reason="semantic_error")
    return scores
