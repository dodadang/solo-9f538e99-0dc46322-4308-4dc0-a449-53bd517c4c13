# 自测记录（交付前核对）

时间：2026-12-06。环境：Debian 12（Python 3.11.2），Linux 7.0.0-44-generic，
cgroup v2（`/sys/fs/cgroup` 类型 `cgroup2`，根 `cpu.max = 200000 100000`，
即 2 核配额；12 核亲和性）。沙箱内**无 docker/podman 二进制、cgroupfs 以只读
挂载、进程无 CAP_SYS_ADMIN、seccomp 禁止 unshare**，因此无法在本沙箱内执行
`docker compose` 或创建真实嵌套 cgroup；按“真实接口采样 + 接口级模拟场景 +
Compose 交付物静态核对”三层完成验证。

## 1. 单元/接口测试：24 passed

命令：`PYTHONPATH=<fastapi/uvicorn/httpx/pytest 安装目录> python3 -m pytest tests/ -q`

```
24 passed, 1 warning in 2.16s
```

覆盖：

- `tests/test_cgroup_reader.py`（8）：路径规范化与逐级链、`cpu.max` 解析
  （max / 核数折算 / 缺文件）、`cpu.stat` 解析、目录 inode 身份、同名重建
  inode 变化、`/proc/<pid>/stat` starttime 解析、`0::` 缺失与 PID 不存在错误；
- `tests/test_engine.py`（6）：仅祖先组限流的差值与定位、同名重建 inode
  不一致 → retest、配额变化、PID 回收（starttime 变化）、链深度变化、
  窗口无限流结论；
- `tests/test_api.py`（10）：`/healthz`（含 cgroup2 类型探测）、`/docs` 与
  OpenAPI、根路径重定向、参数校验 422、未知 PID 404、单次预览接口、
  HTTP 全链路祖先限流会话、等待窗口内重建 → retest、双会话并发不阻塞、
  取消会话。

## 2. 样例场景端到端（真实 uvicorn + 模拟 cgroup 文件接口）：20/20

命令：`python3 scripts/fixture_selftest.py --port 8013`
完整输出：`examples/demo-fixture-transcript.txt`（退出码 0）。

关键结果：

- 场景 1（仅祖先组限流）：1.2s 窗口内
  `/cgdoctor-demo-ancestor`（配额 `100000 100000`=1 核）`nr_throttled`
  差值 11，叶子 `.../worker`（`max`）差值 0，主限流级正确定位祖先，
  整组口径说明存在；会话 `completed`。
- 场景 2（同名组重建）：旧 app inode `29255558` → 同名重建后
  `29255569`，配额同为 `100000 100000`、同一 PID/starttime；
  S1 状态 `retest_required`，mismatch 仅含
  `group_identity_changed`（expected ino=旧，actual ino=新）；
  S2 复测 `completed`，新 app 窗口限流 9 次，报告 inode 为新值。
- 并发：2.5s 长会话等待 0.6s 后发起 0.5s 短会话，短会话先
  `completed`，此时长会话仍 `waiting_second_sample`，随后正常完成。
- 错误路径：不存在 PID → 404 `process_not_found`；间隔 0.01s（低于
  `SAMPLE_MIN_INTERVAL=0.2`）→ 422；`/openapi.json` 标题为
  `cgroup-doctor · cgroup v2 CPU 限流诊断`。

## 3. 真实内核采样（非模拟）

先以默认根启动服务：

```
PYTHONPATH=/tmp/pylibs python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
GET /healthz → cgroup_v2_root_detected=true, cgroup2_magic=true,
              cgroup_controllers="cpuset cpu io memory hugetlb pids rdma misc dmem"
GET /docs   → 200，页面含 Swagger UI；/openapi.json 正常
```

再执行 `python3 scripts/real_sampling_check.py --require-throttle --interval 8 --workers 6`
（脚本自行启动 `demo/burn_cpu.py --workers 6` 真实忙等负载并以其父进程真实
PID 发起诊断）。结果（存档 `examples/sample-report-real.json`）：

- 目标 PID 444，cgroup 链 `['/']`，根目录 inode 787110，
  `cpu.max=200000 100000`（2.0 核）；
- 样本 1 `nr_throttled=84`，样本 2 `nr_throttled=164` → **窗口新增 80 次**；
  `nr_periods` 差值 80，`throttled_period_ratio=1.0`，
  `throttled_usec` 差值 32,166,973；
- 会话 `completed`，结论正确生成中文逐级报告；
- 并发短会话（sleeper PID，2s 间隔）在主会话 8s 等待期间完成，主会话当时
  仍为 `waiting_second_sample`；
