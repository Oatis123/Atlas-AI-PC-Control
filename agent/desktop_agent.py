"""Fullscreen desktop-wide VLM agent.

The orchestrator delegates cross-window tasks, desktop icon operations, taskbar/tray
interactions, and native system overlays here via `interact_with_desktop`.
"""

import asyncio
import json
import logging
import os
import time
from typing import TypedDict

from dotenv import load_dotenv

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.graph import END, StateGraph

from agent.memory.trace import finish_window_trace, record_window_step, start_window_trace
from agent.models.openrouter_models import glm_53_flash_vision as desktop_model
from agent.prompts.desktop_agent_prompt import desktop_agent_prompt as prompt
from agent.tools.desktop_control_tools import (
    capture_screen,
    click_screen,
    drag_screen,
    move_screen,
    press_keys,
    scroll_screen,
)
from agent.tools.useful_tools import waiting
from utils.agent_events import emit_agent_event

if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

load_dotenv()

MAX_STEPS = int(os.getenv("DESKTOP_MAX_STEPS", "25"))  # non-capture tool-call turns per task
MAX_LLM_TURNS = int(os.getenv("DESKTOP_MAX_LLM_TURNS", str(MAX_STEPS * 2)))  # safety ceiling including pure captures
DESKTOP_MAX_HISTORY_MESSAGES = int(os.getenv("DESKTOP_MAX_HISTORY_MESSAGES", "20"))

# Single shared sliding text history for the fullscreen Desktop Agent.
_DESKTOP_HISTORY: list[BaseMessage] = []


