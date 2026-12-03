"""Public development HTTP router. Not an internet-ready service entrypoint."""

from __future__ import annotations

import http.server
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import parse_qs, urlsplit
import uuid

from caption_review import REVIEW_LIMIT, export_caption_name, options_from_query, render_caption
from media import FORMATS, LANGUAGES, export_name, render, source_basename
from public_workspace import WorkspaceUnavailable, cookie_header, read_cookie

JOB = r"([0-9a-f]{32})"
JOB_ROUTE = re.compile(rf"/api/jobs/{JOB}")
UPLOAD_ROUTE = re.compile(rf"/api/uploads/{JOB}")
CAPTIONS = re.compile(rf"/api/jobs/{JOB}/captions")
DOWNLOAD = re.compile(rf"/api/jobs/{JOB}/download/(txt|srt|vtt)")
CAPTION_DOWNLOAD = re.compile(rf"/api/jobs/{JOB}/captions/download/(srt|vtt)")
CANCEL = re.compile(rf"/api/jobs/{JOB}/cancel")
FINISH = re.compile(rf"/api/uploads/{JOB}/finish")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/public.css": ("public.css", "text/css; charset=utf-8"),
    "/public.js": ("public.js", "text/javascript; charset=utf-8"),
    "/model.mjs": ("model.mjs", "text/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/ezra-sparrow.png": ("ezra-sparrow.png", "image/png"),
}
WRITE_METHODS = {"POST", "PUT", "DELETE", "PATCH"}
PUBLIC_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
              "img-src 'self'; media-src blob:; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")


class RequestError(Exception):
    def __init__(self, status, code, **details):
        self.status, self.code, self.details = status, code, details
        super().__init__(code)


def read_body_before_deadline(stream, size, budget_seconds, set_timeout, monotonic=time.monotonic):
    """Read a request body within one wall-time budget, not a per-byte timeout.

    BufferedReader.read1 performs at most one underlying raw read. The timeout
    is reduced before each such read, including when partial progress arrives.
    """
    deadline = monotonic() + budget_seconds
    body = bytearray()
    while len(body) < size:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise RequestError(408, "upload_timeout")
        set_timeout(remaining)
        try:
            block = stream.read1(min(65536, size - len(body)))
        except TimeoutError:
            raise RequestError(408, "upload_timeout") from None
        if monotonic() >= deadline:
            raise RequestError(408, "upload_timeout")
        if not block:
            raise RequestError(400, "upload_interrupted")
        body.extend(block)
    return bytes(body)

def make_production_handler(**_):
    raise RuntimeError("Public production startup not qualified; use the isolated loopback fixture only")


