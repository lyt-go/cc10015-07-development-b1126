"""托盘交接专用接口：逐盘签收、拒收退回、改签与交接结果查询。

通用资源路由的 actions 接口不带业务参数，托盘级操作需要盘号、标签等
结构化入参，因此单列一组路由；路径与通用 /api/{module}/{entry_id}/actions
不冲突。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from app.schemas import TrayRejectPayload, TrayRelabelPayload, TraySignPayload
from app.services import service_for
from app.services.tray_handover import TrayHandoverService

router = APIRouter(prefix="/api/tray_handover", tags=["托盘交接"])


def _service() -> TrayHandoverService:
    service = service_for("tray_handover")
    assert isinstance(service, TrayHandoverService)
    return service


@router.post("/{entry_id}/sign")
def sign_trays(entry_id: int, payload: TraySignPayload) -> dict[str, Any]:
    """库管逐盘验收：合格盘入库分配货位，缺标签盘退回原拖网；可重复提交续办。"""
    entry, message = _service().sign_trays(
        entry_id, tray_nos=payload.tray_nos, keeper=payload.keeper)
    return {"ok": entry is not None, "message": message, "entry": entry}


@router.post("/{entry_id}/reject")
def reject_trays(entry_id: int, payload: TrayRejectPayload) -> dict[str, Any]:
    """拒收：未签收盘退回原拖网记录，计入拖网待处理盘数。"""
    entry, message = _service().reject_trays(
        entry_id, tray_nos=payload.tray_nos, reason=payload.reason)
    return {"ok": entry is not None, "message": message, "entry": entry}


@router.post("/{entry_id}/relabel")
def relabel_tray(entry_id: int, payload: TrayRelabelPayload) -> dict[str, Any]:
    """改签：结果写明该盘是否已进库、由库管接手还是分拣台继续。"""
    entry, message = _service().relabel_tray(
        entry_id, payload.tray_no, payload.label, actor=payload.actor)
    result = _service().handover_result(entry_id)
    tray_result = None
    if result:
        tray_result = next(
            (t for t in result["trays"] if str(t["tray_no"]) == str(payload.tray_no)), None)
    return {
        "ok": entry is not None,
        "message": message,
        "tray": tray_result,
        "entry": entry,
    }


@router.get("/{entry_id}/result")
def handover_result(entry_id: int) -> dict[str, Any]:
    """逐盘交接结果：是否进库、货位、签收凭据。"""
    result = _service().handover_result(entry_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"托盘交接单 {entry_id} 不存在或已归档")
    return result


@router.get("/trawl/{trawl_id}/pending")
def pending_trays(trawl_id: int) -> dict[str, Any]:
    """返查拖网待处理盘数：拒收/缺标签退回、待分拣员处理的托盘。"""
    result = _service().pending_trays_of_trawl(trawl_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"拖网记录 {trawl_id} 不存在或已归档")
    return result
