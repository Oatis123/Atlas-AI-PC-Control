import time
from langchain_core.messages import HumanMessage, SystemMessage, BaseMessage, ToolMessage, AIMessage
from langgraph.graph import StateGraph, END
from agent.prompts.main_system_prompt import prompt
from agent.models.openrouter_models import *
from typing import TypedDict, Annotated
import operator
import logging
from typing import List
from agent.tools.pc_control_tools import *
from agent.tools.web_tools import search_web
from agent.tools.useful_tools import waiting
from agent.tools.screen_tools import get_screenshot_tool
from agent.window_agent import interact_with_window
from agent.desktop_agent import interact_with_desktop
from agent.memory.scenario_store import (
    extract_open_processes,
    format_scenarios_for_orchestrator,
    get_scenario_store,
)
from agent.memory.scenario_extractor import schedule_scenario_extraction
from agent.memory.trace import (
    consume_last_window_steps,
    get_current_trace,
    mark_stuck_loop,
    record_orchestrator_step,
    reset_trace,
    set_final_answer,
    set_matched_scenario_ids,
    start_trace,
)
from utils.agent_events import emit_agent_event
import langchain
import asyncio
import json
import os
import httpx

tools = [
         find_application_name,
         start_application,
         get_open_windows,
         maximize_window,
         minimize_window,
         restore_window,
         close_window,
         execute_bash_command,
         waiting,
        #  get_screenshot_tool,
         search_web,
         interact_with_window,
         interact_with_desktop]

tools_by_name = {tool.name: tool for tool in tools}
model_with_tools = glm_53_flash.bind_tools(tools)


# Logging is configured once by utils.logging_setup.setup_logging() at process
# start (see main.py / server.py). Fall back to a basic console config only when
# this module is imported standalone.
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )


class AgentState(TypedDict):
    messages: list[BaseMessage]
    ids_to_hide: Annotated[list[str], operator.add]
    screenshot_ids_to_hide: Annotated[list[str], operator.add]
    last_search_web_id: str | None


def _short(text, limit: int = 800) -> str:
    """One-line, length-capped preview of a value for log output."""
    s = str(text).replace("\n", " ⏎ ")
    return s if len(s) <= limit else f"{s[:limit]}… (+{len(s) - limit} символов)"


def _fmt_msg(m) -> str:
    """Compact one-line render of a single message (no system prompt, no reasoning dump)."""
    kind = type(m).__name__
    tool_calls = getattr(m, "tool_calls", None) or []
    if tool_calls:
        calls = "; ".join(f"{tc['name']}({tc.get('args', {})})" for tc in tool_calls)
        return f"{kind} → {calls}"
    if isinstance(m, ToolMessage):
        tag = getattr(m, "name", "") or getattr(m, "tool_call_id", "")
        return f"ToolMessage[{tag}]: {_short(m.content)}"
    return f"{kind}: {_short(getattr(m, 'content', ''))}"


def _summarize_chunk(chunk) -> str:
    """Log only the last message produced by each node this step, not the whole history."""
    parts = []
    for node, payload in chunk.items():
        msgs = payload.get("messages") if isinstance(payload, dict) else None
        parts.append(f"[{node}] {_fmt_msg(msgs[-1])}" if msgs else f"[{node}]")
    return " | ".join(parts)


def _detect_stuck_loop(messages, threshold=3):
    """Возвращает сигнатуру повторяющегося вызова, если последние `threshold`
    вызовов инструментов идентичны и каждый вернул ошибку, иначе None."""
    sigs = []
    i = len(messages) - 1
    while i >= 0 and len(sigs) < threshold:
        msg = messages[i]
        if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
            errored = False
            for j in range(i + 1, len(messages)):
                nxt = messages[j]
                if isinstance(nxt, AIMessage):
                    break
                if isinstance(nxt, ToolMessage) and (
                    "шибка" in str(nxt.content) or "rror" in str(nxt.content)
                ):
                    errored = True
            sig = json.dumps(
                [(tc["name"], tc.get("args", {})) for tc in msg.tool_calls],
                sort_keys=True, ensure_ascii=False,
            )
            sigs.append((sig, errored))
        i -= 1

    if len(sigs) < threshold:
        return None
    first = sigs[0][0]
    if all(sig == first and errored for sig, errored in sigs):
        return first
    return None


