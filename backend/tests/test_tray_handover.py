# -*- coding: utf-8 -*-
"""托盘交接单测试：批量交接、逐盘验收、改签并发、缺标签退回与货位唯一。

场景对应需求：分两次拖网提交各含 1 号托盘的清单，在第一网的第 2 盘
换签期间重送签收，并给第 3 盘留空标签；查看登记中的实际货位，返查
拖网待处理盘数。
"""
from __future__ import annotations

import threading

import pytest

from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    """每个测试前重置store到初始种子状态。"""
    store.reset()


def _svc():
    from app.services.tray_handover import TrayHandoverService
    return TrayHandoverService()


def _create(svc, no: str, trawl: int, tray_list: str):
    values = {
        "交接单号": no,
        "来源拖网": str(trawl),
        "托盘清单": tray_list,
        "分拣员": "分拣员甲",
        "库管": "库管员A",
        "提交时间": "2026-11-28",
        "备注说明": "",
    }
    entry, missing = svc.create_entry(values)
    assert entry is not None, f"交接单登记失败: {missing}"
    return entry


def _registry(sample_no: str) -> list:
    return store.find_by("sample_registry", "样品编号", sample_no)


# ============================================================
# 测试1：分拣员从一份拖网记录批量交接实际托盘
# ============================================================
def test_create_handover_from_trawl():
    svc = _svc()

    entry = _create(svc, "HO-1001", 1, "1:深海鱼类,2:甲壳类,3:")
    assert entry["status"] == "待验收"
    assert entry["验收进度"] == "0/3"
    assert entry["trawl_id"] == 1
    trays = entry["trays"]
    assert [t["tray_no"] for t in trays] == ["1", "2", "3"]
    assert trays[2]["label"] == "", "第3盘允许留空标签登记，验收时再拦截"
    assert all(t["state"] == "待签收" for t in trays)

    # 来源拖网必须真实存在
    bad, missing = svc.create_entry({
        "交接单号": "HO-BAD", "来源拖网": "99", "托盘清单": "1:x",
        "分拣员": "a", "库管": "b",
    })
    assert bad is None and any("不存在" in m for m in missing)

    # 同一网次内盘号不得重复
    dup, missing = svc.create_entry({
        "交接单号": "HO-DUP", "来源拖网": "1", "托盘清单": "1:a,1:b",
        "分拣员": "a", "库管": "b",
    })
    assert dup is None and any("重复" in m for m in missing)


# ============================================================
# 测试2：两次拖网都叫 1 号托盘，签收各归原网次
# ============================================================
def test_same_tray_no_in_two_trawls_signed_to_own_trawl():
    svc = _svc()
    # 两次拖网各自提交 9 号托盘（避开种子数据中已入库的网次2-1号盘）
    order1 = _create(svc, "HO-1001", 1, "9:深海鱼类")
    order2 = _create(svc, "HO-1002", 2, "9:浅海鱼类")

    entry, msg = svc.sign_trays(order1["id"])
    assert entry is not None, msg
    entry, msg = svc.sign_trays(order2["id"])
    assert entry is not None, msg

    rows1 = _registry("TRAY-0001-9")
    rows2 = _registry("TRAY-0002-9")
    assert len(rows1) == 1 and len(rows2) == 1, "两网各应有一条 9 号盘入库记录"
    r1, r2 = rows1[0], rows2[0]
    # 各归原网次：网次、站位、标签、交接单各自独立
    assert r1["trawl_id"] == 1 and r2["trawl_id"] == 2
    assert r1["handover_id"] == order1["id"] and r2["handover_id"] == order2["id"]
    assert r1["托盘标签"] == "深海鱼类" and r2["托盘标签"] == "浅海鱼类"
    assert r1["采集站位"] != r2["采集站位"]
    # 均有实际货位且互不相同的
    assert r1["存放位置"].startswith("冷库-A-") and r2["存放位置"].startswith("冷库-A-")
    assert r1["存放位置"] != r2["存放位置"]
    assert r1["status"] == "已入库" and r2["status"] == "已入库"


