import asyncio
import json
import os
import queue
import threading
import time
from collections import deque

import pyaudio
import pygame
import vosk
import webrtcvad
from langchain_core.messages import HumanMessage
from openai import BadRequestError

from utils.logging_setup import setup_logging

setup_logging()

from agent.agent import request_to_agent_async
from gui.overlay import SubtitleOverlay
from utils.media_utils import (
    back_media,
    down,
    next_media,
    play_pause,
    sound_minus,
    sound_plus,
    up,
)
from utils.model_setup import ensure_vosk_model
from utils.voice_engines import VoiceEngines

WAKE_WORD = os.getenv("WAKE_WORD", "atlas").strip().lower()
QUICK_COMMANDS = {
    "volume down": ("Decreasing volume.", sound_minus),
    "quieter": ("Decreasing volume.", sound_minus),
    "volume up": ("Increasing volume.", sound_plus),
    "louder": ("Increasing volume.", sound_plus),
    "pause": ("Pausing playback.", play_pause),
    "play": ("Resuming playback.", play_pause),
    "resume": ("Resuming playback.", play_pause),
    "next": ("Next track.", next_media),
    "back": ("Previous track.", back_media),
    "previous": ("Previous track.", back_media),
    "scroll up": ("Scrolling up.", up),
    "scroll down": ("Scrolling down.", down),
}

SOUNDS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "sounds")
WAITING_SOUND = os.path.join(SOUNDS_DIR, "4115442.mp3")

INPUT_SAMPLE_RATE = 16000
INPUT_CHANNELS = 1
INPUT_FORMAT = pyaudio.paInt16
VAD_AGGRESSIVENESS = 3
VAD_FRAME_MS = 30
VAD_CHUNK_SIZE = int(INPUT_SAMPLE_RATE * (VAD_FRAME_MS / 1000.0))
VAD_SILENCE_TIMEOUT_MS = 700
VAD_PRE_BUFFER_MS = 300
WAKE_BLOCK_SIZE = 1024
WAKE_PARTIAL_HOLD_S = 0.35
QUICK_COMMAND_COOLDOWN_S = 0.8
MAX_RETRIES = 20
RETRY_DELAY_SECONDS = 2
FOLLOW_UP_TIMEOUT_SECONDS = 3

chat_history = []
gui_queue = queue.Queue()
stop_event = threading.Event()

pygame.mixer.init()
activate_sound = pygame.mixer.Sound(WAITING_SOUND)

try:
    vosk_model_path = ensure_vosk_model()
except Exception as e:
    print(f"Error: failed to prepare Vosk model: {e}")
    raise SystemExit(1)
vosk_model = vosk.Model(vosk_model_path)

voice_engines = VoiceEngines()

pa = pyaudio.PyAudio()
stream = pa.open(
    format=INPUT_FORMAT,
    channels=INPUT_CHANNELS,
    rate=INPUT_SAMPLE_RATE,
    input=True,
    frames_per_buffer=VAD_CHUNK_SIZE,
)


