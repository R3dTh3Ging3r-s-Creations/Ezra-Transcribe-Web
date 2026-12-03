import struct
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import media


def write_audio(path, seconds):
    with wave.open(str(path), "wb") as target:
        target.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        target.writeframes(struct.pack("<h", 2000) * (seconds * 16000))


class CaptionMediaTests(unittest.TestCase):
    def test_mixed_switch_keeps_source_tracks_and_translates_only_russian_cue(self):
        from captions_media import build_caption_result
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            write_audio(path / "audio.wav", 23)
            calls = []

            def infer(config, window, duration, language, canceled, **kwargs):
                calls.append((language, kwargs.get("translate", False)))
                if kwargs.get("translate"):
                    return {"language": "ru", "backend": "CUDA", "language_evidence": 0.99, "segments": [
                        {"start_ms": 0, "end_ms": duration, "text": "I'll be back soon."}]}
                choices = {1: ("en", 1000, 3800, "The blue notebook is on the table."),
                           2: ("ru", 2000, 4100, "Я скоро вернусь."),
                           4: ("en", 2400, 4400, "Please close the door.")}
                lang, start, end, line = choices[len(calls)]
                return {"language": lang, "backend": "CUDA", "language_evidence": 0.99, "segments": [
                    {"start_ms": start, "end_ms": end, "text": line}]}

            with patch("captions_media._infer_audio", side_effect=infer):
                result = build_caption_result(SimpleNamespace(whisper_timeout=30), path, 23000, "en", lambda: False)
            cues = result["caption_cues"]
            self.assertEqual([(q["language"], q["translation"]) for q in cues], [
                ("en", None), ("ru", "I'll be back soon."), ("en", None)])
            self.assertEqual(cues[1]["source"], "Я скоро вернусь.")
            self.assertIn("language_switch", cues[1]["flags"])
            self.assertEqual([q["source"] for q in cues], [s["text"] for s in result["segments"]])
            self.assertTrue(all(a["end"] <= b["start"] for a, b in zip(cues, cues[1:])))
            self.assertEqual(calls.count(("ru", True)), 1)

    def test_ambiguous_short_words_require_review_without_translation(self):
        from captions_media import build_caption_result
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            write_audio(path / "audio.wav", 2)
            mock = {"language": "ru", "backend": "CUDA", "language_evidence": 0.99,
                    "segments": [{"start_ms": 500, "end_ms": 900, "text": "Да."}]}
            with patch("captions_media._infer_audio", return_value=mock) as inference:
                result = build_caption_result(SimpleNamespace(whisper_timeout=30), path, 2000, "en", lambda: False)
            cue, = result["caption_cues"]
            self.assertEqual((cue["language"], cue["translation"], cue["source"]), ("und", None, "Да."))
            self.assertIn("unclear_dialogue", cue["flags"])
            inference.assert_called_once()

    def test_explicit_second_track_uses_its_metadata_and_ffmpeg_index(self):
        from unittest.mock import call
        import json
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            config = SimpleNamespace(ffprobe="ffprobe", ffmpeg="ffmpeg", max_duration=5, disk_reserve=0)
            streams = [{"codec_type": "video"}, {"codec_type": "audio", "start_time": "0.000"},
                       {"codec_type": "audio", "start_time": "1.000"}]
            def run(args, p, canceled, timeout, cap, **kwargs):
                if "ffprobe" in args:
                    return 0, json.dumps({"format": {"duration": "2", "start_time": "0"}, "streams": streams}).encode(), b""
                self.assertIn("0:a:1", args)
                write_audio(p / "audio.wav", 2)
                return 0, b"", b""
            with patch("media.sandbox", return_value=[]), patch("media.run_child", side_effect=run), patch("media.verified_pad", return_value=1000) as pad:
                self.assertEqual(media.extract(config, path, "two.mkv", lambda: False, audio_track=1), 2000)
                self.assertEqual(pad.call_args.args[1], 1000)
                with self.assertRaisesRegex(media.MediaError, "audio_track_unavailable"):
                    media.extract(config, path, "two.mkv", lambda: False, audio_track=2)

    def test_canceled_caption_restart_uses_completed_absolute_window(self):
        from captions_media import build_caption_result
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            write_audio(path / "audio.wav", 17)
            config = SimpleNamespace(whisper_timeout=30)
            first = {"language": "en", "backend": "CUDA", "language_evidence": 0.99,
                     "segments": [{"start_ms": 1000, "end_ms": 2800, "text": "First section."}]}
            second = {"language": "en", "backend": "CUDA", "language_evidence": 0.99,
                      "segments": [{"start_ms": 2200, "end_ms": 4300, "text": "Second section."}]}
            with patch("captions_media._infer_audio", side_effect=[first, media.JobCanceled()]):
                with self.assertRaises(media.JobCanceled):
                    build_caption_result(config, path, 17000, "original", lambda: False)
            with patch("captions_media._infer_audio", side_effect=[second, {"language":"en","backend":"CUDA","segments":[]}]) as retry:
                result = build_caption_result(config, path, 17000, "original", lambda: False)
            self.assertEqual(retry.call_count, 2)
            self.assertEqual([(cue["id"], cue["start"], cue["source"]) for cue in result["caption_cues"]],
                             [("1-1", 1000, "First section."), ("2-1", 9200, "Second section.")])

    def test_silent_audio_is_not_sent_to_whisper(self):
        from captions_media import build_caption_result
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with wave.open(str(path / "audio.wav"), "wb") as target:
                target.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                target.writeframes(b"\x00" * 32000)
            with patch("captions_media._infer_audio") as inference:
                result = build_caption_result(SimpleNamespace(whisper_timeout=30), path, 1000, "en", lambda: False)
            inference.assert_not_called()
            self.assertEqual(result["caption_cues"], [])
            self.assertIsNone(result["backend"])

    def test_unavailable_translation_keeps_the_source_for_review(self):
        from captions_media import build_caption_result
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            write_audio(path / "audio.wav", 2)
            line = "\u042f \u0441\u043a\u043e\u0440\u043e \u0432\u0435\u0440\u043d\u0443\u0441\u044c."
            rus = {"language": "ru", "backend": "CUDA", "language_evidence": 0.99,
                   "segments": [{"start_ms": 500, "end_ms": 1500, "text": line}]}
            with patch("captions_media._infer_audio", side_effect=[rus, media.MediaError("inference_failed")]):
                result = build_caption_result(SimpleNamespace(whisper_timeout=30), path, 2000, "en", lambda: False)
            cue, = result["caption_cues"]
            self.assertEqual((cue["source"], cue["translation"]), (line, None))
            self.assertIn("translation_unavailable", cue["flags"])

    def test_boundary_duplicate_is_not_exported_twice(self):
        from captions_media import build_caption_result
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            write_audio(path / "audio.wav", 12)
            first = {"language": "en", "backend": "CUDA", "language_evidence": 0.99, "segments": [
                {"start_ms": 7100, "end_ms": 8600, "text": "On the border."}]}
            second = {"language": "en", "backend": "CUDA", "language_evidence": 0.99, "segments": [
                {"start_ms": 400, "end_ms": 1800, "text": "On the border."}]}
            with patch("captions_media._infer_audio", side_effect=[first, second]):
                result = build_caption_result(SimpleNamespace(whisper_timeout=30), path, 12000, "original", lambda: False)
            cue, = result["caption_cues"]
            self.assertEqual((cue["start"], cue["end"]), (7100, 8000))
            self.assertIn("unclear_dialogue", cue["flags"])

    def test_unverified_cuda_translation_is_not_exposed_or_lost_source(self):
        from captions_media import build_caption_result
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            write_audio(path / "audio.wav", 2)
            line = "\u042f \u0441\u043a\u043e\u0440\u043e \u0432\u0435\u0440\u043d\u0443\u0441\u044c."
            rus = {"language": "ru", "backend": "CUDA", "language_evidence": 0.99,
                   "segments": [{"start_ms": 500, "end_ms": 1500, "text": line}]}
            with patch("captions_media._infer_audio", side_effect=[rus, media.MediaError("cuda_not_verified")]):
                result = build_caption_result(SimpleNamespace(whisper_timeout=30), path, 2000, "en", lambda: False)
            cue, = result["caption_cues"]
            self.assertEqual((cue["source"], cue["translation"]), (line, None))
            self.assertIn("translation_unavailable", cue["flags"])

    def test_sparse_russian_cue_trims_quiet_lead_and_keeps_absolute_timestamps(self):
        from captions_media import build_caption_result
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            speech_ms = 1450
            start_ms = 10000
            with wave.open(str(path / "audio.wav"), "wb") as target:
                target.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                target.writeframes(b"\0" * (start_ms * 32)
                                   + struct.pack("<h", 2000) * (speech_ms * 16)
                                   + b"\0" * ((16000 - start_ms - speech_ms) * 32))
            def infer(config, window, duration, language, canceled, **kwargs):
                self.assertLess(duration, 2000, "Only speech plus a short margin should reach Whisper")
                if kwargs.get("translate"):
                    return {"language": "ru", "language_evidence": 0.99, "segments": [
                        {"start_ms": 0, "end_ms": duration, "text": "I'll be back soon."}]}
                return {"language": "ru", "language_evidence": 0.99, "segments": [
                    {"start_ms": 160, "end_ms": 1610, "text": "\u042f \u0441\u043a\u043e\u0440\u043e \u0432\u0435\u0440\u043d\u0443\u0441\u044c."}]}
            with patch("captions_media._infer_audio", side_effect=infer):
                result = build_caption_result(SimpleNamespace(whisper_timeout=30), path, 16000, "en", lambda: False)
            cue, = result["caption_cues"]
            self.assertEqual((cue["start"], cue["end"], cue["language"], cue["translation"]),
                             (10000, 11450, "ru", "I'll be back soon."))

    def test_oversized_source_fails_instead_of_silently_truncating(self):
        from captions_media import build_caption_result
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            write_audio(path / "audio.wav", 2)
            long = {"language": "en", "segments": [
                {"start_ms": 200, "end_ms": 1600, "text": "Long sentence must never be truncated."}]}
            with patch("captions_media._infer_audio", return_value=long), patch("captions_media.MAX_TEXT", 12):
                with self.assertRaisesRegex(media.MediaError, "caption_limit_exceeded"):
                    build_caption_result(SimpleNamespace(whisper_timeout=30), path, 2000, "en", lambda: False)
    def test_weak_or_missing_detector_evidence_preserves_unverified_source(self):
        from captions_media import build_caption_result
        for evidence in (None, 0.587113):
            with self.subTest(evidence=evidence), tempfile.TemporaryDirectory() as temp:
                path = Path(temp)
                write_audio(path / "audio.wav", 3)
                fake = {"language": "en", "backend": "CUDA", "language_evidence": evidence,
                        "segments": [{"start_ms": 250, "end_ms": 2750, "text": "I'll see you in the news!"}]}
                with patch("captions_media._infer_audio", return_value=fake) as infer:
                    result = build_caption_result(SimpleNamespace(whisper_timeout=30), path, 3000, "en", lambda: False)
                cue, = result["caption_cues"]
                self.assertEqual(cue["language"], "und")
                self.assertEqual(cue["flags"], ["unclear_dialogue"])
                self.assertEqual(cue["source"], fake["segments"][0]["text"])
                self.assertIsNone(cue["translation"])
                self.assertTrue(infer.call_args.kwargs["language_evidence"])

    def test_parser_requires_unique_matching_pinned_detector_line(self):
        en = b"whisper_full_with_state: auto-detected language: en (p = 0.587113)\n"
        ru = b"whisper_full_with_state: auto-detected language: ru (p = 0.990001)\r\n"
        self.assertEqual(media._language_evidence(en, "en"), 0.587113)
        self.assertEqual(media._language_evidence(ru, "ru"), 0.990001)
        for invalid in (b"", en, en + ru, ru + ru, ru.replace(b"0.990001", b"1.990001")):
            self.assertIsNone(media._language_evidence(invalid, "ru"))
    def test_adjacent_utterances_decode_independently_with_bounded_margins(self):
        from captions_media import build_caption_result
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with wave.open(str(path / "audio.wav"), "wb") as target:
                target.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                tone = struct.pack("<h", 2000) * 16000
                gap = b"\0" * (300 * 32)
                target.writeframes(tone + gap + tone + gap + tone)
            calls = []
            def infer(config, window, duration, language, canceled, **kwargs):
                with wave.open(str(window / "audio.wav"), "rb") as chunk:
                    pcm = chunk.readframes(chunk.getnframes())
                self.assertEqual(pcm.count(struct.pack("<h", 2000)), 16000)
                calls.append((language, kwargs.get("translate", False)))
                result = [("en", "English first"), ("ru", "\u041e\u0434\u043d\u0430 \u0433\u043e\u043b\u043e\u0432\u0430"),
                          ("ru", "Two heads"), ("en", "English last")][len(calls) - 1]
                return {"language": result[0], "language_evidence": 0.99,
                        "segments": [{"start_ms": 0, "end_ms": duration, "text": result[1]}]}
            with patch("captions_media._infer_audio", side_effect=infer):
                result = build_caption_result(SimpleNamespace(whisper_timeout=30), path, 3600, "en", lambda: False)
            self.assertEqual(calls, [("auto", False), ("auto", False), ("ru", True), ("auto", False)])
            cues = result["caption_cues"]
            self.assertEqual([cue["language"] for cue in cues], ["en", "ru", "en"])
            self.assertEqual(cues[1]["translation"], "Two heads")
            self.assertTrue(all(a["end"] <= b["start"] for a, b in zip(cues, cues[1:])))

    def test_short_phoneme_pause_and_continuous_audio_do_not_split(self):
        from captions_media import _speech_islands
        tone = struct.pack("<h", 2000) * 16000
        self.assertEqual(_speech_islands(tone + tone), [(0, 2000)])
        self.assertEqual(_speech_islands(tone + b"\0" * (180 * 32) + tone), [(0, 2180)])

    def test_extra_languages_use_pinned_evidence_and_preserve_source(self):
        from captions_media import build_caption_result, _label
        self.assertEqual(_label("same Latin script", "de", 1500, 0.99), "und")
        self.assertEqual(_label("\u4e00\u822c\u7684\u4e2d\u6587", "zh", 1500, 0.99), "und")
        self.assertEqual(_label("\u3053\u3093\u306b\u3061\u306f", "ja", 1500, 0.79), "und")
        rows = {"es": "\u00a1Buenos d\u00edas!", "fr": "Bonjour, l'\u00e9cole.", "ja": "\u65e5\u672c\u8a9e\u3067\u3059"}
        for code, spoken in rows.items():
            for mode in ("original", "en"):
                with self.subTest(code=code, mode=mode), tempfile.TemporaryDirectory() as temp:
                    path = Path(temp)
                    write_audio(path / "audio.wav", 3)
                    calls = []
                    def infer(config, window, duration, language, canceled, **kwargs):
                        translation = kwargs.get("translate", False)
                        calls.append((language, translation))
                        return {"language": code, "language_evidence": 0.99,
                                "segments":[{"start_ms": 300 if not translation else 0,
                                             "end_ms": 1800 if not translation else duration,
                                             "text":"English draft here" if translation else spoken}]}
                    with patch("captions_media._infer_audio", side_effect=infer):
                        result = build_caption_result(SimpleNamespace(whisper_timeout=30), path, 3000, mode, lambda: False)
                    cue, = result["caption_cues"]
                    self.assertEqual((cue["language"], cue["source"]), (code, spoken))
                    self.assertEqual(calls, [("auto", False)] + ([(code, True)] if mode == "en" else []))
                    self.assertEqual(cue["translation"], "English draft here" if mode == "en" else None)

    def test_invalid_source_island_keeps_neighbors_and_blank_checkpoint(self):
        from captions_media import build_caption_result
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with wave.open(str(path / "audio.wav"), "wb") as target:
                target.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                tone = struct.pack("<h", 2000) * 16000
                gap = b"\0" * (300 * 32)
                target.writeframes(tone + gap + tone + gap + tone)
            def transcript(line):
                return {"language":"en","language_evidence":0.99,"segments":[
                    {"start_ms":200,"end_ms":800,"text":line}]}
            with patch("captions_media._infer_audio", side_effect=[
                    transcript("English first"), media.MediaError("invalid_transcript"), transcript("English last")]):
                result = build_caption_result(SimpleNamespace(whisper_timeout=30), path, 3600, "en", lambda: False)
            cues = result["caption_cues"]
            self.assertEqual([c["source"] for c in cues], ["English first", "", "English last"])
            self.assertEqual((cues[1]["language"], cues[1]["flags"], cues[1]["translation"]),
                             ("und", ["unclear_dialogue"], None))
            self.assertTrue(cues[0]["end"] <= cues[1]["start"] < cues[1]["end"] <= cues[2]["start"])
            self.assertEqual([s["text"] for s in result["segments"]], ["English first", "English last"])
            with patch("captions_media._infer_audio", side_effect=AssertionError("checkpoint should be reused")):
                replay = build_caption_result(SimpleNamespace(whisper_timeout=30), path, 3600, "en", lambda: False)
            self.assertEqual(replay, result)

    def test_inference_safety_failures_do_not_create_placeholders(self):
        from captions_media import build_caption_result
        for exc in (media.MediaError("cuda_not_verified"), media.MediaError("processing_timeout"),
                    media.MediaError("caption_limit_exceeded"), media.JobCanceled()):
            with self.subTest(exc=exc), tempfile.TemporaryDirectory() as temp:
                path = Path(temp)
                write_audio(path / "audio.wav", 3)
                with patch("captions_media._infer_audio", side_effect=exc):
                    with self.assertRaises(type(exc)) as raised:
                        build_caption_result(SimpleNamespace(whisper_timeout=30), path, 3000, "en", lambda: False)
                self.assertIs(raised.exception, exc)
                self.assertFalse((path / "caption-checkpoint.json").exists())

    def test_exact_blank_marker_ignores_only_padding_in_caption_source(self):
        marker = {"offsets":{"from":0,"to":8800},"text":" [BLANK_AUDIO] "}
        def canonical(rows, caption=False):
            return media.canonical({"result":{"language":"en"},"transcription":rows}, 700,
                                   internal_chunk=True, caption_source=caption)
        self.assertEqual(canonical([marker],True)["segments"],[])
        for rows, caption in (([marker],False),
                              ([{**marker,"text":"[blank_audio]"}],True),
                              ([{**marker,"offsets":{"from":False,"to":8800}}],True),
                              ([marker,{"offsets":{"from":0,"to":500},"text":"Actual speech"}],True)):
            with self.subTest(rows=rows,caption=caption), self.assertRaisesRegex(media.MediaError,"invalid_transcript"):
                canonical(rows,caption)
