from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .dashboard import MAIN_GATE_DASHBOARD_HTML
from .service import DEFAULT_CONFIG_PATH, MainGateService
from .store import MainGateStore


class GateStreamStartRequest(BaseModel):
    source: str | None = Field(
        default=None,
        description="Optional RTSP URL, webcam index, or video path. Omit to use .env key.",
    )


def create_main_gate_router(
    db_path: str | Path = "data/main_gate.db",
    weights_path: str | Path = "models/vehicle_gate/best.pt",
    config_path: str | Path | None = DEFAULT_CONFIG_PATH,
) -> tuple[APIRouter, MainGateService]:
    store = MainGateStore(db_path)
    service = MainGateService(store, weights_path=weights_path, config_path=config_path)
    router = APIRouter()

    @router.get("/main-gate", response_class=HTMLResponse)
    def main_gate_dashboard() -> str:
        return MAIN_GATE_DASHBOARD_HTML

    @router.get("/api/v1/gate/status")
    def gate_status(date: str | None = None) -> dict[str, Any]:
        return service.status_payload(target_date=date)

    @router.get("/api/v1/gate/analytics")
    def gate_analytics(date: str | None = None) -> dict[str, Any]:
        return store.get_analytics(target_date=date)

    @router.get("/api/v1/gate/events")
    def gate_events(
        date: str | None = None,
        vehicle_class: str | None = None,
        verification_status: str | None = None,
        limit: int = Query(300, ge=1, le=2000),
    ) -> dict[str, Any]:
        items = store.list_events(
            event_date=date,
            vehicle_class=vehicle_class,
            verification_status=verification_status,
            limit=limit,
        )
        return {"items": items, "total": len(items)}

    @router.post("/api/v1/gate/cameras/{camera_id}/start")
    def start_gate_camera(camera_id: str, req: GateStreamStartRequest | None = None) -> dict[str, Any]:
        try:
            return service.start_camera(camera_id, source=req.source if req else None)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/v1/gate/cameras/{camera_id}/stop")
    def stop_gate_camera(camera_id: str) -> dict[str, Any]:
        try:
            stopped = service.stop_camera(camera_id)
            return {"camera_id": camera_id, "stopped": stopped}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/api/v1/gate/cameras/{camera_id}/snapshot")
    def gate_camera_snapshot(camera_id: str) -> Response:
        try:
            return Response(content=service.get_snapshot_jpeg(camera_id), media_type="image/jpeg")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/api/v1/gate/cameras/{camera_id}/stream")
    def gate_camera_stream(camera_id: str) -> StreamingResponse:
        try:
            return StreamingResponse(
                service.mjpeg_generator(camera_id),
                media_type="multipart/x-mixed-replace; boundary=frame",
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/api/v1/gate/export.csv")
    def export_gate_csv(date: str | None = None) -> PlainTextResponse:
        csv_text = store.export_events_csv(event_date=date)
        filename = f"main_gate_vehicles_{date or 'all'}.csv"
        return PlainTextResponse(
            content=csv_text,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.get("/api/v1/gate/export.xlsx")
    def export_gate_xlsx(date: str | None = None) -> Response:
        data = store.export_events_xlsx_bytes(event_date=date)
        filename = f"main_gate_vehicles_{date or 'all'}.xlsx"
        return Response(
            content=data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    return router, service
