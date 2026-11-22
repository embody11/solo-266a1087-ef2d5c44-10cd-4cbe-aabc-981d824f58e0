"""API 端到端测试：登记、冲突回滚、循环拒绝、缺单待补、上下界与分配单核对。"""
import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    from app.main import app
    with TestClient(app) as c:
        yield c


def register(client, docs, expect=201):
    resp = client.post("/api/documents", json={"documents": docs})
    assert resp.status_code == expect, resp.text
    return resp.json() if expect == 201 else resp


def incoming(batch, weight):
    return {"type": "incoming", "batch": batch, "weight": weight}


def process(inputs, outputs):
    return {"type": "process",
            "inputs": [{"batch": b, "weight": w} for b, w in inputs],
            "outputs": [{"batch": b, "weight": w} for b, w in outputs]}


def shipment(batch, weight):
    return {"type": "shipment", "batch": batch, "weight": weight}


def trace(client, batch, expect=200):
    resp = client.get(f"/api/trace/{batch}")
    assert resp.status_code == expect, resp.text
    return resp.json() if expect == 200 else resp


def by_batch(shipments):
    return {s["batch"]: s for s in shipments}


def check_witness(witness, weights, defective, defective_weight, target, extreme):
    """分配单必须：总量出自不合格批、不超各批称重、逐工序守恒、目标批等于极值。"""
    bg = witness["batch_grams"]
    assert bg[defective] == defective_weight
    for b, g in bg.items():
        assert 0 <= g <= weights[b], (b, g)
    assert bg.get(target, 0) == extreme
    for p in witness["processes"]:
        assert sum(p["input_grams"].values()) == sum(p["output_grams"].values())
        for b, g in list(p["input_grams"].items()) + list(p["output_grams"].items()):
            assert 0 <= g <= weights[b], (b, g)


# 混炼分装 + 回炉场景：
#   A(1000,不合格) + X(500) --P1--> B(900) + C(600)
#   C(600) --P2--> S1(400) + R(200)
#   R(200) + Y(300) --P3--> S2(500)     （R 回炉）
#   发货: B, S1, S2
MAIN_DOCS = [
    incoming("A", 1000), incoming("X", 500), incoming("Y", 300),
    process([("A", 1000), ("X", 500)], [("B", 900), ("C", 600)]),
    process([("C", 600)], [("S1", 400), ("R", 200)]),
    process([("R", 200), ("Y", 300)], [("S2", 500)]),
    shipment("B", 900), shipment("S1", 400), shipment("S2", 500),
]
MAIN_WEIGHTS = {"A": 1000, "X": 500, "Y": 300, "B": 900, "C": 600,
                "S1": 400, "R": 200, "S2": 500}


def test_trace_bounds_and_witnesses(client):
    register(client, MAIN_DOCS)
    body = trace(client, "A")
    assert body["defective_weight"] == 1000
    got = by_batch(body["shipments"])
    assert set(got) == {"B", "S1", "S2"}
    assert (got["B"]["min_grams"], got["B"]["max_grams"]) == (400, 900)
    assert (got["S1"]["min_grams"], got["S1"]["max_grams"]) == (0, 400)
    assert (got["S2"]["min_grams"], got["S2"]["max_grams"]) == (0, 200)
    for batch, entry in got.items():
        assert entry["status"] == "ok"
        check_witness(entry["min_witness"], MAIN_WEIGHTS, "A", 1000,
                      batch, entry["min_grams"])
        check_witness(entry["max_witness"], MAIN_WEIGHTS, "A", 1000,
                      batch, entry["max_grams"])


