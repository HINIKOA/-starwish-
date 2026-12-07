"""Evidence-gated candidate retrieval for model-facing memory recall."""
from __future__ import annotations

import json
import math
import re
import unicodedata
from typing import NamedTuple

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
_STRUCTURED_FORM = re.compile(r"[a-z0-9][a-z0-9_.:/%#=-]{1,62}[a-z0-9]")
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


def _structured_literal(query: str) -> str | None:
    text = query.strip().lower()
    if (_STRUCTURED_FORM.fullmatch(text) and re.search(r"[a-z]", text)
            and re.search(r"[0-9]", text) and re.search(r"[.:/%#=]", text)):
        return text
    return None


def _structured_scores(conn, literal: str, limit: int, scope_ids: set[int] | None) -> dict[int, float]:
    # The word index drops separators; validate raw text before truncating to top K.
    boundary = re.compile(
        r"(?<![a-z0-9_-])(?<![a-z0-9]\.)" + re.escape(literal) + r"(?![a-z0-9_-]|\.[a-z0-9])",
        re.IGNORECASE | re.ASCII,
    )
    scope_sql = " AND id IN (SELECT value FROM json_each(?))" if scope_ids is not None else ""
    scope_params = (json.dumps(sorted(scope_ids)),) if scope_ids is not None else ()
    if limit <= 0:
        return {}
    rows = conn.execute(
        "SELECT id,content,summary FROM stars WHERE deleted_at IS NULL AND fused_into IS NULL "
        f"AND (instr(lower(content),?)>0 OR instr(lower(summary),?)>0){scope_sql} ORDER BY id",
        (literal, literal, *scope_params),
    )
    scores = {}
    for row in rows:
        if boundary.search(row["content"]) or boundary.search(row["summary"]):
            scores[row["id"]] = 1.0
            if len(scores) == limit:
                break
    return scores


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


class _FactRule(NamedTuple):
    question: re.Pattern
    evidence: re.Pattern
    scope: str


