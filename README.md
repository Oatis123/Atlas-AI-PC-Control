<div align="center">

# Atlas AI PC Control

Multi-agent AI system for automating Windows PCs via PowerShell, screenshot-driven VLM GUI control, REST API, and local voice.

![Python](https://img.shields.io/badge/Python-3.10--3.12-111827?style=flat-square)
![Platform](https://img.shields.io/badge/Platform-Windows-374151?style=flat-square)
![LangGraph](https://img.shields.io/badge/Agent-LangGraph-1f2937?style=flat-square)

</div>

<!-- Add screenshot or demo GIF here, e.g.:
![Atlas AI PC Control preview](./docs/preview.png)
-->

## Features

- **Hybrid Terminal & GUI Control** — Prioritizes PowerShell command execution for file, process, and system operations, delegating UI tasks to a dedicated Window Agent.
- **Screenshot-Driven Window Agent (VLM)** — Captures the target window, performs keyboard actions, scrolling, and pixel clicks via a vision-language model (`agent/window_agent.py`), and re-captures to verify results across native Windows, Electron/Chromium apps, and games.
- **Workflow Scenario Memory (SQLite + FTS5)** — Automatically distills successful multi-step runs in the background using `deepseek/deepseek-v4.1-flash`, stores parameterized workflows and bilingual EN/RU tags in `state/scenarios.db`, retrieves top matches via FTS5 + open-process boost with zero vector DB overhead, and feeds process-scoped `window_hints` (keyboard shortcuts and semantic UI cues, never pixel coordinates) directly to the Window Agent.
- **Multi-Language Input Emulation** — Handles Unicode text input (including Cyrillic, CJK, and symbols) via clipboard injection to avoid keyboard layout and UWP window constraints.
- **REST API & Background Queue** — Exposes a FastAPI server supporting both synchronous task execution and asynchronous background task dispatch.
- **WebSocket Integration Client** — Connects to external orchestrators (such as Vivion) to stream task status updates and return asynchronous tool results.
- **Local & Cloud English Voice Interface** — Full English voice pipeline with Vosk wake-word detection (`"atlas"`), lightweight local STT/TTS (`faster-whisper` `base.en` + `Kokoro ONNX EN` / `gTTS` with automatic CUDA/CPU selection), or OpenRouter cloud STT/TTS (`openai/whisper-large-v3-turbo` + `qwen/qwen3-tts-1.7b`), plus a PySide6 subtitle overlay.
- **Dual-Mode MCP Server** — Exposes Atlas over `stdio` or `streamable-http` / `sse` (`mcp_server.py`) with switchable modes: `orchestrator` (`execute_pc_task` + `get_agent_status`), `tools` (direct PowerShell & GUI tools), or `both`.
- **Standalone GUI Setup Wizard** — Zero-dependency `tkinter` installer (`AtlasSetupWizard.exe` / `install.bat`) that can download the repository from GitHub, create `venv`, configure `.env`, pre-download voice models, register MCP clients (Claude Desktop / Cursor), and create shortcuts.

## Architecture

```text
                       ┌───────────────────────────┐
                       │       User / Client       │
                       └─────────────┬─────────────┘
                                     │
               ┌─────────────────────┴─────────────────────┐
               ▼                                           ▼
 ┌───────────────────────────┐               ┌───────────────────────────┐
 │   REST API & WebSocket    │               │    Local Voice GUI        │
 │  server.py / FastAPI      │               │  main.py (Vosk + Whisper) │
 └─────────────┬─────────────┘               └─────────────┬─────────────┘
               │                                           │
               └─────────────────────┬─────────────────────┘
                                     ▼
                       ┌───────────────────────────┐      ┌───────────────────────────┐
                       │     Atlas Main Agent      │◄────►│   Scenario Memory         │
                       │  LangGraph / OpenRouter   │      │  SQLite + FTS5 / Trace    │
                       └─────────────┬─────────────┘      └─────────────┬─────────────┘
                                     │                                  │
              ┌──────────────────────┴──────────────────────┐           │ (app_hints)
              ▼                                             ▼           ▼
┌───────────────────────────┐                 ┌───────────────────────────┐
│   Terminal (PowerShell)   │                 │   Window Agent (GUI)      │
│   execute_bash_command    │                 │   interact_with_window    │
└───────────────────────────┘                 └─────────────┬─────────────┘
                                                            │
                                                            ▼
                                              ┌───────────────────────────┐
                                              │    VLM + Screenshots      │
                                              │  keyboard / pixel clicks  │
                                              └───────────────────────────┘
```

## Tech Stack

| Layer | Technology |
| :--- | :--- |
| Agent Orchestration | LangGraph, LangChain, OpenRouter |
| Workflow Memory | SQLite (WAL + FTS5), ContextVar tracing, DeepSeek V4.1 Flash |
| GUI Automation | Vision-language model (OpenRouter), OpenCV, Pillow |
| API & Realtime | FastAPI, Uvicorn, WebSockets |
| Voice & Overlay | Vosk, faster-whisper, Silero TTS / gTTS, WebRTC VAD, Pygame |

## Getting Started

### Prerequisites

- Windows 10 or Windows 11
- Python 3.10 – 3.12
- PyTorch (required for local voice mode / Silero TTS)
- An [OpenRouter](https://openrouter.ai/) API key

### Installation

#### Option 1: Standalone GUI Installer (Recommended)

Run `installer\dist\AtlasSetupWizard.exe` (works standalone on any Windows 10/11 PC with Python 3.10–3.12 installed — it automatically downloads the repository from GitHub if needed) or double-click `install.bat` inside a cloned repository.

The wizard walks you through:
1. Target directory & install profile (`Full` or `Headless API + MCP`).
2. `OPENROUTER_API_KEY` entry and online key validation.
3. English voice pipeline settings (`local` lightweight vs `cloud` via OpenRouter, Whisper model, CUDA/CPU, wake word).
4. MCP server mode (`both`, `orchestrator`, or `tools`), automatic registration for Claude Desktop / Cursor, and Desktop shortcuts.

#### Option 2: Manual Installation

```bash
git clone https://github.com/Oatis123/Atlas-AI-PC-Control.git
cd Atlas-AI-PC-Control

python -m venv venv
venv\Scripts\activate

pip install -r requirements.txt
```

## Configuration

Create a `.env` file in the project root (or let the Setup Wizard generate it):

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `OPENROUTER_API_KEY` | Yes | — | API key used by `agent/models/openrouter_models.py` and OpenRouter cloud voice |
| `VOICE_MODE` | No | `local` | `local` (Vosk EN + faster-whisper + Kokoro EN) or `cloud` (OpenRouter STT/TTS) |
| `WHISPER_LOCAL_MODEL` | No | `base.en` | Local faster-whisper model (`tiny.en`, `base.en`, `small.en`) |
| `KOKORO_VOICE` | No | `af_sarah` | Local Kokoro ONNX voice preset (`af_sarah`, `af_bella`, `am_michael`, etc.) |
| `VOICE_DEVICE` | No | `auto` | Compute device for local voice (`auto`, `cuda`, `cpu`) |
| `WAKE_WORD` | No | `atlas` | Wake word for voice activation |
| `OPENROUTER_STT_MODEL` | No | `openai/whisper-large-v3-turbo` | OpenRouter STT model when `VOICE_MODE=cloud` |
| `OPENROUTER_TTS_MODEL` | No | `qwen/qwen3-tts-1.7b` | OpenRouter TTS model when `VOICE_MODE=cloud` |
| `OPENROUTER_TTS_VOICE` | No | `vivian` | Voice preset for OpenRouter TTS |
| `ATLAS_MCP_MODE` | No | `both` | Default MCP mode (`orchestrator`, `tools`, or `both`) |

## Usage

### MCP Server (Claude Desktop, Cursor, Antigravity, etc.)

Start the MCP server (`stdio` by default):

```bash
python mcp_server.py --mode both --transport stdio
```

Modes:
- `orchestrator` — exposes `execute_pc_task` (sync or background), `get_agent_status` (live progress, steps, and result), and `clear_agent_history`.
- `tools` — exposes direct Windows/PowerShell/GUI tools (`execute_bash_command`, `get_open_windows`, `find_application_name`, `start_application`, `interact_with_window`, `capture_window`, `click_window`, `scroll_window`, `simulate_keyboard`, `waiting`, `search_web`).
- `both` — exposes both orchestrator and direct tools.

Example `mcpServers` config:

```json
{
  "mcpServers": {
    "atlas-pc-control": {
      "command": "C:\\Path\\To\\Atlas-AI-PC-Control\\venv\\Scripts\\python.exe",
      "args": [
        "C:\\Path\\To\\Atlas-AI-PC-Control\\mcp_server.py",
        "--mode", "both",
        "--transport", "stdio"
      ]
    }
  }
}
```

For HTTP/SSE clients:

```bash
python mcp_server.py --mode both --transport streamable-http --host 127.0.0.1 --port 8000
```

### API Server

Start the FastAPI server (listens on `http://127.0.0.1:5050`):

```bash
python server.py
```

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/` | `GET` | Health check and available endpoints |
| `/api/execute` | `POST` | Run an agent prompt synchronously or in the background |
| `/api/clear-history` | `POST` | Clear session message history |
| `/tools/run-pc-agent` | `POST` | Async tool execution endpoint for Vivion integration |
| `/run` | `POST` | Legacy endpoint for executing a list of commands |

Synchronous request:

```bash
curl -X POST "http://127.0.0.1:5050/api/execute" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Open calculator and multiply 25 by 4"}'
```

Asynchronous background request:

```bash
curl -X POST "http://127.0.0.1:5050/api/execute" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Create folder Test on desktop", "async_mode": true}'
```

### Local Voice Assistant

Start the voice-controlled desktop assistant (Vosk and Silero TTS weights are downloaded automatically on first run via `utils/model_setup.py`):

```bash
python main.py
```

## Project Structure

```text
Atlas-AI-PC-Control/
├── agent/
│   ├── agent.py                 # Main LangGraph agent and tool router
│   ├── window_agent.py          # Screenshot-driven VLM window agent
│   ├── memory/                  # SQLite+FTS5 scenario store, tracer, background extractor
│   ├── models/                  # OpenRouter model configurations
│   ├── prompts/                 # System prompts for main, window, and extractor agents
│   └── tools/                   # PowerShell, vision, screen, and web tools
├── assets/
│   ├── fonts/                   # Overlay fonts
│   └── sounds/                  # Voice activation audio cues
├── gui/
│   └── overlay.py               # Desktop voice and subtitle overlay
├── state/                       # Runtime SQLite scenario memory (scenarios.db)
├── tests/                       # Unit tests for scenario memory and tracing
├── utils/
│   ├── logging_setup.py         # Logging configuration
│   ├── media_utils.py           # Media and playback helpers
│   └── model_setup.py           # Auto-provisioning for Vosk and Silero models
├── vivion_client.py             # WebSocket client for Vivion integration
├── main.py                      # Local voice assistant entry point
├── server.py                    # FastAPI server entry point
└── requirements.txt
```

---

<p align="center">made with 💚</p>
