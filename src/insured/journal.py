"""馆际保价票：各站连续账簿（纯标准库）。

设计要点（对应盘点规则）：
  - 每站只有本站的连续序号 seq（从 1 起），不存在跨站通用钟；跨站一致性只能
    靠事件之间的引用关系（receipt→出票、forward→入账）来追。
  - 三类本案事件：
      issue   寄件出票：有序号、目的站、票值、整件摘要，附分片帧与清单哈希。
      receive 收件入账：仅当帧实际拼齐且与清单字节对上才登记一次；重传同件不增记。
      forward 已收票拆不开地整包转寄下一站；新出票须引用上一笔入账。
  - 另一类 misc 事件承载“窗口递目录、验件”等原有业务，保证它们仍可在同一本
    连续簿里办理，且闭账时必须随前缀一起带上，不能跳过序号。

账簿只负责本地连续性与追加；某笔事件“能不能入账”由 audit 模块凭帧凭据判定。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# 事件类型
ISSUE = "issue"
RECEIVE = "receive"
FORWARD = "forward"
MISC = "misc"

# 待核项类别
PEND_MISSING_PAGE = "missing_page"        # 必要前序缺页（连续性/引用对象不存在）
PEND_RECEIPT_MISMATCH = "receipt_mismatch"  # 接收验件与所引出票不符
PEND_CYCLE = "dependency_cycle"           # 引用依赖成环
PEND_CONTRACT = "contract_missing"        # 有正数在途却找不到有效保约（柜上使用）


def key(station: str, seq: int) -> str:
    """全局定位一笔本地事件：站名 + 本站序号。"""
    return f"{station}#{seq}"


def parse_key(point: str) -> tuple:
    station, _, seq = point.partition("#")
    return station, int(seq)


@dataclass
class LedgerEvent:
    """一笔账簿记录。字段按事件类型各取所需。"""

    station: str
    seq: int
    kind: str
    # issue / forward：本票票号（全局唯一，建议 “发站-序号”）
    ticket: Optional[str] = None
    # issue：目的站；forward：下一站；receive：来源站
    other_station: Optional[str] = None
    value: Optional[int] = None                 # issue / forward：保价票值
    summary: Optional[str] = None               # issue / forward：整件摘要
    manifest_sha256: Optional[str] = None       # issue / forward：清单字节指纹
    # receive：所引用的出票事件 key（本站视角的“对应出票”，即来源站那笔 issue/forward）
    src_event: Optional[str] = None
    # forward：必须引用本站一笔已入账（receive）事件 key
    based_on_receipt: Optional[str] = None
    note: Optional[str] = None                  # misc 备注或其它说明
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return key(self.station, self.seq)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"station": self.station, "seq": self.seq, "kind": self.kind}
        for fname in ("ticket", "other_station", "value", "summary", "manifest_sha256",
                      "src_event", "based_on_receipt", "note"):
            val = getattr(self, fname)
            if val is not None:
                out[fname] = val
        if self.extra:
            out["extra"] = self.extra
        return out

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "LedgerEvent":
        return LedgerEvent(
            station=d["station"], seq=d["seq"], kind=d["kind"],
            ticket=d.get("ticket"), other_station=d.get("other_station"),
            value=d.get("value"), summary=d.get("summary"),
            manifest_sha256=d.get("manifest_sha256"),
            src_event=d.get("src_event"),
            based_on_receipt=d.get("based_on_receipt"),
            note=d.get("note"), extra=d.get("extra", {}),
        )


@dataclass
class FrameEvidence:
    """一张票在某条路线上的实际交付凭据：分片帧是否拼齐、清单是否字节对上。

    由仿真器依据 framing.ReassemblyBuffer + SHA256 清单生成，核账员只信这个。
    key 为“接收站#入账序号”（与 receive 事件一一对应），ticket 为票号。
    """

    point: str                   # 对应 receive 事件 key
    ticket: str
    route: str                   # 发站->到站
    reassembled: bool            # 末帧到齐、CRC 全过、分片连续可重组
    manifest_verified: bool      # 重组体 SHA256 与出票清单一致
    fragment_count: int
    crc_failures: int = 0
    retransmissions: int = 0     # 重传次数（重传同件不增记入账）

    @property
    def valid(self) -> bool:
        return self.reassembled and self.manifest_verified

    def to_dict(self) -> Dict[str, Any]:
        return {
            "point": self.point, "ticket": self.ticket, "route": self.route,
            "reassembled": self.reassembled, "manifest_verified": self.manifest_verified,
            "fragment_count": self.fragment_count, "crc_failures": self.crc_failures,
            "retransmissions": self.retransmissions, "valid": self.valid,
        }

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "FrameEvidence":
        return FrameEvidence(
            point=d["point"], ticket=d["ticket"], route=d["route"],
            reassembled=d["reassembled"], manifest_verified=d["manifest_verified"],
            fragment_count=d["fragment_count"], crc_failures=d.get("crc_failures", 0),
            retransmissions=d.get("retransmissions", 0),
        )


class LedgerBook:
    """一站一本可验连续账簿：append 时强制本站序号 1..n 连续。"""

    def __init__(self, station: str):
        self.station = station
        self.events: List[LedgerEvent] = []

    def append(self, ev: LedgerEvent) -> LedgerEvent:
        expected = len(self.events) + 1
        if ev.station != self.station:
            raise ValueError(f"事件站 {ev.station} 与账簿站 {self.station} 不符")
        if ev.seq != expected:
            raise ValueError(
                f"{self.station} 序号不连续：期望 #{expected}，实际 #{ev.seq}"
            )
        self.events.append(ev)
        return ev

    def seq_of(self, seq: int) -> Optional[LedgerEvent]:
        if 1 <= seq <= len(self.events):
            return self.events[seq - 1]
        return None

    def max_seq(self) -> int:
        return len(self.events)

    def to_list(self) -> List[Dict[str, Any]]:
        return [e.to_dict() for e in self.events]


def build_books(events_by_station: Dict[str, List[Dict[str, Any]]]) -> Dict[str, LedgerBook]:
    """从 JSON 结构（站 -> 事件列表）重建各站连续簿，并校验本地连续性。"""
    books: Dict[str, LedgerBook] = {}
    for station, evs in events_by_station.items():
        book = LedgerBook(station)
        for d in evs:
            book.append(LedgerEvent.from_dict(d))
        books[station] = book
    return books
