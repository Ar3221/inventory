"""FastAPI router & WebSocket endpoint for the Drum Tilt Detection & Daily Counting System."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .dashboard import DRUM_DASHBOARD_HTML
from .models import DrumSystemConfig
from .service import DrumTiltService
from .store import DrumTiltStore


class DrumStreamStartRequest(BaseModel):
    source: str | None = Field(
        default=None,
        description="RTSP URL, webcam index ('0'), or video path. Omit to use DRUM_CAM_RTSP_URI from .env.",
    )


class DrumCalibrationUpdateRequest(BaseModel):
    roi_norm: list[float] | None = None
    pivot_norm: list[float] | None = None
    upright_reference_angle_deg: float | None = None
    tilt_threshold_deg: float | None = None
    reset_threshold_deg: float | None = None
    calibration_version: str | None = None


def create_drum_tilt_router(
    config_path: str | Path = "config/drum_tilt.yaml",
    db_path: str | Path = "data/drum_tilt.db",
) -> tuple[APIRouter, DrumTiltService]:
    cfg = DrumSystemConfig.from_yaml(config_path)
    store = DrumTiltStore(db_path)
    ws_clients: set[WebSocket] = set()
    event_loop: asyncio.AbstractEventLoop | None = None

    def _broadcast(payload: dict[str, Any]) -> None:
        nonlocal event_loop
        if not ws_clients or event_loop is None:
            return
        for ws in list(ws_clients):
            try:
                asyncio.run_coroutine_threadsafe(ws.send_json(payload), event_loop)
            except Exception:
                ws_clients.discard(ws)

    service = DrumTiltService(cfg, store, on_event_callback=_broadcast)
    router = APIRouter()

    @router.get("/drums", response_class=HTMLResponse)
    def drum_dashboard() -> str:
        return DRUM_DASHBOARD_HTML

    @router.get("/api/v1/drums/status")
    def drum_status(date: str | None = None) -> dict[str, Any]:
        return service.status_payload(target_date=date)

    @router.post("/api/v1/drums/camera/start")
    def start_drum_camera(req: DrumStreamStartRequest | None = None) -> dict[str, Any]:
        src = req.source if req is not None else None
        try:
            return service.start_stream(source=src)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/v1/drums/camera/stop")
    def stop_drum_camera() -> dict[str, Any]:
        service.stop_stream()
        return {"stopped": True}

    @router.get("/api/v1/drums/camera/snapshot")
    def drum_camera_snapshot() -> Response:
        return Response(content=service.get_snapshot_jpeg(), media_type="image/jpeg")

    @router.get("/api/v1/drums/camera/stream")
    def drum_camera_stream() -> StreamingResponse:
        return StreamingResponse(
            service.mjpeg_generator(),
            media_type="multipart/x-mixed-replace; boundary=frame",
        )

    @router.get("/api/v1/drums/daily/{date_str}")
    def get_daily_summary(date_str: str) -> dict[str, Any]:
        return store.get_daily_summary(date_str).to_dict()

    @router.get("/api/v1/drums/events")
    def list_drum_events(
        date: str | None = None,
        drum_id: str | None = None,
        limit: int = Query(200, ge=1, le=1000),
    ) -> dict[str, Any]:
        items = store.list_events(event_date=date, drum_id=drum_id, limit=limit)
        return {"items": items, "total": len(items)}

    @router.get("/api/v1/drums/analytics")
    def drum_analytics(date: str | None = None) -> dict[str, Any]:
        return store.get_analytics(target_date=date)

    @router.get("/api/v1/drums/export.csv")
    def export_drum_csv(date: str | None = None) -> PlainTextResponse:
        csv_text = store.export_events_csv(event_date=date)
        filename = f"drum_tilt_events_{date or 'all'}.csv"
        return PlainTextResponse(
            content=csv_text,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.get("/api/v1/drums/export.xlsx")
    def export_drum_xlsx(date: str | None = None) -> Response:
        xlsx_bytes = store.export_events_xlsx_bytes(event_date=date)
        filename = f"drum_emptied_report_{date or 'all'}.xlsx"
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.get("/api/v1/drums/calibration")
    def get_calibration() -> dict[str, Any]:
        items = store.list_configurations()
        return {"items": items, "total": len(items)}

    @router.put("/api/v1/drums/{drum_id}/calibration")
    def update_calibration(drum_id: str, req: DrumCalibrationUpdateRequest) -> dict[str, Any]:
        try:
            return store.update_calibration(
                drum_id,
                roi_norm=req.roi_norm,
                pivot_norm=req.pivot_norm,
                upright_reference_angle_deg=req.upright_reference_angle_deg,
                tilt_threshold_deg=req.tilt_threshold_deg,
                reset_threshold_deg=req.reset_threshold_deg,
                calibration_version=req.calibration_version,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/v1/drums/model/reload")
    def reload_drum_model() -> dict[str, Any]:
        ready, message = service.detector.reload()
        if not ready:
            raise HTTPException(
                status_code=400,
                detail={
                    "model_ready": False,
                    "weights_path": service.detector.weights_path,
                    "status_message": message,
                },
            )
        return {
            "model_ready": True,
            "weights_path": service.detector.weights_path,
            "status_message": message,
        }

    @router.get("/api/v1/drums/audit-logs")
    def drum_audit_logs(limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
        items = store.list_audit_logs(limit=limit)
        return {"items": items, "total": len(items)}

    @router.websocket("/api/v1/drums/ws")
    async def drum_ws(websocket: WebSocket) -> None:
        nonlocal event_loop
        event_loop = asyncio.get_running_loop()
        await websocket.accept()
        ws_clients.add(websocket)
        try:
            # Always send latest persisted count on connect/reconnect
            await websocket.send_json({"type": "INITIAL_STATE", "status": service.status_payload()})
            while True:
                _ = await websocket.receive_text()
        except WebSocketDisconnect:
            ws_clients.discard(websocket)

    return router, service
