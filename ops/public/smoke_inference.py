"""Disposable local worker smoke: actual CUDA/FFmpeg, one short synthetic WAV."""
import argparse
from hashlib import file_digest
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from public_media_runtime import MediaRuntime, gpu_idle
from media import MODEL_SHA256, render
from public_admission import PublicAdmission, PublicPolicy
from public_launch import Settings, check_runtime, disk_snapshot, process_one
from public_store import PublicStore


def main():
    if not __debug__:
        raise SystemExit("Run this validation without Python optimization.")
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("ffmpeg", "ffprobe", "whisper", "model", "sandbox"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--gpu", required=True)
    parser.add_argument("--idle-confirmed", action="store_true")
    args = parser.parse_args()
    if not args.idle_confirmed or not re.fullmatch(r"GPU-[A-Fa-f0-9-]{36}", args.gpu):
        parser.error("require operator-confirmed isolated idle GPU")
    for name in ("ffmpeg", "ffprobe", "whisper", "model", "sandbox"):
        path = getattr(args, name)
        if not path.is_absolute() or not path.is_file():
            parser.error("verified absolute runtime paths are required")
    with args.model.open("rb") as f:
        assert file_digest(f, "sha256").hexdigest() == MODEL_SHA256, "model hash mismatch"
    with tempfile.TemporaryDirectory(prefix="ezra-public-real-smoke-") as tmp:
        root = Path(tmp)
        origin = "https://private-smoke.invalid"
        policy = PublicPolicy()
        config = MediaRuntime(args.ffmpeg, args.ffprobe,
                        args.whisper, args.model, args.sandbox, args.gpu,
                        max_duration=policy.max_duration_seconds, whisper_timeout=30)
        # Direct worker call below starts no socket or listener; this path is unused.
        settings = Settings(root=root, origin=origin, socket_path=root/"unused.sock", proxy_uid=0, media=config, policy=policy)
        check_runtime(settings)
        sample = root/"sample.wav"
        subprocess.run([str(args.ffmpeg), "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "flite=text=the quick brown fox jumps over the lazy dog:voice=slt",
                        "-t", "6", "-ar", "16000", "-ac", "1", str(sample)],
                       stdin=subprocess.DEVNULL, check=True, timeout=12)
        wav = sample.read_bytes()
        assert 1000 < len(wav) < 500_000, "unexpected fixture media"
        admission = PublicAdmission(policy, disk_snapshot=lambda: disk_snapshot(root))
        store = PublicStore(root, time.time, policy, admission)
        with store.connect(write=True) as db:
            admission.set_intake_mode(db, "open")
        owner = "synthetic-smoke-only"
        job_id = store.create_upload(owner, {"filename":"smoke.wav", "size":len(wav),
                     "request_id":str(uuid.uuid4()), "language":"en"})["id"]
        assert store.append_upload(owner, job_id, 0, wav)["offset"] == len(wav)
        assert store.finish_upload(owner, job_id)["job_id"] == job_id
        stop = threading.Event()
        timer = threading.Timer(35, stop.set)
        if not gpu_idle(config):
            raise SystemExit("Smoke stopped: selected GPU is no longer idle.")
        start = time.monotonic()
        try:
            timer.start()
            assert process_one(store, config, stop), "no work processed"
        finally:
            timer.cancel()
        elapsed = time.monotonic() - start
        job = store.get_job(owner, job_id)
        assert job["state"] == "ready", (job["state"], job.get("error"))
        result = job["result"]
        assert result["backend"] == "CUDA" and result["segments"], "no confirmed GPU transcript"
        for form in ("txt", "srt", "vtt"):
            assert "brown fox" in render(result, form).lower(), f"unexpected synthetic {form} export"
        report = store.purge_pending(job_id)
        assert not (store.path(job_id) / "input.media").exists(), f"terminal input remains: {report!r}"
        assert store.delete_job(owner, job_id)
        assert store.get_job(owner, job_id) is None
        print(f"Synthetic WAV → CUDA → TXT/SRT/VTT and purge passed; elapsed {elapsed:.2f}s.")


if __name__ == "__main__":
    main()
