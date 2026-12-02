"""条款扫描领域服务：结合补充协议正文判定规则适用范围后生成扫描报告。

扫描不再只对原文做关键词匹配。提交扫描时一并携带补充协议与交付事实，
由 determination 判定每份补充协议是否适用、哪份文本实际生效，命中结果
带上来源、可执行性和原文快照，再写入风险记录。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.determination import determination_snapshot, evaluate
from app.services.rule_engine import get_enabled_rules
from app.store import store

ACTION_UPDATE_DELIVERY = "更正交付日期"


def _split_refs(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [token.strip() for token in str(value).replace("，", ",").split(",") if token.strip()]


class ClauseScannerService(BaseModuleService):
    MODULE = "clause_scanner"
    ENTITY = "扫描报告"
    OPERATION_TERM = "确认扫描"
    LIST_FIELDS = ["被扫合同", "扫描范围", "扫描结果", "风险等级", "判定状态", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["被扫合同", "扫描范围", "扫描结果"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "确认扫描": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        ACTION_UPDATE_DELIVERY: "待确认",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]
    ACTION_INPUTS = {
        ACTION_UPDATE_DELIVERY: ["实际交付日期", "预测交付日期", "是否季度末交付", "交付事实"],
    }

    # ---------- 登记 ----------
    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """登记扫描报告并同步生成风险记录（跨模块写入需在 edit 之外）。"""
        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing
        if not entry.get("_findings"):
            # 没有条款可判定时回退为普通登记（例如仅补录历史扫描报告）。
            return entry, []
        findings = entry.get("_findings", [])
        if entry.get("id"):
            self._auto_create_risk_entries(
                str(entry.get("被扫合同", "")), entry["id"], findings, entry
            )
        return entry, []

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 「扫描结果」在登记时用于承载待判定条款正文；为空时回退到旧调用方式。
        clause_text = str(values.get("条款文本") or values.get("扫描结果") or "").strip()
        if not clause_text:
            entry, missing = super()._create_entry(values)
            return entry, missing
        values = {**values, "扫描结果": clause_text}
        entry, missing = super()._create_entry(values)
        if entry is None:
            return None, missing
        if not clause_text or clause_text == "—":
            return entry, []
        inputs = self._resolve_inputs(values)
        result = evaluate({
            "被扫合同": values.get("被扫合同", ""),
            "条款文本": clause_text,
            **inputs,
        })
        self._apply(entry, result, clause_text, values, inputs)
        return entry, []

    def _resolve_inputs(self, values: dict[str, Any]) -> dict[str, Any]:
        refs = _split_refs(values.get("补充协议") or values.get("补充协议编号"))
        inline = values.get("补充协议正文") or []
        if isinstance(inline, str):
            inline = [{"补充内容": inline, "status": "已确认"}]
        facts = {
            "实际交付日期": values.get("实际交付日期") or "",
            "预测交付日期": values.get("预测交付日期") or "",
            "是否季度末交付": values.get("是否季度末交付") if values.get("是否季度末交付") not in (None, "") else None,
            "交付事实": values.get("交付事实") or values.get("交付情况") or "",
        }
        return {
            "amendment_ids": refs,
            "amendment_texts": inline,
            "交付事实": facts,
        }

    def _apply(
        self,
        entry: dict[str, Any],
        result: dict[str, Any],
        clause_text: str,
        values: dict[str, Any],
        inputs: dict[str, Any],
    ) -> None:
        findings = result["风险发现"]
        summary = result["风险汇总"]
        entry["扫描结果"] = (
            f"共发现{len(findings)}项风险：可执行{result['可执行风险数']}项，"
            f"待核实{result['待核实风险数']}项"
        )
        entry["风险等级"] = summary["overall_risk"] if findings else "无风险"
        entry["判定状态"] = result["判定状态"]
        entry["备注说明"] = "；".join(
            clause["依据"] for clause in result["条款判定"]
        ) or f"扫描完成：高风险{summary['high_count']}项、中风险{summary['medium_count']}项、低风险{summary['low_count']}项"
        entry["_determination"] = determination_snapshot(result)
        entry["_findings"] = findings
        entry["_risk_summary"] = summary
        entry["_delivery_facts"] = result["交付事实"]
        entry["_clause_text"] = clause_text
        entry["_amendment_inputs"] = {
            "amendment_ids": inputs.get("amendment_ids", []),
            "amendment_texts": inputs.get("amendment_texts", []),
        }
        entry["_determination_status"] = result["判定状态"]

    # ---------- 扫描接口 ----------
    def scan_contract(
        self,
        contract_name: str,
        clause_text: str,
        amendments: Any = None,
        delivery_facts: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """对指定合同执行条款扫描，返回扫描结果和风险发现。"""
        values = {
            "被扫合同": contract_name,
            "扫描范围": "全部条款",
            "扫描结果": clause_text,
            "补充协议": amendments or [],
            "实际交付日期": (delivery_facts or {}).get("实际交付日期"),
            "预测交付日期": (delivery_facts or {}).get("预测交付日期"),
            "是否季度末交付": (delivery_facts or {}).get("是否季度末交付"),
            "交付事实": (delivery_facts or {}).get("交付事实"),
        }
        entry, missing = self.create_entry(values)
        if entry is None:
            return {"error": "；".join(missing), "scan_id": 0, "findings": []}

        findings = entry.get("_findings", [])
        scan_id = entry["id"]

        determination = entry.get("_determination") or {}
        return {
            "scan_id": scan_id,
            "contract_name": contract_name,
            "判定状态": entry.get("判定状态"),
            "判定": determination,
            "风险发现": findings,
            "risk_summary": entry.get("_risk_summary"),
            "可执行风险数": sum(1 for finding in findings if finding.get("可执行")),
            "待核实风险数": sum(1 for finding in findings if not finding.get("可执行")),
            "findings_count": len(findings),
            "findings": findings,
            "enabled_rules_count": len(get_enabled_rules()),
        }

    # ---------- 交付日期更正 ----------
    def run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        if action != ACTION_UPDATE_DELIVERY:
            return super().run_action(entry_id, action, values)
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if entry.get("status") == "已撤回":
                return None, "扫描报告已撤回，不能再更正交付日期"
            values = values or {}
            facts = dict(entry.get("_delivery_facts") or {})
            for field in ("实际交付日期", "预测交付日期", "是否季度末交付", "交付事实"):
                if values.get(field) not in (None, ""):
                    facts[field] = values[field]
            inputs = entry.get("_amendment_inputs") or {}
            result = evaluate({
                "被扫合同": entry.get("被扫合同", ""),
                "条款文本": entry.get("_clause_text", ""),
                "amendment_ids": inputs.get("amendment_ids", []),
                "amendment_texts": inputs.get("amendment_texts", []),
                "交付事实": facts,
            })
            self._apply(
                entry,
                result,
                entry.get("_clause_text", ""),
                {},
                inputs,
            )
            # 回填本次实际使用的交付事实，供再次更正时在此基础上修改
            entry["_delivery_facts"] = result["交付事实"]

        self._sync_linked_risks(entry)
        return entry, f"交付事实已更正，当前判定：{entry.get('判定状态')}"

    def _sync_linked_risks(self, scan: dict[str, Any]) -> None:
        """把更正后的判定同步到尚未确认的风险条目，已登记条目保留原快照。"""
        findings = scan.get("_findings", [])
        recent = {(f.get("条款"), f.get("rule_id")): f for f in findings}
        snap = scan.get("_determination") or {}
        clause_map = {item["条款"]: item for item in snap.get("条款判定", [])}
        with store.edit("risk_entry"):
            for row in store.rows("risk_entry"):
                if row.get("_scan_id") != scan.get("id"):
                    continue
                if row.get("status") == "已确认" or row.get("status") == "已撤回":
                    continue
                finding = recent.get((row.get("_clause_ref"), row.get("_rule_id")))
                if finding is None:
                    continue
                clause = clause_map.get(row.get("_clause_ref"), {})
                row["判定状态"] = clause.get("判定", "")
                row["付款期限"] = finding.get("付款期限", "")
                row["关联协议编号"] = finding.get("关联协议", "")
                row["采用交付事实"] = snap.get("交付事实", {}).get("交付事实摘要", "") if snap.get("交付事实已确认") else ""
                row["处置状态"] = "待处置" if finding.get("可执行") else "待补齐交付事实"
                row["_executable"] = finding.get("可执行", False)
                row["_delivery_confirmed"] = snap.get("交付事实已确认", False)
                row["_requires_delivery_fact"] = bool(finding.get("是否付款风险")) and not snap.get("交付事实已确认", False)
                row["_basis"] = finding.get("依据", "")
                row["_determination"] = snap
                row["_adopted_text"] = finding.get("采用文本", "")
                row["备注说明"] = self._risk_note(finding, clause)
                row["pending"] = True

    # ---------- 风险落库 ----------
    def _risk_note(self, finding: dict[str, Any], clause: dict[str, Any] | None) -> str:
        source = finding.get("来源", "")
        basis = finding.get("依据", "")
        text = (
            f"扫描发现：{finding.get('suggestion', '')[:40]}…\n"
            f"来源：{source}；采用文本：{finding.get('采用文本', '')[:60]}\n"
            f"判定：{(clause or {}).get('判定', '')}；依据：{basis}"
        )
        return text

    def _auto_create_risk_entries(
        self,
        contract_name: str,
        scan_id: int,
        findings: list[dict[str, Any]],
        entry: dict[str, Any] | None = None,
    ) -> None:
        """将每项命中写入 risk_entry，附带判定、来源与文本快照。"""
        entry = entry or {}
        snap = entry.get("_determination") or {}
        clause_map = {item["条款"]: item for item in snap.get("条款判定", [])}
        delivery_confirmed = snap.get("交付事实已确认", False)
        delivery_summary = snap.get("交付事实", {}).get("交付事实摘要", "") if delivery_confirmed else ""

        with store.edit("risk_entry"):
            risk_rows = store.rows("risk_entry")
            max_id = max((int(row.get("id", 0)) for row in risk_rows), default=0)

            for finding in findings:
                max_id += 1
                clause = clause_map.get(finding.get("条款"), {})
                payment = bool(finding.get("是否付款风险"))
                requires_fact = payment and not delivery_confirmed
                risk_record = {
                    "id": max_id,
                    "风险类型": finding["rule_name"],
                    "涉及条款": f"{contract_name} {finding.get('条款', '')}",
                    "严重程度": finding["risk_level"],
                    "处置状态": "待补齐交付事实" if requires_fact else ("待处置" if finding.get("可执行") else "不可执行"),
                    "判定状态": clause.get("判定", ""),
                    "付款期限": finding.get("付款期限", ""),
                    "关联协议编号": finding.get("关联协议", ""),
                    "采用交付事实": delivery_summary,
                    "登记编号": f"RISK-{max_id:04d}",
                    "负责人": "系统自动",
                    "生效版本": f"scan-{scan_id}",
                    "备注说明": self._risk_note(finding, clause),
                    "status": "草稿",
                    "pending": True,
                    "abnormal": finding["risk_level"] == "高风险",
                    "_scan_id": scan_id,
                    "_rule_id": finding["rule_id"],
                    "_clause_ref": finding.get("条款", ""),
                    "_resolution": finding["resolution"],
                    "_source": finding.get("来源", ""),
                    "_source_code": finding.get("来源编号", ""),
                    "_adopted_text": finding.get("采用文本", ""),
                    "_basis": finding.get("依据", ""),
                    "_executable": finding.get("可执行", False),
                    "_payment_risk": payment,
                    "_delivery_confirmed": delivery_confirmed,
                    "_requires_delivery_fact": requires_fact,
                    "_contract": contract_name,
                    "_scan_clause_text": entry.get("_clause_text", ""),
                    "_scan_inputs": entry.get("_amendment_inputs", {}),
                    "_determination": snap,
                }
                risk_rows.append(risk_record)
