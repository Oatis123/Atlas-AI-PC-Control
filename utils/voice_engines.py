"""Modular English STT & TTS engines supporting lightweight local (Kokoro + Whisper) and OpenRouter cloud modes."""

from __future__ import annotations

import io
import logging
import os
import queue
import re
import threading
import wave
from dataclasses import dataclass

import httpx
import numpy as np
import pyaudio
import pygame
import torch
from dotenv import load_dotenv
from faster_whisper import WhisperModel
from faster_whisper.vad import VadOptions, get_speech_timestamps
from gtts import gTTS

from utils.model_setup import ensure_kokoro_models

load_dotenv()
logger = logging.getLogger(__name__)

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def _sentence_chunks(text: str):
    pat = re.compile(r'[^\.!\?…]+[\.!?…]+(?:["»)]?)(?:\s*)', re.DOTALL)
    pos = 0
    for m in pat.finditer(text):
        yield m.group(0)
        pos = m.end()
    if pos < len(text):
        yield text[pos:]


def _sanitize_for_tts(text: str) -> str:
    for bad, good in (
        ("\u202f", " "),
        ("\u00a0", " "),
        ("\u2009", " "),
        ("—", " - "),
        ("–", "-"),
        ("…", "..."),
    ):
        text = text.replace(bad, good)
    text = re.sub(r"[*_`#>]+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


@dataclass
class VoiceConfig:
    voice_mode: str
    stt_mode: str
    tts_mode: str
    whisper_local_model: str
    kokoro_voice: str
    kokoro_speed: float
    device_pref: str
    openrouter_api_key: str
    openrouter_stt_model: str
    openrouter_tts_model: str
    openrouter_tts_voice: str
    vad_threshold: float = 0.55
    vad_min_speech_ms: int = 250
    vad_min_silence_ms: int = 500
    vad_speech_pad_ms: int = 200
    whisper_beam_size: int = 5
    whisper_stream_beam_size: int = 5

    @classmethod
    def from_env(cls) -> "VoiceConfig":
        voice_mode = os.getenv("VOICE_MODE", "local").strip().lower()
        default_provider = "openrouter" if voice_mode in ("cloud", "openrouter") else "local"
        stt_mode = os.getenv("STT_MODE", default_provider).strip().lower()
        tts_mode = os.getenv("TTS_MODE", default_provider).strip().lower()

        if stt_mode == "cloud":
            stt_mode = "openrouter"
        if tts_mode == "cloud":
            tts_mode = "openrouter"

        return cls(
            voice_mode=voice_mode,
            stt_mode=stt_mode,
            tts_mode=tts_mode,
            whisper_local_model=os.getenv("WHISPER_LOCAL_MODEL", "base.en").strip(),
            kokoro_voice=os.getenv("KOKORO_VOICE", "af_sarah").strip(),
            kokoro_speed=float(os.getenv("KOKORO_SPEED", "1.0")),
            device_pref=os.getenv("VOICE_DEVICE", "auto").strip().lower(),
            openrouter_api_key=os.getenv("OPENROUTER_API_KEY", "").strip(),
            openrouter_stt_model=os.getenv("OPENROUTER_STT_MODEL", "openai/whisper-large-v3-turbo").strip(),
            openrouter_tts_model=os.getenv("OPENROUTER_TTS_MODEL", "qwen/qwen3-tts-1.7b").strip(),
            openrouter_tts_voice=os.getenv("OPENROUTER_TTS_VOICE", "vivian").strip(),
            vad_threshold=float(os.getenv("SILERO_VAD_THRESHOLD", "0.55")),
            vad_min_speech_ms=int(os.getenv("SILERO_VAD_MIN_SPEECH_MS", "250")),
            vad_min_silence_ms=int(os.getenv("SILERO_VAD_MIN_SILENCE_MS", "500")),
            vad_speech_pad_ms=int(os.getenv("SILERO_VAD_SPEECH_PAD_MS", "200")),
            whisper_beam_size=int(os.getenv("WHISPER_BEAM_SIZE", "5")),
            whisper_stream_beam_size=int(os.getenv("WHISPER_STREAM_BEAM_SIZE", "5")),
        )


class VoiceEngines:
    """Manages local (faster-whisper + Kokoro ONNX EN) and OpenRouter cloud STT/TTS."""

    def __init__(self, config: VoiceConfig | None = None):
        self.cfg = config or VoiceConfig.from_env()
        self._whisper_model: WhisperModel | None = None
        self._whisper_lock = threading.Lock()
        self._kokoro_model = None

        if self.cfg.device_pref == "cpu":
            self.device = torch.device("cpu")
        elif self.cfg.device_pref == "cuda":
            self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        else:
            self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

        if self.cfg.stt_mode == "openrouter" or self.cfg.tts_mode == "openrouter":
            if not self.cfg.openrouter_api_key:
                logger.warning(
                    "OPENROUTER_API_KEY is not set; falling back to local voice engines."
                )
                self.cfg.stt_mode = "local"
                self.cfg.tts_mode = "local"

        if self.cfg.stt_mode == "local":
            self._init_local_whisper()
        if self.cfg.tts_mode == "local":
            self._init_local_kokoro()

    def _init_local_whisper(self) -> None:
        if self._whisper_model is not None:
            return
        dev_type = "cuda" if self.device.type == "cuda" else "cpu"
        compute_type = "float16" if dev_type == "cuda" else "int8"
        logger.info(
            "Loading local faster-whisper model '%s' (%s, %s)...",
            self.cfg.whisper_local_model,
            dev_type,
            compute_type,
        )
        self._whisper_model = WhisperModel(
            self.cfg.whisper_local_model,
            device=dev_type,
            compute_type=compute_type,
        )
        logger.info("Local faster-whisper ready.")

    def _init_local_kokoro(self) -> None:
        if self._kokoro_model is not None:
            return
        from kokoro_onnx import Kokoro

        logger.info("Loading local Kokoro ONNX TTS (voice=%s)...", self.cfg.kokoro_voice)
        model_path, voices_path = ensure_kokoro_models()
        self._kokoro_model = Kokoro(model_path, voices_path)
        logger.info("Local Kokoro ONNX TTS ready.")

    def _vad_options(self) -> VadOptions:
        return VadOptions(
            threshold=self.cfg.vad_threshold,
            min_speech_duration_ms=self.cfg.vad_min_speech_ms,
            min_silence_duration_ms=self.cfg.vad_min_silence_ms,
            speech_pad_ms=self.cfg.vad_speech_pad_ms,
        )

    def has_speech(self, pcm16_bytes: bytes, sample_rate: int = 16000) -> bool:
        """Check via Silero VAD (bundled with faster-whisper) whether audio contains real speech."""
        if not pcm16_bytes:
            return False
        try:
            audio_np = np.frombuffer(pcm16_bytes, dtype=np.int16).astype(np.float32) / 32768.0
            timestamps = get_speech_timestamps(
                audio_np,
                vad_options=self._vad_options(),
                sampling_rate=sample_rate,
            )
            return bool(timestamps)
        except Exception as err:
            logger.warning("Silero VAD check failed (%s); allowing audio through.", err)
            return True

    def transcribe(
        self,
        pcm16_bytes: bytes,
        sample_rate: int = 16000,
        *,
        check_speech: bool = True,
        beam_size: int | None = None,
    ) -> str:
        """Transcribe English speech from raw PCM16 mono audio bytes."""
        if check_speech and not self.has_speech(pcm16_bytes, sample_rate=sample_rate):
            logger.info("Silero VAD rejected non-speech audio (%.2fs).", len(pcm16_bytes) / max(sample_rate * 2, 1))
            return ""

        if self.cfg.stt_mode == "openrouter":
            try:
                return self._transcribe_openrouter(pcm16_bytes, sample_rate)
            except Exception as err:
                logger.warning("OpenRouter STT failed (%s) — falling back to local Whisper.", err)
                self._init_local_whisper()

        return self._transcribe_local(pcm16_bytes, beam_size=beam_size)

    def transcribe_partial(self, pcm16_bytes: bytes, sample_rate: int = 16000) -> str:
        """Fast local Whisper transcription for live streaming previews while speaking."""
        if not pcm16_bytes or self.cfg.stt_mode != "local":
            return ""
        # Cap partial window to trailing 25s to keep GPU inference bounded on long monologues.
        max_bytes = sample_rate * 2 * 25
        if len(pcm16_bytes) > max_bytes:
            pcm16_bytes = pcm16_bytes[-max_bytes:]
            # Keep 16-bit PCM sample alignment.
            if len(pcm16_bytes) % 2:
                pcm16_bytes = pcm16_bytes[1:]
        return self._transcribe_local(
            pcm16_bytes,
            beam_size=self.cfg.whisper_stream_beam_size,
            temperature=0.0,
        )

    def _transcribe_local(
        self,
        pcm16_bytes: bytes,
        beam_size: int | None = None,
        temperature: float | tuple[float, ...] | None = None,
    ) -> str:
        if self._whisper_model is None:
            self._init_local_whisper()
        audio_np = np.frombuffer(pcm16_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        effective_beam = self.cfg.whisper_beam_size if beam_size is None else beam_size
        kwargs: dict = {
            "language": "en",
            "beam_size": effective_beam,
            "vad_filter": True,
            "vad_parameters": self._vad_options(),
            "condition_on_previous_text": False,
        }
        if temperature is not None:
            kwargs["temperature"] = temperature
        with self._whisper_lock:
            segments, _ = self._whisper_model.transcribe(audio_np, **kwargs)
            kept: list[str] = []
            for seg in segments:
                if seg.no_speech_prob > 0.6 and seg.avg_logprob < -1.0:
                    logger.info("Dropped low-confidence segment %r (no_speech=%.2f, logprob=%.2f)", seg.text, seg.no_speech_prob, seg.avg_logprob)
                    continue
                if seg.compression_ratio > 2.4:
                    logger.info("Dropped repetitive hallucination %r (ratio=%.2f)", seg.text, seg.compression_ratio)
                    continue
                kept.append(seg.text)
        return "".join(kept).strip()

    def _transcribe_openrouter(self, pcm16_bytes: bytes, sample_rate: int) -> str:
        wav_bytes = _pcm16_to_wav_bytes(pcm16_bytes, sample_rate=sample_rate)
        headers = {"Authorization": f"Bearer {self.cfg.openrouter_api_key}"}
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
        data = {"model": self.cfg.openrouter_stt_model, "language": "en"}
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(
                f"{OPENROUTER_BASE_URL}/audio/transcriptions",
                headers=headers,
                data=data,
                files=files,
            )
            resp.raise_for_status()
            payload = resp.json()
        return (payload.get("text") or "").strip()

    def speak(self, text: str, pa: pyaudio.PyAudio) -> None:
        """Synthesize and play English speech."""
        cleaned = _sanitize_for_tts(text)
        if not cleaned:
            return

        if self.cfg.tts_mode == "openrouter":
            try:
                self._speak_openrouter(cleaned, pa)
                return
            except Exception as err:
                logger.warning("OpenRouter TTS failed (%s) — falling back to local Kokoro TTS.", err)

        self._speak_local_kokoro(cleaned, pa)

    def _speak_openrouter(self, text: str, pa: pyaudio.PyAudio) -> None:
        headers = {
            "Authorization": f"Bearer {self.cfg.openrouter_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.cfg.openrouter_tts_model,
            "input": text,
            "voice": self.cfg.openrouter_tts_voice,
            "response_format": "wav",
        }
        with httpx.Client(timeout=45.0) as client:
            resp = client.post(
                f"{OPENROUTER_BASE_URL}/audio/speech",
                headers=headers,
                json=payload,
            )
            resp.raise_for_status()
            audio_bytes = resp.content

        if not audio_bytes:
            raise RuntimeError("OpenRouter TTS returned empty audio")

        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            pcm_frames = wf.readframes(wf.getnframes())

        out = pa.open(
            format=pa.get_format_from_width(sampwidth),
            channels=channels,
            rate=framerate,
            output=True,
        )
        try:
            out.write(pcm_frames)
        finally:
            out.stop_stream()
            out.close()

    def _speak_local_kokoro(self, text: str, pa: pyaudio.PyAudio) -> None:
        try:
            if self._kokoro_model is None:
                self._init_local_kokoro()

            audio_q: queue.Queue[tuple[bytes, int] | None] = queue.Queue()

            def _synthesize():
                try:
                    for sent in _sentence_chunks(text):
                        if not sent.strip():
                            continue
                        try:
                            samples, sr = self._kokoro_model.create(
                                sent,
                                voice=self.cfg.kokoro_voice,
                                speed=self.cfg.kokoro_speed,
                                lang="en-us",
                            )
                            pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
                            audio_q.put((pcm, int(sr)))
                        except Exception as chunk_err:
                            logger.warning("Kokoro skipped chunk (%r): %r", chunk_err, sent)
                finally:
                    audio_q.put(None)

            threading.Thread(target=_synthesize, daemon=True).start()

            out = None
            current_sr = None
            spoke_any = False
            try:
                while True:
                    item = audio_q.get()
                    if item is None:
                        break
                    pcm, sr = item
                    if out is None or sr != current_sr:
                        if out is not None:
                            out.stop_stream()
                            out.close()
                        current_sr = sr
                        out = pa.open(
                            format=pyaudio.paInt16,
                            channels=1,
                            rate=current_sr,
                            output=True,
                        )
                    out.write(pcm)
                    spoke_any = True
            finally:
                if out is not None:
                    out.stop_stream()
                    out.close()

            if not spoke_any:
                raise RuntimeError("Failed to synthesize any audio chunks")
        except Exception as err:
            logger.warning("Kokoro TTS error (%r) — falling back to gTTS (en)", err)
            self._speak_gtts(text)

    def _speak_gtts(self, text: str) -> None:
        try:
            buf = io.BytesIO()
            tts = gTTS(text=text, lang="en")
            tts.write_to_fp(buf)
            buf.seek(0)
            snd = pygame.mixer.Sound(buf)
            snd.play()
            pygame.time.wait(int(snd.get_length() * 1000))
        except Exception as err:
            logger.error("gTTS synthesis failed: %s", err)