def make_public_handler(*, origin, workspaces, store, policy, asset_root, development=True):
    """Compose the reviewed route set for tests and private loopback development.

    This is not a listener. It cannot itself enable any staging/public ingress.
    Deployers must not wire it to a public listener until the separate launch gates pass.
    """
    site = urlsplit(origin)
    if site.scheme != "https" or not site.hostname or site.username or site.password or (
            site.path or site.query or site.fragment or re.search(r"\s", origin)):
        raise ValueError("public development origin must be an exact HTTPS origin")
    if type(development) is not bool:
        raise ValueError("invalid development flag")
    root = Path(asset_root)
    caps = {
        "languages": sorted(LANGUAGES),
        "allowed_extensions": sorted(FORMATS),
        "closed_captions": bool(policy.get("closed_captions", True)),
        "context_retry": False, "music_retry": False, "overlap_retry": False,
    }
    fields = ("max_upload_bytes", "max_resumable_upload_bytes", "upload_chunk_bytes",
              "max_duration_seconds", "upload_session_ttl_seconds", "result_ttl_seconds",
              "retention_seconds")
    for key in fields:
        value = policy.get(key)
        if type(value) is int and value > 0:
            caps[key] = value
    aliases = {"max_resumable_upload_bytes": "max_upload_bytes",
               "upload_chunk_bytes": "chunk_bytes", "upload_session_ttl_seconds": "partial_idle_seconds",
               "result_ttl_seconds": "result_seconds"}
    for public_key, source in aliases.items():
        value = policy.get(source)
        if public_key not in caps and type(value) is int and value > 0:
            caps[public_key] = value
    chunk_bytes = caps.get("upload_chunk_bytes", 4 * 1024 * 1024)
    max_export_bytes = policy.get("max_export_bytes", 32 * 1024 * 1024)
    body_seconds = policy.get("request_body_seconds", 15)
    if type(body_seconds) not in (int, float) or not math.isfinite(body_seconds) or not 0 < body_seconds <= 60:
        raise ValueError("invalid request body time cap")
    max_inflight_chunks = policy.get("max_inflight_chunks", 4)
    if type(max_inflight_chunks) is not int or max_inflight_chunks <= 0:
        raise ValueError("invalid inflight chunk cap")
    inflight = set()
    inflight_lock = threading.Lock()
    if type(max_export_bytes) is not int or max_export_bytes <= 0:
        raise ValueError("invalid export cap")

    class PublicHandler(http.server.BaseHTTPRequestHandler):
        server_version = "EzraTranscribe"
        sys_version = ""
        timeout = 15

        def version_string(self):
            return self.server_version

        def log_message(self, *_):
            # Paths, query parameters, secrets and filenames are not logs.
            pass

        def _reply(self, status, body=b"", mime="application/json; charset=utf-8", extra=None):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", PUBLIC_CSP)
            if getattr(self, "_generation", None) is not None:
                self.send_header("X-Ezra-Workspace", self._generation)
            if getattr(self, "_cookie", None) is not None:
                self.send_header("Set-Cookie", self._cookie)
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD" and body:
                self.wfile.write(body)

        def send_error(self, code, message=None, explain=None):
            # BaseHTTPRequestHandler emits HTML and request details by default.
            self.close_connection = True
            self._json(code, {"error": "method_not_allowed" if code == 501 else "invalid_request"})

        def _json(self, status, data):
            self._reply(status, json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8"))

        def _body_length(self, maximum, *, empty=False):
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get_all("Transfer-Encoding"):
                raise RequestError(411, "length_required")
            if empty and not lengths:
                return 0
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,12}", lengths[0]):
                raise RequestError(411, "length_required")
            size = int(lengths[0])
            if size > maximum or (not empty and not size):
                raise RequestError(413, "invalid_chunk_size")
            return size

        def _read_body(self, maximum, *, empty=False):
            size = self._body_length(maximum, empty=empty)
            if not size:
                return b""
            original = self.connection.gettimeout()
            try:
                return read_body_before_deadline(
                    self.rfile, size, body_seconds, self.connection.settimeout)
            finally:
                self.connection.settimeout(original)

        def _read_json(self, maximum):
            try:
                value = json.loads(self._read_body(maximum))
            except (ValueError, UnicodeError, RecursionError):
                raise RequestError(400, "invalid_json") from None
            if not isinstance(value, dict):
                raise RequestError(400, "invalid_json")
            return value

        @staticmethod
        def _owned(value):
            if value is None:
                raise RequestError(404, "not_found")
            return value

        @staticmethod
        def _unexpired(row, now):
            deadline = row.get("expires_at")
            if deadline is not None and deadline <= now:
                raise RequestError(404, "not_found")
            return row

        def _download(self, owner, identifier, kind, now, *, caption=False):
            row = self._unexpired(self._owned(store.get_job(owner, identifier)), now)
            if caption:
                filename, draft = self._owned(store.get_caption(owner, identifier, export=True))
                data = render_caption(draft["cues"], kind).encode("utf-8")
                name = export_caption_name(filename, kind, draft["caption_output"])
            else:
                if row.get("mode") == "captions":
                    raise RequestError(409, "caption_export_required")
                if row["state"] != "ready":
                    raise RequestError(409, "not_ready")
                data = render(row["result"], kind).encode("utf-8")
                name = export_name(row["filename"], kind)
            if len(data) > max_export_bytes:
                raise RequestError(413, "export_too_large")
            mime = "text/vtt; charset=utf-8" if kind == "vtt" else "text/plain; charset=utf-8"
            self._reply(200, data, mime, {"Content-Disposition": name})

        def _create_upload(self, owner, query):
            if (set(query) - {"name", "language", "mode", "caption_output", "audio_track"}
                    or any(len(value) != 1 for value in query.values())):
                raise RequestError(400, "invalid_upload_request")
            fname = source_basename(query.get("name", [""])[0])
            if len(fname) > 200 or "." not in fname or fname.rsplit(".", 1)[-1].lower() not in FORMATS:
                raise RequestError(415, "unsupported_format")
            language = query.get("language", ["auto"])[0]
            if language not in LANGUAGES:
                raise RequestError(400, "unsupported_language")
            caption = options_from_query(query)
            if caption and not caps["closed_captions"]:
                raise RequestError(404, "not_found")
            data = self._read_json(1024)
            if set(data) != {"size", "request_id"} or type(data["size"]) is not int or data["size"] <= 0:
                raise RequestError(400, "invalid_upload_request")
            if not isinstance(data["request_id"], str):
                raise RequestError(400, "invalid_idempotency_key")
            try:
                request_id = str(uuid.UUID(data["request_id"]))
            except (ValueError, AttributeError):
                raise RequestError(400, "invalid_idempotency_key") from None
            response = self._owned(store.create_upload(owner, {
                "filename": fname, "language": language, "caption": caption,
                "size": data["size"], "request_id": request_id}))
            status, value = response if isinstance(response, tuple) else (201, response)
            return self._json(status, value)

        def _handle(self):
            self.close_connection = True
            self._cookie = self._generation = None
            try:
                self._route()
            except (ConnectionError, TimeoutError):
                # No second reply after client has disconnected.
                return
            except (WorkspaceUnavailable, sqlite3.Error):
                logging.warning("public_data_unavailable")
                self._json(503, {"error": "storage_unavailable"})
            except Exception as exc:
                status, code = getattr(exc, "status", None), getattr(exc, "code", None)
                if isinstance(status, int) and 400 <= status <= 599 and isinstance(code, str):
                    if status in {404, 410}:
                        self._json(404, {"error": "not_found"})
                    else:
                        details = getattr(exc, "details", None)
                        if not isinstance(details, dict):
                            details = getattr(exc, "payload", {})
                        retry_after = getattr(exc, "retry_after", details.get("retry_after"))
                        if type(retry_after) is int and retry_after >= 0:
                            self._reply(status, json.dumps({**details, "error": code, "retry_after": retry_after}).encode("utf-8"),
                                        extra={"Retry-After": str(retry_after)})
                        else:
                            self._json(status, {**details, "error": code})
                else:
                    # Avoid embedding exception text in logs or replies.
                    logging.error("public_request_failed")
                    self._json(503, {"error": "storage_unavailable"})

        def _route(self):
            target_text = self.requestline.split()[1]
            if (not target_text.startswith("/") or target_text.startswith("//")
                    or "#" in target_text):
                raise RequestError(404, "not_found")
            hosts = self.headers.get_all("Host", [])
            allowed_hosts = {site.netloc.lower()}
            local = self.server.server_address
            if development and isinstance(local, tuple) and local[0] == "127.0.0.1":
                allowed_hosts.update({f"127.0.0.1:{local[1]}", f"localhost:{local[1]}"})
            if len(hosts) != 1 or hosts[0].lower() not in allowed_hosts:
                raise RequestError(400, "host_required")
            target = urlsplit(target_text)
            path, method = target.path, self.command
            if method == "GET" and path in STATIC:
                name, mime = STATIC[path]
                try:
                    path_obj = root / name
                    if path in {"/favicon.svg", "/ezra-sparrow.png"} and not path_obj.is_file():
                        path_obj = root.parent / name
                    data = path_obj.read_bytes()
                except FileNotFoundError:
                    raise RequestError(404, "not_found") from None
                return self._reply(200, data, mime)
            if method in WRITE_METHODS and (self.headers.get_all("Origin") != [origin] or
                    self.headers.get_all("X-Ezra-Write") != ["1"]):
                raise RequestError(403, "origin_required")

            token = read_cookie(self.headers)
            if path == "/api/workspace" and method == "POST":
                # Workspace creation is a header-only request. Never consume a body.
                self._body_length(0, empty=True)
                workspace, fresh = workspaces.bootstrap(token)
                if fresh is not None:
                    self._cookie = cookie_header(fresh, workspaces.ttl_seconds)
                elif workspaces.refresh(workspace):
                    self._cookie = cookie_header(token, workspaces.ttl_seconds)
                return self._json(201 if fresh is not None else 200, {
                    "generation": workspace.generation, "server_now": workspaces.now()})

            workspace = workspaces.resolve(token)
            if workspace is None:
                raise RequestError(401, "workspace_required")
            if path == "/api/workspace" and method == "GET":
                return self._json(200, {"generation": workspace.generation, "server_now": workspaces.now()})

            owner = workspace.id
            if method == "GET" and (match := DOWNLOAD.fullmatch(path)):
                return self._download(owner, *match.groups(), workspaces.now())
            if method == "GET" and caps["closed_captions"] and (match := CAPTION_DOWNLOAD.fullmatch(path)):
                return self._download(owner, *match.groups(), workspaces.now(), caption=True)
            if self.headers.get_all("X-Ezra-Workspace") != [workspace.generation]:
                raise RequestError(409, "workspace_changed")
            self._generation = workspace.generation
            now = workspaces.now()
            if workspaces.refresh(workspace):
                self._cookie = cookie_header(token, workspaces.ttl_seconds)

            if method == "GET" and path == "/api/jobs":
                jobs = [row for row in store.list_jobs(owner)
                        if row.get("expires_at") is None or row["expires_at"] > now]
                intake_status = getattr(store, "intake_status", None)
                intake = intake_status() if callable(intake_status) else {"mode": "open", "drain_until": None}
                return self._json(200, {**caps, "jobs": jobs, "server_now": now, "intake": intake})
            if method == "POST" and path == "/api/uploads":
                try:
                    query = parse_qs(target.query, keep_blank_values=True, max_num_fields=12)
                except ValueError:
                    raise RequestError(400, "invalid_upload_request") from None
                return self._create_upload(owner, query)
            if match := UPLOAD_ROUTE.fullmatch(path):
                identifier = match[1]
                if method == "GET":
                    row = self._unexpired(self._owned(store.get_upload(owner, identifier)), now)
                    return self._json(200, row)
                if method == "PATCH":
                    self._unexpired(self._owned(store.get_upload(owner, identifier)), now)
                    offsets = self.headers.get_all("Upload-Offset", [])
                    if len(offsets) != 1 or not re.fullmatch(r"[0-9]{1,12}", offsets[0]):
                        raise RequestError(400, "invalid_upload_offset")
                    self._body_length(chunk_bytes)
                    with inflight_lock:
                        if identifier in inflight or len(inflight) >= max_inflight_chunks:
                            raise RequestError(429, "upload_busy", retry_after=2)
                        inflight.add(identifier)
                    try:
                        ahead = getattr(store, "prepare_append", None)
                        if ahead is not None:
                            self._owned(ahead(owner, identifier, int(offsets[0])))
                        elif not development:
                            raise RequestError(503, "storage_unavailable")
                        body = self._read_body(chunk_bytes)
                        result = self._owned(store.append_upload(owner, identifier, int(offsets[0]), body))
                    finally:
                        with inflight_lock:
                            inflight.remove(identifier)
                    return self._json(200, result)
                if method == "DELETE":
                    self._read_body(0, empty=True)
                    deleted = store.delete_upload(owner, identifier)
                    if deleted is False:
                        raise RequestError(409, "upload_already_finalized")
                    # Aborts return True or raise the authoritative store error.
                    self._owned(deleted)
                    return self._reply(204)
            if method == "POST" and (match := FINISH.fullmatch(path)):
                self._read_body(0, empty=True)
                result = self._owned(store.finish_upload(owner, match[1]))
                return self._json(202, result)
            if caps["closed_captions"] and (match := CAPTIONS.fullmatch(path)):
                self._unexpired(self._owned(store.get_job(owner, match[1])), now)
                if method == "GET":
                    _, draft = self._owned(store.get_caption(owner, match[1]))
                    return self._json(200, draft)
                if method == "PUT":
                    return self._json(200, self._owned(store.save_caption(owner, match[1], self._read_json(REVIEW_LIMIT))))
            if method == "POST" and (match := CANCEL.fullmatch(path)):
                self._read_body(0, empty=True)
                self._unexpired(self._owned(store.get_job(owner, match[1])), now)
                result = self._owned(store.cancel_job(owner, match[1]))
                return self._json(200, {"state": result["state"] if isinstance(result, dict) else result})
            if match := JOB_ROUTE.fullmatch(path):
                if method == "GET":
                    row = self._unexpired(self._owned(store.get_job(owner, match[1])), now)
                    return self._json(200, row)
                if method == "DELETE":
                    self._read_body(0, empty=True)
                    self._unexpired(self._owned(store.get_job(owner, match[1])), now)
                    deleted = self._owned(store.delete_job(owner, match[1]))
                    if not deleted:
                        raise RequestError(409, "cancel_first")
                    return self._reply(204)
            raise RequestError(404, "not_found")

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

    return PublicHandler
