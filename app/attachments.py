import hashlib
import os
import re
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from .network import GuardedClient
from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert

from .db import attachments, now, records
from .errors import Cancelled, NotFound
from .network import NetworkBoundary, ReadBudget, checked_addresses, host_allowed, private_networks_for

TYPES = {
    ".pdf": "application/pdf", ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword", ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".wps": "application/kswps", ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xls": "application/vnd.ms-excel", ".zip": "application/zip", ".7z": "application/x-7z-compressed", ".png": "image/png",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
}
IMAGE_TYPES = frozenset(value for value in TYPES.values() if value.startswith("image/"))
DOCUMENT_SUFFIXES = frozenset(suffix for suffix, mime in TYPES.items() if mime not in IMAGE_TYPES)
GONE_ERRORS = {status: f"附件链接已失效（HTTP {status}）" for status in (404, 410)}
EMPTY_ATTACHMENT = "下载入口返回空文件，未取得附件"
RETRY_DELAYS = {**dict.fromkeys(GONE_ERRORS.values(), timedelta(days=7)), EMPTY_ATTACHMENT: timedelta(days=1)}


@contextmanager
def attachment_read_lease(db, *, timeout=30):
    """Serialize the archive snapshot with cleanup, including other processes."""
    from .store import Conflict

    lock_path = db.path.with_name(db.path.name + ".attachments.lock")
    deadline = time.monotonic() + timeout
    with lock_path.open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            def acquire():
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            lock_file.seek(0)
            try:
                acquire()
                break
            except (BlockingIOError, PermissionError, OSError) as exc:
                if time.monotonic() >= deadline:
                    raise Conflict("正在归档或清理原件，请等待结束后重试") from exc
                time.sleep(0.1)
        yield


@dataclass(frozen=True)
class Original:
    role: str
    url: str
    filename: str = ""
    content: bytes | None = None
    fetchable: bool = True
    expected_sha256: str | None = None
    identity_url: str = ""


def clean_filename(value):
    name = re.split(r"[/\\]", str(value))[-1]
    if re.fullmatch(r"\.[A-Za-z0-9]{1,15}", name.strip()):
        return "原件" + name.strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if re.match(r"(?i)^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", name):
        name = "_" + name
    stem, ext = os.path.splitext(name)
    return stem[:120] + ext[:15] if stem else "原件"


def record_exists(conn, kind, record_id):
    if conn.scalar(select(records[kind].c.id).where(records[kind].c.id == record_id)) is None:
        raise NotFound("记录不存在")


def original_path(db, relative):
    if not relative:
        return None
    root = db.attachment_root.resolve()
    path = (root / relative).resolve()
    return path if path.is_relative_to(root) and path.is_file() else None


def fill_paper_pdf_name(conn, record_id, filename):
    if not filename or not filename.lower().endswith(".pdf"):
        return False
    table = records["papers"]
    row = conn.execute(select(table.c["values"], table.c.locked_fields)
                       .where(table.c.id == record_id)).one_or_none()
    if row is None:
        return False
    values, locked = row
    field = "原始文件名"
    if values.get(field) or field in locked:
        return False
    conn.execute(update(table).where(table.c.id == record_id)
                 .values(values=values | {field: filename}, updated_at=now()))
    return True


def check_signature(mime, prefix):
    if mime == "application/pdf":
        return b"%PDF-" in prefix[:1024]
    if mime in ("application/msword", "application/vnd.ms-excel", TYPES[".wps"]):
        return prefix.startswith(bytes.fromhex("D0CF11E0A1B11AE1"))
    if mime == "application/x-7z-compressed":
        return prefix.startswith(b"7z\xbc\xaf\x27\x1c")
    if mime == "image/png":
        return prefix.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/jpeg":
        return prefix.startswith(b"\xff\xd8\xff")
    if mime == "image/gif":
        return prefix.startswith((b"GIF87a", b"GIF89a"))
    if mime == "image/webp":
        return prefix.startswith(b"RIFF") and prefix[8:12] == b"WEBP"
    return prefix.startswith((b"PK\x03\x04", b"PK\x05\x06"))


def archive_matches(path, stored_sha256, expected_sha256=None):
    if path is None or not stored_sha256 or (expected_sha256 and stored_sha256 != expected_sha256):
        return False
    try:
        digest = hashlib.sha256()
        with path.open("rb") as file:
            for chunk in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest() == stored_sha256
    except OSError:
        return False


