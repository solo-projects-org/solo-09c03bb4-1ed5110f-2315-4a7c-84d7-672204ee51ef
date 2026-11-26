# 食品厂过敏原标签复查核查 API

用 FastAPI + SQLite 实现的厂内核查服务：导入批次原料过敏原、已印标签列项、加工流水和清洁验收流水；按全厂唯一流水号重放过敏原在“批次 ↔ 工位”之间的残留与转移，计算每批最后一道加工后的标签漏列项，并支持带乐观版号的验收补录/撤回。

## 1. 核算规则

- `events.seq` 是加工和验收共用的全厂唯一整数流水号，所有核算按 `seq` 升序。
- 首条流水前，每个工位的过敏原残留为空。
- 加工记录包含 `batch_no` 和 `station_code`。按需求语义，加工前任一边已有的过敏原，加工后以并集留在批次和工位两边：
  - `after = batch_before ∪ station_before`
  - `batch_state[B] = station_state[S] = after`
- 验收记录只影响该工位，且只清除该验收单显式列明的过敏原：
  - `station_state[S] = station_before - cleared_allergens`
  - 不清批次状态，也不清未列明项。
- 标签漏列项：取每批最后一道加工后的批次过敏原集合，减去标签已声明/可映射覆盖的过敏原。
- 补录或撤回后，从变更点沿两条可能的传播边重算：
  1. 同工位的下一条有效流水；
  2. 同批次的下一道加工。
  
  从被波及的加工继续沿这两条边扩散；不在可达集合内的加工记录跳过。回执给出 `affected_seqs` / `recomputed_seqs` 和 `skipped_process_seqs`。
- 所有成功变更都会：
  - 生成新版本号；
  - 写入该版本的完整验收流水快照 `acceptance_flow_item`；
  - 写入该版本的完整漏列名单 `missing_label_item`；
  - 写入变更回执；
  - 在同一个 `BEGIN IMMEDIATE` SQLite 事务中切换 `app_meta.current_version`。
- 请求必须携带所见版号 `expected_version`（也接受 `version` / `seen_version`）。版号过期返回 `409 version_conflict`，核算失败返回 `422 calculation_failed`；响应 `detail.current` 附带现行流水和名单，数据库继续提供旧版本。

## 2. 目录结构

```text
app/
  main.py          # FastAPI 路由和异常响应（含 /api/carton-plate-checks 及路径别名）
  schemas.py       # 请求模型/版号别名
  services.py      # 事务、换版、定向重算、快照和回执
  carton_check.py  # 外箱贴版核对编排：同快照读发布版、原因汇总、响应组装
  reconcile.py     # 核对纯逻辑：宽松入参、容量最大流/SCC、整单可成立印版、判定
  domain.py        # 纯核算规则、过敏原/标签匹配、diff
  importer.py      # JSON -> SQLite 导入
  database.py      # SQLite 连接和 schema
data/
  seed.json                    # 可试的跨工位示范数据
  carton-check-example.json    # 可直接 POST 的 7 箱 3 版核对示例单
scripts/
  import_data.py        # 导入命令
  demo.sh               # 验收补撤 curl 端到端演示
  carton_check_demo.sh  # 外箱核对 curl 演示
requests.http      # 可按顺序发送的一组 API 请求（第 12 节为核对 API）
tests/             # API、“定向重算 == 全量重算”、外箱核对测试
Dockerfile
docker-compose.yml
```

## 3. Docker Compose 启动

```bash
docker compose up --build
```

启动后：

- API 根地址：<http://localhost:8000>
- Swagger：<http://localhost:8000/docs>
- 可下载的请求集：<http://localhost:8000/requests.http>
- 健康检查：<http://localhost:8000/health>

SQLite 数据库位于 Compose 命名卷 `factory-allergen-data` 中的 `/data/factory.db`。恢复示范数据：

```bash
curl -X POST http://localhost:8000/api/admin/reset
# 或删除卷并重启：docker compose down -v && docker compose up --build
```

## 4. 本地运行与测试

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt

pytest -q
uvicorn app.main:app --reload --port 8000
```

也可用 CLI 导入自己的 JSON：

```bash
python scripts/import_data.py --input data/seed.json --db factory_allergen.db
```

## 5. 一组可试 API 请求

完整顺序请求见 [`requests.http`](./requests.http)，VS Code REST Client / JetBrains HTTP Client 可直接发送。终端版演示：

```bash
BASE_URL=http://localhost:8000 ./scripts/demo.sh
```

核心 curl：

```bash
# 现行版号、验收流水、漏列名单
curl -s http://localhost:8000/api/state | python3 -m json.tool