# ============================================================
# 测试3：整单提交中断后可从未签收盘接着办理
# ============================================================
def test_sign_resumes_from_unsigned_trays_after_interruption():
    svc = _svc()
    order = _create(svc, "HO-1001", 1, "1:深海鱼类,2:甲壳类")

    # 模拟中断：只签收了第 1 盘
    entry, msg = svc.sign_trays(order["id"], tray_nos=["1"])
    assert entry["status"] == "验收中"
    assert entry["验收进度"] == "1/2"
    first = _registry("TRAY-0001-1")
    assert len(first) == 1
    first_id, first_bin = first[0]["id"], first[0]["存放位置"]

    # 重送签收：已签收盘保留原入库记录，未签收盘接着办理
    entry, msg = svc.sign_trays(order["id"])
    assert "保留原入库记录" in msg, f"应提示保留原入库记录: {msg}"
    assert entry["status"] == "已完成"
    assert entry["验收进度"] == "2/2"

    again = _registry("TRAY-0001-1")
    assert len(again) == 1, "重复签收不得重复建入库记录"
    assert again[0]["id"] == first_id, "已签收盘应保留原入库记录"
    assert again[0]["存放位置"] == first_bin, "货位不得因重送签收而改变"
    assert len(_registry("TRAY-0001-2")) == 1, "中断时未签收的第 2 盘应补办入库"


# ============================================================
# 测试4：改签时盘未进库 —— 分拣台还能继续
# ============================================================
def test_relabel_before_signing_sorter_proceeds():
    svc = _svc()
    order = _create(svc, "HO-1001", 1, "1:深海鱼类")

    entry, msg = svc.relabel_tray(order["id"], "1", "深海鱼类（复测）", actor="sorter")
    assert entry is not None, msg
    assert "尚未进库" in msg and "分拣台" in msg, f"交接结果应写明未进库、分拣台可改: {msg}"

    entry, msg = svc.sign_trays(order["id"])
    rows = _registry("TRAY-0001-1")
    assert len(rows) == 1
    assert rows[0]["托盘标签"] == "深海鱼类（复测）", "改签后签收应使用新标签"


# ============================================================
# 测试5：改签时盘已进库 —— 须库管接手，货位不变
# ============================================================
def test_relabel_after_checkin_requires_keeper():
    svc = _svc()
    order = _create(svc, "HO-1001", 1, "1:深海鱼类")
    svc.sign_trays(order["id"])
    bin_before = _registry("TRAY-0001-1")[0]["存放位置"]

    # 分拣台直接改 → 拒绝，并写明该盘已进库、须库管接手
    entry, msg = svc.relabel_tray(order["id"], "1", "深海鱼类B", actor="sorter")
    assert entry is None, "已进库的盘分拣台不可直接改签"
    assert "已进库" in msg and "库管接手" in msg, f"交接结果应写明已进库、库管接手: {msg}"
    assert bin_before in msg, "结果应带出该盘货位"

    # 库管接手改签 → 登记标签同步、货位不变
    entry, msg = svc.relabel_tray(order["id"], "1", "深海鱼类B", actor="keeper")
    assert entry is not None, msg
    assert "库管接手" in msg and "货位不变" in msg
    rows = _registry("TRAY-0001-1")
    assert len(rows) == 1, "改签不得新建入库记录"
    assert rows[0]["托盘标签"] == "深海鱼类B"
    assert rows[0]["存放位置"] == bin_before, "同一盘实物任一时刻只对应一个有效货位"


# ============================================================
# 测试6：第 2 盘换签期间重送签收（并发）—— 结果确定且幂等
# ============================================================
def test_relabel_races_with_resign():
    from app.services.tray_handover import TrayHandoverService

    for _ in range(10):  # 多跑几轮，覆盖两种交错时序
        store.reset()
        svc = TrayHandoverService()
        order = _create(svc, "HO-1001", 1, "1:深海鱼类,2:甲壳类")
        # 先签收第 1 盘，整单处于办理中
        svc.sign_trays(order["id"], tray_nos=["1"])

        barrier = threading.Barrier(2)
        outcome: dict[str, object] = {}

        def do_relabel():
            barrier.wait()
            outcome["relabel"] = svc.relabel_tray(order["id"], "2", "深海甲壳", actor="keeper")

        def do_resign():
            barrier.wait()
            outcome["resign"] = svc.sign_trays(order["id"])

        t1 = threading.Thread(target=do_relabel)
        t2 = threading.Thread(target=do_resign)
        t1.start(); t2.start(); t1.join(); t2.join()

        relabel_entry, relabel_msg = outcome["relabel"]
        assert relabel_entry is not None, f"库管改签任何时序下都应成功: {relabel_msg}"

        rows = _registry("TRAY-0001-2")
        assert len(rows) == 1, "并发下同一盘只能有一条入库记录"
        assert rows[0]["托盘标签"] == "深海甲壳", "无论谁先谁后，登记标签最终应为新标签"
        assert rows[0]["存放位置"].startswith("冷库-A-")

        # 重送签收幂等：第 1 盘仍只有一条入库记录
        assert len(_registry("TRAY-0001-1")) == 1

        # 交接结果：第 2 盘已进库，由库管接手
        result = svc.handover_result(order["id"])
        tray2 = next(t for t in result["trays"] if t["tray_no"] == "2")
        assert tray2["in_storage"] is True
        assert tray2["handler"] == "库管"
        assert tray2["bin"] == rows[0]["存放位置"]


