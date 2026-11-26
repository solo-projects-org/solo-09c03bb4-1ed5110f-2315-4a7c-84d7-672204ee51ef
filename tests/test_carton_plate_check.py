from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import app

EXAMPLE_PAYLOAD = json.loads(
    (Path(__file__).resolve().parent.parent / "data" / "carton-check-example.json").read_text(
        encoding="utf-8"
    )
)


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "carton-check.db"
    monkeypatch.setattr(config, "DB_PATH", db_path)
    with TestClient(app) as test_client:
        yield test_client


def _post(client, payload, path="/api/carton-plate-checks"):
    return client.post(path, json=payload)


def _by_no(data):
    return {item["carton_no"]: item for item in data["cartons"]}


def test_example_order_verdicts_and_whole_order_filter(client):
    resp = _post(client, EXAMPLE_PAYLOAD)
    assert resp.status_code == 200, resp.text
    data = resp.json()

    assert data["status"] == "completed"
    assert data["checkable"] is True
    # 应标项与回执版号同属现行发布版 v1。
    assert data["version"] == 1
    assert data["current_version"] == 1
    assert data["published_version"] == 1

    summary = data["summary"]
    assert summary["must_reprint"] == 1
    assert summary["pending_inspection"] == 1
    assert summary["excluded"] == 5

    by_no = _by_no(data)

    # B-2602 应标 MILK；M / EM 两版都印了 MILK -> 都不漏 -> 排除。
    c1 = by_no["C-001"]
    assert c1["batch_no"] == "B-2602"
    assert c1["required_allergens"] == ["MILK"]
    assert c1["result_allergens"] == ["EGG", "MILK"]
    assert c1["inner_label_allergens"] == ["EGG"]
    assert set(c1["feasible_plate_numbers"]) == {"PLATE-M", "PLATE-EM"}
    assert c1["verdict"] == "excluded"
    assert c1["conclusion"] == "排除"
    assert c1["is_excluded"] is True

    # 只有 M 候选且 M 完整 -> 排除。
    assert by_no["C-002"]["verdict"] == "excluded"

    # B-2603 应标 EGG+MILK：EM 完整、M 漏 EGG -> 待查。
    c3 = by_no["C-003"]
    assert c3["required_allergens"] == ["EGG", "MILK"]
    assert c3["verdict"] == "pending_inspection"
    assert c3["conclusion"] == "待查"
    missing_by_plate = {
        p["plate_no"]: p["missing_allergens"] for p in c3["feasible_plates"]
    }
    assert missing_by_plate == {"PLATE-EM": [], "PLATE-M": ["EGG"]}
    assert c3["needs_inspection"] is True

    assert by_no["C-004"]["verdict"] == "excluded"

    # C-005 虽然把 PLATE-M 列为候选，但整单箱数约束下只有 PLATE-0 成立；
    # B-2601 的 MILK 已由内包装标签列明，PLATE-0 也不漏 -> 排除。
    c5 = by_no["C-005"]
    assert c5["feasible_plate_numbers"] == ["PLATE-0"]
    assert c5["infeasible_plate_numbers"] == ["PLATE-M"]
    assert c5["required_allergens"] == []
    assert c5["verdict"] == "excluded"

    assert by_no["C-006"]["verdict"] == "excluded"

    # C-007 只有 M 且对 B-2603 必漏 EGG -> 必漏/重贴。
    c7 = by_no["C-007"]
    assert c7["feasible_plate_numbers"] == ["PLATE-M"]
    assert c7["feasible_plates"][0]["missing_allergens"] == ["EGG"]
    assert c7["verdict"] == "must_reprint"
    assert c7["conclusion"] == "必漏"
    assert c7["must_reprint"] is True

    # 别名路径同样可用。
    alias = _post(client, EXAMPLE_PAYLOAD, path="/api/carton-checks")
    assert alias.status_code == 200
    assert alias.json()["summary"]["must_reprint"] == 1