_ASK_AMOUNT = r".{0,12}(?:多少|几元|几块|哪个数|什么数)"
_FACT_NUMBER = r"(?:[0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?|[零〇一二两三四五六七八九十百千万亿半壹贰叁肆伍陆柒捌玖拾佰仟萬億]+)"
_CURRENCY = rf"(?:{_FACT_NUMBER}(?:元|圆|块|美元|港币|欧元|人民币)|[¥$€]{_FACT_NUMBER})"
_DURATION = rf"{_FACT_NUMBER}(?:秒钟?|分钟?|小时|天|日|周|个?月|年)(?!期)"
_DAY_PART = r"清晨|早上|上午|中午|下午|傍晚|晚上|夜里|午夜|凌晨"
_CLOCK = rf"(?:[0-9]{{1,2}}:[0-9]{{2}}|(?:{_DAY_PART})?{_FACT_NUMBER}(?:点|时)(?:半|{_FACT_NUMBER}分)?)"
_NO_CHARGE = r"(?:免费|免收|不收费|不收取?|无需(?:付费|支付|缴纳)|无须(?:付费|支付|缴纳))"
_FACT_LINK = r'(?:大约|约为|设为|设定为|记为|印着|写着|标着|计为|合计|收取|需要|不得超过|不超过|最多|人民币|为|是|在|要|需|达|约|记|共|收|了|满|[:="「“(]){0,5}'
_UNKNOWN_FACT = re.compile(r"(?:未知|不详|待(?:定|公布|确认)|尚未(?:记录|公布|确定)|未(?:知|定|公布|记录)|无记录|另行通知)")
_FACT_CUE = re.compile(r"多少|几|好多钱|多久|多长时间|叫什么|是谁|什么名字|姓名是什么|何时|什么时候|如何|怎么|哪个数|什么数")
_FACT_SPLITS = re.compile(r"(?:[;；,，](?![0-9]{3}\b)|以及|并且)")
_FACT_SENTENCES = re.compile(r"[。;\n\r!]+|(?<=\?)|,(?![0-9]{3}\b)")
_FACT_INTRO = re.compile(r"^(?:请问|请告诉我|我想知道|想确认|帮我查(?:一下)?|你知道|我们的|我的)+")
_DISCOUNT = re.compile(r"折后|打折后|优惠后|折扣后|减免后")
_FACT_DATE = re.compile(r"(?<![0-9])(?:([0-9]{4})年)?(1[0-2]|0?[1-9])月(3[01]|[12][0-9]|0?[1-9])[日号]")
_FACT_TAIL = re.compile(rf"(?:的|需要|要|需|{_DAY_PART})+$")
_FACT_LOCATION = re.compile(r"[东南西北](?:门|侧|区)|[0-9]+号(?:门|窗口|柜台)")
_FACT_ACTION = r"校准|维护|检查|巡检|保养"
_FEE_ASK = r"(?:大约|大概|约|一般|需要|得|要|应|须|花|掏|支付|缴纳|付|交|是|为|收|费用|费){0,7}(?:多少(?:钱|元|块钱?)?|几(?:元|块钱?)|好多钱)$"
_FEE_LINK = r"(?:需要|每[张本份个次]|交纳|缴纳|支付|收费|收取|人民币|为|是|要|需|应|交|缴|收|约|[:=]){0,6}"
_REPLACE_ACTION = r"(?:重新办理|补办|重办|补领|补发|补)(?:一[张本份个])?"
_FEE_DOCUMENT = r"(?P<document>(?:(?!的)[\u3400-\u9fff]){0,7}(?:证件|证|卡))"
_REPLACEMENT_ASKS = (
    re.compile(rf"{_REPLACE_ACTION}{_FEE_DOCUMENT}{_FEE_ASK}"),
    re.compile(rf"(?<=[的:]){_FEE_DOCUMENT}(?:的)?{_REPLACE_ACTION}{_FEE_ASK}"),
)
_DEPOSIT_ROLES = ("预留金", "预订金", "保证金", "押金", r"(?<!预)订金", "定金")
_DEPOSIT_LOCATION = r"[东南西北](?:厅|门|侧|区)"
_DEPOSIT_OBJECT = r"展位|摊位|排练间|活动室|场地|道具柜|储物柜"
_DEPOSIT_CONTEXT = re.compile(rf"{_DEPOSIT_LOCATION}(?:的)?(?:{_DEPOSIT_OBJECT})?")
_FACT_PERIODS = tuple(tuple(map(re.compile, group)) for group in (
    (r"本月|这个月|当月", r"上(?:个)?月", r"下(?:个)?月"),
    (r"本季度|这个季度|当季", r"上(?:个)?季度|上季", r"下(?:个)?季度|下季"),
    (r"本年|今年|当年", r"上年|去年", r"下年|明年"),
    (r"本次|这次|此次", r"上(?:一)?次|上回", r"下(?:一)?次|下回"),
    (r"周末", r"工作日"),
))


def _fact_rule(question, label, value, *, scope="", reverse=False, bare=False, zero=False, link=_FACT_LINK):
    marker = f"(?:{label})"
    matches = [rf"{marker}{link}(?:{value})"]
    if reverse:
        matches.append(rf"(?:{value})(?:后|起|时)?{marker}")
    if bare:
        matches.append(rf"""{marker}[:=]["「“]?{_FACT_NUMBER}(?:整)?["」”]?$""")
    if zero:
        matches.extend((rf"{marker}{link}{_NO_CHARGE}", rf"{_NO_CHARGE}(?:的|此项|这笔)?{marker}"))
    return _FactRule(re.compile(question), re.compile("|".join(matches)), scope)


