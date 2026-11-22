"""质检查询：给定不合格进料批号，求各已发批的克数上下界与分配单。

- 沿已登记单据从该进料批向下游展开，得到其可达的批号与工序（"影响面"）。
  退货视为从原发货批流向退回批的边，因此退回批及其下游也在影响面内。
- 该料的全部克数在影响面内流动：批号容量=称重克数，工序守恒，退货边容量=
  该次退回克数；已发货批的克数分为"各次退回"与"收货方留存"两部分。
- 对每张已发货单给出两组上下界，每个极值各附一份整数克数分配：
  1. 发出克数：该发货批中该料的克数（含其后退回的部分）；
  2. 收货方留存克数：仍留在收货方、未退回的克数。
  最少/最多分别用最小费用流在该边上取 +1/-1 费用求得，解为整数克。
- 若发货批的上游有缺单（批号既非进料、也非任何工序产出或退货），
  返回待补批号，不给上下界。
"""
from .flow import INF, add_edge, min_cost_flow


def _solve_extreme(state, defective, cone, cone_procs, returns_of,
                   returned_total, target_kind, target_batch, sense):
    """求某发货单"发出克数"或"留存克数"的一个极值及其整数分配。

    sense="min" 时目标边费用 +1（最小化其流量），"max" 时 -1（最大化）。
    返回 (极值克数, 分解决策)；分解决策含各批克数、留存克数与退货边流量。
    """
    weights = state.weights
    node_id = {}

    def nid(key):
        if key not in node_id:
            node_id[key] = len(node_id) + 2  # 0=源, 1=汇
        return node_id[key]

    for b in cone:
        nid(("in", b))
        nid(("out", b))
    for p in cone_procs:
        nid(("proc", p))
    g = [[] for _ in range(len(node_id) + 2)]
    SRC, SNK = 0, 1

    def cost_of(kind, batch):
        if kind == target_kind and batch == target_batch:
            return 1 if sense == "min" else -1
        return 0

    add_edge(g, SRC, nid(("in", defective)), weights[defective], 0)
    handles = {}
    for b in cone:  # 批号节点容量 = 称重克数
        u, v = nid(("in", b)), nid(("out", b))
        handles[b] = (u, len(g[u]), weights[b])
        add_edge(g, u, v, weights[b], cost_of("shipment", b))
    for p in cone_procs:  # 工序节点守恒
        pn = nid(("proc", p))
        for b in state.processes[p]["inputs"]:
            if b in cone:
                add_edge(g, nid(("out", b)), pn, INF, 0)
        for b in state.processes[p]["outputs"]:
            add_edge(g, pn, nid(("in", b)), INF, 0)
    for b in cone:
        sid = state.shipments.get(b)
        if sid is not None:
            # 退货：发货批 -> 退回批，容量为该次退回克数
            for _rid, rb, rw in returns_of.get(sid, []):
                if rb in cone:
                    add_edge(g, nid(("out", b)), nid(("in", rb)), rw, 0)
            # 收货方留存：发货批 -> 汇，容量 = 原称重 - 累计退回
            retained_cap = weights[b] - returned_total.get(sid, 0)
            if retained_cap > 0:
                u = nid(("out", b))
                handles[("retained", b)] = (u, len(g[u]), retained_cap)
                add_edge(g, u, SNK, retained_cap, cost_of("retained", b))
        elif b not in state.dest_process():
            # 未投料也未发货的批为汇
            add_edge(g, nid(("out", b)), SNK, INF, 0)

    cost = min_cost_flow(g, SRC, SNK, weights[defective])
    if cost is None:  # 理论上恒可行（按称重比例分配即一可行流）
        raise RuntimeError("内部错误：流量分配不可行")
    flow = {b: cap - g[u][i].cap for b, (u, i, cap) in handles.items()
            if isinstance(b, str)}
    retained = {key[1]: cap - g[u][i].cap for key, (u, i, cap) in handles.items()
                if isinstance(key, tuple) and key[0] == "retained"}
    if target_kind == "shipment":
        value = flow.get(target_batch, 0)
    else:
        value = retained.get(target_batch, 0)
    return value, {"flow": flow, "retained": retained}


