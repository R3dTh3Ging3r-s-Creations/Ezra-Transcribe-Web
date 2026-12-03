"""Strict adapters for local media and inference, plus canonical transcript exports."""
import hashlib
import html
import json
import math
import os
import re
import shutil
import signal
import subprocess
import time
import struct
import unicodedata
import urllib.parse
import wave
from decimal import Decimal, InvalidOperation
from pathlib import Path

MODEL_NAME = "whisper-small-multilingual"
MODEL_SHA256 = "1be3a9b2063867b937e64e2ec7483364a79917e157fa98c5d94b5c1fffea987b"
LANGUAGES = set(("auto en zh de es ru ko fr ja pt tr pl ca nl ar sv it id hi fi vi he uk el ms "
                 "cs ro da hu ta no th ur hr bg lt la mi ml cy sk te fa lv bn sr az sl kn et mk br "
                 "eu is hy ne mn bs kk sq sw gl mr pa si km sn yo so af oc ka be tg sd gu am yi lo "
                 "uz fo ht ps tk nn mt sa lb my bo tl mg as tt haw ln ha ba jw su yue").split())
FORMATS = {"mp4": "mov", "mov": "mov", "mkv": "matroska", "webm": "matroska",
           "wav": "wav", "mp3": "mp3", "flac": "flac", "m4a": "mov",
           "aac": "aac", "ogg": "ogg", "opus": "ogg"}
CHUNK_MS = 600_000
CHECKPOINT_MAX = 16 * 2**20
RATE = 16_000
CHECKPOINT_VERSION = 3
PAD_FILE = "timeline-pad-ms"
FINAL_PADDING_MS = 2000
INTERNAL_CHUNK_PADDING_MS = 4000

class MediaError(Exception):
    pass

class JobCanceled(Exception):
    pass

def canonical(payload, duration_ms, *, internal_chunk=False, caption_source=False):
    try:
        language = payload["result"]["language"]
        data = payload["transcription"]
        if not isinstance(language, str) or language not in LANGUAGES - {"auto"} or not isinstance(data, list):
            raise ValueError()
        # Pinned CLI can emit only its blank marker across a padded frame.
        # Ignore marker times, not malformed structure or any spoken rows.
        if caption_source and data and all(
                isinstance(row, dict) and isinstance(row.get("text"), str)
                and row["text"].strip() == "[BLANK_AUDIO]"
                and isinstance(row.get("offsets"), dict)
                and type(row["offsets"].get("from")) is int and type(row["offsets"].get("to")) is int
                and 0 <= row["offsets"]["from"] < row["offsets"]["to"]
                for row in data):
            data = []
        previous = 0
        segments = []
        for index, item in enumerate(data):
            start, end = item["offsets"]["from"], item["offsets"]["to"]
            text = item["text"]
            # The pinned Whisper CLI can timestamp the final cue inside
            # its padded decode window past EOF. Allow only bounded final-cue
            # padding, and export against the true decoded WAV duration.
            # Internal movie cuts may end inside the model's padded
            # decoding frame. Extend only the final, intersecting cue’s
            # tolerance for those cuts (observed 3120 ms beyond PCM).
            padding = INTERNAL_CHUNK_PADDING_MS if internal_chunk else FINAL_PADDING_MS
            end_limit = duration_ms + (padding if index == len(data) - 1 else 0)
            if (type(start) is not int or type(end) is not int or not isinstance(text, str)
                    or not previous <= start < end or end > end_limit or start >= duration_ms):
                raise ValueError()
            previous = min(end, duration_ms)
            if text.strip():
                segments.append({"start_ms": start, "end_ms": previous, "text": " ".join(text.split())})
    except (TypeError, KeyError, ValueError) as exc:
        raise MediaError("invalid_transcript") from exc
    return {"language": language, "backend": "CUDA", "model": MODEL_NAME, "segments": segments}

def timestamp(ms, delim):
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02}:{m:02}:{s:02}{delim}{ms:03}"

def render(result, kind):
    segments = result["segments"]
    if kind == "txt":
        return "".join(segment["text"] + "\n" for segment in segments)
    if kind not in ("srt", "vtt"):
        raise ValueError("unknown export")
    vtt = kind == "vtt"
    delim = "." if vtt else ","
    chunks = ["WEBVTT\n\n"] if vtt else []
    for i, item in enumerate(segments, 1):
        start, end = (timestamp(item[key], delim) for key in ("start_ms", "end_ms"))
        chunks.append(f"{i}\n{start} --> {end}\n{html.escape(item['text'], quote=False)}\n\n")
    return "".join(chunks)

