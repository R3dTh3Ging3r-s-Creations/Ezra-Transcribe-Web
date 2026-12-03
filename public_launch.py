"""Public candidate: separate config, socket, storage and worker. No owner fallback."""
import argparse
from contextlib import contextmanager
from dataclasses import dataclass, fields
import http.server
import hashlib
import logging
import os
import re
import shutil
import signal
import socket
import socketserver
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from public_media_runtime import MediaRuntime, gpu_idle
from captions_media import build_caption_result
from media import JobCanceled, MediaError, MODEL_SHA256, extract, transcribe
from public_admission import PublicAdmission, PublicPolicy
from public_http import make_public_handler
from public_retention import CleanupDispatcher, RetentionPolicy, TrustedClock, ClockUnavailable
from public_store import PublicStore
from public_workspace import WorkspaceStore


MARKER = ".ezra-public-root"


@dataclass(frozen=True)
class Settings:
    root: Path
    origin: str
    socket_path: Path
    proxy_uid: int
    media: MediaRuntime
    policy: PublicPolicy


def validate_marker(root):
    root = Path(root)
    marker = root / MARKER
    if (not root.is_absolute() or root.is_symlink() or root.resolve() != root or marker.is_symlink()
            or not marker.is_file() or marker.read_bytes() != b"ezra-public-v1\n"
            or (root / "jobs.sqlite3").exists()):
        raise ValueError("dedicated public root marker required")
    if os.name == "posix" and (root.stat().st_uid != os.getuid() or stat.S_IMODE(root.stat().st_mode) & 0o077):
        raise ValueError("public data root must be private to the service account")


def load_policy(env):
    values = {}
    for field in fields(PublicPolicy):
        name = "EZRA_PUBLIC_" + field.name.upper()
        if name not in env:
            continue
        raw = env[name]
        if not re.fullmatch(r"[0-9]{1,14}",raw):
            raise ValueError("invalid public policy: " + name)
        values[field.name] = int(raw)
    return PublicPolicy(**values)

