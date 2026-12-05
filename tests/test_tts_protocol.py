"""Protocole 6 : TTS worker, commandes speak / stop_speaking, integrations lanceur."""
from __future__ import annotations

import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(EXAMPLES))

import voice_launcher as vl  # noqa: E402
import voice_launcher_gui as vlg  # noqa: E402
import voice_tts  # noqa: E402
import voice_worker as vw  # noqa: E402

INIT = {"cmd": "init", "config": {"language": "fr", "model_size": "base", "device": "cpu"}}


def test_protocol_version_is_six() -> None:
    assert vw.PROTOCOL_VERSION == 6


def test_default_tts_none_is_backward_compatible(worker_factory) -> None:
    w = worker_factory()
    ready = w.wait_type("ready")
    assert ready.get("protocol") == 6
    w.send(INIT)
    w.wait_type("status")
    w.drain(2.0)
    w.send({"cmd": "speak", "text": "salut"})
    err = w.wait_type("error")
    assert "désactivée" in err.get("message", "").lower() or "desactivee" in err.get(
        "message", ""
    ).lower()
    w.send({"cmd": "shutdown"})
    w.close()


class _FakeTts:
    def __init__(self) -> None:
        self._available = True
        self._speak_started = threading.Event()
        self._speak_release = threading.Event()
        self.stop_calls = 0

    def is_available(self) -> bool:
        return self._available

    def preload(self) -> None:
        pass

    def speak(self, text: str, *, voice: str | None = None, speed: float | None = None) -> None:
        self._speak_started.set()
        self._speak_release.wait(timeout=5.0)

    def stop(self) -> None:
        self.stop_calls += 1
        self._speak_release.set()


def _collect_emits(worker: vw.VoiceWorker) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    original = vw.emit

    def _emit(evt: dict[str, Any]) -> None:
        out.append(dict(evt))
        original(evt)

    vw.emit = _emit  # type: ignore[assignment]
    return out


def test_speak_emits_speaking_true_then_false() -> None:
    worker = vw.VoiceWorker()
    fake = _FakeTts()
    worker.config = vw.sanitize_config({"tts": "auto"})
    worker._tts = fake

    events: list[dict[str, Any]] = []
    real_emit = vw.emit

    def emit(evt: dict[str, Any]) -> None:
        events.append(dict(evt))
        real_emit(evt)

    with patch.object(vw, "emit", side_effect=emit):
        worker.init(worker.config)
        worker.speak("bonjour")
        fake._speak_started.wait(timeout=2.0)
        assert {"type": "speaking", "active": True} in events
        fake._speak_release.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if {"type": "speaking", "active": False} in events:
                break
            time.sleep(0.02)
        assert {"type": "speaking", "active": False} in events


def test_stop_speaking_interrupts() -> None:
    worker = vw.VoiceWorker()
    fake = _FakeTts()
    worker.config = vw.sanitize_config({"tts": "auto"})
    worker._tts = fake
    worker.speak("long texte")
    fake._speak_started.wait(timeout=2.0)
    worker.stop_speaking()
    assert fake.stop_calls >= 1


def test_start_rejected_while_speaking(worker_factory) -> None:
    worker = vw.VoiceWorker()
    fake = _FakeTts()
    worker.config = vw.sanitize_config({"tts": "auto", "device": "cpu", "model_size": "base"})
    worker._tts = fake
    worker.recorder = MagicMock()

    errors: list[str] = []

    def emit(evt: dict[str, Any]) -> None:
        if evt.get("type") == "error":
            errors.append(str(evt.get("message", "")))

    with patch.object(vw, "emit", side_effect=emit):
        worker.speak("lecture")
        fake._speak_started.wait(timeout=2.0)
        worker.start_ptt(None)
        fake._speak_release.set()
        worker.stop_speaking()

    assert any("synthèse vocale" in m.lower() or "synthese vocale" in m.lower() for m in errors)


def test_speak_rest_prefix_reads_rest(capsys: pytest.CaptureFixture[str]) -> None:
    entries = [
        {
            "phrases": ["répète", "repete", "lis"],
            "match": "prefix",
            "action": {"type": "speak_rest"},
            "confirm": False,
        }
    ]
    spoken: list[str] = []

    class TrackSpeaker(vl.Speaker):
        def announce(self, text: str) -> None:
            spoken.append(text)
            print(text, flush=True)

    vl.handle_command(
        MagicMock(),
        "répète bonjour tout le monde",
        entries,
        dry_run=False,
        speaker=TrackSpeaker(mode="none"),
    )
    assert spoken == ["bonjour tout le monde"]


