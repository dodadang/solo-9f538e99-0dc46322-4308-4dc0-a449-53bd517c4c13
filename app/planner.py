"""夜间批任务前的 CPU 容量试算（只读宿主 cgroup v2 配置）。

值班场景：在线服务各自申报 **cgroup v2 叶组路径 + 保底毫核**，批任务申报
一个叶组路径。本模块只读取宿主配置，按以下口径求解“批任务最多还能拿多少
毫核”以及各组在逻辑 CPU 上的整数分摊：

1. 每个申报组只能使用其 ``cpuset.cpus.effective`` 列出的逻辑 CPU；
2. 每个逻辑 CPU 上所有组的分摊合计 ≤ ``cpu_cap_millicores``（默认 1000，
   即 1 核 = 1000 毫核）；
3. 层级链上每一级**有限**的 ``cpu.max`` 折算为毫核后**向下取整**，该额度
   由“该组及其后代中的申报组”共享（祖先配额是整棵子树的共享预算）；
4. 在线服务的分摊位置可以在其 cpuset 内任意重排，但每个在线组的合计必须
   恰好满足其保底（求解器按保底值精确分摊，多余容量留给批任务）；
5. 保底排不下、或必要读数（组目录 / ``cpuset.cpus.effective`` / 各级
   ``cpu.max``）拿不到时，返回 ``blocked`` 与逐条中文原因，批任务额度
   为 0（不予发放）。

求解方法：把问题建成一个带下层界的整数最大流网络——

    S → 各级 cgroup 配额节点（入边容量 = 该级 floor(cpu.max) 毫核）
      → 申报组枢纽（在线组等价于 lower=upper=保底）
      → 逻辑 CPU 节点（仅连 cpuset 允许的 CPU）
      → T（入边容量 = 每 CPU 1000 毫核）

对候选批任务额度 b，用下层界流转把“在线保底 + 候选 b”作为精确总量做
可行性判定（Dinic + 超级源/汇）；可行性对 b 单调，故二分求最大 b，
最后再解一次并从边流量还原 ``(组, CPU)`` 分摊矩阵。所有容量均为整数，
因此分摊天然是整数毫核。

本模块严格只读：不创建、不修改任何 cgroup 文件。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import cgroup as cg

# 网络中“无限容量”边使用的上界：远大于任何真实毫核需求，又不会让整数运算失控。
EDGE_INF = 10**15

DEFAULT_CPU_CAP_MILLICORES = 1000

ASSUMPTIONS = [
    "试算仅读取宿主 cgroup v2 配置（cpuset.cpus.effective 与链上各级 cpu.max），"
    "不写入、不调整任何 cgroup；结果是配置口径的容量规划，不是实时调度承诺。",
    "毫核折算：有限 cpu.max 的配额 = floor(quota_us / period_us × 1000)，逐级向下取整；"
    "每个逻辑 CPU 上全部分摊合计上限 1000 毫核。",
    "每一级有限 cpu.max 是该 cgroup 及其后代中本次申报组的共享预算；"
    "未申报的其他 cgroup 与进程的实时占用不在本次试算扣减范围内。",
    "在线服务按保底毫核精确分摊，其在允许 cpuset 内的 CPU 摆放可任意重排；"
    "求解器在满足全部保底与约束的前提下，求批任务可用毫核的全局最大值。",
]


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
class CpuListParseError(ValueError):
    """``cpuset.cpus.effective`` 内容无法解析为 CPU 列表。"""


class CpuMaxParseError(ValueError):
    """``cpu.max`` 内容无法解析。"""


def parse_cpu_list(raw: str | None) -> list[int]:
    """解析 cpuset CPU 列表，如 ``"0-3,6,8-9"`` -> ``[0,1,2,3,6,8,9]``。

    空字符串解析为空列表（表示有效 cpuset 不含任何 CPU）；``None`` 表示
    文件不可读，由调用方按读数缺失处理，不在此函数抛错。
    """
    if raw is None:
        raise CpuListParseError("cpuset CPU 列表为空（文件不可读）")
    cpus: set[int] = set()
    text = raw.strip()
    if not text:
        return []
    for token in text.split(","):
        token = token.strip()
        if not token:
            raise CpuListParseError(f"非法 CPU 列表片段: {raw!r}")
        if "-" in token:
            left, _, right = token.partition("-")
            try:
                start, end = int(left), int(right)
            except ValueError as exc:
                raise CpuListParseError(f"非法 CPU 区间: {token!r}") from exc
            if start < 0 or end < start:
                raise CpuListParseError(f"非法 CPU 区间: {token!r}")
            cpus.update(range(start, end + 1))
        else:
            try:
                cpu = int(token)
            except ValueError as exc:
                raise CpuListParseError(f"非法 CPU 编号: {token!r}") from exc
            if cpu < 0:
                raise CpuListParseError(f"非法 CPU 编号: {token!r}")
            cpus.add(cpu)
    return sorted(cpus)


def quota_millicores(raw: str) -> int | None:
    """把 ``cpu.max`` 折算为毫核并**向下取整**。

    返回 ``None`` 表示 ``max``（无限额）。形如 ``"$MAX $PERIOD"``；
    折算公式 ``floor(MAX / PERIOD * 1000)``，用整数运算避免浮点误差。
    """
    tokens = raw.strip().split()
    if len(tokens) != 2:
        raise CpuMaxParseError(f"cpu.max 应为 '配额 周期' 两个字段，实际: {raw!r}")
    quota_token, period_token = tokens
    try:
        period_us = int(period_token)
    except ValueError as exc:
        raise CpuMaxParseError(f"cpu.max 周期字段不是整数: {period_token!r}") from exc
    if period_us <= 0:
        raise CpuMaxParseError(f"cpu.max 周期必须为正: {period_us}")
    if quota_token == "max":
        return None
    try:
        quota_us = int(quota_token)
    except ValueError as exc:
        raise CpuMaxParseError(f"cpu.max 配额字段非法: {quota_token!r}") from exc
    if quota_us < 0:
        raise CpuMaxParseError(f"cpu.max 配额不能为负: {quota_us}")
    return (quota_us * 1000) // period_us


# --------------------------------------------------------------------------- #
# 读数模型
# --------------------------------------------------------------------------- #
@dataclass
class LevelConfig:
    """层级链上某一级 cgroup 的只读配置读数。"""

    path: str
    exists: bool = True
    cpu_max_raw: str | None = None
    quota_millicores: int | None = None  # None=无限额（max）；仅在 quota_ok 时有效
    quota_finite: bool = False
    quota_error: str | None = None
    cpuset_raw: str | None = None
    cpus: list[int] = field(default_factory=list)
    cpuset_error: str | None = None
    dir_error: str | None = None

    @property
    def readings_ok(self) -> bool:
        return self.exists and self.dir_error is None and self.quota_error is None


@dataclass
class DeclaredGroup:
    """一个申报组（在线服务或批任务）。"""

    gid: str
    role: str  # "online" | "batch"
    path: str
    guaranteed_millicores: int  # 在线保底；批任务为 0
    cpuset: list[int]
    cpuset_raw: str | None
    cpuset_error: str | None = None


@dataclass
class Reason:
    code: str
    message: str
    path: str | None = None
    kind: str = "blocker"  # blocker | info
    detail: dict = field(default_factory=dict)


@dataclass
class GroupResult:
    gid: str
    role: str
    path: str
    guaranteed_millicores: int | None
    allocated_millicores: int
    allowed_cpus: list[int]
    cpuset_raw: str | None
    slices: list[tuple[int, int]] = field(default_factory=list)
    meets_guarantee: bool = True


@dataclass
class QuotaLevelResult:
    path: str
    cpu_max_raw: str | None
    finite: bool
    quota_millicores: int | None
    declared_group_ids: list[str]
    required_online_mc: int
    used_millicores: int | None = None
    remaining_millicores: int | None = None
    binding: bool = False


@dataclass
class PlanResult:
    status: str  # "granted" | "blocked"
    granted: bool
    batch_max_millicores: int
    cpu_capacity_millicores: int
    host_cpus: list[int]
    groups: list[GroupResult]
    cpu_loads: list[dict]
    quota_levels: list[QuotaLevelResult]
    reasons: list[Reason]
    assumptions: list[str]
    cgroup_root: str
    cgroup_v2_root_detected: bool
    computed_at: str

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "granted": self.granted,
            "batch_max_millicores": self.batch_max_millicores,
            "cpu_capacity_per_cpu_millicores": self.cpu_capacity_millicores,
            "host_cpus": self.host_cpus,
            "cgroup_root": self.cgroup_root,
            "cgroup_v2_root_detected": self.cgroup_v2_root_detected,
            "computed_at": self.computed_at,
            "assumptions": self.assumptions,
            "reasons": [
                {"code": r.code, "message": r.message, "path": r.path,
                 "kind": r.kind, "detail": r.detail}
                for r in self.reasons
            ],
            "groups": [
                {
                    "group_id": g.gid,
                    "role": g.role,
                    "path": g.path,
                    "guaranteed_millicores": g.guaranteed_millicores,
                    "allocated_millicores": g.allocated_millicores,
                    "meets_guarantee": g.meets_guarantee,
                    "cpuset_raw": g.cpuset_raw,
                    "allowed_cpus": g.allowed_cpus,
                    "allocations": [
                        {"cpu": cpu, "millicores": mc} for cpu, mc in g.slices
                    ],
                }
                for g in self.groups
            ],
            "cpu_loads": self.cpu_loads,
            "quota_levels": [
                {
                    "path": lv.path,
                    "cpu_max_raw": lv.cpu_max_raw,
                    "finite": lv.finite,
                    "quota_millicores": lv.quota_millicores,
                    "declared_group_ids": lv.declared_group_ids,
                    "required_online_millicores": lv.required_online_mc,
                    "used_millicores": lv.used_millicores,
                    "remaining_millicores": lv.remaining_millicores,
                    "binding": lv.binding,
                }
                for lv in self.quota_levels
            ],
        }


# --------------------------------------------------------------------------- #
# 只读采集
# --------------------------------------------------------------------------- #
def _path_within_root(cg_root: str, cg_path: str) -> bool:
    """防御性校验：规范化后的组目录必须仍在 CGROUP_ROOT 之内（拒绝 ``..`` 逃逸）。"""
    root_real = os.path.realpath(cg_root)
    abs_dir = os.path.realpath(cg.cgroup_dir_abs(cg_root, cg_path))
    try:
        return os.path.commonpath([root_real, abs_dir]) == root_real
    except ValueError:
        return False


def read_level_config(cg_root: str, cg_path: str, *, with_cpuset: bool) -> LevelConfig:
    """读取某一级的 cpu.max（必需）与可选的 cpuset.cpus.effective。"""
    path = cg.normalize_cg_path(cg_path)
    cfg = LevelConfig(path=path)
    abs_dir = cg.cgroup_dir_abs(cg_root, path)

    if not _path_within_root(cg_root, path):
        cfg.exists = False
        cfg.dir_error = f"路径 {path!r} 越出 cgroup 根 {cg_root!r}，已拒绝"
        return cfg

    if not os.path.isdir(abs_dir):
        cfg.exists = False
        cfg.dir_error = f"cgroup 目录不存在或不可访问: {abs_dir}"
        return cfg

    raw_max = cg.read_text(os.path.join(abs_dir, "cpu.max"))
    cfg.cpu_max_raw = raw_max
    if raw_max is None:
        cfg.quota_error = f"无法读取 {path}/cpu.max（文件缺失或权限不足）"
    else:
        try:
            mc = quota_millicores(raw_max)
        except CpuMaxParseError as exc:
            cfg.quota_error = f"{path}/cpu.max 解析失败: {exc}"
        else:
            cfg.quota_millicores = mc
            cfg.quota_finite = mc is not None

    if with_cpuset:
        raw_cpuset = cg.read_text(os.path.join(abs_dir, "cpuset.cpus.effective"))
        cfg.cpuset_raw = raw_cpuset
        if raw_cpuset is None:
            cfg.cpuset_error = (
                f"无法读取 {path}/cpuset.cpus.effective（文件缺失或权限不足）；"
                "每组只能使用该文件列出的 CPU，缺少此读数无法试算"
            )
        else:
            try:
                cfg.cpus = parse_cpu_list(raw_cpuset)
            except CpuListParseError as exc:
                cfg.cpuset_error = f"{path}/cpuset.cpus.effective 解析失败: {exc}"
    return cfg


def read_group_config_view(cg_root: str, cg_path: str) -> dict:
    """供 ``GET /api/cgroup-groups/{path}/config`` 使用的只读读数视图。"""
    path = cg.normalize_cg_path(cg_path)
    chain = cg.chain_leaf_to_root(path)
    leaf = read_level_config(cg_root, path, with_cpuset=True)
    levels = []
    for level_path in chain:
        if level_path == path:
            cfg = leaf
        else:
            cfg = read_level_config(cg_root, level_path, with_cpuset=False)
        levels.append(
            {
                "path": cfg.path,
                "exists": cfg.exists,
                "cpu_max_raw": cfg.cpu_max_raw,
                "quota_millicores_floored": cfg.quota_millicores,
                "quota_finite": cfg.quota_finite,
                "quota_error": cfg.quota_error,
                "cpuset_raw": cfg.cpuset_raw,
                "allowed_cpus": cfg.cpus,
                "cpuset_error": cfg.cpuset_error,
                "dir_error": cfg.dir_error,
            }
        )
    root_cpuset = read_level_config(cg_root, "/", with_cpuset=True)
    return {
        "requested_path": cg_path,
        "normalized_path": path,
        "cgroup_root": cg_root,
        "cgroup_v2_root_detected": cg.is_cgroup_v2_root(cg_root),
        "leaf": {
            "path": leaf.path,
            "exists": leaf.exists,
            "cpuset_raw": leaf.cpuset_raw,
            "allowed_cpus": leaf.cpus,
            "cpuset_error": leaf.cpuset_error,
            "dir_error": leaf.dir_error,
            "cpu_max_raw": leaf.cpu_max_raw,
            "quota_millicores_floored": leaf.quota_millicores,
            "quota_finite": leaf.quota_finite,
            "quota_error": leaf.quota_error,
        },
        "chain_leaf_to_root": levels,
        "root_cpuset_cpus": root_cpuset.cpus if root_cpuset.cpuset_error is None else None,
    }


def _collect_model(
    cg_root: str,
    online: list[tuple[str, int]],
    batch_path: str,
) -> tuple[list[DeclaredGroup], dict[str, LevelConfig], list[int], list[Reason]]:
    """采集全部申报组与闭包链上各级读数；返回组、层级配置、宿主 CPU 与读数错误。"""
    reasons: list[Reason] = []
    groups: list[DeclaredGroup] = []

    declarations: list[tuple[str, str, int]] = [
        ("online", p, g) for p, g in online
    ] + [("batch", batch_path, 0)]

    # 闭包 = 所有申报路径的叶子→根链之并。
    closure_paths: set[str] = {"/"}
    for _, path, _ in declarations:
        closure_paths.update(cg.chain_leaf_to_root(path))

    levels: dict[str, LevelConfig] = {}
    for level_path in sorted(closure_paths, key=lambda p: (p.count("/"), p)):
        levels[level_path] = read_level_config(cg_root, level_path, with_cpuset=False)

    host_cpus: list[int] = []
    root_cpuset_cfg = read_level_config(cg_root, "/", with_cpuset=True)
    if root_cpuset_cfg.cpuset_error is None:
        host_cpus = list(root_cpuset_cfg.cpus)

    for idx, (role, path, guarantee) in enumerate(declarations):
        gid = f"online-{idx}" if role == "online" else "batch"
        leaf_cfg = read_level_config(cg_root, path, with_cpuset=True)

        if not leaf_cfg.exists:
            reasons.append(Reason(
                code="group_path_missing",
                message=(f"{'在线服务' if role == 'online' else '批任务'}组路径 {path!r} "
                         f"在 cgroup 根 {cg_root!r} 下不存在或不可访问：{leaf_cfg.dir_error}"),
                path=path,
                detail={"cgroup_root": cg_root},
            ))
        if leaf_cfg.cpuset_error is not None:
            reasons.append(Reason(
                code="cpuset_reading_unavailable",
                message=leaf_cfg.cpuset_error,
                path=path,
                detail={"cpuset_file": "cpuset.cpus.effective"},
            ))
        if leaf_cfg.quota_error is not None:
            reasons.append(Reason(
                code="cpu_max_reading_unavailable",
                message=leaf_cfg.quota_error,
                path=path,
            ))

        groups.append(DeclaredGroup(
            gid=gid,
            role=role,
            path=leaf_cfg.path,
            guaranteed_millicores=guarantee,
            cpuset=list(leaf_cfg.cpus),
            cpuset_raw=leaf_cfg.cpuset_raw,
            cpuset_error=leaf_cfg.cpuset_error,
        ))

    # 闭包链上每一级的 cpu.max 都是祖先限额约束，读数缺失即无法完成试算。
    # 申报叶组自身的 cpu.max 错误已在上面按组报告；这里只补“纯祖先级”。
    declared_paths = {g.path for g in groups}
    for level_path in sorted(closure_paths, key=lambda p: (p.count("/"), p)):
        cfg = levels[level_path]
        if cfg.quota_error is not None and level_path not in declared_paths:
            reasons.append(Reason(
                code="ancestor_cpu_max_unreadable",
                message=f"祖先层级 {level_path!r} 的 cpu.max 读数不可用：{cfg.quota_error}",
                path=level_path,
            ))

    union_cpus = sorted({cpu for g in groups for cpu in g.cpuset})
    if not host_cpus:
        host_cpus = union_cpus
    return groups, levels, host_cpus, reasons


# --------------------------------------------------------------------------- #
# Dinic 最大流（整数容量）
# --------------------------------------------------------------------------- #
class _Dinic:
    """邻接表实现的 Dinic；边表示为可变列表 ``[to, rev_index, residual_cap, init_cap]``。"""

    def __init__(self, n: int) -> None:
        self.n = n
        self.graph: list[list[list[int]]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int) -> list[int]:
        forward = [v, len(self.graph[v]), cap, cap]
        backward = [u, len(self.graph[u]), 0, 0]
        self.graph[u].append(forward)
        self.graph[v].append(backward)
        return forward

    @staticmethod
    def flow_on(edge: list[int]) -> int:
        return edge[3] - edge[2]

    def max_flow(self, s: int, t: int) -> int:
        total = 0
        while True:
            level = [-1] * self.n
            level[s] = 0
            queue: list[int] = [s]
            head = 0
            while head < len(queue):
                u = queue[head]
                head += 1
                for edge in self.graph[u]:
                    if edge[2] > 0 and level[edge[0]] == -1:
                        level[edge[0]] = level[u] + 1
                        queue.append(edge[0])
            if level[t] == -1:
                return total

            it = [0] * self.n

            def dfs(u: int, pushed: int) -> int:
                if u == t:
                    return pushed
                while it[u] < len(self.graph[u]):
                    edge = self.graph[u][it[u]]
                    if edge[2] > 0 and level[edge[0]] == level[u] + 1:
                        sent = dfs(edge[0], min(pushed, edge[2]))
                        if sent:
                            edge[2] -= sent
                            self.graph[edge[0]][edge[1]][2] += sent
                            return sent
                    it[u] += 1
                return 0

            while True:
                pushed = dfs(s, EDGE_INF)
                if not pushed:
                    break
                total += pushed


def _parent_path(path: str) -> str:
    """闭包树中某路径的父路径；根的父为 None（由调用方连到 S）。"""
    if path == "/":
        return ""
    parts = path.strip("/").split("/")
    return "/" + "/".join(parts[:-1]) if len(parts) > 1 else "/"


def _solve_targets(
    groups: list[DeclaredGroup],
    levels: dict[str, LevelConfig],
    cpu_cap: int,
    targets: dict[str, int],
) -> dict[tuple[str, int], int] | None:
    """判定给定各组**精确总量** ``targets[gid]`` 是否可排布；可行则返回矩阵。

    矩阵键为 ``(gid, cpu)``，值为该组在该 CPU 上的整数毫核分摊。
    采用下层界变换：在线/批任务组边等价于 lower=upper=target（变换后容量 0，
    仅产生供需平衡），用超级源/汇做可行性最大流。
    """
    closure_paths = sorted(levels.keys(), key=lambda p: (p.count("/"), p))
    cpu_universe = sorted({cpu for g in groups for cpu in g.cpuset})

    s_node = 0
    t_node = 1
    q_id = {path: 2 + i for i, path in enumerate(closure_paths)}
    next_id = 2 + len(closure_paths)
    g_id = {g.gid: next_id + i for i, g in enumerate(groups)}
    next_id += len(groups)
    c_id = {cpu: next_id + i for i, cpu in enumerate(cpu_universe)}
    next_id += len(cpu_universe)
    ss_node = next_id
    tt_node = next_id + 1
    dinic = _Dinic(next_id + 2)

    balance = [0] * (next_id + 2)
    place_edges: dict[tuple[str, int], list[int]] = {}

    # S -> 根配额节点（根 cpu.max 容量）。
    root_cfg = levels["/"]
    root_cap = root_cfg.quota_millicores if root_cfg.quota_finite else EDGE_INF
    dinic.add_edge(s_node, q_id["/"], root_cap)

    # 闭包配额树：进入节点 v 的边容量 = v 本级有限 cpu.max 折算毫核。
    for path in closure_paths:
        if path == "/":
            continue
        parent = _parent_path(path)
        cfg = levels[path]
        cap = cfg.quota_millicores if cfg.quota_finite else EDGE_INF
        dinic.add_edge(q_id[parent], q_id[path], cap)

    # 组枢纽 -> 允许 CPU 节点（cpuset  eligibility）。
    for g in groups:
        for cpu in g.cpuset:
            edge = dinic.add_edge(g_id[g.gid], c_id[cpu], EDGE_INF)
            place_edges[(g.gid, cpu)] = edge

    # CPU 节点 -> T：每逻辑 CPU 合计 ≤ cpu_cap 毫核。
    for cpu in cpu_universe:
        dinic.add_edge(c_id[cpu], t_node, cpu_cap)

    # 闭合边 T -> S（把 s-t 网络转为环流，下层界变换的标准做法）。
    dinic.add_edge(t_node, s_node, EDGE_INF)

    # 申报组精确总量作为下层界（lower=upper=target），记入平衡。
    need = 0
    for g in groups:
        target = int(targets[g.gid])
        qn = q_id[g.path]
        gn = g_id[g.gid]
        balance[qn] -= target  # Q_g 必须向汇排出该总量（经配额树/闭合边）
        balance[gn] += target  # G_g 获得该总量的供应（经分摊边到 CPU）
    for node, bal in enumerate(balance):
        if bal > 0:
            dinic.add_edge(ss_node, node, bal)
            need += bal
        elif bal < 0:
            dinic.add_edge(node, tt_node, -bal)

    sent = dinic.max_flow(ss_node, tt_node)
    if sent != need:
        return None

    matrix: dict[tuple[str, int], int] = {}
    for key, edge in place_edges.items():
        flow = _Dinic.flow_on(edge)
        if flow > 0:
            matrix[key] = flow
    return matrix


# --------------------------------------------------------------------------- #
# 高层试算
# --------------------------------------------------------------------------- #
def _groups_under(path: str, groups: list[DeclaredGroup]) -> list[DeclaredGroup]:
    """返回路径等于 ``path`` 或位于其子树内的申报组。"""
    prefix = path.rstrip("/")
    if path == "/":
        return list(groups)
    return [g for g in groups if g.path == path or g.path.startswith(prefix + "/")]


def evaluate_plan(
    cg_root: str,
    online: list[tuple[str, int]],
    batch_path: str,
    cpu_cap: int = DEFAULT_CPU_CAP_MILLICORES,
) -> PlanResult:
    """执行一次只读容量试算，返回结构化结果（含拒绝原因或最优分摊）。"""
    computed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    root_detected = cg.is_cgroup_v2_root(cg_root)

    def blocked(reasons: list[Reason], groups: list[DeclaredGroup],
                levels: dict[str, LevelConfig], host_cpus: list[int]) -> PlanResult:
        group_results = [
            GroupResult(
                gid=g.gid, role=g.role, path=g.path,
                guaranteed_millicores=g.guaranteed_millicores if g.role == "online" else None,
                allocated_millicores=0, allowed_cpus=list(g.cpuset),
                cpuset_raw=g.cpuset_raw, meets_guarantee=False,
            )
            for g in groups
        ]
        quota_results = _build_quota_levels(levels, groups, matrix=None)
        return PlanResult(
            status="blocked", granted=False, batch_max_millicores=0, cpu_capacity_millicores=cpu_cap,
            host_cpus=host_cpus or sorted({c for g in groups for c in g.cpuset}),
            groups=group_results, cpu_loads=_empty_cpu_loads(host_cpus, groups, cpu_cap),
            quota_levels=quota_results, reasons=reasons, assumptions=ASSUMPTIONS,
            cgroup_root=cg_root, cgroup_v2_root_detected=root_detected,
            computed_at=computed_at,
        )

    groups, levels, host_cpus, read_reasons = _collect_model(cg_root, online, batch_path)

    # 1) 必要读数缺失 / 路径不存在：无法试算，不给批任务额度。
    if read_reasons:
        return blocked(read_reasons, groups, levels, host_cpus)

    online_groups = [g for g in groups if g.role == "online"]
    batch_group = next(g for g in groups if g.role == "batch")
    reasons: list[Reason] = []

    # 2) 显式必要条件预检，给出精确中文原因（求解器仍是最终权威）。
    for g in online_groups:
        physical_cap = cpu_cap * len(g.cpuset)
        if g.guaranteed_millicores > physical_cap:
            reasons.append(Reason(
                code="guarantee_exceeds_cpuset_capacity",
                message=(
                    f"在线服务 {g.path!r} 的保底 {g.guaranteed_millicores} 毫核，超过其 "
                    f"cpuset.cpus.effective={g.cpuset_raw!r} 所列 {len(g.cpuset)} 个逻辑 CPU "
                    f"× 每 CPU {cpu_cap} 毫核 = {physical_cap} 毫核的上限，保底无法排下。"
                ),
                path=g.path,
                detail={"guaranteed_millicores": g.guaranteed_millicores,
                        "allowed_cpus": g.cpuset, "cpuset_cap_millicores": physical_cap},
            ))

    for path, cfg in levels.items():
        if not cfg.quota_finite:
            continue
        under = _groups_under(path, groups)
        online_sum = sum(g.guaranteed_millicores for g in under if g.role == "online")
        if online_sum > cfg.quota_millicores:
            reasons.append(Reason(
                code="ancestor_quota_below_guarantees",
                message=(
                    f"层级 {path!r} 的 cpu.max={cfg.cpu_max_raw!r} 折算并向下取整为 "
                    f"{cfg.quota_millicores} 毫核，但其子树内在线服务保底合计 {online_sum} 毫核"
                    f"（{', '.join(g.path for g in under if g.role == 'online')}），"
                    "该级限额连保底都无法覆盖。"
                ),
                path=path,
                detail={"quota_millicores": cfg.quota_millicores,
                        "online_guarantee_sum_millicores": online_sum,
                        "cpu_max_raw": cfg.cpu_max_raw},
            ))

    if reasons:
        return blocked(reasons, groups, levels, host_cpus)

    # 3) 求解：先验证“仅在线保底 + 批任务 0”可行（共享核碎片化等由最大流裁决）。
    zero_targets = {g.gid: (g.guaranteed_millicores if g.role == "online" else 0) for g in groups}
    base_matrix = _solve_targets(groups, levels, cpu_cap, zero_targets)
    if base_matrix is None:
        reasons.append(Reason(
            code="guarantee_placement_infeasible",
            message=(
                "各在线服务保底虽未超过单组 cpuset 容量与逐级 cpu.max，"
                "但在“每组仅限自身 cpuset、每个逻辑 CPU 合计 ≤ "
                f"{cpu_cap} 毫核、各级祖先限额共享”的联合约束下无法完成摆放"
                "（典型原因：多个保底组共享同一批 CPU 且保底合计在 CPU 间碎片化）。"
                "请调整保底值或 cpuset 后再试；本次暂不发放批任务额度。"
            ),
            path=None,
            detail={
                "online": [{"path": g.path, "guaranteed_millicores": g.guaranteed_millicores,
                            "allowed_cpus": g.cpuset} for g in online_groups],
                "cpu_capacity_per_cpu_millicores": cpu_cap,
            },
        ))
        return blocked(reasons, groups, levels, host_cpus)

    # 4) 二分求批任务最大整数额度（可行性随 b 单调）。
    hi = cpu_cap * len(batch_group.cpuset)  # 批任务自身 cpuset 的物理上界
    best_batch = 0
    lo, upper = 0, hi
    while lo <= upper:
        mid = (lo + upper) // 2
        targets = dict(zero_targets)
        targets[batch_group.gid] = mid
        matrix = _solve_targets(groups, levels, cpu_cap, targets)
        if matrix is not None:
            best_batch = mid
            lo = mid + 1
        else:
            upper = mid - 1

    final_targets = dict(zero_targets)
    final_targets[batch_group.gid] = best_batch
    matrix = _solve_targets(groups, levels, cpu_cap, final_targets)
    if matrix is None:  # 理论不可达：best_batch=0 已验证可行
        reasons.append(Reason(
            code="solver_internal_error",
            message="最终最优解复算失败，请重试；本次暂不发放批任务额度。",
        ))
        return blocked(reasons, groups, levels, host_cpus)

    # 5) 组装分摊结果。
    group_results: list[GroupResult] = []
    for g in groups:
        slices = sorted(
            ((cpu, mc) for (gid, cpu), mc in matrix.items() if gid == g.gid and mc > 0),
            key=lambda item: item[0],
        )
        allocated = sum(mc for _, mc in slices)
        expected = g.guaranteed_millicores if g.role == "online" else best_batch
        meets = allocated == expected if g.role == "online" else allocated == best_batch
        group_results.append(GroupResult(
            gid=g.gid,
            role=g.role,
            path=g.path,
            guaranteed_millicores=g.guaranteed_millicores if g.role == "online" else None,
            allocated_millicores=allocated,
            allowed_cpus=list(g.cpuset),
            cpuset_raw=g.cpuset_raw,
            slices=slices,
            meets_guarantee=meets,
        ))

    cpu_loads = _build_cpu_loads(host_cpus, groups, matrix, cpu_cap)
    quota_results = _build_quota_levels(levels, groups, matrix)

    if best_batch == 0:
        reasons.append(Reason(
            code="no_residual_batch_capacity",
            kind="info",
            message=(
                "在线保底已占满全部可行资源（受 cpuset / 每 CPU 1000 毫核 / 逐级 "
                "cpu.max 约束），批任务当前可获得的最大额度为 0 毫核；"
                "可下调保底、扩大相关组 cpuset 或提高某级 cpu.max 后重算。"
            ),
            path=batch_group.path,
        ))
    else:
        binding = [lv.path for lv in quota_results if lv.binding]
        reasons.append(Reason(
            code="plan_computed",
            kind="info",
            message=(
                f"试算完成：批任务 {batch_group.path!r} 最大可用 {best_batch} 毫核"
                f"（约 {best_batch / 1000:.3f} 核）。"
                + (f" 紧密约束级：{', '.join(binding)}。" if binding else " 各级 cpu.max 与 CPU 容量均无瓶颈。")
            ),
            path=batch_group.path,
            detail={"batch_max_millicores": best_batch, "binding_levels": binding},
        ))

    return PlanResult(
        status="granted", granted=True, batch_max_millicores=best_batch, cpu_capacity_millicores=cpu_cap,
        host_cpus=host_cpus, groups=group_results, cpu_loads=cpu_loads,
        quota_levels=quota_results, reasons=reasons, assumptions=ASSUMPTIONS,
        cgroup_root=cg_root, cgroup_v2_root_detected=root_detected,
        computed_at=computed_at,
    )


def _build_cpu_loads(
    host_cpus: list[int],
    groups: list[DeclaredGroup],
    matrix: dict[tuple[str, int], int] | None,
    cpu_cap: int,
) -> list[dict]:
    cpus = sorted(set(host_cpus) | {cpu for g in groups for cpu in g.cpuset})
    loads: list[dict] = []
    for cpu in cpus:
        used = 0
        if matrix is not None:
            used = sum(mc for (gid, c), mc in matrix.items() if c == cpu)
        loads.append({
            "cpu": cpu,
            "used_millicores": used,
            "capacity_millicores": cpu_cap,
            "free_millicores": max(0, cpu_cap - used),
            "utilization_ratio": round(used / cpu_cap, 4) if cpu_cap else 0.0,
        })
    return loads


def _empty_cpu_loads(host_cpus: list[int], groups: list[DeclaredGroup], cpu_cap: int) -> list[dict]:
    return _build_cpu_loads(host_cpus, groups, None, cpu_cap)


def _build_quota_levels(
    levels: dict[str, LevelConfig],
    groups: list[DeclaredGroup],
    matrix: dict[tuple[str, int], int] | None,
) -> list[QuotaLevelResult]:
    result: list[QuotaLevelResult] = []
    for path in sorted(levels.keys(), key=lambda p: (p.count("/"), p)):
        cfg = levels[path]
        under = _groups_under(path, groups)
        ids = [g.gid for g in under]
        required_online = sum(g.guaranteed_millicores for g in under if g.role == "online")
        used: int | None = None
        remaining: int | None = None
        binding = False
        if matrix is not None:
            used = sum(mc for (gid, _cpu), mc in matrix.items() if gid in ids)
            if cfg.quota_finite:
                remaining = cfg.quota_millicores - used
                binding = used >= cfg.quota_millicores
        result.append(QuotaLevelResult(
            path=path,
            cpu_max_raw=cfg.cpu_max_raw,
            finite=cfg.quota_finite,
            quota_millicores=cfg.quota_millicores,
            declared_group_ids=ids,
            required_online_mc=required_online,
            used_millicores=used,
            remaining_millicores=remaining,
            binding=binding,
        ))
    return result