_provider_log_tasks: set[asyncio.Task] = set()


async def _fetch_and_log_openrouter_provider(gen_id: str) -> None:
    """Best-effort background lookup of the actual upstream OpenRouter provider."""
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key or not gen_id:
        return
    url = f"https://openrouter.ai/api/v1/generation?id={gen_id}"
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            for delay in (3.0, 6.0, 12.0):
                await asyncio.sleep(delay)
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    data = (resp.json() or {}).get("data") or {}
                    provider = data.get("provider_name")
                    if provider:
                        logging.info(
                            f"🛰️ [LLM PROVIDER] id={gen_id} | provider={provider} | "
                            f"model={data.get('model')} | latency={data.get('latency')}ms"
                        )
                        return
                elif resp.status_code != 404:
                    logging.debug(f"[LLM PROVIDER] lookup HTTP {resp.status_code} for {gen_id}")
                    return
    except Exception as e:
        logging.debug(f"[LLM PROVIDER] lookup failed for {gen_id}: {e}")


def _log_llm_response_meta(response: BaseMessage, elapsed: float) -> None:
    meta = getattr(response, "response_metadata", None) or {}
    usage = getattr(response, "usage_metadata", None) or {}
    out_details = usage.get("output_token_details") or {}
    gen_id = meta.get("id")
    model_name = meta.get("model_name")
    finish_reason = meta.get("finish_reason")
    cost = meta.get("cost")
    reasoning_tok = out_details.get("reasoning")
    cost_str = f"${cost:.6f}" if isinstance(cost, (int, float)) else str(cost)
    logging.info(
        f"⏱️ [LLM TIME] Ответ модели получен за {elapsed:.4f} сек. "
        f"Содержит tool_calls: {bool(getattr(response, 'tool_calls', None))} | "
        f"model={model_name} | id={gen_id} | finish={finish_reason} | "
        f"r_tok={reasoning_tok} | cost={cost_str}"
    )
    if gen_id and meta.get("model_provider") == "openrouter":
        try:
            task = asyncio.create_task(_fetch_and_log_openrouter_provider(gen_id))
            _provider_log_tasks.add(task)
            task.add_done_callback(_provider_log_tasks.discard)
        except RuntimeError:
            pass


async def agent_node(state):
    logging.info("--- Вход в agent_node ---")

    stuck_signature = _detect_stuck_loop(state["messages"])
    if stuck_signature:
        mark_stuck_loop()
        logging.warning(
            f"⚠️ [LOOP GUARD] Инструмент повторно вызывается с теми же аргументами и "
            f"возвращает ошибку: {stuck_signature}. Прерываю цикл."
        )
        return {"messages": state["messages"] + [AIMessage(content=(
            "Failed. Could not complete the task: the tool was called repeatedly "
            "with the same invalid arguments and returned an error."
        ))]}

    # 1. Placeholder for empty content (to avoid provider crashes)
    for msg in state["messages"]:
        if getattr(msg, "type", "") == "ai" and not getattr(msg, "content", "") and getattr(msg, "tool_calls", None):
            msg.content = "Calling tools..."

    logging.info(f"Количество сообщений в истории: {len(state['messages'])}")
    model_start_time = time.time()
    
    response = None
    for attempt in range(3):
        try:
            response = await model_with_tools.ainvoke(state["messages"])
            break
        except Exception as e:
            if "429" in str(e) or "TooManyRequests" in str(e) or "rate" in str(e).lower():
                logging.warning(f"⚠️ [Rate Limit 429] OpenRouter лимит запросов. Ожидание 3 сек (попытка {attempt+1}/3)...")
                await asyncio.sleep(3)
            else:
                raise e

    if response is None:
        raise RuntimeError("Ошибка OpenRouter: превышен лимит запросов (429). Попробуйте позже.")

    elapsed = time.time() - model_start_time
    _log_llm_response_meta(response, elapsed)
    
    # 2. КРИТИЧЕСКИ ВАЖНО: склеиваем старую историю с новым ответом!
    return {"messages": state["messages"] + [response]}