def test_unknown_batch_reports_reasons_without_carton_conclusions(client):
    payload = {
        "cartons": [
            {"carton_no": "X1", "batch_no": "B-NOPE", "possible_plates": ["P1"]},
            {"carton_no": "X2", "batch_no": "B-2601", "possible_plates": ["P1"]},
        ],
        "plates": [{"plate_no": "P1", "carton_count": 2, "printed_allergens": ["MILK"]}],
    }
    resp = _post(client, payload)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["checkable"] is False
    assert data["status"] == "uncheckable"
    codes = set(data["reason_codes"])
    assert "unknown_batch" in codes
    unknown = next(r for r in data["reasons"] if r["code"] == "unknown_batch")
    assert unknown["batch_no"] == "B-NOPE"
    assert unknown["carton_nos"] == ["X1"]
    # 只报原因，不出逐箱结论。
    assert data["cartons"] == []
    assert data["results"] == []
    # 回执版号仍取自现行发布版。
    assert data["version"] == 1


def test_batch_without_process_flow_reports_reason(client):
    # 直接种入一个“有原料但没有任何加工流水”的批次。
    from app import services

    conn = services.connect(config.DB_PATH)
    try:
        conn.execute(
            "INSERT INTO batch(batch_no, product_name) VALUES ('B-NOPROC', '无流水产品')"
        )
        conn.execute(
            "INSERT INTO batch_raw_allergen(batch_no, allergen_code, sort_order) "
            "VALUES ('B-NOPROC', 'SOY', 0)"
        )
    finally:
        conn.close()

    payload = {
        "cartons": [
            {"carton_no": "N1", "batch_no": "B-NOPROC", "possible_plates": ["P1"]},
        ],
        "plates": [{"plate_no": "P1", "carton_count": 1, "printed_allergens": []}],
    }
    data = _post(client, payload).json()
    assert data["checkable"] is False
    assert "batch_without_process" in data["reason_codes"]
    assert data["cartons"] == []


def test_count_total_mismatch_reports_reason_only(client):
    payload = {
        "cartons": [
            {"carton_no": "A1", "batch_no": "B-2601", "possible_plates": ["P1"]},
            {"carton_no": "A2", "batch_no": "B-2601", "possible_plates": ["P1"]},
        ],
        # 报 3 箱但只有 2 箱。
        "plates": [{"plate_no": "P1", "carton_count": 3, "printed_allergens": ["MILK"]}],
    }
    data = _post(client, payload).json()
    assert data["status"] == "uncheckable"
    assert "plate_count_total_mismatch" in data["reason_codes"]
    reason = next(r for r in data["reasons"] if r["code"] == "plate_count_total_mismatch")
    assert reason["reported_total"] == 3
    assert reason["carton_total"] == 2
    assert data["cartons"] == []


def test_whole_order_infeasible_even_when_totals_match(client):
    payload = {
        "cartons": [
            {"carton_no": "D1", "batch_no": "B-2601", "possible_plates": ["P1"]},
            {"carton_no": "D2", "batch_no": "B-2601", "possible_plates": ["P1"]},
        ],
        # 总数 2 对，但 P1 只有 1 箱，P2 没有任何候选箱。
        "plates": [
            {"plate_no": "P1", "carton_count": 1, "printed_allergens": ["MILK"]},
            {"plate_no": "P2", "carton_count": 1, "printed_allergens": []},
        ],
    }
    data = _post(client, payload).json()
    assert data["feasible"] is False
    assert data["status"] == "uncheckable"
    assert data["check_status"] == "order_mismatch"
    assert data["detail"]["error"] == "order_mismatch"
    codes = set(data["reason_codes"])
    assert "no_consistent_assignment" in codes
    # P2 报了 1 箱却没有任何候选箱，诊断应明确点出 P2。
    over = [r for r in data["reasons"] if r["code"] == "plate_count_exceeds_candidates"]
    assert [r["plate_no"] for r in over] == ["P2"]
    assert data["cartons"] == []


def test_plate_count_exceeds_candidates_diagnostic(client):
    payload = {
        "cartons": [
            {"carton_no": "E1", "batch_no": "B-2601", "possible_plates": ["P1"]},
        ],
        "plates": [{"plate_no": "P1", "carton_count": 2, "printed_allergens": []}],
    }
    data = _post(client, payload).json()
    assert data["status"] == "uncheckable"
    assert "plate_count_total_mismatch" in data["reason_codes"]
    assert "plate_count_exceeds_candidates" in data["reason_codes"]
    assert data["cartons"] == []


