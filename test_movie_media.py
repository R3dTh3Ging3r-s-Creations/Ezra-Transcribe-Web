import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import media


class MovieDigitalSilenceTest(unittest.TestCase):
    def test_trim_exact_silence_preserves_late_cue_and_full_checkpoint_bounds(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with wave.open(str(root / "audio.wav"), "wb") as f:
                f.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                pcm = bytearray(3000 * 32)
                pcm[200 * 32] = 1  # negative or positive low-amplitude audio isn't silence
                pcm[1100 * 32] = 1
                f.writeframes(pcm)

            def infer(config, path, duration, language, canceled, **kwargs):
                with wave.open(str(path / "audio.wav"), "rb") as f:
                    self.assertEqual(f.getnframes(), 16 * duration)
                return {"segments": [{"start_ms": duration - 1, "end_ms": duration,
                                      "text": "speech"}], "language": "en"}

            config = SimpleNamespace(whisper_timeout=30)
            with patch.object(media, "CHUNK_MS", 1000), patch.object(
                    media, "split_bounds", return_value=[(0, 1000), (1000, 2000), (2000, 3000)]), patch.object(
                    media, "_infer_audio", side_effect=infer) as mocked:
                result = media.transcribe(config, root, 3000, "en", lambda: False)
                self.assertEqual([(x["start_ms"], x["end_ms"]) for x in result["segments"]],
                                 [(200, 201), (1100, 1101)])
                self.assertEqual([call.args[2] for call in mocked.call_args_list], [201, 101])
                self.assertEqual(mocked.call_count, 2)
                # A replay loads the validated checkpoint without redoing GPU work.
                self.assertEqual(media.transcribe(config, root, 3000, "en", lambda: False), result)
                self.assertEqual(mocked.call_count, 2)
