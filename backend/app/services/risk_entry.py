"""风险记录领域服务：接收扫描结果、触发修正建议生成、支持按合同和风险等级查询。

风险记录承接条款扫描的可执行判定。付款风险只有在实际交付事实补齐后
才允许「登记风险」并生成修正建议；尚待确认的事实不能当成已核实。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.determination import (
    determination_snapshot,
    evaluate,
    normalize_facts,
)
from app.store import store

ACTION_REGISTER = "登记风险"
ACTION_SUPPLEMENT_FACT = "补齐交付事实"


class RiskEntryService(BaseModuleService):
    MODULE = "risk_entry"
    ENTITY = "风险条目"
    OPERATION_TERM = ACTION_REGISTER
    LIST_FIELDS = [
        "风险类型", "涉及条款", "严重程度", "处置状态", "判定状态",
        "付款期限", "关联协议编号", "采用交付事实", "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["风险类型", "涉及条款", "严重程度"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        ACTION_REGISTER: "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        ACTION_SUPPLEMENT_FACT: "草稿",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]
    ACTION_INPUTS = {
        ACTION_SUPPLEMENT_FACT: ["实际交付日期", "预测交付日期", "是否季度末交付", "交付事实"],
    }

    def query_by_contract(self, contract_name: str) -> list[dict[str, Any]]:
        """按合同名称查询关联的所有风险记录。"""
        rows = store.rows(self.MODULE)
        return [
            row for row in rows
            if contract_name in str(row.get("涉及条款", ""))
        ]

    def query_by_risk_level(self, risk_level: str) -> list[dict[str, Any]]:
        """按风险等级查询风险记录。"""
        rows = store.rows(self.MODULE)
        return [
            row for row in rows
            if row.get("严重程度") == risk_level
        ]

    def get_risk_statistics(self) -> dict[str, Any]:
        """返回风险统计汇总：按等级和处置状态分组。"""
        rows = store.rows(self.MODULE)
        by_level = {"高风险": 0, "中风险": 0, "低风险": 0}
        by_disposal: dict[str, int] = {}
        for row in rows:
            level = row.get("严重程度", "")
            if level in by_level:
                by_level[level] += 1
            disposal = row.get("处置状态", "未处置")
            by_disposal[disposal] = by_disposal.get(disposal, 0) + 1

        return {
            "total": len(rows),
            "by_level": by_level,
            "by_disposal": by_disposal,
            "pending": sum(1 for row in rows if row.get("pending")),
            "abnormal": sum(1 for row in rows if row.get("abnormal")),
        }

    # ---------- 交付事实与登记 ----------
    def run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        if action == ACTION_SUPPLEMENT_FACT:
            return self._supplement_delivery_fact(entry_id, values or {})
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if action == ACTION_REGISTER:
                allowed, message = self._registration_gate(entry)
                if not allowed:
                    return None, message
            entry, msg = self._run_action(entry_id, action, values)
        # 在 edit 上下文外创建跨模块记录
        if entry and action == ACTION_REGISTER:
            self._create_replacement_suggestion(entry)
        return entry, msg

    def _registration_gate(self, entry: dict[str, Any]) -> tuple[bool, str]:
        """付款风险必须已有实际交付事实才允许登记。"""
        payment = bool(entry.get("_payment_risk")) or bool(entry.get("_requires_delivery_fact"))
        if payment and not entry.get("_delivery_confirmed"):
            return False, (
                "该付款风险尚待确认实际交付是否属于季度末交付，"
                "请先补齐实际交付事实后再登记风险"
            )
        if entry.get("_executable") is False:
            return False, "该风险对应的条款判定不可执行，不能登记为已核实风险"
        return True, ""

    def _supplement_delivery_fact(
        self, entry_id: int, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        """补齐实际交付事实后重新判定，并刷新该条目可执行性。"""
        facts = normalize_facts(values)
        if not facts["已确认"]:
            return None, "仍缺少可核实的实际交付日期或交付性质，无法补齐"
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if entry.get("status") == "已确认":
                return None, "风险已登记，交付事实变动请新建扫描报告重新判定"
            snap = dict(entry.get("_determination") or {})
            clause_ref = entry.get("_clause_ref", "")
            clause_snapshot = next(
                (c for c in snap.get("条款判定", []) if c.get("条款") == clause_ref),
                None,
            )
            basis = entry.get("_basis", "")
            executable = entry.get("_executable", True)
            if clause_snapshot is not None:
                # 用补齐后的事实重新评估整份扫描，取回同一条款的判定
                inputs = entry.get("_scan_inputs") or {}
                result = evaluate({
                    "被扫合同": entry.get("_contract", str(entry.get("涉及条款", "")).split(" ")[0]),
                    "条款文本": entry.get("_scan_clause_text", ""),
                    "amendment_ids": inputs.get("amendment_ids", []),
                    "amendment_texts": inputs.get("amendment_texts", []),
                    "交付事实": facts,
                })
                refreshed = next(
                    (c for c in result["条款判定"] if c.get("条款") == clause_ref), None
                )
                if refreshed is None:
                    return None, "无法重新判定该条款，请重新提交扫描"
                snap = determination_snapshot(result)
                clause_snapshot = next(
                    c for c in snap["条款判定"] if c.get("条款") == clause_ref
                )
                basis = clause_snapshot.get("依据", basis)
                finding = next(
                    (f for f in result["风险发现"]
                     if f.get("条款") == clause_ref and f.get("rule_id") == entry.get("_rule_id")),
                    None,
                )
                executable = bool(finding.get("可执行")) if finding else clause_snapshot["可执行"]
                entry["付款期限"] = (finding or {}).get("付款期限", entry.get("付款期限", ""))
                entry["关联协议编号"] = (finding or {}).get("关联协议", entry.get("关联协议编号", ""))
                entry["采用交付事实"] = snap["交付事实"]["交付事实摘要"]
                entry["_adopted_text"] = (finding or {}).get("采用文本", entry.get("_adopted_text", ""))
            entry["判定状态"] = (clause_snapshot or {}).get("判定", entry.get("判定状态", ""))
            entry["_delivery_confirmed"] = True
            entry["_requires_delivery_fact"] = False
            entry["_executable"] = executable
            entry["_basis"] = basis
            entry["_determination"] = snap
            entry["处置状态"] = "待处置" if executable else "不可执行"
            entry["备注说明"] = (
                f"{entry.get('备注说明', '').splitlines()[0]}\n"
                f"交付事实已补齐：{snap['交付事实']['交付事实摘要']}\n"
                f"判定：{entry['判定状态']}；依据：{basis}"
            )
        return entry, "已补齐交付事实，现在可以登记风险" if executable else "已补齐交付事实，但条款判定仍不可执行"

    def _run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        entry, msg = super()._run_action(entry_id, action, values)
        if entry is not None and action == ACTION_REGISTER:
            entry["处置状态"] = "已登记"
            entry["_risk_registered_from"] = entry.get("_determination", {}).get("判定状态", "")
        return entry, msg

    def _create_replacement_suggestion(self, risk_entry: dict[str, Any]) -> None:
        """根据风险记录生成修正建议；判定不可执行时不生成。"""
        if risk_entry.get("_executable") is False:
            return
        resolution = risk_entry.get("_resolution", "")
        note = risk_entry.get("备注说明", "")
        adopted = risk_entry.get("_adopted_text", "")
        basis = risk_entry.get("_basis", "")
        snap = risk_entry.get("_determination") or {}
        clause = next(
            (c for c in snap.get("条款判定", []) if c.get("条款") == risk_entry.get("_clause_ref")),
            {},
        )

        with store.edit("replacement"):
            repl_rows = store.rows("replacement")
            max_id = max((int(row.get("id", 0)) for row in repl_rows), default=0) + 1

            repl_record = {
                "id": max_id,
                "原文摘录": adopted or str(risk_entry.get("涉及条款", "")),
                "风险说明": (
                    f"风险类型：{risk_entry.get('风险类型', '')}，"
                    f"严重程度：{risk_entry.get('严重程度', '')}；判定：{clause.get('判定', '')}"
                ),
                "修正方案": resolution or "请根据风险提示调整相关条款",
                "增补条款": "",
                "付款期限": risk_entry.get("付款期限", ""),
                "关联协议编号": risk_entry.get("关联协议编号", ""),
                "采用交付事实": risk_entry.get("采用交付事实", ""),
                "登记编号": f"REPL-{max_id:04d}",
                "负责人": risk_entry.get("负责人", "系统自动"),
                "生效版本": risk_entry.get("生效版本", ""),
                "备注说明": (
                    f"基于风险记录 {risk_entry.get('登记编号', '')} 自动生成\n"
                    f"依据：{basis}\n{note}"
                ),
                "status": "草稿",
                "pending": True,
                "abnormal": risk_entry.get("严重程度") == "高风险",
                "_risk_id": risk_entry.get("id"),
                "_linked_risk": risk_entry.get("登记编号", ""),
                "_determination": snap,
            }
            repl_rows.append(repl_record)

