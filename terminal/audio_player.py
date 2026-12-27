import asyncio
import logging
import math
import os
import queue
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import wave
from pathlib import Path
from typing import Any

from config import TerminalConfig

logger = logging.getLogger(__name__)

SOUNDS_DIR = Path(__file__).resolve().parent / "sounds"
SAMPLE_RATE = 22050

# Synthesized pleasant tone sequences: (freq_hz, duration_sec, gain)
SFX_PATTERNS: dict[str, list[tuple[float, float, float]]] = {
    "success": [(587.33, 0.08, 0.45), (880.0, 0.14, 0.5)],
    "info": [(659.25, 0.12, 0.4)],
    "warn": [(523.25, 0.09, 0.42), (392.0, 0.13, 0.4)],
    "error": [(260.0, 0.11, 0.5), (0.0, 0.05, 0.0), (220.0, 0.16, 0.5)],
    "call": [
        (523.25, 0.10, 0.5),
        (659.25, 0.10, 0.5),
        (783.99, 0.10, 0.5),
        (1046.50, 0.24, 0.55),
    ],
}


def _write_wav(path: Path, notes: list[tuple[float, float, float]]) -> None:
    frames = bytearray()
    for freq, dur, gain in notes:
        total_samples = max(1, int(SAMPLE_RATE * dur))
        fade_samples = min(int(SAMPLE_RATE * 0.012), total_samples // 3)
        for i in range(total_samples):
            if freq <= 0 or gain <= 0:
                sample = 0.0
            else:
                env = 1.0
                if fade_samples > 0:
                    if i < fade_samples:
                        env = i / fade_samples
                    elif i >= total_samples - fade_samples:
                        env = (total_samples - 1 - i) / fade_samples
                sample = math.sin(2.0 * math.pi * freq * (i / SAMPLE_RATE)) * gain * env
            pcm = max(-32767, min(32767, int(sample * 32767)))
            frames.extend(struct.pack("<h", pcm))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(frames))


def ensure_default_sounds(sounds_dir: Path | None = None) -> dict[str, Path]:
    """Generate built-in WAV cue files if missing, preserving any user-supplied .wav files."""
    target_dir = sounds_dir or SOUNDS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for name, notes in SFX_PATTERNS.items():
        wav_path = target_dir / f"{name}.wav"
        if not wav_path.exists():
            _write_wav(wav_path, notes)
        paths[name] = wav_path
    return paths


def _clean_tts_text(text: str) -> str:
    return text.replace("·", "，").replace("...", "").replace("…", "").strip()