def listen_with_vad(audio_stream, activation_timeout=None) -> str:
    if activation_timeout:
        print(f"Waiting for follow-up command ({activation_timeout}s)...")
    else:
        print(f"Listening for command (STT: {voice_engines.cfg.stt_mode})...")

    vad = webrtcvad.Vad(VAD_AGGRESSIVENESS)
    frames_per_second = int(INPUT_SAMPLE_RATE / VAD_CHUNK_SIZE)
    silence_frames_needed = int(frames_per_second * (VAD_SILENCE_TIMEOUT_MS / 1000.0))
    pre_buffer_size = int(frames_per_second * (VAD_PRE_BUFFER_MS / 1000.0))
    pre_buffer = deque(maxlen=pre_buffer_size)
    speech_frames = []
    is_speaking = False
    silent_frames_count = 0
    start_time = time.time()

    # Lightweight Vosk runs alongside VAD only for live dictation preview in the overlay
    live_rec = vosk.KaldiRecognizer(vosk_model, INPUT_SAMPLE_RATE)
    live_parts = []
    last_preview = None

    def _push_preview(chunk):
        nonlocal last_preview
        try:
            if live_rec.AcceptWaveform(chunk):
                seg = json.loads(live_rec.Result()).get("text", "").strip()
                if seg:
                    live_parts.append(seg)
                shown = " ".join(live_parts)
            else:
                part = json.loads(live_rec.PartialResult()).get("partial", "").strip()
                shown = (" ".join(live_parts) + " " + part).strip()
            if shown and shown != last_preview:
                last_preview = shown
                gui_queue.put({"type": "user_speech", "text": shown})
        except Exception:
            pass

    audio_stream.stop_stream()
    audio_stream.start_stream()

    while not stop_event.is_set():
        try:
            if not is_speaking and activation_timeout and (time.time() - start_time > activation_timeout):
                print("Speech wait timeout.")
                return "__timeout__"

            chunk = audio_stream.read(VAD_CHUNK_SIZE, exception_on_overflow=False)
            if len(chunk) < VAD_CHUNK_SIZE * 2:
                continue

            is_speech = vad.is_speech(chunk, INPUT_SAMPLE_RATE)

            if is_speech:
                if not is_speaking:
                    print("Speech detected...")
                    gui_queue.put({"type": "phase", "name": "listening"})
                    is_speaking = True
                    speech_frames.extend(list(pre_buffer))
                speech_frames.append(chunk)
                _push_preview(chunk)
                silent_frames_count = 0
            else:
                if not is_speaking:
                    pre_buffer.append(chunk)
                else:
                    speech_frames.append(chunk)
                    _push_preview(chunk)
                    silent_frames_count += 1
                    if silent_frames_count > silence_frames_needed:
                        print("End of utterance (silence timeout).")
                        break
        except IOError as e:
            print(f"Audio stream read error: {e}")
            break

    if stop_event.is_set():
        return "__error__"

    if not speech_frames or not is_speaking:
        return "__timeout__"

    print(f"Transcribing speech ({voice_engines.cfg.stt_mode})...")
    audio_data = b"".join(speech_frames)
    command = voice_engines.transcribe(audio_data, sample_rate=INPUT_SAMPLE_RATE)

    if command:
        gui_queue.put({"type": "user_speech", "text": command})

    return command if command else "__timeout__"


def listen_for_command(audio_stream, play_sound=True, activation_timeout=None) -> str:
    if play_sound:
        activate_sound.play()
    return listen_with_vad(audio_stream, activation_timeout=activation_timeout)


def _run_quick_command(text: str) -> bool:
    """Execute instant local media/scroll commands without invoking the LLM."""
    lowered = text.lower()
    for phrase, (log_msg, action) in QUICK_COMMANDS.items():
        if phrase in lowered:
            print(f"Quick command '{phrase}': {log_msg}")
            action()
            return True
    return False


def wait_for_wake_word(audio_stream) -> str | None:
    recognizer = vosk.KaldiRecognizer(vosk_model, INPUT_SAMPLE_RATE)
    recognizer.SetWords(True)

    print(f"\nWaiting for wake word ('{WAKE_WORD}') or quick commands...")

    wake_hold_since = None
    last_quick = 0.0

    while not stop_event.is_set():
        try:
            data = audio_stream.read(WAKE_BLOCK_SIZE, exception_on_overflow=False)
            if recognizer.AcceptWaveform(data):
                text = json.loads(recognizer.Result()).get("text", "").lower()
                wake_hold_since = None

                if _run_quick_command(text):
                    last_quick = time.time()
                    continue

                if WAKE_WORD in text:
                    print(f"Wake word '{WAKE_WORD}' detected!")
                    command_part = text.split(WAKE_WORD, 1)[-1].strip()
                    return command_part
            else:
                partial = json.loads(recognizer.PartialResult()).get("partial", "").lower()
                if WAKE_WORD in partial:
                    if partial.split(WAKE_WORD, 1)[-1].strip():
                        wake_hold_since = None
                    elif wake_hold_since is None:
                        wake_hold_since = time.time()
                    elif time.time() - wake_hold_since >= WAKE_PARTIAL_HOLD_S:
                        print(f"Wake word '{WAKE_WORD}' detected (partial)!")
                        return ""
                else:
                    wake_hold_since = None
                    if partial and time.time() - last_quick > QUICK_COMMAND_COOLDOWN_S and _run_quick_command(partial):
                        last_quick = time.time()
                        recognizer.Reset()
        except IOError as e:
            print(f"Audio stream read error in wait_for_wake_word: {e}")
            break

    return None


