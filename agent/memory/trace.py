"""ContextVar-based execution tracer for Atlas orchestrator and Window Agent."""

from contextvars import ContextVar, Token
from typing import Any


_CURRENT_TRACE: ContextVar[dict[str, Any] | None] = ContextVar("atlas_current_trace", default=None)
_CURRENT_WINDOW_STEPS: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "atlas_current_window_steps", default=None
)


def _truncate(value: Any, limit: int) -> str:
    text = str(value)
    if len(text) <= limit:
        return text
    return f"{text[:limit]}... (+{len(text) - limit} chars)"


def _sanitize_args(args: Any) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    clean: dict[str, Any] = {}
    for k, v in args.items():
        if isinstance(v, str) and (len(v) > 300 or "base64" in v.lower()):
            clean[k] = _truncate(v, 300)
        else:
            clean[k] = v
    return clean


def start_trace(user_request: str, open_windows_text: str = "") -> Token:
    """Initialize a fresh execution trace in the current async/thread context."""
    trace: dict[str, Any] = {
        "user_request": user_request,
        "open_windows_text": open_windows_text,
        "orchestrator_steps": [],
        "final_answer": "",
        "stuck_loop": False,
        "matched_scenario_ids": [],
        "_last_window_steps": [],
    }
    return _CURRENT_TRACE.set(trace)


def reset_trace(token: Token) -> None:
    """Restore the previous execution trace context."""
    _CURRENT_TRACE.reset(token)


def get_current_trace() -> dict[str, Any] | None:
    """Return a shallow snapshot of the active trace (excluding internal scratch keys)."""
    trace = _CURRENT_TRACE.get()
    if trace is None:
        return None
    return {
        "user_request": trace["user_request"],
        "open_windows_text": trace["open_windows_text"],
        "orchestrator_steps": list(trace["orchestrator_steps"]),
        "final_answer": trace["final_answer"],
        "stuck_loop": trace["stuck_loop"],
        "matched_scenario_ids": list(trace["matched_scenario_ids"]),
    }


def set_matched_scenario_ids(ids: list[int]) -> None:
    trace = _CURRENT_TRACE.get()
    if trace is not None:
        trace["matched_scenario_ids"] = list(ids)


def mark_stuck_loop() -> None:
    trace = _CURRENT_TRACE.get()
    if trace is not None:
        trace["stuck_loop"] = True


def set_final_answer(text: str) -> None:
    trace = _CURRENT_TRACE.get()
    if trace is not None:
        trace["final_answer"] = _truncate(text, 1000)


def start_window_trace() -> Token:
    """Start capturing nested Window Agent steps for a single interact_with_window call."""
    return _CURRENT_WINDOW_STEPS.set([])


def finish_window_trace(token: Token) -> list[dict[str, Any]]:
    """Finish capturing Window Agent steps, store them on the active trace, and reset."""
    steps = list(_CURRENT_WINDOW_STEPS.get() or [])
    _CURRENT_WINDOW_STEPS.reset(token)
    trace = _CURRENT_TRACE.get()
    if trace is not None:
        trace["_last_window_steps"] = steps
    return steps


def consume_last_window_steps() -> list[dict[str, Any]] | None:
    """Pop the most recent Window Agent steps attached to the active trace."""
    trace = _CURRENT_TRACE.get()
    if trace is None:
        return None
    steps = trace.get("_last_window_steps") or []
    trace["_last_window_steps"] = []
    return steps or None


def record_window_step(tool_name: str, args: dict[str, Any], result: str, ok: bool = True) -> None:
    """Append a single Window Agent tool step (never storing image payloads)."""
    steps = _CURRENT_WINDOW_STEPS.get()
    if steps is None:
        return
    steps.append(
        {
            "tool": tool_name,
            "args": _sanitize_args(args),
            "result": _truncate(result, 300),
            "ok": bool(ok),
        }
    )


def record_orchestrator_step(
    tool_name: str,
    args: dict[str, Any],
    result: str,
    ok: bool = True,
    window_steps: list[dict[str, Any]] | None = None,
) -> None:
    """Append an orchestrator tool step to the active execution trace."""
    trace = _CURRENT_TRACE.get()
    if trace is None:
        return
    entry: dict[str, Any] = {
        "tool": tool_name,
        "args": _sanitize_args(args),
        "result": _truncate(result, 500),
        "ok": bool(ok),
    }
    if window_steps:
        entry["window_steps"] = window_steps
    trace["orchestrator_steps"].append(entry)