def _record_desktop_turn(task: str, final_answer: str) -> None:
    if DESKTOP_MAX_HISTORY_MESSAGES <= 0:
        return
    _DESKTOP_HISTORY.append(HumanMessage(content=task))
    _DESKTOP_HISTORY.append(AIMessage(content=str(final_answer)))
    max_msgs = (DESKTOP_MAX_HISTORY_MESSAGES // 2) * 2
    if max_msgs > 0 and len(_DESKTOP_HISTORY) > max_msgs:
        del _DESKTOP_HISTORY[:-max_msgs]


def clear_desktop_history() -> None:
    _DESKTOP_HISTORY.clear()

tools = [
    capture_screen,
    click_screen,
    move_screen,
    drag_screen,
    scroll_screen,
    press_keys,
    waiting,
]
tools_by_name = {t.name: t for t in tools}
model_with_tools = desktop_model.bind_tools(tools)


class DesktopState(TypedDict):
    messages: list[BaseMessage]


def _short(text, limit: int = 800) -> str:
    s = str(text).replace("\n", " ⏎ ")
    return s if len(s) <= limit else f"{s[:limit]}… (+{len(s) - limit} chars)"


def _is_image_msg(m) -> bool:
    return (
        isinstance(m, HumanMessage)
        and isinstance(m.content, list)
        and any(isinstance(c, dict) and c.get("type") == "image_url" for c in m.content)
    )


_REPEATABLE_TOOLS = {"scroll_screen", "press_keys", "waiting"}


def _count_agent_turns(messages: list[BaseMessage], capture_tool: str) -> tuple[int, int]:
    """Return (action_steps, total_tool_turns), excluding pure capture turns from action_steps."""
    action_steps = 0
    total_turns = 0
    for m in messages:
        tcs = getattr(m, "tool_calls", None) if isinstance(m, AIMessage) else None
        if not tcs:
            continue
        total_turns += 1
        if any(tc.get("name") != capture_tool for tc in tcs):
            action_steps += 1
    return action_steps, total_turns


def _detect_desktop_stuck_loop(
    messages: list[BaseMessage],
    capture_tool: str = "capture_screen",
    threshold: int = 3,
    repeat_threshold: int = 5,
) -> str | None:
    """Detect repeated identical non-capture actions (skipping pure capture turns)."""
    actions: list[tuple[str, set[str], bool]] = []
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        tcs = getattr(m, "tool_calls", None) if isinstance(m, AIMessage) else None
        if not tcs:
            continue
        names = {str(tc.get("name", "")) for tc in tcs}
        if names == {capture_tool}:
            continue
        errored = False
        for nxt in messages[i + 1 :]:
            if isinstance(nxt, AIMessage):
                break
            if isinstance(nxt, ToolMessage):
                txt = str(nxt.content)
                if txt.startswith("Ошибка") or "error" in txt.lower():
                    errored = True
        sig = json.dumps(
            [(tc.get("name"), tc.get("args", {})) for tc in tcs],
            sort_keys=True,
            ensure_ascii=False,
        )
        actions.append((sig, names, errored))
        if len(actions) >= max(threshold, repeat_threshold):
            break

    if not actions:
        return None
    first_sig, first_names, _ = actions[0]
    streak = 0
    any_err = False
    for sig, _, errored in actions:
        if sig != first_sig:
            break
        streak += 1
        any_err = any_err or errored

    limit = repeat_threshold if (first_names <= _REPEATABLE_TOOLS and not any_err) else threshold
    return first_sig if streak >= limit else None


async def agent_node(state: DesktopState) -> dict:
    logging.info("--- [Desktop Agent] Entering agent_node ---")
    stuck_sig = _detect_desktop_stuck_loop(state["messages"], capture_tool="capture_screen")
    if stuck_sig:
        logging.warning(f"[Desktop Agent] Stuck loop detected ({stuck_sig}) — stopping.")
        return {"messages": state["messages"] + [AIMessage(content=(
            f"FAILURE: stuck loop detected — repeated the same action without progress: {_short(stuck_sig, 200)}"
        ))]}

    action_steps, total_turns = _count_agent_turns(state["messages"], capture_tool="capture_screen")
    if action_steps >= MAX_STEPS or total_turns >= MAX_LLM_TURNS:
        last_result = next(
            (m.content for m in reversed(state["messages"]) if isinstance(m, ToolMessage)), "—"
        )
        reason = (
            f"step limit ({MAX_STEPS})" if action_steps >= MAX_STEPS
            else f"turn limit ({MAX_LLM_TURNS})"
        )
        logging.warning(f"[Desktop Agent] {reason} reached (actions={action_steps}, turns={total_turns}) — stopping.")
        return {"messages": state["messages"] + [AIMessage(content=(
            f"FAILURE: {reason} reached, task not confirmed. "
            f"Last action result: {_short(last_result, 300)}"
        ))]}

    for msg in state["messages"]:
        if getattr(msg, "type", "") == "ai" and not getattr(msg, "content", "") and getattr(msg, "tool_calls", None):
            msg.content = "Calling tools..."

    t0 = time.time()
    response = None
    for attempt in range(3):
        try:
            response = await model_with_tools.ainvoke(state["messages"])
            break
        except Exception as e:
            if "429" in str(e) or "rate" in str(e).lower():
                logging.warning(f"[Desktop Agent 429] Rate limited, retrying in 3s ({attempt + 1}/3)...")
                await asyncio.sleep(3)
            else:
                raise
    if response is None:
        raise RuntimeError("Ошибка OpenRouter: превышен лимит запросов (429).")

    logging.info(
        f"[Desktop Agent LLM TIME] {time.time() - t0:.2f}s | tool_calls={bool(getattr(response, 'tool_calls', None))}"
    )
    for tc in getattr(response, "tool_calls", None) or []:
        logging.info(f"[Desktop Agent] plan: {tc['name']}({tc.get('args', {})})")
    return {"messages": state["messages"] + [response]}


async def tool_node(state: DesktopState) -> dict:
    last = state["messages"][-1]
    new_capture = any(tc["name"] == "capture_screen" for tc in last.tool_calls)

    history = list(state["messages"])
    if new_capture:
        for i, m in enumerate(history):
            if _is_image_msg(m):
                history[i] = HumanMessage(content="[previous desktop screenshot hidden to save context]")

    tool_results = []
    image_msgs = []
    for tc in last.tool_calls:
        t = tools_by_name.get(tc["name"])
        t0 = time.time()
        logging.info(f"[Desktop Agent] Executing: {tc['name']}({tc.get('args', {})})")
        if t is None:
            err_msg = f"Ошибка: неизвестный инструмент '{tc['name']}'."
            tool_results.append(ToolMessage(content=err_msg, tool_call_id=tc["id"]))
            record_window_step(tc["name"], tc.get("args", {}), err_msg, ok=False)
            continue
        try:
            obs = await t.ainvoke(tc["args"])
        except Exception as e:
            logging.error(f"[Desktop Agent] Tool error {tc['name']}: {e}")
            err_msg = f"Ошибка вызова инструмента: {e}"
            tool_results.append(ToolMessage(content=err_msg, tool_call_id=tc["id"]))
            record_window_step(tc["name"], tc.get("args", {}), err_msg, ok=False)
            continue

        dt = time.time() - t0
        if tc["name"] == "capture_screen" and isinstance(obs, dict) and "screenshot_data" in obs:
            w, h = obs.get("width"), obs.get("height")
            tool_results.append(ToolMessage(
                content=f"Desktop screenshot captured ({w}x{h} px). Read coordinates directly from it.",
                tool_call_id=tc["id"],
            ))
            image_msgs.append(HumanMessage(content=[
                {"type": "text", "text": f"Desktop screenshot ({w}x{h} px):"},
                {"type": "image_url", "image_url": {"url": f"data:{obs['mime_type']};base64,{obs['screenshot_data']}"}},
            ]))
            record_window_step(tc["name"], tc.get("args", {}), f"Screenshot {w}x{h}", ok=True)
            logging.info(f"[Desktop Agent] capture_screen in {dt:.2f}s -> {w}x{h}")
        else:
            is_err = isinstance(obs, dict) and "error" in obs
            if is_err:
                obs = f"Ошибка: {obs['error']}"
            obs_str = str(obs)
            ok = not (is_err or obs_str.startswith("Ошибка"))
            record_window_step(tc["name"], tc.get("args", {}), obs_str, ok=ok)
            logging.info(f"[Desktop Agent] {tc['name']} in {dt:.2f}s -> {_short(obs_str)}")
            tool_results.append(ToolMessage(content=obs_str, tool_call_id=tc["id"]))

    return {"messages": history + tool_results + image_msgs}


def should_continue(state: DesktopState) -> str:
    last = state["messages"][-1]
    return "continue" if getattr(last, "tool_calls", None) else "end"


workflow = StateGraph(DesktopState)
workflow.add_node("agent", agent_node)
workflow.add_node("action", tool_node)
workflow.set_entry_point("agent")
workflow.add_conditional_edges("agent", should_continue, {"continue": "action", "end": END})
workflow.add_edge("action", "agent")
graph = workflow.compile()

config = {"recursion_limit": max(60, MAX_LLM_TURNS * 2 + 10)}


async def request_to_desktop_agent(task: str, first_shot: dict) -> str:
    logging.info(f"[Desktop Agent] Request: {task}")
    try:
        shot_msg = HumanMessage(content=[
            {
                "type": "text",
                "text": f"Current desktop screenshot ({first_shot['width']}x{first_shot['height']} px) — this is your initial capture_screen:",
            },
            {
                "type": "image_url",
                "image_url": {"url": f"data:{first_shot['mime_type']};base64,{first_shot['screenshot_data']}"},
            },
        ])
        past = list(_DESKTOP_HISTORY)
        if past:
            logging.info(f"[Desktop Agent] Loaded shared history: {len(past)} messages")
        input_data = {"messages": [SystemMessage(prompt)] + past + [HumanMessage(content=task), shot_msg]}
        response = await graph.ainvoke(input=input_data, config=config)
        final_answer = response["messages"][-1].content
        _record_desktop_turn(task, final_answer)
        logging.info(f"[Desktop Agent] Final answer: {final_answer}")
        return final_answer
    except Exception as e:
        logging.error(f"[Desktop Agent] Error: {e}", exc_info=True)
        return f"Ошибка работы агента экрана: {e}"


@tool
async def interact_with_desktop(task: str = "") -> str:
    """Delegate a fullscreen / cross-window GUI task to the Desktop Agent.

    Use this ONLY when the task spans multiple windows or involves the Desktop itself:
    dragging a file from Desktop or File Explorer into a browser/app window, taskbar,
    system tray, notifications, or rearranging windows side-by-side.
    For tasks confined inside ONE open application window, prefer `interact_with_window`.

    Arguments:
    - task: Clear GOAL description (e.g. "Snap Firefox to the right, then drag 'report.txt' from the Desktop into the Google Drive window").
    Returns "SUCCESS: ...", "PARTIAL: ...", "FAILURE: ...", or "NEED_INFO: ...".
    """
    if not task or not task.strip():
        return "Ошибка: обязателен аргумент task (описание задачи)."

    logging.info(f"[Tool: interact_with_desktop] task: '{task}'")
    try:
        first_shot = await capture_screen.ainvoke({"settle": False})
    except Exception as e:
        return f"FAILURE: не удалось сделать скриншот экрана: {e}"

    desk_token = start_window_trace()
    emit_agent_event({
        "type": "active_agent",
        "agent": "Global Window Agent",
        "role": "desktop",
    })
    try:
        result = await request_to_desktop_agent(task.strip(), first_shot)
    finally:
        finish_window_trace(desk_token)
        emit_agent_event({"type": "active_agent", "agent": "Atlas", "role": "orchestrator"})
    if result.lstrip().upper().startswith("PARTIAL"):
        result += (
            " [NOTE: the actions were already performed — do NOT call "
            "interact_with_desktop again for this task; report the outcome.]"
        )
    return result