# These are explicit field requests, not a second similarity threshold.
_HYBRID_FACT_RULES = (
    _fact_rule(r"(?:退款|退票|退费|退货)?手续费" + _ASK_AMOUNT, r"(?:退款|退票|退费|退货)?手续费",
               _CURRENCY, bare=True, zero=True),
    _fact_rule(r"(?:赔偿(?:金|金额)?|赔付|赔)" + _ASK_AMOUNT, r"赔偿(?:金|金额)?|赔付|(?:需|要|须)赔",
               _CURRENCY, bare=True, zero=True),
    _fact_rule(r"(?:实际(?:支付|付款|付|花)|(?:折后)?实付|花了|付了)" + _ASK_AMOUNT,
               r"(?:折后)?实付|实际(?:支付|付款|付|花)|花了|已支付|付了|交了",
               _CURRENCY, bare=True, zero=True, scope="paid"),
    _fact_rule(r"(?:应结算|应付|待付)" + _ASK_AMOUNT, r"应结算|应付|待付|最终需支付|到期(?:支付|结算)",
               _CURRENCY, bare=True, zero=True),
    _fact_rule(r"(?:票面(?:标价|金额|价)?|票上(?:印|写)(?:了|的)?(?:金额)?)" + _ASK_AMOUNT,
               r"票面(?:标价|金额|价)?|票上(?:印|写)(?:着|了|的)?(?:金额)?", _CURRENCY, bare=True),
    _fact_rule(r"(?:超时费|逾期费|超期费).{0,8}(?:如何计价|怎么计价|如何收费|怎么收费|怎么收|多少)",
               r"超时(?:费|后)?|逾期(?:费|后)?|超期(?:费|后)?",
               rf"(?:每{_FACT_NUMBER}(?:分钟|小时|天)|每(?:分钟|小时|天))?{_CURRENCY}", zero=True),
    _fact_rule(r"(?:单价|每(?:个|一?个)?(?:工时|小时|件|只|人)(?:具体)?(?:收|付|要|费))" + _ASK_AMOUNT,
               r"(?:采购)?单价|每(?:个|一?个)?(?:工时|小时|件|只|人)(?:收|付|要|费)?",
               _CURRENCY, bare=True, zero=True),
    _fact_rule(r"支出(?:.{0,12}(?:多少|哪个数|什么数)|记了哪个数)",
               r"支出|开支|花费", _CURRENCY, bare=True, scope="item"),
    _fact_rule(r"(?:含税总额|含税金额|价税合计)" + _ASK_AMOUNT,
               r"(?<![不未无])含税(?:总额|金额|合计)|价税合计", _CURRENCY, bare=True),
    *(_fact_rule(label + _FEE_ASK, label, _CURRENCY, bare=True, zero=True, link=_FEE_LINK, scope="deposit")
      for label in _DEPOSIT_ROLES),
    *(_fact_rule(label + _ASK_AMOUNT, label, _CURRENCY, bare=True, zero=True)
      for label in ("发票总额", "发票金额", "费用", "金额", "保额", "价格", "预算")),
    _fact_rule(r"(?:关门|关闭|停止办理|截止).{0,5}(?:几点|什么时候|何时)|"
               r"(?:几点|什么时候|何时).{0,6}(?:关门|关闭|停止办理|截止)",
               r"(?:关门|关闭|停止办理|截止)(?:时间)?(?:到|至)?|营业至",
               _CLOCK, reverse=True, scope="window"),
    _fact_rule(r"(?:保留|保存|留存|存档|保管).{0,8}(?:多久|多长时间|几年|几个月|几天|多少年)",
               r"保留|保存期?|留存期?|存档|保管", rf"{_DURATION}|永久|长期", scope="document"),
    _fact_rule(r"(?:步行|走路).{0,16}(?:几分钟|多少分钟|多久|几小时|多长时间)",
               r"步行(?:耗时|时长|需要)?|走路(?:耗时|时长|需要)?", _DURATION, scope="walk"),
    _fact_rule(r"(?:上限|限值|不超过).{0,8}(?:多少|几)(?:分贝|db)",
               r"上限|限值|不得超过|不超过",
               rf"{_FACT_NUMBER}(?:分贝|db)", scope="noise"),
    _fact_rule(r"(?:能装|容积|容量|最多装|装).{0,5}(?:多少|几)(?:毫升|公升|升|ml|l)",
               r"能装|最多装|容积|容量|可装|装入", rf"{_FACT_NUMBER}(?:毫升|公升|升|ml|l\b)"),
    _fact_rule(r"(?:携带|带).{0,4}(?:多少|几)(?:名|位|个)?(?:儿童|小孩|孩子)",
               r"携带|可带|允许带|限带", rf"{_FACT_NUMBER}(?:名|位|个)?(?:儿童|小孩|孩子)"),
    _fact_rule(rf"(?:{_FACT_ACTION}).{{0,8}}(?:几次|多少次)|(?:每年|每月|每周|每天).{{0,14}}(?:几次|多少次)",
               rf"(?:{_FACT_ACTION})(?:次数)?|每(?:年|月|周|天)|次数", rf"{_FACT_NUMBER}次",
               scope="frequency"),
    _fact_rule(r"(?:负责人|联系人).{0,6}(?:叫什么|是谁|什么名字|姓名是什么)",
               r"(?:负责人|联系人)(?!(?:(?:仍|还)?(?:为|是))?空白)",
               r"(?!(?:值班员|负责人|工作人员))[\u3400-\u9fff]{2,4}$"),
)