# 补录 seq=15：在 S1 的 seq=10 与 seq=20 之间清除 MILK
curl -s -X POST http://localhost:8000/api/acceptances \
  -H 'Content-Type: application/json' \
  -d '{
    "expected_version": 1,
    "seq": 15,
    "station_code": "S1",
    "cleared_allergens": ["MILK"],
    "note": "补录清洁验收"
  }' | python3 -m json.tool

# 携带旧版号 1 再写，返回 409 和现行 v2 快照
curl -i -X POST http://localhost:8000/api/acceptances \
  -H 'Content-Type: application/json' \
  -d '{"expected_version":1,"seq":16,"station_code":"S1","cleared_allergens":["MILK"]}'

# 撤回 seq=15，必须带补录后看到的版号 2
curl -s -X POST http://localhost:8000/api/acceptances/15/withdraw \
  -H 'Content-Type: application/json' \
  -d '{"expected_version":2,"reason":"验收单号录错"}' | python3 -m json.tool
```

其他接口：

- `POST /api/carton-plate-checks`：外箱贴版核对（整单箱数匹配、逐箱可成立印版/漏项、必漏/排除/待查），详见第 6 节；示例 `GET /api/carton-plate-checks/example`。
- `GET /api/recheck-list`：质检复查工作单。
- `GET /api/events`：全厂流水及每条流水后的批次/工位状态。
- `GET /api/batches`：批次原料、标签、最后加工结果和漏列项。
- `GET /api/acceptances?version=N` / `GET /api/missing-items?version=N`：旧版快照。
- `GET /api/versions` / `GET /api/versions/{n}`：换版历史和完整回执。
- `DELETE /api/acceptances/{seq}?expected_version=N`：REST 风格撤回。

## 6. 外箱贴版核对 API（换卷记录核对）

换卷记录没记清哪些外箱贴了哪版印版时，用本接口按“整单箱数 + 每箱候选版”反推哪些印版可能真的贴过，再逐箱判断要不要重贴/看实物。

- 入口：`POST /api/carton-plate-checks`
- 在线示例：`GET /api/carton-plate-checks/example`
- 路径别名（同一处理函数）：`/api/carton-checks`、`/api/plate-checks`、`/api/box-checks`、`/api/label-reconciliation`、`/api/reconcile`、`/api/check`、`POST /api/recheck` 等。
- 可直接调用的一单：[`data/carton-check-example.json`](./data/carton-check-example.json)（7 箱 3 版，覆盖全部三种结论），[`requests.http`](./requests.http) 第 12 节可直接发送，终端演示：`BASE_URL=http://localhost:8000 ./scripts/carton_check_demo.sh`。

### 6.1 请求格式

```json
{
  "order_no": "DEMO-ORDER-001",
  "cartons": [
    {"carton_no": "C-003", "batch_no": "B-2603",
     "possible_plates": ["PLATE-EM", "PLATE-M"]}
  ],
  "plates": [
    {"plate_no": "PLATE-M",  "carton_count": 3, "printed_allergens": ["MILK"]},
    {"plate_no": "PLATE-EM", "carton_count": 2, "printed_allergens": ["EGG", "MILK"]}
  ]
}
```

- `cartons`：每箱给箱号、成品批号、**可能贴用的印版**（候选，可多个）。
- `plates`：每个印版报**实际贴了几箱** `carton_count` 和**印了哪些过敏原代码** `printed_allergens`（代码/名称/别名都可识别，如 `"乳"`→`MILK`）。
- 键名做了宽松别名：`cartons/boxes/外箱`、`plates/plate_versions/印版`、`carton_no/box_no/箱号`、`batch_no/成品批号/批号`、`possible_plates/candidate_plates/可能贴用的印版`、`carton_count/count/箱数` 等；也接受 `{"order": {...}}` 包装、箱/版映射写法，以及分离的 `plate_counts` + `plate_allergens` 映射。
- 上限：**最多 120 箱、12 个印版**，超出返回 `422 limit_exceeded`。

### 6.2 核算与判定规则

