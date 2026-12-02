"""补充协议适用范围判定。

条款扫描不能只按文本或签署日期覆盖原条款：补充协议正文里可能写明
仅对某类交付生效（例如「仅适用于季度末交付」）。本模块负责：

* 从补充协议正文中解析交付适用范围、验收日期和付款期限；
* 按「明确适用范围 > 签署日期」的顺序确定实际采用的文本；
* 交付事实未补齐时给出「待核实」结论，不伪造唯一答案；
* 为每项命中保留来源、版本和文本快照，供补充协议撤回后继续核验。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import re
from typing import Any

from app.services.rule_engine import calculate_overall_risk, scan_clause
from app.store import store

DATE_TOKEN = r"\d{4}\s*[-/年.]\s*\d{1,2}\s*[-/月.]\s*\d{1,2}\s*日?"
DATE_RE = re.compile(DATE_TOKEN)
QUARTER_END_MONTHS = {3: 31, 6: 30, 9: 30, 12: 31}
PAYMENT_WORDS = ("付款", "支付", "价款", "货款", "服务费", "费用", "结算")
ACCEPTANCE_WORDS = ("验收",)


def first_nonempty(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def normalize_date(value: Any) -> str | None:
    """把常见日期写法规范成 ISO 字符串，解析失败返回 None。"""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "").strip()
    if not text:
        return None
    match = DATE_RE.search(text)
    if not match:
        return None
    parts = re.findall(r"\d+", match.group(0))
    if len(parts) < 3:
        return None
    try:
        return date(int(parts[0]), int(parts[1]), int(parts[2])).isoformat()
    except ValueError:
        return None


def normalize_bool(value: Any) -> bool | None:
    """把「是/否/待确认」等描述统一成三态布尔。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, (int, float)) and int(value) in (0, 1):
        return bool(value)
    text = str(value).strip().casefold()
    if text in {"是", "true", "1", "yes", "y", "属于", "季度末", "quarter_end"}:
        return True
    if text in {"否", "false", "0", "no", "n", "不属于", "非季度末", "non_quarter_end"}:
        return False
    return None


def is_quarter_end_date(value: Any) -> bool | None:
    """按实际交付日期判断是否属于季度末交付。

    季度末按每个季度的最后 5 个自然日计算（含最后一天）。
    无法解析日期时返回 None，表示尚待确认。
    """
    iso = normalize_date(value)
    if not iso:
        return None
    day = date.fromisoformat(iso)
    last_day = QUARTER_END_MONTHS.get(day.month)
    if not last_day:
        return False
    return (date(day.year, day.month, last_day) - day).days <= 4


def normalize_facts(raw: dict[str, Any] | None) -> dict[str, Any]:
    """统一交付事实字段。

    「预测交付日期」只是计划，不能当成已核实的实际交付；只有实际交付
    日期或人工确认的交付性质才能支撑可执行判定。未知事实保持 None。
    """
    raw = raw or {}

    def pick(*keys: str) -> Any:
        for key in keys:
            if key in raw and raw[key] not in (None, ""):
                return raw[key]
        return None

    actual_date = normalize_date(
        pick("实际交付日期", "实际交付日", "actual_delivery_date", "delivery_date")
    )
    predicted_date = normalize_date(pick("预测交付日期", "预计交付日期", "forecast_delivery_date"))
    # 兼容旧调用方把「交付日期」当实际日期传入
    if actual_date is None:
        actual_date = normalize_date(pick("交付日期"))
    explicit = normalize_bool(pick("是否季度末交付", "季度末交付", "is_quarter_end", "quarter_end"))
    free_text = first_nonempty(pick("交付事实", "交付情况", "delivery_fact", "note"))

    if explicit is None and free_text:
        if "非季度末" in free_text or "不属于季度末" in free_text:
            explicit = False
        elif "季度末" in free_text:
            explicit = True
    if explicit is None and actual_date:
        explicit = is_quarter_end_date(actual_date)
    # 预测日期只用于展示，不作为判定依据
    forecast_quarter_end = is_quarter_end_date(predicted_date) if predicted_date else None

    if explicit is None:
        summary = "实际交付事实待补齐（尚不能确认是否属于季度末交付）"
        if predicted_date:
            summary = f"仅有预测交付日期 {predicted_date}，{summary}"
    else:
        label = "属于季度末交付" if explicit else "不属于季度末交付"
        summary = f"实际交付日期 {actual_date or '未提供'}，{label}"
        if free_text:
            summary = f"{summary}；{free_text}"

    return {
        "实际交付日期": actual_date,
        "预测交付日期": predicted_date,
        "预测是否季度末": forecast_quarter_end,
        "是否季度末交付": explicit,
        "交付事实": free_text,
        "交付事实摘要": summary,
        "已确认": explicit is not None,
    }


