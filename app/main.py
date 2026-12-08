"""陶艺坊试釉排窑 FastAPI 应用。

启动：
    本地：uvicorn app.main:app --reload --port 8000
    容器：docker compose up --build
接口文档：http://localhost:8000/docs
"""

from __future__ import annotations

from contextlib import asynccontextmanager, closing
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import db, service
from .schemas import (
    InventoryRequest,
    NextScheduleRequest,
    ReportRequest,
    ScheduleRequest,
)

API_TAGS = [
    {"name": "排窑", "description": "输入釉色余片与对照釉对，求最少窑次与各区名单"},
    {"name": "出窑实报", "description": "登记新片/复烧片混填的出窑实况；复烧接续旧片号；同窑号幂等"},
    {"name": "记录与状态", "description": "查询 SQLite 中保存的台账、计划、实报与汇总"},
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="陶艺坊 · 试釉排窑 API",
    description=(
        "少开几窑、凑齐要比较的釉色。\n\n"
        "**规则**：每窑分 A/B 两区，每区最多 3 片；同一种釉每窑最多 1 片；"
        "只有同窑、同区、两片都完好**且烧成次数相同**的釉对才算完成对照。\n\n"
        "**主流程**：\n"
        "1. `POST /api/schedule` 提交最多 6 种釉的余片数与釉对，得到最少窑次和各区名单；\n"
        "2. 出窑后 `POST /api/reports` 按窑号登记实况：可混填新片与复烧片。"
        "每片报 `piece_no`（可省略自动编号）、`fire_count`（新片省略即 1）与"
        "`prev_piece_no`（复烧填最近一次出窑片号，当时须完好、釉号沿用）。"
        "新片（含破片）扣 1 片余量，复烧片只记实况；旧片号只准接续一次，"
        "同批重复或被另一窑先用则整窑退回；同窑号只入账一次；\n"
        "3. `POST /api/schedule/next` 以历次实报累计的完成对照与余量再排；"
        "余料排不齐时返回 `pairs_missing`。\n\n"
        "所有记录保存在 SQLite（容器内 /data/kiln.db，Docker 卷持久化）。"
    ),
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_tags=API_TAGS,
    lifespan=lifespan,
)


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.get("/health", tags=["记录与状态"], summary="健康检查")
def health() -> dict[str, Any]:
    return {"status": "ok", "service": "glaze-kiln-scheduler", "db": db.db_path()}


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index() -> str:
    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>陶艺坊 · 试釉排窑</title>
