#!/usr/bin/env python3
"""CPU 容量试算的无 Docker / 无特权端到端自测。

与 scripts/fixture_selftest.py 同一套路：

1. 在临时目录构造**模拟 cgroup v2 宿主配置**：根与各层级的
   ``cpu.max``、每个叶组的 ``cpuset.cpus.effective``（全部为普通文件）；
2. 以该目录为 ``CGROUP_ROOT`` 启动**真实 uvicorn**（app.main:app）；
3. 走真实 HTTP 调用 ``POST /api/cpu-plan`` 与
   ``GET /api/cgroup-groups/{path}/config``，覆盖任务要求的两类核心口径：

   - **祖先限额共享**：``/core`` 的 cpu.max=3000 毫核由两个在线组
     （保底 1200+800）与批任务共享 -> 批任务最大 1000，且 /core 占满；
   - **共享核与 CPU 重排**：两个在线组共享 CPU0-1 且保底合计打满 2 核，
     批任务 cpuset=0-3 -> 批任务最大 2000 且全部落在空闲的 CPU2-3；
   - **逐级向下取整**：``cpu.max=100000 300000`` -> floor(333.33)=333，
     在线保底 300 -> 批任务 33；
   - 阻塞路径：组路径不存在 / cpuset 读数缺失 / 共享核碎片化导致保底排不下，
     均返回 200 + status=blocked + 中文原因，批额度 0。

同时把主场景（祖先限额共享）的完整响应落盘到
``examples/sample-plan-fixture.json`` 作为演示证据。

用法（先装好 fastapi/uvicorn；若装在 /tmp/pylibs 则带 PYTHONPATH）：
    PYTHONPATH=/tmp/pylibs python3 scripts/plan_selftest.py [--port 8012]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SAMPLE_OUT = REPO / "examples" / "sample-plan-fixture.json"


# --------------------------------------------------------------------------- #
# 假宿主 cgroup 配置构造
# --------------------------------------------------------------------------- #
def write_group(cg_root: Path, path: str, *, cpu_max: str | None = None,
                cpuset: str | None = None, write_cpuset: bool = True) -> Path:
    """在假根下创建一个 cgroup 目录并按需写 cpu.max / cpuset.cpus.effective。"""
    rel = path.strip("/")
    cgdir = cg_root if not rel else cg_root.joinpath(*rel.split("/"))
    cgdir.mkdir(parents=True, exist_ok=True)
    if cpu_max is not None:
        (cgdir / "cpu.max").write_text(cpu_max + "\n", encoding="utf-8")
    if cpuset is not None and write_cpuset:
        (cgdir / "cpuset.cpus.effective").write_text(
            cpuset + "\n" if cpuset != "" else "", encoding="utf-8"
        )
    return cgdir


def build_fixture_tree(cg_root: Path) -> None:
    (cg_root / "cgroup.controllers").write_text("cpuset cpu io memory pids\n", encoding="utf-8")

    # 根：无限额、12 个逻辑 CPU（与交付沙箱真实根 cpuset 一致，数值另见 real 样例）。
    write_group(cg_root, "/", cpu_max="max 100000", cpuset="0-11")

    # 场景 A：祖先 /core 有限配额 3000 毫核，三个申报组都在其下共享。
    write_group(cg_root, "/core", cpu_max="300000 100000", cpuset="0-7")
    write_group(cg_root, "/core/order", cpu_max="max 100000", cpuset="0-3")
    write_group(cg_root, "/core/pay", cpu_max="max 100000", cpuset="4-7")
    write_group(cg_root, "/core/batch", cpu_max="max 100000", cpuset="0-7")

    # 场景 B：共享核重排。/shared 下两个在线组只能用 CPU0-1，保底 1800+200=2000
    # 恰好打满 CPU0-1（每 CPU 1000）；批任务可用 CPU0-3 -> 残量 CPU2-3 共 2000。
    write_group(cg_root, "/shared", cpu_max="max 100000", cpuset="0-3")
    write_group(cg_root, "/shared/a", cpu_max="max 100000", cpuset="0-1")
    write_group(cg_root, "/shared/b", cpu_max="max 100000", cpuset="0-1")
    write_group(cg_root, "/shared/batch", cpu_max="max 100000", cpuset="0-3")

    # 场景 C：祖先限额折算向下取整：100000/300000*1000 = 333.33 -> 333。
    write_group(cg_root, "/edge", cpu_max="100000 300000", cpuset="0-3")
    write_group(cg_root, "/edge/ox", cpu_max="max 100000", cpuset="0-3")
    write_group(cg_root, "/edge/bx", cpu_max="max 100000", cpuset="0-3")

    # 场景 E：共享核碎片化导致保底不可行（b 钉死 CPU1，a 的 1500 无法在 CPU0-1 排下）。
    write_group(cg_root, "/frag", cpu_max="max 100000", cpuset="0-2")
    write_group(cg_root, "/frag/a", cpu_max="max 100000", cpuset="0-1")
    write_group(cg_root, "/frag/b", cpu_max="max 100000", cpuset="1")
    write_group(cg_root, "/frag/batch", cpu_max="max 100000", cpuset="0-2")

    # 场景 F：叶组目录与 cpu.max 都在，但故意不写 cpuset.cpus.effective（读数缺失）。
    write_group(cg_root, "/noread", cpu_max="max 100000", cpuset="0-3")
    write_group(cg_root, "/noread/ox", cpu_max="max 100000", cpuset=None)
    write_group(cg_root, "/noread/bx", cpu_max="max 100000", cpuset="0-3")


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
def request(method: str, base: str, path: str, payload: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode()
            return resp.status, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def wait_health(base: str, timeout: float = 40) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, body = request("GET", base, "/healthz")
            if status == 200:
                return body
        except OSError:
            pass
        time.sleep(0.3)
    raise RuntimeError("server not healthy")


class Report:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        self.passed += int(bool(ok))
        self.failed += int(not ok)


def print_matrix(plan: dict) -> None:
    print("    分组分摊（毫核，按 CPU）：")
    for g in plan["groups"]:
        slices = ", ".join(f"cpu{s['cpu']}={s['millicores']}" for s in g["allocations"]) or "（无）"
        guar = f" 保底={g['guaranteed_millicores']}" if g["role"] == "online" else ""
        print(f"      {g['group_id']:<9} {g['path']:<16} 合计={g['allocated_millicores']:>5}{guar} -> {slices}")
    print("    每 CPU 负载：" + " ".join(
        f"cpu{l['cpu']}:{l['used_millicores']}/{l['capacity_millicores']}" for l in plan["cpu_loads"]
        if l["used_millicores"] > 0 or l["cpu"] <= 7
    ))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8012)
    args = parser.parse_args()
    base = f"http://127.0.0.1:{args.port}"

    tmp = Path(tempfile.mkdtemp(prefix="cgdoctor-plan-fixture-"))
    cg_root = tmp / "cgroup"
    cg_root.mkdir()
    build_fixture_tree(cg_root)
    print(f"[plan-fixture] 临时宿主 cgroup 根: {cg_root}")

    env = os.environ.copy()
    env.update({
        "CGROUP_ROOT": str(cg_root),
        "PROC_ROOT": str(tmp / "proc"),
        "PLAN_CPU_CAP_MILLICORES": "1000",
    })
    (tmp / "proc").mkdir(exist_ok=True)
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(args.port)],
        cwd=str(REPO), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True,
    )
    r = Report()
    try:
        health = wait_health(base)
        print(f"[plan-fixture] uvicorn 就绪: {health['status']} root={health['cgroup_root']} "
              f"cgroup_v2={health['cgroup_v2_root_detected']}")

        status, openapi = request("GET", base, "/openapi.json")
        r.check("/openapi.json 含 /api/cpu-plan",
                status == 200 and "/api/cpu-plan" in openapi.get("paths", {}))
        # /docs 返回 HTML，用原始请求验证 Swagger 页面可访问。
        try:
            with urllib.request.urlopen(base + "/docs", timeout=10) as resp:
                docs_status = resp.status
                docs_body = resp.read().decode(errors="replace")
        except OSError as exc:
            docs_status, docs_body = 0, str(exc)
        r.check("/docs Swagger 页面可访问", docs_status == 200 and "swagger" in docs_body.lower(),
                f"http={docs_status}")

        # ---------------- 场景 A：祖先限额共享 ----------------
        print("\n=== 场景 A：祖先 /core cpu.max=3000 与申报组共享 ===")
        body = {
            "online_services": [
                {"path": "/core/order", "guaranteed_millicores": 1200},
                {"path": "/core/pay", "guaranteed_millicores": 800},
            ],
            "batch": {"path": "/core/batch"},
            "note": "plan-fixture-A",
        }
        status, plan = request("POST", base, "/api/cpu-plan", body)
        r.check("场景 A POST /api/cpu-plan 返回 HTTP 200", status == 200, f"http={status}")
        if status != 200:
            print("    响应：", json.dumps(plan, ensure_ascii=False)[:800])
        r.check("status=granted", plan.get("status") == "granted", plan.get("status"))
        r.check("批任务最大毫核=1000（3000-1200-800）",
                plan.get("batch_max_millicores") == 1000,
                f"got={plan.get('batch_max_millicores')}")
        print_matrix(plan)
        core = next((lv for lv in plan["quota_levels"] if lv["path"] == "/core"), None)
        r.check("/core 折算配额=3000 且占满(binding)",
                core and core["quota_millicores"] == 3000 and core["used_millicores"] == 3000
                and core["remaining_millicores"] == 0 and core["binding"] is True,
                str(core))
        gmap = {g["path"]: g for g in plan["groups"]}
        r.check("order 保底 1200 满足且只用 CPU0-3",
                gmap["/core/order"]["allocated_millicores"] == 1200
                and {s["cpu"] for s in gmap["/core/order"]["allocations"]} <= {0, 1, 2, 3})
        r.check("pay 保底 800 满足且只用 CPU4-7",
                gmap["/core/pay"]["allocated_millicores"] == 800
                and {s["cpu"] for s in gmap["/core/pay"]["allocations"]} <= {4, 5, 6, 7})
        r.check("batch 分摊合计=1000 且不越 cpuset 0-7",
                gmap["/core/batch"]["allocated_millicores"] == 1000
                and all(0 <= s["cpu"] <= 7 for s in gmap["/core/batch"]["allocations"]))
        r.check("每个逻辑 CPU 合计 ≤1000",
                all(l["used_millicores"] <= 1000 for l in plan["cpu_loads"]))
        SAMPLE_OUT.parent.mkdir(parents=True, exist_ok=True)
        sample = dict(plan)
        sample["cgroup_root"] = "<fixture:scripts/plan_selftest.py 临时构造的假 cgroup 根>"
        SAMPLE_OUT.write_text(json.dumps(sample, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"  完整响应已落盘: {SAMPLE_OUT.relative_to(REPO)}")

        # ---------------- 场景 B：共享核重排 ----------------
        print("\n=== 场景 B：在线共享 CPU0-1 保底打满，批任务用 CPU2-3 ===")
        body_b = {
            "online_services": [
                {"path": "/shared/a", "guaranteed_millicores": 1800},
                {"path": "/shared/b", "guaranteed_millicores": 200},
            ],
            "batch": {"path": "/shared/batch"},
        }
        status, plan_b = request("POST", base, "/api/cpu-plan", body_b)
        r.check("B HTTP 200 且 granted",
                status == 200 and plan_b.get("status") == "granted",
                f"http={status} status={plan_b.get('status')}")
        r.check("B 批任务最大=2000", plan_b.get("batch_max_millicores") == 2000,
                f"got={plan_b.get('batch_max_millicores')}")
        print_matrix(plan_b)
        bbatch = next(g for g in plan_b["groups"] if g["role"] == "batch")
        r.check("B 批任务全部分摊在空闲 CPU2-3",
                {s["cpu"] for s in bbatch["allocations"]} <= {2, 3}
                and bbatch["allocated_millicores"] == 2000,
                str(bbatch["allocations"]))
        loads_b = {l["cpu"]: l["used_millicores"] for l in plan_b["cpu_loads"]}
        r.check("B CPU0/1 均被在线保底占满 1000", loads_b.get(0) == 1000 and loads_b.get(1) == 1000,
                str(loads_b))

        # ---------------- 场景 C：向下取整 ----------------
        print("\n=== 场景 C：cpu.max=100000/300000 向下取整=333，在线 300 -> 批 33 ===")
        body_c = {
            "online_services": [{"path": "/edge/ox", "guaranteed_millicores": 300}],
            "batch": {"path": "/edge/bx"},
        }
        status, plan_c = request("POST", base, "/api/cpu-plan", body_c)
        r.check("C granted 且批任务=33",
                status == 200 and plan_c.get("status") == "granted"
                and plan_c.get("batch_max_millicores") == 33,
                f"got={plan_c.get('batch_max_millicores')} reasons={plan_c.get('reasons')}")
        edge = next(lv for lv in plan_c["quota_levels"] if lv["path"] == "/edge")
        r.check("C /edge 折算值=333（向下取整）", edge["quota_millicores"] == 333, str(edge))

        # ---------------- 场景 D：路径不存在 ----------------
        print("\n=== 场景 D：申报路径不存在 -> blocked + 原因 ===")
        body_d = {
            "online_services": [{"path": "/no/such/online", "guaranteed_millicores": 500}],
            "batch": {"path": "/core/batch"},
        }
        status, plan_d = request("POST", base, "/api/cpu-plan", body_d)
        codes_d = {x["code"] for x in plan_d.get("reasons", [])}
        r.check("D HTTP 200 + blocked", status == 200 and plan_d.get("status") == "blocked",
                f"http={status}")
        r.check("D 原因含 group_path_missing", "group_path_missing" in codes_d, str(codes_d))
        r.check("D 批额度=0 且 granted=false",
                plan_d.get("batch_max_millicores") == 0 and plan_d.get("granted") is False)

        # ---------------- 场景 E：共享核碎片化排不下 ----------------
        print("\n=== 场景 E：共享核碎片化 -> 保底排不下，blocked ===")
        body_e = {
            "online_services": [
                {"path": "/frag/a", "guaranteed_millicores": 1500},
                {"path": "/frag/b", "guaranteed_millicores": 1000},
            ],
            "batch": {"path": "/frag/batch"},
        }
        status, plan_e = request("POST", base, "/api/cpu-plan", body_e)
        codes_e = {x["code"] for x in plan_e.get("reasons", [])}
        r.check("E blocked 且 code=guarantee_placement_infeasible",
                plan_e.get("status") == "blocked"
                and "guarantee_placement_infeasible" in codes_e, str(codes_e))
        r.check("E 批额度=0", plan_e.get("batch_max_millicores") == 0)
        print("    原因：" + next(x["message"] for x in plan_e["reasons"]
                                if x["code"] == "guarantee_placement_infeasible")[:160])

        # ---------------- 场景 F：必要读数缺失 ----------------
        print("\n=== 场景 F：叶组缺 cpuset.cpus.effective -> 读数缺失 blocked ===")
        body_f = {
            "online_services": [{"path": "/noread/ox", "guaranteed_millicores": 500}],
            "batch": {"path": "/noread/bx"},
        }
        status, plan_f = request("POST", base, "/api/cpu-plan", body_f)
        codes_f = {x["code"] for x in plan_f.get("reasons", [])}
        r.check("F blocked 且 code=cpuset_reading_unavailable",
                plan_f.get("status") == "blocked"
                and "cpuset_reading_unavailable" in codes_f, str(codes_f))

        # ---------------- GET 配置核对接口 ----------------
        print("\n=== GET /api/cgroup-groups/core/order/config ===")
        status, cfg = request("GET", base, "/api/cgroup-groups/core/order/config")
        r.check("配置接口 200", status == 200, f"http={status}")
        r.check("叶组 cpuset 解析为 0-3",
                cfg.get("leaf", {}).get("allowed_cpus") == [0, 1, 2, 3],
                str(cfg.get("leaf")))
        chain = [lv["path"] for lv in cfg.get("chain_leaf_to_root", [])]
        r.check("逐级链为 /core/order -> /core -> /", chain == ["/core/order", "/core", "/"], str(chain))
        core_cfg = next(lv for lv in cfg["chain_leaf_to_root"] if lv["path"] == "/core")
        r.check("链上 /core 折算配额=3000", core_cfg["quota_millicores_floored"] == 3000)

        print(f"\n[plan-fixture] 结果：{r.passed} 通过 / {r.failed} 失败；临时目录 {tmp}")
        return 1 if r.failed else 0
    finally:
        try:
            os.killpg(server.pid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(server.pid, signal.SIGKILL)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
