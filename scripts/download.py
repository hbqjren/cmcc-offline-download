#!/usr/bin/env python3
"""批量离线下载脚本，输出供 cmcc_upload.py 使用的清单。"""

import argparse
import concurrent.futures
import json
import os
import re
import sys
import urllib.parse

import requests

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
INVALID_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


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


def guess_filename(url: str, headers: requests.structures.CaseInsensitiveDict, index: int) -> str:
    disposition = headers.get("Content-Disposition", "")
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


def download_one(task: tuple, out_dir: str, used_names: set, lock) -> dict:
    index, url = task
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {"url": url, "status": "failed", "error": "仅支持 http/https 链接"}

    headers = {"User-Agent": USER_AGENT}
    last_error = None
    for attempt in range(3):
        try:
            with requests.get(url, headers=headers, stream=True, timeout=(20, 600), allow_redirects=True) as resp:
                resp.raise_for_status()
                name = guess_filename(resp.url, resp.headers, index)
                with lock:
                    final_name = name
                    stem, ext = os.path.splitext(name)
                    n = 2
                    while final_name.lower() in used_names:
                        final_name = f"{stem}_{n}{ext}"
                        n += 1
                    used_names.add(final_name.lower())
                target = os.path.join(out_dir, final_name)
                tmp = target + ".part"
                size = 0
                with open(tmp, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            fh.write(chunk)
                            size += len(chunk)
                os.replace(tmp, target)
                print(f"[DOWNLOADED] {final_name} ({size} bytes) <- {url}")
                return {"url": url, "path": target, "name": final_name, "size": size, "status": "downloaded"}
        except Exception as exc:
            last_error = str(exc)
            if attempt < 2:
                print(f"[RETRY {attempt + 1}] {url}: {last_error}", file=sys.stderr)
    print(f"[FAILED] {url}: {last_error}", file=sys.stderr)
    return {"url": url, "status": "failed", "error": last_error}


def main():
    parser = argparse.ArgumentParser(description="批量下载文件")
    parser.add_argument("--urls", default="", help="下载链接（JSON 数组或每行一个）")
    parser.add_argument("--urls-file", default="", help="下载链接文件路径")
    parser.add_argument("--out", default="downloads", help="下载目录")
    parser.add_argument("--manifest", default="", help="清单输出路径")
    parser.add_argument("--workers", type=int, default=4, help="并发数")
    args = parser.parse_args()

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
    used_names = set()
    import threading
    lock = threading.Lock()

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(args.workers, 8))) as pool:
        futures = [pool.submit(download_one, (i, u), args.out, used_names, lock) for i, u in enumerate(urls, 1)]
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())

    results.sort(key=lambda r: urls.index(r["url"]) if r["url"] in urls else 9999)
    files = [r for r in results if r.get("status") == "downloaded"]
    failed = [r for r in results if r.get("status") != "downloaded"]
    manifest = {"files": files, "failed": failed, "total": len(urls)}
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
    print(f"下载完成: 成功 {len(files)}/{len(urls)}，清单: {manifest_path}")
    return 0 if files else 1


if __name__ == "__main__":
    sys.exit(main())