def terminate(proc):
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()

def run_child(args, path, canceled, seconds, log_limit, extra_env=None, watched=None):
    stdout, stderr = path / "stdout", path / "stderr"
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(path), **(extra_env or {})}
    with stdout.open("wb") as out, stderr.open("wb") as err:
        proc = subprocess.Popen(args, cwd=path, env=env, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=err, start_new_session=True)
        deadline = time.monotonic() + seconds
        try:
            while proc.poll() is None:
                if canceled():
                    raise JobCanceled()
                if time.monotonic() > deadline:
                    raise MediaError("processing_timeout")
                if stdout.stat().st_size + stderr.stat().st_size > log_limit:
                    raise MediaError("processing_output_limit")
                if watched and watched[0].exists() and watched[0].stat().st_size > watched[1]:
                    raise MediaError("processing_output_limit")
                time.sleep(0.2)
        finally:
            terminate(proc)
    if stdout.stat().st_size + stderr.stat().st_size > log_limit:
        raise MediaError("processing_output_limit")
    if watched and watched[0].exists() and watched[0].stat().st_size > watched[1]:
        raise MediaError("processing_output_limit")
    return proc.returncode, stdout.read_bytes(), stderr.read_bytes()

def sandbox(config, path):
    # Ubuntu's BLAS and LAPACK linker names can traverse /etc/alternatives.
    # Recreate just these aliases against the already read-only /usr tree.
    aliases = ["--dir", "/etc", "--dir", "/etc/alternatives"]
    for name in ("libblas.so.3-x86_64-linux-gnu", "liblapack.so.3-x86_64-linux-gnu"):
        alias = Path("/etc/alternatives") / name
        if alias.is_symlink():
            target = alias.resolve(strict=True)
            if not target.is_relative_to(Path("/usr/lib")) or not target.is_file():
                raise ValueError("unexpected FFmpeg library alias target")
            aliases.extend(("--symlink", str(target), str(alias)))
    return [str(config.sandbox), "--unshare-all", "--die-with-parent", "--ro-bind", "/usr", "/usr",
            "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", *aliases, "--tmpfs", "/tmp", "--dev", "/dev",
            "--proc", "/proc", "--bind", str(path), "/job", "--chdir", "/job",
            "--setenv", "HOME", "/job", "--"]

