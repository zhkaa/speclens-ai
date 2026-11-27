"""Веб-интерфейс SpecLens AI: FastAPI + одностраничный фронтенд без сборки."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse

from .. import __version__
from ..config import ROOT, Settings
from ..llm import REGISTRY
from ..models import Report
from ..report import EXT, FORMATS, MIME, render

STATIC = Path(__file__).parent / "static"
RUNS = ROOT / ".speclens_runs"
RUNS.mkdir(exist_ok=True)
SAMPLE = ROOT / "docs" / "requirements.md"
MAX_UPLOAD = 30 * 1024 * 1024

app = FastAPI(title="SpecLens AI", version=__version__)


class Run:
    def __init__(self, rid: str, name: str):
        self.id = rid
        self.name = name
        self.events: list[dict] = []
        self.status = "running"
        self.report: Report | None = None
        self.error: str | None = None
        self.created = datetime.now().isoformat(timespec="seconds")


RUNS_MEM: dict[str, Run] = {}


def _safe_name(name: str) -> str:
    name = Path(name or "document").name
    return re.sub(r"[^\w.\-() ]+", "_", name)[:120] or "document"


def _start(path: Path, display: str, provider: str | None, model: str | None) -> str:
    from ..pipeline import Pipeline

    rid = path.parent.name
    run = Run(rid, display)
    RUNS_MEM[rid] = run

    def emit(stage, msg, pct):
        run.events.append({"t": time.time(), "stage": stage, "msg": msg, "pct": pct})

    def work():
        try:
            settings = Settings.load(provider or None, model or None)
            rep = Pipeline(settings, on_event=emit).run(str(path))
            rep.passport.document_name = display
            run.report = rep
            (path.parent / "report.json").write_text(rep.model_dump_json(), "utf-8")
            run.status = "done"
        except Exception as e:  # noqa: BLE001
            run.error = f"{type(e).__name__}: {e}"
            run.status = "error"
            emit("error", run.error, 100)

    threading.Thread(target=work, daemon=True).start()
    return rid


def _get(rid: str) -> Run:
    if not re.fullmatch(r"[0-9a-f]{12}", rid):
        raise HTTPException(404, "Прогон не найден")
    run = RUNS_MEM.get(rid)
    if run:
        return run
    rj = RUNS / rid / "report.json"
    if rj.exists():
        run = Run(rid, "")
        run.report = Report.model_validate_json(rj.read_text("utf-8"))
        run.name = run.report.passport.document_name
        run.status = "done"
        RUNS_MEM[rid] = run
        return run
    raise HTTPException(404, "Прогон не найден")


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC / "index.html").read_text("utf-8")


@app.get("/api/config")
def config():
    s = Settings.load()
    provs = []
    for name in REGISTRY:
        ss = Settings.load(name)
        provs.append({"name": name, "model": ss.model, "ready": bool(ss.api_key) or name == "ollama"})
    return {"version": __version__, "provider": s.provider, "model": s.model, "key": bool(s.api_key),
            "providers": provs, "formats": list(FORMATS), "sample": SAMPLE.exists()}


@app.post("/api/runs")
async def create_run(file: UploadFile = File(...), provider: str = Form(""), model: str = Form("")):
    data = await file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "Файл больше 30 МБ")
    rid = uuid.uuid4().hex[:12]
    d = RUNS / rid
    d.mkdir(parents=True)
    name = _safe_name(file.filename or "document")
    p = d / name
    p.write_bytes(data)
    return {"id": _start(p, name, provider, model)}


@app.post("/api/runs/sample")
def sample_run(provider: str = Form(""), model: str = Form("")):
    if not SAMPLE.exists():
        raise HTTPException(404, "Пример не найден")
    rid = uuid.uuid4().hex[:12]
    d = RUNS / rid
    d.mkdir(parents=True)
    p = d / SAMPLE.name
    p.write_bytes(SAMPLE.read_bytes())
    return {"id": _start(p, SAMPLE.name, provider, model)}


@app.get("/api/runs")
def list_runs():
    items = []
    for d in sorted(RUNS.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True)[:30]:
        rj = d / "report.json"
        if not rj.exists():
            continue
        try:
            r = json.loads(rj.read_text("utf-8"))
            items.append({"id": d.name, "name": r["passport"]["document_name"], "date": r["passport"]["run_started"],
                          "findings": len(r.get("findings", [])), "status": r.get("status"),
                          "verdict": (r.get("verdict") or {}).get("label", "")})
        except Exception:  # noqa: BLE001
            continue
    return items


@app.get("/api/runs/{rid}/events")
async def events(rid: str):
    run = _get(rid)

    async def gen():
        i = 0
        while True:
            while i < len(run.events):
                yield f"data: {json.dumps(run.events[i], ensure_ascii=False)}\n\n"
                i += 1
            if run.status != "running":
                yield f"event: end\ndata: {json.dumps({'status': run.status, 'error': run.error}, ensure_ascii=False)}\n\n"
                return
            await asyncio.sleep(0.4)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.get("/api/runs/{rid}")
def get_run(rid: str):
    run = _get(rid)
    return {"id": rid, "status": run.status, "error": run.error,
            "report": json.loads(run.report.model_dump_json()) if run.report else None}


@app.get("/api/runs/{rid}/export")
def export_run(rid: str, format: str = "pdf"):
    run = _get(rid)
    if not run.report:
        raise HTTPException(409, "Отчёт ещё не готов")
    if format not in FORMATS and format != "zip":
        raise HTTPException(400, f"Неизвестный формат. Доступны: {', '.join(FORMATS)}, zip")
    try:
        data = render(run.report, format)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"Не удалось сформировать {format}: {e}") from e
    stem = Path(run.report.passport.document_name).stem or "report"
    fname = f"speclens-{stem}{EXT[format]}"
    from urllib.parse import quote

    return Response(content=data, media_type=MIME[format],
                    headers={"Content-Disposition": f"attachment; filename=\"report{EXT[format]}\"; filename*=UTF-8''{quote(fname)}"})


@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)