1. **外箱应标项**：取该批最后一道有效加工后的全部过敏原 `result_allergens`；内包装标签（即库内 `label_item`）已经列明/可别名覆盖的 `inner_label_allergens` 算已标，剩余 `outer_required_allergens` 直接取现行发布版 V 的 `missing_label_item` 快照。
2. **某版对某箱的漏项**：`missing_allergens = outer_required_allergens − 该版已印代码`。
3. **整单约束**：每箱实际只能对应一个印版；每个印版被分配到的箱数必须**恰好等于实报 `carton_count`**，且总箱数相等。
4. **能在整单中成立的印版**：不是简单看候选列表，而是求“把该箱固定为该版后，其余箱是否仍存在满足全部版数的整单分配”。实现为 `印版(容量=箱数)→箱(容量1)` 的二分图最大流；线上路径用**一次最大流 + 残差图 SCC** 同时求出全部可成立边（`app/reconcile.py`，另有逐对最大流参考实现，300 组随机用例验证两者一致），**不穷举 12^120 种贴法**。
5. **逐箱结论**（只对“可成立印版”判定；候选但整单不成立的版列入 `infeasible_plate_numbers`，不参与结论）：

| 条件 | `verdict` | `conclusion` | 质检动作 |
|---|---|---|---|
| 所有可成立印版都有漏项 | `must_reprint` | `必漏` | 无论实际是哪版都缺标识，外箱必须重贴 |
| 所有可成立印版都不漏 | `excluded` | `排除` | 无需重贴/开箱 |
| 有的版漏、有的版不漏 | `pending_inspection` | `待查` | 记录无法定论，需看实物确认实际印版 |

响应同时给英文码（`status/verdict/decision` 等）、中文（`conclusion/label/category`）、布尔位（`must_reprint/needs_inspection/is_excluded`）、`missing_by_plate` 紧凑映射和 `verdict_guide` 说明，便于不同调用方取值。

### 6.3 只报原因、不出逐箱结论的情形

以下情况 HTTP 仍为 `200`，但 `status="uncheckable"`、`checkable=false`、`cartons/results/items=[]`，只给结构化 `reasons`（含 `code/message` 与定位信息）：

- `unknown_batch` / `batch_no_missing`：出现库中没有的成品批号（逐批号列出涉及箱号）；
- `batch_without_process`：批号存在但没有任何有效加工流水（另有 `process_state_unavailable` 防御码）；
- `plate_report_missing`：候选印版没报箱数/印项；
- `plate_count_total_mismatch`：各版箱数合计与总箱数不符；
- `carton_without_candidate_plate`：某箱没有任何候选版；
- `plate_count_exceeds_candidates`：某版实报箱数大于把它列为候选的箱数；
- `no_consistent_assignment`：总数虽对，但不存在满足全部版数/候选的整单分配（**整单对不上**）。

请求结构无法解析、箱号/版号重复、箱数不是非负整数或超过 120/12 上限时，返回 `422`，形状沿用 `{"detail": {"error": ..., "reasons": [...]}}`。

### 6.4 版本一致性：核对期间照常补撤验收

`POST /api/carton-plate-checks` 是只读核对，不产生新版本、不阻塞验收写入。服务在**同一个 SQLite 读事务快照**内先读 `app_meta.current_version=V`，再读 V 的 `missing_label_item` 发布快照和对应 `event_state`，因此 `version/current_version/published_version` 与应标项必然同属一个现行发布版。核对过程中若验收补录/撤回提交到 V+1，本次核对仍完整对应 V，下一次核对自然取到 V+1。请求体里可选带 `expected_version/version`，仅回显 `seen_version` 与 `version_matches_seen`，不会让核对返回 409（写接口的乐观版号规则不变）。

### 6.5 示例单在 seed v1 上的结果

```text
C-001 B-2602 -> excluded/排除           可成立 [PLATE-M, PLATE-EM]，两版均不漏
C-002 B-2602 -> excluded/排除           [PLATE-M] 不漏
C-003 B-2603 -> pending_inspection/待查 [PLATE-EM 不漏 / PLATE-M 漏 EGG]
C-004 B-2603 -> excluded/排除           [PLATE-EM] 不漏
C-005 B-2601 -> excluded/排除           仅 PLATE-0 整单成立；PLATE-M 候选被箱数约束排除；MILK 内标已列
C-006 B-2604 -> excluded/排除           [PLATE-0]，WHEAT 内标已列
C-007 B-2603 -> must_reprint/必漏       [PLATE-M] 漏 EGG
summary: must_reprint=1 pending_inspection=1 excluded=5
```

