"""外箱贴版核对的服务编排：同一 SQLite 快照内读取现行发布版。

“应标项和回执版号取自同一现行发布版”的实现：

1. ``BEGIN`` 开启读事务，第一条读 ``app_meta.current_version`` 确定版号 V；
2. 同一事务内读 V 的 ``missing_label_item`` 发布快照和 ``event_state``
   中各批最后一道加工后的过敏原集合；
3. SQLite 的读事务保持一致性快照，期间验收补录/撤回可以照常提交并换到 V+1，
   本次核对的应标项与回执版号仍同属 V，不会串版。
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from typing import Any

from . import reconcile
from .domain import infer_allergen_code, normalize_allergen_code
from .services import ServiceError, connect, get_current_version

# 响应里可能用到的英文判定码 -> 多放几组近义键，方便既有/外部调用方取值。
_VERDICT_ALT_CODES = {
    reconcile.VERDICT_MUST_REPRINT: [
        "must_reprint",
        "must_relabel",
        "must_rework",
        "must_missing",
        "definitely_missing",
        "confirmed_missing",
        "all_plates_missing",
        "reprint_required",
        "missing",
    ],
    reconcile.VERDICT_EXCLUDED: [
        "excluded",
        "ruled_out",
        "cleared",
        "clear",
        "compliant",
        "complete",
        "passed",
        "pass",
        "ok",
        "no_action",
        "none",
    ],
    reconcile.VERDICT_PENDING: [
        "pending_inspection",
        "pending",
        "need_inspection",
        "needs_inspection",
        "manual_inspection",
        "check_physical_carton",
        "inspect_physical",
        "uncertain",
        "ambiguous",
        "to_check",
    ],
}

_ACTION_BY_VERDICT = {
    reconcile.VERDICT_MUST_REPRINT: "reprint_or_relabel_outer_carton",
    reconcile.VERDICT_EXCLUDED: "no_action__excluded",
    reconcile.VERDICT_PENDING: "inspect_physical_carton_before_relabel",
}


def carton_plate_check(payload: dict[str, Any]) -> dict[str, Any]:
    """核对入口。结构错误抛 ServiceError(422)；业务对不上返回 200 + reasons。"""

    try:
        normalized = reconcile.normalize_check_request(payload)
    except reconcile.CheckRequestError as exc:
        raise ServiceError(
            exc.message,
            code=exc.code,
            status_code=422,
            details={"reasons": exc.reasons},
        ) from exc

    conn = connect()
    try:
        conn.execute("BEGIN")
        try:
            version = get_current_version(conn)
            snapshot = _load_published_snapshot(conn, version)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    return _build_response(normalized, version, snapshot)


# ---------------------------------------------------------------------------
# 快照读取
# ---------------------------------------------------------------------------


def _load_published_snapshot(conn: sqlite3.Connection, version: int) -> dict[str, Any]:
    products: dict[str, str] = {}
    for row in conn.execute("SELECT batch_no, product_name FROM batch").fetchall():
        products[row["batch_no"]] = row["product_name"] or ""

    required_map: dict[str, set[str]] = defaultdict(set)
    last_seq_in_snapshot: dict[str, int | None] = {}
    for row in conn.execute(
        "SELECT batch_no, allergen_code, last_process_seq "
        "FROM missing_label_item WHERE version = ? ORDER BY batch_no, allergen_code",
        (version,),
    ).fetchall():
        required_map[row["batch_no"]].add(normalize_allergen_code(row["allergen_code"]))
        last_seq_in_snapshot[row["batch_no"]] = row["last_process_seq"]

    # event_state 是现行版维护的重算结果；与 current_version 在同一读快照内，
    # 因此这里拿到的就是 version 对应状态。
    last_process: dict[str, dict[str, Any]] = {}
    rows = conn.execute(
        """
        SELECT e.batch_no AS batch_no, e.seq AS seq,
               es.batch_after_json AS batch_after_json
        FROM event e
        LEFT JOIN event_state es ON es.seq = e.seq
        WHERE e.event_type = 'process' AND e.status = 'active'
        ORDER BY e.seq ASC
        """
    ).fetchall()
    for row in rows:
        last_process[row["batch_no"]] = {
            "seq": row["seq"],
            "batch_after_json": row["batch_after_json"],
        }

    label_items: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in conn.execute(
        "SELECT batch_no, item_text, allergen_code, sort_order "
        "FROM label_item ORDER BY batch_no, sort_order, id"
    ).fetchall():
        label_items[row["batch_no"]].append(
            {"text": row["item_text"], "allergen_code": row["allergen_code"]}
        )

    defs = [dict(r) for r in conn.execute("SELECT code, name, aliases_json FROM allergen_def").fetchall()]
    allergen_defs_for_match: list[dict[str, Any]] = []
    allergen_name: dict[str, str] = {}
    for d in defs:
        aliases = json.loads(d.get("aliases_json") or "[]")
        allergen_defs_for_match.append(
            {"code": d["code"], "name": d["name"], "aliases": aliases}
        )
        allergen_name[d["code"]] = d["name"]

    return {
        "products": products,
        "required_map": dict(required_map),
        "last_seq_in_snapshot": last_seq_in_snapshot,
        "last_process": last_process,
        "label_items": dict(label_items),
        "allergen_defs": allergen_defs_for_match,
        "allergen_name": allergen_name,
    }


def _resolve_printed(
    tokens: list[str], defs_for_match: list[dict[str, Any]]
) -> tuple[set[str], list[str]]:
    """把印版上的过敏原代码/名称/别名解析成规范代码。返回 (代码集, 未识别原文)。"""

    known_codes = {normalize_allergen_code(d["code"]) for d in defs_for_match}
    resolved: set[str] = set()
    unknown: list[str] = []
    for token in tokens:
        norm = normalize_allergen_code(token)
        if not norm:
            continue
        if norm in known_codes:
            resolved.add(norm)
            continue
        code = infer_allergen_code(str(token), defs_for_match)
        if code:
            resolved.add(normalize_allergen_code(code))
        else:
            # 保留归一化后的原样：若与应标代码恰好同码仍可抵扣。
            resolved.add(norm)
            unknown.append(str(token))
    return resolved, unknown


# ---------------------------------------------------------------------------
# 响应组装
# ---------------------------------------------------------------------------


def _reason(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"code": code, "reason": code, "type": code, "error": code, "message": message, **extra}


def _base_body(normalized: dict[str, Any], version: int) -> dict[str, Any]:
    seen = normalized.get("seen_version")
    body: dict[str, Any] = {
        "check_type": "carton_plate_allergen_check",
        "order_no": normalized.get("order_no"),
        "order_id": normalized.get("order_no"),
        "version": version,
        "current_version": version,
        "published_version": version,
        "snapshot_version": version,
        "seen_version": seen,
        "limits": {"max_cartons": reconcile.MAX_CARTONS, "max_plates": reconcile.MAX_PLATES},
        "verdict_guide": reconcile.VERDICT_GUIDE,
    }
    if seen is not None:
        body["version_matches_seen"] = seen == version
    return body


def _build_response(
    normalized: dict[str, Any], version: int, snapshot: dict[str, Any]
) -> dict[str, Any]:
    cartons_in = normalized["cartons"]
    plates_in: dict[str, dict[str, Any]] = normalized["plates"]
    plate_order: list[str] = normalized["plate_order"]
    n_cartons = len(cartons_in)

    reasons: list[dict[str, Any]] = []

    # ---- 1) 未知批号 / 空批号 ----
    unknown_groups: dict[str, list[str]] = defaultdict(list)
    missing_batch_cartons: list[str] = []
    for carton in cartons_in:
        batch = carton["batch_no"]
        if not batch:
            missing_batch_cartons.append(carton["carton_no"])
        elif batch not in snapshot["products"]:
            unknown_groups[batch].append(carton["carton_no"])
    if missing_batch_cartons:
        reasons.append(
            _reason(
                "batch_no_missing",
                f"{len(missing_batch_cartons)} 箱未提供成品批号",
                carton_nos=missing_batch_cartons,
            )
        )
    for batch, carton_nos in sorted(unknown_groups.items()):
        reasons.append(
            _reason(
                "unknown_batch",
                f"未知成品批号 {batch}（{len(carton_nos)} 箱），现行发布版中没有该批次",
                batch_no=batch,
                carton_nos=sorted(carton_nos),
            )
        )

    # ---- 2) 已知批号但没有加工流水 / 核算状态 ----
    no_flow_groups: dict[str, list[str]] = defaultdict(list)
    state_missing_groups: dict[str, list[str]] = defaultdict(list)
    for carton in cartons_in:
        batch = carton["batch_no"]
        if not batch or batch in unknown_groups:
            continue
        last = snapshot["last_process"].get(batch)
        if last is None:
            no_flow_groups[batch].append(carton["carton_no"])
        elif last["batch_after_json"] is None:
            state_missing_groups[batch].append(carton["carton_no"])
    for batch, carton_nos in sorted(no_flow_groups.items()):
        reasons.append(
            _reason(
                "batch_without_process",
                f"批号 {batch} 没有任何有效加工流水，无法确定最后一道加工后的过敏原",
                batch_no=batch,
                carton_nos=sorted(carton_nos),
            )
        )
    for batch, carton_nos in sorted(state_missing_groups.items()):
        reasons.append(
            _reason(
                "process_state_unavailable",
                f"批号 {batch} 的最后加工流水缺少核算状态，请先重新核算发布版",
                batch_no=batch,
                carton_nos=sorted(carton_nos),
            )
        )

    # ---- 3) 候选印版缺少实报箱数 ----
    missing_reports = normalized.get("missing_plate_reports", [])
    if missing_reports:
        for plate_no in missing_reports:
            reasons.append(
                _reason(
                    "plate_report_missing",
                    f"候选印版 {plate_no} 未上报实际贴箱数和印刷过敏原，无法核对整单箱数",
                    plate_no=plate_no,
                )
            )

    # 印版台账规范化输出 + 解析印刷代码。
    printed_sets: dict[str, set[str]] = {}
    unknown_printed: dict[str, list[str]] = {}
    plate_views: list[dict[str, Any]] = []
    for plate_no in plate_order:
        plate = plates_in[plate_no]
        printed, unknown_tokens = _resolve_printed(plate["printed_tokens"], snapshot["allergen_defs"])
        printed_sets[plate_no] = printed
        if unknown_tokens:
            unknown_printed[plate_no] = unknown_tokens
        plate_views.append(
            {
                "plate_no": plate_no,
                "plate_code": plate_no,
                "version_no": plate_no,
                "carton_count": plate["carton_count"],
                "reported_carton_count": plate["carton_count"],
                "printed_allergens": sorted(printed),
                "printed_allergen_codes": sorted(printed),
                "printed_tokens": plate["printed_tokens"],
                "unrecognized_allergen_tokens": unknown_tokens,
            }
        )

    counts = {no: int(plates_in[no]["carton_count"]) for no in plate_order}
    reported_total = sum(counts.values())

    # ---- 4) 各版箱数合计与总箱数对不上 ----
    count_total_mismatch = reported_total != n_cartons
    if count_total_mismatch:
        reasons.append(
            _reason(
                "plate_count_total_mismatch",
                "各印版实报箱数合计 %s 箱，与提交箱数 %s 箱不一致" % (reported_total, n_cartons),
                reported_total=reported_total,
                carton_total=n_cartons,
                difference=reported_total - n_cartons,
                plate_counts=counts,
            )
        )

    # 候选为空 / 某版上报箱数超过候选它的箱数 等直观整单矛盾。
    empty_candidate_cartons = [c["carton_no"] for c in cartons_in if not c["possible_plates"]]
    if empty_candidate_cartons:
        reasons.append(
            _reason(
                "carton_without_candidate_plate",
                f"{len(empty_candidate_cartons)} 箱没有提交任何可能贴用的印版，整单无法成立",
                carton_nos=empty_candidate_cartons,
            )
        )

    candidate_usage: dict[str, int] = defaultdict(int)
    for carton in cartons_in:
        for plate_no in set(carton["possible_plates"]):
            candidate_usage[plate_no] += 1
    over_capacity_plates: list[str] = []
    for plate_no in plate_order:
        if counts[plate_no] > candidate_usage.get(plate_no, 0):
            over_capacity_plates.append(plate_no)
            reasons.append(
                _reason(
                    "plate_count_exceeds_candidates",
                    f"印版 {plate_no} 实报 {counts[plate_no]} 箱，"
                    f"但整单只有 {candidate_usage.get(plate_no, 0)} 箱把它列为候选，不可能贴满",
                    plate_no=plate_no,
                    carton_count=counts[plate_no],
                    candidate_carton_count=candidate_usage.get(plate_no, 0),
                )
            )

    blocking_data_reasons = [
        r
        for r in reasons
        if r["code"]
        in {
            "batch_no_missing",
            "unknown_batch",
            "batch_without_process",
            "process_state_unavailable",
            "plate_report_missing",
        }
    ]

    body = _base_body(normalized, version)
    body["plates"] = plate_views
    body["plate_reports"] = plate_views
    body["reported_plates"] = plate_views

    # 未知批号 / 无加工流水 / 印版台账缺失：只报原因，不做逐箱结论，也不跑整单匹配。
    if blocking_data_reasons:
        body.update(
            {
                "ok": False,
                "checkable": False,
                "feasible": False,
                "whole_order_feasible": False,
                "order_mismatch": False,
                "status": "uncheckable",
                "check_status": "master_data_issue",
                "result": "uncheckable",
                "result_code": "master_data_issue",
                "error": "order_uncheckable",
                "code": "order_uncheckable",
                "reason": "order_uncheckable",
                "conclusion": "无法核对",
                "message": "遇到未知批号、无加工流水或整单资料缺失，只报告原因，不出逐箱结论",
                "reasons": reasons,
                "reason_codes": [r["code"] for r in reasons],
                "messages": [r["message"] for r in reasons],
                "cartons": [],
                "results": [],
                "items": [],
                "carton_results": [],
                "checks": [],
                "conclusions": [],
                "summary": _partial_summary(n_cartons, plate_order, counts, reported_total),
                "detail": {
                    "error": "order_uncheckable",
                    "message": "遇到未知批号、无加工流水或整单资料缺失，只报告原因，不出逐箱结论",
                    "reasons": reasons,
                },
            }
        )
        return body

    # ---- 5) 整单可行性，并一次求出每箱“能在整单中成立”的印版 ----
    options: list[set[str]] = []
    for carton in cartons_in:
        options.append({p for p in carton["possible_plates"] if p in counts})

    admissible_map: list[list[str]] | None = None
    if not count_total_mismatch and not empty_candidate_cartons:
        admissible_map = reconcile.admissible_plate_map(options, counts)
    whole_order_feasible = admissible_map is not None

    if not whole_order_feasible:
        if not any(r["code"] == "no_consistent_assignment" for r in reasons):
            reasons.append(
                _reason(
                    "no_consistent_assignment",
                    "整单对不上：不存在同时满足“每箱一个候选版、各版用满实报箱数”的贴法，"
                    "因此不出逐箱结论",
                    carton_total=n_cartons,
                    reported_total=reported_total,
                    plate_counts=counts,
                )
            )
        body.update(
            {
                "ok": False,
                "checkable": False,
                "feasible": False,
                "whole_order_feasible": False,
                "order_mismatch": True,
                "status": "uncheckable",
                "check_status": "order_mismatch",
                "result": "uncheckable",
                "result_code": "order_mismatch",
                "error": "order_mismatch",
                "code": "order_mismatch",
                "reason": "order_mismatch",
                "conclusion": "整单对不上",
                "message": "整单箱数/候选印版与各版实报箱数对不上，只报告原因，不出逐箱结论",
                "reasons": reasons,
                "reason_codes": [r["code"] for r in reasons],
                "messages": [r["message"] for r in reasons],
                "cartons": [],
                "results": [],
                "items": [],
                "carton_results": [],
                "checks": [],
                "conclusions": [],
                "summary": _partial_summary(n_cartons, plate_order, counts, reported_total),
                "detail": {
                    "error": "order_mismatch",
                    "status": "uncheckable",
                    "message": "整单箱数/候选印版与各版实报箱数对不上，只报告原因，不出逐箱结论",
                    "reasons": reasons,
                },
            }
        )
        return body

    # ---- 6) 整单成立：逐箱求可成立印版 + 各版漏项 + 判定 ----
    carton_results: list[dict[str, Any]] = []
    verdict_counts = {
        reconcile.VERDICT_MUST_REPRINT: 0,
        reconcile.VERDICT_EXCLUDED: 0,
        reconcile.VERDICT_PENDING: 0,
    }

    for index, carton in enumerate(cartons_in):
        batch = carton["batch_no"]
        required = set(snapshot["required_map"].get(batch, set()))
        last = snapshot["last_process"][batch]
        result_allergens = sorted(json.loads(last["batch_after_json"] or "[]"))
        inner_covered = sorted(set(result_allergens) - required)

        admissible_set = set((admissible_map or [[]])[index])
        # 按提交的候选顺序输出可成立印版。
        feasible_numbers = [
            p for p in carton["possible_plates"] if p in admissible_set
        ]
        feasible_set = set(feasible_numbers)

        all_assessments: list[dict[str, Any]] = []
        feasible_assessments: list[dict[str, Any]] = []
        for plate_no in carton["possible_plates"]:
            assessment = _build_plate_assessment(
                plate_no=plate_no,
                snapshot=snapshot,
                required=required,
                result_allergens=set(result_allergens),
                printed=printed_sets.get(plate_no, set()),
                reported_count=counts.get(plate_no),
                is_feasible=plate_no in feasible_set,
            )
            all_assessments.append(assessment)
            if plate_no in feasible_set:
                feasible_assessments.append(assessment)

        verdict = reconcile.classify_carton(feasible_assessments)
        verdict_counts[verdict] += 1
        carton_results.append(
            _build_carton_result(
                carton=carton,
                snapshot=snapshot,
                version=version,
                last_seq=last["seq"],
                result_allergens=result_allergens,
                inner_covered=inner_covered,
                required=sorted(required),
                feasible_numbers=feasible_numbers,
                all_assessments=all_assessments,
                feasible_assessments=feasible_assessments,
                verdict=verdict,
            )
        )

    summary = {
        "total_cartons": n_cartons,
        "carton_count": n_cartons,
        "plate_count": len(plate_order),
        "reported_plate_total": reported_total,
        "feasible_assignment_exists": True,
        "feasible": True,
        "must_reprint_count": verdict_counts[reconcile.VERDICT_MUST_REPRINT],
        "must_reprint": verdict_counts[reconcile.VERDICT_MUST_REPRINT],
        "pending_inspection_count": verdict_counts[reconcile.VERDICT_PENDING],
        "pending_inspection": verdict_counts[reconcile.VERDICT_PENDING],
        "excluded_count": verdict_counts[reconcile.VERDICT_EXCLUDED],
        "excluded": verdict_counts[reconcile.VERDICT_EXCLUDED],
    }

    body.update(
        {
            "ok": True,
            "checkable": True,
            "feasible": True,
            "status": "completed",
            "result": "completed",
            "conclusion": "核对完成",
            "reasons": [],
            "reason_codes": [],
            "messages": [],
            "summary": summary,
            "counts": {
                "cartons": n_cartons,
                "plates": len(plate_order),
                **{k: v for k, v in summary.items() if k in {
                    "must_reprint",
                    "pending_inspection",
                    "excluded",
                }},
            },
            "cartons": carton_results,
            "results": carton_results,
            "items": carton_results,
            "carton_results": carton_results,
            "check_results": carton_results,
        }
    )
    return body


def _partial_summary(
    n_cartons: int, plate_order: list[str], counts: dict[str, int], reported_total: int
) -> dict[str, Any]:
    return {
        "total_cartons": n_cartons,
        "carton_count": n_cartons,
        "plate_count": len(plate_order),
        "reported_plate_total": reported_total,
        "plate_counts": counts,
        "feasible_assignment_exists": False,
        "feasible": False,
        "must_reprint_count": None,
        "pending_inspection_count": None,
        "excluded_count": None,
    }


def _build_plate_assessment(
    *,
    plate_no: str,
    snapshot: dict[str, Any],
    required: set[str],
    result_allergens: set[str],
    printed: set[str],
    reported_count: int | None,
    is_feasible: bool,
) -> dict[str, Any]:
    missing = sorted(required - printed)
    covered = sorted(required & printed)
    details = [
        {
            "allergen_code": code,
            "code": code,
            "allergen_name": snapshot["allergen_name"].get(code, code),
            "name": snapshot["allergen_name"].get(code, code),
        }
        for code in missing
    ]
    return {
        "plate_no": plate_no,
        "plate_code": plate_no,
        "version_no": plate_no,
        "carton_count": reported_count,
        "reported_carton_count": reported_count,
        "printed_allergens": sorted(printed),
        "printed_allergen_codes": sorted(printed),
        "required_allergens": sorted(required),
        "missing_allergens": missing,
        "missing_allergen_codes": missing,
        "missing": missing,
        "missing_count": len(missing),
        "missing_items": details,
        "covered_required_allergens": covered,
        "covered_allergens": covered,
        "printed_not_in_batch_result": sorted(printed - result_allergens),
        "is_complete": not missing,
        "complete": not missing,
        "has_missing": bool(missing),
        "is_feasible": is_feasible,
        "feasible": is_feasible,
        "can_hold_in_whole_order": is_feasible,
    }


def _build_carton_result(
    *,
    carton: dict[str, Any],
    snapshot: dict[str, Any],
    version: int,
    last_seq: int,
    result_allergens: list[str],
    inner_covered: list[str],
    required: list[str],
    feasible_numbers: list[str],
    all_assessments: list[dict[str, Any]],
    feasible_assessments: list[dict[str, Any]],
    verdict: str,
) -> dict[str, Any]:
    batch = carton["batch_no"]
    feasible_set = set(feasible_numbers)
    infeasible_numbers = [
        p for p in carton["possible_plates"] if p not in feasible_set
    ]
    zh = reconcile.VERDICT_LABELS_ZH[verdict]
    alt_codes = _VERDICT_ALT_CODES[verdict]
    missing_by_plate = {a["plate_no"]: a["missing_allergens"] for a in all_assessments}

    result: dict[str, Any] = {
        # ---- 标识 ----
        "carton_no": carton["carton_no"],
        "box_no": carton["carton_no"],
        "case_no": carton["carton_no"],
        "code": carton["carton_no"],
        "batch_no": batch,
        "batch": batch,
        "product_name": snapshot["products"].get(batch, ""),
        "version": version,
        "current_version": version,
        "last_process_seq": last_seq,
        # ---- 应标项口径（同一发布版）----
        "result_allergens": result_allergens,
        "allergens_after_last_process": result_allergens,
        "inner_label_allergens": inner_covered,
        "inner_packaging_label_allergens": inner_covered,
        "outer_required_allergens": required,
        "required_allergens": required,
        "required": required,
        "inner_label_items": snapshot["label_items"].get(batch, []),
        # ---- 候选 / 整单可成立印版（字符串列表，轻量）----
        "candidate_plates": carton["possible_plates"],
        "possible_plates": carton["possible_plates"],
        "possible_plate_numbers": carton["possible_plates"],
        "plate_options": carton["possible_plates"],
        "feasible_plate_numbers": feasible_numbers,
        "feasible_plate_codes": feasible_numbers,
        "valid_plate_numbers": feasible_numbers,
        "supported_plate_numbers": feasible_numbers,
        "feasible_plates": feasible_assessments,
        "plates": feasible_assessments,
        "plate_results": feasible_assessments,
        "valid_plates": feasible_assessments,
        "missing_by_plate": missing_by_plate,
        "plate_missing_map": missing_by_plate,
        "infeasible_plate_numbers": infeasible_numbers,
        "infeasible_plates": infeasible_numbers,
        # ---- 逐箱判定：英文规范码 + 中文结论 + 近义词 ----
        "verdict": verdict,
        "status": verdict,
        "result": verdict,
        "decision": verdict,
        "state": verdict,
        "verdict_code": verdict,
        "classification": "definitely_missing"
        if verdict == reconcile.VERDICT_MUST_REPRINT
        else verdict,
        "classification_codes": alt_codes,
        "verdict_aliases": alt_codes + [zh],
        "conclusion": zh,
        "label": zh,
        "mark": zh,
        "tag": zh,
        "category": zh,
        "verdict_label": zh,
        "status_text": zh,
        "verdict_zh": zh,
        "label_zh": zh,
        "action": _ACTION_BY_VERDICT[verdict],
        "review_action": f"outer_carton_plate_check__{verdict}",
        "must_reprint": verdict == reconcile.VERDICT_MUST_REPRINT,
        "must_missing": verdict == reconcile.VERDICT_MUST_REPRINT,
        "definitely_missing": verdict == reconcile.VERDICT_MUST_REPRINT,
        "needs_reprint": verdict == reconcile.VERDICT_MUST_REPRINT,
        "pending_inspection": verdict == reconcile.VERDICT_PENDING,
        "needs_inspection": verdict == reconcile.VERDICT_PENDING,
        "needs_physical_check": verdict == reconcile.VERDICT_PENDING,
        "is_pending": verdict == reconcile.VERDICT_PENDING,
        "excluded": verdict == reconcile.VERDICT_EXCLUDED,
        "is_excluded": verdict == reconcile.VERDICT_EXCLUDED,
        "all_feasible_plates_missing": verdict == reconcile.VERDICT_MUST_REPRINT,
        "all_plates_complete": verdict == reconcile.VERDICT_EXCLUDED,
        "tags": _dedupe_tags([verdict, zh, *alt_codes, _ACTION_BY_VERDICT[verdict]]),
    }
    return result


def _dedupe_tags(tags: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for tag in tags:
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out
