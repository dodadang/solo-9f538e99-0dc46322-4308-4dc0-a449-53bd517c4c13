"""API 请求/响应模型（OpenAPI 文档即由这些模型生成）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import cgroup as cg


def validate_cg_leaf_path(value: str) -> str:
    """校验 /docs 中填写的 cgroup v2 叶组路径：规范化、拒绝 ``..`` 逃逸。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("cgroup 路径不能为空，例如 /prod/order")
    if "\x00" in value or len(value) > 4096:
        raise ValueError("cgroup 路径非法（含 NUL 或过长）")
    normalized = cg.normalize_cg_path(value.strip())
    if normalized != "/" and ".." in normalized.strip("/").split("/"):
        raise ValueError("cgroup 路径不能包含 '..' 段")
    return normalized


class DiagnosisRequest(BaseModel):
    pid: int = Field(
        ...,
        gt=0,
        description="要诊断的**宿主 PID**（在 /docs 所在部署中即宿主机 PID；"
        "Compose 已挂载宿主 /proc）。可用 `ps -ef` 或 `cat /proc/<pid>/cgroup` 确认。",
        examples=[12345],
    )
    interval_seconds: float = Field(
        5.0,
        gt=0,
        description="两次采样之间的间隔秒数。第 1 次采样在创建会话时立即完成，"
        "等待该间隔后自动进行第 2 次采样并计算新增计数。建议 5~15 秒；"
        "实际允许范围由服务端 SAMPLE_MIN_INTERVAL/SAMPLE_MAX_INTERVAL 限定。",
        examples=[8.0],
    )
    note: str | None = Field(
        None,
        max_length=500,
        description="可选备注（如故障现象、容器名），仅用于会话记录。",
    )


class QuotaView(BaseModel):
    raw: str = Field(description="cpu.max 原始内容，例如 '100000 100000' 或 'max 100000'")
    available: bool = Field(description="cpu.max 是否存在且可解析")
    unlimited: bool = Field(description="是否为 max（无 CPU 配额）")
    quota_us: int | None = Field(description="周期内配额微秒数；max 时为 null")
    period_us: int = Field(description="调度周期微秒数（通常 100000）")
    effective_cpus: float | None = Field(description="折算的 CPU 核数 = quota/period；无限额为 null")


class CounterDelta(BaseModel):
    usage_usec: int | None = None
    user_usec: int | None = None
    system_usec: int | None = None
    nr_periods: int | None = Field(None, description="窗口内新增统计周期数")
    nr_throttled: int | None = Field(
        None, description="窗口内**新增限流次数**（nr_throttled 差值，单位：被限流的周期数）"
    )
    throttled_usec: int | None = Field(None, description="窗口内新增被限流时长（微秒）")
    nr_bursts: int | None = None
    burst_usec: int | None = None


class LevelView(BaseModel):
    depth: int = Field(description="距进程所在组的层数：0=进程直接所属组，1=父组，依此类推")
    role: Literal["process_group", "ancestor", "root"]
    path: str = Field(description="内核 cgroup 路径（相对 cgroup v2 根）")
    dev: int | None = Field(description="cgroup 目录所在设备号（组身份之一）")
    ino: int | None = Field(description="cgroup 目录 inode（组身份之一；同名重建后会变）")
    identity_available: bool
    quota: QuotaView
    counters_first: dict[str, int] = Field(description="第 1 次采样的 cpu.stat 计数")
    counters_second: dict[str, int] = Field(description="第 2 次采样的 cpu.stat 计数")
    delta: CounterDelta
    throttle_count: int | None = Field(description="新增限流次数，等同 delta.nr_throttled")
    throttled_period_ratio: float | None = Field(
        None, description="新增限流周期 / 新增 nr_periods"
    )
    throttled_in_window: bool = Field(description="窗口内该级是否出现新增限流（>0）")
    count_scope: Literal["cgroup_whole_group"] = Field(
        "cgroup_whole_group",
        description="计数口径：内核按整个 cgroup 递归统计，包含本组全部进程与子组。",
    )
    accounting_note: str = Field(description="该级计数口径的中文说明")
    sample_error: str | None = None


class MismatchView(BaseModel):
    code: str = Field(
        description="不一致类型：process_identity_changed / process_gone / "
        "group_path_changed / group_identity_changed / quota_changed / "
        "hierarchy_depth_changed / counter_regression / second_sample_failed"
    )
    level_path: str | None = None
    message: str
    expected: Any = None
    actual: Any = None


class ProcessView(BaseModel):
    pid: int
    starttime_ticks: int = Field(description="/proc/<pid>/stat 第 22 字段，进程实例身份")
    comm: str
    exe: str | None = None
    cmdline: str | None = None


