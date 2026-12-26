#!/usr/bin/env python3
"""把 cloud139 search 的 JSON 结果整理成 GitHub Actions output（可选附带下载直链）。"""

import base64
import json
import subprocess
import sys


def main() -> int:
    path, binary, cfg, get_url = sys.argv[1:5]
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    items = [i for i in data.get("items", []) if i.get("type") == "file"][:20]
    out = []
    for item in items:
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
    payload = {
        "keyword": data.get("path", ""),
        "total": data.get("total", 0),
        "items": out,
        "get_url": get_url == "true",
    }
    print("result=" + base64.b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