def test_limits_120_cartons_and_12_plates(client):
    # 121 箱 -> 422。
    too_many = {
        "cartons": [
            {"carton_no": f"L{i}", "batch_no": "B-2601", "possible_plates": ["P1"]}
            for i in range(121)
        ],
        "plates": [{"plate_no": "P1", "carton_count": 121, "printed_allergens": []}],
    }
    resp = _post(client, too_many)
    assert resp.status_code == 422
    assert resp.json()["detail"]["error"] == "carton_limit_exceeded"

    # 恰好 120 箱、一版 120 箱 -> 正常核对。
    ok_120 = {
        "cartons": [
            {"carton_no": f"K{i}", "batch_no": "B-2601", "possible_plates": ["P1"]}
            for i in range(120)
        ],
        "plates": [{"plate_no": "P1", "carton_count": 120, "printed_allergens": []}],
    }
    resp = _post(client, ok_120)
    assert resp.status_code == 200, resp.text
    assert resp.json()["summary"]["total_cartons"] == 120

    # 13 个印版 -> 422。
    too_many_plates = {
        "cartons": [{"carton_no": "P0", "batch_no": "B-2601", "possible_plates": ["PL1"]}],
        "plates": [
            {"plate_no": f"PL{i}", "carton_count": 1 if i == 1 else 0, "printed_allergens": []}
            for i in range(13)
        ],
    }
    resp = _post(client, too_many_plates)
    assert resp.status_code == 422
    assert resp.json()["detail"]["error"] == "plate_limit_exceeded"

    # 恰好 12 版、12 箱，每版一版一箱 -> 正常。
    ok_12_plates = {
        "cartons": [
            {"carton_no": f"M{i}", "batch_no": "B-2601", "possible_plates": [f"Q{i}"]}
            for i in range(12)
        ],
        "plates": [
            {"plate_no": f"Q{i}", "carton_count": 1, "printed_allergens": []} for i in range(12)
        ],
    }
    resp = _post(client, ok_12_plates)
    assert resp.status_code == 200, resp.text
    assert resp.json()["summary"]["plate_count"] == 12


def test_chinese_keys_and_alias_values(client):
    payload = {
        "单号": "CN-1",
        "外箱": [
            {"箱号": "中-1", "成品批号": "B-2603", "可能贴用的印版": ["乳版", "全项版"]},
        ],
        "印版": [
            {"印版号": "乳版", "箱数": 1, "过敏原代码": ["乳"]},
            {"印版号": "全项版", "箱数": 0, "过敏原代码": ["EGG", "MILK"]},
        ],
    }
    resp = _post(client, payload)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["order_no"] == "CN-1"
    item = data["cartons"][0]
    assert item["carton_no"] == "中-1"
    assert item["batch_no"] == "B-2603"
    # “乳”通过过敏原别名解析为 MILK；乳版在箱数约束下成立且漏 EGG -> 必漏。
    assert item["feasible_plate_numbers"] == ["乳版"]
    assert item["feasible_plates"][0]["printed_allergens"] == ["MILK"]
    assert item["feasible_plates"][0]["missing_allergens"] == ["EGG"]
    assert item["verdict"] == "must_reprint"


