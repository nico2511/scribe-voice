#!/usr/bin/env python3
"""
scribe-voice — worker de reconnaissance vocale local.

Processus Python permanent : PyAudio et le modèle faster-whisper restent chargés entre
les dictées. L'application parente pilote le worker via JSON Lines sur stdin/stdout.
"""

from __future__ import annotations

import faulthandler
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import traceback
import types
import wave
from typing import Any

# faster-whisper 1.2.1 importe PyAV au chargement de ``faster_whisper.audio`` (GPL via
# x264/x265 dans les roues Windows). On ne passe jamais par ``decode_audio`` : le micro
# fournit déjà du PCM 16 kHz mono, converti en ``np.ndarray`` float32 pour
# ``WhisperModel.transcribe``. Un module ``av`` factice suffit pour l'import du paquet.
_PYAV_STUB_ATTR = "__scribe_pyav_stub__"


def _install_pyav_import_stub() -> None:
    existing = sys.modules.get("av")
    if existing is not None and getattr(existing, _PYAV_STUB_ATTR, False):
        return
    if existing is not None and getattr(existing, "__file__", None):
        # PyAV réel déjà chargé (dev / tests) — ne pas écraser.
        return

    av = types.ModuleType("av")
    setattr(av, _PYAV_STUB_ATTR, True)

    error = types.ModuleType("av.error")

    class InvalidDataError(Exception):
        pass

    error.InvalidDataError = InvalidDataError
    av.error = error

    audio = types.ModuleType("av.audio")
    resampler = types.ModuleType("av.audio.resampler")
    resampler.AudioResampler = type("AudioResampler", (), {"__init__": lambda self, **_: None})
    audio.resampler = resampler
    fifo = types.ModuleType("av.audio.fifo")
    fifo.AudioFifo = type("AudioFifo", (), {})
    audio.fifo = fifo
    av.audio = audio

    def _pyav_disabled(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("PyAV désactivé dans scribe-voice (pas de decode_audio)")

    av.open = _pyav_disabled

    sys.modules["av"] = av
    sys.modules["av.error"] = error
    sys.modules["av.audio"] = audio
    sys.modules["av.audio.resampler"] = resampler
    sys.modules["av.audio.fifo"] = fifo


_install_pyav_import_stub()

from voice_silence import EndOnSilenceTracker, parse_end_on_silence_ms
from voice_keyword import (
    COMMAND_PROMPT,
    DEFAULT_KEYWORD,
    DEFAULT_KEYWORD_ALIASES,
    KeywordConfig,
    classify_confirmation,
    is_keyword_only,
    normalize_token,
    transcript_command_payload,
)

WORKER_VERSION = "1.4.0"
PROTOCOL_VERSION = 6

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DOWNLOAD_ROOT = os.path.join(
    os.path.expanduser("~"), "Documents", "scribe-voice", "models"
)
DEFAULT_LOG_ROOT = os.path.join(
    os.path.expanduser("~"), "Documents", "scribe-voice"
)

_logging_ready = False
_fault_fp: Any = None


def _default_log_dir(app_id: str | None = None) -> str:
    if app_id:
        return os.path.join(DEFAULT_LOG_ROOT, app_id)
    return DEFAULT_LOG_ROOT


def _ensure_logging(app_id: str | None = None) -> None:
    """Configure le journal fichier (lazy — aucun dossier créé à l'import du module)."""
    global _logging_ready, _fault_fp
    log_dir = _default_log_dir(app_id)
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, "voice_worker.log")
    if not _logging_ready:
        logging.basicConfig(
            filename=log_file,
            level=logging.DEBUG,
            format="%(asctime)s [%(levelname)s] %(message)s",
            encoding="utf-8",
            force=True,
        )
        _fault_fp = open(log_file, "a", encoding="utf-8")
        faulthandler.enable(file=_fault_fp, all_threads=True)
        _logging_ready = True
    else:
        for handler in logging.root.handlers:
            if isinstance(handler, logging.FileHandler):
                handler.baseFilename = os.path.abspath(log_file)
                handler.stream.close()
                handler.stream = open(log_file, "a", encoding="utf-8")

VALID_LANGUAGES = {
    "auto", "en", "fr", "de", "es", "it", "ja", "zh", "nl", "uk", "pt", "ru",
}
VALID_MODELS = {"tiny", "base", "small", "medium", "large-v3"}
VALID_DEVICES = {"auto", "cpu", "cuda"}
VALID_COMPUTE = {"int8", "int8_float16", "float16", "float32"}
VALID_PROFILES = {"fast", "balanced", "accurate"}

DEFAULT_CONFIG = {
    "language": "fr",
    "model_size": "small",
    "device": "auto",
    "compute_type": "int8",
    "transcription_profile": "fast",
    "max_record_seconds": 90,
    "models_dir": None,
    "offline": False,
    "app_id": None,
    "keyword": DEFAULT_KEYWORD,
    "keyword_aliases": list(DEFAULT_KEYWORD_ALIASES),
    "log_transcripts": False,
    "tts": "none",
    "tts_voice": "ff_siwis",
    "tts_offline": False,
}

VALID_TTS_MODES = {"none", "auto", "kokoro"}

_HF_REPO_PREFIX = "models--Systran--faster-whisper-"

PROFILE_PRESETS = {
    # Dictée : VAD souple — les pauses naturelles ne doivent pas tronquer la phrase.
    "fast": {
        "beam_size": 1,
        "best_of": 1,
        "vad_filter": True,
        "vad_parameters": {
            "min_silence_duration_ms": 1200,
            "min_speech_duration_ms": 120,
            "speech_pad_ms": 400,
        },
        "condition_on_previous_text": True,
        "no_speech_threshold": 0.6,
        "log_prob_threshold": -1.0,
    },
    "balanced": {
        "beam_size": 3,
        "best_of": 2,
        "vad_filter": True,
        "vad_parameters": {
            "min_silence_duration_ms": 900,
            "min_speech_duration_ms": 100,
            "speech_pad_ms": 350,
        },
        "condition_on_previous_text": True,
        "no_speech_threshold": 0.65,
        "log_prob_threshold": -1.2,
    },
    "accurate": {
        "beam_size": 5,
        "best_of": 3,
        "vad_filter": True,
        "vad_parameters": {
            "min_silence_duration_ms": 700,
            "min_speech_duration_ms": 80,
            "speech_pad_ms": 300,
        },
        "condition_on_previous_text": True,
        "no_speech_threshold": 0.7,
        "log_prob_threshold": -1.0,
    },
}