def load_settings(env):
    def required(key):
        value = env.get("EZRA_PUBLIC_" + key, "")
        if not value:
            raise ValueError("missing public configuration: " + key)
        return value
    origin = required("ORIGIN")
    site = urlsplit(origin)
    if (site.scheme != "https" or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", site.netloc)
            or site.path or site.fragment or site.query):
        raise ValueError("exact dedicated HTTPS origin required")
    root = Path(required("DATA"))
    validate_marker(root)
    sock = Path(required("SOCKET"))
    if (sock.parent != Path("/run/ezra-transcribe-public") or sock.name != "http.sock"
            or root == sock.parent or sock.is_symlink()):
        raise ValueError("dedicated public socket required")
    uid = int(required("PROXY_UID"))
    if uid < 0:
        raise ValueError("invalid trusted ingress peer")

    def file(key):
        p = Path(required(key))
        if not p.is_absolute() or not p.is_file():
            raise ValueError("missing public media runtime: " + key)
        if key != "MODEL" and not os.access(p, os.X_OK):
            raise ValueError("non-executable public media runtime: " + key)
        return p

    gpu = required("GPU_UUID")
    if not re.fullmatch(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", gpu):
        raise ValueError("invalid public GPU UUID")
    model = file("MODEL")
    with model.open("rb") as src:
        if hashlib.file_digest(src, "sha256").hexdigest() != MODEL_SHA256:
            raise ValueError("public model digest does not match pinned model")
    policy = load_policy(env)
    media = MediaRuntime(file("FFMPEG"),
                   file("FFPROBE"), file("WHISPER"), model, file("MEDIA_SANDBOX"), gpu,
                   max_duration=policy.max_duration_seconds, whisper_timeout=policy.run_seconds)
    return Settings(root, origin, sock, uid, media, policy)


class SyncProbe:
    def __init__(self):
        self.last, self.ok = float("-inf"), False

    def __call__(self):
        now = time.monotonic()
        if now - self.last >= 10:
            self.last = now
            try:
                r = subprocess.run(["/usr/bin/timedatectl","show","--property=NTPSynchronized","--value"],
                                   capture_output=True,timeout=2,check=True)
                self.ok = r.stdout.strip() == b"yes"
            except (OSError, subprocess.SubprocessError):
                self.ok = False
        return self.ok


def floor_clock(root):
    path = root / "time.sqlite3"
    if path.is_symlink():
        raise ValueError("unsafe time storage")
    @contextmanager
    def db_open():
        db = sqlite3.connect(path, timeout=3)
        try:
            with db:
                yield db
        finally:
            db.close()
    with db_open() as db:
        db.execute("CREATE TABLE IF NOT EXISTS clock_floor(id INTEGER PRIMARY KEY, utc REAL)")
    def read():
        with db_open() as db:
            row = db.execute("SELECT utc FROM clock_floor WHERE id=1").fetchone()
            return row[0] if row else None
    def save(utc):
        with db_open() as db:
            db.execute("INSERT INTO clock_floor VALUES(1,?) ON CONFLICT(id) DO UPDATE SET utc=MAX(utc,excluded.utc)", (utc,))
    return TrustedClock(is_synchronized=SyncProbe(),read_floor=read,save_floor=save)


def process_one(store, config, stop):
    if not store.has_queued():
        return False
    if not gpu_idle(config):
        store.expire_waiting()
        return False
    job = store.claim()
    if not job:
        return False
    uid, attempt = job["id"], job["attempt"]
    def canceled():
        return stop.is_set() or store.canceled(uid,attempt)
    try:
        path = store.path(uid)
        settings = job["caption"]
        duration = extract(config,path,job["filename"],canceled,audio_track=settings["audio_track"] if settings else 0)
        if not store.mark_transcribing(uid,attempt):
            raise JobCanceled()
        while not gpu_idle(config):
            if canceled() or stop.wait(2):
                raise JobCanceled()
        if settings:
            result = build_caption_result(config,path,duration,settings["output"],canceled)
        else:
            result = transcribe(config,path,duration,job["language"],canceled)
        result["duration_ms"] = duration
        store.finish(uid,attempt,"ready",result=result)
    except JobCanceled:
        store.finish(uid,attempt,"interrupted" if stop.is_set() else "canceled")
    except MediaError as exc:
        public_reasons={"no_audio","invalid_media","duration_limit","audio_track_unavailable","caption_limit_exceeded","low_space","processing_timeout"}
        reason=str(exc)
        store.finish(uid,attempt,"failed",reason if reason in public_reasons else "media_processing_failed")
    except (OSError,subprocess.SubprocessError):
        store.finish(uid,attempt,"failed","runtime_unavailable")
    return True


def capabilities(policy):
    return {"max_upload_bytes":policy.max_upload_bytes, "max_resumable_upload_bytes":policy.max_upload_bytes,
            "upload_chunk_bytes":policy.chunk_bytes, "max_duration_seconds":policy.max_duration_seconds,
            "upload_session_ttl_seconds":policy.partial_idle_seconds, "result_ttl_seconds":policy.result_seconds,
            "closed_captions":True}


def handler(root, origin, now, policy, admission):
    store = PublicStore(root,now,policy,admission)
    sessions = WorkspaceStore(store.db, now, policy.guest_idle_seconds)
    return store,make_public_handler(origin=origin,workspaces=sessions,store=store,
                                     policy=capabilities(policy),asset_root=Path(__file__).parent/"public_web",development=(origin.startswith("https://127.0.0.1:")))


def disk_snapshot(root):
    info = shutil.disk_usage(root)
    return info.total,info.free


def check_runtime(settings):
    if not hasattr(socket, "SO_PEERCRED") or os.name != "posix" or os.getuid() == 0:
        raise ValueError("run the public service as its dedicated Linux account")
    with tempfile.TemporaryDirectory(dir=settings.root) as scratch:
        # Verify the approved wrapper can launch the pinned probe in the job sandbox.
        from media import sandbox
        args = sandbox(settings.media,Path(scratch))
        subprocess.run([*args, str(settings.media.ffprobe), "-version"],
                       capture_output=True,check=True,timeout=5)
    gpu_idle(settings.media)
    floor_clock(settings.root).now_utc()


class ProxyServer(getattr(socketserver,"ThreadingUnixStreamServer",socketserver.ThreadingTCPServer)):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, address, handler_class, proxy_uid):
        self.proxy_uid = proxy_uid
        self.slots = threading.BoundedSemaphore(12)
        super().__init__(address, handler_class)

    def verify_request(self, request, _):
        import struct
        _, uid, _gid = struct.unpack("3i", request.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        return uid == self.proxy_uid

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request,address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request,address)
        finally:
            self.slots.release()


def run_worker(store,config,stop,worker_failed,retry_seconds=2):
    interrupted = False
    while not stop.is_set():
        try:
            if interrupted:
                store.recover()
                interrupted = False
            if not process_one(store,config,stop):
                stop.wait(retry_seconds)
        except ClockUnavailable:
            # A canceled child is reaped before the next attempt can be claimed.
            interrupted = True
            stop.wait(retry_seconds)
        except Exception:
            logging.error("public_worker_failed")
            worker_failed.set()
            stop.set()


