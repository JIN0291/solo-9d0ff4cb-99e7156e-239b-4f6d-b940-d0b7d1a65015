#!/usr/bin/env python3
"""演练样例脚本：通过 HTTP 驱动 Web 服务跑完整回收流程。

用法：
  1. 先启动服务：docker compose up --build   （或 python app.py）
  2. python demo.py            # 样例 1：全失效块，零搬迁回收
  3. python demo.py --case 2   # 样例 2：混合块，逐页搬迁后擦除
  4. python demo.py --case 3   # 预留专项：整组登记、争用拒绝、GC 阻塞、兑现共用页
  5. python demo.py --case 2 --stop-after 3   # 演示中途停掉进程再重启续跑

重启续跑演练（手动）：
  python demo.py --case 2 --stop-after 3
  # 重启：docker compose restart（或重新 python app.py，data/flash.db 保留）
  python demo.py --resume
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("FLASH_BASE", "http://127.0.0.1:5000")


def call(path: str, data: dict | None = None) -> dict:
    req = urllib.request.Request(
        BASE + path,
        data=urllib.parse.urlencode(data).encode() if data else None,
        headers={"Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode())


def state() -> dict:
    with urllib.request.urlopen(BASE + "/api/state", timeout=10) as resp:
        return json.loads(resp.read().decode())["state"]


def show(s: dict) -> None:
    gc = s["gc"]
    gc_text = (
        f"回收中 B{gc['block_id']} 下一位置#{gc['next_off']}"
        if gc["active"] else "回收空闲"
    )
    print(
        f"  主机写={s['stats']['host_writes']} 搬迁写={s['stats']['relocation_writes']} "
        f"总擦除={s['stats']['total_erases']} 空白页={s['stats']['free_pages']} "
        f"(块外 {s['stats']['free_pages_outside_reclaim']}) | {gc_text}"
    )
    for b in s["blocks"]:
        cells = []
        for p in b["pages"]:
            if p["state"] == "VALID":
                cells.append(f"P{p['ppn']}=V(L{p['lpn']})")
            else:
                cells.append(f"P{p['ppn']}={p['state'][0]}")
        print(f"    B{b['block_id']}(擦{b['erases']}): " + " ".join(cells))


def run_case(case: int, stop_after: int | None) -> None:
    print(f"== 载入演练样例 {case} ==")
    call(f"/demo/{case}")
    show(state())
    print("== 逐页推进回收（每次点击只处理一个物理页） ==")
    for i in range(6):
        if stop_after is not None and i >= stop_after:
            print(f"-- 已推进 {stop_after} 步，现在重启服务后执行 python demo.py --resume --case {case}")
            return
        r = call("/gc")
        info = r.get("info", {})
        print(f"  步骤{i + 1}: {info.get('message', r.get('error'))}")
        show(state())
        if info.get("action") in ("erased", "idle_no_candidate"):
            break

    if case == 2:
        print("== 额外演示：改写一个逻辑页，观察旧页失效、新页落到别处 ==")
        r = call("/write", {"lpn": "2", "content": "after-gc"})
        print("  " + (r.get("message") or r.get("error")))
        show(state())


def resume(case: int) -> None:
    print("== 重启后续跑：当前持久化状态 ==")
    show(state())
    for i in range(6):
        r = call("/gc")
        info = r.get("info", {})
        print(f"  续跑步骤: {info.get('message', r.get('error'))}")
        show(state())
        if info.get("action") in ("erased", "idle_no_candidate"):
            break
    print("== 校验逻辑页内容仍可读 ==")
    s = state()
    for l in s["lpns"]:
        if l["content"] is not None:
            print(f"  LPN{l['lpn']} @ P{l['ppn']}: {l['content']}")


def run_reservation_case() -> None:
    """案例 3：关键页预留全流程——整组确认、争用拒绝、GC 阻塞、兑现共用页。"""
    print("== 载入演练样例 2（B0：2 失效 + 2 有效 LPN2/LPN3） ==")
    call("/demo/2")
    show(state())
    print("== 推进 3 步：跳过 PPN0/1，搬迁 LPN2 -> PPN18 ==")
    for _ in range(3):
        r = call("/gc")
        print("  " + r.get("info", {}).get("message", r.get("error", "")))
    print("== 4 次外部收紧写 LPN5~8：块外空白 5 -> 1（仅剩 PPN23） ==")
    for lpn in (5, 6, 7, 8):
        r = call("/write", {"lpn": str(lpn), "content": f"tight-{lpn}"})
        print("  " + (r.get("message") or r.get("error", "")))
    show(state())

    print("== 登记关键预留组 [LPN3]：整组核对（共用空白页 need=V1+R1-r_in1=1） ==")
    r = call("/reserve", {"lpns": "3"})
    print("  " + (r.get("message") or r.get("error", "")))

    print("== 争用写入非预留 LPN9：应被预留保障准入 409 拒绝，原值保留 ==")
    r = call("/write", {"lpn": "9", "content": "steal-page"})
    print("  " + (r.get("message") or r.get("error", "")))

    print("== 推进一步回收：下一步搬迁 LPN3 会占掉共用空白页 -> 停在 #3 ==")
    r = call("/gc")
    info = r.get("info", {})
    print("  action =", info.get("action"))
    print("  " + info.get("message", r.get("error", "")))
    show(state())

    print("== 值班员写入 LPN3 关键内容：与搬迁共用 PPN23，兑现名额并省去搬迁 ==")
    r = call("/write", {"lpn": "3", "content": "critical-LPN3"})
    print("  " + (r.get("message") or r.get("error", "")))

    print("== 再推进回收：PPN3 已失效被跳过 -> 下一步擦除 B0 ==")
    for _ in range(2):
        r = call("/gc")
        print("  " + r.get("info", {}).get("message", r.get("error", "")))
    show(state())

    s = state()
    print("== 校验关键页内容与预留状态 ==")
    for l in s["lpns"]:
        if l["lpn"] in (2, 3, 5, 6, 7, 8, 9):
            print(f"  LPN{l['lpn']} @P{l['ppn']}: {l['content']}")
    res = s.get("reservation") or {}
    print(f"  预留组状态={res.get('status')} 待写={res.get('pending_count')} "
          f"兑现={res.get('fulfilled')} 总擦除={s['stats']['total_erases']} "
          f"搬迁写={s['stats']['relocation_writes']}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", type=int, choices=(1, 2, 3), default=1)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--stop-after", type=int, default=None)
    args = ap.parse_args()
    try:
        if args.resume:
            resume(args.case)
        elif args.case == 3:
            run_reservation_case()
        else:
            run_case(args.case, args.stop_after)
    except urllib.error.URLError:
        print(f"无法连接 {BASE}，请先启动服务（docker compose up --build 或 python app.py）")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
