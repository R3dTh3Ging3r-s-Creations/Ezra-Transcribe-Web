"""Validation and rendering for private, revisioned caption drafts."""
import html
import re
from media import export_name, render, safe_export_stem, source_basename

# Normal browser PUTs send only editable fields. 32 MiB can hold
# 10,000 maximal compact cues, including 4-byte Unicode in text and speaker.
REVIEW_LIMIT = 32 * 1024 * 1024
MAX_CUES = 10_000
MAX_TEXT = 600
MAX_SWEPT_EXPORT_BYTES = 32 * 1024 * 1024
EDITABLE = {"id","start","end","kind","language","speaker","text","choice","reviewed"}
EVIDENCE = {"source","translation","flags"}
CAPTION_LANGUAGES = frozenset({"en", "ru", "es", "fr", "ja"})
CHOICES = {"original", "translation", "label", "custom"}
ID = re.compile(r"[A-Za-z0-9_-]{1,80}", re.ASCII)
FLAG = re.compile(r"[a-z][a-z0-9_]{0,47}", re.ASCII)
FORBIDDEN_TEXT = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\ud800-\udfff]")

class CaptionError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(code)

def options_from_query(query):
    options = {"mode":"dialogue", "caption_output":"original", "audio_track":"0"}
    for key in options:
        if key in query:
            values = query[key]
            if len(values) != 1 or not values[0]:
                raise CaptionError(400, "invalid_caption_options")
            options[key] = values[0]
    mode, output, track = options.values()
    if (mode not in {"dialogue","captions"} or output not in {"en","original"}
            or not re.fullmatch(r"[0-9]{1,2}", track, re.ASCII) or int(track) > 63):
        raise CaptionError(400, "invalid_caption_options")
    if mode == "dialogue":
        if ("caption_output" in query and output != "original") or ("audio_track" in query and int(track) != 0):
            raise CaptionError(400, "invalid_caption_options")
        return None
    return output, int(track)