def test_repeat_next_two_step_flow() -> None:
    entries = [
        {
            "phrases": ["répète ce que je vais dire"],
            "action": {"type": "repeat_next"},
            "confirm": False,
        }
    ]
    timeline: list[str] = []

    class Sess:
        recording = False

        def send(self, obj: dict[str, Any]) -> None:
            timeline.append(f"send:{obj.get('cmd')}")

        def wait_for(self, pred, timeout: float = 60.0) -> dict[str, Any]:
            if obj := pred({"type": "recording", "active": False}):
                return obj
            return {"type": "transcript", "text": "ma phrase"}

    class Spk:
        def announce_and_wait(self, text: str) -> None:
            timeline.append(f"announce:{text}")

        def announce(self, text: str) -> None:
            timeline.append(f"speak:{text}")

    with patch.object(vl, "_listen_and_transcript", return_value="ma phrase"):
        vl.handle_command(
            Sess(),
            "répète ce que je vais dire",
            entries,
            dry_run=False,
            speaker=Spk(),
        )
    assert timeline[0] == f"announce:{vl.REPEAT_NEXT_PROMPT}"
    assert "speak:ma phrase" in timeline


def test_voice_tts_injectable_without_kokoro() -> None:
    played: list[Any] = []

    tts = voice_tts.VoiceTts(
        synthesize=lambda text, voice: b"\x00\x01",
        play=lambda audio, rate: played.append((audio, rate)),
        stop_playback=lambda: None,
    )
    assert tts.is_available()
    tts.preload()
    tts.speak("test")
    assert played


def test_gui_command_pipeline_clears_parole_after_repeat_style_tts() -> None:
    """repeat_next : speaking:false arrive pendant le pipeline ; l'état doit revenir à Prêt."""

    app = object.__new__(vlg.VoiceLauncherGuiApp)
    app.ctx = vlg.LauncherContext()
    app.fsm = vlg.LauncherStateMachine(vlg.LauncherState.PRET)
    app.ctx.state = app.fsm.state
    app._status_canvas = MagicMock()
    app._status_oval = 0
    app._status_label = MagicMock()
    app._action_var = MagicMock()
    app._result_var = MagicMock()
    app._schedule_ui = lambda fn: fn()
    app._log_line = lambda _msg: None
    app._command_lock = threading.Lock()
    app._session = MagicMock()
    app._speaker = MagicMock()
    app._entries = []
    app.args = MagicMock(
        dry_run=False,
        confirm_timeout=30.0,
        verbose=False,
        end_on_silence_ms=700,
    )
    app.ctx.end_on_silence_supported = True

    def set_state(state: vlg.LauncherState) -> None:
        app.fsm.transition(state)
        app.ctx.state = app.fsm.state

    app._set_state = set_state  # type: ignore[method-assign]

    def fake_handle_command(*_a: Any, **_k: Any) -> None:
        app._handle_worker_event({"type": "speaking", "active": True})
        app._handle_worker_event({"type": "speaking", "active": False})
        assert app.ctx.state == vlg.LauncherState.PAROLE

    with patch.object(vl, "handle_command", side_effect=fake_handle_command):
        app._run_command_pipeline("fais-moi écouter")

    assert not app.ctx.command_pipeline_active
    assert app.ctx.state == vlg.LauncherState.PRET


def test_gui_speaking_event_sets_parole() -> None:
    app = object.__new__(vlg.VoiceLauncherGuiApp)
    app.ctx = vlg.LauncherContext()
    app.ctx.command_pipeline_active = False
    app.fsm = vlg.LauncherStateMachine(vlg.LauncherState.PRET)
    app._status_canvas = MagicMock()
    app._status_oval = 0
    app._status_label = MagicMock()
    app._schedule_ui = lambda fn: fn()

    def set_state(state: vlg.LauncherState) -> None:
        app._set_state_inner(state)

    app._set_state_inner = lambda state: (
        app.fsm.transition(state),
        setattr(app.ctx, "state", app.fsm.state),
    )
    app._set_state = set_state  # type: ignore[method-assign]

    app._handle_worker_event({"type": "speaking", "active": True})
    assert app.ctx.state == vlg.LauncherState.PAROLE
    app._handle_worker_event({"type": "speaking", "active": False})
    assert app.ctx.state == vlg.LauncherState.PRET


def test_gui_read_last_phrase_uses_worker_when_protocol_six() -> None:
    app = object.__new__(vlg.VoiceLauncherGuiApp)
    app.ctx = vlg.LauncherContext(last_phrase="derniere")
    app._session = MagicMock()
    called: queue.Queue[str] = queue.Queue()

    class Spk(vl.Speaker):
        def uses_worker_tts(self) -> bool:
            return True

        def _speak_via_worker(self, text: str, **kwargs: Any) -> None:
            called.put(text)

    app._speaker = Spk(mode="auto")
    app._on_read_last_phrase()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            assert called.get_nowait() == "derniere"
            break
        except queue.Empty:
            time.sleep(0.05)
    else:
        pytest.fail("speak via worker non appele")


def test_build_launcher_init_config_includes_tts() -> None:
    args = vl.parse_args(["--tts", "auto"])
    cfg = vl.build_launcher_init_config(args)
    assert cfg.get("tts") == "auto"
    assert cfg.get("tts_voice") == "ff_siwis"
    assert cfg.get("tts_offline") is True


def test_build_launcher_init_config_none_omits_tts() -> None:
    args = vl.parse_args(["--tts", "none"])
    cfg = vl.build_launcher_init_config(args)
    assert "tts" not in cfg