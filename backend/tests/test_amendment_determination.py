"""补充协议适用范围判定测试。

覆盖：后签补充协议只在明确条件成立时优先；交付事实未补齐时不产生
可执行付款建议；更正交付日期与撤回补充协议后仍可核验来源。
"""
from __future__ import annotations

import os

import pytest

os.environ["WORKBENCH_DB"] = "runtime/test_workbench.sqlite3"

pytestmark = pytest.mark.usefixtures("clean_db")

PAYMENT_CLAUSE = "第5条 付款方式：验收合格后30日内支付价款。"


def _seed_amendments():
    from app.store import store

    with store.edit("amendment"):
        store.rows("amendment").extend([
            {
                "id": 90, "status": "已确认", "pending": False, "abnormal": False,
                "原始合同": "测试付款合同",
                "补充内容": "验收日期为2026-12-20，验收合格后30日内支付",
                "签署日期": "2026-11-01", "生效条件": "双方签署后生效",
                "登记编号": "AMEN-9001", "负责人": "张法务", "生效版本": "v1", "备注说明": "",
            },
            {
                "id": 91, "status": "已确认", "pending": False, "abnormal": False,
                "原始合同": "测试付款合同",
                "补充内容": "本补充协议仅适用于季度末交付，验收日期为2026-12-30，验收合格后45日内支付",
                "签署日期": "2026-11-20", "生效条件": "双方签署后生效",
                "登记编号": "AMEN-9002", "负责人": "张法务", "生效版本": "v1", "备注说明": "",
            },
        ])


def _scan(facts):
    from app.services.clause_scanner import ClauseScannerService

    return ClauseScannerService().scan_contract(
        "测试付款合同",
        PAYMENT_CLAUSE,
        amendments=["AMEN-9001", "AMEN-9002"],
        delivery_facts=facts,
    )


def test_later_amendment_only_applies_to_quarter_end():
    _seed_amendments()
    result = _scan({"实际交付日期": "2026-12-30"})
    clause = result["判定"]["条款判定"][0]

    assert clause["判定"] == "以补充协议为准"
    assert clause["采用来源编号"] == "AMEN-9002"
    assert clause["付款期限"] == "验收合格后45日内"
    assert clause["验收日期"] == "2026-12-30"
    assert "AMEN-9001" in clause["被覆盖补充协议"]
    assert clause["原条款仍有效"] is False


def test_conditional_scope_does_not_override_by_signing_date():
    _seed_amendments()
    result = _scan({"实际交付日期": "2026-12-10"})
    clause = result["判定"]["条款判定"][0]

    # 后签协议只在季度末交付时生效；本次不是季度末，应采用早签的无条件协议。
    assert clause["采用来源编号"] == "AMEN-9001"
    assert clause["付款期限"] == "验收合格后30日内"
    assert clause["验收日期"] == "2026-12-20"
    assert "AMEN-9002" in clause["不适用补充协议"]


def test_unconfirmed_delivery_produces_no_executable_advice():
    _seed_amendments()
    # 只有预测日期，属于尚待确认的事实。
    result = _scan({"预测交付日期": "2026-12-29"})

    assert result["判定状态"] == "待核实"
    assert result["判定"]["交付事实已确认"] is False
    assert result["判定"]["条款判定"][0]["原条款仍有效"] is None
    assert result["可执行风险数"] == 0
    assert all(not finding["可执行"] for finding in result["风险发现"])


def test_payment_risk_registration_requires_actual_delivery_fact():
    from app.services.risk_entry import RiskEntryService
    from app.store import store

    _seed_amendments()
    scan = _scan({"预测交付日期": "2026-12-29"})
    risk_svc = RiskEntryService()
    risks = risk_svc.query_by_contract("测试付款合同")
    payment = next(r for r in risks if r["风险类型"] == "付款条件不明确")

    entry, message = risk_svc.run_action(payment["id"], "登记风险")
    assert entry is None
    assert "补齐" in message
    assert not [r for r in store.rows("replacement") if r.get("_risk_id") == payment["id"]]

    entry, _ = risk_svc.run_action(payment["id"], "补齐交付事实", {"实际交付日期": "2026-12-30"})
    assert entry is not None
    assert entry["判定状态"] == "以补充协议为准"

    entry, message = risk_svc.run_action(payment["id"], "登记风险")
    assert entry is not None, message
    suggestions = [r for r in store.rows("replacement") if r.get("_risk_id") == payment["id"]]
    assert len(suggestions) == 1
    assert suggestions[0]["付款期限"] == "验收合格后45日内"
    assert suggestions[0]["关联协议编号"] == "AMEN-9002"
    assert "季度末" in suggestions[0]["采用交付事实"]


def test_delivery_date_correction_refreshes_pending_risks():
    from app.services.clause_scanner import ClauseScannerService
    from app.services.risk_entry import RiskEntryService

    _seed_amendments()
    scan = _scan({"预测交付日期": "2026-12-29"})
    assert scan["判定状态"] == "待核实"

    entry, message = ClauseScannerService().run_action(
        scan["scan_id"], "更正交付日期", {"实际交付日期": "2026-12-10"}
    )
    assert entry is not None, message
    assert entry["判定状态"] == "可执行"

    risks = RiskEntryService().query_by_contract("测试付款合同")
    payment = next(r for r in risks if r["风险类型"] == "付款条件不明确")
    assert payment["判定状态"] == "以补充协议为准"
    assert payment["付款期限"] == "验收合格后30日内"
    assert payment["关联协议编号"] == "AMEN-9001"
    assert payment["_delivery_confirmed"] is True


def test_registered_risk_keeps_evidence_after_amendment_withdrawn():
    from app.services.risk_entry import RiskEntryService
    from app.store import store

    _seed_amendments()
    _scan({"实际交付日期": "2026-12-30"})
    risk_svc = RiskEntryService()
    payment = next(
        r for r in risk_svc.query_by_contract("测试付款合同")
        if r["风险类型"] == "付款条件不明确" and r.get("_source_code") == "AMEN-9002"
    )
    risk_svc.run_action(payment["id"], "登记风险")

    with store.edit("amendment"):
        for row in store.rows("amendment"):
            if row["登记编号"] == "AMEN-9002":
                row["status"] = "已撤回"

    registered = next(r for r in risk_svc.query_by_contract("测试付款合同") if r["id"] == payment["id"])
    snapshot = registered["_determination"]
    assert {item["登记编号"]: item["状态"] for item in snapshot["补充协议"]}["AMEN-9002"] == "已确认"
    # 引用该协议的命中在登记时保留了实际采用的文本与来源，撤回后仍可核对。
    adopted = [r for r in store.rows("replacement") if r.get("_risk_id") == payment["id"]][0]
    assert "仅适用于季度末交付" in adopted["原文摘录"]
    assert "AMEN-9002" in adopted["关联协议编号"]


def test_conflicting_amendments_are_flagged_not_silently_overwritten():
    _seed_amendments()
    result = _scan({"实际交付日期": "2026-12-30"})
    conflicts = [f for f in result["风险发现"] if f["rule_id"] == "AMEND-CONFLICT"]
    assert len(conflicts) == 1
    assert "AMEN-9001" in conflicts[0]["冲突说明"]
    assert "AMEN-9002" in conflicts[0]["冲突说明"]
