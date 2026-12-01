"""保价票盘点核账引擎单元测试（纯标准库）。

覆盖待核三因（缺页 / 接收验件不符 / 依赖成环）、无有效保约、重传不增记、
窗口业务 misc 的前缀闭包、晚到追加不改变同一组点名点结存，以及最小闭包边界。
运行：python3 tests/test_insured_audit.py
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "src", "insured"))

from journal import (  # noqa: E402
    ISSUE, RECEIVE, FORWARD, MISC,
    LedgerBook, LedgerEvent, FrameEvidence,
    PEND_MISSING_PAGE, PEND_RECEIPT_MISMATCH, PEND_CYCLE,
)
from audit import audit_inventory  # noqa: E402
from underwriter import Policy, underwrite  # noqa: E402
from simulator import make_parcel, deliver_frames  # noqa: E402


def _ev(station, seq, kind, **kw):
    return LedgerEvent(station=station, seq=seq, kind=kind, **kw)


def test_prefix_closure_includes_misc() -> None:
    books = {"X": LedgerBook("X"), "Y": LedgerBook("Y")}
    books["X"].append(_ev("X", 1, MISC, note="窗口递目录"))
    iss = _ev("X", 2, ISSUE, ticket="w", other_station="Y", value=2,
              summary="s", manifest_sha256="h")
    books["X"].append(iss)
    books["Y"].append(_ev("Y", 1, RECEIVE, ticket="w", other_station="X",
                          value=2, src_event="X#2"))
    evid = FrameEvidence("Y#1", "w", "X->Y", True, True, 2)
    inv = audit_inventory("t", books, {"Y#1": evid}, ["Y#1"])
    assert inv.included_points == ["X#1", "X#2", "Y#1"], "misc 必须随前缀带入"
    assert inv.clean and not inv.in_transit
    print("前缀闭包含窗口业务 misc 测试通过")


def test_missing_page_pending() -> None:
    books = {"X": LedgerBook("X")}
    books["X"].append(_ev("X", 1, ISSUE, ticket="w", other_station="Y",
                          value=1, summary="s", manifest_sha256="h"))
    # 点名 X#3，但 X 只有 1 页
    inv = audit_inventory("t", books, {}, ["X#3"])
    assert any(p.kind == PEND_MISSING_PAGE for p in inv.pending)
    # 缺证不得当零在途：柜上不得签
    dec = underwrite("t", inv, {"X->Y": Policy("X->Y", 99)})
    assert not dec.signed
    print("必要前序缺页 -> 待核且柜上不签 测试通过")


def test_receipt_mismatch_pending() -> None:
    books = {"X": LedgerBook("X"), "Y": LedgerBook("Y")}
    books["X"].append(_ev("X", 1, ISSUE, ticket="w", other_station="Y",
                          value=1, summary="s", manifest_sha256="h"))
    books["Y"].append(_ev("Y", 1, RECEIVE, ticket="w", other_station="X",
                          value=1, src_event="X#1"))
    # 凭据清单不过：视为未收齐，不能入账
    bad = FrameEvidence("Y#1", "w", "X->Y", True, False, 2)
    inv = audit_inventory("t", books, {"Y#1": bad}, ["Y#1"])
    assert any(p.kind == PEND_RECEIPT_MISMATCH for p in inv.pending)
    # 票号对不上
    bad2 = FrameEvidence("Y#1", "OTHER", "X->Y", True, True, 2)
    inv2 = audit_inventory("t", books, {"Y#1": bad2}, ["Y#1"])
    assert any(p.kind == PEND_RECEIPT_MISMATCH for p in inv2.pending)
    print("接收验件与出票不符 -> 待核 测试通过")


def test_dependency_cycle_pending() -> None:
    books = {"A": LedgerBook("A"), "B": LedgerBook("B")}
    # 真环：A#1 出票(forward)引用 B#1 入账；B#1 入账又引用 A#1，互相牵引
    books["A"].append(_ev("A", 1, FORWARD, ticket="c", other_station="B",
                          value=1, summary="s", manifest_sha256="h",
                          based_on_receipt="B#1"))
    books["B"].append(_ev("B", 1, RECEIVE, ticket="c", other_station="A",
                          value=1, src_event="A#1"))
    evid = {"B#1": FrameEvidence("B#1", "c", "A->B", True, True, 1)}
    inv = audit_inventory("t", books, evid, ["B#1"])
    assert any(p.kind == PEND_CYCLE for p in inv.pending), "成环必须签待核"
    print("依赖成环 -> 待核 测试通过")


def test_missing_contract_blocks_infinite_limit() -> None:
    books = {"X": LedgerBook("X"), "Y": LedgerBook("Y")}
    books["X"].append(_ev("X", 1, ISSUE, ticket="w", other_station="Y",
                          value=5, summary="s", manifest_sha256="h"))
    # 只点出票，不点任何收票 -> w 在途；不给该路线保约
    inv = audit_inventory("t", books, {}, ["X#1"])
    assert len(inv.in_transit) == 1 and inv.in_transit[0].value == 5
    dec = underwrite("t", inv, {})  # 无保约
    assert not dec.signed and "待核保约" in (dec.reason or "")
    # 失效保约同样不能当无限额
    dec2 = underwrite("t", inv, {"X->Y": Policy("X->Y", 99, valid=False)})
    assert not dec2.signed
    print("正数在途无有效保约 -> 待核保约、不按无限额 测试通过")


def test_retransmission_single_booking() -> None:
    # 重传同件：缓冲区只补片，receive 仍只一笔
    parcel = make_parcel("w", 3, "重传件")
    evid = deliver_frames("Y#1", parcel, "X->Y", chunk=12, loss_seqs=[0, 1])
    assert evid.valid and evid.retransmissions == 2
    books = {"X": LedgerBook("X"), "Y": LedgerBook("Y")}
    books["X"].append(_ev("X", 1, ISSUE, ticket="w", other_station="Y",
                          value=3, summary="重传件",
                          manifest_sha256=parcel["manifest_sha256"]))
    books["Y"].append(_ev("Y", 1, RECEIVE, ticket="w", other_station="X",
                          value=3, src_event="X#1"))
    inv = audit_inventory("t", books, {"Y#1": evid}, ["Y#1"])
    assert inv.clean
    assert len([r for r in inv.verified_receipts if r["ticket"] == "w"]) == 1
    print("重传同件不增记入账 测试通过")


def test_late_append_not_today_balance() -> None:
    books = {"X": LedgerBook("X"), "Y": LedgerBook("Y")}
    books["X"].append(_ev("X", 1, ISSUE, ticket="w", other_station="Y",
                          value=2, summary="s", manifest_sha256="h"))
    books["Y"].append(_ev("Y", 1, RECEIVE, ticket="w", other_station="X",
                          value=2, src_event="X#1"))
    evid = {"Y#1": FrameEvidence("Y#1", "w", "X->Y", True, True, 1)}
    inv1 = audit_inventory("t", books, evid, ["Y#1"])
    # 分站晚到追加一笔新出票（更大序号），同一点名点不应自动变成今天结存
    books["X"].append(_ev("X", 2, ISSUE, ticket="late", other_station="Y",
                          value=9, summary="晚", manifest_sha256="h2"))
    inv2 = audit_inventory("t", books, evid, ["Y#1"])
    assert inv1.included_points == inv2.included_points
    assert inv1.in_transit == inv2.in_transit
    assert "X#2" not in inv2.included_points
    print("晚到追加不改变同一组点名点结存 测试通过")


def test_minimal_closure_excludes_unforced() -> None:
    books = {"X": LedgerBook("X"), "Y": LedgerBook("Y")}
    books["X"].append(_ev("X", 1, ISSUE, ticket="a", other_station="Y",
                          value=1, summary="s", manifest_sha256="h"))
    books["X"].append(_ev("X", 2, ISSUE, ticket="b", other_station="Y",
                          value=1, summary="s", manifest_sha256="h2"))
    # 只点 X#1：X#2 是后来动作且未被引用，不得入盘
    inv = audit_inventory("t", books, {}, ["X#1"])
    assert inv.included_points == ["X#1"]
    assert [t.ticket for t in inv.in_transit] == ["a"]
    print("未被条件迫使的后来动作不入本期 测试通过")


def test_forward_must_reference_local_receipt() -> None:
    books = {"A": LedgerBook("A"), "B": LedgerBook("B"), "C": LedgerBook("C")}
    books["A"].append(_ev("A", 1, ISSUE, ticket="r", other_station="B",
                          value=5, summary="s", manifest_sha256="h"))
    books["B"].append(_ev("B", 1, RECEIVE, ticket="r", other_station="A",
                          value=5, src_event="A#1"))
    # B#2 转寄引用了不存在的本站入账 B#9
    books["B"].append(_ev("B", 2, FORWARD, ticket="r", other_station="C",
                          value=5, summary="s", manifest_sha256="h",
                          based_on_receipt="B#9"))
    evid = {"B#1": FrameEvidence("B#1", "r", "A->B", True, True, 1)}
    inv = audit_inventory("t", books, evid, ["B#2"])
    assert any(p.kind == PEND_RECEIPT_MISMATCH for p in inv.pending)
    print("转寄未引用本站有效入账 -> 待核 测试通过")


if __name__ == "__main__":
    test_prefix_closure_includes_misc()
    test_missing_page_pending()
    test_receipt_mismatch_pending()
    test_dependency_cycle_pending()
    test_missing_contract_blocks_infinite_limit()
    test_retransmission_single_booking()
    test_late_append_not_today_balance()
    test_minimal_closure_excludes_unforced()
    test_forward_must_reference_local_receipt()
    print("全部保价票盘点单测通过")