async def tool_node(state: AgentState) -> dict:
    logging.info("--- Вход в tool_node ---")
    tools_to_hide = ["get_installed_software", "get_screenshot_tool"]
    last_message = state["messages"][-1]
    
    is_search_web_called_now = any(tc["name"] == "search_web" for tc in last_message.tool_calls)
    previous_search_web_id = state.get("last_search_web_id")
    is_heavy_tool_called = any(tc["name"] in tools_to_hide for tc in last_message.tool_calls)
    should_clean_history = is_heavy_tool_called or (is_search_web_called_now and previous_search_web_id)
    
    previous_ids_to_hide = state.get("ids_to_hide", [])
    screenshot_ids_to_hide = state.get("screenshot_ids_to_hide", [])
    
    cleaned_messages = []
    if should_clean_history:
        logging.info("Выполняется очистка контекста от тяжелых результатов...")
        skip_next = False
        for i, msg in enumerate(state["messages"]):
            if skip_next:
                skip_next = False
                continue
            
            if isinstance(msg, ToolMessage):
                should_hide = msg.tool_call_id in previous_ids_to_hide or \
                             (is_search_web_called_now and msg.tool_call_id == previous_search_web_id)
                if should_hide:
                    is_error = "Ошибка" in msg.content or "ошибка" in msg.content
                    new_content = msg.content if is_error else "Результат выполнения предыдущего инструмента скрыт для экономии контекста."
                    cleaned_messages.append(ToolMessage(content=new_content, tool_call_id=msg.tool_call_id))
                    
                    if msg.tool_call_id in screenshot_ids_to_hide and i + 1 < len(state["messages"]):
                        next_msg = state["messages"][i + 1]
                        if isinstance(next_msg, HumanMessage) and isinstance(next_msg.content, list):
                            if any(isinstance(c, dict) and c.get("type") == "image_url" for c in next_msg.content):
                                skip_next = True
                else:
                    cleaned_messages.append(msg)
            else:
                 cleaned_messages.append(msg)
    else:
        cleaned_messages = state["messages"]

    new_tool_results = []
    current_ids_to_hide = list(previous_ids_to_hide)
    current_screenshot_ids = list(screenshot_ids_to_hide)
    current_search_web_id = None

    logging.info(f"Вызов инструментов: {[tc['name'] for tc in last_message.tool_calls]}")
    for tool_call in last_message.tool_calls:
        tool = tools_by_name[tool_call["name"]]
        tool_start_time = time.time()
        logging.info(f"Выполнение инструмента: {tool_call['name']} с аргументами: {tool_call['args']}")
        
        if tool_call["name"] == "search_web":
            current_search_web_id = tool_call["id"]

        try:
            if tool_call["name"] == "get_screenshot_tool":
                screenshot = await tool.ainvoke(tool_call["args"])
                elapsed = time.time() - tool_start_time
                logging.info(f"⏱️ [TOOL TIME] Инструмент '{tool_call['name']}' выполнен за {elapsed:.4f} сек.")
                mime_type = screenshot["mime_type"]
                screenshot_data = screenshot["screenshot_data"]
                
                human_message_content = [
                    {"type": "text", "text": "Вот запрошенный скриншот для анализа."},
                    {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{screenshot_data}"}}
                ]
                new_tool_results.append(HumanMessage(content=human_message_content))
                
                tool_confirmation = json.dumps({"status": "success", "message": "Image provided in a new message."})
                new_tool_results.append(ToolMessage(content=tool_confirmation, tool_call_id=tool_call["id"]))
                
                current_screenshot_ids.append(tool_call["id"])
                record_orchestrator_step(tool_call["name"], tool_call.get("args", {}), "Screenshot provided", ok=True)
            else:
                observation = await tool.ainvoke(tool_call["args"])
                elapsed = time.time() - tool_start_time
                logging.info(f"⏱️ [TOOL TIME] Инструмент '{tool_call['name']}' выполнен за {elapsed:.4f} сек.")
                logging.info(f"Результат '{tool_call['name']}': {_short(observation)}")
                obs_str = str(observation)
                new_tool_results.append(ToolMessage(content=obs_str, tool_call_id=tool_call["id"]))
                win_steps = consume_last_window_steps() if tool_call["name"] in ("interact_with_window", "interact_with_desktop") else None
                obs_upper = obs_str.lstrip().upper()
                step_ok = not (
                    obs_str.startswith("Ошибка")
                    or obs_upper.startswith(("FAILURE", "PARTIAL", "NEED_INFO"))
                )
                record_orchestrator_step(
                    tool_call["name"],
                    tool_call.get("args", {}),
                    obs_str,
                    ok=step_ok,
                    window_steps=win_steps,
                )
        except Exception as tool_err:
            logging.error(f"Ошибка вызова инструмента {tool_call['name']}: {tool_err}")
            err_msg = f"Ошибка вызова инструмента: {tool_err}"
            new_tool_results.append(ToolMessage(content=err_msg, tool_call_id=tool_call["id"]))
            win_steps = consume_last_window_steps() if tool_call["name"] in ("interact_with_window", "interact_with_desktop") else None
            record_orchestrator_step(
                tool_call["name"],
                tool_call.get("args", {}),
                err_msg,
                ok=False,
                window_steps=win_steps,
            )
        
        if tool_call["name"] in tools_to_hide:
            current_ids_to_hide.append(tool_call["id"])
    
    logging.info("Все инструменты выполнены.")
    return {
        "messages": cleaned_messages + new_tool_results,
        "ids_to_hide": current_ids_to_hide,
        "screenshot_ids_to_hide": current_screenshot_ids,
        "last_search_web_id": current_search_web_id,
    }




def should_continue(state):
    last_message = state["messages"][-1]
    if hasattr(last_message, "tool_calls") and last_message.tool_calls:
        logging.info("Цикл продолжается: агент запросил вызов инструментов.")
        return "continue"
    else:
        logging.info("Цикл завершен: агент вернул финальный ответ.")
        return "end"


workflow = StateGraph(AgentState)

workflow.add_node("agent", agent_node)
workflow.add_node("action", tool_node)

workflow.set_entry_point("agent")

workflow.add_conditional_edges(
    "agent",
    should_continue,
    {
        "continue": "action",
        "end": END,
    },
)

workflow.add_edge("action", "agent")

graph = workflow.compile()

config = {"recursion_limit": 200}

#for chunk in graph.stream(input_data, stream_mode="values", config=config):
#    print(chunk, end="", flush=True)

def _extract_user_query(req: List) -> str:
    """Return the text of the latest user request from a message list."""
    for item in reversed(req):
        if isinstance(item, str):
            return item
        if isinstance(item, HumanMessage):
            content = item.content
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = [
                    part.get("text", "") if isinstance(part, dict) else str(part)
                    for part in content
                    if not (isinstance(part, dict) and part.get("type") == "image_url")
                ]
                return " ".join(p for p in parts if p).strip()
    return ""


def _build_system_message(user_query: str = "") -> tuple[SystemMessage, str, list[int]]:
    """Системный промпт + снимок открытых окон + релевантные сохранённые сценарии."""
    try:
        windows = get_open_windows.invoke({})
    except Exception as e:
        windows = f"(не удалось получить список окон: {e})"

    workflows_block = ""
    matched_ids: list[int] = []
    if user_query.strip():
        try:
            open_procs = extract_open_processes(windows)
            scenarios = get_scenario_store().search(user_query, open_processes=open_procs, limit=3)
            if scenarios:
                matched_ids = [sc["id"] for sc in scenarios]
                formatted = format_scenarios_for_orchestrator(scenarios)
                workflows_block = (
                    "\n# 6. RELEVANT LEARNED WORKFLOWS (hints from past successful runs — adapt to current request)\n"
                    f"{formatted}\n"
                )
                logging.info(
                    f"[ScenarioMemory] Подгружено {len(scenarios)} сценариев: "
                    f"{[sc['title'] for sc in scenarios]}"
                )
        except Exception as e:
            logging.warning(f"[ScenarioMemory] Ошибка поиска сценариев: {e}")

    sys_msg = SystemMessage(
        f"{prompt}\n# 5. OPEN WINDOWS RIGHT NOW (snapshot taken when this request arrived)\n{windows}\n"
        f"{workflows_block}"
    )
    return sys_msg, windows, matched_ids


def _system_message(user_query: str = "") -> SystemMessage:
    sys_msg, _, _ = _build_system_message(user_query)
    return sys_msg


def _extract_final_text(messages: list[BaseMessage] | None) -> str:
    if not messages:
        return ""
    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and msg.content and msg.content != "Calling tools...":
            return msg.content if isinstance(msg.content, str) else str(msg.content)
    return str(getattr(messages[-1], "content", ""))


async def request_to_agent_async(req: List):
    logging.info(f"Получен новый запрос: {req}")

    user_query = _extract_user_query(req)
    sys_msg, windows_text, matched_ids = _build_system_message(user_query)
    trace_token = start_trace(user_query, windows_text)
    if matched_ids:
        set_matched_scenario_ids(matched_ids)
    emit_agent_event({"type": "active_agent", "agent": "Atlas", "role": "orchestrator", "reset": True})

    try:
        input_data = {"messages": [sys_msg] + req}
        logging.info("Данные для графа подготовлены.")
        logging.info("Вызов графа в асинхронном потоковом режиме...")
        
        final_answer = None
        last_chunk = None 

        async for chunk in graph.astream(input_data, config={"recursion_limit": 200}):
            if "__end__" not in chunk:
                logging.info(f"Шаг графа: {_summarize_chunk(chunk)}")
            
            last_chunk = chunk

            if "__end__" in chunk:
                final_answer = chunk["__end__"]

        logging.info("Граф успешно отработал.")

        result_messages = None
        if final_answer:
            result_messages = final_answer.get("messages")
            logging.info(f"Ответ извлечён из финального узла: {_fmt_msg(result_messages[-1]) if result_messages else None}")
        elif last_chunk and "agent" in last_chunk:
            agent_messages = last_chunk["agent"].get("messages", [])
            if agent_messages and isinstance(agent_messages[-1], AIMessage):
                result_messages = [agent_messages[-1]]
                logging.info(f"Прямой текстовый ответ агента: {_fmt_msg(result_messages[-1])}")
        else:
            logging.warning("Граф завершил работу, но не вернул никакого ответа.")

        if result_messages is not None:
            set_final_answer(_extract_final_text(result_messages))
            schedule_scenario_extraction(get_current_trace())
        return result_messages

    except Exception as e:
        logging.error(f"Произошла ошибка при обработке запроса: {req}", exc_info=True)
        raise e
    finally:
        reset_trace(trace_token)
    
def request_to_agent_sync(req: List):
    logging.info(f"Получен новый запрос (sync): {req}")
    import asyncio
    
    req_messages = [HumanMessage(content=c) if isinstance(c, str) else c for c in req]
    user_query = _extract_user_query(req_messages)
    input_data = {"messages": [_system_message(user_query)] + req_messages}
    
    response = asyncio.run(graph.ainvoke(input=input_data, config=config))
    
    logging.info(f"Ответ от агента: {response}")
    
    return response["messages"][-1].content