async def voice_assistant_logic():
    global chat_history
    stream.start_stream()
    print(
        f"\nAtlas Voice activated. Mode: {voice_engines.cfg.voice_mode.upper()} "
        f"(STT: {voice_engines.cfg.stt_mode}, TTS: {voice_engines.cfg.tts_mode}, "
        f"device: {voice_engines.device.type})."
    )
    try:
        while not stop_event.is_set():
            gui_queue.put({"type": "phase", "name": "idle", "reset": True})
            command = await asyncio.to_thread(wait_for_wake_word, stream)
            if stop_event.is_set():
                break

            if not command:
                gui_queue.put({"type": "phase", "name": "listening", "reset": True})
                command = await asyncio.to_thread(listen_for_command, stream)
            else:
                activate_sound.play()
                gui_queue.put({"type": "user_speech", "text": command})

            while command and command not in ("__timeout__", "__error__"):
                if stop_event.is_set():
                    break

                print(f"Executing request: '{command}'")
                chat_history.append(HumanMessage(content=command))
                gui_queue.put({"type": "phase", "name": "working"})
                response_history = None
                for attempt in range(MAX_RETRIES):
                    if stop_event.is_set():
                        break
                    try:
                        response_history = await request_to_agent_async(chat_history)
                        break
                    except BadRequestError as e:
                        print(f"Error (attempt {attempt + 1}/{MAX_RETRIES}): {e}")
                        if attempt < MAX_RETRIES - 1:
                            await asyncio.sleep(RETRY_DELAY_SECONDS)
                        else:
                            print("Failed to get a response from the LLM.")
                            response_history = None
                    except Exception as e:
                        print(f"Unexpected error: {e}")
                        response_history = None
                        break

                if stop_event.is_set():
                    break

                if response_history:
                    for m in response_history:
                        for k in ("reasoning_content", "reasoning_details", "reasoning"):
                            getattr(m, "additional_kwargs", {}).pop(k, None)
                    chat_history = response_history
                    response_text = response_history[-1].content
                    if isinstance(response_text, list):
                        response_text = response_text[0]["text"]
                else:
                    response_text = "An error occurred while processing your request."

                if response_text:
                    gui_queue.put({"type": "agent_response_chunk", "text": response_text})
                    print(f"Agent response: {response_text}")
                    await asyncio.to_thread(voice_engines.speak, response_text, pa)
                else:
                    print("Agent returned an empty response.")

                activate_sound.play()
                gui_queue.put({"type": "phase", "name": "listening", "reset": True})
                command = await asyncio.to_thread(
                    listen_for_command,
                    stream,
                    play_sound=False,
                    activation_timeout=FOLLOW_UP_TIMEOUT_SECONDS,
                )

            print(f"\nReturning to wake word '{WAKE_WORD}'...")
    except Exception as e:
        print(f"Fatal error in assistant thread: {e}")
    finally:
        print("Assistant thread shutting down.")
        if stream.is_active():
            stream.stop_stream()
            stream.close()
        pa.terminate()


def shutdown_app():
    stop_event.set()


def _warm_up_app_cache():
    try:
        from agent.tools.pc_control_tools import warm_up_app_cache
        warm_up_app_cache()
    except Exception as e:
        print(f"Could not warm up application cache: {e}")


threading.Thread(target=_warm_up_app_cache, daemon=True).start()

assistant_thread = threading.Thread(target=lambda: asyncio.run(voice_assistant_logic()), daemon=True)
assistant_thread.start()

app = SubtitleOverlay(gui_queue=gui_queue, stop_event_callback=shutdown_app, stop_event=stop_event)
app.mainloop()

print("Main thread: waiting for assistant thread to finish...")
assistant_thread.join(timeout=2)
print("Application exited cleanly.")