class AudioPlayer:
    """Async daemon audio engine supporting WAV cues and multi-engine Chinese TTS."""

    def __init__(
        self,
        config: TerminalConfig,
        sounds_dir: Path | None = None,
        enable_playback: bool = True,
    ) -> None:
        self._config = config
        self._sounds_dir = sounds_dir or SOUNDS_DIR
        self._sound_paths = ensure_default_sounds(self._sounds_dir)
        self._enable_playback = enable_playback
        self._queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._mixer_ready = False
        self._sounds: dict[str, Any] = {}
        self._last_calling_key: tuple[tuple[str, int], ...] = ()
        self._state_lock = threading.Lock()
        self._tts_cache_dir = Path(tempfile.gettempdir()) / "maimai_dx_tts"
        self._tts_cache_dir.mkdir(parents=True, exist_ok=True)

    def start(self) -> None:
        if not self._config.enable_audio and not self._config.enable_tts:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="audio-player", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._queue.put(("stop", ""))
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def _init_mixer(self) -> None:
        if not self._enable_playback or self._mixer_ready:
            return
        try:
            import pygame

            if not pygame.mixer.get_init():
                pygame.mixer.init(frequency=SAMPLE_RATE, size=-16, channels=1, buffer=512)
            for name, path in self._sound_paths.items():
                snd = pygame.mixer.Sound(str(path))
                snd.set_volume(self._config.audio_volume)
                self._sounds[name] = snd
            self._mixer_ready = True
            logger.info("Audio mixer initialized (volume=%.2f)", self._config.audio_volume)
        except Exception:
            logger.warning("Audio mixer unavailable; continuing without WAV playback")
            self._mixer_ready = False

    def play_sfx(self, kind: str) -> None:
        if not self._config.enable_audio:
            return
        cue = kind if kind in SFX_PATTERNS else "info"
        self._queue.put(("sfx", cue))

    def speak(self, text: str) -> None:
        if not self._config.enable_tts:
            return
        cleaned = _clean_tts_text(text)
        if not cleaned or self._config.tts_engine == "off":
            return
        self._queue.put(("tts", cleaned))

    def play_toast_feedback(self, level: str, title: str) -> None:
        cue = level if level in SFX_PATTERNS else "info"
        self.play_sfx(cue)
        if self._config.tts_announce_swipe and title:
            self.speak(title)

    def build_calling_announcement(self, snapshot: dict[str, Any]) -> tuple[tuple[tuple[str, int], ...], str | None]:
        calling_list = snapshot.get("calling_list")
        if not isinstance(calling_list, list):
            c = snapshot.get("calling")
            calling_list = [c] if isinstance(c, dict) else []
        if not calling_list:
            return (), None
        key = tuple(
            sorted(
                (str(item.get("nickname") or "玩家"), int(item.get("expire_at") or 0))
                for item in calling_list
            )
        )
        names = [str(item.get("nickname") or "玩家") for item in calling_list]
        return key, f"请 {'，'.join(names)} 上机"

    def announce_calling_if_new(self, snapshot: dict[str, Any]) -> bool:
        key, text = self.build_calling_announcement(snapshot)
        with self._state_lock:
            if not key:
                self._last_calling_key = ()
                return False
            if key == self._last_calling_key:
                return False
            self._last_calling_key = key
        self.play_sfx("call")
        if text:
            self.speak(text)
        return True

    def _play_sfx_sync(self, cue: str) -> None:
        if not self._enable_playback:
            return
        if not self._mixer_ready:
            self._init_mixer()
        snd = self._sounds.get(cue)
        if snd is None:
            return
        try:
            snd.play()
        except Exception:
            logger.debug("Failed playing sfx=%s", cue)

    def _speak_edge(self, text: str) -> bool:
        try:
            import edge_tts  # type: ignore[import-not-found]
            import pygame
        except ImportError:
            return False
        if not self._mixer_ready:
            self._init_mixer()
        if not self._mixer_ready:
            return False
        mp3_path = self._tts_cache_dir / f"tts_{abs(hash((self._config.tts_voice, text)))}.mp3"
        try:
            if not mp3_path.exists():
                communicate = edge_tts.Communicate(text=text, voice=self._config.tts_voice)
                asyncio.run(communicate.save(str(mp3_path)))
            pygame.mixer.music.set_volume(self._config.audio_volume)
            pygame.mixer.music.load(str(mp3_path))
            pygame.mixer.music.play()
            while pygame.mixer.music.get_busy() and not self._stop_event.is_set():
                self._stop_event.wait(0.05)
            return True
        except Exception:
            logger.debug("edge-tts failed; falling back to offline TTS")
            return False

    def _speak_espeak(self, text: str) -> bool:
        exe = shutil.which("espeak-ng") or shutil.which("espeak")
        if not exe:
            return False
        try:
            subprocess.run(
                [exe, "-v", "zh", "-s", "165", text],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            return True
        except Exception:
            logger.debug("espeak TTS failed")
            return False

    def _speak_sapi(self, text: str) -> bool:
        if sys.platform != "win32":
            return False
        escaped = text.replace("'", "''")
        ps_cmd = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.Speak('{escaped}')"
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            return True
        except Exception:
            logger.debug("Windows SAPI TTS failed")
            return False

    def _speak_sync(self, text: str) -> None:
        if not self._enable_playback:
            return
        engine = self._config.tts_engine.strip().lower()
        if engine == "off":
            return
        if engine == "edge":
            if not self._speak_edge(text):
                self._speak_sapi(text) if sys.platform == "win32" else self._speak_espeak(text)
        elif engine == "espeak":
            self._speak_espeak(text)
        elif engine == "sapi":
            self._speak_sapi(text)
        else:
            # auto: try high-quality online edge-tts first, then offline OS TTS
            if self._speak_edge(text):
                return
            if sys.platform == "win32":
                self._speak_sapi(text)
            else:
                self._speak_espeak(text)

    def _run_loop(self) -> None:
        self._init_mixer()
        while not self._stop_event.is_set():
            try:
                kind, value = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if kind == "stop":
                    return
                if kind == "sfx":
                    self._play_sfx_sync(value)
                elif kind == "tts":
                    self._speak_sync(value)
            except Exception:
                logger.exception("AudioPlayer worker error kind=%s", kind)
            finally:
                self._queue.task_done()
