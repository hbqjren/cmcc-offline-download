#!/usr/bin/env python3
"""为 aria2c 下载与 cloud139 上传准备安全的本地文件名。

两种用法：
  python3 scripts/prepare_downloads.py --plan "$RUNNER_TEMP/plan.tsv"
      读取环境变量 URLS，生成 "<安全文件名>\\t<URL>" 清单；
      workflow 逐行调用 aria2c --out="<安全文件名>" "<URL>"，
      避免 aria2c 在重定向后把整条 URL 编码成超长/含非法字符的文件名。

  python3 scripts/prepare_downloads.py --sanitize ./dl
      兜底规范化已下载目录内的文件名（含 magnet/种子或 Content-Disposition 产生的名称）。
"""

import argparse
import os
import re
import sys
import urllib.parse

MAX_NAME_LEN = 100
INVALID_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
HTTP_URL = re.compile(r'^(https?|ftp)://', re.I)


def safe_filename(name: str, index: int) -> str:
    """将任意名称清洗为 cloud139 可接受的安全短文件名。"""
    name = urllib.parse.unquote(name or "").strip()
    name = name.replace("/", "_").replace("\\", "_")
    name = INVALID_CHARS.sub("_", name)
    name = name.strip(" .")
    if not name or set(name) <= {"."}:
        name = f"download_{index}"
    stem, ext = os.path.splitext(name)
    if len(name) > MAX_NAME_LEN:
        keep = max(1, MAX_NAME_LEN - len(ext))
        base = stem[:keep].rstrip(" ._") or f"download_{index}"
        name = base + ext
    return name


def plan_for_url(url: str, index: int) -> str:
    """返回 "<安全文件名>\\t<URL>"；magnet 等链接文件名为空，交由 aria2c 决定。"""
    url = url.strip()
    if not HTTP_URL.match(url):
        return f"\t{url}"
    path = urllib.parse.urlsplit(url).path
    base = os.path.basename(path)
    return f"{safe_filename(base, index)}\t{url}"


def sanitize_dir(root: str) -> None:
    """自底向上规范化目录内的文件与子目录名。"""
    if not os.path.isdir(root):
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        for name in sorted(filenames + dirnames):
            target = safe_filename(name, 1)
            if target == name:
                continue
            src = os.path.join(dirpath, name)
            dst = os.path.join(dirpath, target)
            i = 2
            while os.path.lexists(dst):
                stem, ext = os.path.splitext(target)
                dst = os.path.join(dirpath, f"{stem}_{i}{ext}")
                i += 1
            os.rename(src, dst)
            print(f"规范化文件名: {name} -> {os.path.basename(dst)}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", help="从 URLS 环境变量生成下载计划 TSV")
    parser.add_argument("--sanitize", help="规范化已下载目录内的文件名")
    args = parser.parse_args()

    if args.plan:
        raw = os.environ.get("URLS", "")
        urls = [line.strip() for line in raw.splitlines() if line.strip()]
        if not urls:
            print("::error::没有有效的下载链接", file=sys.stderr)
            return 1
        with open(args.plan, "w", encoding="utf-8") as f:
            for index, url in enumerate(urls, 1):
                f.write(plan_for_url(url, index) + "\n")
        print(f"已生成 {len(urls)} 条下载计划到 {args.plan}")

    if args.sanitize:
        sanitize_dir(args.sanitize)

    return 0


if __name__ == "__main__":
    sys.exit(main())