def extract(config, path, filename, canceled, *, audio_track=0):
    if type(audio_track) is not int or audio_track < 0:
        raise MediaError("audio_track_unavailable")
    fmt = FORMATS[filename.rsplit(".", 1)[-1].lower()]
    common = ["-v", "error", "-protocol_whitelist", "file", "-f", fmt]
    probe = [str(config.ffprobe), *common, "-show_entries", "format=duration,start_time:stream=codec_type,start_time",
             "-of", "json", "input.media"]
    rc, out, _ = run_child(sandbox(config, path) + probe, path, canceled, 45, 2**20)
    if rc:
        raise MediaError("invalid_media")
    try:
        metadata = json.loads(out)
        audio_streams = [s for s in metadata["streams"] if s.get("codec_type") == "audio"]
        if not audio_streams:
            raise MediaError("no_audio")
        if audio_track >= len(audio_streams):
            raise MediaError("audio_track_unavailable")
        audio = audio_streams[audio_track]
        seconds = float(metadata["format"]["duration"])
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError()
    except (ValueError, TypeError, KeyError) as exc:
        raise MediaError("invalid_media") from exc
    if seconds > config.max_duration:
        raise MediaError("duration_limit")
    cap = config.max_duration * 32000 + 4096
    if shutil.disk_usage(path).free < cap + config.disk_reserve:
        raise MediaError("low_space")
    (path / PAD_FILE).unlink(missing_ok=True)
    wav_path = path / "audio.wav"
    if wav_path.exists():
        wav_path.unlink()
    ffmpeg = [str(config.ffmpeg), "-nostdin", "-y", *common, "-copyts", "-start_at_zero", "-i", "input.media", "-map", f"0:a:{audio_track}",
              "-vn", "-sn", "-dn", "-af", "aresample=16000:async=1:first_pts=0",
              "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "wav", "audio.wav"]
    rc, _, _ = run_child(sandbox(config, path) + ffmpeg, path, canceled, 600, 2**20, watched=(wav_path, cap))
    if rc or not wav_path.is_file():
        raise MediaError("audio_extraction_failed")
    duration = decoded_duration(wav_path, config.max_duration)
    # Restrict this correction to video containers with explicit timing for
    # both the file and the exact audio stream selected by -map.
    if filename.rsplit(".", 1)[-1].lower() in {"mp4", "mov", "mkv", "webm"}:
        declared = declared_track_pad(metadata["format"].get("start_time"), audio.get("start_time"), duration)
        if declared:
            pad = verified_pad(wav_path, declared, canceled)
            if pad:
                (path / PAD_FILE).write_text(str(pad), encoding="ascii")
    return duration


def declared_track_pad(format_start, audio_start, duration):
    try:
        delta = (Decimal(audio_start) - Decimal(format_start)) * 1000
        return int(delta) if delta.is_finite() and 0 < delta < duration else 0
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return 0


def verified_pad(wav_path, declared_ms, canceled):
    """Never remove nonzero audio, even if packet metadata says it is padding."""
    with wave.open(str(wav_path), "rb") as source:
        consumed = 0
        while consumed < declared_ms:
            if canceled():
                raise JobCanceled()
            expect = min(1000, declared_ms - consumed)
            pcm = source.readframes(expect * 16)
            if len(pcm) != expect * 32:
                raise MediaError("audio_extraction_failed")
            if pcm.strip(b"\x00"):
                for off in range(0, len(pcm), 32):
                    if pcm[off:off + 32].strip(b"\x00"):
                        return consumed + off // 32
            consumed += expect
    return consumed


def inference_window(path, pcm):
    window = path / "window"
    window.mkdir(mode=0o700, exist_ok=True)
    with wave.open(str(window / "audio.wav"), "wb") as target:
        target.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        target.writeframes(pcm)
    # Never allow a previous attempt's output to stand in for fresh inference.
    (window / "result.json").unlink(missing_ok=True)
    return window


def shift_cues(cues, start):
    return [{**cue, "start_ms": start + cue["start_ms"], "end_ms": start + cue["end_ms"]}
            for cue in cues]


def decoded_duration(path, limit_seconds):
    try:
        with wave.open(str(path), "rb") as decoded:
            if (decoded.getnchannels(), decoded.getsampwidth(), decoded.getframerate()) != (1, 2, 16000):
                raise MediaError("audio_extraction_failed")
            frames = decoded.getnframes()
        if frames < 16 or path.stat().st_size < 44 + frames * 2:
            raise MediaError("audio_extraction_failed")
        if frames > limit_seconds * 16000:
            raise MediaError("duration_limit")
        return frames // 16
    except (EOFError, OSError, wave.Error) as exc:
        raise MediaError("audio_extraction_failed") from exc


def source_basename(filename):
    """Discard directory and control characters, not meaningful Unicode."""
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    return "".join(ch for ch in basename if ch in "\u200c\u200d" or
                   unicodedata.category(ch) not in {"Cc", "Cf", "Cs", "Zl", "Zp"}).strip(" ")


WINDOWS_DEVICE = re.compile(
    r"(?:con|prn|aux|nul|conin\$|conout\$|com[1-9\u00b9\u00b2\u00b3]|lpt[1-9\u00b9\u00b2\u00b3])",
    re.IGNORECASE | re.ASCII,
)


def safe_export_stem(stem, byte_limit):
    stem = "".join("_" if ch in '<>:"/\\|?*' else ch for ch in stem).rstrip(" .")
    if not stem:
        return "transcript"
    # A device name remains reserved with an extension or spaces before its dot.
    if WINDOWS_DEVICE.fullmatch(stem.split(".", 1)[0].rstrip(" ")):
        stem = "_" + stem
    # Bound the full component for common Linux, macOS and Windows filesystems.
    return stem.encode("utf-8")[:byte_limit].decode("utf-8", "ignore").rstrip(" .") or "transcript"


def export_name(filename, kind):
    if kind not in {"txt", "srt", "vtt"}:
        raise ValueError("unknown export")
    limit = 255 - len(kind) - 1
    basename = source_basename(filename)
    stem = safe_export_stem(basename.rsplit(".", 1)[0], limit)
    ascii_stem = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    # Some older clients decode percent escapes in the quoted fallback.
    # The extended parameter preserves the literal Unicode filename.
    ascii_stem = safe_export_stem(source_basename(ascii_stem.replace("/", "_").replace("\\", "_").replace("%", "_")), limit)
    return f"attachment; filename=\"{ascii_stem}.{kind}\"; filename*=UTF-8''{urllib.parse.quote(stem + '.' + kind, safe='')}"


def cuda_confirmed(stderr):
    # Whisper v1.9.5 announces the backend before initialization. Verify
    # positive model-buffer placement and reject any reported init failure.
    if (b"whisper_backend_init_gpu: using CUDA0 backend" not in stderr
            or b"whisper_backend_init_gpu: failed to initialize CUDA0 backend" in stderr):
        return False
    placed = re.search(rb"(?m)^whisper_model_load:\s+CUDA0 total size =\s+([0-9]+\.[0-9]+) MB\r?$", stderr)
    return placed is not None and float(placed[1]) > 0
def _language_evidence(stderr, language):
    lines = re.findall(rb"(?m)^whisper_full_with_state: auto-detected language: ([a-z]+) \(p = ([01]\.\d{6})\)\r?$", stderr)
    if len(lines) == 1 and lines[0][0].decode("ascii") == language:
        score = float(lines[0][1])
        if 0 <= score <= 1:
            return score
    return None


def _infer_audio(config, path, duration_ms, language, canceled, *, internal_chunk=False, translate=False, language_evidence=False):
    command = [str(config.whisper), "--model", str(config.model), "--file", str(path / "audio.wav"),
               "--language", language, "--device", "0", "--no-flash-attn", "--output-json",
               "--output-file", str(path / "result")]
    if translate:
        command.append("--translate")
    output = path / "result.json"
    cap = 8 * 2**20
    rc, _, stderr = run_child(command, path, canceled, config.whisper_timeout, cap,
                              {"CUDA_VISIBLE_DEVICES": config.gpu}, watched=(output, cap))
    if rc or not output.is_file():
        raise MediaError("inference_failed")
    if not cuda_confirmed(stderr):
        raise MediaError("cuda_not_verified")
    try:
        result = canonical(json.loads(output.read_bytes()), duration_ms, internal_chunk=internal_chunk,
                           caption_source=language_evidence and language == "auto")
        if language_evidence and language == "auto":
            result["language_evidence"] = _language_evidence(stderr, result["language"])
        return result
    except (ValueError, UnicodeError) as exc:
        raise MediaError("invalid_transcript") from exc



def file_digest(path, canceled):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while block := source.read(1024 * 1024):
            if canceled():
                raise JobCanceled()
            digest.update(block)
    return digest.hexdigest()


def split_bounds(wav, duration_ms):
    """Use near-silent cuts close to the nominal boundary when possible."""
    cuts = [0]
    # Two adjacent quiet 20ms blocks are required; digital silence is a
    # reliable cue without requiring a detector or a second model.
    radius = min(2000, CHUNK_MS // 10)
    for target in range(CHUNK_MS, duration_ms, CHUNK_MS):
        if duration_ms - target < radius:
            break
        left = target - radius
        right = min(target + radius, duration_ms)
        wav.setpos(left * 16)
        samples = wav.readframes((right - left) * 16)
        quiet = []
        for offset in range(0, len(samples) - 2 * 640 + 1, 640):
            peak = max(abs(n) for (n,) in struct.iter_unpack("<h", samples[offset:offset + 1280]))
            if peak <= 16:
                quiet.append(left + offset // 32 + 20)
        cuts.append(min(quiet, key=lambda x: (abs(x - target), x)) if quiet else target)
    cuts.append(duration_ms)
    return list(zip(cuts, cuts[1:]))


def read_checkpoint(path, identity, bounds):
    try:
        if path.stat().st_size > CHECKPOINT_MAX:
            return []
        saved = json.loads(path.read_bytes())
        if saved["identity"] != identity or not isinstance(saved["chunks"], list):
            return []
        records = saved["chunks"]
        if len(records) > len(bounds):
            return []
        for item, (start, end) in zip(records, bounds):
            if item["window"] != [start, end] or not isinstance(item["segments"], list):
                return []
            language = item["language"]
            if language is not None and language not in LANGUAGES - {"auto"}:
                return []
            previous = start
            for cue in item["segments"]:
                a, b = cue["start_ms"], cue["end_ms"]
                if (type(a) is not int or type(b) is not int or not isinstance(cue["text"], str)
                        or not previous <= a < b <= end):
                    return []
                previous = b
        return records
    except (OSError, KeyError, TypeError, ValueError):
        return []


def save_checkpoint(path, identity, records):
    raw = json.dumps({"identity": identity, "chunks": records},
                     ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > CHECKPOINT_MAX:
        raise MediaError("processing_output_limit")
    tmp = path.with_name("checkpoint.partial")
    with tmp.open("wb") as out:
        out.write(raw)
        out.flush()
        os.fsync(out.fileno())
    tmp.replace(path)
    if os.name != "nt":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def transcribe(config, path, duration_ms, language, canceled, progress=None):
    audio = path / "audio.wav"
    try:
        pad = int((path / PAD_FILE).read_text(encoding="ascii"))
    except (OSError, ValueError):
        pad = 0
    if not 0 <= pad < duration_ms:
        raise MediaError("audio_extraction_failed")
    if duration_ms <= CHUNK_MS:
        if not pad:
            return _infer_audio(config, path, duration_ms, language, canceled)
        with wave.open(str(audio), "rb") as source:
            source.setpos(pad * 16)
            pcm = source.readframes((duration_ms - pad) * 16)
        if len(pcm) != (duration_ms - pad) * 32:
            raise MediaError("audio_extraction_failed")
        result = _infer_audio(config, inference_window(path, pcm), duration_ms - pad, language, canceled)
        return {**result, "segments": shift_cues(result["segments"], pad)}
    identity = {"version": CHECKPOINT_VERSION, "audio_sha256": file_digest(audio, canceled),
                "model_sha256": MODEL_SHA256, "language": language, "duration_ms": duration_ms,
                "chunk_ms": CHUNK_MS, "leading_pad_ms": pad}
    checkpoint = path / "checkpoint.json"
    deadline = time.monotonic() + config.whisper_timeout
    with wave.open(str(audio), "rb") as source:
        bounds = split_bounds(source, duration_ms)
        records = read_checkpoint(checkpoint, identity, bounds)
        if progress:
            progress(len(records), len(bounds))
        for start, end in bounds[len(records):]:
            if canceled():
                raise JobCanceled()
            if time.monotonic() >= deadline:
                raise MediaError("processing_timeout")
            infer_start = min(end, max(start, pad))
            source.setpos(infer_start * 16)
            target_frames = (end - infer_start) * 16
            pcm = source.readframes(target_frames)
            if len(pcm) != target_frames * 2:
                raise MediaError("audio_extraction_failed")
            # Do not ask Whisper to decode a known silent tail: it can emit
            # synthetic cues beyond the window. Trim only digital zeroes, round
            # up to a full millisecond, and keep the original timeline/bounds.
            active_bytes = len(pcm.rstrip(b"\x00"))
            if active_bytes:
                active_ms = (active_bytes + 31) // 32
                window_path = inference_window(path, pcm[:active_ms * 32])
                def abort():
                    if canceled():
                        return True
                    if time.monotonic() >= deadline:
                        raise MediaError("processing_timeout")
                    return False
                result = _infer_audio(config, window_path, active_ms, language, abort,
                                      internal_chunk=end < duration_ms)
            else:
                result = {"language": None, "segments": []}
            records.append({"window": [start, end], "language": result["language"],
                            "segments": shift_cues(result["segments"], infer_start)})
            save_checkpoint(checkpoint, identity, records)
            if progress:
                progress(len(records), len(bounds))
    all_segments = [cue for record in records for cue in record["segments"]]
    report_language = language if language != "auto" else None
    if language == "auto":
        weights = {}
        for record in records:
            detected = record["language"]
            if detected:
                weights[detected] = weights.get(detected, 0) + sum(
                    cue["end_ms"] - cue["start_ms"] for cue in record["segments"])
        if weights:
            report_language = max(weights, key=weights.get)
    return {"language": report_language, "backend": "CUDA" if any(r["language"] for r in records) else None,
            "model": MODEL_NAME, "segments": all_segments}
