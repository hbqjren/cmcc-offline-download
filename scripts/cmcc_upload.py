#!/usr/bin/env python3
"""中国移动云盘（新个人云 / personal_new）上传脚本。

协议参考 AList 139 驱动：个人云路由 -> /file/create -> PUT 分片 -> /file/complete。
仅使用标准库 + requests，可在 GitHub Actions ubuntu-latest 直接运行。
"""

import argparse
import base64
import hashlib
import json
import os
import random
import string
import sys
import time
import urllib.parse

import requests

ROUTE_URL = "https://user-njs.yun.139.com/user/route/qryRoutePolicy"
PART_SIZE = 20 * 1024 * 1024  # 20 MiB，减小单次 PUT 体积以降低写超时概率
MAX_PARTS_PER_REQUEST = 100
CHUNK_READ = 1024 * 1024
MAX_RETRIES = 5
RETRY_BASE_DELAY = 2  # 指数退避基数（秒）：2/4/8/16


class CloudAuthError(RuntimeError):
    pass


class CloudUploadError(RuntimeError):
    pass


def cal_sign(body: str, ts: str, rand_str: str) -> str:
    """复刻移动云盘 mcloud-sign 签名算法。"""
    encoded = urllib.parse.quote(body, safe="!*'()")
    sorted_body = "".join(sorted(encoded))
    b64 = base64.b64encode(sorted_body.encode("utf-8")).decode("ascii")
    digest = (
        hashlib.md5(b64.encode("ascii")).hexdigest()
        + hashlib.md5(f"{ts}:{rand_str}".encode("ascii")).hexdigest()
    )
    return hashlib.md5(digest.encode("ascii")).hexdigest().upper()


def sign_headers(body: str, auth: str) -> dict:
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    rand_str = "".join(random.choices(string.ascii_letters + string.digits, k=16))
    return {
        "Accept": "application/json, text/plain, */*",
        "Authorization": "Basic " + auth,
        "Caller": "web",
        "Cms-Device": "default",
        "Content-Type": "application/json; charset=utf-8",
        "Mcloud-Channel": "1000101",
        "Mcloud-Client": "10701",
        "Mcloud-Route": "001",
        "Mcloud-Sign": f"{ts},{rand_str},{cal_sign(body, ts, rand_str)}",
        "Mcloud-Version": "7.14.0",
        "x-DeviceInfo": "||9|7.14.0|chrome|120.0.0.0|||windows 10||zh-CN|||",
        "x-huawei-channelSrc": "10000034",
        "x-inner-ntwk": "2",
        "x-m4c-caller": "PC",
        "x-m4c-src": "10002",
        "x-SvcType": "1",
        "X-Yun-Api-Version": "v1",
        "X-Yun-App-Channel": "10000034",
        "X-Yun-Channel-Source": "10000034",
        "X-Yun-Client-Info": "||13|7.14.0|chrome|120.0.0.0|||windows 10||zh-CN|||dW5kZWZpbmVk||",
        "X-Yun-Module-Type": "100",
        "X-Yun-Svc-Type": "1",
    }


def parse_auth(auth: str) -> str:
    """校验 Authorization 并返回账号名（仅用于本地路由请求，不打印密钥）。"""
    raw = auth.strip()
    if raw.startswith("Basic "):
        raw = raw[6:].strip()
    try:
        decoded = base64.b64decode(raw, validate=True).decode("utf-8")
    except Exception as exc:
        raise CloudAuthError("Authorization 不是合法的 Base64 编码") from exc
    parts = decoded.split(":")
    if len(parts) < 3 or not parts[1] or not parts[2]:
        raise CloudAuthError("Authorization 结构不正确，应为 mobile:账号:令牌 的 Base64")
    return parts[1]


