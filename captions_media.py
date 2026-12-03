"""Caption-only mixed-language inference, using the existing pinned local model."""
import json
import re
import struct
import time
import wave

from caption_review import CAPTION_LANGUAGES, MAX_CUES, MAX_TEXT
from media import (CHECKPOINT_MAX, MODEL_NAME, MODEL_SHA256, PAD_FILE,
                   JobCanceled, MediaError, _infer_audio, file_digest,
                   inference_window, save_checkpoint)

WINDOW_MS = 8_000
OVERLAP_MS = 1_000
SEAM_RADIUS_MS = 700
CHECKPOINT_VERSION = 6
REVIEW_FLAGS = {"language_switch", "unclear_dialogue", "translation_unavailable"}
LATIN = re.compile(r"[A-Za-z\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f]")
JAPANESE = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\uff66-\uff9d\u3400-\u4dbf\u4e00-\u9fff]")
CYRILLIC = re.compile(r"[\u0400-\u04ff]")
# Do not interpret confidence as a percentage. These are conservative
# evidence requirements, and the owner reviews every draft.
MIN_LANGUAGE_LETTERS = 5
MIN_LANGUAGE_MS = 650


def _bounds(source, pad, duration):
    """Use short independent language neighborhoods; prefer quiet seams."""
    start = pad
    for target in range(pad + WINDOW_MS, duration, WINDOW_MS):
        if duration - target < SEAM_RADIUS_MS:
            break
        left, right = target - SEAM_RADIUS_MS, min(target + SEAM_RADIUS_MS, duration)
        source.setpos(left * 16)
        pcm = source.readframes((right - left) * 16)
        quiet = []
        for offset in range(0, len(pcm) - 1280 + 1, 640):
            if all(-16 <= n <= 16 for n, in struct.iter_unpack("<h", pcm[offset:offset + 1280])):
                quiet.append(left + offset // 32 + 20)
        cut = min(quiet, key=lambda moment: (abs(target - moment), moment)) if quiet else target
        yield start, cut
        start = cut
    yield start, duration


def _pcm(source, start, end):
    source.setpos(start * 16)
    data = source.readframes((end - start) * 16)
    if len(data) != (end - start) * 32:
        raise MediaError("audio_extraction_failed")
    return data


def _speech_islands(data):
    """Trim quiet edges and separate sustained speech across long quiet gaps."""
    frames_per_ms = 16
    block_ms, margin = 20, 160
    size = block_ms * frames_per_ms * 2
    peaks = [max((abs(value) for (value,) in struct.iter_unpack("<h", data[pos:pos + size])), default=0)
             for pos in range(0, len(data), size)]
    # The low absolute floor handles digital silence/dither. A capped
    # relative floor makes fades less likely to look like sustained speech.
    floor = max(32, min(128, max(peaks, default=0) // 64))
    active = [i for i, value in enumerate(peaks) if value >= floor]
    if not active:
        return []
    first, last = active[0] * block_ms, (active[-1] + 1) * block_ms
    # Prefer the strongest seams and cap the cost at four decodes per
    # neighborhood. Short groups are kept with a neighbor, not dropped.
    gaps = [((b - a - 1) * block_ms, (a + 1) * block_ms, b * block_ms)
            for a, b in zip(active, active[1:]) if (b - a - 1) * block_ms >= 240]
    selected = []
    for _, a, b in sorted(gaps, key=lambda gap: (-gap[0], gap[1])):
        before = max([first] + [right for _, right in selected if right <= a])
        after = min([last] + [left for left, _ in selected if left >= b])
        if a - before >= 400 and after - b >= 400:
            selected.append((a, b))
            if len(selected) == 3:
                break
    starts, ends = [max(0, first - margin)], []
    for a, b in sorted(selected):
        seam = (a + b) // 2
        ends.append(min(a + margin, seam))
        starts.append(max(b - margin, seam))
    ends.append(min(len(data) // 32, last + margin))
    return list(zip(starts, ends))


# Operating rule for routing ambiguous neighborhoods to human review, not a
# calibrated transcript-confidence measure. Even a strong score can be wrong.
MIN_DETECTOR_EVIDENCE = 0.80


def _label(text, detected, length, evidence):
    if length < MIN_LANGUAGE_MS or evidence is None or not MIN_DETECTOR_EVIDENCE <= evidence <= 1:
        return "und"
    latin, cyrillic, japanese = (len(pattern.findall(text)) for pattern in (LATIN, CYRILLIC, JAPANESE))
    # Script only corroborates the pinned detector; it never picks the
    # language (French/Spanish/English and Japanese/Chinese share scripts).
    if detected in {"en", "es", "fr"} and latin >= MIN_LANGUAGE_LETTERS and not (cyrillic or japanese):
        return detected
    if detected == "ru" and cyrillic >= MIN_LANGUAGE_LETTERS and not (latin or japanese):
        return detected
    if detected == "ja" and japanese >= 2 and not cyrillic:
        return detected
    return "und"


def _read_checkpoint(path, identity, bounds):
    """Only reuse a validated prefix, with absolute cues confined to its windows."""
    try:
        if path.stat().st_size > CHECKPOINT_MAX:
            return []
        saved = json.loads(path.read_bytes())
        records = saved["chunks"]
        if saved["identity"] != identity or not isinstance(records, list) or len(records) > len(bounds):
            return []
        count = 0
        for i, (record, (start, end)) in enumerate(zip(records, bounds)):
            if record["window"] != [start, end] or type(record["inferred"]) is not bool:
                return []
            old = start
            for j, cue in enumerate(record["cues"]):
                a, b = cue["start"], cue["end"]
                if type(a) is not int or type(b) is not int or not old <= a < b <= end:
                    return []
                if (cue["id"] != f"{i + 1}-{j + 1}" or cue["kind"] != "speech" or cue["speaker"] != ""
                        or cue["language"] not in CAPTION_LANGUAGES | {"und"}
                        or not isinstance(cue["source"], str) or len(cue["source"]) > MAX_TEXT
                        or (not cue["source"] and (cue["language"] != "und" or cue["translation"] is not None
                                                   or cue["flags"] != ["unclear_dialogue"]))
                        or (cue["translation"] is not None and (
                            not isinstance(cue["translation"], str) or not 0 < len(cue["translation"]) <= MAX_TEXT))
                        or not isinstance(cue["flags"], list) or not set(cue["flags"]) <= REVIEW_FLAGS):
                    return []
                old = b
                count += 1
                if count > MAX_CUES:
                    return []
        return records
    except (OSError, KeyError, TypeError, ValueError):
        return []


def _translate(config, path, source, start, end, language, canceled):
    """Decode only this supported non-English cue. Never replace source text."""
    wave_bytes = _pcm(source, start, end)
    try:
        out = _infer_audio(config, inference_window(path, wave_bytes), end - start, language,
                           canceled, internal_chunk=True, translate=True)
    except MediaError as exc:
        # A translation failure does not discard source or other editable cues.
        # An expired overall deadline still prevents unbounded work.
        if str(exc) == "processing_timeout":
            raise
        return None
    text = " ".join(cue["text"] for cue in out["segments"]).strip()
    if len(text) > MAX_TEXT:
        raise MediaError("caption_limit_exceeded")
    return text if len(LATIN.findall(text)) >= MIN_LANGUAGE_LETTERS and not (CYRILLIC.search(text) or JAPANESE.search(text)) else None


def build_caption_result(config, path, duration_ms, caption_output, canceled, *, progress=None):
    """Return source speech and flagged review cues; never infer sound/speaker labels."""
    if caption_output not in {"original", "en"}:
        raise ValueError("unsupported caption output")
    try:
        pad = int((path / PAD_FILE).read_text(encoding="ascii"))
    except (OSError, ValueError):
        pad = 0
    if type(duration_ms) is not int or not 0 <= pad < duration_ms:
        raise MediaError("audio_extraction_failed")
    deadline = time.monotonic() + config.whisper_timeout

    def abort():
        if canceled():
            return True
        if time.monotonic() >= deadline:
            raise MediaError("processing_timeout")
        return False

    audio = path / "audio.wav"
    identity = {"version": CHECKPOINT_VERSION, "audio_sha256": file_digest(audio, abort),
                "duration_ms": duration_ms, "pad_ms": pad, "model_sha256": MODEL_SHA256,
                "output": caption_output, "window_ms": WINDOW_MS, "overlap_ms": OVERLAP_MS}
    checkpoint = path / "caption-checkpoint.json"
    with wave.open(str(audio), "rb") as source:
        bounds = list(_bounds(source, pad, duration_ms))
        records = _read_checkpoint(checkpoint, identity, bounds)
        count = sum(len(r["cues"]) for r in records)
        if progress:
            progress(len(records), len(bounds))
        for index, (start, end) in enumerate(bounds[len(records):], len(records)):
            if abort():
                raise JobCanceled()
            left, right = max(pad, start - OVERLAP_MS), min(duration_ms, end + OVERLAP_MS)
            pcm = _pcm(source, left, right)
            cues = []
            islands = _speech_islands(pcm)
            inferred = bool(islands)
            for margin_start, margin_end in islands:
                if abort():
                    raise JobCanceled()
                chunk = pcm[margin_start * 32:margin_end * 32]
                island_start, island_end = left + margin_start, left + margin_end
                window = inference_window(path, chunk)
                try:
                    out = _infer_audio(config, window, island_end - island_start, "auto", abort,
                                       internal_chunk=island_end < duration_ms, language_evidence=True)
                except MediaError as exc:
                    if str(exc) != "invalid_transcript":
                        raise
                    # CUDA was already verified. The decoder shape/timing was
                    # not, so retain only our trusted PCM interval for review.
                    if start <= (island_start + island_end) // 2 < end:
                        count += 1
                        if count > MAX_CUES:
                            raise MediaError("caption_limit_exceeded")
                        cues.append({"id": f"{index + 1}-{len(cues) + 1}",
                                     "start": max(start, island_start), "end": min(end, island_end),
                                     "kind": "speech", "source": "", "language": "und", "translation": None,
                                     "speaker": "", "flags": ["unclear_dialogue"]})
                    continue
                for segment in out["segments"]:
                    a = island_start + segment["start_ms"]
                    b = min(island_end, island_start + segment["end_ms"])
                    if a >= b:
                        continue
                    if not start <= (a + b) // 2 < end:
                        continue
                    clipped_a, clipped_b = max(a, start), min(b, end)
                    text = segment["text"].strip()
                    if len(text) > MAX_TEXT:
                        raise MediaError("caption_limit_exceeded")
                    if not text:
                        continue
                    recent = cues[-1:] or (records[-1]["cues"][-1:] if records else [])
                    if (recent and a < start and recent[0]["source"] == text
                            and 0 <= clipped_a - recent[0]["end"] <= OVERLAP_MS):
                        # Neighboring overlap can emit the same boundary cue twice.
                        continue
                    lang = _label(text, out["language"], clipped_b - clipped_a, out.get("language_evidence"))
                    flags = []
                    if lang in CAPTION_LANGUAGES - {"en"}:
                        flags.append("language_switch")
                    if lang == "und" or (a, b) != (clipped_a, clipped_b):
                        flags.append("unclear_dialogue")
                    translation = None
                    if lang in CAPTION_LANGUAGES - {"en"} and caption_output == "en":
                        if "unclear_dialogue" not in flags:
                            translation = _translate(config, path, source, clipped_a, clipped_b, lang, abort)
                        if translation is None:
                            flags.append("translation_unavailable")
                    count += 1
                    if count > MAX_CUES:
                        raise MediaError("caption_limit_exceeded")
                    cues.append({"id": f"{index + 1}-{len(cues) + 1}", "start": clipped_a, "end": clipped_b,
                                 "kind": "speech", "source": text, "language": lang, "translation": translation,
                                 "speaker": "", "flags": flags})
            records.append({"window": [start, end], "inferred": inferred, "cues": cues})
            if index == 0 or (index + 1) % 8 == 0 or index + 1 == len(bounds):
                save_checkpoint(checkpoint, identity, records)
            if progress:
                progress(len(records), len(bounds))
    cues = [cue for record in records for cue in record["cues"]]
    weights = {}
    for cue in cues:
        if cue["language"] != "und":
            weights[cue["language"]] = weights.get(cue["language"], 0) + cue["end"] - cue["start"]
    return {"language": max(weights, key=weights.get) if weights else None,
            "backend": "CUDA" if any(record["inferred"] for record in records) else None,
            "model": MODEL_NAME, "caption_cues": cues,
            "segments": [{"start_ms": c["start"], "end_ms": c["end"], "text": c["source"]} for c in cues if c["source"]]}
