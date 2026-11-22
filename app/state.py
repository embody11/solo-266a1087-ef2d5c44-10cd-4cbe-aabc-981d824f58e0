"""从 SQLite 载入完整账簿状态，供校验与追溯计算使用。"""
from dataclasses import dataclass, field


@dataclass
class State:
    weights: dict = field(default_factory=dict)      # batch_no -> 克
    incoming: set = field(default_factory=set)       # 已登记进料的批号
    processes: dict = field(default_factory=dict)    # pid -> {"inputs": [...], "outputs": [...]}
    shipments: dict = field(default_factory=dict)    # 原发货批号 -> shipment_id
    shipment_batches: dict = field(default_factory=dict)  # shipment_id -> 原发货批号
    returns: dict = field(default_factory=dict)      # 退回批号 -> {"id", "shipment_id", "weight"}

    def source_process(self) -> dict:
        """batch_no -> 产出它的工序 id"""
        return {b: pid for pid, p in self.processes.items() for b in p["outputs"]}

    def dest_process(self) -> dict:
        """batch_no -> 消耗它的工序 id"""
        return {b: pid for pid, p in self.processes.items() for b in p["inputs"]}

    def return_source(self) -> dict:
        """退回批号 -> 退货所依据的原发货单 id"""
        return {b: r["shipment_id"] for b, r in self.returns.items()}

    def returns_of(self) -> dict:
        """shipment_id -> [(退货 id, 退回批号, 退回克数), ...]（按登记顺序）"""
        out: dict = {}
        for b, r in self.returns.items():
            out.setdefault(r["shipment_id"], []).append((r["id"], b, r["weight"]))
        for rows in out.values():
            rows.sort()
        return out

    def returned_weight(self) -> dict:
        """shipment_id -> 已累计退回克数"""
        out: dict = {}
        for r in self.returns.values():
            out[r["shipment_id"]] = out.get(r["shipment_id"], 0) + r["weight"]
        return out


def load_state(conn) -> State:
    weights = {r["batch_no"]: r["weight"]
               for r in conn.execute("SELECT batch_no, weight FROM batches")}
    incoming = {r["batch_no"] for r in conn.execute("SELECT batch_no FROM incoming")}
    processes = {r["id"]: {"inputs": [], "outputs": []}
                 for r in conn.execute("SELECT id FROM processes")}
    for r in conn.execute("SELECT process_id, batch_no FROM process_inputs ORDER BY rowid"):
        processes[r["process_id"]]["inputs"].append(r["batch_no"])
    for r in conn.execute("SELECT process_id, batch_no FROM process_outputs ORDER BY rowid"):
        processes[r["process_id"]]["outputs"].append(r["batch_no"])
    shipments = {r["batch_no"]: r["id"]
                 for r in conn.execute("SELECT id, batch_no FROM shipments")}
    shipment_batches = {sid: b for b, sid in shipments.items()}
    returns = {}
    for r in conn.execute(
            "SELECT id, shipment_id, batch_no, weight FROM returns ORDER BY id"):
        returns[r["batch_no"]] = {
            "id": r["id"],
            "shipment_id": r["shipment_id"],
            "weight": r["weight"],
        }
    return State(weights=weights, incoming=incoming, processes=processes,
                 shipments=shipments, shipment_batches=shipment_batches,
                 returns=returns)
