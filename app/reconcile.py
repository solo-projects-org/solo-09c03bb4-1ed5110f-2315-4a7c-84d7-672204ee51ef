"""外箱/印版核对的纯逻辑：宽松入参归一化、整单容量匹配、逐箱判定。

本模块不依赖 FastAPI / SQLite，便于单测直接调用。

核心约束（来自核对需求）：

* 每箱实际只能贴一个印版；
* 每个印版实贴箱数必须与上报的 ``carton_count`` 完全一致；
* 不允许穷举整单贴法。这里用二分图容量最大流判断可行性，
  并对“某箱固定某候选版”逐对做多项式可行性验证，
  从而得到“能在整单中成立的印版”集合。
"""

from __future__ import annotations

import json
import re
from collections import deque
from typing import Any

MAX_CARTONS = 120
MAX_PLATES = 12

# 判定代码：英文规范码 + 中文结论，响应里会同时给出，方便不同调用方。
VERDICT_MUST_REPRINT = "must_reprint"
VERDICT_EXCLUDED = "excluded"
VERDICT_PENDING = "pending_inspection"

VERDICT_LABELS_ZH = {
    VERDICT_MUST_REPRINT: "必漏",
    VERDICT_EXCLUDED: "排除",
    VERDICT_PENDING: "待查",
}

VERDICT_GUIDE = {
    VERDICT_MUST_REPRINT: "必漏：该箱所有能在整单中成立的印版对该批都有漏项，外箱必须重贴。",
    VERDICT_EXCLUDED: "排除：该箱所有能成立的印版都不漏过敏原，无需重贴或开箱查看。",
    VERDICT_PENDING: "待查：能成立的印版中既有漏项版也有完整版，仅凭记录无法判定，需看实物。",
}


class CheckRequestError(ValueError):
    """请求结构/上限类错误（路由层映射为 422）。"""

    def __init__(self, message: str, *, code: str = "invalid_check_request", reasons: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.reasons = reasons or [{"code": code, "message": message}]


# ---------------------------------------------------------------------------
# 宽松键名匹配：snake_case / camelCase / PascalCase / kebab / 空格 / 中文
# ---------------------------------------------------------------------------


def _norm_key(key: Any) -> str:
    return re.sub(r"[\s_\-./]+", "", str(key)).lower()


def _as_norm_dict(obj: Any) -> dict[str, Any]:
    if not isinstance(obj, dict):
        return {}
    return {_norm_key(k): v for k, v in obj.items()}


def _pick(obj: Any, *names: str) -> Any:
    if not isinstance(obj, dict):
        return None
    norm = _as_norm_dict(obj)
    for name in names:
        value = norm.get(_norm_key(name))
        if value is not None:
            return value
    return None


def _maybe_json_loads(value: Any) -> Any:
    if isinstance(value, str):
        text = value.strip()
        if text and text[0] in "[{":
            try:
                return json.loads(text)
            except (ValueError, TypeError):
                return value
    return value


def _as_list(value: Any) -> list[Any]:
    value = _maybe_json_loads(value)
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple | set):
        return list(value)
    if isinstance(value, dict):
        # 允许 {"P1": {...}, "P2": 3} 这种映射写法。
        return [{"_key": key, **(val if isinstance(val, dict) else {"_value": val})} for key, val in value.items()]
    return [value]


def _as_int(value: Any) -> int | None:
    value = _maybe_json_loads(value)
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(float(text)) if ("." in text) else int(text)
        except ValueError:
            return None
    return None


def _as_str_list(value: Any) -> list[str]:
    value = _maybe_json_loads(value)
    if value is None:
        return []
    if isinstance(value, str):
        # 允许用逗号/顿号/空白分隔的一整串代码。
        parts = re.split(r"[,，、;；\s|/]+", value)
        return [p.strip() for p in parts if p.strip()]
    if isinstance(value, list | tuple | set):
        result: list[str] = []
        for item in value:
            if isinstance(item, dict):
                token = _pick(item, "code", "allergen_code", "allergenCode", "name", "代码")
                if token is not None:
                    result.append(str(token).strip())
            elif item is not None and str(item).strip():
                result.append(str(item).strip())
        return result
    return [str(value).strip()] if str(value).strip() else []


# ---------------------------------------------------------------------------
# 归一化后的请求结构
# ---------------------------------------------------------------------------


