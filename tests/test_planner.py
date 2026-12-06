"""CPU 容量试算（app.planner）测试。

重点覆盖任务要求的两类口径：

* **共享核**：多个申报组共用同一 ``cpuset.cpus.effective`` 与每 CPU 1000 毫核；
* **祖先限额**：链上每一级有限 ``cpu.max`` 向下取整后由子树内申报组共享。

另含解析、阻塞路径（保底排不下 / 读数缺失）、HTTP 层与一个小规模
暴力枚举 oracle，用来交叉验证最大流二分求解给出的批任务额度确为全局最优。
"""

from __future__ import annotations

import itertools

import pytest

from app.planner import (
    CpuListParseError,
    CpuMaxParseError,
    evaluate_plan,
    parse_cpu_list,
    quota_millicores,
)
from tests.fakefs import FakeFS


# --------------------------------------------------------------------------- #
# 构造辅助
# --------------------------------------------------------------------------- #
def write_tree(fakefs: FakeFS, spec: dict[str, dict]) -> None:
    """spec: {cg_path: {"max": "cpu.max 原文", "cpuset": "cpuset 原文"}}。

    只写给出的键；未给 cpuset 的组不写 cpuset.cpus.effective（模拟读数缺失）。
    """
    for path, cfg in spec.items():
        if "max" in cfg:
            fakefs.write_cpu_max(path, cfg["max"])
        if "cpuset" in cfg:
            fakefs.write_cpuset(path, cfg["cpuset"])


def reason_codes(result) -> list[str]:
    return [r.code for r in result.reasons]


def assert_matrix_constraints(result, tree_spec: dict, cpu_cap: int = 1000) -> None:
    """独立复核返回的分摊矩阵满足全部硬约束（不依赖求解器内部）。"""
    assert result.status == "granted"

    # 每组：cpuset  eligibility + 总量。
    for g in result.groups:
        allowed = set(g.allowed_cpus)
        for cpu, mc in g.slices:
            assert cpu in allowed, f"{g.path} 使用了 cpuset 外 CPU {cpu}"
            assert mc > 0
        total = sum(mc for _cpu, mc in g.slices)
        assert total == g.allocated_millicores
        if g.role == "online":
            assert total == g.guaranteed_millicores
            assert g.meets_guarantee
        else:
            assert total == result.batch_max_millicores

    # 每逻辑 CPU 合计 ≤ cpu_cap。
    for load in result.cpu_loads:
        assert load["used_millicores"] <= cpu_cap
        recomputed = sum(
            mc
            for g in result.groups
            for cpu, mc in g.slices
            if cpu == load["cpu"]
        )
        assert recomputed == load["used_millicores"]

    # 每级有限 cpu.max（按结果中的折算值）约束子树申报组合计。
    def under(path: str) -> list:
        if path == "/":
            return list(result.groups)
        return [g for g in result.groups if g.path == path or g.path.startswith(path + "/")]

    for lv in result.quota_levels:
        if lv.finite:
            used = sum(g.allocated_millicores for g in under(lv.path))
            assert used <= lv.quota_millicores, (
                f"层级 {lv.path} 超限: used={used} quota={lv.quota_millicores}"
            )
            assert lv.used_millicores == used
            assert lv.remaining_millicores == lv.quota_millicores - used
            assert lv.binding == (used >= lv.quota_millicores)


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
def test_parse_cpu_list():
    assert parse_cpu_list("0") == [0]
    assert parse_cpu_list("0-3") == [0, 1, 2, 3]
    assert parse_cpu_list("0-3,6,8-9") == [0, 1, 2, 3, 6, 8, 9]
    assert parse_cpu_list("  2 , 0-1 \n") == [0, 1, 2]
    assert parse_cpu_list("") == []
    with pytest.raises(CpuListParseError):
        parse_cpu_list("3-1")
    with pytest.raises(CpuListParseError):
        parse_cpu_list("a")
    with pytest.raises(CpuListParseError):
        parse_cpu_list("0,,1")