def store_content(db, chunks, mime, *, html=False, expected_sha256=None):
    root = db.attachment_root
    root.mkdir(parents=True, exist_ok=True)
    limit = db.config["attachments"]["max_bytes"]
    prefix, size, sha256 = bytearray(), 0, hashlib.sha256()
    with NamedTemporaryFile(dir=root, suffix=".part", delete=False) as temp:
        temp_path = Path(temp.name)
        try:
            for chunk in chunks:
                size += len(chunk)
                if size > limit:
                    raise ValueError("原件超过单文件大小上限")
                if len(prefix) < 1024:
                    prefix.extend(chunk[:1024 - len(prefix)])
                sha256.update(chunk)
                temp.write(chunk)
        except BaseException:
            temp.close()
            temp_path.unlink(missing_ok=True)
            raise
    try:
        if not size or not html and not check_signature(mime, prefix):
            raise ValueError("文件实际内容与支持的文件格式不符")
        digest = sha256.hexdigest()
        if expected_sha256 and digest != expected_sha256:
            raise ValueError("公开副本的 SHA-256 与已核对的文件不一致")
        relative = f"blobs/{digest[:2]}/{digest}"
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if not archive_matches(target, digest):
            os.replace(temp_path, target)
        return dict(relative_path=relative, size_bytes=size, sha256=digest, mime_type=mime, fetched_at=now())
    finally:
        temp_path.unlink(missing_ok=True)


def register_original(db, kind, record_id, original, context, *, created_at=None):
    with attachment_read_lease(db):
        return _register_original(db, kind, record_id, original, context, created_at=created_at)