# ============================================================
# 测试7：缺标签的托盘不得混入已入库样品，退回原拖网
# ============================================================
def test_missing_label_tray_rejected_back_to_trawl():
    svc = _svc()
    order = _create(svc, "HO-1001", 1, "1:深海鱼类,2:甲壳类,3:")

    entry, msg = svc.sign_trays(order["id"])
    assert "缺标签" in msg and "退回" in msg

    # 缺标签的第 3 盘不在已入库样品中
    assert _registry("TRAY-0001-3") == [], "缺标签托盘不得混入已入库样品"
    checked_in = [r for r in store.rows("sample_registry") if r.get("handover_id") == order["id"]]
    assert {r["tray_no"] for r in checked_in} == {"1", "2"}
    assert all(r["存放位置"].startswith("冷库-A-") for r in checked_in), "有签收凭据的盘应能追到货位"

    # 退回原拖网记录供分拣员处理
    pending = svc.pending_trays_of_trawl(1)
    assert pending["待处理盘数"] == 1
    assert pending["退回托盘"] == ["3"]
    trawl = store.find("bio_trawl", 1)
    assert trawl["pending"] is True

    # 单据状态：部分退回
    assert entry["status"] == "部分退回"
    assert entry["abnormal"] is True
    assert entry["验收进度"] == "2/3"


# ============================================================
# 测试8：同一盘实物在任一时点只对应一个有效存放位置
# ============================================================
def test_one_tray_one_bin_at_any_time():
    svc = _svc()
    # 同一网次的同一盘被误塞进两张交接单
    order1 = _create(svc, "HO-1001", 1, "1:深海鱼类")
    order2 = _create(svc, "HO-1002", 1, "1:深海鱼类")

    svc.sign_trays(order1["id"])
    svc.sign_trays(order2["id"])

    rows = _registry("TRAY-0001-1")
    assert len(rows) == 1, "同一盘实物只能有一条有效入库记录"
    bin_code = rows[0]["存放位置"]
    # 两张单上的同一盘都指向这唯一货位
    for order_id in (order1["id"], order2["id"]):
        result = svc.handover_result(order_id)
        tray = result["trays"][0]
        assert tray["bin"] == bin_code
        assert tray["sample_id"] == rows[0]["id"]

    # 全库货位无重复占用
    bins = [r["存放位置"] for r in store.rows("sample_registry")
            if str(r.get("存放位置", "")).startswith("冷库-A-")]
    assert len(bins) == len(set(bins)), "一个货位不应同时放两盘"


# ============================================================
# 测试9：需求原文场景串联
#   分两次拖网提交各含 1 号托盘的清单；第一网第 2 盘换签期间重送签收；
#   第 3 盘留空标签；查看登记中的实际货位；返查拖网待处理盘数。
# ============================================================
def test_full_handover_scenario():
    svc = _svc()

    # 分两次拖网提交，各含 1 号托盘；第一网第 3 盘留空标签
    order1 = _create(svc, "HO-2001", 1, "1:深海鱼类,2:甲壳类,3:")
    order2 = _create(svc, "HO-2002", 2, "1:浅海鱼类,2:头足类")

    # 第一网先签收第 1 盘后中断；第 2 盘换签期间重送签收
    svc.sign_trays(order1["id"], tray_nos=["1"])
    entry, msg = svc.relabel_tray(order1["id"], "2", "深海甲壳类", actor="sorter")
    assert entry is not None and "尚未进库" in msg, f"第 2 盘未进库，分拣台应能继续: {msg}"
    entry1, msg1 = svc.sign_trays(order1["id"])  # 重送签收，接着办理
    assert "保留原入库记录" in msg1
    assert "缺标签" in msg1

    # 第二网整单签收
    entry2, msg2 = svc.sign_trays(order2["id"])
    assert entry2["status"] == "已完成"

    # 查看登记中的实际货位
    bins = {}
    for sample_no in ("TRAY-0001-1", "TRAY-0001-2", "TRAY-0002-1", "TRAY-0002-2"):
        rows = _registry(sample_no)
        assert len(rows) == 1, f"{sample_no} 应有唯一入库记录"
        assert rows[0]["status"] == "已入库"
        bins[sample_no] = rows[0]["存放位置"]
    assert len(set(bins.values())) == 4, "四盘实物应各占一个货位"
    assert bins["TRAY-0001-1"] != bins["TRAY-0002-1"], "两网的 1 号盘各归各的货位"
    assert _registry("TRAY-0001-3") == [], "留空标签的第 3 盘不得入库"

    # 第 2 盘用的是改签后的新标签
    assert _registry("TRAY-0001-2")[0]["托盘标签"] == "深海甲壳类"

    # 返查拖网待处理盘数
    pending1 = svc.pending_trays_of_trawl(1)
    assert pending1["待处理盘数"] == 1 and pending1["退回托盘"] == ["3"]
    pending2 = svc.pending_trays_of_trawl(2)
    assert pending2["待处理盘数"] == 0 and pending2["退回托盘"] == []

    # 交接单状态收尾
    assert entry1["status"] == "部分退回"
    assert entry1["验收进度"] == "2/3"