- 在此之前的手工探针也确认：5 个忙等进程运行 6s 后，宿主根 `cpu.stat`
  `nr_throttled` 由 0 增至 64、`throttled_usec` 增至 18,616,391，
  证明本环境内核限流计数真实可观测、本工具读取路径正确。

## 4. 交付物静态核对

- `python3 -m compileall app demo scripts tests`：通过；
- `bash -n scripts/host_demo.sh scripts/cleanup_demo_cgroups.sh`：通过；
- `docker-compose.yml`：PyYAML 解析通过，含 `cgroup-doctor`（端口 8000、
  只读挂载 `/sys/fs/cgroup:/host/sys/fs/cgroup:ro`、`/proc:/host/proc:ro`、
  `cgroupns: host`、healthcheck）与 `demo-lab`（`profiles: ["demo"]`、
  `privileged`、`pid: host`、`cgroupns: host`、rw cgroup 挂载、
  `depends_on: cgroup-doctor (service_healthy)`）；
- `demo/lab_scenario.py --help`：正常；其断言与 API 契约和
  `scripts/fixture_selftest.py` 完全同构。

## 5. 尚未在本沙箱执行的验收

- 真实 Docker Engine 上的 `docker compose up --build` 与
  `docker compose --profile demo run --rm demo-lab`（沙箱无 Docker 运行时）。
  代码路径已被第 2/3 节等价覆盖；在目标 Linux+cgroup v2 宿主上按 README
  第 2/3 节执行即可做最终验收。

---

# 追加交付：夜间批任务 CPU 容量试算（`POST /api/cpu-plan`）

时间：2026-12-06（同一会话内完成）。需求：值班员在 `/docs` 填各在线服务的
cgroup v2 叶组路径与保底毫核、批任务叶组路径；只读宿主配置，算出批任务最大
毫核与各组在逻辑 CPU 上的分摊；遵守 cpuset 白名单、每 CPU ≤1000 毫核、
逐级有限 `cpu.max` 向下取整后由子树申报组共享；保底排不下或读数缺失则说明
原因且不发放批额度；Docker Compose 启动、从 `/docs` 演示；自测共享核与
祖先限额。

## 6. 实现说明（改动清单）

新增：

- `app/planner.py`：纯只读试算核心。
  - `parse_cpu_list()` 解析 `cpuset.cpus.effective`（`0-3,6` 形式，严格校验）；
  - `quota_millicores()` 把 `cpu.max` 折算为毫核并**整数向下取整**
    `floor(quota_us*1000/period_us)`，`max` → 无限额；
  - `read_level_config()` / `read_group_config_view()` 采集叶组 cpuset 与
    叶子→根闭包链上每级 `cpu.max`，含路径越界防御（`..` 逃逸拒绝）；
  - `_Dinic` 整数最大流 + 下层界变换（超级源/汇可行性判定）+ 批额度二分，
    还原 `(组, CPU) -> 毫核` 矩阵；图结构：
    `S→各级配额节点（入边容量=该级 floor 毫核）→申报组枢纽→CPU 节点
    （仅连 cpuset 允许的 CPU）→T（容量 1000）`，另加 `T→S` 闭合边；
  - `evaluate_plan()` 编排：读数采集 → 阻塞原因（路径缺失/读数缺失/解析失败）
    → 显式必要条件预检（单组 cpuset 物理容量、各级限额 ≥ 子树在线保底和）
    → 仅保底可行性（含共享核碎片化的最大流裁决）→ 二分最大批额度 → 组装
    分组分摊、每 CPU 负载、每级限额占用/余量/binding 与中文原因/口径假设。
- `tests/test_planner.py`（41 个用例，含 24 组随机暴力 oracle 对拍与
  嵌套申报路径用例）与 `tests/test_planner_api.py`（5 个 HTTP 用例），
  合计新增 46 个。
- `scripts/plan_selftest.py`：临时假宿主 + 真实 uvicorn 的 6 场景 26 项断言；
  `scripts/real_plan_check.py`：对运行中服务做真实宿主试算并存档。
- `examples/plan-fixture-transcript.txt`、`examples/sample-plan-fixture.json`、
  `examples/plan-real-transcript.txt`、`examples/sample-plan-real.json`：证据。

修改：

- `app/schemas.py`：新增 `OnlineServiceInput`/`BatchTaskInput`/`CpuPlanRequest`
  （路径校验器、Pydantic 422、OpenAPI 示例）与 `CpuPlanView` 等响应模型；
- `app/main.py`：新增 `POST /api/cpu-plan`（线程池执行）与
  `GET /api/cgroup-groups/{cg_path:path}/config`，新增 OpenAPI 分组
  「CPU 容量试算」，标题/版本升为 1.1.0，接口说明加入试算流程；
