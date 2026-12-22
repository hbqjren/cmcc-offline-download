#!/usr/bin/env python3
"""中国移动云盘（新个人云 / personal_new）上传脚本。

协议参考 AList 139 驱动：个人云路由 -> /file/create -> PUT 分片 -> /file/complete。
上传策略参考 icezxf/bili-sync-cf scripts/sync.py（实测适配 GitHub Actions 慢网络）：
- 5 MiB 小分片起步，超过 100 片自动放大分片，避免慢链路单片写超时、也避免片数过多
- 分片顺序上传（139 并发分片会 InvalidPartOrder），复用 keep-alive 连接省 TLS 握手
- 按最慢链路动态估算超时、单片失败只重传该片、整体失败重建上传会话重试
- mmap 按需读取分片（1GB+ 文件不 OOM），逐片输出耗时/速度便于定位卡点
仅使用标准库 + requests，可在 GitHub Actions ubuntu-latest 直接运行。
"""

import argparse
import base64
import hashlib
import json
import mmap
import os
import random
import string
import sys
import time
import urllib.parse

import requests

from progress_reporter import ProgressReporter, make_upload_item

ROUTE_URL = "https://user-njs.yun.139.com/user/route/qryRoutePolicy"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
PART_SIZE = 5 * 1024 * 1024  # 5 MiB 基础分片（对齐 bili-sync-up / sync.py 实测值）
MAX_PARTS_PER_REQUEST = 100  # /file/create 单次最多 100 片
MAX_PARTS_TOTAL = 10000  # 协议分片数上限
CHUNK_READ = 4 * 1024 * 1024
CONNECT_TIMEOUT = 30  # 建连超时
API_TIMEOUT = 90  # 控制面请求超时
MIN_PART_TIMEOUT = 300  # 单片写超时下限（按 20KB/s 最慢链路估算）
MAX_PART_TIMEOUT = 900  # 单片写超时上限
SLOWEST_KBPS = 20  # 最慢链路估算速率，用于动态计算单片超时
PART_RETRIES = 3  # 单片内部重试次数（只重传这一片，不重建会话）
SESSION_RETRIES = 3  # 整体会话重建重试次数（大文件 2 次）
RETRY_BASE_DELAY = 2  # 指数退避基数（秒）


class CloudAuthError(RuntimeError):
    pass


class CloudUploadError(RuntimeError):
    pass


def go_escape(s: str) -> str:
    """对齐 sync.py 的签名转义：!*'() 也编码为 %XX。"""
    return (
        urllib.parse.quote(s, safe="~()*!.'-_")
        .replace("!", "%21")
        .replace("*", "%2A")
        .replace("'", "%27")
        .replace("(", "%28")
        .replace(")", "%29")
    )


def cal_sign(body: str, ts: str, rand_str: str) -> str:
    """复刻移动云盘 mcloud-sign 签名算法。"""
    chars = "".join(sorted(go_escape(body)))
    b64 = base64.b64encode(chars.encode("utf-8")).decode("ascii")
    digest = (
        hashlib.md5(b64.encode("ascii")).hexdigest()
        + hashlib.md5(f"{ts}:{rand_str}".encode("ascii")).hexdigest()
    )
    return hashlib.md5(digest.encode("ascii")).hexdigest().upper()


def sign_headers(body: str, auth: str) -> dict:
    # 与 sync.py 一致：固定按北京时间（UTC+8）生成时间戳，避免 Actions UTC 环境偏移 8 小时
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + 8 * 3600))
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
        "Origin": "https://yun.139.com",
        "Referer": "https://yun.139.com/w/",
        "User-Agent": UA,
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
            resp = session.post(
                url,
                data=body.encode("utf-8"),
                headers=sign_headers(body, auth),
                timeout=(CONNECT_TIMEOUT, API_TIMEOUT),
            )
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
                delay = RETRY_BASE_DELAY * (attempt + 1)
                print(f"[RETRY {attempt + 1}/2] 请求失败: {exc}，{delay}s 后重试", file=sys.stderr, flush=True)
                time.sleep(delay)
    raise CloudUploadError(f"请求失败: {last_err}")


