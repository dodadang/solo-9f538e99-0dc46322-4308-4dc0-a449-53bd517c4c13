"""CPU 容量试算 HTTP 层测试：/api/cpu-plan 与 /api/cgroup-groups/.../config。"""

from __future__ import annotations

from tests.fakefs import FakeFS


PLAN_BODY = {
    "online_services": [
        {"path": "/prod/order", "guaranteed_millicores": 1200},
        {"path": "/prod/pay", "guaranteed_millicores": 800},
    ],
    "batch": {"path": "/prod/batch"},
    "note": "api 自测",
}


def build_ancestor_tree(fakefs: FakeFS) -> None:
    fakefs.write_cpu_max("/", "max 100000")
    fakefs.write_cpuset("/", "0-7")
    fakefs.write_cpu_max("/prod", "300000 100000")  # 3000 毫核
    fakefs.write_cpuset("/prod", "0-7")
    fakefs.write_cpu_max("/prod/order", "max 100000")
    fakefs.write_cpuset("/prod/order", "0-3")
    fakefs.write_cpu_max("/prod/pay", "max 100000")
    fakefs.write_cpuset("/prod/pay", "4-7")
    fakefs.write_cpu_max("/prod/batch", "max 100000")
    fakefs.write_cpuset("/prod/batch", "0-7")


def test_cpu_plan_granted_over_http(client, fakefs: FakeFS):
    build_ancestor_tree(fakefs)
    resp = client.post("/api/cpu-plan", json=PLAN_BODY)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "granted"
    assert body["granted"] is True
    assert body["batch_max_millicores"] == 1000
    assert body["cpu_capacity_per_cpu_millicores"] == 1000
    assert body["host_cpus"] == list(range(8))
    assert len(body["groups"]) == 3
    online = {g["path"]: g for g in body["groups"] if g["role"] == "online"}
    assert online["/prod/order"]["allocated_millicores"] == 1200
    assert online["/prod/order"]["meets_guarantee"] is True
    assert online["/prod/pay"]["allocated_millicores"] == 800
    batch = next(g for g in body["groups"] if g["role"] == "batch")
    assert batch["allocated_millicores"] == 1000
    # 每 CPU 合计不超过 1000。
    for load in body["cpu_loads"]:
        assert load["used_millicores"] <= 1000
    # 祖先限额级被正确标记为瓶颈。
    prod = next(lv for lv in body["quota_levels"] if lv["path"] == "/prod")
    assert prod["quota_millicores"] == 3000 and prod["binding"] is True
    # 口径说明存在。
    assert any("cpuset.cpus.effective" in a for a in body["assumptions"])


def test_cpu_plan_blocked_returns_200_with_reasons(client, fakefs: FakeFS):
    build_ancestor_tree(fakefs)
    body_req = {
        "online_services": [{"path": "/missing/svc", "guaranteed_millicores": 500}],
        "batch": {"path": "/prod/batch"},
    }
    resp = client.post("/api/cpu-plan", json=body_req)
    # 格式合法的试算请求永远返回 200 + 结构化 blocked 结论，便于 /docs 演示。
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "blocked"
    assert body["granted"] is False
    assert body["batch_max_millicores"] == 0
    codes = {r["code"] for r in body["reasons"]}
    assert "group_path_missing" in codes
    assert all(r["message"] for r in body["reasons"])


def test_cpu_plan_validation_422(client, fakefs: FakeFS):
    build_ancestor_tree(fakefs)
    # 保底为 0 / 负数
    bad_zero = {**PLAN_BODY, "online_services": [{"path": "/prod/order", "guaranteed_millicores": 0}]}
    assert client.post("/api/cpu-plan", json=bad_zero).status_code == 422
    # 空在线列表
    assert client.post("/api/cpu-plan", json={
        "online_services": [], "batch": {"path": "/prod/batch"}}).status_code == 422
    # 路径含 .. 逃逸
    bad_path = {**PLAN_BODY, "online_services": [
        {"path": "/prod/../etc", "guaranteed_millicores": 100}]}
    assert client.post("/api/cpu-plan", json=bad_path).status_code == 422
    # 缺少 batch
    assert client.post("/api/cpu-plan", json={"online_services": PLAN_BODY["online_services"]}
                       ).status_code == 422
    # 字段类型错误
    bad_type = {
        "online_services": [{"path": "/prod/order", "guaranteed_millicores": "many"}],
        "batch": {"path": "/prod/batch"},
    }
    assert client.post("/api/cpu-plan", json=bad_type).status_code == 422


def test_group_config_endpoint(client, fakefs: FakeFS):
    build_ancestor_tree(fakefs)
    resp = client.get("/api/cgroup-groups/prod/order/config")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["normalized_path"] == "/prod/order"
    assert body["leaf"]["allowed_cpus"] == [0, 1, 2, 3]
    assert body["leaf"]["cpuset_raw"] == "0-3"
    assert body["leaf"]["quota_millicores_floored"] is None  # max
    paths = [lv["path"] for lv in body["chain_leaf_to_root"]]
    assert paths == ["/prod/order", "/prod", "/"]
    prod_level = next(lv for lv in body["chain_leaf_to_root"] if lv["path"] == "/prod")
    assert prod_level["quota_millicores_floored"] == 3000
    assert body["root_cpuset_cpus"] == list(range(8))


def test_plan_endpoint_in_openapi_and_docs(client):
    openapi = client.get("/openapi.json").json()
    assert "/api/cpu-plan" in openapi["paths"]
    post = openapi["paths"]["/api/cpu-plan"]["post"]
    assert post["tags"] == ["CPU 容量试算"]
    assert client.get("/docs").status_code == 200
    # 请求体模型包含中文描述与示例。
    schema_name = post["requestBody"]["content"]["application/json"]["schema"]["$ref"].split("/")[-1]
    schema = openapi["components"]["schemas"][schema_name]
    assert "online_services" in schema["properties"]