def post_json(session: requests.Session, url: str, payload: dict, auth: str) -> dict:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    last_err = None
    for attempt in range(3):
        try:
            resp = session.post(url, data=body.encode("utf-8"), headers=sign_headers(body, auth), timeout=45)
            if resp.status_code >= 500:
                raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
            try:
                result = resp.json()
            except ValueError as exc:
                raise CloudUploadError(f"接口返回非 JSON（HTTP {resp.status_code}）") from exc
            if resp.status_code != 200 or result.get("success") is not True or str(result.get("code")) not in ("0", "0000"):
                raise CloudUploadError(
                    f"云盘接口失败（HTTP {resp.status_code}, code={result.get('code')}）: {result.get('message')}"
                )
            return result
        except requests.RequestException as exc:
            last_err = exc
            if attempt < 2:
                delay = RETRY_BASE_DELAY * (2 ** attempt)
                print(f"[RETRY {attempt + 1}/2] 请求失败: {exc}，{delay}s 后重试", file=sys.stderr)
                time.sleep(delay)
    raise CloudUploadError(f"请求失败: {last_err}")


class PersonalCloudClient:
    def __init__(self, auth: str):
        self.auth = auth.strip()
        if self.auth.startswith("Basic "):
            self.auth = self.auth[6:].strip()
        self.account = parse_auth(self.auth)
        self.session = requests.Session()
        self.host = self._resolve_host()

    def _resolve_host(self) -> str:
        payload = {
            "userInfo": {"userType": 1, "accountType": 1, "accountName": self.account},
            "modAddrType": 1,
        }
        result = post_json(self.session, ROUTE_URL, payload, self.auth)
        for item in result.get("data", {}).get("routePolicyList", []):
            if item.get("modName") == "personal" and item.get("httpsUrl"):
                return item["httpsUrl"].rstrip("/")
        raise CloudUploadError("未能获取个人云路由地址")

    def personal_post(self, path: str, payload: dict) -> dict:
        return post_json(self.session, self.host + path, payload, self.auth)

    def sha256_file(self, path: str) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(CHUNK_READ), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def build_part_infos(size: int):
        part_size = PART_SIZE
        # 分片数上限 10000
        if size > part_size * 10000:
            part_size = ((size + 9999) // 10000 + 63) // 64 * 64
        parts = []
        offset = 0
        number = 1
        while offset < size:
            length = min(part_size, size - offset)
            parts.append({
                "partNumber": number,
                "partSize": length,
                "parallelHashCtx": {"partOffset": offset},
            })
            offset += length
            number += 1
        if not parts:
            parts.append({"partNumber": 1, "partSize": 0, "parallelHashCtx": {"partOffset": 0}})
        return parts

    def _put_part(self, upload_url: str, file_path: str, offset: int, size: int, part_number: int):
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(size),
            "Origin": "https://yun.139.com",
            "Referer": "https://yun.139.com/",
        }
        last_err = None
        for attempt in range(MAX_RETRIES):
            try:
                with open(file_path, "rb") as fh:
                    fh.seek(offset)
                    blob = fh.read(size)
                if len(blob) != size:
                    raise CloudUploadError(f"分片 {part_number} 读取长度不匹配")
                resp = self.session.put(upload_url, data=blob, headers=headers, timeout=600)
                if resp.status_code == 200:
                    return
                last_err = f"HTTP {resp.status_code}"
                if resp.status_code < 500:
                    break
            except requests.RequestException as exc:
                last_err = str(exc)
            if attempt + 1 < MAX_RETRIES:
                delay = RETRY_BASE_DELAY * (2 ** attempt)
                print(f"[RETRY {attempt + 1}/{MAX_RETRIES - 1}] 分片 {part_number} 上传失败: {last_err}，{delay}s 后重试", file=sys.stderr)
                time.sleep(delay)
        raise CloudUploadError(f"分片 {part_number} 上传失败: {last_err}")

    def upload_file(self, file_path: str, name: str = None, parent_file_id: str = "/") -> dict:
        name = name or os.path.basename(file_path)
        size = os.path.getsize(file_path)
        if size <= 0:
            raise CloudUploadError(f"跳过空文件: {name}")
        content_hash = self.sha256_file(file_path)
        part_infos = self.build_part_infos(size)
        first_parts = part_infos[:MAX_PARTS_PER_REQUEST]

        create_payload = {
            "contentHash": content_hash,
            "contentHashAlgorithm": "SHA256",
            "contentType": "application/octet-stream",
            "parallelUpload": False,
            "partInfos": first_parts,
            "size": size,
            "parentFileId": parent_file_id,
            "name": name,
            "type": "file",
            "fileRenameMode": "auto_rename",
        }
        created = self.personal_post("/file/create", create_payload).get("data", {})
        file_id = created.get("fileId")
        upload_id = created.get("uploadId")

        if created.get("exist") is True:
            return {"name": name, "size": size, "status": "exists", "rapid_upload": True}

        upload_parts = created.get("partInfos") or []
        if not upload_parts:
            return {"name": name, "size": size, "status": "rapid_upload", "rapid_upload": True}

        # 超过 100 片时补取后续分片上传地址
        for i in range(MAX_PARTS_PER_REQUEST, len(part_infos), MAX_PARTS_PER_REQUEST):
            batch = part_infos[i:i + MAX_PARTS_PER_REQUEST]
            more = self.personal_post("/file/getUploadUrl", {
                "fileId": file_id,
                "uploadId": upload_id,
                "partInfos": batch,
                "commonAccountInfo": {"account": self.account, "accountType": 1},
            })
            upload_parts.extend(more.get("data", {}).get("partInfos", []))

        offset_by_number = {p["partNumber"]: p["parallelHashCtx"]["partOffset"] for p in part_infos}
        size_by_number = {p["partNumber"]: p["partSize"] for p in part_infos}
        for item in upload_parts:
            number = item["partNumber"]
            self._put_part(
                item["uploadUrl"],
                file_path,
                offset_by_number[number],
                size_by_number[number],
                number,
            )

        self.personal_post("/file/complete", {
            "contentHash": content_hash,
            "contentHashAlgorithm": "SHA256",
            "fileId": file_id,
            "uploadId": upload_id,
        })
        return {
            "name": created.get("fileName") or name,
            "size": size,
            "status": "uploaded",
            "rapid_upload": False,
            "file_id": file_id,
        }


