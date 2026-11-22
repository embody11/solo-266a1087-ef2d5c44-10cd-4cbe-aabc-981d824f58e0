# 再生塑料发货追溯 API

再生塑料混炼后分装、部分分装料回炉、已发货部分退回再投料的生产场景下，用
**FastAPI + SQLite** 实现的发货追溯服务：登记进料批、工序投入/产出批、整批发货
与退货；质检时输入不合格进料批号，查出各已发货单可能含该进料的**最少/最多克数**
（发出克数与收货方留存克数各一组），每个极值各附一份符合整条链称重记录的整数克数
分配，供逐道核对。

## 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000 ，交互文档见 http://localhost:8000/docs
```

SQLite 数据文件落在命名卷 `trace-data`（容器内 `/data/app.db`，可用 `DB_PATH` 改）。
本地开发：`pip install -r requirements-dev.txt && uvicorn app.main:app --reload`，
测试：`python -m pytest tests/`。

## 概念与规则

- **批号**是追溯的基本单位，重量一律为**正整数克**。
- 每个批号**至多一个来源**（进料登记、某道工序的产出，或某张发货单的退货）和
  **至多一个去向**（投入某道工序、整批发货，或经由退货流出——退货不改变原发货批的
  去向，原发货批仍记为已发货，其克数分为"退回"与"收货方留存"两部分）。投料按整批记账。
- **来源可以晚交**：工序单、发货单可以先登记，批号的来源单（进料或上游工序）后补。
- **退货**：填写原发货单号、新批号与退回重量。同一发货单可分次退货，**累计退回重量
  不得超过原发货批的称重**；退回批以该发货单为来源，可继续投料或发货。
- 三类单据一次可提交多张（退货也可作为 `return` 单据混在同一次登记中），
  **整次原子生效**：
  - 同一批号在各单上的重量必须一致；
  - 每道工序投入总重必须等于产出总重；
  - 每张发货单的累计退回重量不超过原称重；
  - 批号/重量冲突、来源或去向重复、形成循环（含经退货成环）、保存失败——任一发生，
    整次登记不生效。

## 接口

### `POST /api/documents` — 登记（原子）

```json
{
  "documents": [
    {"type": "incoming", "batch": "A", "weight": 1000},
    {"type": "incoming", "batch": "X", "weight": 500},
    {"type": "process",
     "inputs":  [{"batch": "A", "weight": 1000}, {"batch": "X", "weight": 500}],
     "outputs": [{"batch": "B", "weight": 900},  {"batch": "C", "weight": 600}]},
    {"type": "process",
     "inputs":  [{"batch": "C", "weight": 600}],
     "outputs": [{"batch": "S1", "weight": 400}, {"batch": "R0", "weight": 200}]},
    {"type": "shipment", "batch": "B", "weight": 900},
    {"type": "shipment", "batch": "S1", "weight": 400},
    {"type": "return", "shipment_id": 1, "batch": "R", "weight": 300},
    {"type": "process",
     "inputs":  [{"batch": "R", "weight": 300}, {"batch": "R0", "weight": 200}],
     "outputs": [{"batch": "S2", "weight": 500}]},
    {"type": "shipment", "batch": "S2", "weight": 500}
  ]
}
```

- `return` 单据的字段：`shipment_id`（原发货单号，填发货 id；也可直接填原发货批号）、
  `batch`（退回料的新批号）、`weight`（退回重量，正整数克）。
  个别字段也接受 `new_batch` / `returned_weight` 等别名；同一次请求内可引用本次新登记
  的发货单。
- `201`：全部落库，返回新建的工序/发货/退货 id 等。
- `409`：批号、重量冲突，来源/去向重复，退回累计超原发货称重，或形成循环（整次不生效）。
- `422`：单据结构非法（重量非正整数、工序投入≠产出、批号重复等，整次不生效）。

### `POST /api/returns` — 单张退货登记

```json
{"shipment_id": 1, "batch": "R", "weight": 300}
```

等价于在 `/api/documents` 中提交一张 `return` 单据；成功 `201`（返回退货 id），
冲突 `409`，结构非法 `422`。累计退回超过原称重时整次不生效。

### `GET /api/trace/{batch_no}` — 质检查询

输入**不合格进料批号**，返回**每张已发货单**（按发货 id 排序）可能含该进料的克数：

- `min_grams` / `max_grams`：该发货单**发出**的该料克数上下界（含其后被退回的部分）；
- `retained_min_grams` / `retained_max_grams`：收货方**当前留存**（未退回）的克数上下界；
- `min_witness` / `max_witness`：发出克数两个极值各附一份整数克数分配；
- `retained_min_witness` / `retained_max_witness`：留存克数两个极值各附一份分配。

```json
{
  "defective_batch": "A",
  "defective_weight": 1000,
  "shipments": [
    {"batch": "B", "status": "ok",
     "min_grams": 400, "max_grams": 900,
     "retained_min_grams": 100, "retained_max_grams": 600,
     "min_witness": {
       "batch_grams": {"A": 1000, "B": 400, "C": 600, "S1": 400, "R0": 200, "R": 0},
       "processes": [{"process_id": 1,
                      "input_grams":  {"A": 1000, "X": 0},
                      "output_grams": {"B": 400, "C": 600}}],
       "shipments": [{"shipment_id": 1, "batch": "B",
                      "shipped_grams": 400,
                      "returns": [{"return_id": 1, "batch": "R", "grams": 0}],
                      "retained_grams": 400},
                     {"shipment_id": 2, "batch": "S2",
                      "shipped_grams": 0, "returns": [], "retained_grams": 0}]},
     "max_witness": {...},
     "retained_min_witness": {...}, "retained_max_witness": {...}},
    {"batch": "S2", "status": "pending", "missing_batches": ["Y"]}
  ]
}
```

- **上下界**：在符合全部称重记录（批重上限、工序投入=产出守恒、每张发货单的累计退回
  不超过称重、该退货单的退回克数按实际登记量、该进料批全部克数进入链路）的前提下，
  该发货单发出 / 收货方留存的该料的最少/最多克数。用最小费用流在"批号容量=称重克数"
  的守恒网络上求得，结果为整数克。发货批的克数在流网络中分为"经各次退货流出"与
  "留存到汇"两部分。
- **克数分配（witness）**：每份分配都依据同一份已入账的单据——
  - `batch_grams` 给出链路内每个批号含该料的克数；
  - `processes` 按工序列出投入/产出克数，每道工序投入克数之和 = 产出克数之和，
    且每个批号不超过其称重；
  - `shipments` 按发货单列出全部已登记发货单：`shipped_grams`（该发货批含该料克数）
    **等于**该单各次退货 `returns[].grams` 之和加 `retained_grams`；各次退货克数不超过
    该次实际退回重量，退回批及其后续工序同样守恒，因此发出的不合格料等于各次退回与
    收货方留存之和。未在影响面内的发货单三项均为 0。
- **待补批号（pending）**：已发货单的上游有缺单（批号既非进料、也非任何工序产出或
  退货，包括原发货批本身缺来源、以及退货所依据的发货批缺来源）时，该发货单不给出
  上下界，返回待补批号；其他已发货单照常给出上下界。补齐来源单后再次查询即可得到
  结果。
- `404`：批号不存在；`400`：批号不是进料批。

### 辅助查询

- `GET /api/batches` / `GET /api/batches/{batch_no}`：批号列表 / 单个批号的重量、
  来源与去向（`source` 可为 `incoming`、`process`、`return`（含 `return_id`、
  `shipment_id`、`shipment_batch`）或 `missing`）。
- `GET /api/processes/{id}`：工序的投入/产出批及称重。
- `GET /api/shipments`：已发货单列表，含 `weight`、`returned_grams`、`retained_grams`。
- `GET /api/returns`：退货登记列表（退货 id、退回批、克数、原发货单）。
- `GET /api/health`：健康检查。

## 典型流程

```bash
# 1. 登记进料、混炼分装、回炉、整批发货（可一次提交，也可分次；来源可晚交）
curl -X POST localhost:8000/api/documents -H 'Content-Type: application/json' \
  -d '{"documents":[...]}'