class LevelSnapshotView(BaseModel):
    path: str
    dev: int | None
    ino: int | None
    quota: QuotaView
    counters: dict[str, int]
    counters_local: dict[str, int] | None = Field(
        None, description="cpu.stat.local（若内核提供）的非递归本地计数"
    )
    error: str | None = None


class SampleView(BaseModel):
    captured_at: str
    monotonic: float
    pid: int
    process: ProcessView
    cgroup_path: str
    levels: list[LevelSnapshotView]


class DiagnosisReport(BaseModel):
    status: Literal["ok", "retest_required"]
    retest_required: bool
    requested_interval_seconds: float
    elapsed_seconds: float | None = Field(None, description="两次采样实际间隔")
    mismatches: list[MismatchView]
    levels: list[LevelView]
    throttled_levels: list[str] = Field(
        description="窗口内出现新增限流的各级路径（叶子在前）"
    )
    primary_level: str | None = Field(None, description="新增限流次数最多的一级路径")
    summary: str
    advice: str
    counting_note: str


class SessionView(BaseModel):
    session_id: str
    status: Literal[
        "waiting_second_sample",
        "completed",
        "retest_required",
        "failed",
        "cancelled",
    ]
    pid: int
    note: str | None = None
    interval_seconds: float
    created_at: str
    sample1: SampleView | None = None
    sample2: SampleView | None = None
    report: DiagnosisReport | None = None
    error: str | None = None
    next_poll_hint: str = Field(
        "请轮询 GET /api/diagnostics/{session_id}，直到 status 变为 completed/retest_required"
    )


class SessionListItem(BaseModel):
    session_id: str
    status: str
    pid: int
    interval_seconds: float
    created_at: str
    retest_required: bool = False
    primary_level: str | None = None


class HealthView(BaseModel):
    status: str
    service: str
    cgroup_root: str
    proc_root: str
    cgroup_v2_root_detected: bool
    cgroup2_magic: bool | None = None
    cgroup_controllers: str | None = None


# --------------------------------------------------------------------------- #
# CPU 容量试算（夜间批任务前给在线服务留足 CPU）
# --------------------------------------------------------------------------- #
class OnlineServiceInput(BaseModel):
    """一个在线服务申报：cgroup v2 叶组路径 + 保底毫核。"""

    path: str = Field(
        ...,
        description=(
            "在线服务所在的 **cgroup v2 叶组路径**（相对 cgroup 根，以 `/` 开头），"
            "例如 `/prod/order`。须与宿主 `/sys/fs/cgroup` 下的目录一致；"
            "可用 `GET /api/cgroup-groups/{path}/config` 先核对 cpuset 与 cpu.max。"
        ),
        examples=["/prod/order"],
    )
    guaranteed_millicores: int = Field(
        ...,
        ge=1,
        le=10_000_000,
        description=(
            "该在线服务的 **保底 CPU（毫核）**：1 个逻辑 CPU = 1000 毫核"
            "（如 2 核保底填 2000）。试算保证该合计被满足，摆放位置可在其 "
            "cpuset.cpus.effective 内重排。"
        ),
        examples=[1200],
    )

    @field_validator("path")
    @classmethod
    def _check_path(cls, v: str) -> str:
        return validate_cg_leaf_path(v)


class BatchTaskInput(BaseModel):
    """批任务申报：cgroup v2 叶组路径（无保底，求最大可用额度）。"""

    path: str = Field(
        ...,
        description="夜间批任务所在的 **cgroup v2 叶组路径**，例如 `/batch/nightly`。",
        examples=["/batch/nightly"],
    )

    @field_validator("path")
    @classmethod
    def _check_path(cls, v: str) -> str:
        return validate_cg_leaf_path(v)


class CpuPlanRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "online_services": [
                    {"path": "/prod/order", "guaranteed_millicores": 1200},
                    {"path": "/prod/pay", "guaranteed_millicores": 800},
                ],
                "batch": {"path": "/batch/nightly"},
                "note": "夜间加跑批任务前容量试算",
            }
        }
    )

    online_services: list[OnlineServiceInput] = Field(
        ...,
        min_length=1,
        max_length=64,
        description="在线服务申报列表（至少 1 个，最多 64 个）；每项含叶组路径与保底毫核。",
    )
    batch: BatchTaskInput = Field(..., description="批任务叶组路径。")
    note: str | None = Field(None, max_length=500, description="可选备注，仅用于记录。")


class CpuSliceView(BaseModel):
    cpu: int = Field(description="逻辑 CPU 编号（对应 cpuset 列表中的编号）")
    millicores: int = Field(description="该组在这个逻辑 CPU 上分摊的毫核数")


