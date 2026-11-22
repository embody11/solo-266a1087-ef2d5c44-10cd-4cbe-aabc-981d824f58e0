"""登记：校验（重量一致、来源/去向唯一、退货累计不超发、无循环）并落库。

任何冲突、循环或保存失败都会回滚，整次登记不生效。
"""
import sqlite3
from collections import deque

from .db import connect
from .state import load_state


class ConflictError(Exception):
    """登记与已有账簿冲突（批号、重量、来源/去向唯一性、退货超额、循环）。"""


def _ensure_acyclic(processes: dict, returns: list) -> None:
    """processes: pid -> {"inputs": [...], "outputs": [...]}（含本次新增）。
    returns: [(原发货批号, 退回批号), ...]（含已有与本次新增）。

    料流边为 批号 -> 工序（投入）、工序 -> 批号（产出）、发货批 -> 退回批
    （退货以原发货单为来源）。在此二部/批次图上做拓扑排序，发现环即拒绝。
    """
    indeg, adj = {}, {}

    def node(k):
        indeg.setdefault(k, 0)
        adj.setdefault(k, [])

    for pid, p in processes.items():
        pn = ("process", pid)
        node(pn)
        for b in p["inputs"]:
            bn = ("batch", b)
            node(bn)
            adj[bn].append(pn)
            indeg[pn] += 1
        for b in p["outputs"]:
            bn = ("batch", b)
            node(bn)
            adj[pn].append(bn)
            indeg[bn] += 1
    for shipment_batch, returned_batch in returns:
        u, v = ("batch", shipment_batch), ("batch", returned_batch)
        node(u)
        node(v)
        adj[u].append(v)
        indeg[v] += 1

    queue = deque(k for k, d in indeg.items() if d == 0)
    seen = 0
    while queue:
        u = queue.popleft()
        seen += 1
        for v in adj[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                queue.append(v)
    if seen != len(indeg):
        raise ConflictError("登记会形成循环（批号经工序/退货首尾相接），整次登记不生效")


def _resolve_shipment(state, new_shipments_by_batch, ref):
    """把"原发货单号"（发货 id 或原发货批号）解析为 (key, 原发货批号)。

    key 对已落库发货单是真实 id；对本次请求内刚登记的发货单是临时键。
    """
    if isinstance(ref, int):
        if ref in state.shipment_batches:
            return ref, state.shipment_batches[ref]
        raise ConflictError(f"发货单 {ref} 不存在，不能登记退货")
    if ref in state.shipments:
        return state.shipments[ref], ref
    if ref in new_shipments_by_batch:
        return new_shipments_by_batch[ref], ref
    if ref.isdigit():
        sid = int(ref)
        if sid in state.shipment_batches:
            return sid, state.shipment_batches[sid]
    raise ConflictError(f"发货单 {ref} 不存在，不能登记退货")


def register_documents(documents) -> dict:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        state = load_state(conn)

        weights = dict(state.weights)
        sources = {}                       # batch -> ("incoming",None)|("process",pid)|("return",shipment_key)
        for b in state.incoming:
            sources[b] = ("incoming", None)
        for pid, p in state.processes.items():
            for b in p["outputs"]:
                sources[b] = ("process", pid)
        for b, r in state.returns.items():
            sources[b] = ("return", r["shipment_id"])
        destinations = {}                  # batch -> ("process",pid)|("shipment",shipment_key)
        for pid, p in state.processes.items():
            for b in p["inputs"]:
                destinations[b] = ("process", pid)
        for b in state.shipments:
            destinations[b] = ("shipment", state.shipments[b])

        new_batches, new_incoming, new_shipments, new_processes = {}, [], [], []
        new_shipments_by_batch = {}
        return_docs = []

        def note_weight(batch, weight):
            cur = weights.get(batch)
            if cur is not None:
                if cur != weight:
                    raise ConflictError(
                        f"批号 {batch} 的重量冲突：已登记 {cur} 克，本次为 {weight} 克")
            else:
                weights[batch] = weight
                new_batches[batch] = weight

        # 第一遍：进料 / 工序 / 发货；退货留到第二遍（可引用本次新登记的发货单）
        for doc in documents:
            if doc.type == "incoming":
                note_weight(doc.batch, doc.weight)
                if doc.batch in sources:
                    raise ConflictError(f"批号 {doc.batch} 已有来源，不能重复登记进料")
                sources[doc.batch] = ("incoming", None)
                new_incoming.append(doc.batch)
            elif doc.type == "shipment":
                note_weight(doc.batch, doc.weight)
                if doc.batch in destinations:
                    raise ConflictError(f"批号 {doc.batch} 已有去向，不能重复发货")
                temp = ("new_shipment", len(new_shipments))
                destinations[doc.batch] = ("shipment", temp)
                new_shipments.append({"temp": temp, "batch": doc.batch, "weight": doc.weight})
                new_shipments_by_batch[doc.batch] = temp
            elif doc.type == "return":
                return_docs.append(doc)
            else:  # process
                for item in doc.inputs:
                    note_weight(item.batch, item.weight)
                for item in doc.outputs:
                    note_weight(item.batch, item.weight)
                for item in doc.inputs:
                    if item.batch in destinations:
                        raise ConflictError(f"批号 {item.batch} 已有去向，不能再次投料")
                for item in doc.outputs:
                    if item.batch in sources:
                        raise ConflictError(f"批号 {item.batch} 已有来源，不能重复产出")
                temp = ("new_process", len(new_processes))
                for item in doc.inputs:
                    destinations[item.batch] = ("process", temp)
                for item in doc.outputs:
                    sources[item.batch] = ("process", temp)
                new_processes.append({
                    "temp": temp,
                    "inputs": [(i.batch, i.weight) for i in doc.inputs],
                    "outputs": [(o.batch, o.weight) for o in doc.outputs],
                })

        # 第二遍：退货。退回批以原发货单为来源；同一发货单多次退货累计不超原称重。
        returned_by_shipment = {sid: 0 for sid in state.shipment_batches}
        for r in state.returns.values():
            returned_by_shipment[r["shipment_id"]] += r["weight"]
        new_returns = []
        for doc in return_docs:
            key, shipment_batch = _resolve_shipment(
                state, new_shipments_by_batch, doc.shipment_id)
            if doc.batch in sources:
                raise ConflictError(f"批号 {doc.batch} 已有来源，不能作为退回批")
            note_weight(doc.batch, doc.weight)
            shipped = weights[shipment_batch]
            if doc.weight > shipped:
                raise ConflictError(
                    f"退回重量 {doc.weight} 克超过原发货批 {shipment_batch} 的称重 {shipped} 克")
            total = returned_by_shipment.get(key, 0) + doc.weight
            if total > shipped:
                raise ConflictError(
                    f"发货单（批号 {shipment_batch}，{shipped} 克）累计退回 {total} 克，"
                    f"超过原发货称重 {shipped} 克")
            returned_by_shipment[key] = total
            sources[doc.batch] = ("return", key)
            new_returns.append({
                "temp": ("new_return", len(new_returns)),
                "shipment_key": key,
                "shipment_batch": shipment_batch,
                "batch": doc.batch,
                "weight": doc.weight,
            })

        all_processes = {("existing", pid): p for pid, p in state.processes.items()}
        for np in new_processes:
            all_processes[("existing", np["temp"])] = {
                "inputs": [b for b, _ in np["inputs"]],
                "outputs": [b for b, _ in np["outputs"]],
            }
        # (原发货批号, 退回批号)：退货以原发货单为来源
        all_returns = [(state.shipment_batches[sid], rb)
                       for sid, rows in state.returns_of().items() for _, rb, _ in rows]
        all_returns += [(r["shipment_batch"], r["batch"]) for r in new_returns]
        _ensure_acyclic(all_processes, all_returns)

        for b, w in new_batches.items():
            conn.execute("INSERT INTO batches(batch_no, weight) VALUES (?, ?)", (b, w))
        for b in new_incoming:
            conn.execute("INSERT INTO incoming(batch_no) VALUES (?)", (b,))
        process_ids = []
        for np in new_processes:
            pid = conn.execute("INSERT INTO processes DEFAULT VALUES").lastrowid
            for b, _ in np["inputs"]:
                conn.execute(
                    "INSERT INTO process_inputs(process_id, batch_no) VALUES (?, ?)", (pid, b))
            for b, _ in np["outputs"]:
                conn.execute(
                    "INSERT INTO process_outputs(process_id, batch_no) VALUES (?, ?)", (pid, b))
            process_ids.append(pid)
        shipment_ids = []
        real_shipment_id = {}
        for ns in new_shipments:
            sid = conn.execute("INSERT INTO shipments(batch_no) VALUES (?)",
                               (ns["batch"],)).lastrowid
            shipment_ids.append(sid)
            real_shipment_id[ns["temp"]] = sid
        return_ids = []
        for nr in new_returns:
            sid = nr["shipment_key"]
            sid = real_shipment_id.get(sid, sid)
            rid = conn.execute(
                "INSERT INTO returns(shipment_id, batch_no, weight) VALUES (?, ?, ?)",
                (sid, nr["batch"], nr["weight"])).lastrowid
            return_ids.append(rid)

        conn.commit()
        return {
            "applied": True,
            "batches_created": sorted(new_batches),
            "incoming_registered": sorted(new_incoming),
            "process_ids": process_ids,
            "shipment_ids": shipment_ids,
            "return_ids": return_ids,
            "returns_registered": [
                {"return_id": rid, "shipment_id": real_shipment_id.get(nr["shipment_key"],
                                                                       nr["shipment_key"]),
                 "batch": nr["batch"], "weight": nr["weight"]}
                for rid, nr in zip(return_ids, new_returns)
            ],
        }
    except ConflictError:
        conn.rollback()
        raise
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise ConflictError(f"登记与已有单据冲突，整次不生效：{exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
