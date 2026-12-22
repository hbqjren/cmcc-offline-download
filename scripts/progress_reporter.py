#!/usr/bin/env python3
"""向 Cloudflare Pages /api/progress 上报 GitHub Actions 实时进度。

仅依赖 requests（已在 workflow 中安装）。未配置 PROGRESS_TOKEN 或 GITHUB_RUN_ID 时静默禁用，
不影响下载/上传主流程。
"""

import json
import os
import sys
import threading
import time

import requests

DEFAULT_ENDPOINT = "https://cmcc-offline-download.pages.dev/api/progress"


def _num(value, default=0):
    try:
        n = float(value)
        return n if n == n and n not in (float("inf"), float("-inf")) else default
    except (TypeError, ValueError):
        return default


class ProgressReporter:
    """线程安全的进度快照上报器。"""

    def __init__(self, endpoint=None, token=None, run_id=None, phase="download", stage_text=""):
        self.endpoint = str(endpoint or os.environ.get("PROGRESS_ENDPOINT") or DEFAULT_ENDPOINT).rstrip("/")
        self.token = str(token if token is not None else os.environ.get("PROGRESS_TOKEN", "")).strip()
        self.run_id = str(run_id or os.environ.get("GITHUB_RUN_ID") or "").strip()
        self.phase = phase
        self.stage_text = stage_text
        self.message = ""
        self.downloads = []
        self.uploads = []
        self.lock = threading.Lock()
        self.session = requests.Session()
        self._last_error = None
        self._last_error_time = 0

    def enabled(self):
        return bool(self.token and self.run_id)

    def set_downloads(self, items):
        with self.lock:
            self.downloads = list(items)

    def set_uploads(self, items):
        with self.lock:
            self.uploads = list(items)

    def publish(self, phase=None, stage_text=None, message=None):
        if not self.enabled():
            return False
        with self.lock:
            if phase is not None:
                self.phase = phase
            if stage_text is not None:
                self.stage_text = stage_text
            if message is not None:
                self.message = message
            payload = {
                "run_id": self.run_id,
                "phase": self.phase,
                "stage_text": self.stage_text,
                "message": self.message,
                "downloads": self.downloads,
                "uploads": self.uploads,
                "totals": self._totals(),
            }
        try:
            resp = self.session.post(
                self.endpoint,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "X-Progress-Token": self.token,
                },
                timeout=(3, 6),
            )
            if resp.status_code != 200:
                self._warn(f"进度上报 HTTP {resp.status_code}: {resp.text[:120]}")
                return False
            return True
        except Exception as exc:
            self._warn(f"进度上报失败: {exc}")
            return False

    def _totals(self):
        down_done = sum(_num(i.get("completed")) for i in self.downloads)
        down_total = sum(_num(i.get("total")) for i in self.downloads)
        down_speed = sum(_num(i.get("speed")) for i in self.downloads if i.get("status") == "active")
        up_done = sum(_num(i.get("uploaded_bytes")) for i in self.uploads)
        up_total = sum(_num(i.get("size")) for i in self.uploads)
        up_speed = sum(_num(i.get("speed")) for i in self.uploads if i.get("status") == "uploading")
        return {
            "download_bytes": round(down_done),
            "download_total": round(down_total),
            "download_speed": round(down_speed),
            "upload_bytes": round(up_done),
            "upload_total": round(up_total),
            "upload_speed": round(up_speed),
        }

    def _warn(self, text):
        now = time.time()
        if now - self._last_error_time >= 30:
            self._last_error_time = now
            self._last_error = text
            print(f"[PROGRESS] {text}", file=sys.stderr, flush=True)

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass


def make_upload_item(name, size, total_parts, part_size=0):
    return {
        "name": name,
        "status": "pending",
        "size": int(size),
        "uploaded_bytes": 0,
        "total_parts": int(total_parts),
        "uploaded_parts": 0,
        "part_size": int(part_size),
        "speed": 0,
        "elapsed": 0,
        "eta": 0,
        "error": "",
    }