class GroupAllocationView(BaseModel):
    group_id: str = Field(description="组标识：online-0/online-1/... 或 batch")
    role: Literal["online", "batch"]
    path: str
    guaranteed_millicores: int | None = Field(
        None, description="在线服务的保底毫核；批任务为 null"
    )
    allocated_millicores: int = Field(description="求解给出的该组分摊合计（毫核）")
    meets_guarantee: bool = Field(description="在线组是否满足保底（granted 时恒为 true）")
    cpuset_raw: str | None = Field(description="该组 cpuset.cpus.effective 原始内容")
    allowed_cpus: list[int] = Field(description="该组允许使用的逻辑 CPU 列表")
    allocations: list[CpuSliceView] = Field(
        description="在各逻辑 CPU 上的非零分摊（整数毫核）；同一组在不同 CPU 间可重排"
    )


class CpuLoadView(BaseModel):
    cpu: int
    used_millicores: int = Field(description="该逻辑 CPU 上所有申报组分摊合计")
    capacity_millicores: int = Field(description="每逻辑 CPU 上限，固定 1000")
    free_millicores: int
    utilization_ratio: float


class QuotaLevelView(BaseModel):
    path: str = Field(description="层级 cgroup 路径（含根 / 与申报叶组）")
    cpu_max_raw: str | None = Field(description="cpu.max 原始内容")
    finite: bool = Field(description="该级 cpu.max 是否为有限配额（false 即 max）")
    quota_millicores: int | None = Field(
        description="折算并向下取整后的毫核配额；max 时为 null"
    )
    declared_group_ids: list[str] = Field(
        description="位于该组及其后代中的申报组 id（共享本级限额的组）"
    )
    required_online_millicores: int = Field(
        description="子树内在线服务保底合计（毫核）"
    )
    used_millicores: int | None = Field(
        None, description="最优分摊下子树申报组实际占用合计；blocked 时为 null"
    )
    remaining_millicores: int | None = Field(None, description="有限配额剩余毫核")
    binding: bool = Field(description="该级限额是否被占满（used ≥ quota），即瓶颈级")


class PlanReasonView(BaseModel):
    code: str = Field(
        description=(
            "原因码：group_path_missing / cpuset_reading_unavailable / "
            "cpu_max_reading_unavailable / ancestor_cpu_max_unreadable / "
            "guarantee_exceeds_cpuset_capacity / ancestor_quota_below_guarantees / "
            "guarantee_placement_infeasible / no_residual_batch_capacity / plan_computed"
        )
    )
    message: str = Field(description="中文原因/结论说明")
    path: str | None = None
    kind: Literal["blocker", "info"] = Field("blocker")
    detail: dict[str, Any] = Field(default_factory=dict)


class CpuPlanView(BaseModel):
    status: Literal["granted", "blocked"] = Field(
        description="granted=试算成功并给出批任务最大额度；blocked=保底排不下或读数缺失，"
        "batch_max_millicores=0 且不予发放"
    )
    granted: bool
    batch_max_millicores: int = Field(
        description="批任务可用的最大毫核数（全局最优；blocked 时为 0）"
    )
    cpu_capacity_per_cpu_millicores: int = Field(description="每个逻辑 CPU 的合计上限（1000）")
    host_cpus: list[int] = Field(description="宿主根 cpuset 列出的逻辑 CPU（读数失败时为申报组并集）")
    cgroup_root: str
    cgroup_v2_root_detected: bool
    computed_at: str
    assumptions: list[str] = Field(description="试算口径与假设")
    reasons: list[PlanReasonView] = Field(description="阻塞原因或结论提示")
    groups: list[GroupAllocationView] = Field(description="各申报组的分摊明细（在线在前，批任务在后）")
    cpu_loads: list[CpuLoadView] = Field(description="每个逻辑 CPU 的合计负载与余量")
    quota_levels: list[QuotaLevelView] = Field(description="闭包链上每一级 cpu.max 限额与共享占用")


class GroupConfigLeafView(BaseModel):
    path: str
    exists: bool
    cpuset_raw: str | None = None
    allowed_cpus: list[int] = []
    cpuset_error: str | None = None
    dir_error: str | None = None
    cpu_max_raw: str | None = None
    quota_millicores_floored: int | None = None
    quota_finite: bool = False
    quota_error: str | None = None


class GroupConfigLevelView(BaseModel):
    path: str
    exists: bool
    cpu_max_raw: str | None = None
    quota_millicores_floored: int | None = None
    quota_finite: bool = False
    quota_error: str | None = None
    cpuset_raw: str | None = None
    allowed_cpus: list[int] = []
    cpuset_error: str | None = None
    dir_error: str | None = None


class GroupConfigView(BaseModel):
    requested_path: str
    normalized_path: str
    cgroup_root: str
    cgroup_v2_root_detected: bool
    leaf: GroupConfigLeafView
    chain_leaf_to_root: list[GroupConfigLevelView]
    root_cpuset_cpus: list[int] | None = None