def _fact_normalize(text: str) -> str:
    return re.sub(r"[^\S\r\n]+", "", unicodedata.normalize("NFKC", text).casefold())


def _fact_dates(text: str):
    return [(int(y) if y else None, int(m), int(d)) for y, m, d in _FACT_DATE.findall(text)]


def _fact_date_matches(date, text: str) -> bool:
    year, month, day = date
    dates = _fact_dates(text)
    return bool(dates) and all((m, d) == (month, day) and (year is None or y == year) for y, m, d in dates)


def _replacement_fee(clause: str) -> tuple[str, re.Pattern] | None:
    for pattern in _REPLACEMENT_ASKS:
        if match := pattern.search(clause):
            document = re.escape(match["document"])
            # The amount must belong to the named document and replacement action.
            field = rf"(?:{_REPLACE_ACTION}{document}|{document}(?:的)?{_REPLACE_ACTION})"
            label = rf"{field}(?:的)?(?:工本费|手续费|费用|费)?"
            evidence = re.compile(rf"{label}{_FEE_LINK}(?:{_CURRENCY}|{_NO_CHARGE})|{_NO_CHARGE}{label}")
            return clause[:match.start()], evidence
    return None


def _fact_modifiers(scope, prefix: str, clause: str) -> tuple[str, ...]:
    prefix = _FACT_TAIL.sub("", prefix)
    if scope == "item":
        parts = _CJK.findall(prefix)
        return (parts[-1][-2:],) if parts and len(parts[-1]) >= 2 else ()
    if scope == "window":
        window = re.search(r"([\u3400-\u9fff]{2})(?:窗口|柜台|办理处)$", prefix)
        locations = _FACT_LOCATION.findall(prefix)
        if window:
            locations.append(window[1])
        return tuple(locations)
    if scope == "deposit":
        return tuple(re.findall(rf"{_DEPOSIT_LOCATION}|{_DEPOSIT_OBJECT}", prefix))
    if scope in ("document", "noise") and "的" in prefix:
        part = prefix.rsplit("的", maxsplit=1)[1]
        if scope == "noise":
            part = re.sub(r"(?:的)?噪(?:声|音)$", "", part)
        return (part,) if 2 <= len(part) <= 12 else ()
    if scope == "walk":
        route = re.search(r"(?:到|至)([\u3400-\u9fff]{2,12})$", prefix)
        return (route[1],) if route else ()
    if scope == "frequency":
        markers = (re.search(r"每(?:年|月|周|天)", clause), re.search(_FACT_ACTION, clause))
        return tuple(marker[0] for marker in markers if marker)
    return ()


def _fact_binds_value(evidence, scope, sentence: str, modifiers: tuple[str, ...]) -> bool:
    if scope != "deposit" or not modifiers:
        return all(modifier in sentence for modifier in modifiers) and bool(evidence.search(sentence))
    for item in evidence.finditer(sentence):
        before = sentence[:item.start()]
        location = re.findall(_DEPOSIT_LOCATION, before)[-1:]
        deposit_object = re.findall(_DEPOSIT_OBJECT, before)[-1:]
        if all(modifier in location + deposit_object for modifier in modifiers):
            return True
    return False


