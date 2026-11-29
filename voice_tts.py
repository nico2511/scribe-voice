"""Synthèse vocale locale Kokoro + lecture via sounddevice (architecture injectable pour tests)."""
from __future__ import annotations

import os
import threading
from typing import Any, Callable

DEFAULT_VOICE = "ff_siwis"
KOKORO_LANG_CODE = "f"
KOKORO_MODEL_ID = "hexgrad/Kokoro-82M"
KOKORO_SAMPLE_RATE = 24_000

SynthesizeFn = Callable[[str, str], Any | None]
PlayFn = Callable[[Any, int], None]
StopPlaybackFn = Callable[[], None]
PipelineFactory = Callable[[], Any]


class VoiceTts:
    """Encapsule Kokoro + sounddevice ; backend et callbacks remplaçables pour les tests."""

    def __init__(
        self,
        *,
        voice: str = DEFAULT_VOICE,
        offline: bool = False,
        pipeline_factory: PipelineFactory | None = None,
        synthesize: SynthesizeFn | None = None,
        play: PlayFn | None = None,
        stop_playback: StopPlaybackFn | None = None,
    ) -> None:
        self.voice = voice
        self.offline = offline
        self._pipeline_factory = pipeline_factory
        self._synthesize_fn = synthesize
        self._play_fn = play
        self._stop_playback_fn = stop_playback
        self._pipeline: Any | None = None
        self._available: bool | None = None
        self._play_ok: bool | None = None
        self._preload_lock = threading.Lock()
        self._preloaded = False
        self._interrupt = threading.Event()
        self._speak_lock = threading.Lock()

    def is_available(self) -> bool:
        if self._available is not None:
            return self._available
        if self._synthesize_fn is not None and self._play_fn is not None:
            self._available = True
            return True
        try:
            from kokoro import KPipeline  # noqa: F401
            import sounddevice  # noqa: F401
        except Exception:
            self._available = False
            return False
        self._available = True
        return True

    def _apply_offline_env(self) -> None:
        if self.offline:
            os.environ["HF_HUB_OFFLINE"] = "1"
            os.environ["TRANSFORMERS_OFFLINE"] = "1"

    def _get_pipeline(self) -> Any | None:
        if self._pipeline is not None:
            return self._pipeline
        if not self.is_available():
            return None
        if self._pipeline_factory is not None:
            try:
                self._pipeline = self._pipeline_factory()
            except Exception:
                self._available = False
                return None
            return self._pipeline
        try:
            from kokoro import KPipeline

            self._apply_offline_env()
            self._pipeline = KPipeline(
                lang_code=KOKORO_LANG_CODE,
                repo_id=KOKORO_MODEL_ID,
            )
        except Exception:
            self._available = False
            return None
        return self._pipeline

    def preload(self) -> None:
        with self._preload_lock:
            if self._preloaded:
                return
            if not self.is_available():
                return
            if self._synthesize_fn is not None and self._play_fn is not None:
                self._preloaded = True
                return
            pipeline = self._get_pipeline()
            if pipeline is None:
                self._available = False
                return
            if self._synthesize_fn is None:
                try:
                    for _ in pipeline(".", voice=self.voice):
                        break
                except Exception:
                    self._available = False
                    return
            self._preloaded = True

    def stop(self) -> None:
        self._interrupt.set()
        if self._stop_playback_fn is not None:
            try:
                self._stop_playback_fn()
            except Exception:
                pass
        else:
            try:
                import sounddevice as sd

                sd.stop()
            except Exception:
                self._play_ok = False

    def speak(self, text: str, *, voice: str | None = None, speed: float | None = None) -> None:
        if not text or not text.strip():
            return
        if not self.is_available():
            return
        use_voice = voice or self.voice
        with self._speak_lock:
            self._interrupt.clear()
            audio = self._synthesize(text, use_voice, speed)
            if audio is None:
                return
            self._play_blocking(audio)

    def _synthesize(
        self, text: str, voice: str, speed: float | None
    ) -> Any | None:
        if self._synthesize_fn is not None:
            return self._synthesize_fn(text, voice)
        pipeline = self._get_pipeline()
        if pipeline is None:
            return None
        try:
            import numpy as np
        except Exception:
            return None
        chunks: list[Any] = []
        kwargs: dict[str, Any] = {"voice": voice}
        if speed is not None:
            kwargs["speed"] = speed
        try:
            for _gs, _ps, chunk in pipeline(text, **kwargs):
                if self._interrupt.is_set():
                    return None
                chunks.append(chunk)
        except Exception:
            self._available = False
            return None
        if not chunks or self._interrupt.is_set():
            return None
        return np.concatenate(chunks)

    def _play_blocking(self, audio: Any) -> None:
        if self._interrupt.is_set():
            return
        if self._play_fn is not None:
            self._play_fn(audio, KOKORO_SAMPLE_RATE)
            return
        try:
            import sounddevice as sd

            sd.play(audio, KOKORO_SAMPLE_RATE)
            while not self._interrupt.is_set():
                try:
                    if not sd.get_stream().active:
                        break
                except Exception:
                    break
                sd.sleep(50)
            if self._interrupt.is_set():
                sd.stop()
            else:
                sd.wait()
        except Exception:
            self._play_ok = False