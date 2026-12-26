#!/usr/bin/env python3
"""搜索移动云盘文件并可选获取下载直链。

优先整理 cloud139 search 的 JSON 输出；当 cloud139 因云端历史文件名不规范而报错时，
通过 cmcc_upload 的签名请求直接调用云盘搜索/直链接口作为兼容兜底。
"""

import base64
import json
import os
import subprocess
import sys

import cmcc_upload as cmcc

ROUTE_URL = cmcc.ROUTE_URL
UA = cmcc.UA


def routes(session, auth):
    account = cmcc.parse_auth(auth)
    result = cmcc.post_json(session, ROUTE_URL, {
        "userInfo": {"userType": 1, "accountType": 1, "accountName": account},
        "modAddrType": 1,
    }, auth)
    hosts = {}
    for item in result.get("data", {}).get("routePolicyList", []):
        mod = item.get("modName")
        url = (item.get("httpsUrl") or "").rstrip("/")
        if mod in ("personal", "search") and url:
            hosts[mod] = url
    if "search" not in hosts or "personal" not in hosts:
        raise RuntimeError("未能获取搜索或个人云路由地址")
    return account, hosts


def list_items(session, host, auth, parent_id="/"):
    body = {
        "orderBy": "name", "orderDirection": "ASC",
        "pageInfo": {"pageCursor": "", "pageSize": 100},
        "parentFileId": parent_id,
    }
    data = cmcc.post_json(session, host + "/file/list", body, auth).get("data") or {}
    return data.get("items") or []


def resolve_id(session, host, auth, path):
    node_id = "/"
    for part in [p for p in path.split("/") if p]:
        found = next((i for i in list_items(session, host, auth, node_id)
                      if i.get("name") == part), None)
        if not found or not found.get("fileId"):
            return ""
        node_id = found["fileId"]
    return node_id


def file_id_for(row):
    for key in ("fileId", "id", "file_id"):
        if row.get(key):
            return row[key]
    return ""


def item_path(row):
    name = row.get("name", "")
    base = (row.get("namePath") or "").strip()
    if not base.startswith("/"):
        base = "/" + base
    return base.rstrip("/") + "/" + name


def api_search(auth, keyword, scope, get_url):
    import requests
    session = requests.Session()
    account, hosts = routes(session, auth)
    conditions = {"type": 0, "keyword": keyword, "owner": account}
    if scope and scope != "/":
        folder_id = resolve_id(session, hosts["personal"], auth, scope)
        if not folder_id:
            return {"keyword": scope, "total": 0, "items": [], "get_url": get_url == "true"}
        conditions["fullFileIdPath"] = folder_id
    body = {"conditions": conditions, "showInfo": {
        "returnTotalCountFlag": True, "sortInfos": [], "startNum": 1, "stopNum": 100,
    }}
    result = cmcc.post_json(session, hosts["search"] + "/SearchFile", body, auth)
    rows = result.get("rows") or []
    kw = keyword.lower()
    matched = []
    for row in rows:
        if str(row.get("type")) != "1":
            continue
        path = item_path(row)
        if kw not in row.get("name", "").lower() and kw not in path.lower():
            continue
        matched.append({
            "path": path,
            "name": row.get("name", ""),
            "size": int(row.get("size") or 0),
            "fileId": file_id_for(row),
        })
    out = []
    for item in matched[:20]:
        entry = {"path": item["path"], "name": item["name"], "size": item["size"]}
        if get_url == "true":
            fid = item["fileId"] or resolve_id(session, hosts["personal"], auth, item["path"])
            if fid:
                try:
                    data = cmcc.post_json(session, hosts["personal"] + "/file/getDownloadUrl",
                                          {"fileId": fid}, auth).get("data") or {}
                    entry["url"] = data.get("cdnUrl") or data.get("url") or ""
                except Exception as exc:
                    entry["error"] = str(exc)[:200]
            if not entry.get("url"):
                entry["error"] = entry.get("error", "获取直链失败")
        out.append(entry)
    return {"keyword": scope, "total": len(matched), "items": out, "get_url": get_url == "true"}


def from_cloud139_json(path, binary, cfg, get_url, keyword, list_path=""):
    data = json.load(open(path, encoding="utf-8"))
    items = [i for i in data.get("items", []) if i.get("type") == "file"]
    total = data.get("total", len(items))
    if not items and list_path and os.path.exists(list_path):
        roots = json.load(open(list_path, encoding="utf-8"))
        kw = keyword.lower()
        matched = [
            item for root in roots for item in root.get("items", [])
            if item.get("type") == "file"
            and (kw in item.get("name", "").lower() or kw in item.get("path", "").lower())
        ]
        total, items = len(matched), matched
    out = []
    for item in items[:20]:
        entry = {"path": item["path"], "name": item["name"], "size": item.get("size", 0)}
        if get_url == "true":
            r = subprocess.run([binary, "download", "--get-url", item["path"], "-c", cfg],
                               capture_output=True, text=True)
            entry["url"] = r.stdout.strip() if r.returncode == 0 else ""
            if not entry["url"]:
                entry["error"] = (r.stderr or "获取直链失败").strip()[:200]
        out.append(entry)
    return {"keyword": keyword, "total": total, "items": out, "get_url": get_url == "true"}


def main() -> int:
    if sys.argv[1] == "--api":
        auth = os.environ.get("MOBILE_AUTH", "")
        if not auth:
            raise SystemExit("MOBILE_AUTH 未设置")
        payload = api_search(auth, sys.argv[2], sys.argv[3], sys.argv[4])
    else:
        path, binary, cfg, get_url = sys.argv[1:5]
        keyword = sys.argv[5] if len(sys.argv) > 5 else ""
        list_path = sys.argv[6] if len(sys.argv) > 6 else ""
        payload = from_cloud139_json(path, binary, cfg, get_url, keyword, list_path)
    print("result=" + base64.b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
