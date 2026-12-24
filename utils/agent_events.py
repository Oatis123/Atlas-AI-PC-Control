"""Lightweight in-process event bus for surfacing active agents to the desktop overlay."""

from collections.abc import Callable
import logging
import threading
from typing import Any

_lock = threading.Lock()
_listener: Callable[[dict[str, Any]], None] | None = None


def set_event_listener(listener: Callable[[dict[str, Any]], None] | None) -> None:
    """Register (or clear) the UI callback that receives agent lifecycle events."""
    global _listener
    with _lock:
        _listener = listener


def emit_agent_event(event: dict[str, Any]) -> None:
    """Dispatch an event to the registered listener without interrupting agent execution."""
    with _lock:
        cb = _listener
    if cb is None:
        return
    try:
        cb(event)
    except Exception as exc:
        logging.debug(f"[AgentEvents] Listener error: {exc}")


def format_window_agent_name(win_name: str, max_base: int = 24) -> str:
    """Turn a raw window title into a concise '<App/Window> Agent' display name."""
    raw = (win_name or "").strip()
    if not raw:
        return "Window Agent"
    # Take the trailing app segment for titles like "Document - Google Chrome".
    parts = [p.strip() for p in raw.replace("—", "-").replace("–", "-").split(" - ") if p.strip()]
    base = parts[-1] if len(parts) > 1 else raw
    if len(base) > max_base:
        base = base[: max_base - 1].rstrip() + "…"
    return f"{base} Agent"
