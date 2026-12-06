# cgroup-doctor · Linux cgroup v2 CPU 限流逐级诊断与夜间容量试算

容器响应变慢时，值班员需要回答一个问题：**目标进程所在 cgroup 链上，到底是哪一级
的 CPU 配额触发了内核限流？**

夜间加跑批任务前，值班员还需要回答另一个问题：**在线服务的保底留足后，批任务
最多还能拿到多少 CPU、各组该怎么摊到逻辑 CPU 上？**

本项目用 FastAPI 实现一个 cgroup v2 只读工具，提供两组能力，入口都是中文
Swagger UI（`/docs`）：

1. **限流逐级诊断**（`POST /api/diagnostics`）：在 Swagger UI 中填入**宿主 PID**
   和**采样间隔**发起实测，服务立即采集第 1 次样本，等待间隔后自动采集第 2 次
   样本，沿进程所在组**自叶子向根逐级**返回内核提供的 `cpu.max` 配额、
   `cpu.stat.nr_throttled` 窗口差值与每级组身份（inode），并做一致性校验
   （同名组重建会返回 `retest_required`）。
2. **CPU 容量试算**（`POST /api/cpu-plan`，见 [第 4 节](#4-夜间批任务前的-cpu-容量试算-docs-填表)）：
   在 `/docs` 填入各在线服务的**叶组路径 + 保底毫核**与批任务叶组路径，服务只读
   宿主 `cpuset.cpus.effective` 与链上各级 `cpu.max`，算出批任务**最大可用毫核**
   与**各组在逻辑 CPU 上的整数分摊**；保底排不下或读数缺失时给出原因且不发放额度。

> 口径提醒：cgroup v2 的 `cpu.stat` 由内核按 cgroup 层级递归维护，**祖先组的
> `nr_throttled` 是整组统计**——包含该组下所有子组与全部进程，不只目标 PID。
> 诊断报告中每一级都带 `count_scope=cgroup_whole_group` 与中文说明。

---

## 1. 工作流程

```
值班员在 /docs 填 pid + interval_seconds
        │
        ▼
POST /api/diagnostics
   ├─ 立即采样 #1：/proc/<宿主pid>/{stat,cgroup} + 逐级 cpu.max/cpu.stat + 目录 inode
   └─ 创建独立 asyncio 会话，后台 asyncio.sleep(interval)
        │
        │  等待期间事件循环照常服务其他请求（可并发发起任意多个诊断）
        ▼
   采样 #2（同样的逐级读取）
        │
        ▼
   一致性比对（进程 / 所属组 / 每级身份 inode / 每级配额 / 链深度 / 计数单调性）
        │
        ├─ 全部一致 → status=completed：逐级差值 + 限流定位 + 处置建议
        └─ 任一不一致 → status=retest_required：mismatches 明细 + 重测建议
```

轮询 `GET /api/diagnostics/{session_id}` 即可拿到进度与报告；`GET /api/diagnostics`
列出最近会话；`POST /api/diagnostics/{id}/cancel` 可取消等待中的会话。

另有只读预览接口 `GET /api/pids/{pid}/cgroup-tree`，发起双采样前可先确认 PID 归属
与当前配额/计数。

---

## 2. 快速开始（Docker Compose）

要求宿主机使用 **cgroup v2 统一层级**：

```bash
stat -fc %T /sys/fs/cgroup        # 输出 cgroup2fs
```

> cgroup v1/混合层级不在支持范围：接口只认 `/proc/<pid>/cgroup` 中的 `0::` 条目，
> 缺失时返回 409 `cgroup_v2_missing`。

启动服务：

```bash
docker compose up --build -d cgroup-doctor
docker compose ps
curl -s http://localhost:8000/healthz | python3 -m json.tool
```

打开 **http://localhost:8000/docs**：

1. 先在宿主机确认目标进程的**宿主 PID**，例如：
   ```bash
   ps -ef | grep <容器内进程名>
   cat /proc/<PID>/cgroup        # 应看到 0::/... 形式的 cgroup v2 路径
   ```
2. 在 `POST /api/diagnostics` 的 “Try it out” 中填入：
   ```json
   { "pid": 12345, "interval_seconds": 8.0, "note": "订单容器变慢" }
   ```
   （`interval_seconds` 建议 5~15 秒；服务端默认允许 1~300 秒，可用环境变量调整。）
3. Execute 后拿到 `session_id`，用 `GET /api/diagnostics/{session_id}` 轮询
   （在 /docs 里直接 Execute 即可），直到 `status` 变为：
   - `completed`：查看 `report.levels`（叶子在前）与 `report.summary`；
   - `retest_required`：按 `report.mismatches[].message` 核对变化后重新发起会话。

部署拓扑（见 `docker-compose.yml`）：

- `cgroup-doctor` 服务以非 root 用户运行，`cgroupns: host`，并只读挂载
  宿主 `/sys/fs/cgroup → /host/sys/fs/cgroup` 与宿主 `/proc → /host/proc`，
  通过 `CGROUP_ROOT` / `PROC_ROOT` 指向挂载点——因此 /docs 里填的就是**宿主 PID**，
  读到的 cgroup 路径与宿主 cgroup 根一一对应；
- 端口映射 `8000:8000`，带 `/healthz` 健康检查。

停止：`docker compose down`。

---

## 3. 样例演示（两个规定场景）

一键运行内置演示（特权 `demo-lab` 容器会在宿主 cgroup v2 上**真实创建层级、
制造限流、重建同名组**，并通过 compose 网络调用 API 自动断言）：

```bash
docker compose up --build -d cgroup-doctor      # 若已启动可省略
docker compose --profile demo run --rm demo-lab
```

演示结束自动清理 `cgdoctor-demo-*` cgroup；退出码 0 表示全部断言通过。

### 场景 A：仅祖先组限流

```
/sys/fs/cgroup/cgdoctor-demo-ancestor/            cpu.max = 100000 100000  (1 核)
/sys/fs/cgroup/cgdoctor-demo-ancestor/worker/     cpu.max = max 100000      (不限额)
        └─ demo/burn_cpu.py --workers 4 运行在 worker 组
```

4 个忙等进程的需求超过祖先组 1 核配额，而叶子组没有配额。预期 API 报告：

- 会话 `completed`，两次采样身份/配额全部一致；
- `worker`（depth=0，进程所在组）`throttle_count = 0`；
- `cgdoctor-demo-ancestor`（depth=1，祖先组）`throttle_count > 0`，
  `primary_level` 指向祖先；
- 报告明确写出“限流由祖先组配额触发，祖先计数为整组口径”；
- 演示脚本还会直接读内核 `cpu.stat` 做交叉验证（祖先 `nr_throttled` 真实增长）。

这正是值班场景的核心结论：**只看容器自身 cgroup 会漏掉祖先/上层 slice 的配额。**

### 场景 B：同名组重建

```
cgdoctor-demo-rebuild/app/   第一次：inode=X，cpu.max=100000 100000，目标进程 P 在内
```

第一个诊断会话（间隔 8s）的两次采样之间，演示脚本执行：

1. 把进程树迁移到临时组 `hold`；
2. 删除旧 `app`；
3. 用**相同名字**重建 `app`（新 inode=Y），写回**完全相同**的 `cpu.max`；
4. 把**同一个进程**（PID 与 starttime 均不变）移回新 `app`。

预期：

- S1 返回 `status=retest_required`，mismatches 含
  `group_identity_changed`：`(path=/cgdoctor-demo-rebuild/app, ino X → Y)`；
- **不**报 `process_identity_changed`、**不**报 `quota_changed`——证明 inode
  身份校验能识破“同名组重建”这一路径名陷阱；
- 随后对重建后的新组发起 S2 复测（间隔 4s），得到 `completed` 且新 app 级
  `throttle_count > 0`，即“按提示重测后拿到有效诊断”。

> 裸机（root + cgroup v2、已装依赖）也可运行等价脚本：
> `sudo bash scripts/host_demo.sh`（自动起本地 uvicorn 并运行 `demo/lab_scenario.py`）；
> 遗留组可用 `sudo bash scripts/cleanup_demo_cgroups.sh` 清理。

---

## 4. 夜间批任务前的 CPU 容量试算（`/docs` 填表）

夜间加跑批任务前，值班员先给在线服务留足 CPU：在 `/docs` 的 **CPU 容量试算**
分组中，为每个在线服务填写 cgroup v2 **叶组路径**与**保底毫核**，再填写批任务的
**叶组路径**。服务按宿主配置算出批任务可用的**最大毫核数**，并给出**各组在逻辑
CPU 上的分摊**。

### 4.1 试算口径（与值班规则逐条对应）

1. **cpuset 约束**：每组只能使用其 `cpuset.cpus.effective` 列出的逻辑 CPU
   （叶组的 effective cpuset 已是内核综合祖先 cpuset 后的结果）；
2. **每 CPU 容量**：每个逻辑 CPU 上所有申报组分摊的毫核合计 ≤ **1000**；
3. **祖先限额共享**：层级链上每一级**有限**的 `cpu.max` 折算为毫核后**向下取整**
   （`floor(quota_us / period_us × 1000)`，全程整数运算），该额度由**该组及其
   后代中的申报组**共享；根级 `cpu.max` 即全部申报组的总配额；
4. **保底与重排**：在线服务的分摊位置可在其 cpuset 内任意重排，但每个在线组的
   合计必须恰好满足保底（求解器按保底值精确分摊，把多余容量留给批任务）；
5. **拒绝发放的条件**：保底在上述联合约束下排不下，或必要读数拿不到
   （组目录不存在、叶组 `cpuset.cpus.effective` 缺失/不可解析、链上某级
   `cpu.max` 缺失/不可解析），接口返回 `status=blocked` 与逐条中文原因，
   `batch_max_millicores=0`，**暂不给批任务额度**。

求解实现见 `app/planner.py`：把问题建成带下层界的整数最大流网络
（配额树边容量 = 各级 floor 毫核；组→CPU 边受 cpuset 连通性约束；CPU→汇边
容量 1000），对候选批额度用 Dinic + 超级源/汇做精确可行性判定，再对批额度
二分求全局最大值，最后从边流量还原整数分摊矩阵。所有容量为整数，分摊即整数毫核；
`tests/test_planner.py` 中另有 24 组随机小例与暴力枚举 oracle 对拍验证最优性。

> **口径边界**：试算只读宿主配置，不采集 `cpu.stat` 实时占用，且限额只在本次
> 申报的组之间共享；未申报的其他 cgroup/进程的实际占用不扣减。这是配置口径的
> 容量规划（“留足保底后还能给批多少”），不是运行时调度承诺；后续可叠加实时
> 用量扣减（见 [第 9 节](#9-实现状态与验证说明) 待补）。

### 4.2 在 `/docs` 中的操作步骤

1. （可选）先调用 `GET /api/cgroup-groups/{cg_path:path}/config` 核对路径读数：
   返回叶组 `cpuset.cpus.effective` 解析出的 CPU 列表、叶组 `cpu.max` 折算值，
   以及叶子→根链上每一级的 `cpu.max` 原始值与 floor 毫核；
2. 打开 `POST /api/cpu-plan` → **Try it out**，请求体示例（也是 OpenAPI 内置示例）：

   ```json
   {
     "online_services": [
       {"path": "/prod/order", "guaranteed_millicores": 1200},
       {"path": "/prod/pay", "guaranteed_millicores": 800}
     ],
     "batch": {"path": "/prod/batch"},
     "note": "夜间加跑批任务前容量试算"
   }
   ```

   路径填 cgroup v2 相对根的路径（Compose 部署中即宿主 `/sys/fs/cgroup` 下的
   相对路径）；`guaranteed_millicores` 为正整数毫核（2 核保底填 2000）。
   路径含 `..`、保底 ≤ 0、在线列表为空等会被 Pydantic 校验返回 422。
3. **Execute** 后阅读 `CpuPlanView`：
   - `status="granted"`：`batch_max_millicores` 即批任务最大可用毫核；
     `groups[].allocations[]` 是每组在各逻辑 CPU 上的非零整数分摊
     （`group_id` 为 `online-0`/`online-1`/…/`batch`）；
     `cpu_loads[]` 给出每个逻辑 CPU 的 `used/capacity/free` 与利用率；
     `quota_levels[]` 给出闭包链每级限额的折算值、子树申报组、
     `used/remaining` 与 `binding`（是否占满的瓶颈级）；
   - `status="blocked"`：HTTP 仍为 200（试算本身成功执行），按 `reasons[]`
     的 `code/message` 调整保底、cpuset 或路径后重新 Execute。

### 4.3 固定算例与实测结果

`scripts/plan_selftest.py` 在临时假宿主上构造可手算核对的场景，启动**真实
uvicorn** 走 HTTP 断言 **26/26 通过**（输出存档
`examples/plan-fixture-transcript.txt`，主场景响应存档
`examples/sample-plan-fixture.json`）：

| 场景 | 宿主配置（毫核/CPU） | 在线保底 | 批任务最大 | 关键核对 |
|---|---|---|---|---|
| A 祖先限额共享 | `/core` `cpu.max=3000`，cpuset `0-7`；order 仅 `0-3`、pay 仅 `4-7`、batch `0-7` | 1200 + 800 | **1000** | `/core` used=3000、remaining=0、`binding=true`；cpu1 由 order 200 + batch 800 共享到 1000 |
| B 共享核重排 | `/shared` 下 a/b 均 cpuset `0-1`，batch cpuset `0-3`，无有限配额 | 1800 + 200 | **2000** | 在线把 CPU0/1 各占满 1000；batch 2000 全落在空闲 CPU2/3 |
| C 逐级向下取整 | `/edge` `cpu.max="100000 300000"` → floor(333.33)=**333** | 300 | **33** | `/edge` 折算 333、占满 |
| D 路径缺失 | 申报 `/no/such/online` | 500 | 0（blocked） | `group_path_missing` |
| E 共享核碎片化 | `/frag`：a cpuset `0-1` 保底 1500，b cpuset `1` 保底 1000 | 1500+1000 | 0（blocked） | `guarantee_placement_infeasible`（b 钉死 CPU1，a 无法排下） |
| F 读数缺失 | `/noread/ox` 有 cpu.max 但无 `cpuset.cpus.effective` | 500 | 0（blocked） | `cpuset_reading_unavailable` |

另有 **24 个随机小例与暴力枚举 oracle 对拍**（`tests/test_planner.py` 的
`test_solver_matches_brute_force_oracle`），求解器给出的批任务最大值与枚举
全局最优逐一相等；全部 70 个 pytest 用例通过。

**真实宿主只读实测**（本交付环境：cgroup v2 根 `/sys/fs/cgroup`，
`cpu.max="200000 100000"` → 2000 毫核，`cpuset.cpus.effective="0-11"`，
沙箱 cgroup 命名空间内根下无子组目录，故三条申报路径均填 `/`；服务以与
Dockerfile 相同的 `uvicorn app.main:app` 命令启动）：

```
在线申报：/ 保底 1000；/ 保底 600；批任务：/
→ status=granted，batch_max_millicores=400（根级 2000 限额 binding）
  online-0: cpu0=1000
  online-1: cpu1=600
  batch   : cpu1=400        # 与 online-1 共享 cpu1，合计恰好 1000
```

记录见 `examples/plan-real-transcript.txt` 与 `examples/sample-plan-real.json`；
对同一真实根提交保底 3000 的请求则返回 `blocked / ancestor_quota_below_guarantees`
（2000 < 3000），批额度 0。

### 4.4 启动与自测命令

```bash
# 推荐：Docker Compose 启动（新端点随 cgroup-doctor 镜像一起提供）
docker compose up --build -d cgroup-doctor
# 浏览器打开 http://localhost:8000/docs → CPU 容量试算
# 容器内运行试算自测（plan-lab profile，自带假 cgroup，无需宿主挂载/特权）
docker compose --profile plan run --rm plan-lab

# 或本机直接运行（pip install -r requirements.txt 后）
CGROUP_ROOT=/sys/fs/cgroup uvicorn app.main:app --host 0.0.0.0 --port 8000

# 无 Docker 的端到端自测（临时假 cgroup + 真实 uvicorn，26 项断言）
make plan-fixture
# 对已在 8000 运行的服务做真实宿主配置试算并存档
python3 scripts/real_plan_check.py --online /prod/order=1200 --online /prod/pay=800 \
    --batch /prod/batch --out examples/sample-plan-real.json
```

Compose 中 `cgroup-doctor` 以只读方式挂载宿主 `/sys/fs/cgroup →
/host/sys/fs/cgroup` 与 `/proc → /host/proc`，并设置
`CGROUP_ROOT=/host/sys/fs/cgroup`；试算接口与诊断接口一样**严格只读**，
不会创建或修改任何 cgroup。

---

## 5. 不依赖 Docker 的自测

本仓库自带多层自动化验证（开发/CI 可用）：

```bash
make install          # 或 pip install -r requirements-dev.txt
make test             # 70 个 pytest：诊断读取/引擎/API（24）+ 容量试算解析/求解/API（46）
make demo-fixture     # 临时假 cgroup/proc + 真实 uvicorn，HTTP 跑通诊断两个场景（20 项断言）
make plan-fixture     # 临时假 cgroup + 真实 uvicorn，HTTP 跑通容量试算 6 类场景（26 项断言）
make real-check       # 对已在 8000 运行的服务做真实内核采样（启动 6 worker 烧负载）
```

- `scripts/fixture_selftest.py` 用临时目录模拟 cgroup v2 文件接口与 `/proc`，
  后台线程模拟内核推进 `cpu.stat`，并真实执行同名重建，然后启动真实 uvicorn、
  经 HTTP 验证两个诊断场景与并发；完整输出见 `examples/demo-fixture-transcript.txt`。
- `scripts/plan_selftest.py` 用临时目录构造完整假宿主层级（每级 `cpu.max` 与
  叶组 `cpuset.cpus.effective`），启动真实 uvicorn 经 HTTP 验证祖先限额共享、
  共享核重排、向下取整、路径缺失/读数缺失/碎片化阻塞与配置核对接口；
  输出见 `examples/plan-fixture-transcript.txt`，样例响应见
  `examples/sample-plan-fixture.json`。
- `scripts/real_plan_check.py` 对已运行服务发起一次真实宿主配置试算并存档
  （本环境实测记录见 `examples/plan-real-transcript.txt`、
  `examples/sample-plan-real.json`）。
- `scripts/real_sampling_check.py` 启动真实 `demo/burn_cpu.py`，对真实宿主 PID
  发起诊断。本仓库交付环境中的实测结果（根组 `cpu.max=200000/100000` 即 2 核、
  6 个忙等 worker）：8 秒窗口内根级 `nr_throttled` 差值 **80**、
  `nr_periods` 差值 80、限流周期占比 1.0，报告存档于
  `examples/sample-report-real.json`。

> 注：本交付沙箱内无 Docker 运行时且 cgroupfs 只读，`docker compose` 路径做了
> YAML 解析与 Compose v2 `config` 实解析核对，容器内等价验证由上述 fixture 脚本
> （同一镜像代码、同一 FastAPI 应用与 HTTP 契约）覆盖；真实 Docker 宿主的最终
> 验收步骤见 `docs/SELFTEST.md` 第 7、8 节。

---

## 6. API 速览

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/docs` | Swagger UI（诊断与容量试算的主要操作入口） |
| `GET` | `/openapi.json` | OpenAPI 描述 |
| `GET` | `/healthz` | 健康检查 + cgroup v2 根探测（控制器/文件系统类型） |
| `POST` | `/api/cpu-plan` | **CPU 容量试算**：在线保底 + 批任务叶组 → 批最大毫核与逐 CPU 分摊 |
| `GET` | `/api/cgroup-groups/{cg_path:path}/config` | 核对某叶组 cpuset 与链上各级 cpu.max 折算 |
| `GET` | `/api/pids/{pid}/cgroup-tree` | 单次预览链上各级配额与当前计数 |
| `POST` | `/api/diagnostics` | 创建双采样会话 `{pid, interval_seconds, note?}`，返回 201 与样本 1 |
| `GET` | `/api/diagnostics` | 最近会话列表 |
| `GET` | `/api/diagnostics/{id}` | 会话状态 + 样本 1/2 + 报告 |
| `POST` | `/api/diagnostics/{id}/cancel` | 取消等待中的会话 |

会话状态机：`waiting_second_sample → completed | retest_required | failed | cancelled`。

`report.mismatches[].code` 取值：

| code | 含义 |
|---|---|
| `process_identity_changed` | 两次采样 PID 相同但 `starttime` 不同（PID 回收/进程重建） |
| `process_identity_unreadable` | 无法解析 starttime，身份无法确认 |
| `second_sample_failed` | 第 2 次采样时 PID/cgroup 已不可读（进程窗口内消失） |
| `hierarchy_depth_changed` | cgroup 链级数变化（进程被迁移/层级重建） |
| `group_path_changed` | 同深度级别的路径发生变化 |
| `group_identity_changed` | 某级 `(dev, ino)` 变化（**同名组重建**的核心信号） |
| `group_identity_unreadable` | 组目录 stat 失败 |
| `quota_changed` | 某级 `cpu.max` 原始内容变化 |
| `counter_regression` | 同一身份下计数差值为负（数据异常/重建） |

`report.levels[]` 为叶子→根顺序，关键字段：`depth`、`role`
（`process_group`/`ancestor`/`root`）、`path`、`dev/ino`、`quota`
（`raw/quota_us/period_us/effective_cpus/unlimited`）、
`counters_first/second`、`delta`、`throttle_count`（= `delta.nr_throttled`，
即新增限流次数）、`throttled_period_ratio`、`throttled_in_window`、
`count_scope`、`accounting_note`。

---

## 7. 配置项（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `CGROUP_ROOT` | `/sys/fs/cgroup` | cgroup v2 根目录；Compose 中为 `/host/sys/fs/cgroup`（试算与诊断共用） |
| `PROC_ROOT` | `/proc` | proc 根目录；Compose 中为 `/host/proc` |
| `SAMPLE_MIN_INTERVAL` | `1` | 允许的最小采样间隔（秒） |
| `SAMPLE_MAX_INTERVAL` | `300` | 允许的最大采样间隔（秒） |
| `SESSION_TTL_SECONDS` | `1800` | 已结束会话在内存中的保留时间 |
| `MAX_SESSIONS` | `64` | 同时保留的会话上限 |
| `PLAN_CPU_CAP_MILLICORES` | `1000` | 每个逻辑 CPU 的合计毫核上限（任务口径固定 1000，一般无需修改） |

服务无状态（诊断会话保存在进程内存），重启后会话清空；诊断与容量试算都只读
宿主文件系统，不修改任何 cgroup（试算不写 `cpu.max`/`cpuset`，也不移动进程）。

---

## 8. 目录结构

```
.
├── app/                    # FastAPI 服务
│   ├── main.py             # 路由、/docs、应用工厂（含 /api/cpu-plan）
│   ├── config.py           # 环境变量配置（含 PLAN_CPU_CAP_MILLICORES）
│   ├── schemas.py          # Pydantic 模型（OpenAPI 来源，含试算请求/响应）
│   ├── planner.py          # CPU 容量试算：cpuset/cpu.max 解析、下层界最大流、二分求批额度
│   ├── cgroup.py           # cgroup v2 读取：链/身份 inode/cpu.max/cpu.stat
│   ├── procfs.py           # /proc/<pid> 身份与 0:: cgroup 路径
│   ├── sampler.py           # 单次完整采样
│   ├── engine.py           # 双采样比对、mismatch、限流定位与中文结论
│   └── sessions.py         # 异步会话管理器（并发、TTL、取消）
├── demo/
│   ├── burn_cpu.py         # 标准库 CPU 忙等负载（可自移入指定 cgroup）
│   └── lab_scenario.py     # Docker/裸机样例演示编排与断言（两个诊断场景）
├── scripts/
│   ├── host_demo.sh              # 裸机 root 一键演示
│   ├── cleanup_demo_cgroups.sh    # 清理 cgdoctor-demo-* 组
│   ├── fixture_selftest.py       # 诊断假 cgroup 端到端自测（20 项断言）
│   ├── plan_selftest.py          # 容量试算假宿主端到端自测（26 项断言）
│   ├── real_plan_check.py        # 真实宿主配置试算客户端（只读、存档）
│   └── real_sampling_check.py    # 真实内核采样自检
├── tests/                  # pytest 套件（70 项：诊断 24 + 试算 46）
│   ├── test_planner.py     # 解析/共享核/祖先限额/阻塞/暴力 oracle（含 24 随机对拍）
│   └── test_planner_api.py # /api/cpu-plan 与配置核对接口的 HTTP 测试
├── examples/               # 真实报告、fixture 样例与演示记录
│   ├── plan-fixture-transcript.txt / sample-plan-fixture.json   # 试算 fixture 证据
│   └── plan-real-transcript.txt / sample-plan-real.json         # 真实宿主试算证据
├── docs/SELFTEST.md        # 自测记录（实现、实测与待补事项）
├── Dockerfile
├── docker-compose.yml      # cgroup-doctor + profile=demo 的 demo-lab + profile=plan 的 plan-lab
├── requirements.txt / requirements-dev.txt
└── Makefile
```

---

## 9. 实现状态与验证说明

### 已实现

**限流诊断（既有能力）**

- FastAPI 服务与中文 Swagger `/docs`（含字段说明、默认间隔、示例）、`/redoc`、
  `/openapi.json`、`/healthz`；
- 按宿主 PID（`PROC_ROOT` 可指向宿主 proc 挂载）解析进程身份与 cgroup v2 路径，
  沿链叶子→根逐级读取 `cpu.max` 配额（含核数折算）与 `cpu.stat`
  （`nr_throttled`/`nr_periods`/`throttled_usec` 等差值），并附带
  `cpu.stat.local`（若内核提供）；
- 双采样异步会话：创建即取样本 1，后台间隔后取样本 2；会话互相独立、文件 IO
  走线程池，等待期间可并发发起其他诊断；支持列表、轮询、取消、TTL 清理；
- 五类一致性校验（进程身份、所属组、每级路径/inode 身份、每级配额、链深度/计数
  单调性），任一不符返回 `retest_required` 与结构化 mismatch 和重测建议；
- 限流定位结论：标出所有窗口内新增限流的级别、主限流级（限流次数最多），并对
  “仅祖先组限流”给出专门的中文解释；每一级标注整组统计口径。

**CPU 容量试算（本次新增）**

- `POST /api/cpu-plan`：请求体在 `/docs` 中即填“在线服务叶组路径 + 保底毫核”
  列表与批任务叶组路径；响应给出 `granted/blocked` 结论、批任务最大毫核、
  每组逐 CPU 整数分摊、每 CPU 负载、每级 cpu.max 折算/共享占用/瓶颈级与
  逐条中文原因；路径与保底经 Pydantic 校验（422）；
- `GET /api/cgroup-groups/{path}/config`：填表前只读核对叶组
  `cpuset.cpus.effective` 与叶子→根链上每级 `cpu.max` 的 floor 毫核；
- 口径严格实现任务规则：cpuset 白名单、每 CPU 1000 毫核、各级有限 cpu.max
  整数向下取整后由子树申报组共享、在线保底精确满足且摆放可重排；
- 求解器为自包含 Dinic 下层界最大流 + 批额度二分（无外部求解器依赖），
  整数容量保证整数分摊；读数缺失/保底不可行时结构化阻塞且批额度为 0；
- Docker Compose 新增 `plan-lab`（`--profile plan`）容器内自测；
  `cgroup-doctor` 服务无需改动挂载即同时提供新端点。

**演示与测试**

- 诊断两个样例演示的完整自动化：仅祖先组限流（含内核原始计数交叉验证）、同名组重建
  （同路径同配额、inode X→Y、进程身份不变，S1 提示重测 + S2 复测成功）；
- 容量试算 6 类场景的 fixture 端到端自测（26 项 HTTP 断言）与真实宿主只读实测；
- 测试与自测：**70 个 pytest 用例**（新增 46）、fixture 端到端 20 + 26 项断言、
  真实内核采样自检、24 组随机例暴力 oracle 对拍、shell/YAML/Python 语法校验。

### 已验证（在交付沙箱内真实执行）

- `PYTHONPATH=/tmp/pylibs python3 -m pytest tests/ -q`（或直接 `make test`）：
  **70 passed**
  （既有 24 + 新增试算 46；新增含 24 组随机暴力对拍与嵌套申报路径用例）；
- `scripts/plan_selftest.py`（真实 uvicorn + HTTP + 完整假宿主层级）：
  **26/26 通过**，输出 `examples/plan-fixture-transcript.txt`，样例响应
  `examples/sample-plan-fixture.json`；手算场景 A/B/C 的批额度分别为
  1000 / 2000 / 33，与断言一致；
- `scripts/real_plan_check.py` 对本机真实 cgroup v2 根
  （`cpu.max=200000 100000`=2000 毫核、`cpuset.cpus.effective=0-11`）实测：
  在线保底 1000+600（路径均为 `/`）→ 批任务 **400**，根级 binding，
  online-1 与 batch 共享 cpu1 至 1000；保底 3000 → `blocked`；
  记录 `examples/plan-real-transcript.txt`、`examples/sample-plan-real.json`；
  同一服务上 `GET /docs` → 200、`/openapi.json` 含新端点与中文分组；
- 回归：`scripts/fixture_selftest.py` 仍 **20/20 通过**（标题已更新为
  “限流诊断与容量试算”）；既有 `pytest tests/test_api.py` 等全部通过；
- `docker-compose.yml` 通过 PyYAML 解析，三个服务（cgroup-doctor / demo-lab /
  plan-lab）与挂载、profile、命令核对无误；shell 脚本 `bash -n` 通过；
  全部 Python `compileall` 通过；
- 本沙箱**没有 Docker 运行时（无 docker/podman 二进制、无 docker.sock）、
  cgroupfs 以只读挂载、进程无 CAP_SYS_ADMIN、无 sudo**，因此未能在此实际执行
  `docker compose up`；容器内路径的等价逻辑已由两个 fixture 端到端脚本
  （同一 `app.main:app`、同一 HTTP 契约）与真实根配置试算覆盖。

### 待补 / 建议后续

- 在具备 Docker + cgroup v2 的真实 Linux 宿主上执行
  `docker compose up --build -d cgroup-doctor`，在 `/docs` 用**真实叶组路径**
  跑一次 `POST /api/cpu-plan`，并执行
  `docker compose --profile plan run --rm plan-lab` 与
  `docker compose --profile demo run --rm demo-lab` 做最终验收；
- 试算目前是**纯配置口径**：不扣减未申报组的实时 `cpu.stat` 占用，也不考虑
  其他容器已声明的 cpu.max；如需“含现网占用”的准入，可增加读数快照与
  已用额度扣减（注意 cpu.stat 是累计值，需要窗口差值或 usage 速率）；
- 持久化/审计：当前试算无状态、不落库；可把每次 plan 请求/响应存档
  （`examples/` 已有样例雏形）或加 SQLite；诊断会话同样仅存内存；
- 可补充 Prometheus 指标端点（各级 throttle delta、试算批额度）与 WebSocket 推送；
- 若目标环境是 Docker Desktop（VM 内 cgroup）或 rootless Docker，宿主路径挂载
  语义可能不同，需按实际 cgroup 根调整 `CGROUP_ROOT/PROC_ROOT`；
- 大规模层级下可对求解器做网络压缩/缓存（当前图规模对 ≤64 申报组与常规 CPU 数
  已足够，每次试算为毫秒级）。

---

## 10. 常见问题

**Q：容量试算返回 `blocked`，批额度为 0，是不是服务坏了？**
A：不是。`blocked` 是试算的明确结论：`reasons` 会说明是哪一类问题——
`group_path_missing`（路径在 `CGROUP_ROOT` 下不存在）、
`cpuset_reading_unavailable`（叶组 `cpuset.cpus.effective` 读不到）、
`ancestor_cpu_max_unreadable`（链上某级 cpu.max 读不到/解析失败）、
`guarantee_exceeds_cpuset_capacity`（单组保底超过其 CPU 数 ×1000）、
`ancestor_quota_below_guarantees`（某级限额连在线保底合计都覆盖不了）或
`guarantee_placement_infeasible`（联合约束下无法摆放，常见于共享 CPU 碎片化）。
按原因调整后重新调用即可；HTTP 状态仍是 200。

**Q：为什么在线服务的分摊和我填的保底值在某个 CPU 上不一样？**
A：保底是组的**合计**毫核，求解器可在该组 `cpuset.cpus.effective` 的多个逻辑
CPU 间任意拆分（整数毫核），并与其他组共享每个 CPU 的 1000 预算；
`groups[].allocations` 给出拆分结果，组合计严格等于保底。若希望某服务固定在
特定 CPU，应把它的 cgroup cpuset 限定到那些 CPU（改宿主 cgroup 配置，本服务
不会代改）。

**Q：试算会修改 cgroup 或限制任务吗？**
A：不会。`/api/cpu-plan` 与配置核对接口只读 `cpu.max`、`cpuset.cpus.effective`
和目录；输出的分摊是“建议方案”，真正落地需要值班员/编排系统按方案写
`cpuset.cpus`/`cpu.max` 或调整调度（本项目不执行任何写操作）。

**Q：返回 409 `cgroup_v2_missing`？**
A：目标 PID 的 `/proc/<pid>/cgroup` 没有 `0::` 行，说明宿主是 cgroup v1/混合
层级，或 `PROC_ROOT` 挂载指向了容器自身 proc 而非宿主 proc。确认 compose 的
`/proc:/host/proc:ro` 与 `PROC_ROOT=/host/proc`。

**Q：会话一直 `waiting_second_sample`？**
A：正常——第二次采样在 `interval_seconds` 后执行；请按间隔 + 数秒超时轮询。
服务重启会丢失内存会话（404），重新发起即可。

**Q：报告说 `retest_required` 但我没动过 cgroup？**
A：查看 `mismatches`：若为 `process_identity_changed`，通常是目标容器/PID 在
窗口内重启（PID 复用）；若为 `group_identity_changed`，是 cgroup 被重建
（常见于容器 restart 复用同名 cgroup 路径）；若为 `quota_changed`，是
cpu.max 在窗口内被调整。请在负载与容器稳定后重新发起会话。

**Q：为什么祖先组限流次数看起来比目标进程的负载“大”？**
A：祖先 `cpu.stat` 是整组递归口径，包含该组内所有容器/进程的贡献；这正是
“沿组向上逐级定位”的意义——限流配额设在某一级时，计数也累积在那一级。
