"""生成保价票盘点案例账页（确定性、可复查，纯标准库）。

落盘到 inputs/insured_cases/：
  east_west_p_first.json   东站 p(值4) 先寄、q(值3) 后寄；西站先收齐 p
  east_west_q_first.json   同一份最初账页，仅真实帧让 q 先到齐；西站第一笔变成收 q
  relay_abc.json           三站接力 A->B->C（两张票），末站回单可前追两段
  window_service.json      窗口递目录/验件的 misc 业务与保价票同簿并存
案例里保留分片重传与乱序配置，体现“因分片重传先后收齐”。
"""
from __future__ import annotations

import json
import os

ROOT = os.path.join(os.path.dirname(__file__), "..")
OUT = os.path.join(ROOT, "inputs", "insured_cases")


def east_west(arrival: str) -> dict:
    # p 两个分片、q 两个分片；各丢一片后重传，制造“因分片重传先后收齐”。
    # 仿真器按 parcels 顺序在接收站登入账，故交换 parcels 顺序即交换收齐先后；
    # 发站出票顺序固定 p 先 q 后（见 simulate 第一遍按 tickets 排序，见下）。
    p = {"ticket": "p", "value": 4, "summary": "东站保价票 p",
         "hops": [{"src": "EAST", "dst": "WEST", "loss_seqs": [1]}]}
    q = {"ticket": "q", "value": 3, "summary": "东站保价票 q",
         "hops": [{"src": "EAST", "dst": "WEST", "loss_seqs": [0]}]}
    parcels = [p, q] if arrival == "p_first" else [q, p]
    return {
        "case": f"east_west_{arrival}",
        "stations": ["EAST", "WEST"],
        # 发站出票顺序固定：p 先寄（EAST#1）、q 后寄（EAST#2），与收件顺序解耦
        "issue_order": ["p", "q"],
        "parcels": parcels,
        "named_points": ["EAST#2", "WEST#1"],
        "late": [
            # 西站晚到的本地记录：同一组点名点不应自动把它变成今天的结存
            {"station": "WEST", "kind": "misc", "note": "晚到本地记录：窗口补登（不进本期闭账）"}
        ],
        "policies": {"EAST->WEST": {"limit": 3, "valid": True}},
    }


def relay_abc() -> dict:
    # 顺序设计（按跳数层级调度，同站入账顺序跟随 parcels 排列）：
    #   第 1 跳 A->B：r1、r2 都在 B 收齐（B#2 收 r1，B#3 收 r2，B#1 为窗口业务）；
    #   第 2 跳：r1 由 B 整包转寄并在 C 收齐，成为末站第一笔回单 C#1；
    #            r2 在 B 收齐后【尚未向 C 交运】，作为 B->C 在途票留在截面。
    # 点 C#1（r1 回单）-> B 本站前缀闭包把 r2 的 B#3 入账带入 -> 出票 A#1 入盘，
    # 两段实际收发都能前追；B->C 段 r2 值 10 超过限额 8，柜上据此扣单。
    return {
        "case": "relay_abc",
        "stations": ["A", "B", "C"],
        "misc": [
            # 原有窗口递目录、验件业务仍在同一本连续簿里办理
            {"station": "B", "note": "窗口递目录并当面验件（非保价票业务，占连续序号）"},
        ],
        "parcels": [
            # r1 走完整两段，C 的第一笔回单即 r1（C 层仅 r1 到齐，故 C#1=r1）
            {"ticket": "r1", "value": 5, "summary": "接力票 r1",
             "hops": [
                 # B 层排在 r2 之后（order=2），于是 r2 的收/转都先于 r1 转寄
                 {"src": "A", "dst": "B", "loss_seqs": [0], "order": 2},
                 {"src": "B", "dst": "C", "loss_seqs": [1]},
             ]},
            # r2：A->B 先在 B 收齐并转寄；B->C 已交运但帧未到齐，C 无入账，
            # 交接保持开口，作为截面 B->C 的确证在途票（值 10 > 限额 8）。
            {"ticket": "r2", "value": 10, "summary": "接力票 r2",
             "hops": [
                 {"src": "A", "dst": "B", "order": 1},
                 {"src": "B", "dst": "C", "delivered": False},
             ]},
        ],
        # 只点末站 C 的第一笔回单（r1 的最终入账）
        "named_points": ["C#1"],
        "policies": {
            "A->B": {"limit": 20, "valid": True},
            "B->C": {"limit": 8, "valid": True},
        },
    }


def window_service() -> dict:
    return {
        "case": "window_service",
        "stations": ["X", "Y"],
        "misc": [
            {"station": "X", "note": "窗口递交目录页（原有业务）"},
            {"station": "Y", "note": "窗口验件并回执（原有业务）"},
        ],
        "parcels": [
            {"ticket": "w1", "value": 2, "summary": "窗口并行保价票 w1",
             "hops": [{"src": "X", "dst": "Y", "loss_seqs": [0]}]},
        ],
        "named_points": ["Y#2"],
        "policies": {"X->Y": {"limit": 5, "valid": True}},
    }


def main() -> None:
    os.makedirs(OUT, exist_ok=True)
    cases = [
        east_west("p_first"),
        east_west("q_first"),
        relay_abc(),
        window_service(),
    ]
    for c in cases:
        path = os.path.join(OUT, f"{c['case']}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(c, fh, indent=2, ensure_ascii=False)
        print("写出案例 →", path)


if __name__ == "__main__":
    main()