_emit_lock = threading.Lock()

def _is_keyword_only(text: str, config: dict[str, Any] | None = None) -> bool:
    """Vrai si le texte ne contient que le mot-clé (ou alias) configuré."""
    return is_keyword_only(text, config)


def log(msg: str) -> None:
    logging.info(msg)


def log_error(msg: str) -> None:
    logging.error(msg)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError("stdout write returned 0")
        view = view[n:]


def _force_utf8_stdio() -> None:
    """Passe stdout en binaire (Windows) pour que os.write(1, json) ne soit pas manglé.

    On ne réouvre pas sys.stdin/sys.stdout : un second wrapper sur le même fd
    peut fermer le pipe au GC. emit() écrit directement sur fd 1.
    """
    if sys.platform != "win32":
        return
    try:
        import msvcrt

        msvcrt.setmode(1, os.O_BINARY)
    except Exception as exc:
        log_error(f"stdio setmode stdout: {exc}")


def emit(payload: dict[str, Any]) -> None:
    """JSON UTF-8 sur fd 1 — ignore le wrapper texte / NullWriter PyInstaller."""
    data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    with _emit_lock:
        try:
            _write_all(1, data)
            return
        except (BrokenPipeError, OSError) as exc:
            log_error(f"emit fd1: {exc}")
        try:
            buf = getattr(sys.stdout, "buffer", None)
            if buf is not None:
                buf.write(data)
                buf.flush()
                return
            sys.stdout.write(data.decode("utf-8"))
            sys.stdout.flush()
        except (BrokenPipeError, OSError, AttributeError) as exc:
            log_error(f"emit stdout: {exc}")


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def _log_transcripts_enabled(config: dict[str, Any] | None = None) -> bool:
    """Vrai si le texte transcrit peut figurer dans voice_worker.log (débogage).

    Priorité : ``SCRIBE_VOICE_LOG_TRANSCRIPTS`` forcé à vrai (1, true, yes, on) ;
    sinon ``log_transcripts`` dans la config (après ``sanitize_config``) ; défaut faux.
    """
    env_raw = os.environ.get("SCRIBE_VOICE_LOG_TRANSCRIPTS")
    if env_raw is not None and str(env_raw).strip() and _coerce_bool(env_raw):
        return True
    if isinstance(config, dict):
        return _coerce_bool(config.get("log_transcripts", False))
    return False