def _hybrid_admission(query: str):
    # Leave unrecognized and mixed exploratory questions on their existing route.
    if len(query) > 400 or not _FACT_CUE.search(query):
        return None
    clauses = [clause for part in _FACT_SPLITS.split(_fact_normalize(query))
               if (clause := part.strip("。?！!\n"))]
    if not clauses or len(clauses) > 5:
        return None
    facts = []
    subject = ""
    identifiers = set()
    for clause in clauses:
        if replacement := _replacement_fee(clause):
            prefix, evidence = replacement
            scope = "replacement"
        else:
            request = next(((rule, match) for rule in _HYBRID_FACT_RULES
                            if (match := rule.question.search(clause))), None)
            if request is None:
                return None
            rule, match = request
            prefix, evidence, scope = clause[:match.start()], rule.evidence, rule.scope
        prefix = _FACT_INTRO.sub("", prefix).rstrip("的要")
        if scope == "walk" and re.search(r"^从.+(?:到|至).+", prefix):
            prefix = prefix[1:]
        period, other_periods = next(((p, tuple(other for other in group if other is not p))
                                      for group in _FACT_PERIODS for p in group if p.search(clause)), (None, ()))
        head = period.split(prefix, maxsplit=1)[0] if period else prefix
        dates = _fact_dates(prefix)
        date = dates[0] if len(dates) == 1 else None
        if date:
            head = _FACT_DATE.split(head, maxsplit=1)[0]
        quoted = _TITLE.search(head)
        explicit = set(_IDENTIFIER.findall(head))
        if quoted:
            subject, identifiers = quoted[0], set()
        elif explicit:
            subject, identifiers = "", explicit
        elif (subject or identifiers) and scope == "deposit" and _DEPOSIT_CONTEXT.fullmatch(head):
            # A location-only follow-up still belongs to the preceding subject.
            pass
        elif lead := _TERMS.match(head.split("的", maxsplit=1)[0]):
            # A short literal topic anchor is required in the same answer clause.
            # Explicit titles and identifiers use their full boundary instead.
            subject, identifiers = (lead[0] if lead[0].isascii() else lead[0][:4]), set()
        if not (subject or identifiers):
            return None
        modifiers = _fact_modifiers(scope, prefix, clause)
        discount = scope == "paid" and _DISCOUNT.search(clause)
        facts.append((evidence, scope, subject, frozenset(identifiers), period, other_periods,
                      date, modifiers, discount))

    def admits(row):
        # A number or a name elsewhere in a related record is not an answer.
        for sentence in _FACT_SENTENCES.split(_fact_normalize(row["content"])):
            if not sentence or sentence.endswith(("?", "吗", "呢")) or _UNKNOWN_FACT.search(sentence):
                continue
            for evidence, scope, head, ids, period, other_periods, date, modifiers, discount in facts:
                if ((not head or head in sentence)
                        and (not ids or ids.issubset(_IDENTIFIER.findall(sentence)))
                        and (period is None or period.search(sentence))
                        and not any(other.search(sentence) for other in other_periods)
                        and (date is None or _fact_date_matches(date, sentence))
                        and (not discount or _DISCOUNT.search(sentence))
                        and _fact_binds_value(evidence, scope, sentence, modifiers)):
                    return True
        return False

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
    literal = _structured_literal(query) if policy != "lexical" else None
    if literal:
        scores = _structured_scores(conn, literal, limit, scope_ids)
        trace.update(route="lexical", reason="structured_literal", lexical_candidates=len(scores))
        return scores
    focus, titles = _focus(query), work_titles(query)
    if not titles and not (_CJK.search(focus) or _WORDS.search(focus)):
        return {}
    terms = _terms(focus)
    rows = _lexical_rows(conn, focus, terms, titles, limit, scope_ids)
    if policy == "adaptive":
        admission = _adaptive_admission(query, titles)
    elif policy == "hybrid" and (cfg.get("memory") or {}).get("fact_evidence", True):
        admission = _hybrid_admission(query)
    else:
        admission = None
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
    # In compound questions, the leading subject is often omitted in later clauses.
    # Break relevance ties in favor of records sharing that subject, not just a clause.
    clauses = re.split(r"[,，;；]|以及|并且|同时", query)
    tails = [clause.strip() for clause in clauses[1:]]
    # Only infer an omitted subject for an interrogative or short predicate
    # followed by an interrogative complement. Unknown clause shapes abstain.
    elliptical = r"^(?:何时|何处|如何|怎样|怎么|什么时候|在哪里|是否|能否|需要怎样|[\u3400-\u9fff]{0,2}(?:在|于|到|向|从|给)(?:哪|何|什|几|谁))"
    if tails and all(re.match(elliptical, tail) for tail in tails):
        lead = re.match(r"[\u3400-\u9fffA-Za-z0-9]{3,}", _focus(query))
        if lead:
            prefix = lead[0][:12]
            # A matching lead in a different subject's evidence is ambiguous.
            # Do not boost the first subject at the expense of the second.
            for row in rows:
                other = (row["summary"] + "\n" + row["content"]).casefold()
                if prefix[:3] not in other and any(t[:2].casefold() in other for t in tails):
                    return scores
            for row in rows:
                sid = row["id"]
                if sid not in scores:
                    continue
                text = (row["summary"] + "\n" + row["content"]).casefold()
                shared = next((n for n in range(len(prefix), 2, -1) if prefix[:n] in text), 0)
                if shared:
                    scores[sid] *= 1 + min(shared, 6) / 10
    return scores