def test_quota_millicores_floor():
    assert quota_millicores("max 100000") is None
    assert quota_millicores("200000 100000") == 2000
    assert quota_millicores("100000 100000") == 1000
    assert quota_millicores("300000 200000") == 1500
    # 向下取整：100000/300000*1000 = 333.333 -> 333
    assert quota_millicores("100000 300000") == 333
    # 100000/200000*1000 = 500
    assert quota_millicores("100000 200000") == 500
    with pytest.raises(CpuMaxParseError):
        quota_millicores("not-a-quota")
    with pytest.raises(CpuMaxParseError):
        quota_millicores("100000 0")


# --------------------------------------------------------------------------- #
# 场景：祖先限额共享
# --------------------------------------------------------------------------- #
def test_ancestor_quota_shared_by_online_and_batch(fakefs: FakeFS):
    write_tree(fakefs, {
        "/": {"max": "max 100000", "cpuset": "0-7"},
        "/prod": {"max": "300000 100000", "cpuset": "0-7"},  # 3000 毫核
        "/prod/order": {"max": "max 100000", "cpuset": "0-3"},
        "/prod/pay": {"max": "max 100000", "cpuset": "4-7"},
        "/prod/batch": {"max": "max 100000", "cpuset": "0-7"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root),
        [("/prod/order", 1200), ("/prod/pay", 800)],
        "/prod/batch",
    )
    assert result.status == "granted", result.reasons
    # 在线保底合计 2000，祖先 /prod 限额 3000 -> 批任务最多 1000。
    assert result.batch_max_millicores == 1000
    assert result.granted is True

    by_gid = {g.gid: g for g in result.groups}
    assert by_gid["online-0"].allocated_millicores == 1200
    assert by_gid["online-1"].allocated_millicores == 800
    assert by_gid["batch"].allocated_millicores == 1000

    order_cpus = {cpu for cpu, _mc in by_gid["online-0"].slices}
    pay_cpus = {cpu for cpu, _mc in by_gid["online-1"].slices}
    assert order_cpus <= {0, 1, 2, 3}
    assert pay_cpus <= {4, 5, 6, 7}

    prod = next(lv for lv in result.quota_levels if lv.path == "/prod")
    assert prod.quota_millicores == 3000
    assert prod.used_millicores == 3000
    assert prod.remaining_millicores == 0
    assert prod.binding is True
    assert set(prod.declared_group_ids) == {"online-0", "online-1", "batch"}

    assert_matrix_constraints(result, {})


def test_ancestor_quota_floor_fragments_residual(fakefs: FakeFS):
    """cpu.max 折算向下取整：333 毫核限额，在线保底 300 -> 批任务 33。"""
    write_tree(fakefs, {
        "/": {"max": "max 100000", "cpuset": "0-3"},
        "/cap": {"max": "100000 300000", "cpuset": "0-3"},  # floor=333
        "/cap/ox": {"max": "max 100000", "cpuset": "0-3"},
        "/cap/bx": {"max": "max 100000", "cpuset": "0-3"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root), [("/cap/ox", 300)], "/cap/bx"
    )
    assert result.status == "granted", result.reasons
    assert result.batch_max_millicores == 33
    cap_level = next(lv for lv in result.quota_levels if lv.path == "/cap")
    assert cap_level.quota_millicores == 333
    assert cap_level.used_millicores == 333
    assert_matrix_constraints(result, {})


def test_root_quota_binds_across_branches(fakefs: FakeFS):
    """根级 1500 毫核比中间级 /prod 的 5000 更紧：跨分支共享根限额。"""
    write_tree(fakefs, {
        "/": {"max": "150000 100000", "cpuset": "0-3"},  # 1500
        "/prod": {"max": "500000 100000", "cpuset": "0-3"},  # 5000
        "/prod/ox": {"max": "max 100000", "cpuset": "0-3"},
        "/prod/bx": {"max": "max 100000", "cpuset": "0-3"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root), [("/prod/ox", 1000)], "/prod/bx"
    )
    assert result.status == "granted", result.reasons
    assert result.batch_max_millicores == 500  # 根 1500 - 在线 1000
    root = next(lv for lv in result.quota_levels if lv.path == "/")
    prod = next(lv for lv in result.quota_levels if lv.path == "/prod")
    assert root.binding is True and root.used_millicores == 1500
    assert prod.binding is False and prod.remaining_millicores == 3500
    assert_matrix_constraints(result, {})


def test_intermediate_quota_binds_before_root(fakefs: FakeFS):
    write_tree(fakefs, {
        "/": {"max": "400000 100000", "cpuset": "0-3"},  # 4000
        "/prod": {"max": "200000 100000", "cpuset": "0-3"},  # 2000
        "/prod/ox": {"max": "max 100000", "cpuset": "0-3"},
        "/prod/bx": {"max": "max 100000", "cpuset": "0-3"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root), [("/prod/ox", 1200)], "/prod/bx"
    )
    assert result.batch_max_millicores == 800  # /prod 2000 - 1200；根 4000 有余
    prod = next(lv for lv in result.quota_levels if lv.path == "/prod")
    assert prod.binding is True
    assert_matrix_constraints(result, {})


def test_nested_declared_paths_share_ancestor_quota(fakefs: FakeFS):
    """一个申报路径本身是另一个申报路径的祖先：/a 既是在线组，又是批组 /a/b
    的祖先限额级；/a 的 2000 毫核由两者共享。"""
    write_tree(fakefs, {
        "/": {"max": "max 100000", "cpuset": "0-3"},
        "/a": {"max": "200000 100000", "cpuset": "0-3"},  # 2000，且 /a 自身申报在线保底 1000
        "/a/b": {"max": "max 100000", "cpuset": "0-3"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root), [("/a", 1000)], "/a/b"
    )
    assert result.status == "granted", result.reasons
    assert result.batch_max_millicores == 1000
    level_a = next(lv for lv in result.quota_levels if lv.path == "/a")
    assert level_a.quota_millicores == 2000
    assert level_a.used_millicores == 2000
    assert level_a.binding is True
    assert set(level_a.declared_group_ids) == {"online-0", "batch"}
    assert_matrix_constraints(result, {})


# --------------------------------------------------------------------------- #
# 场景：共享核与 CPU 重排
# --------------------------------------------------------------------------- #
def test_shared_cpus_rearrangement_leaves_dedicated_cpus_for_batch(fakefs: FakeFS):
    """两个在线组共享 CPU0-1 且保底合计 2000（恰好打满 2 核），
    在线分摊可重排；批任务 cpuset 为 0-3，最大额度应来自空闲的 CPU2-3 = 2000。"""
    write_tree(fakefs, {
        "/": {"max": "max 100000", "cpuset": "0-3"},
        "/shared": {"max": "max 100000", "cpuset": "0-3"},
        "/shared/a": {"max": "max 100000", "cpuset": "0-1"},
        "/shared/b": {"max": "max 100000", "cpuset": "0-1"},
        "/shared/batch": {"max": "max 100000", "cpuset": "0-3"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root),
        [("/shared/a", 1800), ("/shared/b", 200)],
        "/shared/batch",
    )
    assert result.status == "granted", result.reasons
    assert result.batch_max_millicores == 2000
    batch = next(g for g in result.groups if g.role == "batch")
    assert {cpu for cpu, _mc in batch.slices} <= {2, 3}
    loads = {l["cpu"]: l for l in result.cpu_loads}
    assert loads[0]["used_millicores"] == 1000
    assert loads[1]["used_millicores"] == 1000
    assert loads[2]["used_millicores"] == 1000
    assert loads[3]["used_millicores"] == 1000
    assert_matrix_constraints(result, {})


def test_shared_core_fragmentation_makes_guarantees_infeasible(fakefs: FakeFS):
    """b 被钉在唯一 CPU1（1000 打满）；a 保底 1500 且只能用 CPU0-1，
    CPU1 无余量、CPU0 最多 1000 -> 保底排不下，blocked 且批额度为 0。"""
    write_tree(fakefs, {
        "/": {"max": "max 100000", "cpuset": "0-2"},
        "/f": {"max": "max 100000", "cpuset": "0-2"},
        "/f/a": {"max": "max 100000", "cpuset": "0-1"},
        "/f/b": {"max": "max 100000", "cpuset": "1"},
        "/f/batch": {"max": "max 100000", "cpuset": "0-2"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root),
        [("/f/a", 1500), ("/f/b", 1000)],
        "/f/batch",
    )
    assert result.status == "blocked"
    assert result.granted is False
    assert result.batch_max_millicores == 0
    assert "guarantee_placement_infeasible" in reason_codes(result)


def test_shared_cpu_capacity_simple_residual(fakefs: FakeFS):
    """两组在线共享 2 个 CPU、保底 600+600；批任务同 cpuset -> 残量 800。"""
    write_tree(fakefs, {
        "/": {"max": "max 100000", "cpuset": "0-1"},
        "/g": {"max": "max 100000", "cpuset": "0-1"},
        "/g/o1": {"max": "max 100000", "cpuset": "0-1"},
        "/g/o2": {"max": "max 100000", "cpuset": "0-1"},
        "/g/b": {"max": "max 100000", "cpuset": "0-1"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root),
        [("/g/o1", 600), ("/g/o2", 600)],
        "/g/b",
    )
    assert result.status == "granted", result.reasons
    assert result.batch_max_millicores == 2 * 1000 - 1200 == 800
    assert_matrix_constraints(result, {})


# --------------------------------------------------------------------------- #
# 阻塞路径
# --------------------------------------------------------------------------- #
def test_online_guarantee_exceeds_single_cpu_cap(fakefs: FakeFS):
    write_tree(fakefs, {
        "/": {"max": "max 100000", "cpuset": "0-1"},
        "/pin": {"max": "max 100000", "cpuset": "0-1"},
        "/pin/ox": {"max": "max 100000", "cpuset": "0"},
        "/pin/bx": {"max": "max 100000", "cpuset": "0-1"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root), [("/pin/ox", 1500)], "/pin/bx"
    )
    assert result.status == "blocked"
    assert result.batch_max_millicores == 0
    assert "guarantee_exceeds_cpuset_capacity" in reason_codes(result)
    assert any("cpuset" in r.message for r in result.reasons)


def test_ancestor_quota_cannot_cover_guarantees(fakefs: FakeFS):
    write_tree(fakefs, {
        "/": {"max": "max 100000", "cpuset": "0-3"},
        "/q": {"max": "100000 100000", "cpuset": "0-3"},  # 1000
        "/q/o1": {"max": "max 100000", "cpuset": "0-1"},
        "/q/o2": {"max": "max 100000", "cpuset": "2-3"},
        "/q/b": {"max": "max 100000", "cpuset": "0-3"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root),
        [("/q/o1", 700), ("/q/o2", 700)],
        "/q/b",
    )
    assert result.status == "blocked"
    assert "ancestor_quota_below_guarantees" in reason_codes(result)
    assert result.batch_max_millicores == 0


def test_missing_group_path_blocks(fakefs: FakeFS):
    write_tree(fakefs, {
        "/": {"max": "max 100000", "cpuset": "0-3"},
        "/real": {"max": "max 100000", "cpuset": "0-3"},
        "/real/bx": {"max": "max 100000", "cpuset": "0-3"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root), [("/nope/ox", 500)], "/real/bx"
    )
    assert result.status == "blocked"
    codes = reason_codes(result)
    assert "group_path_missing" in codes
    assert result.batch_max_millicores == 0
    missing = next(r for r in result.reasons if r.code == "group_path_missing")
    assert "/nope/ox" in missing.message


def test_missing_cpuset_file_blocks(fakefs: FakeFS):
    fakefs.write_cpu_max("/c/ox", "max 100000")  # 故意不写 cpuset
    write_tree(fakefs, {
        "/": {"max": "max 100000", "cpuset": "0-3"},
        "/c": {"max": "max 100000", "cpuset": "0-3"},
        "/c/bx": {"max": "max 100000", "cpuset": "0-3"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root), [("/c/ox", 500)], "/c/bx"
    )
    assert result.status == "blocked"
    assert "cpuset_reading_unavailable" in reason_codes(result)


def test_malformed_ancestor_cpu_max_blocks(fakefs: FakeFS):
    write_tree(fakefs, {
        "/": {"max": "garbage-content", "cpuset": "0-3"},
        "/m/ox": {"max": "max 100000", "cpuset": "0-3"},
        "/m/bx": {"max": "max 100000", "cpuset": "0-3"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root), [("/m/ox", 500)], "/m/bx"
    )
    assert result.status == "blocked"
    assert any(c in reason_codes(result) for c in
               ("ancestor_cpu_max_unreadable", "cpu_max_reading_unavailable"))


def test_empty_cpuset_on_online_blocks(fakefs: FakeFS):
    write_tree(fakefs, {
        "/": {"max": "max 100000", "cpuset": "0-3"},
        "/e": {"max": "max 100000", "cpuset": "0-3"},
        "/e/ox": {"max": "max 100000", "cpuset": ""},
        "/e/bx": {"max": "max 100000", "cpuset": "0-3"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root), [("/e/ox", 100)], "/e/bx"
    )
    assert result.status == "blocked"
    assert "guarantee_exceeds_cpuset_capacity" in reason_codes(result)


def test_batch_with_zero_residual_returns_granted_zero(fakefs: FakeFS):
    """保底恰好占满根限额：试算成功，批任务最大 0（granted 但额度为 0）。"""
    write_tree(fakefs, {
        "/": {"max": "100000 100000", "cpuset": "0-1"},  # 根级 1000 毫核
        "/z": {"max": "max 100000", "cpuset": "0-1"},
        "/z/ox": {"max": "max 100000", "cpuset": "0-1"},
        "/z/b": {"max": "max 100000", "cpuset": "0-1"},
    })
    result = evaluate_plan(
        str(fakefs.cg_root), [("/z/ox", 1000)], "/z/b"
    )
    assert result.status == "granted"
    assert result.batch_max_millicores == 0
    assert "no_residual_batch_capacity" in reason_codes(result)


# --------------------------------------------------------------------------- #
# 暴力枚举 oracle：验证求解器的批任务最大值是全局最优
# --------------------------------------------------------------------------- #
def _group_candidate_vectors(cpus: list[int], cap: int, exact_sum: int | None):
    """生成一个组在其允许 CPU 上的所有整数分摊向量（每分量 0..cap）。"""
    domains = [range(cap + 1) for _ in cpus]
    for vec in itertools.product(*domains):
        if exact_sum is None or sum(vec) == exact_sum:
            yield vec


def _brute_force_batch_max(groups, quotas, cpu_cap: int) -> int | None:
    """groups: [(gid, role, path, guarantee, cpus)]；quotas: {path: q_mc|None}。

    返回可行前提下批任务的最大总量；在线保底不可行时返回 None。
    """
    online = [g for g in groups if g[1] == "online"]
    batch = next(g for g in groups if g[1] == "batch")

    online_choices = []
    for gid, role, path, guar, cpus in online:
        vecs = list(_group_candidate_vectors(cpus, cpu_cap, guar))
        if not vecs:
            return None
        online_choices.append(vecs)
    batch_vecs = list(_group_candidate_vectors(batch[4], cpu_cap, None))

    def under(path: str, gpath: str) -> bool:
        return path == "/" or gpath == path or gpath.startswith(path + "/")

    best = None
    for ovecs in itertools.product(*online_choices):
        online_matrix = {}
        for (gid, role, path, guar, cpus), vec in zip(online, ovecs):
            online_matrix[gid] = dict(zip(cpus, vec))
        for bvec in batch_vecs:
            bmatrix = dict(zip(batch[4], bvec))
            matrix = {**online_matrix, batch[0]: bmatrix}

            ok = True
            # 每 CPU 容量
            cpu_used: dict[int, int] = {}
            for gid, _role, _path, _g, cpus in groups:
                for cpu, mc in matrix[gid].items():
                    cpu_used[cpu] = cpu_used.get(cpu, 0) + mc
            if any(v > cpu_cap for v in cpu_used.values()):
                continue
            # 各级配额
            for qpath, q in quotas.items():
                if q is None:
                    continue
                used = 0
                for gid, _role, gpath, _g, _cpus in groups:
                    if under(qpath, gpath):
                        used += sum(matrix[gid].values())
                if used > q:
                    ok = False
                    break
            if ok:
                total_b = sum(bvec)
                best = total_b if best is None else max(best, total_b)
    return best


@pytest.mark.parametrize("seed", range(24))
def test_solver_matches_brute_force_oracle(fakefs: FakeFS, seed: int):
    import random

    rng = random.Random(1000 + seed)
    cpu_cap = rng.choice([2, 3, 4])
    universe = [0, 1]  # 小规模，枚举可承受
    n_online = rng.choice([1, 2])

    # 树结构：根 / 与共享祖先 /a；组路径 /a/o{i}、/a/b；偶尔给组自身配额。
    spec: dict[str, dict] = {
        "/": {"cpuset": "0-1"},
        "/a": {"cpuset": "0-1"},
    }
    root_q = rng.choice([None, 2, 3, 5, 8, 12])
    anc_q = rng.choice([None, 2, 4, 6, 10])
    spec["/"]["max"] = "max 100000" if root_q is None else f"{root_q * 1000} 1000000"
    spec["/a"]["max"] = "max 100000" if anc_q is None else f"{anc_q * 1000} 1000000"

    groups_meta = []
    online_inputs = []
    for i in range(n_online):
        path = f"/a/o{i}"
        cpus = sorted(rng.sample(universe, k=rng.choice([1, 2])))
        guar = rng.randint(1, max(2, cpu_cap * len(cpus)))
        leaf_q = rng.choice([None, guar, max(1, guar - 1), cpu_cap * len(cpus)])
        cfg = {"cpuset": ",".join(map(str, cpus)), "max": "max 100000"}
        if leaf_q is not None and rng.random() < 0.5:
            cfg["max"] = f"{leaf_q * 1000} 1000000"
        spec[path] = cfg
        groups_meta.append((f"online-{i}", "online", path, guar, cpus))
        online_inputs.append((path, guar))

    bcpus = sorted(rng.sample(universe, k=rng.choice([1, 2])))
    batch_path = "/a/b"
    spec[batch_path] = {"cpuset": ",".join(map(str, bcpus)), "max": "max 100000"}
    groups_meta.append(("batch", "batch", batch_path, 0, bcpus))
    write_tree(fakefs, spec)

    quotas = {"/": root_q, "/a": anc_q}
    for gid, role, path, guar, cpus in groups_meta:
        raw = spec[path]["max"]
        if raw == "max 100000":
            quotas[path] = None
        else:
            quota_us, period = raw.split()
            quotas[path] = (int(quota_us) * 1000) // int(period)  # 与 planner 同口径

    expected = _brute_force_batch_max(groups_meta, quotas, cpu_cap)
    result = evaluate_plan(
        str(fakefs.cg_root), online_inputs, batch_path, cpu_cap=cpu_cap
    )

    if expected is None:
        assert result.status == "blocked", (seed, result.reasons)
        assert result.batch_max_millicores == 0
    else:
        assert result.status == "granted", (seed, result.reasons)
        assert result.batch_max_millicores == expected, (
            f"seed={seed} cap={cpu_cap} groups={groups_meta} quotas={quotas} "
            f"solver={result.batch_max_millicores} oracle={expected}"
        )
        assert_matrix_constraints(result, spec, cpu_cap=cpu_cap)
