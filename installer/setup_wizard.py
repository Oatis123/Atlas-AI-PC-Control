"""Atlas AI PC Control — Interactive GUI Setup Wizard.

Runs with standard-library tkinter only so it works before venv/pip dependencies
are installed. Configures .env, venv, dependencies, voice models, MCP clients,
and optional desktop shortcuts.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

GITHUB_REPO_ZIP = "https://github.com/Oatis123/AI-PC-Contol/archive/refs/heads/main.zip"


def _detect_default_install_dir() -> Path:
    if not getattr(sys, "frozen", False):
        candidate = Path(__file__).resolve().parent.parent
        if (candidate / "main.py").is_file():
            return candidate
    if (Path.cwd() / "main.py").is_file():
        return Path.cwd()
    return Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "Atlas-AI-PC-Control"


def _find_system_python() -> list[str] | None:
    """Locate a Python 3.10-3.12 interpreter even when running inside a frozen .exe."""
    if not getattr(sys, "frozen", False):
        return [sys.executable]

    for ver in ("-3.11", "-3.12", "-3.10"):
        py_launcher = shutil.which("py")
        if py_launcher:
            res = subprocess.run([py_launcher, ver, "-c", "import sys; print(sys.executable)"], capture_output=True, text=True)
            if res.returncode == 0 and res.stdout.strip():
                return [res.stdout.strip()]

    which_py = shutil.which("python")
    if which_py:
        return [which_py]

    local_programs = Path(os.getenv("LOCALAPPDATA", "")) / "Programs" / "Python"
    for folder in ("Python311", "Python312", "Python310"):
        exe = local_programs / folder / "python.exe"
        if exe.is_file():
            return [str(exe)]
    return None


DEFAULT_INSTALL_DIR = _detect_default_install_dir()

# Carbon-inspired dark palette
BG = "#141612"
SURFACE = "#1F2118"
BORDER = "#2F3227"
TEXT = "#EEECE0"
MUTED = "#9B9A8E"
ACCENT = "#A6B96A"
ACCENT_DARK = "#272B1B"
WARN = "#E5A04B"


def _load_existing_env(env_path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not env_path.is_file():
        return data
    for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def _write_env_preserving(env_path: Path, updates: dict[str, str]) -> None:
    existing = _load_existing_env(env_path)
    existing.update(updates)
    lines = [f"{k}={v}" for k, v in existing.items()]
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class AtlasSetupWizard(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Atlas AI PC Control — Setup Wizard")
        self.geometry("740x560")
        self.minsize(680, 520)
        self.configure(bg=BG)

        self._log_q: queue.Queue[str] = queue.Queue()
        self._installing = False
        self._step = 0

        existing_env = _load_existing_env(DEFAULT_INSTALL_DIR / ".env")

        # --- Wizard state variables ---
        self.var_install_dir = tk.StringVar(value=str(DEFAULT_INSTALL_DIR))
        self.var_install_mode = tk.StringVar(value="full")  # full | headless
        self.var_api_key = tk.StringVar(value=existing_env.get("OPENROUTER_API_KEY", ""))
        self.var_show_key = tk.BooleanVar(value=False)

        self.var_voice_mode = tk.StringVar(value=existing_env.get("VOICE_MODE", "local"))
        self.var_whisper_model = tk.StringVar(value=existing_env.get("WHISPER_LOCAL_MODEL", "base.en"))
        self.var_voice_device = tk.StringVar(value=existing_env.get("VOICE_DEVICE", "auto"))
        self.var_wake_word = tk.StringVar(value=existing_env.get("WAKE_WORD", "atlas"))

        self.var_mcp_mode = tk.StringVar(value=existing_env.get("ATLAS_MCP_MODE", "both"))
        self.var_reg_claude = tk.BooleanVar(value=False)
        self.var_reg_cursor = tk.BooleanVar(value=False)
        self.var_create_shortcuts = tk.BooleanVar(value=True)
        self.var_download_models = tk.BooleanVar(value=True)

        self._configure_styles()
        self._build_chrome()
        self._show_step(0)
        self.after(100, self._drain_logs)

    def _configure_styles(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=SURFACE)
        style.configure("TLabel", background=BG, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("Card.TLabel", background=SURFACE, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("Muted.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("CardMuted.TLabel", background=SURFACE, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Title.TLabel", background=BG, foreground=TEXT, font=("Segoe UI", 15, "bold"))
        style.configure("TRadiobutton", background=SURFACE, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("TCheckbutton", background=SURFACE, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("TCombobox", fieldbackground=BG, background=SURFACE, foreground=TEXT)

    def _build_chrome(self) -> None:
        header = ttk.Frame(self, padding=(24, 18, 24, 10))
        header.pack(fill="x")
        self.lbl_title = ttk.Label(header, text="Atlas AI PC Control", style="Title.TLabel")
        self.lbl_title.pack(anchor="w")
        self.lbl_subtitle = ttk.Label(header, text="", style="Muted.TLabel")
        self.lbl_subtitle.pack(anchor="w", pady=(2, 0))

        self.body = ttk.Frame(self, padding=(24, 6, 24, 10))
        self.body.pack(fill="both", expand=True)

        footer = ttk.Frame(self, padding=(24, 10, 24, 18))
        footer.pack(fill="x")
        self.lbl_step = ttk.Label(footer, text="", style="Muted.TLabel")
        self.lbl_step.pack(side="left")

        self.btn_next = tk.Button(
            footer,
            text="Next →",
            command=self._on_next,
            bg=ACCENT,
            fg="#141612",
            activebackground="#B8CA7C",
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            padx=16,
            pady=6,
            cursor="hand2",
        )
        self.btn_next.pack(side="right", padx=(8, 0))

        self.btn_back = tk.Button(
            footer,
            text="← Back",
            command=self._on_back,
            bg=SURFACE,
            fg=TEXT,
            activebackground=BORDER,
            relief="flat",
            font=("Segoe UI", 10),
            padx=14,
            pady=6,
            cursor="hand2",
        )
        self.btn_back.pack(side="right")

    def _clear_body(self) -> None:
        for child in self.body.winfo_children():
            child.destroy()

    def _card(self) -> ttk.Frame:
        frame = ttk.Frame(self.body, style="Card.TFrame", padding=16)
        frame.pack(fill="x", pady=6)
        return frame

    def _show_step(self, step: int) -> None:
        self._step = step
        self._clear_body()
        steps_meta = [
            ("1 / 5  Welcome & Install Mode", "Choose installation folder and components"),
            ("2 / 5  OpenRouter API Key", "Required for LLM, Window Agent, and optional Cloud Voice"),
            ("3 / 5  Voice Pipeline (English)", "Configure lightweight local or OpenRouter cloud voice"),
            ("4 / 5  MCP & Shortcuts", "Configure MCP server mode and client integrations"),
            ("5 / 5  Install & Configure", "Setting up environment, .env, models, and shortcuts"),
        ]
        sub, desc = steps_meta[step]
        self.lbl_subtitle.config(text=desc)
        self.lbl_step.config(text=sub)

        self.btn_back.config(state="normal" if 0 < step < 4 else "disabled")
        if step == 3:
            self.btn_next.config(text="Install", state="normal")
        elif step == 4:
            self.btn_next.config(text="Close", state="disabled")
        else:
            self.btn_next.config(text="Next →", state="normal")

        [
            self._render_step_welcome,
            self._render_step_openrouter,
            self._render_step_voice,
            self._render_step_mcp,
            self._render_step_install,
        ][step]()

    def _render_step_welcome(self) -> None:
        c1 = self._card()
        ttk.Label(c1, text="Installation Directory", style="Card.TLabel").pack(anchor="w")
        row = ttk.Frame(c1, style="Card.TFrame")
        row.pack(fill="x", pady=(6, 0))
        entry = tk.Entry(row, textvariable=self.var_install_dir, bg=BG, fg=TEXT, insertbackground=TEXT, relief="flat")
        entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 8))
        tk.Button(
            row, text="Browse...", command=self._browse_dir, bg=BORDER, fg=TEXT, relief="flat", padx=10, pady=4
        ).pack(side="right")

        c2 = self._card()
        ttk.Label(c2, text="Installation Profile", style="Card.TLabel").pack(anchor="w", pady=(0, 6))
        ttk.Radiobutton(
            c2,
            text="Full (Voice Assistant + Subtitle Overlay + REST API + MCP Server)",
            variable=self.var_install_mode,
            value="full",
        ).pack(anchor="w", pady=2)
        ttk.Radiobutton(
            c2,
            text="Headless (REST API + MCP Server only — no local audio/PySide6)",
            variable=self.var_install_mode,
            value="headless",
        ).pack(anchor="w", pady=2)

    def _browse_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.var_install_dir.get())
        if chosen:
            self.var_install_dir.set(chosen)

    def _render_step_openrouter(self) -> None:
        c = self._card()
        ttk.Label(c, text="OpenRouter API Key (OPENROUTER_API_KEY)", style="Card.TLabel").pack(anchor="w")
        ttk.Label(
            c,
            text="Get a key at https://openrouter.ai/keys. Stored locally in .env.",
            style="CardMuted.TLabel",
        ).pack(anchor="w", pady=(2, 8))

        self.entry_key = tk.Entry(
            c,
            textvariable=self.var_api_key,
            show="*",
            bg=BG,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
        )
        self.entry_key.pack(fill="x", ipady=6)

        row = ttk.Frame(c, style="Card.TFrame")
        row.pack(fill="x", pady=(8, 0))
        ttk.Checkbutton(
            row, text="Show key", variable=self.var_show_key, command=self._toggle_key_visibility
        ).pack(side="left")
        tk.Button(
            row, text="Test Key", command=self._test_openrouter_key, bg=BORDER, fg=TEXT, relief="flat", padx=12, pady=4
        ).pack(side="right")

        self.lbl_key_status = ttk.Label(c, text="", style="CardMuted.TLabel")
        self.lbl_key_status.pack(anchor="w", pady=(8, 0))

    def _toggle_key_visibility(self) -> None:
        self.entry_key.config(show="" if self.var_show_key.get() else "*")

    def _test_openrouter_key(self) -> None:
        key = self.var_api_key.get().strip()
        if not key:
            self.lbl_key_status.config(text="Please enter an API key first.", foreground=WARN)
            return
        self.lbl_key_status.config(text="Checking key...", foreground=MUTED)
        self.update_idletasks()
        try:
            req = urllib.request.Request(
                "https://openrouter.ai/api/v1/auth/key",
                headers={"Authorization": f"Bearer {key}"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 200:
                    self.lbl_key_status.config(text="Key is valid!", foreground=ACCENT)
                else:
                    self.lbl_key_status.config(text=f"Unexpected status: {resp.status}", foreground=WARN)
        except urllib.error.HTTPError as e:
            self.lbl_key_status.config(text=f"Key rejected (HTTP {e.code}).", foreground=WARN)
        except Exception as e:
            self.lbl_key_status.config(text=f"Connection error: {e}", foreground=WARN)

    def _render_step_voice(self) -> None:
        c1 = self._card()
        ttk.Label(c1, text="Voice Processing Mode (English)", style="Card.TLabel").pack(anchor="w", pady=(0, 6))
        ttk.Radiobutton(
            c1,
            text="Local (Lightweight: Vosk EN + faster-whisper base.en + Kokoro EN)",
            variable=self.var_voice_mode,
            value="local",
        ).pack(anchor="w", pady=2)
        ttk.Radiobutton(
            c1,
            text="Cloud via OpenRouter (Whisper v3 Turbo STT + OpenRouter Speech TTS)",
            variable=self.var_voice_mode,
            value="cloud",
        ).pack(anchor="w", pady=2)

        c2 = self._card()
        grid = ttk.Frame(c2, style="Card.TFrame")
        grid.pack(fill="x")

        ttk.Label(grid, text="Local Whisper model:", style="Card.TLabel").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Combobox(
            grid, textvariable=self.var_whisper_model, values=("tiny.en", "base.en", "small.en"), state="readonly", width=18
        ).grid(row=0, column=1, sticky="w", padx=12, pady=4)

        ttk.Label(grid, text="Compute device:", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Combobox(
            grid, textvariable=self.var_voice_device, values=("auto", "cuda", "cpu"), state="readonly", width=18
        ).grid(row=1, column=1, sticky="w", padx=12, pady=4)

        ttk.Label(grid, text="Wake word:", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=4)
        tk.Entry(grid, textvariable=self.var_wake_word, bg=BG, fg=TEXT, insertbackground=TEXT, relief="flat", width=21).grid(
            row=2, column=1, sticky="w", padx=12, pady=4, ipady=3
        )

        ttk.Checkbutton(
            c2,
            text="Pre-download local Vosk EN & Kokoro EN weights during setup",
            variable=self.var_download_models,
        ).pack(anchor="w", pady=(8, 0))

    def _render_step_mcp(self) -> None:
        c1 = self._card()
        ttk.Label(c1, text="MCP Server Mode", style="Card.TLabel").pack(anchor="w", pady=(0, 6))
        ttk.Radiobutton(
            c1,
            text="both — Orchestrator (execute_pc_task + get_agent_status) AND direct PC/GUI tools",
            variable=self.var_mcp_mode,
            value="both",
        ).pack(anchor="w", pady=2)
        ttk.Radiobutton(
            c1,
            text="orchestrator — High-level task delegation + live status polling only",
            variable=self.var_mcp_mode,
            value="orchestrator",
        ).pack(anchor="w", pady=2)
        ttk.Radiobutton(
            c1,
            text="tools — Direct PowerShell, window & GUI tools without intermediate LLM",
            variable=self.var_mcp_mode,
            value="tools",
        ).pack(anchor="w", pady=2)

        c2 = self._card()
        ttk.Label(c2, text="Client Integration & Shortcuts", style="Card.TLabel").pack(anchor="w", pady=(0, 6))
        ttk.Checkbutton(c2, text="Register MCP server in Claude Desktop config", variable=self.var_reg_claude).pack(
            anchor="w", pady=2
        )
        ttk.Checkbutton(c2, text="Register MCP server in Cursor (~/.cursor/mcp.json)", variable=self.var_reg_cursor).pack(
            anchor="w", pady=2
        )
        ttk.Checkbutton(c2, text="Create Desktop shortcuts (Atlas Voice & Atlas Server)", variable=self.var_create_shortcuts).pack(
            anchor="w", pady=2
        )
        tk.Button(
            c2, text="Copy MCP JSON Config", command=self._copy_mcp_json, bg=BORDER, fg=TEXT, relief="flat", padx=12, pady=4
        ).pack(anchor="w", pady=(8, 0))

    def _mcp_entry_dict(self) -> dict:
        install_dir = Path(self.var_install_dir.get()).resolve()
        python_exe = install_dir / "venv" / "Scripts" / "python.exe"
        mcp_script = install_dir / "mcp_server.py"
        return {
            "command": str(python_exe),
            "args": [str(mcp_script), "--mode", self.var_mcp_mode.get(), "--transport", "stdio"],
        }

    def _copy_mcp_json(self) -> None:
        snippet = json.dumps({"mcpServers": {"atlas-pc-control": self._mcp_entry_dict()}}, indent=2)
        self.clipboard_clear()
        self.clipboard_append(snippet)
        messagebox.showinfo("Copied", "MCP server JSON configuration copied to clipboard.")

    def _render_step_install(self) -> None:
        c = self._card()
        ttk.Label(c, text="Installation Progress", style="Card.TLabel").pack(anchor="w", pady=(0, 6))
        self.txt_log = scrolledtext.ScrolledText(
            c, height=16, bg=BG, fg=TEXT, insertbackground=TEXT, relief="flat", font=("Consolas", 9)
        )
        self.txt_log.pack(fill="both", expand=True)
        self._installing = True
        threading.Thread(target=self._run_install_worker, daemon=True).start()

    def _log(self, msg: str) -> None:
        self._log_q.put(msg)

    def _drain_logs(self) -> None:
        while not self._log_q.empty():
            line = self._log_q.get_nowait()
            if hasattr(self, "txt_log") and self.txt_log.winfo_exists():
                self.txt_log.insert("end", line + "\n")
                self.txt_log.see("end")
        self.after(100, self._drain_logs)

    def _run_cmd(self, cmd: list[str], cwd: Path) -> int:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            self._log(line.rstrip())
        return proc.wait()

    def _register_mcp_file(self, config_path: Path) -> None:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if config_path.is_file():
            try:
                data = json.loads(config_path.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        servers = data.setdefault("mcpServers", {})
        servers["atlas-pc-control"] = self._mcp_entry_dict()
        config_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        self._log(f"Registered MCP server in {config_path}")

    def _create_shortcut(self, name: str, target: str, args: str, workdir: Path) -> None:
        desktop = Path(os.path.expanduser("~")) / "Desktop"
        lnk = desktop / f"{name}.lnk"
        ps = (
            f'$ws = New-Object -ComObject WScript.Shell; '
            f'$s = $ws.CreateShortcut("{lnk}"); '
            f'$s.TargetPath = "{target}"; '
            f'$s.Arguments = "{args}"; '
            f'$s.WorkingDirectory = "{workdir}"; '
            f'$s.Save()'
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=False)
        self._log(f"Created shortcut: {lnk}")

    def _download_project_from_github(self, install_dir: Path) -> None:
        self._log(f"Project files not found in {install_dir}.")
        self._log(f"Downloading Atlas AI PC Control from GitHub...")
        install_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            zip_path = Path(tmp.name)
        try:
            urllib.request.urlretrieve(GITHUB_REPO_ZIP, str(zip_path))
            self._log("Extracting repository archive...")
            with zipfile.ZipFile(zip_path, "r") as zf:
                members = zf.infolist()
                top_prefix = members[0].filename.split("/")[0] + "/" if members else ""
                for member in members:
                    rel = member.filename[len(top_prefix):] if member.filename.startswith(top_prefix) else member.filename
                    if not rel:
                        continue
                    target = install_dir / rel
                    if member.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(member) as src, open(target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
            self._log("Project files extracted successfully.")
        finally:
            if zip_path.exists():
                zip_path.unlink(missing_ok=True)

    def _run_install_worker(self) -> None:
        try:
            install_dir = Path(self.var_install_dir.get()).resolve()
            venv_dir = install_dir / "venv"
            python_exe = venv_dir / "Scripts" / "python.exe"

            self._log(f"Target directory: {install_dir}")

            if not (install_dir / "main.py").is_file() or not (install_dir / "requirements.txt").is_file():
                self._download_project_from_github(install_dir)

            if not python_exe.is_file():
                sys_python = _find_system_python()
                if not sys_python:
                    raise RuntimeError(
                        "Python 3.10-3.12 was not found on this PC. "
                        "Please install Python from https://www.python.org/downloads/ (check 'Add Python to PATH') and retry."
                    )
                self._log(f"Creating Python virtual environment (venv) using {sys_python[0]}...")
                rc = self._run_cmd([*sys_python, "-m", "venv", str(venv_dir)], install_dir)
                if rc != 0:
                    raise RuntimeError("Failed to create virtual environment.")
            else:
                self._log("Existing venv detected — reusing it.")

            self._log("Installing/verifying dependencies from requirements.txt...")
            req_file = install_dir / "requirements.txt"
            if req_file.is_file():
                rc = self._run_cmd([str(python_exe), "-m", "pip", "install", "-r", str(req_file)], install_dir)
                if rc != 0:
                    self._log("Warning: some optional packages reported warnings; continuing setup.")

            self._log("Writing .env configuration...")
            env_updates = {
                "OPENROUTER_API_KEY": self.var_api_key.get().strip(),
                "VOICE_MODE": self.var_voice_mode.get(),
                "WHISPER_LOCAL_MODEL": self.var_whisper_model.get(),
                "VOICE_DEVICE": self.var_voice_device.get(),
                "WAKE_WORD": self.var_wake_word.get().strip().lower() or "atlas",
                "ATLAS_MCP_MODE": self.var_mcp_mode.get(),
            }
            _write_env_preserving(install_dir / ".env", env_updates)
            self._log(".env updated.")

            if (
                self.var_install_mode.get() == "full"
                and self.var_voice_mode.get() == "local"
                and self.var_download_models.get()
            ):
                self._log("Pre-downloading English Vosk & Kokoro TTS models...")
                self._run_cmd([str(python_exe), "-m", "utils.model_setup"], install_dir)

            if self.var_reg_claude.get():
                appdata = Path(os.getenv("APPDATA", ""))
                if appdata:
                    self._register_mcp_file(appdata / "Claude" / "claude_desktop_config.json")

            if self.var_reg_cursor.get():
                self._register_mcp_file(Path.home() / ".cursor" / "mcp.json")

            if self.var_create_shortcuts.get():
                if self.var_install_mode.get() == "full":
                    self._create_shortcut("Atlas Voice", str(python_exe), f'"{install_dir / "main.py"}"', install_dir)
                self._create_shortcut(
                    "Atlas API Server",
                    str(python_exe),
                    f'-m uvicorn server:app --host 127.0.0.1 --port 5050',
                    install_dir,
                )

            self._log("\nSetup complete! You can now close this wizard.")
        except Exception as exc:
            self._log(f"\nSetup failed: {exc}")
        finally:
            self._installing = False
            self.after(0, lambda: self.btn_next.config(state="normal"))

    def _on_back(self) -> None:
        if self._step > 0 and not self._installing:
            self._show_step(self._step - 1)

    def _on_next(self) -> None:
        if self._step == 4:
            self.destroy()
            return
        self._show_step(self._step + 1)


if __name__ == "__main__":
    app = AtlasSetupWizard()
    app.mainloop()
