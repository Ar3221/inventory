"""Live camera ingestion module (OpenCV RTSP, webcam, and video-file streams)."""

from .manager import CameraManager, CameraStreamWorker, parse_video_source

__all__ = ["CameraManager", "CameraStreamWorker", "parse_video_source"]
