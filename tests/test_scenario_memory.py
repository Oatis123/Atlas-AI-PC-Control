"""Unit tests for Atlas SQLite+FTS5 scenario memory, tracing, and extractor."""

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from langchain_core.messages import AIMessage

from agent.memory.scenario_extractor import (
    _sanitize_window_hints,
    extract_and_save,
    should_extract,
)
from agent.memory.scenario_store import (
    ScenarioStore,
    extract_open_processes,
    format_hints_for_window_agent,
    format_scenarios_for_orchestrator,
)
from agent.memory.trace import (
    consume_last_window_steps,
    finish_window_trace,
    get_current_trace,
    mark_stuck_loop,
    record_orchestrator_step,
    record_window_step,
    reset_trace,
    set_final_answer,
    start_trace,
    start_window_trace,
)


class ScenarioStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test_scenarios.db"
        self.store = ScenarioStore(db_path=self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_crud_and_fts_sync(self) -> None:
        sc_id = self.store.create_scenario(
            title="Calculate expression in Windows Calculator",
            tags=["calculator", "калькулятор", "calculate", "посчитай", "math"],
            orchestrator_steps="1. start_application('Windows Calculator')\n2. interact_with_window('Калькулятор', 'Compute <expression>')",
            process_name="CalculatorApp.exe",
            window_hints="Use simulate_keyboard('<expression>=') directly after clearing with 'esc'.",
            avoid_notes="Do not pass 'Калькулятор' to start_application.",
        )
        loaded = self.store.get_scenario(sc_id)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["process_name"], "calculatorapp.exe")
        self.assertEqual(loaded["use_count"], 1)

        updated = self.store.update_scenario(
            sc_id,
            tags=["calculator", "калькулятор", "calculate", "посчитай", "вычисли"],
            avoid_notes="Use 'Windows Calculator', not 'Калькулятор'.",
        )
        self.assertTrue(updated)
        loaded2 = self.store.get_scenario(sc_id)
        self.assertEqual(loaded2["use_count"], 2)
        self.assertIn("вычисли", loaded2["tags"])

        self.assertTrue(self.store.delete_scenario(sc_id))
        self.assertIsNone(self.store.get_scenario(sc_id))

    def test_search_bilingual_inflection_and_process_boost(self) -> None:
        calc_id = self.store.create_scenario(
            title="Calculate expression in Windows Calculator",
            tags=["calculator", "калькулятор", "calculate", "посчитай", "вычисли"],
            orchestrator_steps="1. start_application('Windows Calculator')",
            process_name="calculatorapp.exe",
            window_hints="Press 'esc' then simulate_keyboard('<expression>=')",
        )
        spotify_id = self.store.create_scenario(
            title="Play track or playlist in Spotify",
            tags=["spotify", "спотифай", "music", "музыка", "включи", "play"],
            orchestrator_steps="1. start_application('Spotify')",
            process_name="spotify.exe",
            window_hints="Use 'ctrl+k' to jump to quick search.",
        )

        # English query
        en_hits = self.store.search("Please open calculator and calculate 2+2", limit=3)
        self.assertTrue(en_hits)
        self.assertEqual(en_hits[0]["id"], calc_id)

        # Russian inflected form ("калькуляторе" vs tag "калькулятор")
        ru_hits = self.store.search("посчитай в калькуляторе сколько будет 5*5", limit=3)
        self.assertTrue(ru_hits)
        self.assertEqual(ru_hits[0]["id"], calc_id)

        # Unrelated open process must NOT drag in Spotify for a calculator query
        hits_with_spotify_open = self.store.search(
            "посчитай в калькуляторе",
            open_processes=["spotify.exe"],
            limit=3,
        )
        self.assertEqual([h["id"] for h in hits_with_spotify_open], [calc_id])

        # Matching open process gives Spotify top spot
        sp_hits = self.store.search(
            "включи музыку",
            open_processes=["spotify.exe"],
            limit=3,
        )
        self.assertTrue(sp_hits)
        self.assertEqual(sp_hits[0]["id"], spotify_id)

    def test_get_by_process_and_formatters(self) -> None:
        self.store.create_scenario(
            title="Quick search in Spotify",
            tags=["spotify", "search"],
            orchestrator_steps="1. interact_with_window",
            process_name="Spotify.exe",
            window_hints="Press 'ctrl+k' to search.",
        )
        self.store.create_scenario(
            title="Launch only",
            tags=["spotify"],
            orchestrator_steps="1. start_application('Spotify')",
            process_name="Spotify.exe",
            window_hints=None,
        )
        hints = self.store.get_by_process("spotify.exe")
        self.assertEqual(len(hints), 1)
        self.assertIn("ctrl+k", format_hints_for_window_agent(hints))
        self.assertIn("Quick search in Spotify", format_scenarios_for_orchestrator(hints))

    def test_extract_open_processes(self) -> None:
        raw = "Калькулятор  [CalculatorApp.exe]\nArtist - Track  [Spotify.exe]\nOther  [spotify.exe]"
        self.assertEqual(extract_open_processes(raw), ["calculatorapp.exe", "spotify.exe"])


class TraceIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_nested_window_steps_and_concurrency_isolation(self) -> None:
        async def run_one(label: str, delay: float) -> dict:
            tok = start_trace(f"request {label}", "Калькулятор  [CalculatorApp.exe]")
            try:
                wtok = start_window_trace()
                try:
                    await asyncio.sleep(delay)
                    record_window_step("simulate_keyboard", {"keys": label}, f"typed {label}", ok=True)
                    record_window_step("capture_window", {"name": "Calc"}, "Screenshot 500x600", ok=True)
                finally:
                    finish_window_trace(wtok)

                win_steps = consume_last_window_steps()
                record_orchestrator_step(
                    "interact_with_window",
                    {"win_name": "Калькулятор", "task": label},
                    f"SUCCESS: {label}",
                    ok=True,
                    window_steps=win_steps,
                )
                set_final_answer(f"Done {label}")
                return get_current_trace()
            finally:
                reset_trace(tok)

        t1, t2 = await asyncio.gather(run_one("A", 0.02), run_one("B", 0.01))
        self.assertEqual(t1["user_request"], "request A")
        self.assertEqual(t2["user_request"], "request B")
        self.assertEqual(t1["orchestrator_steps"][0]["window_steps"][0]["args"]["keys"], "A")
        self.assertEqual(t2["orchestrator_steps"][0]["window_steps"][0]["args"]["keys"], "B")
        self.assertIsNone(get_current_trace())

    async def test_desktop_agent_tool_node_records_trace_steps(self) -> None:
        from unittest.mock import patch
        import agent.desktop_agent as desk_mod

        fake_tool = AsyncMock()
        fake_tool.ainvoke.return_value = "Pressed win+right"
        fake_shot = AsyncMock()
        fake_shot.ainvoke.return_value = {
            "width": 1920,
            "height": 803,
            "mime_type": "image/jpeg",
            "screenshot_data": "AAAA",
        }
        fake_state = {
            "messages": [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "c1", "name": "press_keys", "args": {"keys": "win+right"}},
                        {"id": "c2", "name": "capture_screen", "args": {"settle": True}},
                        {"id": "c3", "name": "no_such_tool", "args": {}},
                    ],
                )
            ]
        }

        tok = start_trace("drag file", "")
        try:
            wtok = start_window_trace()
            try:
                with patch.dict(
                    desk_mod.tools_by_name,
                    {"press_keys": fake_tool, "capture_screen": fake_shot},
                    clear=False,
                ):
                    await desk_mod.tool_node(fake_state)
            finally:
                captured = finish_window_trace(wtok)
            consumed = consume_last_window_steps()
        finally:
            reset_trace(tok)

        self.assertEqual(len(captured), 3)
        self.assertEqual(captured, consumed)
        self.assertEqual(captured[0]["tool"], "press_keys")
        self.assertTrue(captured[0]["ok"])
        self.assertEqual(captured[1]["tool"], "capture_screen")
        self.assertEqual(captured[1]["result"], "Screenshot 1920x803")
        self.assertTrue(captured[1]["ok"])
        self.assertEqual(captured[2]["tool"], "no_such_tool")
        self.assertFalse(captured[2]["ok"])


class ExtractorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ScenarioStore(db_path=Path(self._tmp.name) / "extractor.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_should_extract_prefilter(self) -> None:
        self.assertFalse(should_extract(None))
        self.assertFalse(should_extract({"orchestrator_steps": []}))
        self.assertFalse(should_extract({"stuck_loop": True, "orchestrator_steps": [{"tool": "x", "ok": True}]}))
        self.assertFalse(should_extract({"orchestrator_steps": [{"tool": "search_web", "ok": True, "result": "ok"}]}))
        self.assertFalse(
            should_extract(
                {
                    "orchestrator_steps": [
                        {"tool": "interact_with_window", "ok": False, "result": "FAILURE: blocked"},
                    ]
                }
            )
        )
        self.assertFalse(
            should_extract(
                {
                    "orchestrator_steps": [
                        {"tool": "start_application", "ok": True, "result": "ok"},
                        {"tool": "interact_with_window", "ok": False, "result": "PARTIAL: not confirmed"},
                    ]
                }
            )
        )
        self.assertTrue(
            should_extract(
                {
                    "orchestrator_steps": [
                        {"tool": "start_application", "ok": True, "result": "ok"},
                        {"tool": "interact_with_window", "ok": True, "result": "SUCCESS: 2"},
                    ],
                    "final_answer": "The answer is 2.",
                }
            )
        )
        for bad_res in ("FAILURE: blocked", "PARTIAL: uncertain", "NEED_INFO: account", "Ошибка работы агента экрана: boom"):
            self.assertFalse(
                should_extract(
                    {
                        "orchestrator_steps": [
                            {"tool": "execute_bash_command", "ok": True, "result": "ok"},
                            {"tool": "interact_with_desktop", "ok": False, "result": bad_res},
                        ],
                        "final_answer": "Done.",
                    }
                ),
                msg=f"Expected False for interact_with_desktop result={bad_res!r}",
            )
        self.assertTrue(
            should_extract(
                {
                    "orchestrator_steps": [
                        {"tool": "execute_bash_command", "ok": True, "result": "ok"},
                        {"tool": "interact_with_desktop", "ok": True, "result": "SUCCESS: file dragged"},
                    ],
                    "final_answer": "Uploaded.",
                }
            )
        )

    def test_sanitize_window_hints_strips_coordinates(self) -> None:
        cleaned = _sanitize_window_hints("Click (314, 259) then press enter.")
        self.assertNotIn("314", cleaned)
        self.assertIn("<ui_element>", cleaned)

    async def test_extract_and_save_create_update_skip(self) -> None:
        trace = {
            "user_request": "Open calculator and compute 1+1",
            "open_windows_text": "Калькулятор  [CalculatorApp.exe]",
            "orchestrator_steps": [
                {"tool": "start_application", "args": {"app_name": "Калькулятор"}, "result": "Ошибка", "ok": False},
                {"tool": "find_application_name", "args": {"approximate_name": "calculator"}, "result": "Windows Calculator", "ok": True},
                {"tool": "start_application", "args": {"app_name": "Windows Calculator"}, "result": "Окно Калькулятор", "ok": True},
                {
                    "tool": "interact_with_window",
                    "args": {"win_name": "Калькулятор", "task": "compute 1+1"},
                    "result": "SUCCESS: 2",
                    "ok": True,
                    "window_steps": [{"tool": "simulate_keyboard", "args": {"keys": "1+1="}, "result": "ok", "ok": True}],
                },
            ],
            "final_answer": "1 plus 1 equals 2.",
            "stuck_loop": False,
        }

        mock_llm = AsyncMock()
        mock_llm.ainvoke.return_value = AIMessage(
            content="```json\n"
            + json.dumps(
                {
                    "action": "CREATE",
                    "target_id": None,
                    "matched_id": None,
                    "title": "Calculate expression in Windows Calculator",
                    "tags": ["calculator", "калькулятор", "calculate", "посчитай"],
                    "process_name": "CalculatorApp.exe",
                    "orchestrator_steps": "1. start_application('Windows Calculator')\n2. interact_with_window('Калькулятор', 'Compute <expression>')",
                    "window_hints": "Clear with 'esc' then simulate_keyboard('<expression>=')",
                    "avoid_notes": "Do not call start_application('Калькулятор'); use 'Windows Calculator'.",
                    "reason": "Reusable calculator workflow.",
                },
                ensure_ascii=False,
            )
            + "\n```"
        )
        res1 = await extract_and_save(trace, store=self.store, llm=mock_llm)
        self.assertEqual(res1["action"], "CREATE")
        created_id = res1["created_id"]
        self.assertEqual(len(self.store.list_all()), 1)

        # UPDATE existing scenario
        mock_llm.ainvoke.return_value = AIMessage(
            content=json.dumps(
                {
                    "action": "UPDATE",
                    "target_id": created_id,
                    "matched_id": None,
                    "title": "Calculate expression in Windows Calculator",
                    "tags": ["calculator", "калькулятор", "calculate", "посчитай", "math"],
                    "process_name": "CalculatorApp.exe",
                    "orchestrator_steps": "1. start_application('Windows Calculator')\n2. interact_with_window('Калькулятор', 'Compute <expression>')",
                    "window_hints": "Press 'esc' then simulate_keyboard('<expression>=')",
                    "avoid_notes": "Do not pass 'Калькулятор' to start_application.",
                    "reason": "Added math tag.",
                },
                ensure_ascii=False,
            )
        )
        res2 = await extract_and_save(trace, store=self.store, llm=mock_llm)
        self.assertEqual(res2["action"], "UPDATE")
        self.assertEqual(self.store.get_scenario(created_id)["use_count"], 2)

        # SKIP with matched_id increments use_count
        mock_llm.ainvoke.return_value = AIMessage(
            content=json.dumps(
                {
                    "action": "SKIP",
                    "target_id": None,
                    "matched_id": created_id,
                    "title": "",
                    "tags": [],
                    "process_name": None,
                    "orchestrator_steps": "",
                    "window_hints": None,
                    "avoid_notes": None,
                    "reason": "Already covered.",
                }
            )
        )
        res3 = await extract_and_save(trace, store=self.store, llm=mock_llm)
        self.assertEqual(res3["action"], "SKIP")
        self.assertEqual(self.store.get_scenario(created_id)["use_count"], 3)


class IntegrationSmokeTests(unittest.TestCase):
    def test_imports_and_stuck_loop_flag(self) -> None:
        import agent.agent as agent_mod
        import agent.window_agent as win_mod

        self.assertTrue(hasattr(agent_mod, "request_to_agent_async"))
        self.assertTrue(hasattr(win_mod, "interact_with_window"))

        tok = start_trace("test stuck", "")
        try:
            mark_stuck_loop()
            self.assertTrue(get_current_trace()["stuck_loop"])
        finally:
            reset_trace(tok)


if __name__ == "__main__":
    unittest.main()
