"""Self-tests for the OmniVoice adapter. Run: python tests/test_omnivoice.py"""

from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from engines.base import Voice  # noqa: E402
from engines.omnivoice_adapter import (  # noqa: E402
    OmniVoiceAdapter,
    _GpuCrash,
    _RunError,
    _is_native_crash,
)
from model_manager.manager import ModelManager  # noqa: E402


def _model() -> dict:
    return ModelManager().get("omnivoice-q8")


class OmniVoiceCatalogTests(unittest.TestCase):
    def test_catalog_entry_and_capabilities(self) -> None:
        model = _model()
        self.assertEqual(model["engine"], "omnivoice")
        self.assertTrue(model["capabilities"]["voice_cloning"])
        self.assertEqual(len(model["files"]), 2)
        omni = model["omnivoice"]
        self.assertTrue((ROOT / omni["binary"]).is_file(), f"runtime missing: {omni['binary']}")
        self.assertTrue(str(omni["base"]).endswith(".gguf"))
        self.assertTrue(str(omni["tokenizer"]).endswith(".gguf"))
        names = {l["code"]: l["name"] for l in omni["languages"]}
        self.assertEqual(names["de"], "German")
        self.assertEqual(names["en"], "English")
        self.assertGreaterEqual(len(omni["voices"]), 4)

    def test_all_quant_variants_are_offered(self) -> None:
        manager = ModelManager()
        expected = {
            "omnivoice-bf16": "BF16",
            "omnivoice-q8": "Q8_0",
            "omnivoice-q4": "Q4_K_M",
            "omnivoice-f32": "F32",
        }
        seen_paths: set[str] = set()
        for model_id, quant in expected.items():
            self.assertTrue(manager.has(model_id), model_id)
            model = manager.get(model_id)
            self.assertEqual(model["engine"], "omnivoice")
            self.assertEqual(len(model["files"]), 2)
            self.assertGreaterEqual(model["segmentation"]["first_max_chars"], 400)
            self.assertGreaterEqual(model["segmentation"]["max_chars"], 400)
            self.assertGreaterEqual(model.get("playback_buffer_seconds", 0), 12.0)
            self.assertEqual(Path(model["omnivoice"]["base"]).name, f"omnivoice-base-{quant}.gguf")
            self.assertEqual(Path(model["omnivoice"]["tokenizer"]).name, f"omnivoice-tokenizer-{quant}.gguf")
            for entry in model["files"]:
                self.assertTrue(entry["url"].split("/")[-1].endswith(f"-{quant}.gguf"))
            for entry in model["files"]:
                self.assertNotIn(entry["path"], seen_paths)
                seen_paths.add(entry["path"])
        self.assertEqual(len(seen_paths), 8)

    def test_voice_list_contains_presets_and_saved_clones(self) -> None:
        from core import clones

        adapter = OmniVoiceAdapter(_model())
        voices = adapter.list_voices()
        ids = {v.id for v in voices}
        self.assertIn("preset:narrator_female:de", ids)
        preset = next(v for v in voices if v.id == "preset:narrator_female:de")
        self.assertEqual(preset.language_name, "German")
        self.assertEqual(preset.speaker, "female, middle-aged, low pitch")
        for clone in clones.list_clones():
            voice_id = f"clone:{clone['id']}:de"
            self.assertIn(voice_id, ids)
            voice = next(v for v in voices if v.id == voice_id)
            self.assertTrue(Path(voice.ref_audio).is_file())
            self.assertEqual(voice.ref_text, clone.get("ref_text", ""))

    def test_missing_reference_transcript_is_rejected(self) -> None:
        model = _model()
        omni = model["omnivoice"]
        if not all((ROOT / omni[k]).is_file() for k in ("base", "tokenizer")):
            self.skipTest("OmniVoice weights are not installed")
        adapter = OmniVoiceAdapter(model)
        reference = next((v for v in adapter.list_voices() if v.ref_audio), None)
        if reference is None:
            self.skipTest("No reference voice available")
        adapter.load(ROOT)
        voice = Voice(
            id="clone:x:de", label="x", language="de", language_name="German",
            ref_audio=str(reference.ref_audio), ref_text="",
        )
        with self.assertRaises(Exception) as ctx:
            list(adapter.synthesize_stream("Hallo.", voice, threading.Event()))
        adapter.unload()
        self.assertIn("Transkript", str(ctx.exception))


class OmniVoiceHelperTests(unittest.TestCase):
    def test_wav_header_parser(self) -> None:
        header = b"RIFF" + (0).to_bytes(4, "little") + b"WAVE" + b"fmt " + (16).to_bytes(4, "little") + b"\x00" * 16
        data = b"data" + (0xFFFFFFFF).to_bytes(4, "little")
        parse = OmniVoiceAdapter._parse_wav_header
        self.assertIsNone(parse(bytearray(header[:10])))
        self.assertEqual(parse(bytearray(header + data)), len(header) + 8)
        with self.assertRaises(_RunError):
            parse(bytearray(b"NOPE" + b"\x00" * 16))

    def test_gpu_crash_classification(self) -> None:
        self.assertTrue(_is_native_crash(0xC0000005))
        self.assertTrue(_is_native_crash(0xC0000005 - (1 << 32)))
        self.assertFalse(_is_native_crash(1))
        self.assertTrue(issubclass(_GpuCrash, _RunError))


class OmniVoiceSynthesisTests(unittest.TestCase):
    def setUp(self) -> None:
        model = _model()
        omni = model["omnivoice"]
        if not all((ROOT / omni[k]).is_file() for k in ("binary", "base", "tokenizer")):
            self.skipTest("OmniVoice-Laufzeit oder -Gewichte nicht installiert")

    def test_synthesize_stream_german_preset(self) -> None:
        adapter = OmniVoiceAdapter(_model())
        adapter.load(ROOT)
        voice = next(v for v in adapter.list_voices() if v.id == "preset:narrator_female:de")
        pcm = bytearray()
        rates = set()
        for chunk in adapter.synthesize_stream(
            "Hallo! Das ist ein kurzer Test.", voice, threading.Event()
        ):
            pcm.extend(chunk.pcm)
            rates.add(chunk.sample_rate)
        adapter.unload()
        self.assertGreater(len(pcm), 24000)  # > 0.5 s at 24 kHz s16le
        self.assertEqual(rates, {24000})
        self.assertEqual(len(pcm) % 2, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