补录 `seq=15` 的 S1/MILK 验收换到 v2 后，B-2603 应标项从 `[EGG,MILK]` 变为 `[EGG]`，核对响应的 `version` 同步为 2；撤回后回到 v3、应标项恢复。

## 7. 示范数据中的跨工位传播

初始流水：

| seq | 记录 | 核算结果 |
|---:|---|---|
| 10 | B-2601 在 S1 加工 | B-2601/S1：`{MILK}` |
| 20 | B-2602（原料 `EGG`）在 S1 加工 | B-2602/S1：`{EGG,MILK}` |
| 30 | B-2602 转到 S2 | B-2602/S2：`{EGG,MILK}` |
| 40 | B-2603（原料 `SOY`）在 S2 加工 | B-2603/S2：`{SOY,EGG,MILK}` |
| 50 | B-2604 在独立 S3 加工 | `{WHEAT}`，与 S1/S2 无关 |
| 60 | S1 班末验收清除 `EGG,MILK` | S1 清空 |

初始 v1 漏列项：

- `B-2602 / MILK`
- `B-2603 / EGG`
- `B-2603 / MILK`

补录 `seq=15` 的 S1 验收并清除 `MILK` 后：

- 定向重算：`[15, 20, 30, 40, 60]`
- 跳过加工：`[50]`
- 解除漏列：`B-2602/MILK`、`B-2603/MILK`
- 新增漏列：无
- 仍需复查：`B-2603/EGG`（因为 seq=15 只清 MILK，B-2602 的原料 EGG 仍会经 S1 → B-2602 → S2 传到 B-2603）

这覆盖了跨工位链路：`S1 清洁 → S1 加工 B-2602 → B-2602 转到 S2 → S2 加工 B-2603`。

撤回 `seq=15` 后：

- 定向重算：`[20, 30, 40, 60]`
- 跳过加工：`[50]`
- 新增回来：`B-2602/MILK`、`B-2603/MILK`
- 名单恢复为 v3，内容等同初始名单。

## 8. 实测结果

本环境已实际执行（依赖装在被 `.gitignore`/`.dockerignore` 忽略的 `.pydeps/`）：

```text
PYTHONPATH=/workspace:/workspace/.pydeps python3 -m pytest -q /workspace/tests
................                                                         [100%]
16 passed in 2.54s
```

测试覆盖：

1. 初始 SQLite 核算结果和流水排序；
2. HTTP 补录的跨工位影响链、新增/解除回执；
3. 过期版号返回 `409` 且不写入；
4. 核算失败返回 `422` 且现行版号/名单不变；
5. HTTP 撤回后漏列项恢复；
6. REST `DELETE` 撤回；
7. 多组补录/撤回后，定向重算状态与全量重算结果完全一致；
8. **新增**：示例整单的三种判定（必漏 1 / 待查 1 / 排除 5）与“整单可成立印版”筛选（C-005 的 PLATE-M 被箱数约束排除）；
9. **新增**：未知批号、无加工流水、箱数合计不符、总数相符但整单不可行、版数超过候选箱等场景均只回 `reasons` 且无逐箱结论；
10. **新增**：120 箱/12 版边界放行、121 箱/13 版返回 422；
11. **新增**：中文键名与过敏原别名（`"乳"`→`MILK`）可核对；
12. **新增**：补录验收换 v2 后核对版号与应标项同步变化，撤回后恢复；
13. **新增**：300 组随机用例下，SCC 一次求解与逐对最大流参考结果完全一致；120 箱 × 12 版且全部互为候选的最坏请求，接口实测约 1 秒内返回（主要耗时在 JSON 序列化）。

另外用固定随机种子跑过 30 次“任意空位补录 / 撤回已补录验收”的临时核对；每次变更后的定向 `event_state` 都与同一数据库上的全量重算逐行一致（该随机脚本未放入交付测试集）。

还实际启动过 Uvicorn（`127.0.0.1:8011`）并用 curl/`scripts/demo.sh` 验证：

```text
supplement 2 [15, 20, 30, 40, 60] [50]
resolved [('B-2602', 'MILK'), ('B-2603', 'MILK')]
missing  [('B-2603', 'EGG')]
stale    HTTP 409 version_conflict current_version=2
failure  HTTP 422 calculation_failed current_version=2
withdraw 3 [20, 30, 40, 60]
added    [('B-2602', 'MILK'), ('B-2603', 'MILK')]
```

