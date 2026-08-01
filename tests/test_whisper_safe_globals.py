import sys
import pathlib

sys.path.append(str(pathlib.Path(__file__).resolve().parents[1]))

import types
import collections

from src.pipeline import whisper_transcribe


def test_configure_torch_safe_globals_includes_defaultdict(monkeypatch):
    captured = {}

    def add_safe_globals(objs):
        captured["objs"] = list(objs)

    class FakeTorchVersion:
        pass

    fake_torch = types.SimpleNamespace(
        serialization=types.SimpleNamespace(add_safe_globals=add_safe_globals),
        torch_version=types.SimpleNamespace(TorchVersion=FakeTorchVersion),
    )

    class FakeListConfig:
        pass

    class FakeDictConfig:
        pass

    class FakeContainerMetadata:
        pass

    class FakeMetadata:
        pass

    class FakeAnyNode:
        pass

    fake_omegaconf = types.SimpleNamespace(
        listconfig=types.SimpleNamespace(ListConfig=FakeListConfig),
        dictconfig=types.SimpleNamespace(DictConfig=FakeDictConfig),
        base=types.SimpleNamespace(ContainerMetadata=FakeContainerMetadata, Metadata=FakeMetadata),
        nodes=types.SimpleNamespace(AnyNode=FakeAnyNode),
    )

    class FakeIntrospection:
        pass

    class FakeSpecifications:
        pass

    class FakeTask:
        pass

    # Provide a minimal fake pyannote import path used by whisper_transcribe.
    fake_pyannote = types.ModuleType("pyannote")
    fake_pyannote_audio = types.ModuleType("pyannote.audio")
    fake_pyannote_audio_core = types.ModuleType("pyannote.audio.core")
    fake_pyannote_audio_core_model = types.ModuleType("pyannote.audio.core.model")
    fake_pyannote_audio_core_task = types.ModuleType("pyannote.audio.core.task")

    fake_pyannote_audio_core_model.Introspection = FakeIntrospection
    fake_pyannote_audio_core_task.Specifications = FakeSpecifications
    fake_pyannote_audio_core_task.Task = FakeTask

    monkeypatch.setitem(sys.modules, "pyannote", fake_pyannote)
    monkeypatch.setitem(sys.modules, "pyannote.audio", fake_pyannote_audio)
    monkeypatch.setitem(sys.modules, "pyannote.audio.core", fake_pyannote_audio_core)
    monkeypatch.setitem(sys.modules, "pyannote.audio.core.model", fake_pyannote_audio_core_model)
    monkeypatch.setitem(sys.modules, "pyannote.audio.core.task", fake_pyannote_audio_core_task)

    # Inject fakes so the helper doesn't import real torch/omegaconf.
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "omegaconf", fake_omegaconf)

    whisper_transcribe._configure_torch_safe_globals_for_pyannote()

    assert "objs" in captured
    assert collections.defaultdict in captured["objs"]
    assert list in captured["objs"]
    assert dict in captured["objs"]
    assert int in captured["objs"]
    assert str in captured["objs"]
    assert float in captured["objs"]
    assert bool in captured["objs"]
    assert tuple in captured["objs"]
    assert set in captured["objs"]
    assert FakeAnyNode in captured["objs"]
    assert FakeMetadata in captured["objs"]
    assert FakeTorchVersion in captured["objs"]
    assert FakeIntrospection in captured["objs"]
    assert FakeSpecifications in captured["objs"]
    assert FakeTask in captured["objs"]

