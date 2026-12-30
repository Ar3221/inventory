"""10-minute live acceptance test for the Main Gate module (API + dashboards).

Polls the running service, records telemetry, saves annotated snapshots for
manual review and writes a summary report.  Cameras are started at the
beginning (if not already capturing) and stopped at the end.

Usage:  python test_main_gate_live.py --duration 600 --interval 5 --snapshot-interval 20
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

load_dotenv(Path(".env"))

API = "http://127.0.0.1:8000"
OUT_ROOT = Path("data/main_gate_live_test")


def get_json(path: str) -> dict[str, Any] | None:
    try:
        r = requests.get(API + path, timeout=10)
        if r.ok:
            return r.json()
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] GET {path} failed: {exc}", flush=True)
    return None


def post_json(path: str, payload: dict[str, Any] | None = None) -> dict[str, Any] | None:
    try:
        r = requests.post(API + path, json=payload or {}, timeout=15)
        if r.ok:
            return r.json()
        print(f"[WARN] POST {path} -> {r.status_code}: {r.text[:200]}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] POST {path} failed: {exc}", flush=True)
    return None


def snapshot(camera_id: str, out_dir: Path, stamp: str) -> int:
    try:
        r = requests.get(f"{API}/api/v1/gate/cameras/{camera_id}/snapshot", timeout=10)
        if r.ok and r.content[:2] == b"\xff\xd8":
            (out_dir / f"{camera_id}_{stamp}.jpg").write_bytes(r.content)
            return len(r.content)
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] snapshot {camera_id} failed: {exc}", flush=True)
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=float, default=600.0)
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--snapshot-interval", type=float, default=20.0)
    ap.add_argument("--cameras", nargs="+", default=["cam_49", "cam_51"])
    args = ap.parse_args()

    stamp_dir = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = OUT_ROOT / f"test_{stamp_dir}"
    snap_dir = run_dir / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)

    # Start cameras (idempotent: service restarts its workers on start).
    for cam in args.cameras:
        print(f"[START] {cam}: {post_json(f'/api/v1/gate/cameras/{cam}/start')}", flush=True)

    telemetry_path = run_dir / "telemetry.jsonl"
    t0 = time.monotonic()
    next_snap = 0.0
    next_log = 0.0
    samples = 0
    worst_fps: dict[str, float] = {c: 99.0 for c in args.cameras}
    offline_polls: dict[str, int] = {c: 0 for c in args.cameras}
    total_snaps = 0

    print(f"[TEST] running for {args.duration:.0f}s -> {run_dir}", flush=True)
    while time.monotonic() - t0 < args.duration:
        now = time.monotonic()
        elapsed = now - t0
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        st = get_json("/api/v1/gate/status")
        if st is not None:
            rec: dict[str, Any] = {"elapsed_s": round(elapsed, 1), "ts": stamp, "status": st}
            with telemetry_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
            samples += 1
            for cam in st.get("cameras", []):
                cid = cam["camera_id"]
                if not cam.get("capturing"):
                    offline_polls[cid] = offline_polls.get(cid, 0) + 1
                elif cam.get("fps", 0.0) > 0:
                    worst_fps[cid] = min(worst_fps.get(cid, 99.0), float(cam["fps"]))

        if now >= next_snap:
            next_snap = now + args.snapshot_interval
            for cam in args.cameras:
                total_snaps += 1 if snapshot(cam, snap_dir, stamp) else 0

        if now >= next_log:
            next_log = now + 60.0
            ds = st["daily_summary"] if st else {}
            cams_txt = " | ".join(
                f"{c['camera_id']} live={c['capturing']} fps={c['fps']} read={c['frames_read']} "
                f"counted={c['frames_captured']} corrupt={c['corrupt_frames']} tracks={c['active_tracks']} "
                f"err={c['last_error']}"
                for c in (st.get("cameras", []) if st else [])
            )
            print(
                f"[{elapsed / 60:5.1f}m] events={ds.get('total', '?')} (cars={ds.get('cars', '?')} "
                f"trucks={ds.get('trucks', '?')} in={ds.get('in_count', '?')} out={ds.get('out_count', '?')} "
                f"both={ds.get('verified_both_count', '?')}) || {cams_txt}",
                flush=True,
            )

        time.sleep(max(0.2, min(args.interval, args.duration - (time.monotonic() - t0))))

    # Final report.
    st = get_json("/api/v1/gate/status") or {}
    events = get_json("/api/v1/gate/events?limit=2000") or {"items": []}
    final_ds = st.get("daily_summary", {})
    cams = st.get("cameras", [])
    report: dict[str, Any] = {
        "started_at": stamp_dir,
        "duration_min": args.duration / 60.0,
        "polls": samples,
        "snapshots_saved": total_snaps,
        "daily_summary": final_ds,
        "events": events.get("items", []),
        "cameras_final": cams,
        "worst_fps": worst_fps,
        "offline_polls": offline_polls,
        "model": st.get("model", {}),
    }
    # Aggregate frame statistics from telemetry (last sample has cumulative counters).
    try:
        lines = telemetry_path.read_text(encoding="utf-8").splitlines()
        if lines:
            last = json.loads(lines[-1])["status"]
            report["frames"] = {
                c["camera_id"]: {
                    "frames_read": c["frames_read"],
                    "frames_captured": c["frames_captured"],
                    "corrupt_frames": c["corrupt_frames"],
                    "corrupt_ratio": round(c["corrupt_frames"] / max(1, c["frames_read"]), 3),
                    "processed_ratio": round(c["frames_captured"] / max(1, c["frames_read"]), 3),
                }
                for c in last.get("cameras", [])
            }
    except Exception as exc:  # noqa: BLE001
        report["telemetry_error"] = str(exc)

    (run_dir / "summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    for cam in args.cameras:
        print(f"[STOP] {cam}: {post_json(f'/api/v1/gate/cameras/{cam}/stop')}", flush=True)

    print("=== LIVE TEST COMPLETE ===", flush=True)
    print(json.dumps({k: report[k] for k in ("daily_summary", "frames", "worst_fps", "offline_polls", "snapshots_saved")}, indent=2), flush=True)
    print("events:", [(e["first_seen_iso"], e["vehicle_class"], e["direction"], e["verification_status"], round(e["confidence"], 2)) for e in report["events"]], flush=True)


if __name__ == "__main__":
    main()
