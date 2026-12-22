#!/usr/bin/env python3
"""批量离线下载脚本（aria2c RPC 多连接分片下载）。

输出供 cmcc_upload.py 使用的 manifest.json，并通过 ProgressReporter 实时上报
aria2c 下载进度（速度、连接数、ETA、完成字节数）到 Cloudflare Pages。
"""

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.parse

import requests

from progress_reporter import ProgressReporter

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
INVALID_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
TERMINAL_STATES = {"complete", "error", "removed"}
STATUS_KEYS = [
    "gid", "status", "totalLength", "completedLength", "downloadSpeed",
    "connections", "files", "errorCode", "errorMessage",
]


def parse_urls(raw: str):
    raw = (raw or "").strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(u).strip() for u in parsed if str(u).strip()]
        except ValueError:
            pass
    return [line.strip() for line in raw.splitlines() if line.strip()]


def safe_filename(name: str, index: int) -> str:
    name = urllib.parse.unquote(name or "").strip()
    name = INVALID_CHARS.sub("_", name).strip(" .")
    if not name or name in (".", ".."):
        name = f"download_{index}"
    return name[:180]


def guess_filename(url: str, headers, index: int) -> str:
    disposition = headers.get("Content-Disposition", "") if headers else ""
    if disposition:
        match = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", disposition, re.I)
        if match:
            return safe_filename(match.group(1), index)
        match = re.search(r'filename\s*=\s*"?([^";]+)"?', disposition, re.I)
        if match:
            return safe_filename(match.group(1), index)
    path = urllib.parse.urlsplit(url).path
    base = os.path.basename(path)
    if base:
        return safe_filename(base, index)
    return f"download_{index}.bin"


def peek_headers(url: str):
    """轻量 HEAD 获取文件名；失败不阻断下载，由 aria2c 兜底。"""
    try:
        resp = requests.head(
            url,
            headers={"User-Agent": USER_AGENT},
            allow_redirects=True,
            timeout=(10, 20),
        )
        return resp.headers
    except Exception:
        return None


class Aria2Rpc:
    def __init__(self, port: int, secret: str):
        self.url = f"http://127.0.0.1:{port}/jsonrpc"
        self.secret = secret
        self.session = requests.Session()
        self._id = 0

    def call(self, method: str, *params):
        self._id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": self._id,
            "method": method,
            "params": [f"token:{self.secret}", *params],
        }
        resp = self.session.post(self.url, json=payload, timeout=(2, 5))
        resp.raise_for_status()
        data = resp.json()
        if data.get("error"):
            raise RuntimeError(f"aria2 RPC {method}: {data['error']}")
        return data.get("result")

    def close(self):
        self.session.close()


