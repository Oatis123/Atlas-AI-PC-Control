"""Atlas AI PC Control — MCP Server.

Supports three tool modes via ``--mode`` or ``ATLAS_MCP_MODE``:
  - ``orchestrator``: High-level ``execute_pc_task`` + ``get_agent_status`` + ``clear_agent_history``.
  - ``tools``: Direct low-level Windows / PowerShell / GUI tools without an intermediate LLM.
  - ``both``: Registers both orchestrator and low-level tools (default).

Supports ``stdio`` (default for IDE/desktop MCP clients) and ``streamable-http`` / ``sse``.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from mcp.server.mcpserver import MCPServer

from utils.logging_setup import setup_logging

load_dotenv()
setup_logging()

logger = logging.getLogger("atlas.mcp")


@dataclass
class TaskRecord:
    task_id: str
    prompt: str
    status: str = "queued"  # queued | running | completed | failed
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    current_step: str = "Queued"
    recent_steps: list[str] = field(default_factory=list)
    result: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        end_t = self.finished_at or time.time()
        elapsed = round(end_t - (self.started_at or self.created_at), 2)
        return {
            "task_id": self.task_id,
            "status": self.status,
            "prompt": self.prompt,
            "current_step": self.current_step,
            "steps_count": len(self.recent_steps),
            "recent_steps": self.recent_steps[-15:],
            "elapsed_seconds": elapsed,
            "result": self.result,
            "error": self.error,
        }


_TASKS: dict[str, TaskRecord] = {}
_BACKGROUND_TASKS: set[asyncio.Task] = set()
_SESSION_HISTORY: list[BaseMessage] = []
_MAX_HISTORY_MESSAGES = int(os.getenv("MCP_MAX_HISTORY_MESSAGES", "20"))


def _extract_final_text(messages: list[BaseMessage] | None) -> str:
    if not messages:
        return "Task completed (no text output)."
    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and msg.content and msg.content != "Вызываю инструменты...":
            return msg.content if isinstance(msg.content, str) else str(msg.content)
    return str(messages[-1].content)


async def _run_orchestrator_task(task_id: str, prompt: str) -> str:
    from agent.agent import _summarize_chunk, _system_message, graph

    rec = _TASKS[task_id]
    rec.status = "running"
    rec.started_at = time.time()
    rec.current_step = "Starting Atlas orchestrator"
    rec.recent_steps.append(rec.current_step)

    try:
        input_msgs = list(_SESSION_HISTORY) + [HumanMessage(content=prompt)]
        input_data = {"messages": [_system_message()] + input_msgs}

        final_answer = None
        last_chunk = None
        async for chunk in graph.astream(input_data, config={"recursion_limit": 200}):
            if "__end__" not in chunk:
                summary = _summarize_chunk(chunk)
                rec.current_step = summary[:240]
                rec.recent_steps.append(rec.current_step)
            last_chunk = chunk
            if "__end__" in chunk:
                final_answer = chunk["__end__"]

        msgs = None
        if final_answer:
            msgs = final_answer.get("messages")
        elif last_chunk and "agent" in last_chunk:
            msgs = last_chunk["agent"].get("messages")

        result_text = _extract_final_text(msgs)

        _SESSION_HISTORY.append(HumanMessage(content=prompt))
        _SESSION_HISTORY.append(AIMessage(content=result_text))
        if len(_SESSION_HISTORY) > _MAX_HISTORY_MESSAGES:
            del _SESSION_HISTORY[:-_MAX_HISTORY_MESSAGES]

        rec.status = "completed"
        rec.current_step = "Completed"
        rec.result = result_text
        rec.finished_at = time.time()
        return result_text
    except Exception as exc:
        logger.exception("Orchestrator task %s failed", task_id)
        rec.status = "failed"
        rec.current_step = f"Failed: {exc}"
        rec.error = str(exc)
        rec.finished_at = time.time()
        raise


def _register_orchestrator_tools(mcp: MCPServer) -> None:
    @mcp.tool()
    async def execute_pc_task(prompt: str, async_mode: bool = True) -> dict[str, Any]:
        """Run a high-level Windows PC automation task via the Atlas LangGraph orchestrator.

        Args:
            prompt: Natural-language instruction (e.g. "Open Notepad and write hello").
            async_mode: If True (default), starts in the background and returns a task_id
                for polling with ``get_agent_status``. Set False to wait for completion.
        """
        if not prompt or not prompt.strip():
            return {"status": "error", "error": "Prompt cannot be empty."}

        task_id = uuid.uuid4().hex[:12]
        rec = TaskRecord(task_id=task_id, prompt=prompt.strip())
        _TASKS[task_id] = rec

        if async_mode:
            task = asyncio.create_task(_run_orchestrator_task(task_id, rec.prompt))
            _BACKGROUND_TASKS.add(task)
            task.add_done_callback(_BACKGROUND_TASKS.discard)
            return {
                "status": "running",
                "task_id": task_id,
                "message": "Task started in background. Poll get_agent_status(task_id) for progress.",
            }

        try:
            result_text = await _run_orchestrator_task(task_id, rec.prompt)
            return {"status": "completed", "task_id": task_id, "result": result_text}
        except Exception as exc:
            return {"status": "failed", "task_id": task_id, "error": str(exc)}

    @mcp.tool()
    async def get_agent_status(task_id: str | None = None) -> dict[str, Any]:
        """Get the current execution status of the Atlas orchestrator agent.

        Args:
            task_id: Optional task ID returned by ``execute_pc_task``. If omitted,
                returns overall busy state and a summary of recent tasks.
        """
        if task_id:
            rec = _TASKS.get(task_id)
            if not rec:
                return {"status": "not_found", "error": f"Unknown task_id: {task_id}"}
            return rec.to_dict()

        running = [r.to_dict() for r in _TASKS.values() if r.status in ("queued", "running")]
        recent = [r.to_dict() for r in list(_TASKS.values())[-10:]]
        return {
            "is_busy": bool(running),
            "active_count": len(running),
            "active_tasks": running,
            "recent_tasks": recent,
        }

    @mcp.tool()
    async def clear_agent_history() -> dict[str, Any]:
        """Clear the orchestrator's multi-turn conversation memory."""
        turns = len(_SESSION_HISTORY) // 2
        _SESSION_HISTORY.clear()
        return {"status": "success", "cleared_turns": turns}


