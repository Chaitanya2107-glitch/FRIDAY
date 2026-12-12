import importlib
import os
import sys
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from services.voice import keyword, stt


def test_whisper_stream_prepares_decode_while_silence_is_measured():
    decoded = []

    def transcribe(pcm):
        decoded.append(pcm.copy())
        return "What time is it?"

    with ThreadPoolExecutor(max_workers=1) as worker:
        stream = stt._WindowStream(SimpleNamespace(transcribe=transcribe), worker)
        stream.feed(np.full(8000, .1, dtype=np.float32))
        stream.prepare(8000)
        stream.feed(np.zeros(6400, dtype=np.float32))
        assert stream.finish(8000) == "What time is it?"
        assert stream._size == 0
    assert len(decoded) == 1
    assert len(decoded[0]) == 8000
    np.testing.assert_allclose(decoded[0], .1)


def test_vocabulary_hints_use_visible_graph_names_and_aliases(tmp_path, monkeypatch):
    module = importlib.import_module("services.mind.graph")
    graph = module.LifeGraph(tmp_path / "life_graph.db")
    node = module.Node
    graph.replace_source("college", (node("course", "Linear Algebra", aliases=("LA",)),
                                     node("faculty", "Professor Rao"), node("place", "Classroom Two")))
    graph.replace_source("teacher", (node("app", "Obsidian"),))
    graph.replace_source("island_projects", (node("project", "FRIDAY"),))
    graph.propose(node("app", "Unconfirmed Utility"), "related_to", node("app", "Obsidian"))
    monkeypatch.setattr(module, "graph", graph)
    assert stt.vocabulary_hints() == ("Linear Algebra", "LA", "Professor Rao", "Obsidian", "FRIDAY")


def test_keyword_returns_to_push_to_talk_if_local_model_is_missing(tmp_path):
    with pytest.raises(keyword.KeywordUnavailable, match=r"Ctrl\+Alt\+Space"):
        keyword.Keyword(tmp_path / "friday.onnx")


def test_keyword_accumulates_80_ms_frames_and_enforces_cooldown(tmp_path, monkeypatch):
    for name in ("friday", "melspectrogram", "embedding_model"):
        (tmp_path / f"{name}.onnx").touch()
    frames, resets = [], []

    def predict(pcm):
        assert pcm.dtype == np.int16 and len(pcm) == keyword.FRAME_SAMPLES
        frames.append(pcm.copy())
        return {"friday": .9 if pcm.max() > 0 else 0}

    model = SimpleNamespace(model_outputs={"friday": 1}, predict=predict, reset=lambda: resets.append(True))
    monkeypatch.setitem(sys.modules, "openwakeword.model", SimpleNamespace(Model=lambda **options: model))
    detector = keyword.Keyword(tmp_path / "friday.onnx")
    quiet = np.zeros(1600, dtype=np.float32)
    speech = np.ones(1600, dtype=np.float32)
    assert not detector.predict(quiet, .5, 3, now=0)
    assert detector.predict(speech, .5, 3, now=1)
    detector.reset()
    detector.reset()
    assert not detector.predict(speech, .5, 3, now=3)
    assert not detector.predict(speech, .95, 3, now=4)
    assert detector.predict(speech, .5, 3, now=5)
    assert len(frames) == 5 and resets == [True]
    assert np.count_nonzero(frames[1] == 0) == 320


@pytest.mark.parametrize(("filename", "heard"), [("hey_mycroft_test.wav", True), ("alexa_test.wav", False)])
def test_openwakeword_with_recorded_upstream_samples(filename, heard):
    fixture_dir = os.environ.get("FRIDAY_WAKE_FIXTURES")
    if not fixture_dir:
        pytest.skip("Set FRIDAY_WAKE_FIXTURES to the upstream ONNX/WAV fixture directory.")
    path = Path(fixture_dir)
    with wave.open(str(path / filename)) as source:
        assert source.getparams()[:3] == (1, 2, 16000)
        pcm = np.frombuffer(source.readframes(source.getnframes()), dtype="<i2").astype(np.float32) / 32768
    detector = keyword.Keyword(path / "hey_mycroft_v0.1.onnx")
    pcm = np.pad(pcm, (8000, 8000))
    hits = [detector.predict(pcm[at:at + 1600], .5, 2, now=at / 16000)
            for at in range(0, len(pcm), 1600)]
    assert any(hits) is heard