def display_text(value, limit=MAX_TEXT):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise CaptionError(400, "invalid_caption_draft")
    # Keep reviewed line breaks, but strip blank lines and format controls that
    # would create a new VTT/SRT record or fail UTF-8 serialization.
    if FORBIDDEN_TEXT.search(value):
        raise CaptionError(400, "invalid_caption_draft")
    return "\n".join(line.strip() for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n") if line.strip())

def mark_overlap(cues):
    """Flag both sides of real speech intersections; touching is not overlap."""
    ordered = sorted((c for c in cues if c["kind"] == "speech"), key=lambda c: c["start"])
    previous_end = -1
    overlapping = set()
    for i, cue in enumerate(ordered):
        if cue["start"] < previous_end or (i+1 < len(ordered) and ordered[i+1]["start"] < cue["end"]):
            overlapping.add(cue["id"])
        previous_end = max(previous_end, cue["end"])
    return [{**cue, "flags":[flag for flag in cue.get("flags", []) if flag != "overlapping_dialogue"]
             + (["overlapping_dialogue"] if cue["id"] in overlapping else [])} for cue in cues]


def draft_from_result(result, output):
    seed = result.get("caption_cues", [])
    if not isinstance(seed, list) or len(seed) > MAX_CUES:
        raise CaptionError(409,"invalid_caption_result")
    cues=[]
    for raw in seed:
        if "unclear_dialogue" in raw.get("flags", ()):
            # Evidence stays visible, but unverified speech must not enter
            # the export text without an explicit choice or manual edit.
            text, choice = "", "custom"
        elif output == "en" and raw.get("language") != "en" and raw.get("translation"):
            text, choice = raw["translation"], "translation"
        else:
            text, choice = raw.get("source", ""), "original"
        cues.append({**raw, "text":text, "choice":choice, "reviewed":False})
    return mark_overlap(cues)

def normalize_draft(obj, seed, duration):
    if (not isinstance(obj, dict) or not {"revision","reviewed","cues"} <= obj.keys()
            or obj.keys() - {"revision","reviewed","cues","duration_ms","caption_output","audio_track"}
            or type(obj["revision"]) is not int or not 0 <= obj["revision"] < 2**53
            or type(obj["reviewed"]) is not bool or not isinstance(obj["cues"],list)
            or len(obj["cues"]) > MAX_CUES):
        raise CaptionError(400,"invalid_caption_draft")
    by_id = {cue["id"]:cue for cue in seed}
    seen = set()
    cues = []
    previous = -1
    for item in obj["cues"]:
        if not isinstance(item,dict) or not EDITABLE <= item.keys() or item.keys()-EDITABLE-EVIDENCE:
            raise CaptionError(400,"invalid_caption_draft")
        identifier = item["id"]
        start,end = item["start"],item["end"]
        if (not isinstance(identifier,str) or not ID.fullmatch(identifier) or identifier in seen
                or type(start) is not int or type(end) is not int or not 0 <= start < end <= duration
                or start < previous or item["kind"] not in ("speech","sound")
                or item["choice"] not in ("original","translation","label","custom")
                or type(item["reviewed"]) is not bool):
            raise CaptionError(400,"invalid_caption_draft")
        seen.add(identifier)
        previous=start
        source = by_id.get(identifier, {})
        orig_text = source.get("source","")
        translation = source.get("translation")
        flags = [flag for flag in source.get("flags", []) if flag != "overlapping_dialogue"]
        if (not isinstance(flags,list) or len(flags)>12
                or any(not isinstance(flag,str) or not FLAG.fullmatch(flag) for flag in flags)):
            raise CaptionError(409,"invalid_caption_result")
        language = item["language"]
        if language not in CAPTION_LANGUAGES | {"und"}:
            raise CaptionError(400,"invalid_caption_draft")
        final_text=display_text(item["text"])
        if item["choice"] == "translation" and not translation:
            raise CaptionError(400,"invalid_caption_draft")
        if item["choice"] == "original":
            final_text = display_text(orig_text)
        if obj["reviewed"] and (not final_text or flags and not item["reviewed"]):
            raise CaptionError(400,"caption_review_incomplete")
        cues.append({"id":identifier,"start":start,"end":end,"kind":item["kind"],
                     "source":display_text(orig_text),"language":language,
                     "translation":display_text(translation) if translation is not None else None,
                     "speaker":display_text(item["speaker"],120).replace("\n"," "),
                     "flags":flags,"text":final_text,"choice":item["choice"],"reviewed":item["reviewed"]})
    cues = mark_overlap(cues)
    if obj["reviewed"] and (not cues or any("overlapping_dialogue" in cue["flags"] and not cue["reviewed"] for cue in cues)):
        raise CaptionError(400,"caption_review_incomplete")
    return obj["revision"],obj["reviewed"],cues

def compact_cues(cues):
    return [{k:v for k,v in cue.items() if k in EDITABLE} for cue in cues]

def attach_evidence(cues, seed):
    by_id = {cue["id"]:cue for cue in seed}
    result=[]
    for cue in cues:
        evidence = by_id.get(cue["id"], {})
        translation = evidence.get("translation")
        result.append({**cue, "source":display_text(evidence.get("source","")),
                       "translation":display_text(translation) if translation is not None else None,
                       "flags":evidence.get("flags",[])})
    return mark_overlap(result)

def render_caption(cues, kind):
    def item(cue):
        return {"start_ms":cue["start"], "end_ms":cue["end"],
                "text":(cue["speaker"] + ": " if cue["speaker"] else "") + cue["text"]}

    segments = [item(cue) for cue in cues]
    # Keep every pre-existing output byte for ordinary, nonoverlapping captions.
    running_end = -1
    for seg in segments:
        if seg["start_ms"] < running_end:
            break
        running_end = max(running_end, seg["end_ms"])
    else:
        return render({"segments":segments},kind)
    if kind not in ("srt","vtt"):
        return render({"segments":segments},kind)

    # Events apply to half-open time intervals [start,end); at a shared
    # boundary a finishing row is not active in the next interval.
    starts, ends = {}, {}
    sorted_rows = sorted(zip(cues, segments), key=lambda pair: (
        pair[0]["start"], pair[0]["end"], pair[0]["id"]))
    texts, sizes = [], []
    for cue, seg in sorted_rows:
        text = seg["text"]
        # Permit only normalized nonblank display text; don't create a
        # subtitle from an otherwise empty, user-supplied speaker label.
        if not cue["text"].strip():
            continue
        i = len(texts)
        texts.append(text)
        sizes.append(len(html.escape(text,quote=False).encode("utf-8")))
        starts.setdefault(seg["start_ms"], []).append(i)
        ends.setdefault(seg["end_ms"], []).append(i)

    active, active_size, output_size = {}, 0, 0
    output = []
    previous = None
    for boundary in sorted(starts.keys() | ends.keys()):
        if previous is not None and active:
            # Bound maliciously nested timelines before joining or escaping
            # text, with an allowance for numbering and timestamp syntax.
            output_size += active_size + len(active) + 128
            if output_size > MAX_SWEPT_EXPORT_BYTES:
                raise CaptionError(422,"caption_export_too_large")
            output.append({"start_ms":previous,"end_ms":boundary,
                           "text":"\n".join(texts[i] for i in active)})
        for i in ends.get(boundary, ()):
            active_size -= sizes[i]
            del active[i]
        for i in starts.get(boundary, ()):
            active[i] = None
            active_size += sizes[i]
        previous = boundary
    return render({"segments":output},kind)

def export_caption_name(filename, kind, output):
    suffix = ".cc." + ("en" if output == "en" else "orig")
    stem = safe_export_stem(source_basename(filename).rsplit(".",1)[0], 255-len(suffix)-1-len(kind))
    return export_name(stem + suffix + "." + kind,kind)