def main():
    parser = argparse.ArgumentParser(description="上传文件到中国移动云盘（新个人云）")
    parser.add_argument("--auth", default="", help="移动云盘 Authorization（Base64，不含 Basic；留空读取环境变量 MOBILE_AUTH）")
    parser.add_argument("--manifest", required=True, help="下载清单 JSON 文件路径")
    parser.add_argument("--parent-file-id", default="/", help="目标目录 ID，默认 / 为根目录")
    args = parser.parse_args()

    auth = args.auth.strip() or os.environ.get("MOBILE_AUTH", "").strip()
    if not auth:
        print("::error::未配置移动云盘 Authorization，请在页面输入或设置仓库 Secret MOBILE_AUTH", file=sys.stderr)
        return 1
    if not os.path.isfile(args.manifest):
        print("::error::下载清单不存在，跳过上传", file=sys.stderr)
        return 1

    with open(args.manifest, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    items = manifest.get("files", manifest if isinstance(manifest, list) else [])
    if not items:
        print("没有可上传的文件", file=sys.stderr)
        return 0

    client = PersonalCloudClient(auth)
    results = []
    for item in items:
        path = item.get("path") if isinstance(item, dict) else item
        name = item.get("name") if isinstance(item, dict) else None
        if not path or not os.path.isfile(path):
            results.append({"name": name or path, "status": "failed", "error": "文件不存在"})
            continue
        try:
            res = client.upload_file(path, name=name, parent_file_id=args.parent_file_id)
            results.append(res)
            print(f"[OK] {res['name']} ({res['size']} bytes, {res['status']})")
        except Exception as exc:
            results.append({"name": name or os.path.basename(path), "status": "failed", "error": str(exc)})
            print(f"[FAIL] {name or os.path.basename(path)}: {exc}", file=sys.stderr)

    report_path = os.path.join(os.path.dirname(os.path.abspath(args.manifest)), "upload-report.json")
    with open(report_path, "w", encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=2)
    ok = sum(1 for r in results if r["status"] != "failed")
    print(f"上传完成: 成功 {ok}/{len(results)}，报告: {report_path}")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
