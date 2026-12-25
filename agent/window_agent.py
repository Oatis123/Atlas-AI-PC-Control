"""Screenshot-driven window agent (single VLM model).

The orchestrator delegates every GUI task here via `interact_with_window`. The agent
sees a screenshot of the window (the first one is attached to the request), acts with
the keyboard and pixel clicks, and re-captures to read the result:
look at the image -> act -> capture_window -> repeat.
"""

import asyncio
import json
import logging
import os
import time

import win32gui
from dotenv import load_dotenv

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage, SystemMessage
from langchain_core.tools import tool
from langgraph.graph import StateGraph, END
from typing import TypedDict

from agent.models.openrouter_models import glm_53_flash_vision as window_model
from agent.tools.vision_control_tools import (
    capture_window,
    click_window,
    drag_window,
    move_window,
    scroll_window,
)
from agent.tools.pc_control_tools import simulate_keyboard, _find_hwnd, _process_name
from agent.tools.useful_tools import waiting
from agent.prompts.window_agent_prompt import window_agent_prompt as prompt
from agent.memory.scenario_store import format_hints_for_window_agent, get_scenario_store
from agent.memory.trace import finish_window_trace, record_window_step, start_window_trace
from utils.agent_events import emit_agent_event, format_window_agent_name

# Logging is configured once by utils.logging_setup.setup_logging() at process
# start (see main.py / server.py). Fall back to a basic console config only when
# this module is imported standalone.
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

load_dotenv()

MAX_STEPS = int(os.getenv("WINDOW_MAX_STEPS", "25"))  # non-capture tool-call turns per task
MAX_LLM_TURNS = int(os.getenv("WINDOW_MAX_LLM_TURNS", str(MAX_STEPS * 2)))  # safety ceiling including pure captures
WINDOW_MAX_HISTORY_MESSAGES = int(os.getenv("WINDOW_MAX_HISTORY_MESSAGES", "20"))

# Per-window sliding text history keyed by HWND (survives dynamic title changes).
_WINDOW_HISTORIES: dict[int, list[BaseMessage]] = {}


def _prune_dead_window_histories() -> None:
    dead = [h for h in _WINDOW_HISTORIES if not win32gui.IsWindow(h)]
    for h in dead:
        _WINDOW_HISTORIES.pop(h, None)