def normalize_check_request(payload: Any) -> dict[str, Any]:
    """把宽松 JSON 入参归一化为 ``{"order_no", "cartons", "plates", "seen_version"}``。

    结构/上限问题抛 :class:`CheckRequestError`；
    “业务对不上”（未知批号等）不在此处理，留给服务层出 reasons。
    """

    if not isinstance(payload, dict):
        raise CheckRequestError("请求体必须是 JSON 对象", code="invalid_body")

    # 兼容 {"data": {...}} / {"order": {...}} 之类的单层包装。
    body = payload
    if _pick(body, "cartons", "boxes", "items", "外箱", "carton_list") is None and _pick(
        body, "plates", "plate_versions", "versions", "印版"
    ) is None:
        for wrapper_key in ("data", "request", "payload", "body", "order", "order_request", "核对请求"):
            wrapped = body.get(wrapper_key) if wrapper_key in body else None
            if isinstance(wrapped, dict) and (
                _pick(wrapped, "cartons", "boxes", "items", "外箱") is not None
                or _pick(wrapped, "plates", "plate_versions", "印版") is not None
            ):
                body = wrapped
                break

    order_no = _pick(body, "order_no", "orderNo", "order_id", "orderId", "order_number", "工单号", "订单号", "单号")
    seen_version = _pick(body, "expected_version", "expectedVersion", "seen_version", "version", "seenVersion", "版号")

    raw_cartons = _pick(
        body,
        "cartons",
        "carton_list",
        "cartonList",
        "outer_cartons",
        "outerCartons",
        "boxes",
        "box_list",
        "cases",
        "items",
        "records",
        "外箱",
        "外箱记录",
        "箱清单",
        "carton_records",
    )
    raw_plates = _pick(
        body,
        "plates",
        "plate_reports",
        "plateReports",
        "plate_versions",
        "plateVersions",
        "print_plates",
        "printing_plates",
        "plate_usages",
        "versions",
        "imprints",
        "reports",
        "印版",
        "印版报告",
        "版",
    )

    # 兼容分离式上报：plate_counts={"P1":3} + plate_allergens={"P1":["MILK"]}。
    if raw_plates is None:
        counts_map = _pick(
            body, "plate_counts", "plateCount", "counts", "carton_counts", "各版箱数", "版数"
        )
        allergens_map = _pick(
            body,
            "plate_allergens",
            "plateAllergens",
            "plate_printed_allergens",
            "printed_allergens_by_plate",
            "allergens_by_plate",
            "各版过敏原",
        )
        if isinstance(counts_map, dict) or isinstance(allergens_map, dict):
            counts_map = counts_map if isinstance(counts_map, dict) else {}
            allergens_map = allergens_map if isinstance(allergens_map, dict) else {}
            synth: list[dict[str, Any]] = []
            for plate_no, count in counts_map.items():
                synth.append(
                    {
                        "plate_no": plate_no,
                        "carton_count": count,
                        "printed_allergens": allergens_map.get(plate_no, []),
                    }
                )
            for plate_no, codes in allergens_map.items():
                if plate_no not in counts_map:
                    synth.append(
                        {"plate_no": plate_no, "carton_count": 0, "printed_allergens": codes}
                    )
            raw_plates = synth

    carton_entries = _as_list(raw_cartons)
    plate_entries = _as_list(raw_plates)

    if not carton_entries:
        raise CheckRequestError(
            "至少要提交 1 箱的核对数据（cartons/boxes/外箱）",
            code="cartons_required",
        )
    if len(carton_entries) > MAX_CARTONS:
        raise CheckRequestError(
            f"单次最多核对 {MAX_CARTONS} 箱，本次提交 {len(carton_entries)} 箱",
            code="carton_limit_exceeded",
            reasons=[
                {
                    "code": "carton_limit_exceeded",
                    "message": f"单次最多核对 {MAX_CARTONS} 箱",
                    "limit": MAX_CARTONS,
                    "submitted": len(carton_entries),
                }
            ],
        )
    if len(plate_entries) > MAX_PLATES:
        raise CheckRequestError(
            f"单次最多核对 {MAX_PLATES} 个印版，本次提交 {len(plate_entries)} 个",
            code="plate_limit_exceeded",
            reasons=[
                {
                    "code": "plate_limit_exceeded",
                    "message": f"单次最多核对 {MAX_PLATES} 个印版",
                    "limit": MAX_PLATES,
                    "submitted": len(plate_entries),
                }
            ],
        )

    # ---- 印版台账 ----
    plates: dict[str, dict[str, Any]] = {}
    plate_order: list[str] = []
    for index, raw in enumerate(plate_entries):
        plate = _normalize_plate(raw, index)
        no = plate["plate_no"]
        if no in plates:
            raise CheckRequestError(
                f"印版号重复：{no}",
                code="duplicate_plate_no",
                reasons=[{"code": "duplicate_plate_no", "plate_no": no, "message": f"印版号 {no} 重复提交"}],
            )
        plates[no] = plate
        plate_order.append(no)

    # ---- 箱记录 ----
    cartons: list[dict[str, Any]] = []
    seen_carton_nos: set[str] = set()
    for index, raw in enumerate(carton_entries):
        carton = _normalize_carton(raw, index, plates)
        no = carton["carton_no"]
        if no in seen_carton_nos:
            raise CheckRequestError(
                f"箱号重复：{no}",
                code="duplicate_carton_no",
                reasons=[{"code": "duplicate_carton_no", "carton_no": no, "message": f"箱号 {no} 重复提交"}],
            )
        seen_carton_nos.add(no)
        cartons.append(carton)

    # 箱内联印版可能在归一化箱记录时直接补进了 plates 字典，补齐顺序台账。
    for no in plates:
        if no not in plate_order:
            plate_order.append(no)

    # 候选中出现、但台账没报箱数的印版（包含箱内联对象补进来的也已入台账）。
    referenced: set[str] = set()
    for carton in cartons:
        referenced.update(carton["possible_plates"])
    missing_reports = sorted(referenced - set(plates))

    distinct_plates = referenced | set(plates)
    if len(distinct_plates) > MAX_PLATES:
        raise CheckRequestError(
            f"涉及的不同印版最多 {MAX_PLATES} 个，本次出现 {len(distinct_plates)} 个",
            code="plate_limit_exceeded",
            reasons=[
                {
                    "code": "plate_limit_exceeded",
                    "message": f"单次最多核对 {MAX_PLATES} 个印版",
                    "limit": MAX_PLATES,
                    "submitted": len(distinct_plates),
                }
            ],
        )

    seen_version_int = _as_int(seen_version)

    return {
        "order_no": str(order_no).strip() if order_no is not None else None,
        "cartons": cartons,
        "plates": plates,
        "plate_order": plate_order,
        "missing_plate_reports": missing_reports,
        "seen_version": seen_version_int,
    }


