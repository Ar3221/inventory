"""FastAPI router for Pouch Manufacturing counting (CONE 2 & CONE 3)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel

from .dashboard import POUCH_DASHBOARD_HTML
from .models import PouchSystemConfig
from .service import PouchManufacturingService
from .store import PouchStore


class PouchStartRequest(BaseModel):
    source: str | None = None


def create_pouch_router(
    config_path: str | Path = "config/pouch_manufacturing.yaml",
    db_path: str | Path = "data/pouch_manufacturing.db",
) -> tuple[APIRouter, PouchManufacturingService]:
    cfg = PouchSystemConfig.from_yaml(config_path)
    store = PouchStore(db_path)
    service = PouchManufacturingService(cfg, store)
    router = APIRouter()

    @router.get("/pouches", response_class=HTMLResponse)
    def pouch_dashboard() -> str:
        return POUCH_DASHBOARD_HTML

    @router.get("/api/v1/pouches/status")
    def pouch_status(date: str | None = None) -> dict[str, Any]:
        return service.status_payload(target_date=date)

    @router.get("/api/v1/pouches/analytics")
    def pouch_analytics(date: str | None = None) -> dict[str, Any]:
        return store.get_analytics(target_date=date)

    @router.get("/api/v1/pouches/events")
    def pouch_events(
        date: str | None = None,
        camera_id: str | None = None,
        limit: int = Query(200, ge=1, le=2000),
    ) -> dict[str, Any]:
        items = store.list_events(event_date=date, camera_id=camera_id, limit=limit)
        return {"items": items, "total": len(items)}

    @router.get("/api/v1/pouches/export.xlsx")
    def pouch_export_xlsx(date: str | None = None) -> Response:
        data = store.export_xlsx_bytes(event_date=date)
        fname = f"pouch_manufacturing_{date or 'all'}.xlsx"
        return Response(
            content=data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    @router.get("/api/v1/pouches/export.csv")
    def pouch_export_csv(date: str | None = None) -> PlainTextResponse:
        return PlainTextResponse(
            content=store.export_csv(event_date=date),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="pouch_manufacturing_{date or "all"}.csv"'},
        )

    @router.post("/api/v1/pouches/camera/{camera_id}/start")
    def start_pouch_cam(camera_id: str, req: PouchStartRequest | None = None) -> dict[str, Any]:
        try:
            return service.start_camera(camera_id, source=req.source if req else None)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/v1/pouches/camera/{camera_id}/stop")
    def stop_pouch_cam(camera_id: str) -> dict[str, Any]:
        return {"camera_id": camera_id, "stopped": service.stop_camera(camera_id)}

    @router.get("/api/v1/pouches/camera/{camera_id}/snapshot")
    def pouch_snapshot(camera_id: str) -> Response:
        return Response(content=service.get_snapshot(camera_id), media_type="image/jpeg")

    @router.get("/api/v1/pouches/camera/{camera_id}/stream")
    def pouch_stream(camera_id: str) -> StreamingResponse:
        return StreamingResponse(
            service.mjpeg_generator(camera_id),
            media_type="multipart/x-mixed-replace; boundary=frame",
        )

    return router, service