def part_timeout(size: int) -> int:
    """按 20KB/s 最慢链路估算单片超时，下限 300s、上限 900s（对齐 sync.py）。"""
    return min(MAX_PART_TIMEOUT, max(MIN_PART_TIMEOUT, int(size / 1024 / SLOWEST_KBPS)))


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
    def build_part_infos(size: int, base_part_size: int = PART_SIZE):
        """5MiB 起步；超过 100 片时自动增大分片，避免单片过多与 /file/create 上限。"""
        part_size = base_part_size
        if size > part_size * MAX_PARTS_PER_REQUEST:
            part_size = (size + MAX_PARTS_PER_REQUEST - 1) // MAX_PARTS_PER_REQUEST
        if size > part_size * MAX_PARTS_TOTAL:
            part_size = (size + MAX_PARTS_TOTAL - 1) // MAX_PARTS_TOTAL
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

    @staticmethod
    def _put_part(session: requests.Session, upload_url: str, chunk: bytes, part_number: int):
        """单片 PUT：顺序上传、复用 keep-alive 连接，单片内部重试 3 次。"""
        timeout = part_timeout(len(chunk))
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(chunk)),
            "Origin": "https://yun.139.com",
            "Referer": "https://yun.139.com/",
        }
        last_err = None
        for attempt in range(1, PART_RETRIES + 1):
            try:
                resp = session.put(upload_url, data=chunk, headers=headers, timeout=(CONNECT_TIMEOUT, timeout))
                if resp.status_code // 100 == 2:
                    return
                last_err = f"HTTP {resp.status_code} {resp.text[:120]}"
                # 4xx（除 429）重试无意义，直接失败交由上层重建会话
                if resp.status_code < 500 and resp.status_code != 429:
                    break
            except requests.RequestException as exc:
                last_err = str(exc)
            if attempt < PART_RETRIES:
                delay = RETRY_BASE_DELAY * attempt
                print(
                    f"[RETRY {attempt}/{PART_RETRIES - 1}] 分片 {part_number} 上传失败: {last_err}，{delay}s 后重试",
                    file=sys.stderr, flush=True,
                )
                time.sleep(delay)
        raise CloudUploadError(f"分片 {part_number} 上传失败: {last_err}（超时 {timeout}s）")

    def upload_file(self, file_path: str, name: str = None, parent_file_id: str = "/",
                    progress_cb=None) -> dict:
        name = name or os.path.basename(file_path)
        size = os.path.getsize(file_path)
        if size <= 0:
            raise CloudUploadError(f"跳过空文件: {name}")
        content_hash = self.sha256_file(file_path)
        if progress_cb:
            progress_cb(uploaded_parts=0, uploaded_bytes=0, speed=0, elapsed=0, eta=0, reset=True)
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

        max_attempts = 2 if size > 500 * 1024 * 1024 else SESSION_RETRIES
        last_err = None
        for attempt in range(1, max_attempts + 1):
            if progress_cb:
                progress_cb(uploaded_parts=0, uploaded_bytes=0, speed=0, elapsed=0, eta=0, reset=True)
            fh = open(file_path, "rb")
            data = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            put_session = requests.Session()
            try:
                created = self.personal_post("/file/create", create_payload).get("data", {})
                file_id = created.get("fileId")
                upload_id = created.get("uploadId")

                if created.get("exist") is True:
                    if progress_cb:
                        progress_cb(uploaded_parts=len(part_infos), uploaded_bytes=size,
                                    speed=0, elapsed=0, eta=0, status="exists")
                    return {"name": name, "size": size, "status": "exists", "rapid_upload": True}

                upload_parts = created.get("partInfos") or []
                if not upload_parts:
                    if progress_cb:
                        progress_cb(uploaded_parts=len(part_infos), uploaded_bytes=size,
                                    speed=0, elapsed=0, eta=0, status="rapid_upload")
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
                print(
                    f"[UPLOAD] {name} ({size / 1048576:.1f}MB, {len(upload_parts)}片, "
                    f"单片 {part_infos[0]['partSize'] / 1048576:.1f}MB, 超时 {part_timeout(part_infos[0]['partSize'])}s, 第{attempt}次)",
                    flush=True,
                )
                t0 = time.time()
                uploaded_bytes = 0
                # 139 分片必须顺序上传；并发会触发 InvalidPartOrder
                for idx, item in enumerate(upload_parts):
                    number = item["partNumber"]
                    url = item.get("uploadUrl") or ""
                    if not url:
                        raise CloudUploadError(f"分片 {number} 无 uploadUrl: {name}")
                    offset = offset_by_number[number]
                    chunk = data[offset:offset + size_by_number[number]]
                    pt0 = time.time()
                    self._put_part(put_session, url, chunk, number)
                    pdt = max(0.001, time.time() - pt0)
                    uploaded_bytes += len(chunk)
                    elapsed = max(0.001, time.time() - t0)
                    speed = uploaded_bytes / elapsed
                    eta = max(0, (size - uploaded_bytes) / speed) if speed > 0 else 0
                    if progress_cb:
                        progress_cb(
                            uploaded_parts=idx + 1,
                            uploaded_bytes=uploaded_bytes,
                            speed=speed,
                            elapsed=elapsed,
                            eta=eta,
                            status="uploading",
                        )
                    print(
                        f"[UPLOAD] 片{idx + 1}/{len(upload_parts)} ok {len(chunk) / 1048576:.1f}MB "
                        f"{pdt:.1f}s ({len(chunk) / 1024 / pdt:.0f}KB/s)",
                        flush=True,
                    )
                dt = max(0.001, time.time() - t0)
                print(
                    f"[UPLOAD] {name} {len(upload_parts)}片全部完成 {dt:.1f}s "
                    f"({size / 1024 / dt:.0f}KB/s)",
                    flush=True,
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
            except Exception as exc:
                # 单片/会话失败后重建 /file/create，避免复用已失效的预签名上传链接
                last_err = exc
                print(f"[RETRY SESSION {attempt}/{max_attempts}] {name}: {exc}", file=sys.stderr, flush=True)
                if attempt < max_attempts:
                    time.sleep(3)
            finally:
                try:
                    data.close()
                except Exception:
                    pass
                try:
                    fh.close()
                except Exception:
                    pass
                try:
                    put_session.close()
                except Exception:
                    pass
        raise CloudUploadError(f"{name} 上传失败: {last_err}")


def main():
    parser = argparse.ArgumentParser(description="上传文件到中国移动云盘（新个人云）")
    parser.add_argument("--auth", default="", help="移动云盘 Authorization（Base64，不含 Basic；留空读取环境变量 MOBILE_AUTH）")
    parser.add_argument("--manifest", required=True, help="下载清单 JSON 文件路径")
    parser.add_argument("--parent-file-id", default="/", help="目标目录 ID，默认 / 为根目录")
    args = parser.parse_args()

    auth = args.auth.strip() or os.environ.get("MOBILE_AUTH", "").strip()
    if not auth:
        print("::error::未配置移动云盘 Authorization，请在页面输入或设置仓库 Secret MOBILE_AUTH", file=sys.stderr, flush=True)
        return 1
    if not os.path.isfile(args.manifest):
        print("::error::下载清单不存在，跳过上传", file=sys.stderr, flush=True)
        return 1

    with open(args.manifest, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    items = manifest.get("files", manifest if isinstance(manifest, list) else [])
    if not items:
        print("没有可上传的文件", file=sys.stderr, flush=True)
        return 0

    reporter = ProgressReporter(phase="upload", stage_text="分片上传中")
    downloads = []
    uploads = []
    for item in items:
        path = item.get("path") if isinstance(item, dict) else item
        name = item.get("name") if isinstance(item, dict) else None
        name = name or os.path.basename(path or "")
        size = 0
        if isinstance(item, dict) and item.get("size"):
            size = int(item["size"])
        elif path and os.path.isfile(path):
            size = os.path.getsize(path)
        parts = PersonalCloudClient.build_part_infos(size) if size > 0 else []
        part_size = parts[0]["partSize"] if parts else 0
        downloads.append({
            "name": name,
            "url": item.get("url", "") if isinstance(item, dict) else "",
            "status": "complete",
            "completed": size,
            "total": size,
            "speed": 0,
            "connections": 8,
            "eta": 0,
            "error": "",
        })
        uploads.append(make_upload_item(name, size, len(parts), part_size))
    reporter.set_downloads(downloads)
    reporter.set_uploads(uploads)
    reporter.publish(stage_text="开始分片上传", message=f"共 {len(items)} 个文件")

    def make_progress_cb(slot):
        def cb(uploaded_parts=0, uploaded_bytes=0, speed=0, elapsed=0, eta=0,
               reset=False, status=None):
            slot["uploaded_parts"] = uploaded_parts
            slot["uploaded_bytes"] = uploaded_bytes
            slot["speed"] = speed
            slot["elapsed"] = elapsed
            slot["eta"] = eta
            if status:
                slot["status"] = status
            elif not reset:
                slot["status"] = "uploading"
            reporter.publish(stage_text=f"分片上传中 · {slot['name']}")
        return cb

    client = PersonalCloudClient(auth)
    results = []
    for idx, item in enumerate(items):
        path = item.get("path") if isinstance(item, dict) else item
        name = item.get("name") if isinstance(item, dict) else None
        slot = uploads[idx]
        if not path or not os.path.isfile(path):
            slot["status"] = "failed"
            slot["error"] = "文件不存在"
            results.append({"name": name or path, "status": "failed", "error": "文件不存在"})
            reporter.publish(stage_text="文件不存在")
            continue
        slot["status"] = "uploading"
        try:
            res = client.upload_file(
                path, name=name, parent_file_id=args.parent_file_id,
                progress_cb=make_progress_cb(slot),
            )
            results.append(res)
            slot["status"] = res["status"] if res["status"] in ("exists", "rapid_upload") else "uploaded"
            slot["uploaded_parts"] = slot["total_parts"]
            slot["uploaded_bytes"] = slot["size"]
            slot["speed"] = 0
            slot["eta"] = 0
            reporter.publish(stage_text=f"已完成 · {slot['name']}")
            print(f"[OK] {res['name']} ({res['size']} bytes, {res['status']})", flush=True)
        except Exception as exc:
            slot["status"] = "failed"
            slot["error"] = str(exc)
            results.append({"name": name or os.path.basename(path), "status": "failed", "error": str(exc)})
            reporter.publish(stage_text=f"上传失败 · {slot['name']}")
            print(f"[FAIL] {name or os.path.basename(path)}: {exc}", file=sys.stderr, flush=True)

    report_path = os.path.join(os.path.dirname(os.path.abspath(args.manifest)), "upload-report.json")
    with open(report_path, "w", encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=2)
    ok = sum(1 for r in results if r["status"] != "failed")
    reporter.publish(
        phase="done" if ok == len(results) else "error",
        stage_text="全部完成" if ok == len(results) else "部分失败",
        message=f"上传成功 {ok}/{len(results)}",
    )
    reporter.close()
    print(f"上传完成: 成功 {ok}/{len(results)}，报告: {report_path}", flush=True)
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
