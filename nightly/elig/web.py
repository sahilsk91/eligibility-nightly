"""Private web surface: the office's morning page + the exception queue UI.

Auth is a per-office bearer token in the path (`/o/<office>/<token>/...`).
Everything is read-mostly: the only write is a queue resolution, which is
attributed and appended (never overwrites history).
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Iterator, Optional

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .config import ConfigError, Office, Settings, load_offices
from .db import Storage
from .models import Status
from .queue import ACTION_LABEL, ACTIONS, apply_resolution, open_items, queue_items, summary_line

log = logging.getLogger(__name__)

SETTINGS = Settings.from_env()
TEMPLATE_DIR = Path(__file__).parent / "templates"

app = FastAPI(title="eligibility-nightly", docs_url=None, redoc_url=None)
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))


def get_db() -> Iterator[Storage]:
    storage = Storage(SETTINGS.db_path)
    try:
        yield storage
    finally:
        storage.close()


def _office(office_id: str, token: str) -> Office:
    try:
        offices = load_offices(SETTINGS.config_dir)
    except ConfigError as exc:
        raise HTTPException(500, str(exc))
    office = offices.get(office_id)
    if office is None or office.report_token != token:
        # same error for "no such office" and "wrong token": no enumeration
        raise HTTPException(404, "not found")
    return office


def _latest_run_id(storage: Storage, office: Office) -> Optional[str]:
    row = storage.latest_run(office.id)
    return row["id"] if row else None


@app.get("/healthz")
def healthz() -> JSONResponse:
    return JSONResponse({"ok": True, "service": "eligibility-nightly"})


@app.get("/")
def index() -> JSONResponse:
    return JSONResponse({"service": "eligibility-nightly",
                         "hint": "per-office pages live at /o/<office>/<token>/"})


@app.get("/o/{office_id}/{token}/", response_class=HTMLResponse)
def office_home(office_id: str, token: str) -> HTMLResponse:
    office = _office(office_id, token)
    sheet = Path(SETTINGS.out_dir) / office.id / "latest" / "sheet.html"
    if not sheet.exists():
        return HTMLResponse(
            f"<html><body style='font-family:sans-serif;padding:40px'>"
            f"<h2>{office.name}</h2><p>No sheet has been generated yet.</p>"
            f"<p><a href='/o/{office.id}/{token}/queue'>Exception queue</a></p>"
            f"</body></html>", status_code=200)
    html = sheet.read_text(encoding="utf-8")
    # the stored sheet bypasses Jinja: tokens in links are already baked in
    return HTMLResponse(html)


@app.get("/o/{office_id}/{token}/latest/{filename}")
def latest_file(office_id: str, token: str, filename: str):
    office = _office(office_id, token)
    allowed = {"sheet.html": "text/html", "sheet.pdf": "application/pdf",
               "digest.txt": "text/plain; charset=utf-8"}
    if filename not in allowed:
        raise HTTPException(404, "not found")
    path = Path(SETTINGS.out_dir) / office.id / "latest" / filename
    if not path.exists():
        raise HTTPException(404, "not generated yet")
    return FileResponse(path, media_type=allowed[filename], filename=filename)


@app.get("/o/{office_id}/{token}/queue", response_class=HTMLResponse)
def queue_page(request: Request, office_id: str, token: str,
               run_id: str = "", show_resolved: int = 0,
               storage: Storage = Depends(get_db)):
    office = _office(office_id, token)
    rid = run_id or _latest_run_id(storage, office)
    items = queue_items(storage, rid, include_resolved=bool(show_resolved)) if rid else []
    return templates.TemplateResponse(
        request, "queue.html.j2",
        {"office": office, "token": token, "run_id": rid, "items": items,
         "actions": ACTIONS, "action_label": ACTION_LABEL,
         "show_resolved": bool(show_resolved),
         "statuses": [s.value for s in Status]})


@app.get("/o/{office_id}/{token}/queue.json")
def queue_json(office_id: str, token: str, run_id: str = "",
               storage: Storage = Depends(get_db)) -> JSONResponse:
    office = _office(office_id, token)
    rid = run_id or _latest_run_id(storage, office)
    if not rid:
        return JSONResponse({"run_id": None, "items": []})
    items = [i.as_dict() for i in queue_items(storage, rid)]
    return JSONResponse({"run_id": rid, "items": items,
                         "open": len(open_items(storage, rid))})


@app.post("/o/{office_id}/{token}/resolve")
def resolve(office_id: str, token: str, patient_id: int = Form(...),
            action: str = Form(...), note: str = Form(""),
            resolved_by: str = Form(""), status_override: str = Form(""),
            run_id: str = Form(""), storage: Storage = Depends(get_db)):
    office = _office(office_id, token)
    rid = run_id or _latest_run_id(storage, office)
    if not rid:
        raise HTTPException(400, "no run to resolve")
    if action not in ACTIONS:
        raise HTTPException(400, f"unknown action {action}")
    apply_resolution(storage, rid, patient_id, office.id, action, note,
                     resolved_by=resolved_by or "office staff",
                     status_override=status_override)
    log.info("resolution: office=%s run=%s patient=%s action=%s by=%s",
             office.id, rid, patient_id, action, resolved_by)
    return RedirectResponse(url=f"/o/{office.id}/{token}/queue?run_id={rid}", status_code=303)


@app.post("/o/{office_id}/{token}/unresolve")
def unresolve(office_id: str, token: str, patient_id: int = Form(...),
              run_id: str = Form(""), storage: Storage = Depends(get_db)):
    office = _office(office_id, token)
    rid = run_id or _latest_run_id(storage, office)
    if rid:
        storage.clear_resolution(rid, patient_id)
    return RedirectResponse(url=f"/o/{office.id}/{token}/queue?run_id={rid}", status_code=303)


@app.get("/o/{office_id}/{token}/artifact")
def artifact(office_id: str, token: str, path: str):
    """Serve a failure screenshot, but only from this office's artifact folder."""
    office = _office(office_id, token)
    root = Path(SETTINGS.artifacts_dir).resolve()
    target = Path(path).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise HTTPException(404, "not found")
    if office.id not in target.parts:
        raise HTTPException(404, "not found")
    if not target.exists():
        raise HTTPException(404, "screenshot expired or deleted")
    return FileResponse(target)


@app.get("/o/{office_id}/{token}/runs.json")
def runs_json(office_id: str, token: str, storage: Storage = Depends(get_db)) -> JSONResponse:
    office = _office(office_id, token)
    rows = storage.conn.execute(
        "SELECT * FROM runs WHERE office_id=? ORDER BY started_at DESC LIMIT 30",
        (office.id,)).fetchall()
    return JSONResponse([dict(r) for r in rows])


@app.get("/o/{office_id}/{token}/summary.json")
def summary_json(office_id: str, token: str, storage: Storage = Depends(get_db)) -> JSONResponse:
    office = _office(office_id, token)
    rid = _latest_run_id(storage, office)
    if not rid:
        return JSONResponse({"run_id": None})
    counts = dict(storage.status_counts(rid))
    return JSONResponse({"run_id": rid, "counts": counts,
                         "line": summary_line(office.name, counts),
                         "open_items": len(open_items(storage, rid))})