def test_trace_other_incoming(client):
    register(client, MAIN_DOCS)
    got = by_batch(trace(client, "X")["shipments"])
    assert (got["B"]["min_grams"], got["B"]["max_grams"]) == (0, 500)
    assert (got["S1"]["min_grams"], got["S1"]["max_grams"]) == (0, 400)
    assert (got["S2"]["min_grams"], got["S2"]["max_grams"]) == (0, 200)
    # Y 只经 P3 流向 S2，且 S2 是其唯一出口：300 克必然全部落在 S2
    got_y = by_batch(trace(client, "Y")["shipments"])
    assert (got_y["B"]["min_grams"], got_y["B"]["max_grams"]) == (0, 0)
    assert (got_y["S1"]["min_grams"], got_y["S1"]["max_grams"]) == (0, 0)
    assert (got_y["S2"]["min_grams"], got_y["S2"]["max_grams"]) == (300, 300)


def test_late_source_pending_then_resolved(client):
    register(client, [
        incoming("D", 100), incoming("E", 70),
        process([("D", 100)], [("M", 100)]),
        process([("M", 100), ("Y", 50)], [("S", 150)]),  # Y 来源缺单
        shipment("S", 150), shipment("E", 70),
    ])
    got = by_batch(trace(client, "D")["shipments"])
    assert got["S"] == {"batch": "S", "status": "pending", "missing_batches": ["Y"]}
    # 其他已发批照常给出上下界
    assert got["E"]["status"] == "ok"
    assert (got["E"]["min_grams"], got["E"]["max_grams"]) == (0, 0)
    # 补齐来源后即可查到结果
    register(client, [incoming("Y", 50)])
    got = by_batch(trace(client, "D")["shipments"])
    assert got["S"]["status"] == "ok"
    assert (got["S"]["min_grams"], got["S"]["max_grams"]) == (100, 100)
    check_witness(got["S"]["min_witness"],
                  {"D": 100, "M": 100, "Y": 50, "S": 150, "E": 70},
                  "D", 100, "S", 100)


def test_pending_self_when_shipped_without_source(client):
    register(client, [incoming("D", 10), shipment("Z", 5)])  # Z 无任何来源单
    got = by_batch(trace(client, "D")["shipments"])
    assert got["Z"] == {"batch": "Z", "status": "pending", "missing_batches": ["Z"]}


def test_weight_conflict_rolls_back(client):
    register(client, [incoming("A", 100)])
    resp = register(client, [process([("A", 150)], [("B", 150)])], expect=409)
    assert "重量冲突" in resp.json()["detail"]
    batch = client.get("/api/batches/A").json()
    assert batch["weight"] == 100
    assert batch["destination"] == {"type": "none"}
    assert client.get("/api/batches/B").status_code == 404


def test_cycle_rejected(client):
    resp = register(client, [
        process([("A", 100)], [("B", 100)]),
        process([("B", 100)], [("C", 100)]),
        process([("C", 100)], [("A", 100)]),  # A<-P3, 形成 A->P1->B->P2->C->P3->A
    ], expect=409)
    assert "循环" in resp.json()["detail"]
    assert client.get("/api/batches/B").status_code == 404


def test_unbalanced_process_rejected(client):
    resp = register(client, [process([("A", 100)], [("B", 90)])], expect=422)
    assert "不等于" in str(resp.json())


def test_process_structure_rejected(client):
    assert register(client, [process([("A", 50), ("A", 50)], [("B", 100)])],
                    expect=422).status_code == 422  # 投入重复
    assert register(client, [process([("A", 100)], [("A", 100)])],
                    expect=422).status_code == 422  # 投入产出重叠
    assert register(client, [{"type": "incoming", "batch": "A", "weight": 0}],
                    expect=422).status_code == 422  # 重量非正整数
    assert register(client, [{"type": "incoming", "batch": "A", "weight": 1.5}],
                    expect=422).status_code == 422


def test_duplicate_source_and_destination(client):
    register(client, [incoming("A", 100), process([("A", 100)], [("B", 100)]),
                      shipment("B", 100)])
    assert register(client, [incoming("A", 100)], expect=409).status_code == 409
    assert register(client, [process([("X", 1)], [("B", 1)])],
                    expect=409).status_code == 409   # B 已有来源
    assert register(client, [process([("B", 100)], [("C", 100)])],
                    expect=409).status_code == 409   # B 已有去向
    assert register(client, [shipment("B", 100)], expect=409).status_code == 409