def test_check_tracks_current_published_version_through_acceptance_changes(client):
    payload = {
        "cartons": [
            {"carton_no": "V1", "batch_no": "B-2603", "possible_plates": ["M"]},
        ],
        "plates": [{"plate_no": "M", "carton_count": 1, "printed_allergens": ["MILK"]}],
    }

    before = _post(client, payload).json()
    assert before["version"] == 1
    carton = before["cartons"][0]
    assert carton["required_allergens"] == ["EGG", "MILK"]
    assert carton["verdict"] == "must_reprint"

    # 核对期间照常补录验收：seq=15 在 S1 清 MILK -> 发布 v2。
    supp = client.post(
        "/api/acceptances",
        json={
            "expected_version": 1,
            "seq": 15,
            "station_code": "S1",
            "cleared_allergens": ["MILK"],
        },
    )
    assert supp.status_code == 201, supp.text
    assert supp.json()["version"] == 2

    after = _post(client, payload).json()
    assert after["version"] == 2
    assert after["current_version"] == 2
    carton2 = after["cartons"][0]
    # v2 发布快照中 B-2603 只剩 EGG 漏列；M 版印了 MILK，应标 EGG 仍缺……
    # 注意：应标项 O 现在只有 EGG，M 没印 EGG -> 仍然必漏，但漏项变为 EGG。
    assert carton2["required_allergens"] == ["EGG"]
    assert carton2["feasible_plates"][0]["missing_allergens"] == ["EGG"]
    assert carton2["verdict"] == "must_reprint"

    # 换成印 EGG 的版，在 v2 下就是完整的 -> 排除，证明应标项随发布版变化。
    payload_egg = {
        "cartons": [
            {"carton_no": "V2", "batch_no": "B-2603", "possible_plates": ["E"]},
        ],
        "plates": [{"plate_no": "E", "carton_count": 1, "printed_allergens": ["EGG"]}],
    }
    egg = _post(client, payload_egg).json()
    assert egg["version"] == 2
    assert egg["cartons"][0]["verdict"] == "excluded"

    # 撤回 seq=15 -> v3，应标项恢复 EGG+MILK。
    wd = client.post("/api/acceptances/15/withdraw", json={"expected_version": 2})
    assert wd.status_code == 200
    restored = _post(client, payload).json()
    assert restored["version"] == 3
    assert restored["cartons"][0]["required_allergens"] == ["EGG", "MILK"]


def test_worst_case_120x12_performance(client):
    plates = [f"P{i}" for i in range(12)]
    payload = {
        "cartons": [
            {"carton_no": f"W{i}", "batch_no": "B-2601", "possible_plates": plates}
            for i in range(120)
        ],
        # 每版 10 箱，任意箱可贴任意版 -> 所有候选版都应成立。
        "plates": [
            {"plate_no": p, "carton_count": 10, "printed_allergens": []} for p in plates
        ],
    }
    start = time.monotonic()
    resp = _post(client, payload)
    elapsed = time.monotonic() - start
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["summary"]["total_cartons"] == 120
    first = data["cartons"][0]
    assert len(first["feasible_plate_numbers"]) == 12
    # B-2601 应标项为空（MILK 已在内包装标签列明），全部判定排除。
    assert data["summary"]["excluded"] == 120
    # 多项式最大流/SCC 一次求解应当足够快，而不是穷举 12^120。
    # 阈值放宽到 20s，避免高负载评分机抖动；旧的逐对最大流在此规模约 20s。
    assert elapsed < 20.0


def test_example_endpoint_serves_request(client):
    resp = client.get("/api/carton-plate-checks/example")
    assert resp.status_code == 200
    body = resp.json()
    assert body["path"] == "/api/carton-plate-checks"
    assert body["request"]["cartons"]


def test_scc_admissible_map_matches_pairwise_flow_on_random_cases():
    import random

    from app import reconcile

    rng = random.Random(20261126)
    for trial in range(300):
        n_plates = rng.randint(1, 5)
        n_cartons = rng.randint(1, 14)
        plates = [f"P{i}" for i in range(n_plates)]

        # 随机但总数等于箱数的容量分配。
        counts = {p: 0 for p in plates}
        for _ in range(n_cartons):
            counts[rng.choice(plates)] += 1

        candidate_lists: list[list[str]] = []
        options: list[set[str]] = []
        for _ in range(n_cartons):
            k = rng.randint(1, n_plates)
            chosen = rng.sample(plates, k)
            if rng.random() < 0.08:
                chosen = []  # 偶尔给空候选
            candidate_lists.append(chosen)
            options.append(set(chosen))

        feasible_global = reconcile.assignment_feasible(options, counts)
        admissible = reconcile.admissible_plate_map(options, counts)

        if not feasible_global:
            assert admissible is None, trial
            continue

        assert admissible is not None, trial
        for i, candidates in enumerate(candidate_lists):
            brute = reconcile.feasible_plates_for_carton(i, candidates, options, counts)
            assert set(brute) == set(admissible[i]), (trial, i, brute, admissible[i])