def run_service(settings, *, wrap_routes=None):
    import fcntl
    check_runtime(settings)
    lockpath = settings.root / "worker.lock"
    with os.fdopen(os.open(lockpath,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600),"r+") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        clock, policy, stop = floor_clock(settings.root), settings.policy, threading.Event()
        admission = PublicAdmission(policy,clock=clock.now_utc,disk_snapshot=lambda:disk_snapshot(settings.root))
        store, routes = handler(settings.root,settings.origin,clock.now_utc,policy,admission)
        if wrap_routes is not None:
            routes = wrap_routes(routes)
        store.recover()
        def report(r):
            if r["status"] != "ok":
                logging.warning("public_cleanup_state=%s",r["status"])
        cleanup = CleanupDispatcher(store,clock,RetentionPolicy(partial_idle_seconds=policy.partial_idle_seconds,
                   partial_max_seconds=policy.partial_absolute_seconds,result_ttl_seconds=policy.result_seconds),report=report)
        cleanup.run_once()
        store.intake_hold = lambda: cleanup.hold_intake
        worker_failed = threading.Event()
        for sig in (signal.SIGINT,signal.SIGTERM):
            signal.signal(sig,lambda *_:stop.set())
        sock = settings.socket_path
        if sock.exists():
            if not stat.S_ISSOCK(sock.lstat().st_mode) or sock.stat().st_uid != os.getuid():
                raise ValueError("unexpected public socket path")
            sock.unlink()
        worker = threading.Thread(target=run_worker,args=(store,settings.media,stop,worker_failed),daemon=True)
        janitor = threading.Thread(target=cleanup.serve,args=(stop,),daemon=True)
        try:
            with ProxyServer(str(sock),routes,settings.proxy_uid) as server:
                sock.chmod(0o660)
                server.timeout = 1
                worker.start()
                janitor.start()
                while not stop.is_set():
                    server.handle_request()
        finally:
            stop.set()
            if worker.is_alive():
                worker.join(timeout=20)
            if sock.is_socket():
                sock.unlink()
        if worker_failed.is_set():
            raise RuntimeError("isolated public worker failed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check",action="store_true")
    parser.add_argument("--fixture",action="store_true")
    parser.add_argument("--port",type=int,default=8787)
    parser.add_argument("--fixture-cert")
    parser.add_argument("--fixture-key")
    parser.add_argument("--fixture-result",action="store_true")
    args = parser.parse_args()
    if args.fixture_result and not args.fixture:
        parser.error("fixture results require the disposable fixture")
    if args.fixture:
        if args.check:
            parser.error("fixture does not qualify the real runtime")
        with tempfile.TemporaryDirectory(prefix="ezra-public-test-") as tmp:
            root,policy=Path(tmp),PublicPolicy()
            admission=PublicAdmission(policy,disk_snapshot=lambda:(500*2**30,400*2**30))
            store,routes=handler(root,f"https://127.0.0.1:{args.port}",time.time,policy,admission)
            with store.connect(write=True) as db:
                admission.set_intake_mode(db,"open")
            stop = threading.Event()
            def fixture_worker():
                while not stop.wait(0.25):
                    job = store.claim()
                    if not job:
                        continue
                    # Deliberately canned content: never describe this as inference.
                    result = {"duration_ms":1500,"language":"en",
                              "segments":[{"start_ms":0,"end_ms":1200,"text":"Synthetic browser fixture."}]}
                    if job["caption"]:
                        result["caption_cues"] = [{"id":"fixture","start":0,"end":1200,"kind":"speech",
                           "source":"Synthetic browser fixture.","language":"en","speaker":"","flags":[]}]
                    store.finish(job["id"],job["attempt"],"ready",result=result)
            fixture_thread = threading.Thread(target=fixture_worker,daemon=True) if args.fixture_result else None
            try:
                with http.server.ThreadingHTTPServer(("127.0.0.1",args.port),routes) as server:
                    if args.fixture_cert or args.fixture_key:
                        import ssl
                        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                        context.load_cert_chain(args.fixture_cert,args.fixture_key)
                        server.socket = context.wrap_socket(server.socket,server_side=True)
                    if fixture_thread:
                        fixture_thread.start()
                    server.serve_forever()
            finally:
                stop.set()
                if fixture_thread and fixture_thread.is_alive():
                    fixture_thread.join(timeout=3)
        return
    settings = load_settings(os.environ)
    if args.check:
        check_runtime(settings)
        print("Public prerequisites checked; no model inference or listener was started.")
    else:
        run_service(settings)


if __name__ == "__main__":
    main()
