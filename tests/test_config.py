"""Tests de sanitize_config, emit et du choix device/compute (sans GPU)."""
from __future__ import annotations

import json

import pytest

import voice_worker as vw


def test_defaults():
    assert vw.sanitize_config(None) == vw.DEFAULT_CONFIG
    assert vw.sanitize_config("pas un dict") == vw.DEFAULT_CONFIG


def test_valid_values_kept_and_normalized():
    cfg = vw.sanitize_config({
        "language": "EN", "model_size": "Large-V3", "device": "CPU",
        "compute_type": "FLOAT32", "transcription_profile": "Accurate",
        "max_record_seconds": "30", "inconnu": 1,
    })
    assert cfg == {
        "language": "en",
        "model_size": "large-v3",
        "device": "cpu",
        "compute_type": "float32",
        "transcription_profile": "accurate",
        "max_record_seconds": 30,
        "models_dir": None,
        "offline": False,
        "app_id": None,
        "keyword": "Majordome",
        "keyword_aliases": list(vw.DEFAULT_CONFIG["keyword_aliases"]),
        "log_transcripts": False,
        "tts": "none",
        "tts_voice": "ff_siwis",
        "tts_offline": False,
    }


def test_log_transcripts_in_config():
    assert vw.sanitize_config({"log_transcripts": True})["log_transcripts"] is True
    assert vw.sanitize_config({"log_transcripts": "yes"})["log_transcripts"] is True
    assert vw.sanitize_config({})["log_transcripts"] is False


@pytest.mark.parametrize(
    "env,config,expected",
    [
        (None, {"log_transcripts": True}, True),
        (None, {"log_transcripts": False}, False),
        ("0", {"log_transcripts": True}, True),
        ("1", {"log_transcripts": False}, True),
    ],
)
def test_log_transcripts_priority(monkeypatch, env, config, expected):
    monkeypatch.delenv("SCRIBE_VOICE_LOG_TRANSCRIPTS", raising=False)
    if env is not None:
        monkeypatch.setenv("SCRIBE_VOICE_LOG_TRANSCRIPTS", env)
    cfg = vw.sanitize_config(config)
    assert vw._log_transcripts_enabled(cfg) is expected


def test_keyword_aliases_in_config_replaces_default():
    custom = vw.sanitize_config({"keyword_aliases": ["alias-a"]})
    assert custom["keyword_aliases"] == ["alias-a"]
    empty = vw.sanitize_config({"keyword_aliases": []})
    assert empty["keyword_aliases"] == []


def test_custom_keyword_without_aliases_drops_majordome_defaults():
    cfg = vw.sanitize_config({"keyword": "Jarvis"})
    assert cfg["keyword"] == "Jarvis"
    assert cfg["keyword_aliases"] == []


def test_default_aliases_only_with_default_keyword():
    import voice_keyword as vk

    assert vw.sanitize_config({})["keyword_aliases"] == list(
        vw.DEFAULT_CONFIG["keyword_aliases"]
    )
    assert vw.sanitize_config({"keyword": "Majordome"})["keyword_aliases"] == list(
        vw.DEFAULT_CONFIG["keyword_aliases"]
    )
    assert vw.sanitize_config({"keyword": "MAJORDÔME"})["keyword_aliases"] == list(
        vw.DEFAULT_CONFIG["keyword_aliases"]
    )
    jarvis = vk.KeywordConfig.from_config(vw.sanitize_config({"keyword": "Jarvis"}))
    assert jarvis.parse_command("Major d'homme, ouvre.") is None
    assert jarvis.parse_command("Jarvis, ouvre.") == {
        "keyword": "Jarvis",
        "text": "ouvre.",
    }


def test_invalid_values_fall_back():
    cfg = vw.sanitize_config({
        "language": "klingon", "model_size": "huge", "device": "tpu",
        "compute_type": "int4", "transcription_profile": "turbo",
        "max_record_seconds": "abc",
    })
    assert cfg == vw.DEFAULT_CONFIG


@pytest.mark.parametrize("raw,expected", [(-5, 0), (0, 0), (600, 600), (10_000, 600)])
def test_max_record_seconds_clamped(raw, expected):
    assert vw.sanitize_config({"max_record_seconds": raw})["max_record_seconds"] == expected


def test_emit_writes_one_utf8_json_line(capfd):
    vw.emit({"type": "transcript", "text": "Scribe, résume « ça »."})
    out = capfd.readouterr().out
    assert out.endswith("\n") and out.count("\n") == 1
    assert json.loads(out) == {"type": "transcript", "text": "Scribe, résume « ça »."}
    assert "résume" in out  # ensure_ascii=False


@pytest.mark.parametrize("device,compute,gpu,expected", [
    ("auto", "int8", False, [("cpu", "int8")]),
    ("auto", "int8", True, [("cuda", "int8_float16"), ("cpu", "int8")]),
    ("cuda", "float16", False, [("cpu", "int8")]),
    ("cuda", "float16", True, [("cuda", "float16"), ("cpu", "int8")]),
    ("cpu", "float32", True, [("cpu", "float32")]),
])
def test_resolve_device(monkeypatch, device, compute, gpu, expected):
    monkeypatch.setattr(vw, "detect_nvidia_gpu", lambda: gpu)
    t = vw.Transcriber.__new__(vw.Transcriber)
    t.config = {"device": device, "compute_type": compute}
    assert t._resolve_device() == expected
