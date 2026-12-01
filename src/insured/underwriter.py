"""承保柜：另一台机器，按发站/到站分别管在途保额（纯标准库）。

硬约束：
  - 只消费核账员交出的 InventoryResult，不直接碰任何一站账簿。
  - 盘点带待核项：柜上一律不得签（缺证不能当零在途）。
  - 每条路线只汇总“确证尚在途”的票值；正数在途却没有有效保约 → 待核保约，
    绝不按无限额度办理。
  - 全部有在途的路线都在约定限额内，才出本期承保联；超额项列出涉及票号。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from audit import InventoryResult, InTransitTicket


@dataclass
class Policy:
    route: str
    limit: int                 # 该路线在途保额上限
    valid: bool = True         # 保约是否有效（失效/缺失都不能当无限额）

    def to_dict(self) -> Dict[str, Any]:
        return {"route": self.route, "limit": self.limit, "valid": self.valid}


@dataclass
class UnderwritingDecision:
    case: str
    signed: bool
    policies: Dict[str, Dict[str, Any]]
    route_summaries: Dict[str, Dict[str, Any]]
    reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "case": self.case,
            "signed": self.signed,
            "reason": self.reason,
            "policies": self.policies,
            "route_summaries": self.route_summaries,
        }


def underwrite(
    case: str,
    inventory: InventoryResult,
    policies: Dict[str, Policy],
) -> UnderwritingDecision:
    """依据盘点与按路线保约，决定是否签发本期承保联。"""
    # 待核盘点：柜上不得签
    if inventory.pending:
        return UnderwritingDecision(
            case=case, signed=False,
            policies={r: p.to_dict() for r, p in policies.items()},
            route_summaries={},
            reason=f"盘点含 {len(inventory.pending)} 项待核，柜上不得签",
        )

    # 按路线汇总确证在途票值
    by_route: Dict[str, List[InTransitTicket]] = {}
    for t in inventory.in_transit:
        by_route.setdefault(t.route, []).append(t)

    summaries: Dict[str, Dict[str, Any]] = {}
    blockers: List[str] = []
    for route, tickets in sorted(by_route.items()):
        total = sum(t.value for t in tickets)
        ticket_ids = [t.ticket for t in tickets]
        pol = policies.get(route)
        entry: Dict[str, Any] = {
            "in_transit_total": total,
            "tickets": ticket_ids,
            "limit": None if pol is None else pol.limit,
            "status": "",
        }
        if pol is None or not pol.valid:
            entry["status"] = "待核保约"
            entry["detail"] = ("无该路线有效保约" if pol is None
                               else "保约已失效，正数在途不得按无限额度办理")
            blockers.append(f"{route}: 待核保约（票 {', '.join(ticket_ids)}）")
        elif total > pol.limit:
            entry["status"] = "超额"
            entry["over_limit_by"] = total - pol.limit
            blockers.append(
                f"{route}: 在途 {total} > 限额 {pol.limit}，涉及票号 {', '.join(ticket_ids)}"
            )
        else:
            entry["status"] = "在限额内"
        summaries[route] = entry

    signed = not blockers
    return UnderwritingDecision(
        case=case, signed=signed,
        policies={r: p.to_dict() for r, p in policies.items()},
        route_summaries=summaries,
        reason=None if signed else "；".join(blockers),
    )