def test_atomicity_across_documents(client):
    register(client, [shipment("K", 5)])
    resp = register(client, [incoming("N", 10), shipment("K", 5)], expect=409)
    assert "已有去向" in resp.json()["detail"]
    assert client.get("/api/batches/N").status_code == 404  # 整次不生效


def test_same_request_late_source_and_shipment(client):
    # 同一请求内：工序先用料、进料后补、产出即发货
    result = register(client, [
        process([("A", 100)], [("B", 60), ("C", 40)]),
        incoming("A", 100),
        shipment("B", 60),
    ])
    assert result["batches_created"] == ["A", "B", "C"]
    got = by_batch(trace(client, "A")["shipments"])
    assert (got["B"]["min_grams"], got["B"]["max_grams"]) == (60, 60)


def test_trace_query_errors(client):
    register(client, [process([("A", 100)], [("B", 100)])])
    assert trace(client, "ZZ", expect=404).status_code == 404
    assert trace(client, "B", expect=400).status_code == 400  # B 不是进料批


def test_direct_shipment_of_incoming(client):
    register(client, [incoming("A", 100), shipment("A", 100)])
    got = by_batch(trace(client, "A")["shipments"])
    assert (got["A"]["min_grams"], got["A"]["max_grams"]) == (100, 100)


def test_batch_and_process_endpoints(client):
    ids = register(client, MAIN_DOCS)
    b = client.get("/api/batches/C").json()
    assert b["weight"] == 600
    assert b["source"] == {"type": "process", "process_id": ids["process_ids"][0]}
    assert b["destination"] == {"type": "process", "process_id": ids["process_ids"][1]}
    p = client.get(f"/api/processes/{ids['process_ids'][0]}").json()
    assert {x["batch_no"] for x in p["inputs"]} == {"A", "X"}
    assert {x["batch_no"] for x in p["outputs"]} == {"B", "C"}
    assert sum(x["weight"] for x in p["inputs"]) == sum(x["weight"] for x in p["outputs"])
    ships = client.get("/api/shipments").json()["shipments"]
    assert {s["batch_no"] for s in ships} == {"B", "S1", "S2"}


# ---------------- 退货登记 ----------------

def ret(shipment_ref, batch, weight):
    return {"type": "return", "shipment_id": shipment_ref,
            "batch": batch, "weight": weight}


def check_return_witness(witness, weights, defective, defective_weight, shipped, retained=None):
    """退货后的分配单：不超称重、逐工序守恒、发出=各次退回+留存。"""
    bg = witness["batch_grams"]
    assert bg[defective] == defective_weight
    for b, g in bg.items():
        assert 0 <= g <= weights[b], (b, g)
    for p in witness["processes"]:
        assert sum(p["input_grams"].values()) == sum(p["output_grams"].values())
    for s in witness["shipments"]:
        assert s["shipped_grams"] == bg[s["batch"]]
        assert s["shipped_grams"] == sum(r["grams"] for r in s["returns"]) + s["retained_grams"]
    if retained is not None:
        target = next(s for s in witness["shipments"] if s["batch"] == shipped)
        assert target["retained_grams"] == retained


def test_return_registration_and_batch_source(client):
    ids = register(client, [incoming("A", 1000), process([("A", 1000)], [("B", 1000)]),
                            shipment("B", 1000)])
    sid = ids["shipment_ids"][0]
    out = register(client, [ret(sid, "R1", 300)])
    assert out["return_ids"]
    assert out["returns_registered"][0]["batch"] == "R1"
    info = client.get("/api/batches/R1").json()
    assert info["weight"] == 300
    assert info["source"] == {"type": "return", "return_id": out["return_ids"][0],
                              "shipment_id": sid, "shipment_batch": "B"}
    assert info["destination"] == {"type": "none"}
    # 退回批可继续投料或发货
    register(client, [process([("R1", 300)], [("S", 300)]), shipment("S", 300)])
    assert client.get("/api/batches/R1").json()["destination"]["type"] == "process"


