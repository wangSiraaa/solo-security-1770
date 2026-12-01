"""保价票盘点主入口（离线，纯标准库）。

流程：案例账页 -> 传输仿真（CRC/重组/清单）-> 核账员最小闭账 -> 承保柜按路线核保。
输出：
  outputs/insured/ledger_<case>.json     各站连续账簿 + 帧凭据（含晚到记录标记）
  outputs/insured/inventory_<case>.json  核账员盘点（纳入点、截面、在途、前缀、待核）
  outputs/insured/underwriting.json      承保柜对各案例的签发决定
  outputs/insured/audit_report.txt       人类可读盘点单
另含两组规则演示：
  限额改成 2 也须扣单；同案例重跑（晚到追加）不改变同一组点名点的结存。
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List

HERE = os.path.dirname(__file__)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", "src"))

from audit import audit_inventory, InventoryResult  # noqa: E402
from underwriter import Policy, underwrite  # noqa: E402
from simulator import simulate  # noqa: E402

ROOT = os.path.join(HERE, "..", "..")
CASES_DIR = os.path.join(ROOT, "inputs", "insured_cases")
OUT = os.path.join(ROOT, "outputs", "insured")


def _load_cases() -> List[dict]:
    cases = []
    for name in sorted(os.listdir(CASES_DIR)):
        if name.endswith(".json"):
            with open(os.path.join(CASES_DIR, name), encoding="utf-8") as fh:
                cases.append(json.load(fh))
    return cases


def _policies(case: dict) -> Dict[str, Policy]:
    return {
        route: Policy(route, spec["limit"], spec.get("valid", True))
        for route, spec in case.get("policies", {}).items()
    }


def run_case(case: dict) -> Dict[str, Any]:
    sim = simulate(case)
    books = sim["books"]
    evidence = sim["evidence"]
    late_points = {e.key for e in sim["late_events"]}

    # 晚到事件并入账簿（分站可追加），但点名闭账不引用它们
    for ev in sim["late_events"]:
        books[ev.station].append(ev)

    ledger_dump: Dict[str, Any] = {
        "case": case["case"],
        "stations": {},
        "frame_evidence": {p: e.to_dict() for p, e in sorted(evidence.items())},
        "late_appended": sorted(late_points),
    }
    for st, book in sorted(books.items()):
        ledger_dump["stations"][st] = [
            {**e.to_dict(), "late_appended": e.key in late_points}
            for e in book.events
        ]
    with open(os.path.join(OUT, f"ledger_{case['case']}.json"), "w",
              encoding="utf-8") as fh:
        json.dump(ledger_dump, fh, indent=2, ensure_ascii=False)

    inventory: InventoryResult = audit_inventory(
        case["case"], books, evidence, case["named_points"])
    with open(os.path.join(OUT, f"inventory_{case['case']}.json"), "w",
              encoding="utf-8") as fh:
        json.dump(inventory.to_dict(), fh, indent=2, ensure_ascii=False)

    decision = underwrite(case["case"], inventory, _policies(case))

    # 规则演示一：把东西路线限额改成 2，原盘点也必须扣单（在途 3 或 4 均超 2）
    limit_two = {r: Policy(r, 2, p.valid) for r, p in _policies(case).items()}
    decision_limit2 = underwrite(case["case"] + "|limit=2", inventory, limit_two)

    return {
        "case": case["case"],
        "named_points": case["named_points"],
        "ledger": ledger_dump,
        "inventory": inventory.to_dict(),
        "underwriting": decision.to_dict(),
        "underwriting_limit2_demo": decision_limit2.to_dict(),
        "late_appended": sorted(late_points),
    }


def _human_line(results: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    for r in results:
        inv = r["inventory"]
        uw = r["underwriting"]
        lines.append("=" * 72)
        lines.append(f"案例 {r['case']}｜点名记账点 {r['named_points']}")
        lines.append(f"  纳入事件（最小前因闭账）：{inv['included_points']}")
        lines.append(f"  各站算到哪一号：{inv['cutoff_by_station']}")
        if r["late_appended"]:
            lines.append(f"  分站晚到追加（不进本期）：{r['late_appended']}")
        for rt, info in sorted(inv["verified_prefix_by_route"].items()):
            lines.append(
                f"  已核连续前缀 {rt}：长度 {info['prefix_len']} "
                f"{info['verified_tickets']}，下一张待收 {info['next_expected_ticket']}"
            )
        if inv["in_transit"]:
            lines.append("  在途票（已交运尚未入账，附出票凭据链）：")
            for t in inv["in_transit"]:
                lines.append(
                    f"    票 {t['ticket']} 路线 {t['route']} 值 {t['value']} "
                    f"出票凭据 {t['issue_credential']} 交接链 {t['credential_chain']} "
                    f"未关闭交运 {t['open_handoff']}"
                )
        else:
            lines.append("  在途票：无（每张交运都已被有效入账关闭）")
        if inv["pending"]:
            lines.append("  待核项（缺证未当零在途）：")
            for p in inv["pending"]:
                lines.append(f"    [{p['kind']}] {p['point']}：{p['reason']}")
        else:
            lines.append("  待核项：无")
        lines.append(
            f"  承保柜：{'签发本期承保联' if uw['signed'] else '不得签发'} "
            f"{('— ' + uw['reason']) if uw['reason'] else ''}"
        )
        d2 = r["underwriting_limit2_demo"]
        lines.append(
            f"  限额改 2 演示：{'仍签发' if d2['signed'] else '扣单'} "
            f"{('— ' + d2['reason']) if d2['reason'] else ''}"
        )
    lines.append("=" * 72)
    return "\n".join(lines) + "\n"


def main() -> None:
    os.makedirs(OUT, exist_ok=True)
    cases = _load_cases()
    results = [run_case(c) for c in cases]

    # 同一案例再跑一遍：晚到追加已在簿，确认同一组点名点结存不变
    stable_checks = []
    for case in cases:
        first = next(r for r in results if r["case"] == case["case"])
        again = run_case(case)
        same = (first["inventory"]["included_points"]
                == again["inventory"]["included_points"]
                and first["inventory"]["in_transit"]
                == again["inventory"]["in_transit"]
                and first["inventory"]["cutoff_by_station"]
                == again["inventory"]["cutoff_by_station"])
        stable_checks.append({"case": case["case"], "stable_under_rerun": same})

    report = {
        "results": [{k: v for k, v in r.items() if k != "ledger"} for r in results],
        "rerun_stability": stable_checks,
    }
    with open(os.path.join(OUT, "underwriting.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False)
    with open(os.path.join(OUT, "audit_report.txt"), "w", encoding="utf-8") as fh:
        fh.write(_human_line(results))
    print(_human_line(results))
    assert all(c["stable_under_rerun"] for c in stable_checks), "重跑结存不稳定"
    print("重跑稳定性检查全部通过：晚到追加不改变同一组点名点的本期结存。")
    print("产物目录：", OUT)


if __name__ == "__main__":
    main()