def start_aria2(out_dir: str, port: int, secret: str, split: int, max_conn: int):
    cmd = [
        "aria2c",
        "--enable-rpc=true",
        "--rpc-listen-all=false",
        f"--rpc-listen-port={port}",
        f"--rpc-secret={secret}",
        f"--dir={out_dir}",
        "--file-allocation=none",
        f"--split={split}",
        f"--max-connection-per-server={max_conn}",
        "--min-split-size=2M",
        "--max-concurrent-downloads=8",
        "--max-tries=3",
        "--retry-wait=2",
        "--continue=true",
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        "--remote-time=false",
        "--follow-torrent=false",
        "--check-certificate=true",
        "--console-log-level=warn",
        "--summary-interval=0",
        f"--user-agent={USER_AGENT}",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    rpc = Aria2Rpc(port, secret)
    deadline = time.time() + 15
    while time.time() < deadline:
        if proc.poll() is not None:
            output = (proc.stdout.read() if proc.stdout else "").strip()
            raise RuntimeError(f"aria2c 启动失败: {output[:400]}")
        try:
            rpc.call("aria2.getVersion")
            return proc, rpc
        except Exception:
            time.sleep(0.25)
    raise RuntimeError("aria2c RPC 在 15 秒内未就绪")


def build_progress_item(task: dict, status: dict) -> dict:
    completed = int(status.get("completedLength") or 0)
    total = int(status.get("totalLength") or 0)
    speed = int(status.get("downloadSpeed") or 0)
    connections = int(status.get("connections") or 0)
    aria_status = status.get("status") or "waiting"
    state = aria_status if aria_status in ("active", "complete", "error", "waiting") else "error"

    error = ""
    if state == "error":
        code = status.get("errorCode")
        error = status.get("errorMessage") or (f"aria2c errorCode={code}" if code else "aria2c 下载失败")

    eta = 0
    if total > completed and speed > 0:
        eta = int((total - completed) / speed)

    return {
        "name": task["name"],
        "url": task["url"],
        "status": state,
        "completed": completed,
        "total": total,
        "speed": speed,
        "connections": connections,
        "eta": eta,
        "error": error,
    }


def main():
    parser = argparse.ArgumentParser(description="批量下载文件（aria2c）")
    parser.add_argument("--urls", default="", help="下载链接（JSON 数组或每行一个）")
    parser.add_argument("--urls-file", default="", help="下载链接文件路径")
    parser.add_argument("--out", default="downloads", help="下载目录")
    parser.add_argument("--manifest", default="", help="清单输出路径")
    parser.add_argument("--workers", type=int, default=4, help="aria2c 最大并发下载数（保留兼容）")
    parser.add_argument("--split", type=int, default=8, help="单任务分片数")
    parser.add_argument("--max-connection-per-server", type=int, default=8, help="单服务器最大连接数")
    parser.add_argument("--rpc-port", type=int, default=6800, help="aria2c RPC 监听端口")
    args = parser.parse_args()

    if not shutil.which("aria2c"):
        print("::error::未找到 aria2c，请先安装（sudo apt-get update && sudo apt-get install -y aria2）",
              file=sys.stderr, flush=True)
        return 1

    raw = args.urls
    if args.urls_file and os.path.isfile(args.urls_file):
        with open(args.urls_file, "r", encoding="utf-8") as fh:
            raw = fh.read()
    urls = parse_urls(raw)
    if not urls:
        print("未提供任何下载链接", file=sys.stderr)
        return 1

    os.makedirs(args.out, exist_ok=True)
    manifest_path = args.manifest or os.path.join(args.out, "manifest.json")
    reporter = ProgressReporter(phase="download", stage_text="aria2c 下载中")

    # 预先分配安全且不重复的文件名
    used_names = set()
    tasks = []
    for index, url in enumerate(urls, 1):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            tasks.append({"url": url, "invalid": True, "error": "仅支持 http/https 链接"})
            continue
        name = guess_filename(url, peek_headers(url), index)
        final_name = name
        stem, ext = os.path.splitext(name)
        n = 2
        while final_name.lower() in used_names:
            final_name = f"{stem}_{n}{ext}"
            n += 1
        used_names.add(final_name.lower())
        tasks.append({"url": url, "name": final_name, "path": os.path.join(args.out, final_name),
                      "invalid": False, "gid": None})

    valid_tasks = [t for t in tasks if not t["invalid"]]
    progress_items = [{"name": t["name"], "url": t["url"], "status": "waiting",
                       "completed": 0, "total": 0, "speed": 0, "connections": 0,
                       "eta": 0, "error": t.get("error", "")} for t in tasks]
    reporter.set_downloads(progress_items)
    reporter.publish(stage_text="aria2c 已启动", message=f"共 {len(tasks)} 个任务")

    proc = None
    rpc = None
    try:
        if valid_tasks:
            secret = secrets.token_hex(16)
            proc, rpc = start_aria2(
                args.out, args.rpc_port, secret,
                max(1, args.split), max(1, args.max_connection_per_server),
            )
            options = {
                "split": str(max(1, args.split)),
                "max-connection-per-server": str(max(1, args.max_connection_per_server)),
                "min-split-size": "2M",
                "out": "",
            }
            for task in valid_tasks:
                opts = dict(options, out=task["name"])
                try:
                    gid = rpc.call("aria2.addUri", [task["url"]], opts)
                    task["gid"] = gid
                except Exception as exc:
                    task["error"] = f"aria2c addUri 失败: {exc}"
                    print(f"[FAILED] {task['url']}: {task['error']}", file=sys.stderr, flush=True)

            gid_to_task = {t["gid"]: t for t in valid_tasks if t["gid"]}
            index_by_task = {id(t): i for i, t in enumerate(tasks)}
            finished = set()
            last_report = 0.0
            while len(finished) < len(gid_to_task):
                active = rpc.call("aria2.tellActive", STATUS_KEYS) or []
                waiting = rpc.call("aria2.tellWaiting", 0, 100, STATUS_KEYS) or []
                statuses = {s["gid"]: s for s in active + waiting}
                for gid, task in gid_to_task.items():
                    if gid in finished:
                        continue
                    status = statuses.get(gid)
                    if status is None:
                        try:
                            status = rpc.call("aria2.tellStatus", gid, STATUS_KEYS)
                        except Exception:
                            continue
                    if status and status.get("status") in TERMINAL_STATES:
                        finished.add(gid)
                    if status:
                        progress_items[index_by_task[id(task)]] = build_progress_item(task, status)
                now = time.time()
                if now - last_report >= 0.8 or len(finished) == len(gid_to_task):
                    reporter.set_downloads(progress_items)
                    reporter.publish(stage_text="aria2c 下载中")
                    last_report = now
                time.sleep(0.5)
    finally:
        if rpc:
            try:
                rpc.call("aria2.shutdown")
            except Exception:
                pass
            rpc.close()
        if proc:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()

    files = []
    failed = []
    for task, item in zip(tasks, progress_items):
        if task.get("invalid"):
            failed.append({"url": task["url"], "status": "failed", "error": task.get("error", "")})
            continue
        path = task["path"]
        size = os.path.getsize(path) if os.path.isfile(path) else 0
        if task.get("error"):
            failed.append({"url": task["url"], "status": "failed", "error": task["error"]})
        elif item["status"] == "complete" and size > 0:
            files.append({"url": task["url"], "path": path, "name": task["name"],
                          "size": size, "status": "downloaded"})
            print(f"[DOWNLOADED] {task['name']} ({size} bytes) <- {task['url']}", flush=True)
        else:
            err = item.get("error") or ("文件为空或不存在" if size == 0 else f"aria2c 状态: {item['status']}")
            failed.append({"url": task["url"], "status": "failed", "error": err})
            print(f"[FAILED] {task['url']}: {err}", file=sys.stderr, flush=True)

    manifest = {"files": files, "failed": failed, "total": len(urls)}
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)

    reporter.set_downloads(progress_items)
    reporter.publish(
        stage_text="aria2c 下载完成",
        message=f"成功 {len(files)}/{len(urls)}",
    )
    reporter.close()
    print(f"下载完成: 成功 {len(files)}/{len(urls)}，清单: {manifest_path}", flush=True)
    return 0 if files else 1


if __name__ == "__main__":
    sys.exit(main())