def test_return_cumulative_limit_and_atomicity(client):
    ids = register(client, [incoming("A", 1000), shipment("A", 1000)])
    sid = ids["shipment_ids"][0]
    register(client, [ret(sid, "R1", 400)])
    # 单次不超，但累计 400+601 > 1000：整次不生效
    resp = register(client, [ret(sid, "R2", 601), incoming("N", 10)], expect=409)
    assert "超过" in resp.json()["detail"]
    assert client.get("/api/batches/R2").status_code == 404
    assert client.get("/api/batches/N").status_code == 404
    register(client, [ret(sid, "R2", 600)])
    resp = register(client, [ret(sid, "R3", 1)], expect=409)
    assert "超过" in resp.json()["detail"]
    assert client.get("/api/batches/R3").status_code == 404
    # 单次即超过原称重
    assert register(client, [ret(sid, "R4", 1001)], expect=409).status_code == 409


def test_return_same_request_and_batch_conflicts(client):
    out = register(client, [
        incoming("A", 100), shipment("A", 100),
        ret("A", "R", 40),                     # 用原发货批号引用本次登记的发货单
        ret("A", "R2", 60),
    ])
    assert sorted(x["batch"] for x in out["returns_registered"]) == ["R", "R2"]
    assert client.get("/api/batches/R").json()["weight"] == 40
    # 退回批号已有来源 / 重量冲突
    assert register(client, [ret(1, "R", 40)], expect=409).status_code == 409
    assert register(client, [ret(1, "R", 41)], expect=409).status_code == 409
    # 不存在的发货单
    assert register(client, [ret(99, "RX", 10)], expect=409).status_code == 409


def test_return_weight_validation(client):
    register(client, [incoming("A", 100), shipment("A", 100)])
    for w in (0, -5, 1.5):
        assert register(client, [{"type": "return", "shipment_id": 1,
                                  "batch": "R", "weight": w}], expect=422).status_code == 422
    assert register(client, [{"type": "return", "shipment_id": 1,
                              "batch": "", "weight": 5}], expect=422).status_code == 422


def test_return_cycle_rejected_even_with_late_source(client):
    # B 发货时来源缺单（Z 待补）；从 B 退货得到 R。
    register(client, [process([("Z", 100)], [("B", 100)]), shipment("B", 100)])
    register(client, [ret(1, "R", 100)])
    # 补登 Z 的来源不会成环，允许
    register(client, [incoming("Z", 100)])
    # 若把 R 投入工序并产出原本缺来源的发货批，就会形成 B->R->...->B 的环
    assert register(client, [process([("R", 100)], [("B", 100)])],
                    expect=409).status_code == 409
    # 另缺来源的发货批 + 退货，再补一条回到该发货批的路径同样成环
    register(client, [shipment("Q", 50)])
    register(client, [ret(2, "RQ", 50)])
    assert register(client, [process([("RQ", 50)], [("Q", 50)])],
                    expect=409).status_code == 409


def test_return_pending_lists_missing_batches(client):
    register(client, [process([("Z", 100)], [("B", 100)]), shipment("B", 100)])
    register(client, [ret(1, "R", 100)])
    register(client, [incoming("D", 10)])
    got = by_batch(trace(client, "D")["shipments"])
    assert got["B"] == {"batch": "B", "status": "pending",
                        "missing_batches": ["Z"]}
    # 退回批下游的发货批同样待补
    register(client, [process([("R", 100)], [("S", 100)]), shipment("S", 100)])
    got = by_batch(trace(client, "D")["shipments"])
    assert got["S"]["status"] == "pending"
    assert got["S"]["missing_batches"] == ["Z"]
    # 补齐后均给出结果
    register(client, [incoming("Z", 100)])
    got = by_batch(trace(client, "D")["shipments"])
    assert got["B"]["status"] == "ok" and got["S"]["status"] == "ok"