def _register_direct_tools(mcp: MCPServer) -> None:
    from agent.tools.pc_control_tools import (
        execute_bash_command as _ps_tool,
        find_application_name as _find_app_tool,
        get_open_windows as _windows_tool,
        simulate_keyboard as _kbd_tool,
        start_application as _start_app_tool,
    )
    from agent.tools.useful_tools import waiting as _wait_tool
    from agent.tools.vision_control_tools import (
        capture_window as _capture_tool,
        click_window as _click_tool,
        drag_window as _drag_tool,
        move_window as _move_tool,
        scroll_window as _scroll_tool,
    )
    from agent.tools.web_tools import search_web as _web_tool
    from agent.window_agent import interact_with_window as _win_agent_tool

    @mcp.tool()
    async def execute_bash_command(command: str) -> str:
        """Execute a PowerShell command on the local Windows PC and return its output."""
        return await _ps_tool.ainvoke({"command": command})

    @mcp.tool()
    async def get_open_windows() -> str:
        """List all currently visible Windows application windows and their process names."""
        return await _windows_tool.ainvoke({})

    @mcp.tool()
    async def find_application_name(approximate_name: str) -> str:
        """Search installed Windows applications by an approximate name."""
        return await _find_app_tool.ainvoke({"approximate_name": approximate_name})

    @mcp.tool()
    async def start_application(app_name: str) -> str:
        """Launch an installed Windows application by name."""
        return await _start_app_tool.ainvoke({"app_name": app_name})

    @mcp.tool()
    async def interact_with_window(win_name: str, task: str) -> str:
        """Delegate a GUI goal on a specific window to the screenshot-driven Window Agent."""
        return await _win_agent_tool.ainvoke({"win_name": win_name, "task": task})

    @mcp.tool()
    async def capture_window(name: str, settle: bool = True) -> dict[str, Any]:
        """Capture a screenshot of a window (returns width, height, mime_type, base64 screenshot_data)."""
        return await _capture_tool.ainvoke({"name": name, "settle": settle})

    @mcp.tool()
    async def click_window(
        name: str, x: int, y: int, button: str = "left", modifiers: str = ""
    ) -> str:
        """Click at window-relative pixel coordinates (x, y) in the target window (left/double/triple/right/middle, optional modifiers like 'ctrl' or 'shift')."""
        return await _click_tool.ainvoke(
            {"name": name, "x": x, "y": y, "button": button, "modifiers": modifiers}
        )

    @mcp.tool()
    async def move_window(name: str, x: int, y: int, duration: float = 0.2) -> str:
        """Hover the mouse cursor at window-relative coordinates (x, y) without clicking."""
        return await _move_tool.ainvoke(
            {"name": name, "x": x, "y": y, "duration": duration}
        )

    @mcp.tool()
    async def drag_window(
        name: str,
        from_x: int,
        from_y: int,
        to_x: int,
        to_y: int,
        button: str = "left",
        duration: float = 0.5,
        modifiers: str = "",
    ) -> str:
        """Drag from (from_x, from_y) to (to_x, to_y) in the target window (drag-and-drop, sliders, selection, panning, swipes)."""
        return await _drag_tool.ainvoke(
            {
                "name": name,
                "from_x": from_x,
                "from_y": from_y,
                "to_x": to_x,
                "to_y": to_y,
                "button": button,
                "duration": duration,
                "modifiers": modifiers,
            }
        )

    @mcp.tool()
    async def scroll_window(
        name: str,
        x: int,
        y: int,
        direction: str = "down",
        amount: int = 5,
        modifiers: str = "",
    ) -> str:
        """Scroll at window-relative coordinates (x, y) in the target window (optional modifiers='ctrl' for zoom)."""
        return await _scroll_tool.ainvoke(
            {
                "name": name,
                "x": x,
                "y": y,
                "direction": direction,
                "amount": amount,
                "modifiers": modifiers,
            }
        )

    @mcp.tool()
    async def simulate_keyboard(name: str, keys: str) -> str:
        """Send keyboard shortcuts or text to a target window."""
        return await _kbd_tool.ainvoke({"name": name, "keys": keys})

    @mcp.tool()
    async def waiting(sec: int) -> str:
        """Wait for a specified number of seconds."""
        return await _wait_tool.ainvoke({"sec": sec})

    @mcp.tool()
    async def search_web(query: str, num_results: int = 5) -> str:
        """Search the web and return top results."""
        return await _web_tool.ainvoke({"query": query, "num_results": num_results})