def _normalize_plate(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        # 纯字符串视为只有版号；数字视为“第 index 版 + 箱数”意义不大，按无效处理。
        if isinstance(raw, str) and raw.strip():
            return {"plate_no": raw.strip(), "carton_count": None, "printed_tokens": []}
        raise CheckRequestError(
            f"plates[{index}] 必须是印版对象（plate_no/carton_count/printed_allergens）",
            code="invalid_plate",
        )

    injected_key = raw.get("_key")
    no = _pick(
        raw,
        "plate_no",
        "plateNo",
        "plate_number",
        "plateNumber",
        "plate_code",
        "plateCode",
        "plate_id",
        "version_no",
        "versionNo",
        "version_code",
        "code",
        "imprint",
        "印版号",
        "版号",
        "印版编号",
        "版本号",
        "编号",
    )
    if no is None and injected_key is not None and not str(injected_key).startswith("_"):
        no = injected_key
    if no is None:
        raise CheckRequestError(
            f"plates[{index}] 缺少 plate_no/印版号",
            code="plate_no_required",
            reasons=[{"code": "plate_no_required", "index": index, "message": f"第 {index + 1} 个印版缺少印版号"}],
        )
    plate_no = str(no).strip()

    count_raw = _pick(
        raw,
        "carton_count",
        "cartonCount",
        "box_count",
        "boxCount",
        "boxes_count",
        "count",
        "used_count",
        "usedCount",
        "used_boxes",
        "usedBoxes",
        "usage_count",
        "actual_count",
        "applied_count",
        "applied_box_count",
        "actual_boxes",
        "quantity",
        "qty",
        "cartons",
        "boxes",
        "贴版箱数",
        "实贴箱数",
        "实际箱数",
        "箱数",
        "贴了几箱",
    )
    # 映射写法 {"P1": 3} 时 _value 就是箱数。
    if count_raw is None and "_value" in raw and not isinstance(raw["_value"], dict | list):
        count_raw = raw["_value"]
    count = _as_int(count_raw)
    if count is None or count < 0:
        raise CheckRequestError(
            f"印版 {plate_no} 的 carton_count/箱数必须是非负整数，收到 {count_raw!r}",
            code="invalid_plate_count",
            reasons=[
                {
                    "code": "invalid_plate_count",
                    "plate_no": plate_no,
                    "value": count_raw,
                    "message": f"印版 {plate_no} 的实贴箱数必须是非负整数",
                }
            ],
        )

    printed_raw = _pick(
        raw,
        "printed_allergens",
        "printedAllergens",
        "printed_allergen_codes",
        "printedAllergenCodes",
        "allergen_codes_printed",
        "allergenCodesPrinted",
        "allergen_codes",
        "allergenCodes",
        "allergens",
        "allergen_list",
        "codes",
        "printed_codes",
        "printedCodes",
        "printed",
        "prints",
        "imprinted_allergens",
        "印刷过敏原",
        "印了哪些过敏原代码",
        "过敏原代码",
        "过敏原",
    )
    tokens = _as_str_list(printed_raw)
    return {"plate_no": plate_no, "carton_count": count, "printed_tokens": tokens}


def _normalize_carton(raw: Any, index: int, plates: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if isinstance(raw, str):
        # 纯字符串：当作箱号，其余字段缺失。
        return {"carton_no": raw.strip(), "batch_no": "", "possible_plates": []}

    if isinstance(raw, list | tuple):
        carton_no = f"#{index + 1}"
        batch_no = str(raw[0]).strip() if len(raw) >= 1 and raw[0] is not None else ""
        candidates = _as_str_list(raw[1]) if len(raw) >= 2 else []
        return {"carton_no": carton_no, "batch_no": batch_no, "possible_plates": _dedupe_str(candidates)}

    if not isinstance(raw, dict):
        raise CheckRequestError(
            f"cartons[{index}] 必须是对象（carton_no/batch_no/possible_plates）",
            code="invalid_carton",
        )

    injected_key = raw.get("_key")
    carton_no = _pick(
        raw,
        "carton_no",
        "cartonNo",
        "carton_number",
        "cartonNumber",
        "carton_code",
        "cartonCode",
        "carton_id",
        "cartonId",
        "box_no",
        "boxNo",
        "box_number",
        "boxNumber",
        "case_no",
        "caseNo",
        "case_code",
        "caseCode",
        "box_code",
        "boxCode",
        "outer_carton_no",
        "outer_box_no",
        "sn",
        "serial_no",
        "serialNo",
        "code",
        "id",
        "箱号",
        "外箱号",
        "外箱编号",
        "纸箱编号",
        "箱编号",
        "编号",
    )
    if carton_no is None and injected_key is not None:
        carton_no = injected_key
    if carton_no is None or not str(carton_no).strip():
        # 没给箱号时用行号兜底，避免整单因为一个空字段完全不可读；
        # 但仍然是唯一标识。
        carton_no = f"#row-{index + 1}"
    carton_no = str(carton_no).strip()

    batch_no = _pick(
        raw,
        "batch_no",
        "batchNo",
        "batch_number",
        "batchNumber",
        "batch_code",
        "batchCode",
        "batch",
        "product_batch_no",
        "productBatchNo",
        "finished_batch_no",
        "finishedBatchNo",
        "finished_goods_batch_no",
        "成品批号",
        "成品批次号",
        "生产批号",
        "批号",
        "批次号",
    )
    if batch_no is None and "_value" in raw and isinstance(raw["_value"], str):
        # {"C1": "B-2602"} 映射写法：值即批号。
        batch_no = raw["_value"]
    batch_no = str(batch_no).strip() if batch_no is not None else ""

    candidate_raw = _pick(
        raw,
        "possible_plates",
        "possiblePlates",
        "possible_plate_versions",
        "possiblePlateVersions",
        "candidate_plates",
        "candidatePlates",
        "plate_candidates",
        "plates",
        "plate_numbers",
        "plateNumbers",
        "plate_options",
        "options",
        "candidates",
        "possible",
        "may_be",
        "possible_versions",
        "possible_version_nos",
        "candidate_version_numbers",
        "candidate_plate_numbers",
        "possible_plate_nos",
        "plate_nos",
        "plate_version_numbers",
        "candidate_versions",
        "maybe_plates",
        "suspected_plates",
        "versions",
        "可能贴用的印版",
        "可能印版",
        "候选印版",
        "印版候选",
        "可能版本",
        "可能的版号",
        "印版",
    )
    candidates: list[str] = []
    for item in _as_list(candidate_raw):
        if isinstance(item, dict):
            no = _pick(
                item,
                "plate_no",
                "plateNo",
                "plate_code",
                "plateCode",
                "version",
                "version_no",
                "code",
                "印版号",
                "版号",
            )
            if no is None:
                continue
            no = str(no).strip()
            candidates.append(no)
            # 箱内联印版若带了箱数/印刷代码，而顶层台账缺失，则补登。
            if no not in plates:
                count = _as_int(_pick(item, "carton_count", "count", "box_count", "箱数"))
                tokens = _as_str_list(
                    _pick(item, "printed_allergens", "allergens", "codes", "printed", "过敏原代码")
                )
                if count is not None:
                    plates[no] = {"plate_no": no, "carton_count": count, "printed_tokens": tokens}
        elif item is not None and str(item).strip():
            candidates.append(str(item).strip())

    return {
        "carton_no": carton_no,
        "batch_no": batch_no,
        "possible_plates": _dedupe_str(candidates),
    }


def _dedupe_str(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


# ---------------------------------------------------------------------------
# 二分图容量最大流（Edmonds-Karp，规模 <= 12 版 + 120 箱，足够小且正确）
# ---------------------------------------------------------------------------


def _build_flow_graph(carton_options: list[set[str]], plate_counts: dict[str, int]):
    """构造 s -> 印版(容量=实报箱数) -> 箱(容量1) -> t 的网络。"""

    n_cartons = len(carton_options)
    plates = list(plate_counts)
    plate_index = {p: i for i, p in enumerate(plates)}

    source = 0
    plate_start = 1
    carton_start = plate_start + len(plates)
    sink = carton_start + n_cartons
    size = sink + 1

    graph: list[dict[int, int]] = [dict() for _ in range(size)]

    def add_edge(u: int, v: int, cap: int) -> None:
        # 平行/反向边用容量累加表示。
        graph[u][v] = graph[u].get(v, 0) + cap
        graph[v].setdefault(u, 0)

    for pi, plate in enumerate(plates):
        cap = int(plate_counts[plate])
        if cap > 0:
            add_edge(source, plate_start + pi, cap)

    # 记录每条候选边对应的节点，供 SCC 判定使用。
    candidate_edges: list[tuple[int, int, str, int]] = []
    for ci, options in enumerate(carton_options):
        carton_node = carton_start + ci
        add_edge(carton_node, sink, 1)
        for plate in options:
            pi = plate_index.get(plate)
            if pi is not None and plate_counts.get(plate, 0) > 0:
                plate_node = plate_start + pi
                add_edge(plate_node, carton_node, 1)
                candidate_edges.append((ci, plate_node, plate, carton_node))

    return {
        "graph": graph,
        "size": size,
        "source": source,
        "sink": sink,
        "plates": plates,
        "plate_start": plate_start,
        "carton_start": carton_start,
        "candidate_edges": candidate_edges,
    }


def _max_flow_value(graph: list[dict[int, int]], source: int, sink: int) -> int:
    flow = 0
    while True:
        parent: dict[int, int] = {source: source}
        queue = deque([source])
        while queue and sink not in parent:
            u = queue.popleft()
            for v, cap in graph[u].items():
                if cap > 0 and v not in parent:
                    parent[v] = u
                    queue.append(v)
        if sink not in parent:
            break
        v = sink
        while v != source:
            u = parent[v]
            graph[u][v] -= 1
            graph[v][u] = graph[v].get(u, 0) + 1
            v = u
        flow += 1
    return flow


def assignment_feasible(carton_options: list[set[str]], plate_counts: dict[str, int]) -> bool:
    """是否存在“每箱一版、每版恰好用满上报箱数”的整单分配。

    ``sum(plate_counts)`` 必须等于箱数；调用方通常已先检查。
    """

    n_cartons = len(carton_options)
    if sum(plate_counts.values()) != n_cartons:
        return False
    if n_cartons == 0:
        return True

    ctx = _build_flow_graph(carton_options, plate_counts)
    flow = _max_flow_value(ctx["graph"], ctx["source"], ctx["sink"])
    return flow == n_cartons


def _scc_components(graph: list[dict[int, int]]) -> list[int]:
    """Kosaraju 强连通分量；返回每个节点的分量编号。"""

    size = len(graph)
    adjacency: list[list[int]] = [
        [v for v, cap in edges.items() if cap > 0] for edges in graph
    ]
    reverse: list[list[int]] = [[] for _ in range(size)]
    for u, neighbors in enumerate(adjacency):
        for v in neighbors:
            reverse[v].append(u)

    visited = [False] * size
    order: list[int] = []
    for start in range(size):
        if visited[start]:
            continue
        stack: list[tuple[int, int]] = [(start, 0)]
        visited[start] = True
        while stack:
            node, next_idx = stack[-1]
            if next_idx < len(adjacency[node]):
                nxt = adjacency[node][next_idx]
                stack[-1] = (node, next_idx + 1)
                if not visited[nxt]:
                    visited[nxt] = True
                    stack.append((nxt, 0))
            else:
                order.append(node)
                stack.pop()

    component = [-1] * size
    comp_id = 0
    for start in reversed(order):
        if component[start] != -1:
            continue
        component[start] = comp_id
        stack = [start]
        while stack:
            u = stack.pop()
            for v in reverse[u]:
                if component[v] == -1:
                    component[v] = comp_id
                    stack.append(v)
        comp_id += 1
    return component


def admissible_plate_map(
    carton_options: list[set[str]], plate_counts: dict[str, int]
) -> list[list[str]] | None:
    """一次最大流 + 残差图 SCC，求每箱“能在某个整单解中使用”的印版。

    定理：在已经满载的最大流残差图里，候选边 p->i 可进入某个可行整单解，
    当且仅当它已被当前流使用，或其两个端点在同一强连通分量中
    （未使用边的正向残差仍在，同分量意味着存在 i->p 的残差回路可改流）。

    不可行时返回 None。输出顺序与每箱候选集合的遍历顺序一致；
    调用方一般直接传有序候选，故这里按 carton_options 无法保留顺序，
    统一返回排序后的版号，由调用方按原候选顺序过滤。
    """

    n_cartons = len(carton_options)
    if sum(plate_counts.values()) != n_cartons:
        return None
    if n_cartons == 0:
        return []

    ctx = _build_flow_graph(carton_options, plate_counts)
    graph = ctx["graph"]
    flow = _max_flow_value(graph, ctx["source"], ctx["sink"])
    if flow != n_cartons:
        return None

    component = _scc_components(graph)

    admissible: dict[int, list[str]] = {i: [] for i in range(n_cartons)}
    for ci, plate_node, plate_no, carton_node in ctx["candidate_edges"]:
        used = graph[carton_node].get(plate_node, 0) > 0  # 反向残差 == 流量
        forward_residual = graph[plate_node].get(carton_node, 0) > 0
        same_scc = component[plate_node] == component[carton_node]
        if used or (forward_residual and same_scc):
            admissible[ci].append(plate_no)

    # 去重并排序，避免集合遍历的不确定性。
    return [sorted(set(admissible[i])) for i in range(n_cartons)]


def feasible_plates_for_carton(
    carton_index: int,
    candidates: list[str],
    carton_options: list[set[str]],
    plate_counts: dict[str, int],
) -> list[str]:
    """逐个候选版验证：把该箱固定到该版后，其余箱是否仍有整单解。

    多项式次最大流，不枚举任何完整贴法组合。主要保留作交叉校验/测试参考；
    线上路径使用 :func:`admissible_plate_map` 一次求出全部可成立边。
    """

    feasible: list[str] = []
    for plate in candidates:
        if plate_counts.get(plate, 0) <= 0:
            continue
        residual_counts = dict(plate_counts)
        residual_counts[plate] -= 1
        remaining_options = [
            options for idx, options in enumerate(carton_options) if idx != carton_index
        ]
        if assignment_feasible(remaining_options, residual_counts):
            feasible.append(plate)
    return feasible


# ---------------------------------------------------------------------------
# 逐箱判定
# ---------------------------------------------------------------------------


def classify_carton(plate_assessments: list[dict[str, Any]]) -> str:
    """所有可行版都有漏项 -> 必漏；都不漏 -> 排除；否则待查。"""

    if not plate_assessments:
        # 整单可行时不会发生；防御性归为待查，而不是真空命题误判。
        return VERDICT_PENDING
    missing_flags = [bool(item["missing_allergens"]) for item in plate_assessments]
    if all(missing_flags):
        return VERDICT_MUST_REPRINT
    if not any(missing_flags):
        return VERDICT_EXCLUDED
    return VERDICT_PENDING