# A + X -> B, C；B 发货后两次退货 R1/R2；退回料再与 X2 投向 S
RETURN_DOCS = [
    incoming("A", 1000), incoming("X", 500),
    process([("A", 1000), ("X", 500)], [("B", 900), ("C", 600)]),
    shipment("B", 900),
    ret("B", "R1", 400), ret("B", "R2", 200),
    incoming("X2", 100),
    process([("R1", 400), ("R2", 200), ("X2", 100)], [("S", 700)]),
    shipment("S", 700),
]
RETURN_WEIGHTS = {"A": 1000, "X": 500, "X2": 100, "B": 900, "C": 600,
                  "R1": 400, "R2": 200, "S": 700}


def test_trace_with_returns_bounds_and_witnesses(client):
    register(client, RETURN_DOCS)
    body = trace(client, "A")
    got = by_batch(body["shipments"])
    assert set(got) == {"B", "S"}
    b = got["B"]
    assert (b["min_grams"], b["max_grams"]) == (400, 900)
    assert (b["retained_min_grams"], b["retained_max_grams"]) == (0, 300)
    s = got["S"]
    # B 最多 900 发出，其中最多 600 退回，S 至多 600 含 A；至少 0
    assert 0 <= s["min_grams"] <= s["max_grams"] <= 600
    for batch, entry in got.items():
        assert entry["status"] == "ok"
        check_return_witness(entry["min_witness"], RETURN_WEIGHTS, "A", 1000, batch)
        check_return_witness(entry["max_witness"], RETURN_WEIGHTS, "A", 1000, batch)
        check_return_witness(entry["retained_min_witness"], RETURN_WEIGHTS, "A", 1000,
                             batch, entry["retained_min_grams"])
        check_return_witness(entry["retained_max_witness"], RETURN_WEIGHTS, "A", 1000,
                             batch, entry["retained_max_grams"])


def test_returned_material_conserves_bounds(client):
    # A 1000 全部进入 B；B 发货 900，退回 600 后混投 S
    register(client, [
        incoming("A", 1000),
        process([("A", 1000)], [("B", 1000)]),
        shipment("B", 1000),
        ret("B", "R", 600),
        process([("R", 600)], [("S", 600)]), shipment("S", 600),
    ])
    got = by_batch(trace(client, "A")["shipments"])
    assert (got["B"]["min_grams"], got["B"]["max_grams"]) == (1000, 1000)
    assert (got["B"]["retained_min_grams"], got["B"]["retained_max_grams"]) == (400, 400)
    # 退回 600 全部经 S 发出；留存仍为 400
    assert (got["S"]["min_grams"], got["S"]["max_grams"]) == (600, 600)
    assert (got["S"]["retained_min_grams"], got["S"]["retained_max_grams"]) == (600, 600)


def test_return_endpoint(client):
    register(client, [incoming("A", 500), shipment("A", 500)])
    resp = client.post("/api/returns", json={
        "shipment_id": 1, "new_batch": "R", "returned_weight": 200})
    assert resp.status_code == 201, resp.text
    assert client.get("/api/batches/R").json()["weight"] == 200
    resp = client.post("/api/returns", json={
        "original_shipment_no": 1, "batch": "R2", "weight": 301})
    assert resp.status_code == 409
    assert client.get("/api/batches/R2").status_code == 404


def test_concurrent_returns_never_exceed_weight(client):
    import threading
    register(client, [incoming("A", 1000), shipment("A", 1000)])
    results = []

    def submit(i):
        resp = client.post("/api/documents", json={"documents": [ret(1, f"R{i}", 600)]})
        results.append(resp.status_code)

    threads = [threading.Thread(target=submit, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(201) == 1
    assert all(code in (201, 409) for code in results)
    registered = [b for b in ("R0", "R1", "R2", "R3", "R4", "R5", "R6", "R7")
                  if client.get(f"/api/batches/{b}").status_code == 200]
    assert len(registered) == 1