def _record_window_turn(hwnd: int | None, req: str, final_answer: str) -> None:
    if not hwnd or WINDOW_MAX_HISTORY_MESSAGES <= 0:
        return
    _prune_dead_window_histories()
    hist = _WINDOW_HISTORIES.setdefault(hwnd, [])
    hist.append(HumanMessage(content=req))
    hist.append(AIMessage(content=str(final_answer)))
    max_msgs = (WINDOW_MAX_HISTORY_MESSAGES // 2) * 2
    if max_msgs > 0 and len(hist) > max_msgs:
        del hist[:-max_msgs]


def clear_window_history(hwnd: int | None = None) -> None:
    if hwnd is None:
        _WINDOW_HISTORIES.clear()
    else:
        _WINDOW_HISTORIES.pop(hwnd, None)

tools = [
    capture_window,
    click_window,
    move_window,
    drag_window,
    scroll_window,
    simulate_keyboard,
    waiting,
]
tools_by_name = {t.name: t for t in tools}
model_with_tools = window_model.bind_tools(tools)


class AgentState(TypedDict):
    messages: list[BaseMessage]


def _short(text, limit: int = 800) -> str:
    s = str(text).replace("\n", " ⏎ ")
    return s if len(s) <= limit else f"{s[:limit]}… (+{len(s) - limit} символов)"


def _is_image_msg(m) -> bool:
    return (
        isinstance(m, HumanMessage)
        and isinstance(m.content, list)
        and any(isinstance(c, dict) and c.get("type") == "image_url" for c in m.content)
    )


_REPEATABLE_TOOLS = {"scroll_window", "simulate_keyboard", "waiting"}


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


def _detect_window_stuck_loop(
    messages: list[BaseMessage],
    capture_tool: str = "capture_window",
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


async def agent_node(state: AgentState) -> dict:
    logging.info("--- [Window Agent] Вход в agent_node ---")

    stuck_sig = _detect_window_stuck_loop(state["messages"], capture_tool="capture_window")
    if stuck_sig:
        logging.warning(f"⚠️ [Window Agent] Обнаружено зацикливание ({stuck_sig}) — останавливаю.")
        return {"messages": state["messages"] + [AIMessage(content=(
            f"FAILURE: stuck loop detected — repeated the same action without progress: {_short(stuck_sig, 200)}"
        ))]}

    # Жёсткий лимит в коде: одиночные capture_window не сжигают бюджет действий,
    # но total_turns остаётся общим предохранителем.
    action_steps, total_turns = _count_agent_turns(state["messages"], capture_tool="capture_window")
    if action_steps >= MAX_STEPS or total_turns >= MAX_LLM_TURNS:
        last_result = next(
            (m.content for m in reversed(state["messages"]) if isinstance(m, ToolMessage)), "—"
        )
        reason = (
            f"step limit ({MAX_STEPS})" if action_steps >= MAX_STEPS
            else f"turn limit ({MAX_LLM_TURNS})"
        )
        logging.warning(f"⚠️ [Window Agent] Лимит {reason} исчерпан (actions={action_steps}, turns={total_turns}) — останавливаю.")
        return {"messages": state["messages"] + [AIMessage(content=(
            f"FAILURE: {reason} reached, task not confirmed. "
            f"Last action result: {_short(last_result, 300)}"
        ))]}

    for msg in state["messages"]:
        if getattr(msg, "type", "") == "ai" and not getattr(msg, "content", "") and getattr(msg, "tool_calls", None):
            msg.content = "Calling tools..."

    logging.info(f"[Window Agent] Сообщений в истории: {len(state['messages'])}")
    t0 = time.time()

    response = None
    for attempt in range(3):
        try:
            response = await model_with_tools.ainvoke(state["messages"])
            break
        except Exception as e:
            if "429" in str(e) or "rate" in str(e).lower():
                logging.warning(f"⚠️ [Window Agent 429] Лимит запросов. Ожидание 3 сек ({attempt+1}/3)...")
                await asyncio.sleep(3)
            else:
                raise
    if response is None:
        raise RuntimeError("Ошибка OpenRouter: превышен лимит запросов (429).")

    logging.info(
        f"⏱️ [Window Agent LLM TIME] Ответ за {time.time() - t0:.2f}с. tool_calls: "
        f"{bool(getattr(response, 'tool_calls', None))}"
    )
    reasoning = (getattr(response, "additional_kwargs", {}) or {}).get("reasoning_content")
    if reasoning:
        logging.info(f"[Window Agent] Рассуждение: {_short(reasoning)}")
    if getattr(response, "content", ""):
        logging.info(f"[Window Agent] Ответ: {_short(response.content)}")
    for tc in getattr(response, "tool_calls", None) or []:
        logging.info(f"[Window Agent] → план: {tc['name']}({tc.get('args', {})})")

    return {"messages": state["messages"] + [response]}


async def tool_node(state: AgentState) -> dict:
    logging.info("--- [Window Agent] Вход в tool_node ---")
    last = state["messages"][-1]
    new_capture = any(tc["name"] == "capture_window" for tc in last.tool_calls)

    history = list(state["messages"])
    if new_capture:
        # keep only the freshest screenshot in context — old images just cost tokens
        for i, m in enumerate(history):
            if _is_image_msg(m):
                history[i] = HumanMessage(content="[прошлый скриншот скрыт для экономии контекста]")

    tool_results = []   # ToolMessages — must directly follow the AIMessage
    image_msgs = []      # the screenshot(s) — appended after all ToolMessages
    for tc in last.tool_calls:
        tool = tools_by_name.get(tc["name"])
        t0 = time.time()
        logging.info(f"[Window Agent] Выполнение: {tc['name']}({tc.get('args', {})})")
        if tool is None:
            err_msg = f"Ошибка: неизвестный инструмент '{tc['name']}'."
            tool_results.append(ToolMessage(content=err_msg, tool_call_id=tc["id"]))
            record_window_step(tc["name"], tc.get("args", {}), err_msg, ok=False)
            continue
        try:
            obs = await tool.ainvoke(tc["args"])
        except Exception as e:
            logging.error(f"[Window Agent] Ошибка инструмента {tc['name']}: {e}")
            err_msg = f"Ошибка вызова инструмента: {e}"
            tool_results.append(ToolMessage(content=err_msg, tool_call_id=tc["id"]))
            record_window_step(tc["name"], tc.get("args", {}), err_msg, ok=False)
            continue
        dt = time.time() - t0

        if tc["name"] == "capture_window" and isinstance(obs, dict) and "screenshot_data" in obs:
            w, h = obs.get("width"), obs.get("height")
            tool_results.append(ToolMessage(
                content=f"Screenshot captured ({w}x{h} px). Read click coordinates directly from it.",
                tool_call_id=tc["id"],
            ))
            image_msgs.append(HumanMessage(content=[
                {"type": "text", "text": f"Window screenshot ({w}x{h} px):"},
                {"type": "image_url", "image_url": {"url": f"data:{obs['mime_type']};base64,{obs['screenshot_data']}"}},
            ]))
            record_window_step(tc["name"], tc.get("args", {}), f"Screenshot {w}x{h}", ok=True)
            logging.info(f"[Window Agent] capture_window за {dt:.2f}с → {w}x{h}")
        else:
            is_err = isinstance(obs, dict) and "error" in obs
            if is_err:
                obs = f"Ошибка: {obs['error']}"
            obs_str = str(obs)
            ok = not (is_err or obs_str.startswith("Ошибка"))
            record_window_step(tc["name"], tc.get("args", {}), obs_str, ok=ok)
            logging.info(f"[Window Agent] {tc['name']} за {dt:.2f}с → {_short(obs)}")
            tool_results.append(ToolMessage(content=obs_str, tool_call_id=tc["id"]))

    return {"messages": history + tool_results + image_msgs}


def should_continue(state: AgentState) -> str:
    last = state["messages"][-1]
    if getattr(last, "tool_calls", None):
        logging.info("[Window Agent] Цикл продолжается.")
        return "continue"
    logging.info("[Window Agent] Цикл завершён.")
    return "end"


workflow = StateGraph(AgentState)
workflow.add_node("agent", agent_node)
workflow.add_node("action", tool_node)
workflow.set_entry_point("agent")
workflow.add_conditional_edges("agent", should_continue, {"continue": "action", "end": END})
workflow.add_edge("action", "agent")
graph = workflow.compile()

config = {"recursion_limit": max(60, MAX_LLM_TURNS * 2 + 10)}


async def request_to_window_agent(req: str, first_shot: dict, hwnd: int | None = None) -> str:
    """Runs the agent loop. `first_shot` is the capture_window result for the window,
    attached to the request so the model starts from what is on screen (saves a round)."""
    logging.info(f"[Window Agent] Запрос к агенту (hwnd={hwnd}): {req}")
    try:
        # Отдельным сообщением: tool_node подменяет старые скриншоты заглушкой целиком,
        # текст задачи при этом должен остаться.
        shot_msg = HumanMessage(content=[
            {"type": "text", "text": f"Current window screenshot ({first_shot['width']}x{first_shot['height']} px) — this is your initial capture_window:"},
            {"type": "image_url", "image_url": {"url": f"data:{first_shot['mime_type']};base64,{first_shot['screenshot_data']}"}},
        ])
        past = list(_WINDOW_HISTORIES.get(hwnd, [])) if hwnd else []
        if past:
            logging.info(f"[Window Agent] Подгружена история окна hwnd={hwnd}: {len(past)} сообщ.")
        input_data = {"messages": [SystemMessage(prompt)] + past + [HumanMessage(content=req), shot_msg]}
        response = await graph.ainvoke(input=input_data, config=config)
        final_answer = response["messages"][-1].content
        _record_window_turn(hwnd, req, final_answer)
        logging.info(f"[Window Agent] Финальный ответ: {final_answer}")
        return final_answer
    except Exception as e:
        logging.error(f"[Window Agent] Ошибка работы агента: {e}", exc_info=True)
        return f"Ошибка работы агента окна: {e}"


@tool
async def interact_with_window(win_name: str = "", task: str = "") -> str:
    """
Delegates a task to the Window Agent, which operates a window by looking at screenshots
of it (keyboard, clicks, hover, drag-and-drop, scroll). Works for any GUI app: Calculator, Notepad, Settings, browsers,
Electron apps (Spotify, Discord, VS Code), games.
Arguments:
- win_name: The exact window title from your window tools (e.g. "Spotify Premium").
- task: What to achieve, described as a GOAL (e.g. "Play the playlist named 'Python'").
Returns "SUCCESS: ...", "PARTIAL: ..." (actions were already done — do NOT call again),
"FAILURE: ..." or an error message.
"""
    if not win_name or not task:
        return "Ошибка: обязательны оба аргумента: win_name (название окна) и task (описание задачи)."

    logging.info(f"[Tool: interact_with_window] Окно '{win_name}', задача: '{task}'")
    try:
        # Первый скриншот делаем сами, до первого вызова LLM: экономит целый раунд,
        # а если окна нет — отвечаем сразу, без LLM.
        try:
            first_shot = await capture_window.ainvoke({"name": win_name, "settle": False})
        except Exception as e:
            logging.info(f"[Tool: interact_with_window] Начальный скриншот не удался: {e}")
            return f"FAILURE: не удалось сделать скриншот окна '{win_name}': {e}"

        hwnd = None
        req_payload: dict[str, str] = {"window_name": win_name, "task": task}
        try:
            hwnd = _find_hwnd(win_name)
            proc = _process_name(hwnd) if hwnd else ""
            if proc:
                hints_scenarios = get_scenario_store().get_by_process(proc, limit=3)
                hints_text = format_hints_for_window_agent(hints_scenarios)
                if hints_text:
                    req_payload["app_hints"] = hints_text
                    logging.info(f"[Window Agent] Подгружены подсказки для {proc} ({len(hints_scenarios)} шт.)")
        except Exception as hint_err:
            logging.debug(f"[Window Agent] Не удалось загрузить app_hints для '{win_name}': {hint_err}")

        req = json.dumps(req_payload, ensure_ascii=False)
        win_token = start_window_trace()
        start_pos: dict[str, int] = {}
        if hwnd:
            try:
                l, t, r, b = win32gui.GetWindowRect(hwnd)
                if r > l and b > t:
                    start_pos = {"x": (l + r) // 2, "y": (t + b) // 2}
            except Exception:
                pass
        emit_agent_event({
            "type": "active_agent",
            "agent": format_window_agent_name(win_name),
            "role": "window",
            **start_pos,
        })
        try:
            result = await request_to_window_agent(req, first_shot, hwnd=hwnd)
        finally:
            finish_window_trace(win_token)
            emit_agent_event({"type": "active_agent", "agent": "Atlas", "role": "orchestrator"})
        if result.lstrip().upper().startswith("PARTIAL"):
            result += (" [NOTE: the actions were already performed — do NOT call "
                       "interact_with_window again for this task; report the outcome.]")
        return result
    except Exception as e:
        logging.error(f"[Tool: interact_with_window] Ошибка: {e}", exc_info=True)
        return f"Ошибка при запросе к агенту окна: {e}"
