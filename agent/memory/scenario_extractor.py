"""Background scenario extractor powered by DeepSeek V4.1 Flash."""

import asyncio
import json
import logging
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from agent.memory.scenario_store import (
    ScenarioStore,
    extract_open_processes,
    get_scenario_store,
)
from agent.models.openrouter_models import deepseek_v41_flash
from agent.prompts.scenario_extractor_prompt import scenario_extractor_prompt


_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()

_TRIVIAL_SINGLE_TOOLS = {"search_web", "get_open_windows", "waiting"}
_FAIL_PREFIXES = ("FAILURE", "PARTIAL", "NEED_INFO", "Ошибка", "Error", "Failed.")
_COORD_PAIR_RE = re.compile(r"\(\s*\d{2,4}\s*,\s*\d{2,4}\s*\)")
_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def should_extract(trace: dict[str, Any] | None) -> bool:
    """Fast deterministic gate before invoking the extractor LLM."""
    if not trace:
        return False
    if trace.get("stuck_loop"):
        return False

    steps = trace.get("orchestrator_steps") or []
    if not steps:
        return False

    final_answer = str(trace.get("final_answer") or "").strip()
    if final_answer.startswith(("Failed.", "Error executing", "Error:")):
        return False

    # Require at least one succeeded step and no failed/partial Window or Desktop Agent delegation
    any_ok = False
    for step in steps:
        if step.get("ok"):
            any_ok = True
        if step.get("tool") in ("interact_with_window", "interact_with_desktop"):
            res = str(step.get("result") or "").lstrip()
            if res.upper().startswith(("FAILURE", "PARTIAL", "NEED_INFO")) or res.startswith("Ошибка"):
                return False

    if not any_ok:
        return False

    if len(steps) == 1 and steps[0].get("tool") in _TRIVIAL_SINGLE_TOOLS:
        return False

    return True


def _parse_extractor_json(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    cleaned = _JSON_FENCE_RE.sub("", raw.strip()).strip()
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(cleaned[start : end + 1])
                return parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                return None
    return None


def _sanitize_window_hints(hints: Any) -> str | None:
    if not hints or not isinstance(hints, str):
        return None
    text = hints.strip()
    if not text:
        return None
    if _COORD_PAIR_RE.search(text):
        logging.warning("[ScenarioExtractor] Pixel-like coordinate pair detected in window_hints; stripping pairs.")
        text = _COORD_PAIR_RE.sub("(<ui_element>)", text)
    return text


async def extract_and_save(
    trace: dict[str, Any],
    store: ScenarioStore | None = None,
    llm: Any = None,
) -> dict[str, Any] | None:
    """Distill a completed trace into SQLite scenario memory (CREATE / UPDATE / SKIP)."""
    if not should_extract(trace):
        return None

    store = store or get_scenario_store()
    llm = llm or deepseek_v41_flash

    open_procs = extract_open_processes(trace.get("open_windows_text", ""))
    existing = store.search(trace.get("user_request", ""), open_processes=open_procs, limit=5)

    compact_existing = [
        {
            "id": sc["id"],
            "title": sc["title"],
            "tags": sc["tags"],
            "process_name": sc["process_name"],
            "orchestrator_steps": sc["orchestrator_steps"],
            "window_hints": sc["window_hints"],
            "avoid_notes": sc["avoid_notes"],
            "use_count": sc["use_count"],
        }
        for sc in existing
    ]

    payload = {
        "trace": {
            "user_request": trace.get("user_request", ""),
            "open_processes": open_procs,
            "orchestrator_steps": trace.get("orchestrator_steps", []),
            "final_answer": trace.get("final_answer", ""),
        },
        "existing_scenarios": compact_existing,
    }

    messages = [
        SystemMessage(content=scenario_extractor_prompt),
        HumanMessage(content=json.dumps(payload, ensure_ascii=False)),
    ]

    response = await llm.ainvoke(messages)
    raw_content = getattr(response, "content", "")
    if isinstance(raw_content, list):
        raw_content = "".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in raw_content
        )

    decision = _parse_extractor_json(str(raw_content))
    if not decision:
        logging.warning(f"[ScenarioExtractor] Failed to parse JSON from extractor output: {str(raw_content)[:200]}")
        return None

    action = str(decision.get("action") or "SKIP").upper()
    reason = str(decision.get("reason") or "").strip()

    if action == "SKIP":
        matched_id = decision.get("matched_id")
        if isinstance(matched_id, int) and store.get_scenario(matched_id):
            store.touch_scenario(matched_id)
            logging.info(f"[ScenarioExtractor] SKIP (touched scenario #{matched_id}): {reason}")
        else:
            logging.info(f"[ScenarioExtractor] SKIP: {reason}")
        return decision

    title = str(decision.get("title") or "").strip()
    steps = str(decision.get("orchestrator_steps") or "").strip()
    tags = decision.get("tags") or []
    proc = decision.get("process_name")
    hints = _sanitize_window_hints(decision.get("window_hints"))
    avoid = decision.get("avoid_notes")
    avoid_str = avoid.strip() if isinstance(avoid, str) and avoid.strip() else None

    if not title or not steps:
        logging.warning("[ScenarioExtractor] Missing title or orchestrator_steps in extractor decision; skipping.")
        return None

    if action == "UPDATE":
        target_id = decision.get("target_id")
        if isinstance(target_id, int) and store.update_scenario(
            scenario_id=target_id,
            title=title,
            tags=tags,
            orchestrator_steps=steps,
            process_name=proc,
            window_hints=hints,
            avoid_notes=avoid_str,
        ):
            logging.info(f"[ScenarioExtractor] UPDATE #{target_id} '{title}': {reason}")
            return decision
        # Fallback to CREATE if target_id does not exist
        action = "CREATE"

    if action == "CREATE":
        new_id = store.create_scenario(
            title=title,
            tags=tags,
            orchestrator_steps=steps,
            process_name=proc,
            window_hints=hints,
            avoid_notes=avoid_str,
        )
        logging.info(f"[ScenarioExtractor] CREATE #{new_id} '{title}' (proc={proc}): {reason}")
        return {**decision, "created_id": new_id}

    return decision


async def _extract_and_save_safe(trace: dict[str, Any], store: ScenarioStore | None = None) -> None:
    try:
        await extract_and_save(trace, store=store)
    except Exception as e:
        logging.warning(f"[ScenarioExtractor] Background extraction failed: {e}", exc_info=True)


def schedule_scenario_extraction(
    trace: dict[str, Any] | None,
    store: ScenarioStore | None = None,
) -> asyncio.Task[Any] | None:
    """Fire-and-forget background extraction task without blocking Atlas's reply."""
    if not should_extract(trace):
        return None
    try:
        task = asyncio.create_task(_extract_and_save_safe(trace, store=store))
    except RuntimeError:
        # No running event loop (e.g. direct sync call without loop)
        return None
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task