<style>
  body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;max-width:860px;margin:40px auto;padding:0 20px;color:#2b2118;line-height:1.7}
  h1{font-size:28px;margin-bottom:4px} .sub{color:#8a6d4f;margin-top:0}
  code{background:#f4ede3;padding:2px 6px;border-radius:4px;font-size:14px}
  .card{border:1px solid #e3d5c0;border-radius:10px;padding:16px 20px;margin:16px 0;background:#fffaf3}
  a.btn{display:inline-block;background:#9c6b3f;color:#fff;padding:8px 18px;border-radius:6px;text-decoration:none;margin-right:10px}
  a.ghost{display:inline-block;border:1px solid #9c6b3f;color:#9c6b3f;padding:7px 18px;border-radius:6px;text-decoration:none;margin-right:10px}
  ol{padding-left:22px} li{margin:6px 0}
  pre{background:#2b2118;color:#f3e9dc;padding:14px;border-radius:8px;overflow-x:auto;font-size:13px}
  .muted{color:#8a6d4f;font-size:13px}
</style>
</head>
<body>
<h1>🏺 陶艺坊 · 试釉排窑接口</h1>
<p class="sub">少开几窑，凑齐要比较的釉色 —— FastAPI + SQLite + Docker Compose</p>
<p>
  <a class="btn" href="/docs">打开 /docs 交互式演示</a>
  <a class="ghost" href="/redoc">ReDoc 文档</a>
  <a class="ghost" href="/api/state">查看当前状态</a>
  <a class="ghost" href="/health">健康检查</a>
</p>
<div class="card">
<strong>三步闭环</strong>
<ol>
  <li><code>POST /api/schedule</code>：输入最多 6 种釉的余片数与对照釉对，返回最少窑次、每窑 A/B 两区放片名单与尚缺对照。</li>
  <li><code>POST /api/reports</code>：出窑后按窑号登记实况，可混填新片与复烧片；每片报 <code>piece_no</code>、<code>fire_count</code> 与复烧的 <code>prev_piece_no</code>。新片破片也扣余量，复烧片只记实况；旧片号只准接续一次；同一窑号重复提交幂等。</li>
  <li><code>POST /api/schedule/next</code>：以历次实报累计的完成对照与扣减后余量排剩余窑；排不齐的釉对列入 <code>pairs_missing</code>。</li>
</ol>
<p class="muted">规则：每窑两区、每区 ≤ 3 片、同釉每窑 ≤ 1 片；同窑同区、两片都完好且烧成次数相同才完成对照；旧实报按首次烧成（1 次）计。所有实况与计划均持久化到 SQLite。</p>
</div>
<div class="card">
<strong>快速体验（/docs 中可直接 Try it out）</strong>
<pre>curl -s localhost:8000/api/schedule -H 'Content-Type: application/json' -d '{
  "glazes":[{"code":"G1","name":"月白","remaining":2},
            {"code":"G2","name":"兔毫","remaining":2},
            {"code":"G3","name":"青瓷","remaining":2}],
  "pairs":[["G1","G2"],["G1","G3"],["G2","G3"]]
}'</pre>
<p class="muted">三角形的三对对照（G1-G2、G1-G3、G2-G3）可由同一个区放 G1/G2/G3 三片，一窑一次凑齐。</p>
</div>
<div class="card">
<strong>复烧登记示例（新片与复烧片混填）</strong>
<pre>curl -s localhost:8000/api/reports -H 'Content-Type: application/json' -d '{
  "kiln_no": "K2",
  "pieces": [
    {"piece_no":"P-3","glaze_code":"G1","zone":"A","intact":true,
     "fire_count":2,"prev_piece_no":"P-1"},
    {"piece_no":"Q-2","glaze_code":"G2","zone":"A","intact":true}
  ]
}'</pre>
<p class="muted">P-3 复烧 P-1（同一片最近一次出窑的片号，当时须完好、釉号沿用），只记实况不扣余量；Q-2 是新片，即使破片也扣 1 片。旧片号 P-1 只能被接续这一次。</p>
</div>
</body>
</html>"""


# ---------------------------------------------------------------------------
# 排窑
# ---------------------------------------------------------------------------


@app.post(
    "/api/schedule",
    tags=["排窑"],
    summary="按余片数与釉对求最少窑次及各区名单",
    response_description="完整排窑方案；余料不足时 status=partial 并列出 pairs_missing",
)
def create_schedule(req: ScheduleRequest) -> dict[str, Any]:
    return service.schedule_explicit(req)


@app.post(
    "/api/schedule/next",
    tags=["排窑"],
    summary="以出窑实报为准，排剩余对照",
)
def create_next_schedule(req: NextScheduleRequest) -> dict[str, Any]:
    return service.schedule_next(req)


# ---------------------------------------------------------------------------
# 库存
# ---------------------------------------------------------------------------


@app.post(
    "/api/glazes",
    tags=["记录与状态"],
    summary="登记/覆盖釉色余片台账（最多 6 种）",
)
def upsert_glazes(req: InventoryRequest) -> dict[str, Any]:
    return service.register_inventory(req)


@app.get("/api/glazes", tags=["记录与状态"], summary="查询釉色余量台账")
def get_glazes() -> dict[str, Any]:
    with closing(db.connect()) as conn:
        return {"glazes": db.list_glazes(conn)}


# ---------------------------------------------------------------------------
# 出窑实报
# ---------------------------------------------------------------------------


@app.post(
    "/api/reports",
    tags=["出窑实报"],
    summary="登记某窑出窑实况（新片/复烧混填；复烧接续旧片号；同窑号幂等）",
)
async def create_report(request: Request, payload: ReportRequest) -> dict[str, Any]:
    # FastAPI 已读取并校验过请求体；Starlette 会缓存 body，这里取回原文照存。
    raw = (await request.body()).decode("utf-8")
    return service.book_report(raw, payload)


@app.get(
    "/api/reports",
    tags=["出窑实报"],
    summary="列出全部窑次实报（含片子明细）",
)
def list_reports() -> dict[str, Any]:
    with closing(db.connect()) as conn:
        return {"reports": db.list_reports(conn)}


@app.get(
    "/api/reports/{kiln_no}",
    tags=["出窑实报"],
    summary="按窑号查询一次实报与入账结果（逐片含片号/烧成次数/上次片号）",
)
def get_report(kiln_no: str) -> dict[str, Any]:
    view = service.get_report(kiln_no)
    if view is None:
        raise HTTPException(status_code=404, detail=f"未找到窑号 {kiln_no} 的实报记录")
    return view


# ---------------------------------------------------------------------------
# 计划 / 状态 / 演示重置
# ---------------------------------------------------------------------------


@app.get("/api/plans", tags=["记录与状态"], summary="列出已保存的排窑计划")
def list_plans() -> dict[str, Any]:
    return {"plans": service.list_plans()}


@app.get("/api/plans/{plan_id}", tags=["记录与状态"], summary="查询某个排窑计划明细")
def get_plan(plan_id: int) -> dict[str, Any]:
    plan = service.get_plan(plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail=f"未找到计划 {plan_id}")
    return plan


@app.get("/api/state", tags=["记录与状态"], summary="工作室总状态：余量/实报/已完成对照/计划")
def get_state() -> dict[str, Any]:
    return service.state_overview()


@app.post(
    "/api/reset",
    tags=["记录与状态"],
    summary="清空全部记录（演示/自测用，Docker 演示前可调用）",
)
def reset_state() -> dict[str, Any]:
    return service.reset_all()


# 让 `python -m app.main` 也能直接启动。
if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=False)
