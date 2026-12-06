"""FastAPI 入口：作坊柜台单批分油接口。

启动：uvicorn app.main:app --host 0.0.0.0 --port 8000
文档：http://localhost:8000/docs （可直接 Try it out 演示领油、封账全流程）
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import schemas, service
from .database import init_db


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()  # 幂等建表：重启后直接复用旧账册
    yield


app = FastAPI(
    title="作坊柜台单批分油接口",
    version="1.0.0",
    description=(
        "几户合批榨油的柜台分账服务。开批登记各户净籽重，桶油逐桶入账（整数克），"
        "按净籽比例向下取整分配；柜员按户开领单预留，回报实领后少领退回；"
        "实领可报 0 克（农户临时未取油），领单办结、本单预留全额退回；"
        "封账时按取整余数（余数降序、户号升序）每户补一克。SQLite 持久化，重启续办。"
    ),
    lifespan=lifespan,
)


@app.exception_handler(service.NotFound)
async def _not_found(_: Request, exc: service.NotFound) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(service.Conflict)
async def _conflict(_: Request, exc: service.Conflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(service.Unprocessable)
async def _unprocessable(_: Request, exc: service.Unprocessable) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.get("/", include_in_schema=False)
def root() -> HTMLResponse:
    return HTMLResponse(
        """
        <html><body style="font-family:sans-serif;padding:2rem">
        <h1>作坊柜台单批分油服务</h1>
        <p>在线接口文档与演示：<a href="/docs">/docs</a>（Swagger UI，可直接 Try it out）</p>
        <p>机器可读 schema：<a href="/openapi.json">/openapi.json</a></p>
        </body></html>
        """
    )


@app.post(
    "/api/batch",
    response_model=schemas.OpenBatchResponse,
    status_code=201,
    summary="开批：登记各户净籽重（固定）",
)
def open_batch(req: schemas.OpenBatchRequest) -> schemas.OpenBatchResponse:
    return service.open_batch(req)


@app.get(
    "/api/status",
    response_model=schemas.BatchStatus,
    summary="查账：批次状态、各户份额/可领量、领单清单",
)
def status() -> schemas.BatchStatus:
    from .database import read_conn

    with read_conn() as conn:
        return service.build_status(conn)


@app.post(
    "/api/oil/barrels",
    response_model=schemas.BarrelResponse,
    status_code=201,
    summary="桶油入账：每桶只入账一次，封账后停记",
)
def book_barrel(req: schemas.BarrelRequest) -> schemas.BarrelResponse:
    return service.book_barrel(req)


@app.post(
    "/api/slips",
    response_model=schemas.CreateSlipResponse,
    status_code=201,
    summary="开领单：按户预留，超可领量拒绝（并发安全）",
)
def create_slip(req: schemas.CreateSlipRequest) -> schemas.CreateSlipResponse:
    return service.create_slip(req)


@app.post(
    "/api/slips/report",
    response_model=schemas.ReportSlipResponse,
    summary="回报实领：0 克=未取油、整单退回；少领退回；同额重报回放，改报/超预留退回",
)
def report_slip(req: schemas.ReportSlipRequest) -> schemas.ReportSlipResponse:
    return service.report_slip(req)


@app.post(
    "/api/batch/close",
    response_model=schemas.CloseBatchResponse,
    summary="封账：余数补克；有待办领单默认退回，force=true 保留预留先封",
)
def close_batch(req: schemas.CloseBatchRequest) -> schemas.CloseBatchResponse:
    return service.close_batch(req)
