#!/usr/bin/env python3
"""把 cloud139 搜索/递归列表结果整理成 GitHub Actions output（可选附带下载直链）。"""

import base64
import json
import os
import subprocess
import sys


def main() -> int:
    path, binary, cfg, get_url = sys.argv[1:5]
    keyword = sys.argv[5] if len(sys.argv) > 5 else ""
    list_path = sys.argv[6] if len(sys.argv) > 6 else ""
    data = json.load(open(path, encoding="utf-8"))
    items = [i for i in data.get("items", []) if i.get("type") == "file"]
    total = data.get("total", len(items))
    if not items and list_path and os.path.exists(list_path):
        # cloud139 search 遇到异常 namePath 时回退：从 ls -R 结果里本地匹配
        roots = json.load(open(list_path, encoding="utf-8"))
        kw = keyword.lower()
        matched = [
            item for root in roots for item in root.get("items", [])
            if item.get("type") == "file"
            and (kw in item.get("name", "").lower() or kw in item.get("path", "").lower())
        ]
        total = len(matched)
        items = matched
    out = []
    for item in items[:20]:
        entry = {"path": item["path"], "name": item["name"], "size": item.get("size", 0)}
        if get_url == "true":
            r = subprocess.run(
                [binary, "download", "--get-url", item["path"], "-c", cfg],
                capture_output=True, text=True,
            )
            entry["url"] = r.stdout.strip() if r.returncode == 0 else ""
            if not entry["url"]:
                entry["error"] = (r.stderr or "获取直链失败").strip()[:200]
        out.append(entry)
    payload = {"keyword": keyword, "total": total, "items": out, "get_url": get_url == "true"}
    print("result=" + base64.b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
