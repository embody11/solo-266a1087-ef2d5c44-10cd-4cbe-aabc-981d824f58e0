"""再生塑料发货追溯 API。"""
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from .db import connect, init_db
from .models import RegisterRequest, ReturnRequest
from .registry import ConflictError, register_documents
from .state import load_state
from .trace import build_trace


@asynccontextmanager
async def lifespan(_app):
    init_db()
    yield


app = FastAPI(
    title="再生塑料发货追溯 API",
    version="1.1.0",
    description="登记进料批、工序投入产出批、整批发货与退货；"
                "按不合格进料批追溯各已发货单的可能含量与收货方留存。",
    lifespan=lifespan,
)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.post("/api/documents", status_code=201)
def post_documents(req: RegisterRequest):
    """登记单据（进料/工序/发货/退货）。同一请求内多张单据原子生效：
    批号或重量冲突、退货累计超原发货称重、形成循环、保存失败时整次不生效。"""
    try:
        return register_documents(req.documents)
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.post("/api/returns", status_code=201)
def post_return(req: ReturnRequest):
    """登记一张退货单：填写原发货单号、新批号和退回重量（正整数克）。

    同一发货单可分次退货，累计退回重量不得超过原发货称重；
    退回批以原发货单为来源，可继续投料或发货。冲突时整次不生效。"""
    try:
        return register_documents([req.as_document()])
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.get("/api/trace/{batch_no}")
def get_trace(batch_no: str):
    """质检查询：输入不合格进料批号，返回每张已发货单可能含该料的
    发出克数与收货方留存克数的上下界（每个极值各附一份符合整条链称重
    记录的克数分配）；上游有缺单的发货单返回待补批号。"""
    conn = connect()
    try:
        state = load_state(conn)
    finally:
        conn.close()
    if batch_no not in state.weights:
        raise HTTPException(status_code=404, detail=f"批号 {batch_no} 不存在")
    if batch_no not in state.incoming:
        raise HTTPException(status_code=400, detail=f"批号 {batch_no} 不是进料批")
    return {
        "defective_batch": batch_no,
        "defective_weight": state.weights[batch_no],
        "shipments": build_trace(state, batch_no),
    }


@app.get("/api/batches")
def list_batches():
    conn = connect()
    try:
        state = load_state(conn)
    finally:
        conn.close()
    return {"batches": [{"batch_no": b, "weight": w}
                        for b, w in sorted(state.weights.items())]}


@app.get("/api/batches/{batch_no}")
def get_batch(batch_no: str):
    conn = connect()
    try:
        state = load_state(conn)
    finally:
        conn.close()
    if batch_no not in state.weights:
        raise HTTPException(status_code=404, detail=f"批号 {batch_no} 不存在")
    src_proc = state.source_process()
    dest_proc = state.dest_process()
    if batch_no in state.incoming:
        source = {"type": "incoming"}
    elif batch_no in src_proc:
        source = {"type": "process", "process_id": src_proc[batch_no]}
    elif batch_no in state.returns:
        ret = state.returns[batch_no]
        source = {"type": "return", "return_id": ret["id"],
                  "shipment_id": ret["shipment_id"],
                  "shipment_batch": state.shipment_batches.get(ret["shipment_id"])}
    else:
        source = {"type": "missing"}
    if batch_no in dest_proc:
        destination = {"type": "process", "process_id": dest_proc[batch_no]}
    elif batch_no in state.shipments:
        destination = {"type": "shipment", "shipment_id": state.shipments[batch_no]}
    else:
        destination = {"type": "none"}
    return {
        "batch_no": batch_no,
        "weight": state.weights[batch_no],
        "source": source,
        "destination": destination,
    }


@app.get("/api/processes/{process_id}")
def get_process(process_id: int):
    conn = connect()
    try:
        state = load_state(conn)
    finally:
        conn.close()
    proc = state.processes.get(process_id)
    if proc is None:
        raise HTTPException(status_code=404, detail=f"工序 {process_id} 不存在")
    return {
        "process_id": process_id,
        "inputs": [{"batch_no": b, "weight": state.weights[b]} for b in proc["inputs"]],
        "outputs": [{"batch_no": b, "weight": state.weights[b]} for b in proc["outputs"]],
    }


@app.get("/api/shipments")
def list_shipments():
    conn = connect()
    try:
        state = load_state(conn)
    finally:
        conn.close()
    returned = state.returned_weight()
    return {"shipments": [
        {"shipment_id": sid, "batch_no": b, "weight": state.weights[b],
         "returned_grams": returned.get(sid, 0),
         "retained_grams": state.weights[b] - returned.get(sid, 0)}
        for b, sid in sorted(state.shipments.items(), key=lambda kv: kv[1])
    ]}


@app.get("/api/returns")
def list_returns():
    conn = connect()
    try:
        state = load_state(conn)
    finally:
        conn.close()
    rows = []
    for b, r in sorted(state.returns.items(), key=lambda kv: kv[1]["id"]):
        rows.append({
            "return_id": r["id"],
            "batch_no": b,
            "weight": r["weight"],
            "shipment_id": r["shipment_id"],
            "shipment_batch": state.shipment_batches.get(r["shipment_id"]),
        })
    return {"returns": rows}