def _make_witness(state, cone, cone_procs, decision):
    """把流量解整理成可逐道核对的克数分配。"""
    flow, retained = decision["flow"], decision["retained"]
    returns_of = state.returns_of()
    shipments = []
    for b, sid in sorted(state.shipments.items(), key=lambda kv: kv[1]):
        rets = [
            {"return_id": rid, "batch": rb, "grams": flow.get(rb, 0)}
            for rid, rb, _rw in returns_of.get(sid, []) if rb in cone
        ]
        shipments.append({
            "shipment_id": sid,
            "batch": b,
            "shipped_grams": flow.get(b, 0),
            "returns": rets,
            "retained_grams": retained.get(b, 0),
        })
    return {
        "batch_grams": {b: flow.get(b, 0) for b in sorted(cone)},
        "processes": [
            {
                "process_id": pid,
                "input_grams": {b: flow.get(b, 0) for b in state.processes[pid]["inputs"]},
                "output_grams": {b: flow.get(b, 0) for b in state.processes[pid]["outputs"]},
            }
            for pid in sorted(cone_procs)
        ],
        "shipments": shipments,
    }


def _missing_upstream(state, batch, src_proc, return_src, shipment_batches):
    """沿来源向上找出既非进料、也非工序产出或退货的批号（待补来源）。"""
    missing, seen, stack = [], set(), [batch]
    while stack:
        x = stack.pop()
        if x in seen:
            continue
        seen.add(x)
        if x in state.incoming:
            continue
        pid = src_proc.get(x)
        if pid is not None:
            stack.extend(state.processes[pid]["inputs"])
            continue
        sid = return_src.get(x)
        if sid is not None:
            parent = shipment_batches.get(sid)
            if parent is None:
                missing.append(x)
            else:
                stack.append(parent)
            continue
        missing.append(x)
    return sorted(missing)


def build_trace(state, defective):
    """返回各已发货单的追溯结果列表（ok: 上下界+分配 / pending: 待补批号）。"""
    src_proc = state.source_process()
    dest_proc = state.dest_process()
    return_src = state.return_source()
    shipment_batches = state.shipment_batches
    returns_of = state.returns_of()
    returned_total = state.returned_weight()

    # 影响面：从该进料批沿去向（工序、退货）可达的所有批号与工序
    cone, cone_procs, stack = set(), set(), [defective]
    while stack:
        b = stack.pop()
        if b in cone:
            continue
        cone.add(b)
        pid = dest_proc.get(b)
        if pid is not None:
            cone_procs.add(pid)
            stack.extend(state.processes[pid]["outputs"])
        sid = state.shipments.get(b)
        if sid is not None:
            stack.extend(rb for _rid, rb, _rw in returns_of.get(sid, []))

    results = []
    for sb, sid in sorted(state.shipments.items(), key=lambda kv: kv[1]):
        missing = _missing_upstream(state, sb, src_proc, return_src, shipment_batches)
        if missing:
            results.append({
                "batch": sb,
                "status": "pending",
                "missing_batches": missing,
            })
            continue

        shipped_min, min_shipped_decision = _solve_extreme(
            state, defective, cone, cone_procs, returns_of, returned_total,
            "shipment", sb, "min")
        shipped_max, max_shipped_decision = _solve_extreme(
            state, defective, cone, cone_procs, returns_of, returned_total,
            "shipment", sb, "max")
        retained_min, min_retained_decision = _solve_extreme(
            state, defective, cone, cone_procs, returns_of, returned_total,
            "retained", sb, "min")
        retained_max, max_retained_decision = _solve_extreme(
            state, defective, cone, cone_procs, returns_of, returned_total,
            "retained", sb, "max")

        results.append({
            "batch": sb,
            "status": "ok",
            "min_grams": shipped_min,
            "max_grams": shipped_max,
            "min_witness": _make_witness(state, cone, cone_procs, min_shipped_decision),
            "max_witness": _make_witness(state, cone, cone_procs, max_shipped_decision),
            "retained_min_grams": retained_min,
            "retained_max_grams": retained_max,
            "retained_min_witness": _make_witness(state, cone, cone_procs,
                                                  min_retained_decision),
            "retained_max_witness": _make_witness(state, cone, cone_procs,
                                                  max_retained_decision),
        })
    return results