def _sanitize_app_id(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    safe = re.sub(r"[^\w.\-]+", "_", text, flags=re.UNICODE)
    return safe[:120] or None


def _resolve_models_dir_from_env() -> str | None:
    raw = os.environ.get("SCRIBE_VOICE_MODELS_DIR")
    if not raw or not str(raw).strip():
        return None
    return os.path.abspath(os.path.expanduser(str(raw).strip()))


def _normalize_models_dir(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return os.path.abspath(os.path.expanduser(text))


def is_ct2_model_dir(path: str) -> bool:
    """Vrai si ``path`` ressemble à un dossier modèle CTranslate2 (faster-whisper)."""
    if not path or not os.path.isdir(path):
        return False
    for name in ("model.bin", "model.bin.index"):
        if os.path.isfile(os.path.join(path, name)):
            return True
    return False


def _hf_repo_dir_name(model_size: str) -> str:
    return f"{_HF_REPO_PREFIX}{model_size}"


def _find_hf_snapshot(models_root: str, model_size: str) -> str | None:
    """Cherche un snapshot Hugging Face sous ``models_root`` (cache plat ou hub/)."""
    repo = _hf_repo_dir_name(model_size)
    bases: list[str] = [models_root]
    hub = os.path.join(models_root, "hub")
    if os.path.isdir(hub):
        bases.append(hub)
    seen: set[str] = set()
    for base in bases:
        repo_path = os.path.join(base, repo)
        if repo_path in seen or not os.path.isdir(repo_path):
            continue
        seen.add(repo_path)
        snapshots = os.path.join(repo_path, "snapshots")
        if os.path.isdir(snapshots):
            for name in sorted(os.listdir(snapshots)):
                candidate = os.path.join(snapshots, name)
                if is_ct2_model_dir(candidate):
                    return candidate
        if is_ct2_model_dir(repo_path):
            return repo_path
    try:
        for entry in os.scandir(models_root):
            if not entry.is_dir():
                continue
            if entry.name != repo and not entry.name.startswith(repo):
                continue
            snapshots = os.path.join(entry.path, "snapshots")
            if os.path.isdir(snapshots):
                for name in sorted(os.listdir(snapshots)):
                    candidate = os.path.join(snapshots, name)
                    if is_ct2_model_dir(candidate):
                        return candidate
            if is_ct2_model_dir(entry.path):
                return entry.path
    except OSError:
        pass
    return None


def _flat_model_candidates(models_root: str, model_size: str) -> list[str]:
    names = (
        model_size,
        f"faster-whisper-{model_size}",
        f"whisper-{model_size}",
    )
    return [os.path.join(models_root, name) for name in names]


def resolve_whisper_model(
    config: dict[str, Any],
) -> tuple[str | None, str | None, str | None]:
    """Résout le chemin ou l'identifiant passé à ``WhisperModel``.

    Retourne ``(model_arg, download_root, error_message)``. Si ``error_message`` est
    renseigné, le chargement doit échouer sans appeler Hugging Face.
    """
    model_size = str(config.get("model_size") or DEFAULT_CONFIG["model_size"])
    offline = _coerce_bool(config.get("offline"))
    models_dir = _normalize_models_dir(config.get("models_dir"))
    if models_dir is None:
        models_dir = _resolve_models_dir_from_env()

    if models_dir is None:
        if offline:
            return (
                None,
                None,
                "Mode hors ligne : indiquez models_dir ou SCRIBE_VOICE_MODELS_DIR.",
            )
        return model_size, DEFAULT_DOWNLOAD_ROOT, None

    if not os.path.isdir(models_dir):
        return (
            None,
            None,
            f"Dossier modèles introuvable : {models_dir}",
        )

    if is_ct2_model_dir(models_dir):
        return models_dir, None, None

    for candidate in _flat_model_candidates(models_dir, model_size):
        if is_ct2_model_dir(candidate):
            return candidate, None, None

    hf_path = _find_hf_snapshot(models_dir, model_size)
    if hf_path:
        return hf_path, None, None

    if offline:
        tried = ", ".join(_flat_model_candidates(models_dir, model_size))
        return (
            None,
            None,
            (
                f"Modèle « {model_size} » introuvable dans {models_dir} "
                f"(dossiers essayés : {tried} ; cache HF {_hf_repo_dir_name(model_size)})."
            ),
        )

    return model_size, models_dir, None


def sanitize_config(data: dict[str, Any] | None) -> dict[str, Any]:
    cfg = DEFAULT_CONFIG.copy()
    if not isinstance(data, dict):
        return cfg
    for key in DEFAULT_CONFIG:
        if key in data:
            cfg[key] = data[key]
    language = str(cfg.get("language") or "fr").lower()
    cfg["language"] = language if language in VALID_LANGUAGES else "fr"
    model_size = str(cfg.get("model_size") or DEFAULT_CONFIG["model_size"]).lower()
    cfg["model_size"] = (
        model_size if model_size in VALID_MODELS else DEFAULT_CONFIG["model_size"]
    )
    device = str(cfg.get("device") or "auto").lower()
    cfg["device"] = device if device in VALID_DEVICES else "auto"
    compute_type = str(cfg.get("compute_type") or "int8").lower()
    cfg["compute_type"] = compute_type if compute_type in VALID_COMPUTE else "int8"
    profile = str(cfg.get("transcription_profile") or "fast").lower()
    cfg["transcription_profile"] = profile if profile in PROFILE_PRESETS else "fast"
    try:
        max_seconds = int(cfg.get("max_record_seconds"))
    except (TypeError, ValueError):
        max_seconds = DEFAULT_CONFIG["max_record_seconds"]
    cfg["max_record_seconds"] = max(0, min(max_seconds, 600))
    cfg["offline"] = _coerce_bool(cfg.get("offline"))
    cfg["log_transcripts"] = _coerce_bool(cfg.get("log_transcripts"))
    cfg["app_id"] = _sanitize_app_id(cfg.get("app_id"))
    kw = str(cfg.get("keyword") or DEFAULT_CONFIG["keyword"]).strip()
    cfg["keyword"] = kw[:120] if kw else DEFAULT_CONFIG["keyword"]
    if isinstance(data, dict) and "keyword_aliases" in data:
        raw_aliases = data.get("keyword_aliases")
        aliases: list[str] = []
        if isinstance(raw_aliases, list):
            for item in raw_aliases:
                s = str(item).strip()
                if s:
                    aliases.append(s[:120])
        cfg["keyword_aliases"] = aliases[:32]
    elif normalize_token(cfg["keyword"]) != normalize_token(DEFAULT_KEYWORD):
        cfg["keyword_aliases"] = []
    explicit_dir = data.get("models_dir") if isinstance(data, dict) else None
    if explicit_dir is not None and str(explicit_dir).strip():
        cfg["models_dir"] = _normalize_models_dir(explicit_dir)
    elif cfg.get("models_dir"):
        cfg["models_dir"] = _normalize_models_dir(cfg.get("models_dir"))
    else:
        cfg["models_dir"] = _resolve_models_dir_from_env()
    tts = str(cfg.get("tts") or "none").lower()
    cfg["tts"] = tts if tts in VALID_TTS_MODES else "none"
    voice = str(cfg.get("tts_voice") or DEFAULT_CONFIG["tts_voice"]).strip()
    cfg["tts_voice"] = voice[:120] if voice else DEFAULT_CONFIG["tts_voice"]
    if isinstance(data, dict) and "tts_offline" in data:
        cfg["tts_offline"] = _coerce_bool(data.get("tts_offline"))
    else:
        cfg["tts_offline"] = _coerce_bool(cfg.get("offline"))
    return cfg


def _wav_stats(path: str) -> tuple[float, float]:
    """Durée (s) et RMS int16 d'un WAV — pour ignorer silences / bips."""
    import array

    with wave.open(path, "rb") as wf:
        nframes = wf.getnframes()
        rate = wf.getframerate() or 16000
        width = wf.getsampwidth()
        frames = wf.readframes(nframes)
    duration = nframes / float(rate)
    if width != 2 or not frames:
        return duration, 0.0
    samples = array.array("h")
    try:
        samples.frombytes(frames)
    except Exception:
        return duration, 0.0
    if not samples:
        return duration, 0.0
    acc = 0.0
    for sample in samples:
        acc += sample * sample
    rms = (acc / len(samples)) ** 0.5
    return duration, rms


def _load_wav_mono_float32(path: str, expected_rate: int = 16000) -> Any:
    """Charge un WAV PCM mono int16 en ``np.ndarray`` float32 (sans PyAV)."""
    import numpy as np

    with wave.open(path, "rb") as wf:
        rate = wf.getframerate() or expected_rate
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        if channels != 1 or width != 2:
            raise ValueError(
                f"WAV attendu : mono int16 {expected_rate} Hz ; "
                f"reçu {channels} canal(x), {width} octets/échantillon, {rate} Hz"
            )
        if rate != expected_rate:
            raise ValueError(
                f"WAV à {rate} Hz : seul {expected_rate} Hz est pris en charge sans PyAV"
            )
        frames = wf.readframes(wf.getnframes())
    if not frames:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0


def detect_nvidia_gpu() -> bool:
    try:
        result = subprocess.run(
            ["nvidia-smi", "-L"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        return result.returncode == 0 and "GPU" in result.stdout
    except Exception:
        return False


def check_deps() -> tuple[bool, str | None]:
    try:
        import pyaudio  # noqa: F401
        # NumPy/OpenBLAS doit être importé sur le thread principal avant tout thread
        # de transcription (sinon blocage indéfini sous Windows en CI / exe).
        import numpy as np  # noqa: F401
        from faster_whisper import WhisperModel  # noqa: F401
        return True, None
    except ImportError as exc:
        return False, str(exc)


class AudioRecorder:
    """Enregistrement micro via PyAudio ; instance réutilisée entre les dictées."""

    def __init__(self) -> None:
        import pyaudio

        self.pyaudio = pyaudio
        self.audio = pyaudio.PyAudio()
        self.stream = None
        self.frames: list[bytes] = []
        self.is_recording = False
        self.format = pyaudio.paInt16
        self.channels = 1
        self.rate = 16000
        self.chunk = 1024
        self._lock = threading.Lock()
        self._on_chunk = None
        self._on_silence_stop = None

    def start(
        self,
        on_chunk=None,
        on_silence_stop=None,
    ) -> bool:
        if self.is_recording:
            return True
        with self._lock:
            self.frames = []
        self._on_chunk = on_chunk
        self._on_silence_stop = on_silence_stop
        self.is_recording = True
        try:
            self.stream = self.audio.open(
                format=self.format,
                channels=self.channels,
                rate=self.rate,
                input=True,
                frames_per_buffer=self.chunk,
            )
            threading.Thread(target=self._record_loop, daemon=True).start()
            log("Recording started")
            return True
        except Exception as exc:
            self.is_recording = False
            self.stream = None
            log_error(f"Microphone: {exc}")
            emit({"type": "error", "message": f"Microphone : {exc}"})
            return False

    def _record_loop(self) -> None:
        while self.is_recording and self.stream:
            try:
                data = self.stream.read(self.chunk, exception_on_overflow=False)
                with self._lock:
                    self.frames.append(data)
                if self._on_chunk and self._on_chunk(data):
                    stop_cb = self._on_silence_stop
                    if stop_cb:
                        stop_cb()
                    break
            except Exception as exc:
                log_error(f"record_loop: {exc}")
                break

    def stop(self) -> str | None:
        if not self.is_recording:
            return None
        self.is_recording = False
        log("Recording stopped")
        try:
            if self.stream:
                self.stream.stop_stream()
                self.stream.close()
                self.stream = None
        except Exception as exc:
            log_error(f"close stream: {exc}")

        with self._lock:
            frames = list(self.frames)
            self.frames = []

        if not frames:
            return None

        fd, path = tempfile.mkstemp(suffix=".wav", prefix="scribe_voice_")
        os.close(fd)
        try:
            with wave.open(path, "wb") as wf:
                wf.setnchannels(self.channels)
                wf.setsampwidth(self.audio.get_sample_size(self.format))
                wf.setframerate(self.rate)
                wf.writeframes(b"".join(frames))
            return path
        except Exception as exc:
            log_error(f"wav write: {exc}")
            emit({"type": "error", "message": f"Enregistrement WAV : {exc}"})
            try:
                os.remove(path)
            except Exception:
                pass
            return None

    def close(self) -> None:
        self.is_recording = False
        try:
            self.audio.terminate()
        except Exception:
            pass


class Transcriber:
    """Chargement du modèle Whisper une fois, transcription sur fichiers WAV."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.model = None
        self.loading = False
        self.loaded_event = threading.Event()
        self._transcribe_lock = threading.Lock()
        self._load_gen = 0
        threading.Thread(target=self._load_model, daemon=True).start()

    def _resolve_device(self) -> list[tuple[str, str]]:
        """Retourne des paires (device, compute_type) à essayer, CUDA puis CPU."""
        device_pref = (self.config.get("device") or "auto").lower()
        compute_pref = (self.config.get("compute_type") or "int8").lower()
        has_nvidia = detect_nvidia_gpu()

        if device_pref == "auto":
            device = "cuda" if has_nvidia else "cpu"
        else:
            device = device_pref
        if device == "cuda" and not has_nvidia:
            device = "cpu"

        candidates: list[tuple[str, str]] = []
        if device == "cuda":
            cuda_compute = "int8_float16" if compute_pref == "int8" else compute_pref
            candidates.append(("cuda", cuda_compute))
            candidates.append(("cpu", "int8"))
        else:
            cpu_compute = (
                "int8" if compute_pref in ("int8_float16", "float16") else compute_pref
            )
            candidates.append(("cpu", cpu_compute))
        return candidates

    def _load_model(self) -> None:
        from faster_whisper import WhisperModel

        self._load_gen += 1
        gen = self._load_gen
        self.loading = True
        self.loaded_event.clear()
        emit({"type": "model", "loading": True, "loaded": False})
        model_size = self.config.get("model_size")
        offline = _coerce_bool(self.config.get("offline"))
        model_arg, download_root, resolve_err = resolve_whisper_model(self.config)
        last_err: Exception | None = None
        loaded = False

        if resolve_err:
            log_error(resolve_err)
            emit({"type": "error", "message": f"Chargement modèle : {resolve_err}"})
            emit({"type": "model", "loading": False, "loaded": False})
            self.loaded_event.set()
            self.loading = False
            return

        try:
            for device, compute_type in self._resolve_device():
                if gen != self._load_gen:
                    log(f"Load gen {gen} cancelled")
                    return
                try:
                    log(
                        f"Loading Whisper ({model_arg!r}) on {device}/{compute_type}"
                        f" offline={offline} download_root={download_root!r}"
                    )
                    whisper_kwargs: dict[str, Any] = {
                        "device": device,
                        "compute_type": compute_type,
                    }
                    if download_root:
                        whisper_kwargs["download_root"] = download_root
                    if offline:
                        whisper_kwargs["local_files_only"] = True
                    model = WhisperModel(model_arg, **whisper_kwargs)
                    if gen != self._load_gen:
                        log(f"Load gen {gen} discarded after build")
                        return
                    self.model = model
                    log(f"Model loaded on {device}/{compute_type}")
                    emit({"type": "model", "loading": False, "loaded": True})
                    loaded = True
                    return
                except Exception as exc:
                    last_err = exc
                    log_error(f"model load failed ({device}/{compute_type}): {exc}")
                    continue

            self.model = None
            msg = f"Chargement modèle : {last_err}" if last_err else "Chargement modèle échoué"
            log_error(msg)
            emit({"type": "error", "message": msg})
            emit({"type": "model", "loading": False, "loaded": False})
        except Exception as exc:
            if gen == self._load_gen:
                self.model = None
                log_error(f"model load: {exc}\n{traceback.format_exc()}")
                emit({"type": "error", "message": f"Chargement modèle : {exc}"})
                emit({"type": "model", "loading": False, "loaded": False})
        finally:
            if gen == self._load_gen:
                self.loaded_event.set()
                self.loading = False
                if not loaded and self.model is None:
                    emit({"type": "model", "loading": False, "loaded": False})

    def reload(self, config: dict[str, Any]) -> None:
        prev = self.config
        same = (
            prev.get("model_size") == config.get("model_size")
            and prev.get("device") == config.get("device")
            and prev.get("compute_type") == config.get("compute_type")
            and prev.get("models_dir") == config.get("models_dir")
            and prev.get("offline") == config.get("offline")
        )
        self.config = config

        # Évite le double chargement init + preload (cause fréquente de plantage).
        if same:
            if self.model is not None:
                emit({"type": "model", "loading": False, "loaded": True})
                return
            if self.loading:
                log("reload skipped — chargement déjà en cours")
                return

        def _reload() -> None:
            with self._transcribe_lock:
                self.model = None
                self._load_model()

        threading.Thread(target=_reload, daemon=True).start()

    def transcribe(self, audio_path: str) -> str | None:
        if not self.model:
            if not self.loading and not self.loaded_event.is_set():
                return None
            if not self.loaded_event.wait(timeout=120):
                emit({"type": "error", "message": "Timeout chargement modèle Whisper"})
                return None
        if not self.model:
            return None

        duration, rms = _wav_stats(audio_path)
        log(f"Transcribing {audio_path} duration={duration:.2f}s rms={rms:.1f}")
        if duration < 0.35 or rms < 60:
            log("audio too short or too quiet — skip")
            return ""

        if duration < 8 and not self._has_speech(audio_path):
            log("no speech detected (VAD gate) — skip")
            return ""

        try:
            audio = _load_wav_mono_float32(audio_path)
        except Exception as exc:
            log_error(f"wav load: {exc}")
            emit({"type": "error", "message": f"Lecture WAV : {exc}"})
            return None

        with self._transcribe_lock:
            try:
                lang = self.config.get("language")
                if lang == "auto":
                    lang = None
                profile = self.config.get("transcription_profile") or "fast"
                preset = PROFILE_PRESETS.get(profile, PROFILE_PRESETS["fast"])
                # Les commandes courtes « mot-clé, … » durent 1–3 s : le VAD les avale souvent.
                use_vad = bool(preset["vad_filter"]) and duration >= 3.5
                text = self._transcribe_once(
                    audio,
                    lang,
                    preset,
                    duration=duration,
                    vad=use_vad,
                    condition=duration >= 3.5,
                )
                if not text and duration < 8:
                    log("empty transcript — retry without VAD")
                    text = self._transcribe_once(
                        audio,
                        lang,
                        preset,
                        duration=duration,
                        vad=False,
                        condition=False,
                        no_speech=0.35,
                    )
                if _is_keyword_only(text, self.config):
                    log("keyword-only transcript filtered — skip")
                    return ""
                if _log_transcripts_enabled(self.config):
                    log(f"Transcription done ({len(text)} chars): {text[:180]!r}")
                else:
                    log(f"Transcription done ({len(text)} chars)")
                return text
            except Exception as exc:
                log_error(f"transcribe: {exc}\n{traceback.format_exc()}")
                emit({"type": "error", "message": f"Transcription : {exc}"})
                return None

    def transcribe_confirmation(self, audio_path: str) -> str | None:
        """Transcription courte pour ``confirm`` (sans filtre mot-clé seul)."""
        if not self.model:
            if not self.loading and not self.loaded_event.is_set():
                return None
            if not self.loaded_event.wait(timeout=120):
                emit({"type": "error", "message": "Timeout chargement modèle Whisper"})
                return None
        if not self.model:
            return None

        duration, rms = _wav_stats(audio_path)
        log(f"Confirm transcribe {audio_path} duration={duration:.2f}s rms={rms:.1f}")
        if duration < 0.25 or rms < 60:
            return ""

        try:
            audio = _load_wav_mono_float32(audio_path)
        except Exception as exc:
            log_error(f"wav load (confirm): {exc}")
            emit({"type": "error", "message": f"Lecture WAV : {exc}"})
            return None

        with self._transcribe_lock:
            try:
                lang = self.config.get("language")
                if lang == "auto":
                    lang = None
                preset = PROFILE_PRESETS["fast"]
                text = self._transcribe_once(
                    audio,
                    lang,
                    preset,
                    duration=duration,
                    vad=False,
                    condition=False,
                    no_speech=0.35,
                )
                return text or ""
            except Exception as exc:
                log_error(f"transcribe_confirmation: {exc}\n{traceback.format_exc()}")
                emit({"type": "error", "message": f"Transcription : {exc}"})
                return None

    def _has_speech(self, audio_path: str) -> bool:
        """Détection Silero (faster-whisper) : parole présente dans le WAV 16 kHz."""
        try:
            import numpy as np
            from faster_whisper.vad import get_speech_timestamps

            with wave.open(audio_path, "rb") as wf:
                rate = wf.getframerate() or 16000
                if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
                    log("VAD gate: format WAV inattendu — assume speech")
                    return True
                frames = wf.readframes(wf.getnframes())
            if rate != 16000:
                log(f"VAD gate: sample rate {rate} — assume speech")
                return True
            audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
            timestamps = get_speech_timestamps(audio, sampling_rate=16000)
            return bool(timestamps)
        except Exception as exc:
            log(f"VAD gate failed — assume speech: {exc}")
            return True

    def _transcribe_once(
        self,
        audio: Any,
        lang: str | None,
        preset: dict[str, Any],
        *,
        duration: float,
        vad: bool,
        condition: bool,
        no_speech: float | None = None,
    ) -> str:
        kwargs: dict[str, Any] = {
            "beam_size": preset["beam_size"],
            "best_of": preset["best_of"],
            "language": lang,
            "condition_on_previous_text": (
                preset["condition_on_previous_text"] if condition else False
            ),
            "vad_filter": vad,
            "no_speech_threshold": (
                no_speech
                if no_speech is not None
                else preset["no_speech_threshold"]
            ),
            "log_prob_threshold": preset["log_prob_threshold"],
            "initial_prompt": KeywordConfig.from_config(self.config).initial_prompt(),
            "without_timestamps": True,
        }
        if vad:
            kwargs["vad_parameters"] = preset["vad_parameters"]
        if not self.model:
            return ""
        try:
            segments, _info = self.model.transcribe(audio, **kwargs)
        except TypeError:
            kwargs.pop("without_timestamps", None)
            segments, _info = self.model.transcribe(audio, **kwargs)
        segment_list = list(segments)
        if duration < 3.5:
            segment_list = [
                s
                for s in segment_list
                if getattr(s, "no_speech_prob", 0.0) <= 0.6
            ]
        return "".join(segment.text for segment in segment_list).strip()


class VoiceWorker:
    def __init__(self) -> None:
        self.config = sanitize_config(None)
        self.recorder: AudioRecorder | None = None
        self.transcriber: Transcriber | None = None
        self.recording = False
        self.auto_stop_timer: threading.Timer | None = None
        self._start_timer: threading.Timer | None = None
        self._starting = False
        self._transcribe_busy = False
        self._confirm_busy = False
        self._confirm_timer: threading.Timer | None = None
        self._confirm_finishing = False
        self._ptt_end_on_silence_ms: int | None = None
        self._silence_tracker: EndOnSilenceTracker | None = None
        self._tts: Any | None = None
        self._tts_preload_thread: threading.Thread | None = None
        self._speaking = False
        self._speak_thread: threading.Thread | None = None
        self._speak_lock = threading.Lock()

    def _tts_mode(self) -> str:
        return str(self.config.get("tts") or "none").lower()

    def _tts_active(self) -> bool:
        mode = self._tts_mode()
        if mode == "none":
            return False
        tts = self._get_tts()
        if tts is None:
            return mode == "kokoro"
        return tts.is_available()

    def _get_tts(self) -> Any | None:
        mode = self._tts_mode()
        if mode == "none":
            return None
        if self._tts is None:
            from voice_tts import VoiceTts

            self._tts = VoiceTts(
                voice=str(self.config.get("tts_voice") or "ff_siwis"),
                offline=_coerce_bool(self.config.get("tts_offline")),
            )
        return self._tts

    def _start_tts_preload(self) -> None:
        mode = self._tts_mode()
        if mode not in ("auto", "kokoro"):
            return
        tts = self._get_tts()
        if tts is None:
            return

        def _preload() -> None:
            try:
                tts.preload()
            except Exception as exc:
                log_error(f"tts preload: {exc}")
                if mode == "kokoro" and not tts.is_available():
                    emit({
                        "type": "error",
                        "message": "Synthèse vocale Kokoro indisponible.",
                    })

        self._tts_preload_thread = threading.Thread(
            target=_preload, name="tts-preload", daemon=True
        )
        self._tts_preload_thread.start()

    def init(self, config: dict[str, Any] | None) -> None:
        self.config = sanitize_config(config)
        _ensure_logging(self.config.get("app_id"))
        mode = self._tts_mode()
        if mode == "kokoro":
            tts = self._get_tts()
            if tts is not None and not tts.is_available():
                emit({
                    "type": "error",
                    "message": "Synthèse vocale Kokoro indisponible.",
                })
        if self.recorder is None:
            try:
                self.recorder = AudioRecorder()
            except Exception as exc:
                log_error(f"AudioRecorder: {exc}")
                emit({"type": "error", "message": f"Micro indisponible : {exc}"})
                return
        if self.transcriber is None:
            self.transcriber = Transcriber(self.config)
        else:
            self.transcriber.reload(self.config)
        self._start_tts_preload()
        emit({"type": "status", "recording": False, "depsOk": True})

    def toggle(self) -> None:
        if self.recording:
            self._stop()
        else:
            self._start()

    def start_ptt(self, end_on_silence_ms: int | None = None) -> None:
        """Démarre l'enregistrement push-to-talk (idempotent)."""
        if not self.recorder:
            emit({"type": "error", "message": "Worker non initialisé"})
            return
        if self._speaking:
            emit({
                "type": "error",
                "message": "Enregistrement impossible pendant la synthèse vocale.",
            })
            return
        if self._confirm_busy:
            emit({
                "type": "error",
                "message": "Confirmation en cours — patientez.",
            })
            return
        if self._transcribe_busy:
            emit({"type": "error", "message": "Transcription encore en cours — patientez."})
            return
        if self.recording:
            emit({"type": "recording", "active": True})
            return
        if self._starting:
            emit({"type": "recording", "active": True})
            return
        self._ptt_end_on_silence_ms = end_on_silence_ms
        self._start()

    def stop_ptt(self) -> None:
        """Arrête l'enregistrement push-to-talk (idempotent, sans transcription fantôme)."""
        if not self.recorder:
            emit({"type": "error", "message": "Worker non initialisé"})
            return
        if self._starting:
            if self._start_timer:
                self._start_timer.cancel()
                self._start_timer = None
            self._starting = False
            emit({"type": "recording", "active": False})
            return
        if not self.recording:
            emit({"type": "recording", "active": False})
            return
        self._stop()

    def _beep(self, freq: int, ms: int) -> None:
        def _run() -> None:
            try:
                import winsound

                winsound.Beep(freq, ms)
            except Exception as exc:
                log_error(f"beep: {exc}")

        threading.Thread(target=_run, daemon=True).start()

    def _start(self) -> None:
        if not self.recorder:
            emit({"type": "error", "message": "Worker non initialisé"})
            return
        if self._speaking:
            emit({
                "type": "error",
                "message": "Enregistrement impossible pendant la synthèse vocale.",
            })
            return
        if self._confirm_busy:
            emit({
                "type": "error",
                "message": "Confirmation en cours — patientez.",
            })
            return
        if self._transcribe_busy:
            emit({"type": "error", "message": "Transcription encore en cours — patientez."})
            return
        if self._starting:
            if self._start_timer:
                self._start_timer.cancel()
                self._start_timer = None
            self._starting = False
            emit({"type": "recording", "active": False})
            emit({"type": "transcript", "text": ""})
            return
        # Bip hors micro pour ne pas polluer l'audio / PortAudio
        self._beep(600, 160)
        self._starting = True

        def _begin() -> None:
            if not self._starting:
                return
            self._starting = False
            self._start_timer = None
            if not self.recorder or self.recording:
                return
            tracker = None
            on_chunk = None
            if self._ptt_end_on_silence_ms:
                tracker = EndOnSilenceTracker(
                    self._ptt_end_on_silence_ms,
                    chunk_samples=self.recorder.chunk,
                )
                self._silence_tracker = tracker
                on_chunk = tracker.feed
            if not self.recorder.start(
                on_chunk=on_chunk,
                on_silence_stop=self._end_on_silence_stop_ptt,
            ):
                self._silence_tracker = None
                return
            self.recording = True
            emit({"type": "recording", "active": True})
            max_seconds = int(self.config.get("max_record_seconds") or 0)
            if max_seconds > 0:
                if self.auto_stop_timer:
                    self.auto_stop_timer.cancel()
                self.auto_stop_timer = threading.Timer(max_seconds, self._auto_stop)
                self.auto_stop_timer.daemon = True
                self.auto_stop_timer.start()

        self._start_timer = threading.Timer(0.22, _begin)
        self._start_timer.daemon = True
        self._start_timer.start()

    def _auto_stop(self) -> None:
        if self.recording:
            self._stop()

    def _end_on_silence_stop_ptt(self) -> None:
        if self.recording:
            self._stop()

    def _stop(self) -> None:
        if not self.recording or not self.recorder:
            return
        self.recording = False
        self._silence_tracker = None
        self._ptt_end_on_silence_ms = None
        if self.auto_stop_timer:
            self.auto_stop_timer.cancel()
            self.auto_stop_timer = None
        emit({"type": "recording", "active": False})
        audio_path = self.recorder.stop()
        self._beep(400, 160)
        if not audio_path:
            emit({"type": "transcript", "text": ""})
            return
        self._transcribe_busy = True
        threading.Thread(
            target=self._process_audio, args=(audio_path,), daemon=True
        ).start()

    def _process_audio(self, audio_path: str) -> None:
        emit({"type": "transcribing", "active": True})
        text = ""
        try:
            if self.transcriber:
                text = self.transcriber.transcribe(audio_path) or ""
        except Exception as exc:
            log_error(f"process_audio: {exc}\n{traceback.format_exc()}")
            emit({"type": "error", "message": f"Transcription : {exc}"})
        finally:
            try:
                os.remove(audio_path)
            except Exception:
                pass
            emit({"type": "transcribing", "active": False})
            payload: dict[str, Any] = {"type": "transcript", "text": text}
            command = transcript_command_payload(text, self.config)
            if command:
                payload["command"] = command
            emit(payload)
            self._transcribe_busy = False

    def confirm(self, timeout_sec: float, end_on_silence_ms: int | None = None) -> None:
        if not self.recorder:
            emit({"type": "error", "message": "Worker non initialisé"})
            return
        if self.recording or self._starting:
            emit({
                "type": "error",
                "message": (
                    "Confirmation impossible : enregistrement dictée en cours."
                ),
            })
            return
        if self._transcribe_busy:
            emit({
                "type": "error",
                "message": (
                    "Confirmation impossible : transcription dictée en cours."
                ),
            })
            return
        if self._confirm_busy:
            emit({
                "type": "error",
                "message": "Confirmation déjà en cours — patientez.",
            })
            return
        if not self.transcriber:
            emit({"type": "error", "message": "Worker non initialisé"})
            return

        self._confirm_busy = True
        self._confirm_finishing = False

        def _finish() -> None:
            if self._confirm_finishing:
                return
            self._confirm_finishing = True
            self._confirm_timer = None
            audio_path = self.recorder.stop() if self.recorder else None
            if not audio_path:
                emit({
                    "type": "confirmation",
                    "answer": "unknown",
                    "text": "",
                })
                self._confirm_busy = False
                self._confirm_finishing = False
                return
            threading.Thread(
                target=self._process_confirmation,
                args=(audio_path,),
                daemon=True,
            ).start()

        tracker = None
        on_chunk = None
        if end_on_silence_ms:
            tracker = EndOnSilenceTracker(
                end_on_silence_ms,
                chunk_samples=self.recorder.chunk,
            )
            on_chunk = tracker.feed

        def _end_on_silence_confirm() -> None:
            if self._confirm_timer:
                self._confirm_timer.cancel()
                self._confirm_timer = None
            _finish()

        if not self.recorder.start(
            on_chunk=on_chunk,
            on_silence_stop=_end_on_silence_confirm,
        ):
            self._confirm_busy = False
            return

        if self._confirm_timer:
            self._confirm_timer.cancel()
        self._confirm_timer = threading.Timer(timeout_sec, _finish)
        self._confirm_timer.daemon = True
        self._confirm_timer.start()

    def _process_confirmation(self, audio_path: str) -> None:
        text = ""
        try:
            if self.transcriber:
                text = self.transcriber.transcribe_confirmation(audio_path) or ""
        except Exception as exc:
            log_error(f"process_confirmation: {exc}\n{traceback.format_exc()}")
            emit({"type": "error", "message": f"Confirmation : {exc}"})
        finally:
            try:
                os.remove(audio_path)
            except Exception:
                pass
            answer = classify_confirmation(text)
            emit({
                "type": "confirmation",
                "answer": answer,
                "text": text,
            })
            self._confirm_busy = False
            self._confirm_finishing = False

    def stop_speaking(self) -> None:
        tts = self._get_tts()
        if tts is not None:
            try:
                tts.stop()
            except Exception as exc:
                log_error(f"stop_speaking: {exc}")
        with self._speak_lock:
            thread = self._speak_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=30.0)

    def speak(
        self,
        text: str,
        *,
        voice: str | None = None,
        speed: float | None = None,
    ) -> None:
        if not str(text or "").strip():
            emit({"type": "error", "message": "Texte de synthèse vide."})
            return
        mode = self._tts_mode()
        if mode == "none":
            emit({"type": "error", "message": "Synthèse vocale désactivée."})
            return
        tts = self._get_tts()
        if tts is None or not tts.is_available():
            emit({"type": "error", "message": "Synthèse vocale indisponible."})
            return
        if self.recording or self._starting:
            emit({
                "type": "error",
                "message": "Synthèse impossible pendant un enregistrement.",
            })
            return

        with self._speak_lock:
            if self._speak_thread is not None and self._speak_thread.is_alive():
                if tts is not None:
                    tts.stop()
                self._speak_thread.join(timeout=30.0)

            def _run() -> None:
                self._speaking = True
                emit({"type": "speaking", "active": True})
                try:
                    tts.speak(text, voice=voice, speed=speed)
                except Exception as exc:
                    log_error(f"speak: {exc}\n{traceback.format_exc()}")
                    emit({"type": "error", "message": f"Synthèse vocale : {exc}"})
                finally:
                    self._speaking = False
                    emit({"type": "speaking", "active": False})

            self._speak_thread = threading.Thread(
                target=_run, name="worker-speak", daemon=True
            )
            self._speak_thread.start()

    def shutdown(self) -> None:
        log("shutdown")
        self.stop_speaking()
        if self.recorder:
            self.recorder.close()


def main() -> None:
    _force_utf8_stdio()
    _ensure_logging(None)
    log(f"Worker start pid={os.getpid()} python={sys.executable} frozen={getattr(sys, 'frozen', False)}")
    deps_ok, err = check_deps()
    if not deps_ok:
        emit({"type": "deps", "ok": False, "error": err})
        log_error(f"deps missing: {err}")
    else:
        emit({"type": "deps", "ok": True})

    worker = VoiceWorker()
    emit({
        "type": "ready",
        "version": WORKER_VERSION,
        "protocol": PROTOCOL_VERSION,
    })

    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                emit({"type": "error", "message": f"JSON invalide : {exc}"})
                continue

            if not isinstance(req, dict):
                emit({
                    "type": "error",
                    "message": "JSON invalide : un objet JSON est attendu",
                })
                continue

            cmd = req.get("cmd")
            log(f"cmd={cmd}")
            try:
                if cmd == "init":
                    worker.init(req.get("config"))
                elif cmd == "toggle":
                    worker.toggle()
                elif cmd == "start":
                    worker.start_ptt(
                        parse_end_on_silence_ms(req.get("end_on_silence_ms"))
                    )
                elif cmd == "stop":
                    worker.stop_ptt()
                elif cmd == "preload":
                    cfg = sanitize_config(req.get("config"))
                    worker.init(cfg)

                    def _preload_finish() -> None:
                        if worker.transcriber:
                            worker.transcriber.loaded_event.wait(timeout=300)
                            loaded = worker.transcriber.model is not None
                            emit({"type": "model", "loading": False, "loaded": loaded})

                    threading.Thread(target=_preload_finish, daemon=True).start()
                elif cmd == "shutdown":
                    worker.shutdown()
                    break
                elif cmd == "ping":
                    emit({"type": "pong"})
                elif cmd == "confirm":
                    raw_timeout = req.get("timeout", 4)
                    try:
                        timeout_sec = float(raw_timeout)
                    except (TypeError, ValueError):
                        timeout_sec = 4.0
                    timeout_sec = max(0.5, min(timeout_sec, 30.0))
                    worker.confirm(
                        timeout_sec,
                        parse_end_on_silence_ms(req.get("end_on_silence_ms")),
                    )
                elif cmd == "speak":
                    raw_speed = req.get("speed")
                    speed: float | None
                    try:
                        speed = float(raw_speed) if raw_speed is not None else None
                    except (TypeError, ValueError):
                        speed = None
                    voice = req.get("voice")
                    voice_str = str(voice).strip() if voice is not None else None
                    if voice_str == "":
                        voice_str = None
                    worker.speak(
                        str(req.get("text") or ""),
                        voice=voice_str,
                        speed=speed,
                    )
                elif cmd == "stop_speaking":
                    worker.stop_speaking()
                else:
                    emit({"type": "error", "message": f"Commande inconnue : {cmd}"})
            except Exception as exc:
                log_error(f"cmd handler: {exc}\n{traceback.format_exc()}")
                emit({"type": "error", "message": f"Worker : {exc}"})
    except Exception as exc:
        log_error(f"main loop: {exc}\n{traceback.format_exc()}")
        emit({"type": "error", "message": f"Worker fatal : {exc}"})
    finally:
        log("Worker exit")


if __name__ == "__main__":
    main()
