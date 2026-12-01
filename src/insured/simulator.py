"""传输仿真器：把保价票的整件分片交付变成可验帧凭据（纯标准库）。

复用光路教具 framing.py 的 CRC32 分帧、ReassemblyBuffer 重组与 SHA256 清单：
  - 每张票整件先出清单（SHA256），再切成若干片；
  - 可配置丢片重传、乱序到达；重传同片只补缓冲区，不新增入账；
  - 仅当末帧到齐、CRC 全过、分片连续可重组，且重组体 SHA256 与清单字节对上，
    才产出 valid 的 FrameEvidence，作为 receive 事件唯一入账依据。

仿真器同时按“实际收齐顺序”生成各站账簿，因此分片重传导致的先后倒置会真实
反映为收件站的本地连续序号顺序（本站序号不含通用钟，只看入账先后）。
"""
from __future__ import annotations

import hashlib
import os
import sys
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from framing import ReassemblyBuffer, crc32_hex, fragment  # noqa: E402

from journal import (  # noqa: E402
    ISSUE,
    RECEIVE,
    FORWARD,
    MISC,
    LedgerBook,
    LedgerEvent,
    FrameEvidence,
    key,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_parcel(ticket: str, value: int, summary: str) -> Dict[str, Any]:
    """构造一张票的整件字节与清单。"""
    blob = (
        f"保价票 {ticket}｜票值 {value}｜整件摘要：{summary}\n"
        "封装：馆际保价 FT-v3；本件用于离线盘点的分片重组与清单核验。"
    ).encode("utf-8")
    return {"ticket": ticket, "value": value, "summary": summary,
            "blob": blob, "manifest_sha256": _sha256(blob)}


def deliver_frames(
    point: str,
    parcel: Dict[str, Any],
    route: str,
    chunk: int = 48,
    loss_seqs: Optional[List[int]] = None,
    arrival_order: Optional[List[int]] = None,
) -> FrameEvidence:
    """模拟一次整件交付，返回帧凭据（含重传与乱序）。"""
    loss_seqs = set(loss_seqs or [])
    frames = fragment(parcel["ticket"], parcel["blob"], chunk,
                      route.split("->")[0], route.split("->")[1])
    n = len(frames)
    if arrival_order is None:
        order = list(range(n))
    else:
        # 允许只给前缀排列（如 [1,0] 表前两片倒置），其余分片按原序补齐
        head = list(arrival_order)
        order = head + [i for i in range(n) if i not in head]
    assert sorted(order) == list(range(n)), "到达排列必须覆盖全部分片"

    buf = ReassemblyBuffer(parcel["ticket"])
    crc_failures = 0
    retransmissions = 0
    delivered: set = set()

    def feed(seq: int) -> None:
        fr = frames[seq]
        fr.crc = crc32_hex(fr.payload)
        before = len(buf.chunks)
        buf.push(fr)
        if len(buf.chunks) > before:
            delivered.add(seq)

    for seq in order:
        if seq in loss_seqs:
            # 首传丢失：CRC 失败占位，随后重传同一片（不新增入账）
            crc_failures += 1
            retransmissions += 1
            feed(seq)  # 重传补齐
        else:
            feed(seq)

    blob = buf.reassemble()
    reassembled = blob is not None
    manifest_ok = reassembled and _sha256(blob) == parcel["manifest_sha256"]
    return FrameEvidence(
        point=point, ticket=parcel["ticket"], route=route,
        reassembled=reassembled, manifest_verified=manifest_ok,
        fragment_count=n, crc_failures=crc_failures,
        retransmissions=retransmissions,
    )


def _route(src: str, dst: str) -> str:
    return f"{src}->{dst}"


def simulate(case: Dict[str, Any]) -> Dict[str, Any]:
    """按 case 配置生成各站连续账簿、票号映射与帧凭据。

    case 结构：
      stations: [站名...]
      parcels: [ {ticket,value,summary, hops:[{src,dst,arrival_order,loss_seqs}...]} ]
      misc:   [ {station, note} ]  # 原有窗口/验件业务，按生成顺序占本地序号
      late:   [ {station, kind, ...} ]  # 分站晚到追加（不进本期闭账）
    收齐顺序：同一接收站的 receive 按 parcels 列表在该站的处理次序生成；
    通过调整 parcels 顺序即可表达“p 先到齐 / q 先到齐”。
    """
    stations = case["stations"]
    books: Dict[str, LedgerBook] = {s: LedgerBook(s) for s in stations}
    counters = {s: 0 for s in stations}
    evidence: Dict[str, FrameEvidence] = {}
    # 票号 -> 该票最近一次交接事件 key（供下一跳 receive 引用）
    last_handoff: Dict[str, str] = {}
    # (票号, 站) -> 该站持有此票时的入账事件 key（转寄必须引用本站自己这笔）
    receipt_at: Dict[tuple, str] = {}
    parcel_by_ticket: Dict[str, Dict[str, Any]] = {}
    misc_queue = {s: list(case.get("misc", [])) for s in stations}
    # 为确定性，misc 在每站第一笔本案事件前插入（窗口业务先办）
    misc_drained = {s: False for s in stations}

    def next_seq(station: str) -> int:
        counters[station] += 1
        return counters[station]

    def drain_misc(station: str) -> None:
        if misc_drained[station]:
            return
        for item in misc_queue.get(station, []):
            if item["station"] == station:
                seq = next_seq(station)
                books[station].append(LedgerEvent(
                    station=station, seq=seq, kind=MISC, note=item["note"]))
        misc_drained[station] = True

    # 第一遍：始发出票。发站序号按 issue_order（缺省取 parcels 顺序），
    # 与第二遍的接收站入账顺序解耦——同一批票可以“按一个顺序寄、按另一个顺序到齐”。
    issue_order = case.get("issue_order")
    if issue_order:
        issue_cfgs = sorted(
            case["parcels"], key=lambda c: issue_order.index(c["ticket"]))
    else:
        issue_cfgs = case["parcels"]
    for parcel_cfg in issue_cfgs:
        parcel = make_parcel(parcel_cfg["ticket"], parcel_cfg["value"],
                             parcel_cfg["summary"])
        parcel_by_ticket[parcel["ticket"]] = parcel
        first = parcel_cfg["hops"][0]
        drain_misc(first["src"])
        seq = next_seq(first["src"])
        ev = LedgerEvent(
            station=first["src"], seq=seq, kind=ISSUE, ticket=parcel["ticket"],
            other_station=first["dst"], value=parcel["value"],
            summary=parcel["summary"], manifest_sha256=parcel["manifest_sha256"],
        )
        books[first["src"]].append(ev)
        last_handoff[parcel["ticket"]] = ev.key

    # 第二遍：按跳数层级调度（先所有票第 1 跳，再所有票第 2 跳……）。
    # 同一层内按 hop.order（缺省取 parcels 次序）排序，可精确安排同一接收站
    # 的入账先后（表达“r2 先在 B 收齐转寄、r1 后转寄”，同时 C#1 仍为 r1）。
    max_hops = max(len(p["hops"]) for p in case["parcels"])
    scheduled = []
    for hop_idx in range(max_hops):
        for parcel_order, parcel_cfg in enumerate(case["parcels"]):
            if hop_idx >= len(parcel_cfg["hops"]):
                continue
            hop = parcel_cfg["hops"][hop_idx]
            order = hop.get("order", parcel_order)
            scheduled.append((hop_idx, order, parcel_order, parcel_cfg))
    scheduled.sort(key=lambda x: (x[0], x[1], x[2]))

    for hop_idx, _order, _po, parcel_cfg in scheduled:
        parcel = parcel_by_ticket[parcel_cfg["ticket"]]
        hop = parcel_cfg["hops"][hop_idx]
        src, dst = hop["src"], hop["dst"]
        route = _route(src, dst)

        # 交运但未到齐：该跳的 forward 已在上一跳收齐时生成，这里不产生入账，
        # 接收站无帧凭据，交接保持开口（确证在途）。
        if not hop.get("delivered", True):
            continue

        drain_misc(dst)
        rseq = next_seq(dst)
        rpoint = key(dst, rseq)
        evid = deliver_frames(
            rpoint, parcel, route,
            chunk=hop.get("chunk", 48),
            loss_seqs=hop.get("loss_seqs"),
            arrival_order=hop.get("arrival_order"),
        )
        evidence[rpoint] = evid
        up_key = last_handoff[parcel["ticket"]]
        books[dst].append(LedgerEvent(
            station=dst, seq=rseq, kind=RECEIVE, ticket=parcel["ticket"],
            other_station=src, value=parcel["value"],
            src_event=up_key,
        ))
        receipt_at[(parcel["ticket"], dst)] = rpoint
        # 还有下一跳：整包转寄，新出票引用【转寄站本站】刚登的那笔入账
        if hop_idx + 1 < len(parcel_cfg["hops"]):
            nxt = parcel_cfg["hops"][hop_idx + 1]
            drain_misc(dst)
            fseq = next_seq(dst)
            fev = LedgerEvent(
                station=dst, seq=fseq, kind=FORWARD, ticket=parcel["ticket"],
                other_station=nxt["dst"], value=parcel["value"],
                summary=parcel["summary"],
                manifest_sha256=parcel["manifest_sha256"],
                based_on_receipt=receipt_at[(parcel["ticket"], dst)],
            )
            books[dst].append(fev)
            last_handoff[parcel["ticket"]] = fev.key

    late_events: List[LedgerEvent] = []
    for item in case.get("late", []):
        st = item["station"]
        seq = next_seq(st)  # 晚到事件接在当前簿尾之后
        ev = LedgerEvent(station=st, seq=seq, kind=item["kind"],
                         ticket=item.get("ticket"), other_station=item.get("dst"),
                         value=item.get("value"), note=item.get("note"),
                         based_on_receipt=item.get("based_on_receipt"))
        late_events.append(ev)

    return {
        "books": books,
        "evidence": evidence,
        "parcels": parcel_by_ticket,
        "late_events": late_events,
    }