- `app/config.py`：新增 `PLAN_CPU_CAP_MILLICORES`（默认 1000）；
- `tests/fakefs.py`：新增 `write_cpuset()` 辅助；
- `Makefile`：新增 `plan-fixture`、`plan-demo`、`plan-real` 目标；
- `docker-compose.yml`：新增 `plan-lab`（`--profile plan`，镜像内运行
  `scripts/plan_selftest.py`，无需宿主挂载/特权）；
- `README.md`：新增第 4 节「夜间批任务前的 CPU 容量试算」（口径、/docs 步骤、
  算例表、实测、命令），API/配置/目录/状态/FAQ 同步更新并重新编号。

关键语义决策（与需求逐条对应）：

1. 在线组按**保底值精确分摊**（求解器下层界 lower=upper=保底），不超额占用，
   从而把剩余资源全部留给批任务；这是“在线分摊可以重排、保底必须满足”的
   最有利且确定性的解释。
2. 阻塞分两类且 HTTP 均为 200 + `status=blocked`（格式错误仍 422）：
   读数/路径问题（`group_path_missing`、`cpuset_reading_unavailable`、
   `cpu_max_reading_unavailable`、`ancestor_cpu_max_unreadable`）与
   保底不可行（`guarantee_exceeds_cpuset_capacity`、
   `ancestor_quota_below_guarantees`、`guarantee_placement_infeasible`）；
   阻塞时 `batch_max_millicores=0 / granted=false`。
3. 链上每一级 `cpu.max` 都要求可读（真实 cgroup v2 目录均提供该文件）；
   某级缺失即无法核实祖先限额，按“必要读数拿不到”保守阻塞。
4. 试算为配置口径：只计申报组，不扣减未申报组/实时 `cpu.stat` 占用（已在
   响应 `assumptions` 与 README/本文档显式声明）。

## 7. 自测与实测结果（本沙箱真实执行）

环境与第 1 节相同（Debian 12 / Python 3.11.2 / Linux 7.0 内核 / cgroup2fs；
`/sys/fs/cgroup` 只读挂载、无 docker/podman、无 docker.sock、无 sudo、
cgroup 命名空间内根下无子目录；依赖安装在 `/tmp/pylibs`）。

1. **全量 pytest：70 passed**（命令
   `PYTHONPATH=/tmp/pylibs python3 -m pytest tests/ -q`；用用户站点依赖时
   直接 `make test` 同样为 70 passed）：
   原 24 个诊断用例无回归；新增 46 个试算用例全过。其中
   `test_solver_matches_brute_force_oracle[seed=0..23]` 在小规模随机树上
   用独立暴力枚举（逐组 CPU 向量 × 每 CPU 1000→测试用小容量、逐级配额）
   核对求解器批额度=枚举全局最优；`assert_matrix_constraints` 对每个 granted
   结果独立复核 cpuset 归属、每 CPU ≤ 容量、逐级限额、总量守恒与 binding。
   共享核专项：`test_shared_cpus_rearrangement...`（a=1800/b=200 共享
   CPU0-1 → batch=2000 落 CPU2-3）、`test_shared_core_fragmentation...`
   （钉死 CPU1 致保底不可行 → blocked）、`test_shared_cpu_capacity_simple...`
   （600+600/2CPU → batch=800）；祖先限额专项：`test_ancestor_quota_shared...`
   （3000 共享 → 1000）、`test_ancestor_quota_floor...`（333 floor → 33）、
   `test_root_quota_binds...`（根 1500 跨分支绑定 → 500）、
   `test_intermediate_quota_binds...`（/prod 2000 → 800）、
   `test_ancestor_quota_cannot_cover_guarantees`（阻塞）。
2. **试算 fixture 端到端：26/26 PASS**
   （`PYTHONPATH=/tmp/pylibs python3 scripts/plan_selftest.py --port 8012`，
   退出码 0；完整输出 `examples/plan-fixture-transcript.txt`）。真实 uvicorn
   + HTTP 验证 `/docs` 200（含 swagger 字样）、`/openapi.json` 含
   `/api/cpu-plan`；场景 A 响应存档 `examples/sample-plan-fixture.json`。
   关键输出：场景 A `batch_max=1000`，`/core` quota=3000 used=3000
   remaining=0 binding=true，cpu1=order 200 + batch 800；场景 B
   `batch=2000` 且仅 cpu2/cpu3 各 1000，cpu0/cpu1 各 1000；场景 C
   `batch=33`；D/E/F 分别以对应 code blocked、批额度 0；配置接口链
   `/core/order → /core → /` 与折算 3000 正确。
