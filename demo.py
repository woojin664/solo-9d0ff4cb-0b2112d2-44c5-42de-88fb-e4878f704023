#!/usr/bin/env python3
"""演练样例脚本：通过 HTTP 驱动 Web 服务跑完整回收流程。

用法：
  1. 先启动服务：docker compose up --build   （或 python app.py）
  2. python demo.py            # 样例 1：全失效块，零搬迁回收
  3. python demo.py --case 2   # 样例 2：混合块，逐页搬迁后擦除
  4. python demo.py --case 3   # 样例 3：冷热分置，观察联合规划与搬迁计数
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
        f"  热名单={s.get('hot_lpns', []) or '空(全冷)'} | "
        f"主机写={s['stats']['host_writes']} 搬迁写={s['stats']['relocation_writes']}"
        f"(热{s['stats'].get('relocation_hot', 0)}/冷{s['stats'].get('relocation_cold', 0)}) "
        f"总擦除={s['stats']['total_erases']} 空白页={s['stats']['free_pages']} "
        f"(块外 {s['stats']['free_pages_outside_reclaim']}) | {gc_text}"
    )
    for b in s["blocks"]:
        cells = []
        for p in b["pages"]:
            if p["state"] == "VALID":
                tag = "H" if p.get("cls") == "HOT" else "C"
                cells.append(f"P{p['ppn']}=V[{tag}]L{p['lpn']}")
            else:
                cells.append(f"P{p['ppn']}={p['state'][0]}")
        kind = b.get("kind", "?")
        print(
            f"    B{b['block_id']} [{kind}] 热有效{b.get('hot_valid', '?')}/"
            f"冷有效{b.get('cold_valid', '?')} 擦{b['erases']} "
            f"迁出热{b.get('reloc_hot', 0)}/冷{b.get('reloc_cold', 0)}: "
            + " ".join(cells)
        )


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


def run_hotcold_case() -> None:
    """样例 3 驱动：载入冷热分置场景 -> 回收混合块 -> 热页 churn 再回收。"""
    print("== 载入演练样例 3（冷热分置） ==")
    call("/demo/3")
    show(state())
    print("== 阶段一：逐页回收混合块 B0，观察联合规划把冷页/热页分到不同块 ==")
    for i in range(6):
        r = call("/gc")
        info = r.get("info", {})
        print(f"  步骤{i + 1}: {info.get('message', r.get('error'))}")
        show(state())
        if info.get("action") in ("erased", "idle_no_candidate"):
            break

    print("== 阶段二：反复改写热页 LPN2/LPN3（制造热块失效），再回收热块 ==")
    for round_i, lpn in enumerate((2, 3), start=1):
        r = call("/write", {"lpn": str(lpn), "content": f"hot-churn-r{round_i}"})
        print("  " + (r.get("message") or r.get("error")))
    show(state())
    print("== 推进回收热块（B5 或新的含失效页块），冷页应不再被搬迁 ==")
    for i in range(6):
        r = call("/gc")
        info = r.get("info", {})
        print(f"  热块回收步骤{i + 1}: {info.get('message', r.get('error'))}")
        show(state())
        if info.get("action") in ("erased", "idle_no_candidate"):
            break

    print("== 校验全部逻辑页内容可读 ==")
    s = state()
    for l in s["lpns"]:
        if l["content"] is not None:
            print(f"  LPN{l['lpn']}[{l['cls']}] @ P{l['ppn']}: {l['content']}")
    print(
        f"== 汇总：累计搬迁热页 {s['stats']['relocation_hot']}、"
        f"冷页 {s['stats']['relocation_cold']}；"
        "若冷页搬迁只来自最初混合块 B0，则分置达到预期 =="
    )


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
            run_hotcold_case()
        else:
            run_case(args.case, args.stop_after)
    except urllib.error.URLError:
        print(f"无法连接 {BASE}，请先启动服务（docker compose up --build 或 python app.py）")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
