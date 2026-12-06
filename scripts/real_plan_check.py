#!/usr/bin/env python3
"""对**已启动**的 cgroup-doctor 服务发起一次真实宿主配置的 CPU 容量试算。

与 real_sampling_check.py 一样，本脚本不启动服务、不创建 cgroup、不制造负载：
它只通过 HTTP 调用 ``POST /api/cpu-plan``，把值班员在 /docs 中会填写的
同一份请求发给服务，并把完整响应存档。

典型用法（先按 README 启动服务；Docker Compose 或本地 uvicorn 均可）：

    python3 scripts/real_plan_check.py \
        --base http://127.0.0.1:8000 \
        --online /prod/order=1200 --online /prod/pay=800 \
        --batch /batch/nightly \
        --out examples/sample-plan-real.json

在本交付沙箱中，可见的 cgroup v2 根就是容器自身的只读根视图
（``cpu.max=200000 100000`` -> 2000 毫核，``cpuset.cpus.effective=0-11``，
且命名空间内无子组目录），因此实测时三个申报路径都填 ``/``：

    PYTHONPATH=/tmp/pylibs python3 scripts/real_plan_check.py \
        --online /=1000 --online /=600 --batch / \
        --out examples/sample-plan-real.json
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def request(method: str, url: str, payload: dict | None = None, timeout: float = 30):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode()
            return resp.status, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def parse_online(value: str) -> tuple[str, int]:
    if "=" not in value:
        raise argparse.ArgumentTypeError("在线服务参数格式应为 cgroup路径=保底毫核，例如 /prod/order=1200")
    path, mc = value.rsplit("=", 1)
    path = path.strip()
    try:
        millicores = int(mc)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"保底毫核必须是整数: {mc!r}") from exc
    if not path or millicores < 1:
        raise argparse.ArgumentTypeError("路径不能为空且保底毫核必须 ≥ 1")
    return path, millicores


def main() -> int:
    parser = argparse.ArgumentParser(description="真实宿主配置 CPU 容量试算客户端（只读）")
    parser.add_argument("--base", default="http://127.0.0.1:8000", help="服务地址")
    parser.add_argument("--online", type=parse_online, action="append", default=[],
                        metavar="PATH=MILLICORES", help="在线服务叶组路径与保底毫核，可重复")
    parser.add_argument("--batch", required=True, help="批任务叶组路径")
    parser.add_argument("--note", default="real-plan-check")
    parser.add_argument("--out", default=str(REPO / "examples" / "sample-plan-real.json"),
                        help="完整响应存档路径（传 - 则不写文件）")
    args = parser.parse_args()

    if not args.online:
        print("错误：至少需要一个 --online PATH=MILLICORES", file=sys.stderr)
        return 2

    status, health = request("GET", f"{args.base}/healthz")
    if status != 200:
        print(f"服务不可用：GET /healthz -> {status} {health}", file=sys.stderr)
        return 2
    print(f"[real-plan] healthz: root={health.get('cgroup_root')} "
          f"cgroup_v2={health.get('cgroup_v2_root_detected')} "
          f"controllers={health.get('cgroup_controllers')}")

    try:
        with urllib.request.urlopen(f"{args.base}/docs", timeout=10) as resp:
            print(f"[real-plan] /docs -> HTTP {resp.status}")
    except OSError as exc:
        print(f"[real-plan] /docs 不可达: {exc}", file=sys.stderr)

    payload = {
        "online_services": [
            {"path": path, "guaranteed_millicores": mc} for path, mc in args.online
        ],
        "batch": {"path": args.batch},
        "note": args.note,
    }
    status, plan = request("POST", f"{args.base}/api/cpu-plan", payload)
    if status != 200:
        print(f"POST /api/cpu-plan 失败 HTTP {status}: {json.dumps(plan, ensure_ascii=False)}")
        return 1

    print(f"\n[real-plan] status={plan['status']} granted={plan['granted']} "
          f"batch_max_millicores={plan['batch_max_millicores']}")
    for reason in plan["reasons"]:
        print(f"  - [{reason['kind']}/{reason['code']}] {reason['message']}")
    print("\n各组分摊：")
    for g in plan["groups"]:
        slices = ", ".join(f"cpu{s['cpu']}={s['millicores']}" for s in g["allocations"]) or "（无）"
        guar = f" 保底={g['guaranteed_millicores']}" if g["role"] == "online" else ""
        print(f"  {g['group_id']:<9} {g['path']:<20} 合计={g['allocated_millicores']:>5}{guar} -> {slices}")
    print("\n逻辑 CPU 负载：")
    for load in plan["cpu_loads"]:
        if load["used_millicores"] or load["cpu"] < 12:
            print(f"  cpu{load['cpu']:<3} used={load['used_millicores']:>5}/{load['capacity_millicores']} "
                  f"free={load['free_millicores']:>5}")
    print("\n限额层级：")
    for lv in plan["quota_levels"]:
        quota = "max" if lv["quota_millicores"] is None else f"{lv['quota_millicores']} 毫核"
        print(f"  {lv['path']:<20} raw={lv['cpu_max_raw']!r:<22} 折算={quota:<10} "
              f"used={lv['used_millicores']} binding={lv['binding']}")

    if args.out != "-":
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\n[real-plan] 完整响应已存档: {out}")
    return 0 if plan["status"] == "granted" else 0  # blocked 也是一次成功的试算，脚本退出 0


if __name__ == "__main__":
    raise SystemExit(main())