def create_mcp_server(mode: str = "both") -> MCPServer:
    normalized = mode.strip().lower()
    if normalized not in ("orchestrator", "tools", "both"):
        raise ValueError(f"Unsupported MCP mode '{mode}'. Use 'orchestrator', 'tools', or 'both'.")

    mcp = MCPServer(
        name="atlas-pc-control",
        title="Atlas AI PC Control",
        description=(
            "Windows PC automation MCP server with switchable orchestrator "
            "(execute_pc_task + get_agent_status) and direct PC/GUI tools."
        ),
        version="1.0.0",
    )

    if normalized in ("orchestrator", "both"):
        _register_orchestrator_tools(mcp)
    if normalized in ("tools", "both"):
        _register_direct_tools(mcp)

    logger.info("Initialized Atlas MCP server (mode=%s)", normalized)
    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="Atlas AI PC Control MCP Server")
    parser.add_argument(
        "--mode",
        choices=("orchestrator", "tools", "both"),
        default=os.getenv("ATLAS_MCP_MODE", "both"),
        help="MCP tool exposure mode (default: ATLAS_MCP_MODE or 'both').",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http", "sse"),
        default=os.getenv("ATLAS_MCP_TRANSPORT", "stdio"),
        help="MCP transport protocol (default: stdio).",
    )
    parser.add_argument("--host", default=os.getenv("ATLAS_MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("ATLAS_MCP_PORT", "8000")))
    args = parser.parse_args()

    server = create_mcp_server(mode=args.mode)
    if args.transport == "stdio":
        server.run(transport="stdio")
    else:
        server.run(transport=args.transport, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
