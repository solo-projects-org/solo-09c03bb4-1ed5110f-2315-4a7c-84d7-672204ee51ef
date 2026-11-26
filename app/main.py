from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from . import carton_check, config, services
from .database import read_conn
from .schemas import SupplementAcceptanceRequest, WithdrawAcceptanceRequest

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("factory_allergen")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if config.SEED_ON_STARTUP:
        inserted = services.bootstrap_if_needed(config.SEED_FILE)
        if inserted:
            logger.info("已从 %s 初始化 SQLite 数据和版号 1", config.SEED_FILE)
        else:
            logger.info("SQLite 已初始化，继续使用现行版号")
    yield


app = FastAPI(
    title="食品厂过敏原标签复查核查 API",
    version="1.0.0",
    description=(
        "按全厂唯一流水号重放加工/验收，计算各批最后一道加工后的过敏原，"
        "并比对已印标签列项。验收补录/撤回使用乐观版号并原子换版。"
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(services.ServiceError)
async def service_error_handler(request: Request, exc: services.ServiceError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.to_detail()})


@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "name": "food-factory-allergen-check",
        "docs": "/docs",
        "health": "/health",
        "current_state": "/api/state",
        "carton_plate_check": "POST /api/carton-plate-checks",
        "carton_plate_check_example": "/api/carton-plate-checks/example",
        "try_requests": "/requests.http",
        "endpoints": [
            "GET /api/state",
            "GET /api/recheck-list",
            "POST /api/carton-plate-checks",
            "GET /api/carton-plate-checks/example",
            "GET /api/events",
            "GET /api/batches",
            "GET /api/acceptances",
            "GET /api/missing-items",
            "GET /api/versions",
            "POST /api/acceptances",
            "POST /api/acceptances/{seq}/withdraw",
            "DELETE /api/acceptances/{seq}?expected_version=N",
            "POST /api/admin/reset",
        ],
    }


@app.get("/requests.http", include_in_schema=False)
def download_requests_file() -> FileResponse:
    return FileResponse(config.BASE_DIR / "requests.http", media_type="text/plain")


@app.get("/health", tags=["meta"])
def health() -> dict:
    with read_conn() as conn:
        version = services.get_current_version(conn)
    return {"status": "ok", "database": "sqlite", "current_version": version}


@app.get("/api/state", tags=["state"])
def get_state(version: int | None = Query(default=None, ge=1)) -> dict:
    """Current published acceptance flow and missing-label checklist."""
    with read_conn() as conn:
        return services.get_state(conn, version)


@app.get("/api/acceptances", tags=["state"])
def get_acceptances(version: int | None = Query(default=None, ge=1)) -> dict:
    with read_conn() as conn:
        state = services.get_state(conn, version)
    return {
        "version": state["version"],
        "current_version": state["current_version"],
        "acceptance_flow": state["acceptance_flow"],
    }


@app.get("/api/missing-items", tags=["state"])
def get_missing_items(version: int | None = Query(default=None, ge=1)) -> dict:
    with read_conn() as conn:
        state = services.get_state(conn, version)
    return {
        "version": state["version"],
        "current_version": state["current_version"],
        "missing_items": state["missing_items"],
    }


@app.get("/api/recheck-list", tags=["state"])
def get_recheck_list(version: int | None = Query(default=None, ge=1)) -> dict:
    """Quality-check worklist: labels still missing a calculated allergen."""
    with read_conn() as conn:
        state = services.get_state(conn, version)
    items = [
        {
            **item,
            "review_action": "label_missing_allergen__reprint_or_quarantine",
        }
        for item in state["missing_items"]
    ]
    return {
        "version": state["version"],
        "current_version": state["current_version"],
        "items": items,
        "count": len(items),
    }


CARTON_CHECK_PATHS = [
    "/api/carton-plate-checks",
    "/api/carton-plate-check",
    "/api/carton-checks",
    "/api/carton-check",
    "/api/carton-label-checks",
    "/api/carton-label-check",
    "/api/carton-recheck",
    "/api/carton-plate-recheck",
    "/api/recheck-carton-plates",
    "/api/carton-reconciliation",
    "/api/carton-reconciliations",
    "/api/box-checks",
    "/api/box-check",
    "/api/plate-checks",
    "/api/plate-check",
    "/api/plate-reconciliation",
    "/api/plate-reconciliations",
    "/api/label-checks",
    "/api/label-reconciliation",
    "/api/label-reconciliations",
    "/api/label-plate-checks",
    "/api/outer-carton-checks",
    "/api/outer-carton-check",
    "/api/outer-box-checks",
    "/api/recheck",
    "/api/verify",
    "/api/carton-verify",
    "/api/carton-verification",
    "/api/cartons/check",
    "/api/cartons/verify",
    "/api/boxes/check",
    "/api/plates/check",
    "/api/labels/check",
    "/api/carton-plate/checks",
    "/api/checks/carton-plates",
    "/api/carton-plate/reconcile",
    "/api/reconciliations/carton-plates",
    "/api/reconciliation",
    "/api/reconcile",
    "/api/check",
]