新核对 API 的真实 HTTP 试跑结果：

```text
POST /api/carton-plate-checks（data/carton-check-example.json）
HTTP 200，status=completed，version=1
must_reprint=1 pending_inspection=1 excluded=5
未知批号 -> 200 uncheckable ['unknown_batch'] cartons=[]
整单不可行 -> 200 uncheckable/order_mismatch + reasons，cartons=0
121 箱 -> 422 carton_limit_exceeded
中文键名 + “乳”别名 -> completed，printed=['MILK']，verdict=must_reprint
补录 seq=15 后再核对 -> version=2，B-2603 required=['EGG']；旧 expected_version 写验收仍 409，核对照常 200
bash scripts/carton_check_demo.sh -> 两单均正常输出
```

`docker-compose.yml` 已用 PyYAML 解析校验；但当前交付沙箱没有 `docker` / `docker compose` 可执行程序，因此镜像 `docker compose up --build` 未在该沙箱内实际启动验证（本次改用本机 Uvicorn 完成 HTTP 试跑）。Dockerfile 按标准 `python:3.12-slim + uvicorn` 单 worker 方式编写，且 `COPY app/data/scripts/requests.http` 已包含新增文件，无需改动 Compose。

## 9. JSON 数据格式

最小结构如下，完整示例见 `data/seed.json`：

```json
{
  "allergens": [
    {"code": "MILK", "name": "乳", "aliases": ["牛乳", "牛奶"]}
  ],
  "batches": [
    {
      "batch_no": "B-001",
      "product_name": "示例产品",
      "raw_allergens": ["MILK"],
      "label_items": [
        {"text": "牛乳", "allergen_code": "MILK"}
      ]
    }
  ],
  "events": [
    {"seq": 10, "type": "process", "batch_no": "B-001", "station_code": "S1"},
    {"seq": 15, "type": "acceptance", "station_code": "S1", "cleared_allergens": ["MILK"]}
  ]
}
```

标签列项也支持纯字符串；导入和核算时会用过敏原代码、名称和别名做匹配。生产数据建议显式提供 `allergen_code`，避免自然语言别名误判。

## 10. 待补事项 / 上线前建议

外箱核对功能本身的边界与未做项：

- 沙箱内没有 Docker，`docker compose up --build` 未实机验证；已做 YAML 校验并用等价的本机 Uvicorn 跑通真实 HTTP 关键情形，建议在有 Docker 的环境补跑一次 compose 健康检查。
- 核对接口目前不落库、不生成核对回执编号/历史，只在响应里给所用发布版号；如质检需要留痕，可再加 `carton_check_receipt` 表和历史/导出接口。
- 响应为兼容不同调用方带了较多别名字段；在 120 箱 × 12 版且全部互为候选、每版都有漏项的极端输入下，JSON 约 10+ MB（本机序列化约 0.3 秒、TestClient 整请求约 1 秒）。真实单据通常只有几箱、几版，体积为几十 KB；如确有超大对抗输入，可加 `?format=lean` 去掉别名。
- “整单对不上”目前给总数/超候选等直观原因和通用 `no_consistent_assignment`，尚未输出最小 Hall 缺陷箱集合的中文推导。
- 印版印刷代码按过敏原代码/名称/别名解析，未做复合配料与“可能含有”提示；未知代码只在 `unrecognized_allergen_tokens` 提示，不阻断核对。

平台原有待补项：

- 增加认证、角色授权、操作签名和审计导出；当前为便于试调用，CORS 全开且 `/api/admin/reset` 默认开启，不应直接暴露到不受信网络。
- 当前是单 SQLite 文件和单 Uvicorn worker；多实例/高并发时建议迁移到 PostgreSQL，并保留同一套事务版号模型。
- 标签匹配目前是代码/别名/子串匹配；真实食品厂应维护标准过敏原字典、复合配料映射、“可能含有”提示和标签版本审批流。
- 尚未提供 CSV/Excel 上传和大批量导入任务；目前提供 JSON seed 与 CLI。
- 可进一步增加分页、按工位/批次筛选、复查状态流转、复检结果回填和通知/Webhook。
- 可在有 Docker 的环境补跑 `docker compose build` 与容器健康检查。