# ============================================================
# 测试10：通用动作接口与备注参数解析
# ============================================================
def test_run_action_dispatch_and_remark_parsing():
    svc = _svc()
    order = _create(svc, "HO-1001", 1, "1:深海鱼类,2:甲壳类")

    # 更正标签经备注传参
    entry, msg = svc.run_action(order["id"], "更正标签", remark="盘号:2;标签:深海甲壳")
    assert entry is not None and "尚未进库" in msg

    # 缺参数时给出指引
    entry, msg = svc.run_action(order["id"], "更正标签")
    assert entry is None and "盘号" in msg and "标签" in msg

    # 整单签收走通用动作接口
    entry, msg = svc.run_action(order["id"], "整单签收")
    assert entry is not None and entry["status"] == "已完成"

    # 未知动作
    entry, msg = svc.run_action(order["id"], "随便签收")
    assert entry is None and "不属于" in msg

    # 退回托盘：已签收的不可退，待签收的可退
    order2 = _create(svc, "HO-1002", 2, "1:浅海鱼类,2:头足类")
    svc.run_action(order2["id"], "整单签收", )
    entry, msg = svc.run_action(order2["id"], "退回托盘")
    assert entry is None and "不可退回" in msg


# ============================================================
# 测试11：专用路由接口（直接调用路由函数）
# ============================================================
def test_tray_handover_router_endpoints():
    from app.routers.tray_handover import (
        handover_result, pending_trays, relabel_tray, reject_trays, sign_trays,
    )
    from app.schemas import TrayRejectPayload, TrayRelabelPayload, TraySignPayload

    svc = _svc()
    order = _create(svc, "HO-1001", 1, "1:深海鱼类,2:甲壳类,3:")

    # 签收
    resp = sign_trays(order["id"], TraySignPayload(keeper="库管员A"))
    assert resp["ok"] is True
    assert "缺标签" in resp["message"]

    # 交接结果：逐盘写明是否进库、货位、谁接手
    result = handover_result(order["id"])
    by_no = {t["tray_no"]: t for t in result["trays"]}
    assert by_no["1"]["in_storage"] is True and by_no["1"]["handler"] == "库管"
    assert by_no["1"]["bin"].startswith("冷库-A-")
    assert by_no["3"]["in_storage"] is False and by_no["3"]["reject_reason"] == "缺标签"

    # 改签：已进库的盘分拣台被拒、库管可改
    resp = relabel_tray(order["id"], TrayRelabelPayload(tray_no="1", label="深海鱼类B", actor="sorter"))
    assert resp["ok"] is False and "库管接手" in resp["message"]
    resp = relabel_tray(order["id"], TrayRelabelPayload(tray_no="1", label="深海鱼类B", actor="keeper"))
    assert resp["ok"] is True and resp["tray"]["label"] == "深海鱼类B"

    # 拒收接口：没有待签收盘时明确提示
    resp = reject_trays(order["id"], TrayRejectPayload())
    assert resp["ok"] is False

    # 返查拖网待处理盘数
    pending = pending_trays(1)
    assert pending["待处理盘数"] == 1 and pending["退回托盘"] == ["3"]

    # 不存在的单据 → 404
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        handover_result(999)
    with pytest.raises(HTTPException):
        pending_trays(999)
