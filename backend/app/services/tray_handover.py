"""托盘交接单领域服务：分拣员按拖网网次批量交接实际托盘，库管逐盘验收。

业务规则：
- 托盘身份 = (来源网次, 托盘号)，两次拖网各自的「1号」盘互不干扰；
- 验收合格的盘在样品登记中生成入库记录并分配唯一货位，关联交接单与实际托盘；
- 缺标签或拒收的盘退回原拖网记录，计入拖网待处理盘数，交还分拣员处理；
- 签收按盘幂等：整单提交中断后可从未签收盘接着办理，已签收盘保留原入库记录；
- 改签与签收并发时按交接单串行：已进库的盘改签须库管接手，未进库的盘分拣台可改；
- 同一盘实物在任一时点只对应一个有效存放位置。
"""
from __future__ import annotations

import re
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

# 托盘状态
TRAY_PENDING = "待签收"
TRAY_SIGNED = "已签收"
TRAY_REJECTED = "已拒收"


class TrayHandoverService(BaseModuleService):
    MODULE = "tray_handover"
    ENTITY = "托盘交接单"
    OPERATION_TERM = "整单签收"
    LIST_FIELDS = ["交接单号", "来源拖网", "托盘清单", "分拣员", "库管", "提交时间", "验收进度", "备注说明"]
    REQUIRED_FIELDS = ["交接单号", "来源拖网", "托盘清单", "分拣员", "库管"]
    STATUS_ORDER = ["待验收", "验收中", "已完成", "部分退回"]
    ACTION_RULES = {"整单签收": "验收中", "退回托盘": "部分退回", "更正标签": "验收中"}
    NEGATIVE_ACTIONS = ["退回托盘"]

    # ------------------------------------------------------------------
    # 登记：分拣员从一份拖网记录批量交接实际托盘
    # ------------------------------------------------------------------
    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing

        # 来源拖网必须真实存在，交接的才是一网实际样品
        trawl_ref = str(values.get("来源拖网") or "").strip()
        trawl = self._find_trawl(trawl_ref)
        if trawl is None:
            return None, [f"来源拖网「{trawl_ref}」不存在"]

        trays, parse_error = self._parse_tray_list(str(values.get("托盘清单") or ""))
        if parse_error:
            return None, [parse_error]

        rows = store.rows(self.MODULE)
        entry: dict[str, Any] = {
            "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
        }
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["来源拖网"] = str(trawl.get("id"))
        entry["验收进度"] = f"0/{len(trays)}"
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        entry["trawl_id"] = int(trawl.get("id"))
        entry["trays"] = trays
        rows.append(entry)
        return entry, []

    # ------------------------------------------------------------------
    # 动作分派
    # ------------------------------------------------------------------
    def run_action(self, entry_id: int, action: str, remark: str = "") -> tuple[dict[str, Any] | None, str]:
        if action not in self.ACTION_RULES:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        if action == "整单签收":
            return self.sign_trays(entry_id)
        if action == "退回托盘":
            tray_nos = self._parse_remark_trays(remark)
            return self.reject_trays(entry_id, tray_nos=tray_nos or None)
        # 更正标签：remark 形如「盘号:2;标签:深海鱼类」
        tray_no, new_label = self._parse_remark_relabel(remark)
        if not tray_no or not new_label:
            return None, "更正标签需在备注中给出「盘号:<编号>;标签:<新标签>」"
        entry, message = self.relabel_tray(entry_id, tray_no, new_label, actor="sorter")
        return entry, message

    # ------------------------------------------------------------------
    # 库管逐盘验收（整单签收）：盘级幂等，可中断续办
    # ------------------------------------------------------------------
    def sign_trays(
        self,
        entry_id: int,
        tray_nos: list[str] | None = None,
        keeper: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        lock = store.lock_for(f"tray_handover:{entry_id}")
        with lock:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            trays = self._trays_of(entry)
            targets = [
                tray for tray in trays
                if tray_nos is None or str(tray["tray_no"]) in {str(n) for n in tray_nos}
            ]
            if not targets:
                return None, "交接单中没有可签收的托盘"

            results: list[str] = []
            for tray in targets:
                no = tray["tray_no"]
                state = tray.get("state")
                if state == TRAY_SIGNED:
                    # 已签收的盘保留原入库记录，重复提交不重建
                    results.append(f"托盘{no}：此前已签收，保留原入库记录（货位{tray.get('bin')}）")
                    continue
                if state == TRAY_REJECTED:
                    results.append(f"托盘{no}：已拒收退回原拖网，待分拣员处理")
                    continue
                label = str(tray.get("label") or "").strip()
                if not label:
                    # 缺标签的托盘不得混入已入库样品，验收不合格退回原拖网
                    self._return_to_trawl(entry, tray, "缺标签")
                    results.append(f"托盘{no}：缺标签，验收不合格，已退回原拖网")
                    continue
                bin_code = self._check_in_tray(entry, tray, keeper or str(entry.get("库管") or ""))
                results.append(f"托盘{no}：验收合格已入库，货位{bin_code}")

            self._refresh(entry)
            summary = self._progress_text(entry)
            return entry, f"{entry.get('交接单号')}签收结果（{summary}）：" + "；".join(results)

    # ------------------------------------------------------------------
    # 拒收：未验收/拒收的托盘回到原拖网记录供分拣员处理
    # ------------------------------------------------------------------
    def reject_trays(
        self,
        entry_id: int,
        tray_nos: list[str] | None = None,
        reason: str = "库管拒收",
    ) -> tuple[dict[str, Any] | None, str]:
        lock = store.lock_for(f"tray_handover:{entry_id}")
        with lock:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            trays = self._trays_of(entry)
            targets = [
                tray for tray in trays
                if tray.get("state") == TRAY_PENDING
                and (tray_nos is None or str(tray["tray_no"]) in {str(n) for n in tray_nos})
            ]
            if not targets:
                return None, "没有待签收的托盘可退回（已签收的托盘保留原入库记录，不可退回）"
            results = []
            for tray in targets:
                self._return_to_trawl(entry, tray, reason)
                results.append(f"托盘{tray['tray_no']}已退回拖网{entry.get('trawl_id')}")
            self._refresh(entry)
            return entry, "；".join(results)

    # ------------------------------------------------------------------
    # 改签：分拣员更正标签与库管签收并发时，按交接单串行裁定
    # ------------------------------------------------------------------
    def relabel_tray(
        self,
        entry_id: int,
        tray_no: str,
        new_label: str,
        actor: str = "sorter",
    ) -> tuple[dict[str, Any] | None, str]:
        new_label = str(new_label or "").strip()
        if not new_label:
            return None, "新标签不能为空；如需空标签请走拒收退回流程"
        lock = store.lock_for(f"tray_handover:{entry_id}")
        with lock:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            tray = self._find_tray(entry, tray_no)
            if tray is None:
                return None, f"交接单{entry.get('交接单号')}中不存在托盘{tray_no}"

            state = tray.get("state")
            if state == TRAY_REJECTED:
                return None, f"托盘{tray_no}已拒收退回原拖网，请分拣员在拖网记录侧处理"

            if state == TRAY_SIGNED:
                # 已进库：同一盘只能有一个有效货位，改签不动货位，须库管接手
                bin_code = tray.get("bin")
                if actor != "keeper":
                    return None, (
                        f"托盘{tray_no}已进库（货位{bin_code}），"
                        "改签须库管接手，分拣台不可直接更正"
                    )
                old_label = str(tray.get("label") or "")
                tray["label"] = new_label
                sample = store.find("sample_registry", int(tray.get("sample_id") or 0))
                if sample is not None:
                    sample["托盘标签"] = new_label
                    sample["备注说明"] = (
                        f"{sample.get('备注说明', '')}；库管改签：{old_label}→{new_label}"
                    ).strip("；")
                return entry, (
                    f"托盘{tray_no}已进库（货位{bin_code}），库管接手改签，"
                    f"登记标签已同步（{old_label}→{new_label}），货位不变"
                )

            # 待签收：分拣台还能继续更正
            old_label = str(tray.get("label") or "")
            tray["label"] = new_label
            who = "库管" if actor == "keeper" else "分拣台"
            return entry, (
                f"托盘{tray_no}尚未进库，{who}已更正标签"
                f"（{old_label or '空'}→{new_label}），可继续办理签收"
            )

    # ------------------------------------------------------------------
    # 查询：交接结果 / 拖网待处理盘数
    # ------------------------------------------------------------------
    def handover_result(self, entry_id: int) -> dict[str, Any] | None:
        """逐盘交接结果：是否进库、货位、是否库管接手。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        trays = []
        for tray in self._trays_of(entry):
            trays.append({
                "tray_no": tray["tray_no"],
                "label": tray.get("label", ""),
                "state": tray.get("state"),
                "in_storage": tray.get("state") == TRAY_SIGNED,
                "bin": tray.get("bin"),
                "sample_id": tray.get("sample_id"),
                "handler": "库管" if tray.get("state") == TRAY_SIGNED else "分拣台",
                "reject_reason": tray.get("reject_reason", ""),
            })
        return {
            "handover_id": entry["id"],
            "交接单号": entry.get("交接单号"),
            "trawl_id": entry.get("trawl_id"),
            "status": entry.get("status"),
            "验收进度": entry.get("验收进度"),
            "trays": trays,
        }

    def pending_trays_of_trawl(self, trawl_id: int) -> dict[str, Any] | None:
        """返查拖网记录：待分拣员处理的托盘数与盘号清单。"""
        trawl = store.find("bio_trawl", int(trawl_id))
        if trawl is None:
            return None
        return {
            "trawl_id": int(trawl_id),
            "待处理盘数": int(trawl.get("待处理盘数") or 0),
            "退回托盘": list(trawl.get("退回托盘") or []),
        }

    # ------------------------------------------------------------------
    # 内部：入库、货位、退回、进度
    # ------------------------------------------------------------------
    def _check_in_tray(self, entry: dict[str, Any], tray: dict[str, Any], keeper: str) -> str:
        """验收合格 → 样品登记入库。同一盘实物任一时刻只对应一个有效货位。"""
        trawl_id = int(entry.get("trawl_id") or 0)
        tray_no = str(tray["tray_no"])
        # 样品编号携带网次：两次拖网各自的 1 号盘各归原网次
        sample_no = f"TRAY-{trawl_id:04d}-{tray_no}"
        trawl = store.find("bio_trawl", trawl_id) or {}

        existing = store.find_one_by("sample_registry", "样品编号", sample_no)
        if existing is not None:
            # 该盘已有入库记录：复用原货位，不新建、不挪位
            bin_code = str(existing.get("存放位置") or "")
            tray.update({
                "state": TRAY_SIGNED,
                "sample_id": existing.get("id"),
                "bin": bin_code,
            })
            return bin_code

        bin_code = self._allocate_bin()
        registry_rows = store.rows("sample_registry")
        sample = {
            "id": max((int(r.get("id", 0)) for r in registry_rows), default=0) + 1,
            "样品编号": sample_no,
            "样品类型": "生物样品",
            "采集站位": trawl.get("拖网站位", ""),
            "保存方式": "冷藏保存",
            "存放位置": bin_code,
            "登记人": keeper,
            "登记日期": str(entry.get("提交时间") or ""),
            "备注说明": (
                f"托盘交接单{entry.get('交接单号')}验收合格入库；"
                f"网次{trawl_id}托盘{tray_no}；标签：{tray.get('label')}"
            ),
            "status": "已入库",
            "pending": False,
            "abnormal": False,
            "synced_from": "tray_handover",
            "handover_id": entry.get("id"),
            "tray_no": tray_no,
            "trawl_id": trawl_id,
            "托盘标签": tray.get("label", ""),
        }
        registry_rows.append(sample)
        tray.update({"state": TRAY_SIGNED, "sample_id": sample["id"], "bin": bin_code})
        return bin_code

    def _allocate_bin(self) -> str:
        """分配全局唯一货位 冷库-A-NN（签收已持单锁，此处再持全局锁防跨单撞位）。"""
        lock = store.lock_for("tray_handover:bin_alloc")
        with lock:
            used = set()
            for row in store.rows("sample_registry"):
                m = re.fullmatch(r"冷库-A-(\d+)", str(row.get("存放位置") or ""))
                if m:
                    used.add(int(m.group(1)))
            nxt = max(used, default=0) + 1
            return f"冷库-A-{nxt:02d}"

    def _return_to_trawl(self, entry: dict[str, Any], tray: dict[str, Any], reason: str) -> None:
        """拒收/缺标签的盘退回原拖网记录，计入待处理盘数供分拣员处理。"""
        tray["state"] = TRAY_REJECTED
        tray["reject_reason"] = reason
        trawl = store.find("bio_trawl", int(entry.get("trawl_id") or 0))
        if trawl is None:
            return
        trawl["待处理盘数"] = int(trawl.get("待处理盘数") or 0) + 1
        returned = trawl.setdefault("退回托盘", [])
        if tray["tray_no"] not in returned:
            returned.append(tray["tray_no"])
        trawl["pending"] = True

    def _refresh(self, entry: dict[str, Any]) -> None:
        trays = self._trays_of(entry)
        total = len(trays)
        signed = sum(1 for t in trays if t.get("state") == TRAY_SIGNED)
        rejected = sum(1 for t in trays if t.get("state") == TRAY_REJECTED)
        entry["验收进度"] = f"{signed}/{total}"
        resolved = signed + rejected
        if resolved == 0:
            entry["status"] = "待验收"
        elif resolved < total:
            entry["status"] = "验收中"
        elif rejected:
            entry["status"] = "部分退回"
        else:
            entry["status"] = "已完成"
        entry["pending"] = entry["status"] in ("待验收", "验收中")
        entry["abnormal"] = rejected > 0

    def _progress_text(self, entry: dict[str, Any]) -> str:
        trays = self._trays_of(entry)
        signed = sum(1 for t in trays if t.get("state") == TRAY_SIGNED)
        rejected = sum(1 for t in trays if t.get("state") == TRAY_REJECTED)
        return f"合格{signed}盘，退回{rejected}盘，待签收{len(trays) - signed - rejected}盘"

    # ------------------------------------------------------------------
    # 内部：解析与查找
    # ------------------------------------------------------------------
    def _trays_of(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        trays = entry.get("trays")
        if isinstance(trays, list):
            return trays
        # 兼容只登记了清单字符串的记录（如早期数据）
        parsed, _ = self._parse_tray_list(str(entry.get("托盘清单") or ""))
        entry["trays"] = parsed
        return parsed

    @staticmethod
    def _find_tray(entry: dict[str, Any], tray_no: str) -> dict[str, Any] | None:
        for tray in entry.get("trays") or []:
            if str(tray.get("tray_no")) == str(tray_no):
                return tray
        return None

    @staticmethod
    def _find_trawl(ref: str) -> dict[str, Any] | None:
        for row in store.rows("bio_trawl"):
            if str(row.get("id")) == ref:
                return row
        return None

    @staticmethod
    def _parse_tray_list(text: str) -> tuple[list[dict[str, Any]], str | None]:
        """解析托盘清单：「1:深海鱼类,2:甲壳类,3:」→ 逐盘明细；空标签允许（验收时拒收）。"""
        trays: list[dict[str, Any]] = []
        seen: set[str] = set()
        for chunk in re.split(r"[,，、;；\s]+", text.strip()):
            if not chunk:
                continue
            if ":" in chunk or "：" in chunk:
                parts = re.split(r"[:：]", chunk, maxsplit=1)
                no, label = parts[0], parts[1]
            else:
                no, label = chunk, ""
            no = no.strip()
            if not no:
                return [], "托盘清单中存在空盘号"
            if no in seen:
                return [], f"托盘{no}在清单中重复，同一网次内盘号须唯一"
            seen.add(no)
            trays.append({
                "tray_no": no,
                "label": label.strip(),
                "state": TRAY_PENDING,
                "sample_id": None,
                "bin": None,
                "reject_reason": "",
            })
        if not trays:
            return [], "托盘清单为空，至少交接一盘"
        return trays, None

    @staticmethod
    def _parse_remark_trays(remark: str) -> list[str]:
        m = re.search(r"盘号[:：]\s*([0-9A-Za-z,，、]+)", remark or "")
        if not m:
            return []
        return [x for x in re.split(r"[,，、]", m.group(1)) if x]

    @staticmethod
    def _parse_remark_relabel(remark: str) -> tuple[str, str]:
        tray_no, label = "", ""
        m = re.search(r"盘号[:：]\s*([^;；\s]+)", remark or "")
        if m:
            tray_no = m.group(1).strip()
        m = re.search(r"标签[:：]\s*([^;；]+)", remark or "")
        if m:
            label = m.group(1).strip()
        return tray_no, label