# 2. 部分混炼料退回厂里再投料：按原发货单登记退货
curl -X POST localhost:8000/api/returns -H 'Content-Type: application/json' \
  -d '{"shipment_id":1,"batch":"R","weight":300}'
curl -X POST localhost:8000/api/documents -H 'Content-Type: application/json' \
  -d '{"documents":[{"type":"process","inputs":[{"batch":"R","weight":300}],
                     "outputs":[{"batch":"S2","weight":300}]},
                    {"type":"shipment","batch":"S2","weight":300}]}'

# 3. 质检发现进料批 A 不合格，查各发货单发出/留存的可能含量
curl localhost:8000/api/trace/A

# 4. 若某发货单返回 pending，按 missing_batches 补登来源单后重新查询
curl -X POST localhost:8000/api/documents -H 'Content-Type: application/json' \
  -d '{"documents":[{"type":"incoming","batch":"Y","weight":50}]}'
curl localhost:8000/api/trace/A
```

## 目录结构

```
app/
  main.py      路由
  models.py    单据结构校验（正整数克、工序平衡、退货字段等）
  registry.py  登记：一致性/唯一性/退货累计/循环校验 + 单事务落库
  trace.py     追溯：影响面展开、缺单检查、上下界与分配单
  flow.py      最小费用流（SPFA 增广）
  db.py        SQLite 连接与建表
  state.py     账簿状态载入
tests/test_api.py
Dockerfile / docker-compose.yml
```