3. **真实宿主只读实测**：以 Dockerfile 相同命令
   `PYTHONPATH=/tmp/pylibs python3 -m uvicorn app.main:app --host 127.0.0.1
   --port 8000` 启动（`CGROUP_ROOT` 默认 `/sys/fs/cgroup`），
   `/healthz` 显示 `cgroup_v2_root_detected=true, cgroup2_magic=true,
   cgroup_controllers="cpuset cpu io memory hugetlb pids rdma misc dmem"`，
   根读数 `cpu.max=200000 100000`（2000 毫核）、
   `cpuset.cpus.effective=0-11`。执行
   `python3 scripts/real_plan_check.py --online /=1000 --online /=600
   --batch /`（记录 `examples/plan-real-transcript.txt`、响应
   `examples/sample-plan-real.json`）：**granted，batch_max=400**，
   根级 binding；矩阵 online-0→cpu0=1000、online-1→cpu1=600、
   batch→cpu1=400（cpu1 共享合计 1000）。另用 curl 提交保底 3000：
   **blocked / ancestor_quota_below_guarantees**（2000<3000）。
   `GET /docs` → 200；`/openapi.json` 标题为
   “cgroup-doctor · cgroup v2 CPU 限流诊断与容量试算” 1.1.0，
   tags 含「CPU 容量试算」。
4. **回归与静态核对**：原诊断 fixture `scripts/fixture_selftest.py --port
   8011` 仍 **20/20 通过**（退出码 0）；`python3 -m compileall app demo
   scripts tests` 通过；`bash -n scripts/host_demo.sh
   scripts/cleanup_demo_cgroups.sh` 通过；`docker-compose.yml` 经 PyYAML
   解析，含 `cgroup-doctor`（8000、只读挂载、`CGROUP_ROOT=/host/sys/fs/cgroup`、
   healthcheck）、`demo-lab`（profile demo）、`plan-lab`（profile plan，
   command=`python scripts/plan_selftest.py --port 8012`）。
   另用独立 Docker Compose **v2.32.4** 二进制执行 `compose config` 实解析：
   `--profile plan config` 与 `--profile demo config` 均退出码 0，渲染出的
   `plan-lab` 含 build context、`command=[python, scripts/plan_selftest.py,
   --port, 8012]`、profile 与网络；默认 `config` 只渲染无 profile 的
   `cgroup-doctor`（profile 服务按设计隐藏）。注：该独立插件二进制直接运行时
   的内置 schema 对既有 `cgroupns: host` 键报 “Additional property cgroupns
   is not allowed”（最小复现同样报错，属脱离 docker CLI 运行独立插件的
   schema 怪癖；`cgroupns` 是 Compose v2/Compose Spec 合法键，文件头要求
   Docker Engine 20.10+/Compose v2，真实 `docker compose` 不受影响）；在去掉
   该既有键的临时副本上 `config` 全部通过。

## 8. 待补事项（如实记录）

- **未能在本沙箱执行 `docker compose up --build`**：环境无 docker/podman
  二进制、无 `/var/run/docker.sock`、无 sudo、cgroupfs 只读。Docker 路径的
  代码与镜像（Dockerfile 已 COPY `app/ scripts/`，依赖含 fastapi/uvicorn/
  pydantic）由本机同命令 uvicorn + 两个 fixture 端到端脚本等价覆盖；在真实
  Docker 宿主上需执行：
  `docker compose up --build -d cgroup-doctor`，浏览器开 `/docs` 用真实
  叶组路径试算；`docker compose --profile plan run --rm plan-lab`
  （预期 26/26）；`docker compose --profile demo run --rm demo-lab`
  （预期两个诊断场景 PASS）。
- 真实宿主上的多叶组层级（本沙箱 cgroup 命名空间根下无子目录）尚未用真实
  嵌套路径验证；fixture 树已按真实文件格式构造并覆盖嵌套闭包/祖先共享，
  但真实 systemd/Docker cgroup 中 `cpuset.cpus.effective` 与控制器可用性
  仍建议在目标宿主跑一次 `scripts/real_plan_check.py --online <真实路径>=...`。
- 试算未扣减未申报组的实时用量；如需“现网余量”口径，需引入 cpu.stat
  速率/快照或读取各声明组当前占用（后续扩展点，README §9 已列）。
- 求解器为精确整数流，当前规模（≤64 申报组、常规 CPU 数）毫秒级；超大
  机器（数百 CPU）+ 大量组时可加网络压缩或缓存，暂不需要。
- 未做 git 提交（用户未要求）；工作区改动含新增/修改文件，交付前请按
  团队流程 `git add` 并提交。
