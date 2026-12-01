"""核账员：最小前因闭账 + 在途票盘点 + 连续前缀（纯标准库）。

闭账规则（全部是“被条件迫使”才算进本期）：
  R1 前缀闭包：纳入某站一笔，必须带上该站 1..seq 的全部事件（含 misc 窗口业务）。
  R2 引用闭包：纳入一笔收票(receive)，必须带上其 src_event 出票及其全部前因；
     纳入一笔转寄(forward)，必须带上它引用的本站入账(based_on_receipt)。
  R3 后来动作：账簿里序号更大、又不被 R1/R2 迫使的事件，一律不进本期。
  R4 待核（不得把缺证当零在途）：
       - 必要前序缺页（目标序号超出实有簿页，或引用对象不存在）；
       - 接收验件与所引出票不符（拼不齐/清单不过/票号路线指纹对不上）；
       - 引用依赖成环。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from journal import (
    PEND_CYCLE,
    PEND_MISSING_PAGE,
    PEND_RECEIPT_MISMATCH,
    ISSUE,
    RECEIVE,
    FORWARD,
    LedgerBook,
    LedgerEvent,
    FrameEvidence,
    parse_key,
)


@dataclass
class PendingItem:
    kind: str
    point: Optional[str]
    reason: str
    related: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind, "point": self.point,
                "related": self.related, "reason": self.reason}


@dataclass
class InTransitTicket:
    ticket: str
    route: str
    value: int
    summary: str
    manifest_sha256: str
    # 出票凭据：从最初出票到最近一次转寄的整条交接链（事件 key 序列）
    credential_chain: List[str]
    open_handoff: str           # 尚未被入账关闭的那笔交运（issue/forward）key

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ticket": self.ticket, "route": self.route, "value": self.value,
            "summary": self.summary, "manifest_sha256": self.manifest_sha256,
            "credential_chain": self.credential_chain,
            "issue_credential": self.credential_chain[0],
            "open_handoff": self.open_handoff,
        }


@dataclass
class InventoryResult:
    case: str
    named_points: List[str]
    included_points: List[str]
    cutoff_by_station: Dict[str, int]
    pending: List[PendingItem] = field(default_factory=list)
    in_transit: List[InTransitTicket] = field(default_factory=list)
    verified_receipts: List[Dict[str, Any]] = field(default_factory=list)
    prefix_by_route: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    handoffs: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.pending

    def to_dict(self) -> Dict[str, Any]:
        return {
            "case": self.case,
            "named_points": self.named_points,
            "included_points": self.included_points,
            "cutoff_by_station": self.cutoff_by_station,
            "clean": self.clean,
            "pending": [p.to_dict() for p in self.pending],
            "in_transit": [t.to_dict() for t in self.in_transit],
            "verified_receipts": self.verified_receipts,
            "verified_prefix_by_route": self.prefix_by_route,
            "handoffs": self.handoffs,
        }


def _route(src: str, dst: str) -> str:
    return f"{src}->{dst}"


def audit_inventory(
    case: str,
    books: Dict[str, LedgerBook],
    evidence_by_point: Dict[str, FrameEvidence],
    named_points: List[str],
) -> InventoryResult:
    """对一组点名记账点做最小前因闭账并盘点在途票。"""
    index: Dict[str, LedgerEvent] = {}
    for book in books.values():
        for ev in book.events:
            index[ev.key] = ev

    pending: List[PendingItem] = []
    included: Set[str] = set()
    worklist: List[str] = list(named_points)

    def add_pending(kind: str, point: Optional[str], reason: str,
                    related: Optional[str] = None) -> None:
        item = PendingItem(kind, point, reason, related)
        sig = (item.kind, item.point, item.related, item.reason)
        if not any((p.kind, p.point, p.related, p.reason) == sig for p in pending):
            pending.append(item)

    # ---------- R1 + R2：从点名点出发做前缀闭包与引用闭包 ----------
    while worklist:
        point = worklist.pop()
        if point in included:
            continue
        station, seq = parse_key(point)
        book = books.get(station)
        if book is None or seq > book.max_seq() or seq < 1:
            add_pending(PEND_MISSING_PAGE, point,
                        f"必要前序缺页：{station} 实有簿页到 "
                        f"#{0 if book is None else book.max_seq()}，取不到 #{seq}")
            continue
        # R1：本站 1..seq 全带上（含 misc 窗口/验件业务），并继续追它们的引用
        for earlier in book.events[:seq]:
            if earlier.key not in included:
                worklist.append(earlier.key)
        included.add(point)
        ev = book.seq_of(seq)
        # R2：收票 -> 对应出票（及其前因）；转寄 -> 它引用的本站入账（及其前因）
        if ev.kind == RECEIVE:
            ref = ev.src_event
        elif ev.kind == FORWARD:
            ref = ev.based_on_receipt
        else:
            ref = None
        if ref is not None:
            if ref not in index:
                add_pending(PEND_MISSING_PAGE, point,
                            f"引用对象缺页：{ev.kind} 事件 {point} 引用的 {ref} 不存在", ref)
            elif ref not in included:
                worklist.append(ref)

    # ---------- R4-c：依赖成环检测（仅看纳入事件之间的边） ----------
    def dep_edge(e: LedgerEvent) -> Optional[str]:
        if e.kind == RECEIVE:
            return e.src_event
        if e.kind == FORWARD:
            return e.based_on_receipt
        return None

    color: Dict[str, int] = {}

    def dfs(pt: str, stack: List[str]) -> None:
        color[pt] = 1
        nxt = dep_edge(index[pt])
        if nxt and nxt in included:
            if color.get(nxt) == 1:
                cycle = stack[stack.index(nxt):] + [nxt] if nxt in stack else [pt, nxt]
                add_pending(PEND_CYCLE, pt, "引用依赖成环：" + " -> ".join(cycle), nxt)
            elif color.get(nxt, 0) == 0:
                dfs(nxt, stack + [nxt])
        color[pt] = 2

    for pt in sorted(included):
        if color.get(pt, 0) == 0:
            dfs(pt, [pt])

    # ---------- R4-b：逐笔收票验件，与所引出票字节级比对 ----------
    valid_receipt_points: Set[str] = set()
    verified_receipts: List[Dict[str, Any]] = []
    for pt in sorted(included):
        ev = index[pt]
        if ev.kind != RECEIVE:
            continue
        src_ev = index.get(ev.src_event) if ev.src_event else None
        evid = evidence_by_point.get(pt)
        problems: List[str] = []
        if src_ev is None:
            problems.append("所引出票缺页")
        if evid is None:
            problems.append("无帧验件凭据（尚未收齐，不能入账）")
        else:
            if not evid.reassembled:
                problems.append("分片未实际拼齐")
            if not evid.manifest_verified:
                problems.append("重组体与清单字节对不上")
            if src_ev is not None:
                if evid.ticket != src_ev.ticket:
                    problems.append(f"验件票号 {evid.ticket} != 出票票号 {src_ev.ticket}")
                # 紧邻上一跳交接：issue 用其发站，forward 用转寄站
                want_route = _route(src_ev.station, ev.station)
                if evid.route != want_route:
                    problems.append(f"验件路线 {evid.route} != 应为 {want_route}")
        if problems:
            add_pending(PEND_RECEIPT_MISMATCH, pt, "；".join(problems),
                        ev.src_event)
            continue
        # 转寄引用的入账必须确为本站 receive 且票能对上（拆不开地整包转寄）
        valid_receipt_points.add(pt)
        verified_receipts.append({
            "point": pt, "ticket": src_ev.ticket,
            "route": _route(src_ev.station, ev.station),
            "src_event": ev.src_event,
            "retransmissions": evid.retransmissions,
            "fragment_count": evid.fragment_count,
        })

    # ---------- R4-b 补充：forward 必须引用本站真实入账且同票同值 ----------
    for pt in sorted(included):
        ev = index[pt]
        if ev.kind != FORWARD:
            continue
        base = index.get(ev.based_on_receipt) if ev.based_on_receipt else None
        # based_on_receipt 指向转寄站本站先前那笔入账；其键名站名必须就是转寄站
        if base is None or base.kind != RECEIVE or base.station != ev.station:
            add_pending(PEND_RECEIPT_MISMATCH, pt,
                        f"转寄 {pt} 未引用本站({ev.station})有效入账：{ev.based_on_receipt}",
                        ev.based_on_receipt)
            continue
        upstream = index.get(base.src_event)
        if upstream is not None and upstream.ticket != ev.ticket:
            add_pending(PEND_RECEIPT_MISMATCH, pt,
                        f"转寄票号 {ev.ticket} 与入账票号 {upstream.ticket} 不符（须整包转寄）",
                        base.key)
        if upstream is not None and ev.value != upstream.value:
            add_pending(PEND_RECEIPT_MISMATCH, pt,
                        f"转寄票值 {ev.value} 与原票值 {upstream.value} 不符", base.key)

    # ---------- 交接（handoff）与在途判定 ----------
    handoff_events = [index[p] for p in sorted(included)
                      if index[p].kind in (ISSUE, FORWARD)]
    handoff_records: List[Dict[str, Any]] = []
    # 被有效入账关闭的交接事件 key
    closed: Set[str] = set()
    for pt in sorted(included):
        ev = index[pt]
        if ev.kind == RECEIVE and pt in valid_receipt_points:
            closed.add(ev.src_event)

    # 票号 -> 交接链（按本站序号在闭包内自然有序）
    chain_by_ticket: Dict[str, List[LedgerEvent]] = {}
    for ev in handoff_events:
        chain_by_ticket.setdefault(ev.ticket, []).append(ev)
        handoff_records.append({
            "point": ev.key, "kind": ev.kind, "ticket": ev.ticket,
            "route": _route(ev.station, ev.other_station),
            "value": ev.value, "manifest_sha256": ev.manifest_sha256,
            "closed": ev.key in closed,
        })

    in_transit: List[InTransitTicket] = []
    for ticket, chain in sorted(chain_by_ticket.items()):
        open_hops = [e for e in chain if e.key not in closed]
        if not open_hops:
            continue  # 每段都已入账，无在途
        last = open_hops[-1]
        in_transit.append(InTransitTicket(
            ticket=ticket,
            route=_route(last.station, last.other_station),
            value=last.value,
            summary=last.summary,
            manifest_sha256=last.manifest_sha256,
            credential_chain=[e.key for e in chain],
            open_handoff=last.key,
        ))

    # ---------- 收站截至截面的已核连续前缀 ----------
    # 路线取“紧邻上一跳交接 -> 接收站”：以每张有效入账所引用的交接事件发站为准。
    routes: Dict[str, List[LedgerEvent]] = {}
    for ev in handoff_events:
        routes.setdefault(_route(ev.station, ev.other_station), []).append(ev)

    # 接收站在每条路线上已核入账的票（按接收站本地序号排序，体现真实收齐先后）
    received_on_route: Dict[str, List[str]] = {}
    for pt in sorted(included, key=lambda p: (parse_key(p)[0], parse_key(p)[1])):
        ev = index[pt]
        if ev.kind == RECEIVE and pt in valid_receipt_points:
            up = index[ev.src_event]
            received_on_route.setdefault(_route(up.station, ev.station), []).append(up.ticket)

    prefix_by_route: Dict[str, Dict[str, Any]] = {}
    all_routes = sorted(set(routes) | set(received_on_route))
    for rt in all_routes:
        hops = sorted(routes.get(rt, []), key=lambda e: (e.station, e.seq))
        got = received_on_route.get(rt, [])
        # 已核连续前缀：发站交接顺序中，票被该收站连续核到的最长前缀
        prefix_tickets: List[str] = []
        for hop in hops:
            if hop.ticket in got:
                prefix_tickets.append(hop.ticket)
            else:
                break
        next_ticket = hops[len(prefix_tickets)].ticket \
            if len(prefix_tickets) < len(hops) else None
        prefix_by_route[rt] = {
            "prefix_len": len(prefix_tickets),
            "verified_tickets": prefix_tickets,
            "next_expected_ticket": next_ticket,
            "route_handoff_count": len(hops),
            "received_tickets_at_cutoff": got,
        }

    cutoff: Dict[str, int] = {}
    for pt in included:
        st, sq = parse_key(pt)
        cutoff[st] = max(cutoff.get(st, 0), sq)

    return InventoryResult(
        case=case,
        named_points=list(named_points),
        included_points=sorted(included, key=lambda p: (parse_key(p)[0], parse_key(p)[1])),
        cutoff_by_station=dict(sorted(cutoff.items())),
        pending=pending,
        in_transit=in_transit,
        verified_receipts=verified_receipts,
        prefix_by_route=prefix_by_route,
        handoffs=handoff_records,
    )