def _extract_clause_label(text: str) -> str:
    match = re.search(r"第\s*[一二三四五六七八九十百零\d]+\s*条", text)
    return match.group(0).replace(" ", "") if match else ""


def _parse_date_near(text: str, keywords: tuple[str, ...]) -> tuple[str | None, str]:
    """在包含关键词的句子里取第一个日期，返回（ISO 日期，原句）。"""
    for sentence in re.split(r"[。；;\n]", text):
        if any(keyword in sentence for keyword in keywords):
            match = DATE_RE.search(sentence)
            if match:
                return normalize_date(match.group(0)), sentence.strip()
    return None, ""


def _parse_payment_term(text: str) -> tuple[int | None, str, str]:
    """解析「验收合格后45日内支付」这类付款期限。"""
    patterns = [
        (r"(?:验收(?:合格)?后|验收完成后|交付后)\s*(\d+)\s*个?\s*(工作日|日|天)\s*(?:内|之内)", "after_acceptance"),
        (r"(?:付款|支付)[^。；;\n]{0,20}?(\d+)\s*个?\s*(工作日|日|天)\s*(?:内|之内)", "payment_window"),
        (r"(?:付款期限|支付期限)[^。；;\n]{0,10}?(\d+)\s*个?\s*(工作日|日|天)", "payment_term"),
    ]
    for pattern, kind in patterns:
        match = re.search(pattern, text)
        if match:
            return int(match.group(1)), match.group(2), kind
    return None, "", ""


def _parse_scope(body: str) -> tuple[str, str]:
    """解析补充协议明确写出的适用范围。"""
    if re.search(r"(不适用|排除)[^。；;\n]{0,10}季度末", body):
        return "exclude_quarter_end", "明确排除季度末交付"
    if re.search(r"(仅|只)[^。；;\n]{0,12}(适用|针对|对)[^。；;\n]{0,12}季度末", body):
        return "quarter_end", "仅适用于季度末交付"
    match = re.search(r"(仅|只)[^。；;\n]{0,8}(适用|针对|对)([^。；;\n]{2,24})", body)
    if match:
        label = match.group(3).strip(" ，,的")
        if label:
            return "conditional", f"仅适用于{label}"
    if re.search(r"(适用|针对|对)[^。；;\n]{0,12}全部(交付|批次|订单)", body):
        return "general", "适用于全部交付"
    return "general", "未限定适用范围"