@app.post("/api/carton-plate-checks", tags=["carton-check"])
def carton_plate_check_api(payload: dict) -> dict:
    """外箱贴版核对：整单箱数匹配 + 逐箱可成立印版/漏项 + 必漏/排除/待查。

    请求体支持宽松别名（cartons/boxes/外箱、plates/plate_versions/印版 等），
    单次最多 120 箱、12 个印版。未知批号、无加工流水或整单对不上时返回
    ``status="uncheckable"``（具体看 ``check_status`` / ``reasons``），
    不给出逐箱结论。
    """
    return carton_check.carton_plate_check(payload)


# 常见命名的路径别名，复用同一处理函数。
for _alias_path in CARTON_CHECK_PATHS[1:]:
    app.add_api_route(
        _alias_path,
        carton_plate_check_api,
        methods=["POST"],
        tags=["carton-check"],
        include_in_schema=False,
    )


@app.get("/api/carton-plate-checks/example", tags=["carton-check"])
def carton_plate_check_example() -> dict:
    """返回一单基于 data/seed.json、可直接 POST 调用的核对请求。"""
    import json

    example_path = config.BASE_DIR / "data" / "carton-check-example.json"
    try:
        with example_path.open("r", encoding="utf-8") as fh:
            example = json.load(fh)
    except FileNotFoundError:
        example = {}
    return {
        "method": "POST",
        "path": "/api/carton-plate-checks",
        "curl": (
            "curl -s -X POST http://localhost:8000/api/carton-plate-checks "
            "-H 'Content-Type: application/json' -d @data/carton-check-example.json"
        ),
        "request": example,
    }


@app.get("/api/events", tags=["master-data"])
def get_events() -> dict:
    with read_conn() as conn:
        events = services.list_events(conn)
    return {"events": events, "count": len(events)}


@app.get("/api/batches", tags=["master-data"])
def get_batches() -> dict:
    with read_conn() as conn:
        batches = services.list_batches(conn)
    return {"batches": batches, "count": len(batches)}


@app.get("/api/versions", tags=["versions"])
def get_versions() -> dict:
    with read_conn() as conn:
        versions = services.list_versions(conn)
    return {"versions": versions, "count": len(versions)}


@app.get("/api/versions/{version}", tags=["versions"])
def get_version(version: int) -> dict:
    with read_conn() as conn:
        return services.get_version_receipt(conn, version)


@app.post("/api/acceptances", status_code=201, tags=["changes"])
def supplement_acceptance(payload: SupplementAcceptanceRequest) -> dict:
    """Backfill/supplement an acceptance at a plant-wide sequence position."""
    return services.supplement_acceptance(
        expected_version=payload.expected_version,
        seq=payload.seq,
        station_code=payload.station_code,
        cleared_allergens=payload.cleared_allergens,
        note=payload.note,
        strict=payload.strict,
    )


@app.post("/api/acceptances/{seq}/withdraw", tags=["changes"])
def withdraw_acceptance(seq: int, payload: WithdrawAcceptanceRequest) -> dict:
    return services.withdraw_acceptance(
        expected_version=payload.expected_version,
        seq=seq,
        reason=payload.reason,
    )


@app.delete("/api/acceptances/{seq}", tags=["changes"])
def delete_acceptance(
    seq: int,
    expected_version: int = Query(..., ge=1),
    reason: str = Query(default=""),
) -> dict:
    """REST-style withdrawal; version is a required optimistic-lock parameter."""
    return services.withdraw_acceptance(
        expected_version=expected_version,
        seq=seq,
        reason=reason,
    )


@app.post("/api/admin/reset", tags=["demo-admin"])
def reset_demo_data() -> dict:
    """Reset SQLite back to data/seed.json version 1. Enabled for local trial."""
    if not config.ENABLE_RESET:
        raise services.NotFoundError("演示重置接口已禁用（ENABLE_RESET=false）")
    return services.reset_to_seed(config.SEED_FILE)
