"""The app asks for local model status in a short-lived Python process."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path


def test_status_does_not_import_the_voice_pipeline_or_http_client(tmp_path):
    # A fresh interpreter avoids modules already loaded by the other tests.
    code = textwrap.dedent(
        """
        import sys
        from importlib.metadata import PackageNotFoundError
        from typing import get_type_hints
        from unittest.mock import patch

        sys.path.insert(0, sys.argv[1])
        from freefall.cli import main

        with patch("importlib.metadata.distribution", side_effect=PackageNotFoundError("onnx-asr")):
            assert main(["speech-model", "status"]) == 0

        from freefall.audio import local_speech
        assert "http" in get_type_hints(local_speech.install)
        unexpected = {"freefall.audio.stt", "freefall.audio.voice", "httpx"} & sys.modules.keys()
        assert not unexpected, sorted(unexpected)
        """
    )
    src = Path(__file__).resolve().parents[1] / "src"
    env = {name: str(tmp_path) for name in ("HOME", "USERPROFILE", "FREEFALL_HOME", "FREEFALL_MODELS_DIR")}
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", code, str(src)], cwd=tmp_path, env=env, check=True, timeout=20
    )


def test_audio_exports_still_resolve_to_the_original_objects():
    from freefall import audio

    assert set(audio.__all__) <= set(dir(audio))
    assert not hasattr(audio, "unknown_export")
    from freefall.audio import FakeSTT, VoiceEvent, VoicePipeline, make_stt, stt, voice

    assert audio.stt is stt and audio.voice is voice
    assert FakeSTT is stt.FakeSTT and make_stt is stt.make_stt
    assert VoiceEvent is voice.VoiceEvent and VoicePipeline is voice.VoicePipeline