def _register_original(db, kind, record_id, original, context, *, created_at=None):
    url = original.url
    path = unquote(urlsplit(url).path)
    filename = clean_filename(original.filename or path or "原件")
    identity = f"{original.role}:{original.identity_url or url}"
    table = records[kind]
    with db.write() as conn:
        context.active(conn)
        current = conn.scalar(select(table.c.created_at).where(table.c.id == record_id))
        if current is None or created_at is not None and current != created_at:
            return
        created_at = current
        stmt = insert(attachments).values(kind=kind, record_id=record_id, identity=identity, role=original.role,
            source_url=url, filename=filename, fetch_status="link_only")
        conn.execute(stmt.on_conflict_do_nothing())
        row = conn.execute(select(attachments).where(attachments.c.kind == kind,
            attachments.c.record_id == record_id, attachments.c.identity == identity)).mappings().one()
    # A replay may otherwise write hundreds of MB of identical WeChat HTML to temporary files.
    if (kind == "policies" and original.role == "page_html" and original.identity_url
            and original.content and context.options.get("replay_cache")
            and row["fetch_status"] == "downloaded" and not row["error_message"]
            and row["source_url"] == url and row["filename"] == filename
            and hashlib.sha256(original.content).hexdigest() == row["sha256"]
            and archive_matches(original_path(db, row["relative_path"]), row["sha256"])):
        return
    if original.content is None and (not original.fetchable or not context.options.get("download_attachments")):
        return
    download = original
    expected_sha256 = original.expected_sha256
    if original.role == "policy_attachment" and original.content is None:
        mirrors = db.config.get("sources", {}).get(context.source_id, {}).get("attachment_mirrors", {})
        if mirror := mirrors.get(url):
            expected_sha256 = expected_sha256 or mirror["sha256"]
            # Only this configured URL, with its pinned digest, can use a host outside the normal list.
            download = replace(original, url=mirror["url"], expected_sha256=mirror["sha256"])
        delay = RETRY_DELAYS.get(row["error_message"])
        if (delay and not expected_sha256 and not context.options.get("download_cached_attachments")
                and row["fetch_status"] == "failed"
                and (row["fetched_at"] or "") > (datetime.now(timezone.utc) - delay).isoformat()):
            return

    def usable_copy(item):
        if item["fetch_status"] not in {"manual", "downloaded"}:
            return False
        path = original_path(db, item["relative_path"])
        if kind == "policies" or expected_sha256:
            return archive_matches(path, item["sha256"], expected_sha256)
        return path is not None

    if original.content is None and usable_copy(row):
        return
    try:
        if original.content is not None:
            meta = store_content(db, [original.content], "text/html", html=True)
        else:
            mirror_check = {"expected_sha256": expected_sha256} if expected_sha256 else {}
            meta, filename = fetch_original(db, download, filename, context, **mirror_check)
        updated = meta | {"filename": filename, "source_url": download.url, "fetch_status": "downloaded", "error_message": None}
    except Cancelled:
        raise
    except LinkOnly as exc:
        updated = {"fetch_status": "link_only", "error_message": str(exc)}
    except (ValueError, OSError, httpx.HTTPError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else f"获取失败（{type(exc).__name__}）"
        updated = {"fetch_status": "failed", "error_message": message[:240]}
        if original.role == "policy_attachment" and message in RETRY_DELAYS:
            updated["fetched_at"] = now()
        context.log("warning", f"原件 {filename}：{message[:240]}", download.url)
    with db.write() as conn:
        context.active(conn)
        if updated["fetch_status"] != "downloaded":
            # A failed refresh (including a concurrent one) must keep the last usable copy exportable.
            current = conn.execute(select(attachments.c.relative_path, attachments.c.fetch_status, attachments.c.sha256)
                                   .where(attachments.c.id == row["id"])).mappings().one_or_none()
            if current and usable_copy(current):
                updated = {"error_message": f"本次刷新未成功，保留上次归档。{updated['error_message']}"}
        saved = conn.execute(update(attachments).where(attachments.c.id == row["id"],
            attachments.c.kind == kind, attachments.c.record_id == record_id, attachments.c.identity == identity,
            select(table.c.id).where(table.c.id == record_id, table.c.created_at == created_at).exists()).values(**updated))
        if (saved.rowcount and kind == "papers" and original.role == "source_pdf"
                and updated.get("mime_type") == "application/pdf"):
            fill_paper_pdf_name(conn, record_id, filename)


class LinkOnly(Exception):
    pass


class RetryableOriginal(ValueError):
    def __init__(self, response):
        super().__init__(f"HTTP {response.status_code}")
        after = response.headers.get("Retry-After", "")
        self.retry_after = int(after) if after.isdigit() else 0


def fetch_original(db, original, filename, context, *, expected_sha256=None):
    config = db.config["attachments"]
    http = db.config["http"]
    hosts = config.get("source_hosts", {}).get(context.source_id)
    if hosts is None:
        hosts = config["park_hosts"] if context.source_id == "ecnu_science_park" else config["paper_hosts"]
    with GuardedClient(timeout=http["timeout_seconds"], trust_env=False,
                       limits=httpx.Limits(max_keepalive_connections=0),
                      headers={"User-Agent": http["user_agent"], "Accept-Encoding": "identity"}) as client:
        for attempt in range(3):
            try:
                return fetch_original_attempt(client, db, original, filename, context, hosts, expected_sha256)
            except (httpx.TransportError, RetryableOriginal) as exc:
                retry_after = getattr(exc, "retry_after", 0)
                if attempt == 2 or retry_after > 60:
                    raise
                context.log("warning", f"原件下载暂时失败，准备第 {attempt + 1} 次重试", original.url)
                context.wait(max(retry_after, http["backoff_seconds"] * 2 ** attempt))


def open_original_response(client, url, target, private_networks, budget=None, idle=18):
    host = target.hostname
    port = target.port or (443 if target.scheme == "https" else 80)
    error = httpx.ConnectError("附件下载域名未返回可用地址")
    try:
        safe_addresses = (budget.blocking(lambda: checked_addresses(host, port, private_networks), host=host) if budget else
                          checked_addresses(host, port, private_networks))
    except NetworkBoundary as exc:
        raise LinkOnly(str(exc)) from None
    for address in safe_addresses:
        # Connect to the checked address while retaining the original hostname for TLS and HTTP.
        request = client.build_request("GET", httpx.URL(url).copy_with(host=str(address)),
                                       headers={"Host": target.netloc},
                                       extensions={"sni_hostname": host} if target.scheme == "https" else {})
        if budget is not None:
            request.extensions["timeout"] = budget.timeout(idle)
        try:
            return budget.send(client, request) if budget is not None else client.send(request, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            error = exc
    raise error


def fetch_original_attempt(client, db, original, filename, context, hosts, expected_sha256=None):
    url = original.url
    # A verified mirror authorizes one exact URL, never its domain or other redirect targets.
    pinned = (original.role == "policy_attachment" and expected_sha256 == original.expected_sha256
              and re.fullmatch("[0-9a-f]{64}", expected_sha256 or ""))
    config = db.config["attachments"]
    idle = db.config["http"]["timeout_seconds"]
    budget = ReadBudget(config.get("total_timeout_seconds", idle * 6), config["max_bytes"],
                        getattr(context, "check_cancelled", None))
    for _ in range(5):
        target = urlsplit(url)
        host = target.hostname or ""
        try:
            port = target.port
        except ValueError as exc:
            raise LinkOnly("下载端口无效") from exc
        if (target.scheme not in {"http", "https"} or target.username is not None or
                port not in (None, 443 if target.scheme == "https" else 80) or
                not (host_allowed(host, hosts) or (pinned and target.scheme == "https" and url == original.url))):
            raise LinkOnly("下载地址不在该来源的自动归档域名范围内")
        networks = private_networks_for(host, config)
        context.asset_wait()
        with closing(open_original_response(client, url, target, networks, budget, idle)) as response:
            if response.is_redirect and response.headers.get("location"):
                url = urljoin(url, response.headers["location"])
                if target.scheme == "https" and urlsplit(url).scheme != "https":
                    raise LinkOnly("不允许降级下载")
                continue
            if response.status_code in {408, 429} or 500 <= response.status_code < 600:
                raise RetryableOriginal(response)
            if not response.is_success:
                if response.status_code in GONE_ERRORS and original.role == "policy_attachment":
                    raise ValueError(GONE_ERRORS[response.status_code])
                raise ValueError(f"HTTP {response.status_code}")
            mime = response.headers.get("content-type", "").split(";")[0].lower().strip()
            expected = TYPES.get(Path(filename).suffix.lower())
            if mime in {"text/html", "application/xhtml+xml"} and original.role == "policy_attachment":
                raise ValueError("下载入口返回网页，未取得附件")
            if (mime in {"application/octet-stream", "binary/octet-stream", ""}
                    or mime == "application/force-download" and original.role == "policy_attachment" and expected_sha256):
                mime = "application/pdf" if original.role == "source_pdf" else expected
            if (mime == "multipart/form-data" and host == "zxkt.mofcom.gov.cn"
                    and target.path == "/portal/news/downloadFile" and expected == "application/pdf"):
                mime = expected  # This endpoint returns raw PDF bytes. store_content checks the signature.
            if mime not in TYPES.values() or original.role == "source_pdf" and mime != "application/pdf":
                raise ValueError("来源未返回支持的文件类型")
            if original.role == "page_image" and mime not in IMAGE_TYPES:
                raise ValueError("来源未返回图片")
            size = response.headers.get("content-length", "")
            if size == "0" and original.role == "policy_attachment":
                raise ValueError(EMPTY_ATTACHMENT)
            if size.isdigit() and int(size) > db.config["attachments"]["max_bytes"]:
                raise ValueError("原件超过单文件大小上限")
            extension = next(ext for ext, value in TYPES.items() if value == mime)
            if expected != mime:
                name = Path(filename).stem if expected else filename
                filename = clean_filename(name + extension)
            return store_content(db, budget.chunks(response), mime, expected_sha256=expected_sha256), filename
    raise ValueError("附件重定向次数过多")


def list_attachments(db, kind, record_id):
    with db.engine.connect() as conn:
        record_exists(conn, kind, record_id)
        return [dict(row) for row in conn.execute(select(attachments).where(
            attachments.c.kind == kind, attachments.c.record_id == record_id).order_by(attachments.c.id)).mappings()]


def upload_original(db, kind, record_id, upload, expected_updated_at=None):
    filename = clean_filename(upload.filename or "")
    mime = TYPES.get(Path(filename).suffix.lower())
    if mime is None:
        raise ValueError("支持 PDF、Word、Excel、WPS、PPTX、ZIP、7z、PNG、JPEG、GIF 和 WebP")
    with attachment_read_lease(db):
        meta = store_content(db, iter(lambda: upload.file.read(65536), b""), mime)
        return _save_upload(db, kind, record_id, filename, meta, expected_updated_at)


def _save_upload(db, kind, record_id, filename, meta, expected_updated_at):
    table = records[kind]
    with db.write() as conn:
        row = conn.execute(select(table.c["values"], table.c.locked_fields, table.c.updated_at)
                           .where(table.c.id == record_id)).one_or_none()
        if row is None:
            raise NotFound("记录不存在")
        if expected_updated_at and row.updated_at != expected_updated_at:
            from .store import Conflict
            raise Conflict("记录已有更新，请重新打开后上传")
        identity = f"manual:{meta['sha256']}"
        if conn.scalar(select(attachments.c.id).where(
                attachments.c.kind == kind, attachments.c.record_id == record_id,
                attachments.c.sha256 == meta["sha256"], attachments.c.fetch_status.in_(("manual", "downloaded"))
        ).limit(1)):
            return True
        stmt = insert(attachments).values(kind=kind, record_id=record_id, identity=identity, role="manual_upload",
            filename=filename, fetch_status="manual", **meta)
        if not conn.execute(stmt.on_conflict_do_nothing()).rowcount:
            return True
        values = dict(row[0])
        field = "原始文件名" if kind in ("papers", "patents") else "政策附件" if kind == "policies" else None
        changed = dict(updated_at=now())
        if field:
            current = (values.get(field) or "").strip() if isinstance(values.get(field), str) else ""
            names = current.split("、") if current and current != "无" else []
            if filename not in names:
                values[field] = "、".join([*names, filename])
                changed.update(values=values, locked_fields=sorted(set(row.locked_fields) | {field}), is_manual_locked=True)
        conn.execute(update(table).where(table.c.id == record_id).values(**changed))
        return False