def _parse_amendment(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    body = first_nonempty(row.get("补充内容"), row.get("正文"), row.get("内容"))
    scope, scope_label = _parse_scope(body)
    acceptance_date, acceptance_sentence = _parse_date_near(body, ACCEPTANCE_WORDS)
    payment_days, payment_unit, term_kind = _parse_payment_term(body)
    payment_deadline = None
    if acceptance_date and payment_days is not None:
        payment_deadline = _add_payment_days(acceptance_date, payment_days, payment_unit)

    return {
        "id": row.get("id"),
        "登记编号": first_nonempty(row.get("登记编号"), f"AMEN-{row.get('id', 0):04d}"),
        "原始合同": first_nonempty(row.get("原始合同")),
        "签署日期": normalize_date(row.get("签署日期")) or first_nonempty(row.get("签署日期")),
        "状态": first_nonempty(row.get("status"), "草稿"),
        "已撤回": row.get("status") == "已撤回",
        "正文": body,
        "文本快照": body,
        "生效条件": first_nonempty(row.get("生效条件")),
        "适用范围": scope,
        "适用范围说明": scope_label,
        "验收日期": acceptance_date,
        "验收句子": acceptance_sentence,
        "付款天数": payment_days,
        "付款单位": payment_unit,
        "付款期限文本": (
            f"验收合格后{payment_days}{payment_unit}内" if payment_days is not None else ""
        ),
        "付款截止日期": payment_deadline,
        "付款相关": any(word in body for word in PAYMENT_WORDS)
        or any(word in body for word in ACCEPTANCE_WORDS),
        "目标条款": _extract_clause_label(body),
    }


def _add_payment_days(acceptance_iso: str, days: int, unit: str) -> str:
    start = date.fromisoformat(acceptance_iso)
    if unit == "工作日":
        cursor, remaining = start, days
        while remaining > 0:
            cursor += timedelta(days=1)
            if cursor.weekday() < 5:
                remaining -= 1
        return cursor.isoformat()
    return (start + timedelta(days=days)).isoformat()


def _split_clauses(clause_text: str) -> list[dict[str, str]]:
    text = str(clause_text or "").strip()
    if not text:
        return []
    segments = re.split(r"\n+|(?=第\s*[一二三四五六七八九十百零\d]+\s*条)", text)
    clauses: list[dict[str, str]] = []
    for segment in segments:
        segment = segment.strip(" \t。；;")
        if not segment:
            continue
        label = _extract_clause_label(segment)
        title = segment
        if label:
            after = segment.split(label, 1)[1].strip(" ：:、")
            title = after.split("：", 1)[0][:30] or after[:30]
        clauses.append({"label": label or f"第{len(clauses) + 1}条", "title": title, "text": segment})
    return clauses


def _amendment_affects_clause(amendment: dict[str, Any], clause: dict[str, str]) -> bool:
    target = amendment.get("目标条款") or ""
    if target and clause.get("label") and target.replace(" ", "") == clause["label"].replace(" ", ""):
        return True
    body = amendment.get("正文", "")
    clause_text = f"{clause.get('label', '')}{clause.get('title', '')}{clause.get('text', '')}"
    if any(word in body for word in PAYMENT_WORDS) or "验收" in body:
        if any(word in clause_text for word in PAYMENT_WORDS + ACCEPTANCE_WORDS):
            return True
    for domain in ("知识产权", "保密", "违约", "解除", "担保", "赔偿"):
        if domain in body and domain in clause_text:
            return True
    return False


def _scope_match(amendment: dict[str, Any], facts: dict[str, Any]) -> str:
    """返回 always / applies / excluded / unknown。

    只有补充协议正文明确写出的条件才参与判断；无法机器判定的自定义
    条件一律视为 unknown，不能按签署日期猜一个结论。
    """
    scope = amendment.get("适用范围")
    quarter_end = facts.get("是否季度末交付")
    if scope == "quarter_end":
        if quarter_end is None:
            return "unknown"
        return "applies" if quarter_end else "excluded"
    if scope == "exclude_quarter_end":
        if quarter_end is None:
            return "unknown"
        return "applies" if not quarter_end else "excluded"
    if scope == "conditional":
        return "unknown"
    return "always"


def _signed_key(amendment: dict[str, Any]) -> tuple[str, int]:
    return (str(amendment.get("签署日期") or ""), int(amendment.get("id") or 0))


def build_evidence(amendment: dict[str, Any], facts: dict[str, Any]) -> dict[str, Any]:
    """为每份补充协议生成可回看的证据条目。"""
    match = _scope_match(amendment, facts)
    if amendment["状态"] == "已撤回":
        match_label = "已撤回，仅保留为历史证据"
    elif amendment["状态"] != "已确认":
        match_label = f"尚未完成登记（{amendment['状态']}），不参与本次判定"
    else:
        match_label = {
            "always": "适用范围未受限，适用本次交付",
            "applies": "适用范围条件已满足，适用本次交付",
            "excluded": "适用范围条件未满足，不适用本次交付",
            "unknown": "适用范围取决于尚待确认的交付事实",
        }[match]
    return {
        "id": amendment["id"],
        "登记编号": amendment["登记编号"],
        "签署日期": amendment["签署日期"],
        "状态": amendment["状态"],
        "生效条件": amendment["生效条件"],
        "适用范围": amendment["适用范围"],
        "适用范围说明": amendment["适用范围说明"],
        "条件判定": match,
        "条件判定说明": match_label,
        "验收日期": amendment["验收日期"],
        "付款期限文本": amendment["付款期限文本"],
        "付款截止日期": amendment["付款截止日期"],
        "文本快照": amendment["文本快照"],
        "可参与判定": amendment["状态"] == "已确认",
    }


def _evidence_digest(evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """风险快照只保留核验所需字段，避免之后协议撤回导致证据丢失。"""
    return [
        {
            "id": item["id"],
            "登记编号": item["登记编号"],
            "签署日期": item["签署日期"],
            "状态": item["状态"],
            "适用范围": item["适用范围说明"],
            "条件判定": item["条件判定"],
            "验收日期": item["验收日期"],
            "付款期限文本": item["付款期限文本"],
            "文本快照": item["文本快照"],
        }
        for item in evidence
    ]


def _scoped_findings(text: str, source: dict[str, Any], executable: bool) -> list[dict[str, Any]]:
    findings = scan_clause(text or "")
    result = []
    for finding in findings:
        result.append({
            **finding,
            "来源": source["label"],
            "来源类型": source["type"],
            "来源编号": source.get("code", ""),
            "来源签署日期": source.get("signed_date", ""),
            "采用文本": text,
            "可执行": executable,
        })
    return result


def load_amendments(
    identifiers: list[Any] | None = None,
    contract_name: str = "",
) -> list[dict[str, Any]]:
    """按登记编号/ID 载入补充协议；未指定时取该合同下的全部协议。"""
    rows = store.rows("amendment")
    chosen: list[dict[str, Any]] = []
    wanted = [str(item).strip() for item in (identifiers or []) if str(item).strip()]
    if wanted:
        for token in wanted:
            for row in rows:
                if token in {str(row.get("id")), str(row.get("登记编号")), str(row.get("原始合同"))}:
                    if row not in chosen:
                        chosen.append(row)
                    break
    elif contract_name:
        chosen = [row for row in rows if str(row.get("原始合同", "")) == contract_name]
    return chosen


def _clause_source(clause: dict[str, str], contract: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "label": f"原合同 {clause['label']}",
        "type": "original",
        "code": first_nonempty((contract or {}).get("登记编号"), "合同原文"),
        "signed_date": normalize_date((contract or {}).get("签署日期")) or "",
    }


def _resolve_clause(
    clause: dict[str, str],
    amendments: list[dict[str, Any]],
    facts: dict[str, Any],
    contract: dict[str, Any] | None,
) -> dict[str, Any]:
    affecting = [a for a in amendments if _amendment_affects_clause(a, clause)]
    evidence = [build_evidence(a, facts) for a in affecting]

    applicable: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    inactive: list[dict[str, Any]] = []
    for item in evidence:
        if item["状态"] == "已撤回":
            inactive.append(item)
        elif not item["可参与判定"]:
            inactive.append(item)
        elif item["条件判定"] in ("always", "applies"):
            applicable.append(item)
        elif item["条件判定"] == "excluded":
            excluded.append(item)
        else:
            unresolved.append(item)

    applicable.sort(key=_signed_key, reverse=True)
    chosen = applicable[0] if applicable else None
    superseded = applicable[1:]

    original_source = _clause_source(clause, contract)
    original_findings = _scoped_findings(clause["text"], original_source, executable=False)

    # 原条款是否仍有效：没有可适用补充协议时保持有效；被可适用协议覆盖时失效；
    # 仍有条件待核实时不能断言其失效。
    if unresolved:
        original_valid: bool | None = None
        verdict = "待核实"
        executable = False
        basis = "；".join(
            f"{item['登记编号']} {item['条件判定说明']}" for item in unresolved
        ) or "补充协议适用范围取决于尚待确认的交付事实"
        # 条件未核实前，不宣称任何一份补充协议已被采用。
        chosen = None
        active_text = clause["text"]
        active_code = original_source["code"]
    elif chosen:
        original_valid = False
        verdict = "以补充协议为准"
        executable = True
        basis = (
            f"{chosen['登记编号']}（签署于 {chosen['签署日期']}）"
            f"{chosen['适用范围说明']}，在本付款义务上优先于原条款"
        )
        if superseded:
            basis += "；" + "、".join(
                f"{item['登记编号']}（签署于 {item['签署日期']}）被后签协议覆盖"
                for item in superseded
            )
        # 生效文本 = 原文 + 可适用补充协议正文（后签的在前）
        active_text = "\n".join(
            [clause["text"]] + [item["文本快照"] for item in applicable]
        )
        active_code = chosen["登记编号"]
    else:
        original_valid = True
        verdict = "原文有效"
        executable = True
        if excluded:
            basis = "；".join(
                f"{item['登记编号']} {item['条件判定说明']}" for item in excluded
            ) + "，原条款继续适用"
        elif inactive:
            basis = "相关补充协议尚未生效或已撤回，原条款继续适用"
        else:
            basis = "没有补充协议涉及该条款，原条款继续适用"
        active_text = clause["text"]
        active_code = original_source["code"]

    # 风险分层：
    # * 原条款仍有效 —— 原文命中即为可执行判定；
    # * 已被补充协议覆盖 —— 原文命中保留为对照证据但不可执行，生效文本的命中才可执行；
    # * 有待核实条件 —— 所有命中均不可执行，避免把待确认事实当成已核实。
    risks: list[dict[str, Any]] = []
    for finding in original_findings:
        if unresolved:
            risks.append({**finding, "可执行": False, "已覆盖": False})
        elif original_valid is False:
            risks.append({**finding, "可执行": False, "已覆盖": True})
        else:
            risks.append({**finding, "可执行": executable, "已覆盖": False})
    if chosen:
        source = {
            "label": f"补充协议 {chosen['登记编号']}",
            "type": "amendment",
            "code": chosen["登记编号"],
            "signed_date": chosen["签署日期"],
        }
        for finding in _scoped_findings(chosen["文本快照"], source, executable):
            risks.append({**finding, "已覆盖": False})

    # 补充协议之间对同一要素（验收日期/付款期限）作出不同约定时单独标记冲突，
    # 说明后签协议按明确条件采用，而不是简单以签署日期覆盖。
    conflict = _conflict_finding(evidence, chosen)
    if conflict:
        risks.append(conflict)

    return {
        "条款": clause["label"],
        "条款标题": clause["title"],
        "原文": clause["text"],
        "原条款仍有效": original_valid,
        "判定": verdict,
        "可执行": executable,
        "依据": basis,
        "采用来源类型": chosen["登记编号"] if chosen else original_source["type"],
        "采用来源编号": active_code,
        "采用文本": active_text,
        "采用补充协议": chosen["登记编号"] if chosen else "",
        "候选补充协议": [item["登记编号"] for item in applicable],
        "适用补充协议": [] if unresolved else [item["登记编号"] for item in applicable],
        "不适用补充协议": [item["登记编号"] for item in excluded],
        "被覆盖补充协议": [item["登记编号"] for item in superseded],
        "未生效或已撤回": [item["登记编号"] for item in inactive],
        "待核实补充协议": [item["登记编号"] for item in unresolved],
        "冲突": conflict,
        "证据": evidence,
        "风险发现": risks,
    }


def _conflict_finding(
    evidence: list[dict[str, Any]],
    chosen: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """两份及以上补充协议约定了不同的验收/付款内容时生成一条冲突发现。"""
    active = [
        item for item in evidence
        if item["状态"] == "已确认"
        and item["条件判定"] in ("always", "applies")
        and (item["验收日期"] or item["付款期限文本"])
    ]
    if len(active) < 2:
        return None
    dates = {item["验收日期"] for item in active if item["验收日期"]}
    terms = {item["付款期限文本"] for item in active if item["付款期限文本"]}
    if len(dates) < 2 and len(terms) < 2:
        return None
    ordered = sorted(active, key=_signed_key)
    earlier, later = ordered[0], ordered[-1]
    return {
        "rule_id": "AMEND-CONFLICT",
        "rule_name": "补充协议约定冲突",
        "risk_level": "中风险",
        "risk_category": "交付条款",
        "matched_keywords": [],
        "matched_patterns": [],
        "matched_excerpts": [item["文本快照"][:80] for item in ordered],
        "suggestion": (
            f"{later['登记编号']} 在明确适用范围满足时优先于 {earlier['登记编号']}；"
            "请按采用的验收日期和付款期限执行，并留存交付范围证明。"
        ),
        "resolution": "核对交付范围后按后签协议的明确条件确定验收日期",
        "hit_level": "conflict",
        "来源": f"补充协议 {later['登记编号']}",
        "来源类型": "amendment",
        "来源编号": later["登记编号"],
        "来源签署日期": later["签署日期"],
        "采用文本": chosen["文本快照"] if chosen else later["文本快照"],
        "可执行": bool(chosen),
        "已覆盖": False,
        "冲突说明": (
            f"{earlier['登记编号']}（签署于 {earlier['签署日期']}）约定验收日期 "
            f"{earlier['验收日期'] or '未载明'}、付款期限 {earlier['付款期限文本'] or '未载明'}；"
            f"{later['登记编号']}（签署于 {later['签署日期']}）约定验收日期 "
            f"{later['验收日期'] or '未载明'}、付款期限 {later['付款期限文本'] or '未载明'}。"
        ),
    }



def _resolve_amendments(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    identifiers = payload.get("amendment_ids") or payload.get("补充协议") or []
    if isinstance(identifiers, (str, int)):
        identifiers = [identifiers]
    if identifiers:
        rows.extend(load_amendments([str(item) for item in identifiers]))
    for inline in payload.get("amendment_texts") or payload.get("补充协议正文") or []:
        if isinstance(inline, dict):
            rows.append(inline)
    return [_parse_amendment(row) for row in rows if row]


def _risk_executable(risk: dict[str, Any], clause_result: dict[str, Any]) -> bool:
    if not clause_result["可执行"]:
        return False
    return True


def _is_payment_risk(risk: dict[str, Any], clause_result: dict[str, Any]) -> bool:
    text = f"{clause_result.get('条款', '')}{clause_result.get('条款标题', '')}{clause_result.get('原文', '')}"
    rule_text = f"{risk.get('rule_name', '')}{risk.get('suggestion', '')}"
    return (
        risk.get("rule_id") in {"R006", "R007"}
        or "补充协议" in rule_text
        or any(word in text for word in PAYMENT_WORDS + ACCEPTANCE_WORDS)
        or any(word in rule_text for word in ("支付", "验收", "付款"))
    )


def evaluate(payload: dict[str, Any]) -> dict[str, Any]:
    """执行一次补充协议感知的条款判定（不落库），供扫描和测试复用。"""
    contract_name = first_nonempty(payload.get("被扫合同"), payload.get("contract_name"))
    clause_text = first_nonempty(payload.get("条款文本"), payload.get("clause_text"))
    facts = normalize_facts(payload.get("交付事实") or payload.get("delivery_facts"))
    amendments = _resolve_amendments(payload)
    contract = next(
        (row for row in store.rows("contract") if str(row.get("合同名称", "")) == contract_name),
        None,
    )

    clause_results = [
        _resolve_clause(clause, amendments, facts, contract)
        for clause in _split_clauses(clause_text)
    ]
    for result in clause_results:
        chosen = next(
            (e for e in result["证据"] if e["登记编号"] == result["采用补充协议"]),
            None,
        )
        original_term_days, original_unit, _ = _parse_payment_term(result["原文"])
        result["付款期限"] = (
            (chosen or {}).get("付款期限文本")
            or (f"验收合格后{original_term_days}{original_unit}内" if original_term_days else "")
        )
        result["付款截止日期"] = (chosen or {}).get("付款截止日期") or ""
        result["验收日期"] = (chosen or {}).get("验收日期") or _parse_date_near(result["原文"], ACCEPTANCE_WORDS)[0] or ""
        result["采用交付事实"] = facts["交付事实摘要"] if facts["已确认"] else ""

    findings: list[dict[str, Any]] = []
    for result in clause_results:
        for risk in result["风险发现"]:
            payment = _is_payment_risk(risk, result)
            executable = _risk_executable(risk, result) and (not payment or facts["已确认"])
            findings.append({
                **risk,
                "条款": result["条款"],
                "条款判定": result["判定"],
                "条款可执行": result["可执行"],
                "原条款仍有效": result["原条款仍有效"],
                "依据": result["依据"],
                "付款期限": result["付款期限"],
                "付款截止日期": result["付款截止日期"],
                "验收日期": result["验收日期"],
                "采用文本": risk["采用文本"],
                "关联协议": result["采用来源编号"],
                "采用补充协议": result["采用补充协议"],
                "适用补充协议": result["适用补充协议"],
                "被覆盖补充协议": result["被覆盖补充协议"],
                "不适用补充协议": result["不适用补充协议"],
                "待核实补充协议": result["待核实补充协议"],
                "未生效或已撤回": result["未生效或已撤回"],
                "证据": result["证据"],
                "是否付款风险": payment,
                "可执行": executable,
            })

    pending = [result for result in clause_results if not result["可执行"]]
    executable_findings = [finding for finding in findings if finding["可执行"]]
    if not clause_results:
        status = "无条款"
    elif pending:
        status = "待核实"
    else:
        status = "可执行"

    risk_summary = calculate_overall_risk([
        {"risk_level": finding["risk_level"], "risk_category": finding["risk_category"]}
        for finding in findings
    ])

    return {
        "被扫合同": contract_name,
        "合同登记编号": first_nonempty((contract or {}).get("登记编号")),
        "条款判定": clause_results,
        "风险发现": findings,
        "交付事实": facts,
        "交付事实已确认": facts["已确认"],
        "补充协议": [
            {
                "登记编号": item["登记编号"],
                "签署日期": item["签署日期"],
                "状态": item["状态"],
                "适用范围": item["适用范围说明"],
                "验收日期": item["验收日期"],
                "付款期限文本": item["付款期限文本"],
                "文本快照": item["文本快照"],
            }
            for item in amendments
        ],
        "判定状态": status,
        "风险汇总": risk_summary,
        "可执行风险数": len(executable_findings),
        "待核实风险数": sum(1 for finding in findings if not finding["可执行"]),
        "整体风险等级": risk_summary["overall_risk"],
    }


def determination_snapshot(result: dict[str, Any]) -> dict[str, Any]:
    """生成可随风险条目一起保存的判定快照。

    即便之后补充协议被撤回，风险条目仍可通过快照中的证据核对：
    当时采用了哪份文本、依据是什么、交付事实是什么。
    """
    return {
        "判定状态": result["判定状态"],
        "交付事实": result["交付事实"],
        "交付事实已确认": result["交付事实已确认"],
        "补充协议": [
            {
                "登记编号": item["登记编号"],
                "签署日期": item["签署日期"],
                "状态": item["状态"],
                "适用范围": item["适用范围"],
                "验收日期": item["验收日期"],
                "付款期限文本": item["付款期限文本"],
                "文本快照": item["文本快照"],
            }
            for item in result["补充协议"]
        ],
        "条款判定": [
            {
                "条款": clause["条款"],
                "条款标题": clause["条款标题"],
                "判定": clause["判定"],
                "原条款仍有效": clause["原条款仍有效"],
                "可执行": clause["可执行"],
                "依据": clause["依据"],
                "采用来源编号": clause["采用来源编号"],
                "采用补充协议": clause["采用补充协议"],
                "采用文本": clause["采用文本"],
                "付款期限": clause["付款期限"],
                "付款截止日期": clause["付款截止日期"],
                "验收日期": clause["验收日期"],
                "适用补充协议": clause["适用补充协议"],
                "被覆盖补充协议": clause["被覆盖补充协议"],
                "不适用补充协议": clause["不适用补充协议"],
                "待核实补充协议": clause["待核实补充协议"],
                "未生效或已撤回": clause["未生效或已撤回"],
                "证据": _evidence_digest(clause["证据"]),
            }
            for clause in result["条款判定"]
        ],
    }
