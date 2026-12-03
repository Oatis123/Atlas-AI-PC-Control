"""Auto-provisioning of model weights.

Every helper here is idempotent: it checks whether the weights are already on
disk and only downloads them if they are missing. Call them at startup so a
fresh clone bootstraps itself without a manual download step.
"""

import os
import sys
import logging
import zipfile
import urllib.request

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# --- Vosk (wake-word / fast ASR, English lightweight) ---
VOSK_MODEL_NAME = os.getenv("VOSK_MODEL_NAME", "vosk-model-small-en-us-0.15")
VOSK_MODEL_URL = f"https://alphacephei.com/vosk/models/{VOSK_MODEL_NAME}.zip"

# --- Kokoro (local English TTS via kokoro-onnx) ---
KOKORO_MODEL_FILE = os.path.join(PROJECT_ROOT, "kokoro-v1.0.onnx")
KOKORO_VOICES_FILE = os.path.join(PROJECT_ROOT, "voices-v1.0.bin")
KOKORO_BASE_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
KOKORO_MODEL_URL = f"{KOKORO_BASE_URL}/kokoro-v1.0.onnx"
KOKORO_VOICES_URL = f"{KOKORO_BASE_URL}/voices-v1.0.bin"


def _download_with_progress(url, dest):
    name = url.rsplit("/", 1)[-1]
    state = {"pct": -1}

    def _hook(count, block_size, total_size):
        if total_size <= 0:
            return
        done = min(total_size, count * block_size)
        pct = done * 100 // total_size
        if pct == state["pct"]:
            return
        state["pct"] = pct
        sys.stdout.write(f"\r  {name}: {pct:3d}%  ({done // (1024 * 1024)} / {total_size // (1024 * 1024)} MB)")
        sys.stdout.flush()

    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    urllib.request.urlretrieve(url, dest, _hook)
    sys.stdout.write("\n")


def ensure_vosk_model(base_dir=PROJECT_ROOT):
    """Return the path to the Vosk model directory, downloading it if absent."""
    model_dir = os.path.join(base_dir, VOSK_MODEL_NAME)
    if os.path.isdir(os.path.join(model_dir, "am")):
        return model_dir

    logger.info("Vosk model '%s' not found — downloading (~40 MB)...", VOSK_MODEL_NAME)
    zip_path = os.path.join(base_dir, f"{VOSK_MODEL_NAME}.zip")
    try:
        _download_with_progress(VOSK_MODEL_URL, zip_path)
        logger.info("Extracting Vosk model...")
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(base_dir)
    finally:
        if os.path.exists(zip_path):
            os.remove(zip_path)

    if not os.path.isdir(os.path.join(model_dir, "am")):
        raise RuntimeError(f"Failed to prepare Vosk model at {model_dir}")
    logger.info("Vosk model ready: %s", model_dir)
    return model_dir


def _download_file(url: str, dest: str, label: str) -> str:
    if os.path.isfile(dest):
        return dest
    logger.info("%s not found — downloading...", label)
    tmp = dest + ".part"
    try:
        _download_with_progress(url, tmp)
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    logger.info("%s ready: %s", label, dest)
    return dest


def ensure_kokoro_models():
    """Return (model_path, voices_path) for Kokoro ONNX TTS, downloading if absent."""
    model_path = _download_file(KOKORO_MODEL_URL, KOKORO_MODEL_FILE, "Kokoro ONNX model")
    voices_path = _download_file(KOKORO_VOICES_URL, KOKORO_VOICES_FILE, "Kokoro voices bundle")
    return model_path, voices_path


def ensure_all():
    """Provision every model the project needs. Handy for a one-shot setup run."""
    ensure_vosk_model()
    ensure_kokoro_models()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    ensure_all()
