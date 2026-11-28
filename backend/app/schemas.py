"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None


class ActionPayload(BaseModel):
    action: str
    remark: str | None = None


class TraySignPayload(BaseModel):
    """库管签收：可指定盘号子集；缺省为整单未签收盘。"""

    keeper: str = ""
    tray_nos: list[str] | None = None


class TrayRejectPayload(BaseModel):
    tray_nos: list[str] | None = None
    reason: str = "库管拒收"


class TrayRelabelPayload(BaseModel):
    """改签：actor=sorter 分拣台 / keeper 库管。"""

    tray_no: str
    label: str
    actor: str = "sorter"
