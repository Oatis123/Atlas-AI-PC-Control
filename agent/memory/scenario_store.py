"""SQLite + FTS5 persistent workflow/scenario memory store for Atlas."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Iterator


_DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "state" / "scenarios.db"

_STOPWORDS = {
    # English
    "the", "and", "for", "please", "can", "you", "me", "to", "in", "on", "of",
    "an", "is", "it", "my", "do", "at", "by", "from", "with", "that", "this",
    "what", "whats", "are", "be", "have", "has", "will", "would", "could",
    # Russian (keep action verbs like открой, включи, запусти, найди, посчитай!)
    "пожалуйста", "мне", "меня", "на", "по", "для", "как", "что", "это",
    "или", "не", "но", "из", "за", "до", "от", "под", "при", "же", "бы",
    "ли", "тут", "там", "где", "мой", "моя", "моё", "мои", "ну", "давай",
}

_TOKEN_RE = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9_]+")
_EXE_RE = re.compile(r"\[([^\]]+\.exe)\]", re.IGNORECASE)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_tags(tags: list[str] | str) -> list[str]:
    if isinstance(tags, str):
        raw_items = [t.strip() for t in re.split(r"[,;\n]+", tags)]
    else:
        raw_items = [str(t).strip() for t in tags]

    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw_items:
        norm = " ".join(item.lower().split())
        if norm and norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    return cleaned


def _normalize_process(process_name: str | None) -> str | None:
    if not process_name:
        return None
    proc = process_name.strip().lower()
    if not proc:
        return None
    return proc


def _tokenize_query(text: str) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in _TOKEN_RE.findall((text or "").lower()):
        if len(raw) < 2 or raw in _STOPWORDS:
            continue
        if raw not in seen:
            seen.add(raw)
            tokens.append(raw)
    return tokens


def extract_open_processes(windows_text: str) -> list[str]:
    """Extract unique lowercase `process.exe` names from get_open_windows() output."""
    if not windows_text:
        return []
    seen: set[str] = set()
    procs: list[str] = []
    for match in _EXE_RE.findall(windows_text):
        proc = match.strip().lower()
        if proc and proc not in seen:
            seen.add(proc)
            procs.append(proc)
    return procs


class ScenarioStore:
    """Thread-safe SQLite + FTS5 store for reusable Atlas workflows."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else _DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._session() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS scenarios (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    tags TEXT NOT NULL,
                    tags_text TEXT NOT NULL,
                    process_name TEXT,
                    orchestrator_steps TEXT NOT NULL,
                    window_hints TEXT,
                    avoid_notes TEXT,
                    use_count INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS scenarios_fts USING fts5(
                    title,
                    tags_text,
                    process_name,
                    content='scenarios',
                    content_rowid='id',
                    tokenize='unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS scenarios_ai AFTER INSERT ON scenarios BEGIN
                    INSERT INTO scenarios_fts(rowid, title, tags_text, process_name)
                    VALUES (new.id, new.title, new.tags_text, COALESCE(new.process_name, ''));
                END;

                CREATE TRIGGER IF NOT EXISTS scenarios_ad AFTER DELETE ON scenarios BEGIN
                    INSERT INTO scenarios_fts(scenarios_fts, rowid, title, tags_text, process_name)
                    VALUES ('delete', old.id, old.title, old.tags_text, COALESCE(old.process_name, ''));
                END;

                CREATE TRIGGER IF NOT EXISTS scenarios_au AFTER UPDATE ON scenarios BEGIN
                    INSERT INTO scenarios_fts(scenarios_fts, rowid, title, tags_text, process_name)
                    VALUES ('delete', old.id, old.title, old.tags_text, COALESCE(old.process_name, ''));
                    INSERT INTO scenarios_fts(rowid, title, tags_text, process_name)
                    VALUES (new.id, new.title, new.tags_text, COALESCE(new.process_name, ''));
                END;
                """
            )

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        try:
            tags = json.loads(row["tags"])
            if not isinstance(tags, list):
                tags = []
        except Exception:
            tags = []
        return {
            "id": int(row["id"]),
            "title": row["title"],
            "tags": tags,
            "process_name": row["process_name"],
            "orchestrator_steps": row["orchestrator_steps"],
            "window_hints": row["window_hints"],
            "avoid_notes": row["avoid_notes"],
            "use_count": int(row["use_count"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def create_scenario(
        self,
        title: str,
        tags: list[str] | str,
        orchestrator_steps: str,
        process_name: str | None = None,
        window_hints: str | None = None,
        avoid_notes: str | None = None,
    ) -> int:
        norm_tags = _normalize_tags(tags)
        tags_json = json.dumps(norm_tags, ensure_ascii=False)
        tags_text = " ".join(norm_tags)
        proc = _normalize_process(process_name)
        now = _utc_now_iso()

        with self._lock, self._session() as conn:
            cur = conn.execute(
                """
                INSERT INTO scenarios (
                    title, tags, tags_text, process_name,
                    orchestrator_steps, window_hints, avoid_notes,
                    use_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    title.strip(),
                    tags_json,
                    tags_text,
                    proc,
                    orchestrator_steps.strip(),
                    window_hints.strip() if window_hints and window_hints.strip() else None,
                    avoid_notes.strip() if avoid_notes and avoid_notes.strip() else None,
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def update_scenario(
        self,
        scenario_id: int,
        title: str | None = None,
        tags: list[str] | str | None = None,
        orchestrator_steps: str | None = None,
        process_name: str | None = None,
        window_hints: str | None = None,
        avoid_notes: str | None = None,
    ) -> bool:
        existing = self.get_scenario(scenario_id)
        if existing is None:
            return False

        new_title = title.strip() if title and title.strip() else existing["title"]
        if tags is not None:
            norm_tags = _normalize_tags(tags)
        else:
            norm_tags = existing["tags"]
        tags_json = json.dumps(norm_tags, ensure_ascii=False)
        tags_text = " ".join(norm_tags)

        new_proc = (
            _normalize_process(process_name)
            if process_name is not None
            else existing["process_name"]
        )
        new_steps = (
            orchestrator_steps.strip()
            if orchestrator_steps and orchestrator_steps.strip()
            else existing["orchestrator_steps"]
        )
        new_hints = (
            window_hints.strip()
            if window_hints is not None and window_hints.strip()
            else (None if window_hints is not None else existing["window_hints"])
        )
        new_avoid = (
            avoid_notes.strip()
            if avoid_notes is not None and avoid_notes.strip()
            else (None if avoid_notes is not None else existing["avoid_notes"])
        )
        now = _utc_now_iso()

        with self._lock, self._session() as conn:
            conn.execute(
                """
                UPDATE scenarios
                SET title = ?, tags = ?, tags_text = ?, process_name = ?,
                    orchestrator_steps = ?, window_hints = ?, avoid_notes = ?,
                    use_count = use_count + 1, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    tags_json,
                    tags_text,
                    new_proc,
                    new_steps,
                    new_hints,
                    new_avoid,
                    now,
                    scenario_id,
                ),
            )
        return True

    def touch_scenario(self, scenario_id: int) -> None:
        now = _utc_now_iso()
        with self._lock, self._session() as conn:
            conn.execute(
                "UPDATE scenarios SET use_count = use_count + 1, updated_at = ? WHERE id = ?",
                (now, scenario_id),
            )

    def delete_scenario(self, scenario_id: int) -> bool:
        with self._lock, self._session() as conn:
            cur = conn.execute("DELETE FROM scenarios WHERE id = ?", (scenario_id,))
            return cur.rowcount > 0

    def get_scenario(self, scenario_id: int) -> dict[str, Any] | None:
        with self._lock, self._session() as conn:
            row = conn.execute("SELECT * FROM scenarios WHERE id = ?", (scenario_id,)).fetchone()
            return self._row_to_dict(row) if row else None

    def list_all(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock, self._session() as conn:
            rows = conn.execute(
                "SELECT * FROM scenarios ORDER BY use_count DESC, updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def get_by_process(self, process_name: str, limit: int = 3) -> list[dict[str, Any]]:
        proc = _normalize_process(process_name)
        if not proc:
            return []
        with self._lock, self._session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM scenarios
                WHERE LOWER(process_name) = ?
                  AND window_hints IS NOT NULL
                  AND TRIM(window_hints) != ''
                ORDER BY use_count DESC, updated_at DESC
                LIMIT ?
                """,
                (proc, limit),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    @staticmethod
    def _python_lexical_score(query_tokens: list[str], scenario: dict[str, Any]) -> float:
        """Compute tag/title overlap with Russian-friendly prefix matching."""
        if not query_tokens:
            return 0.0

        tags: list[str] = scenario.get("tags") or []
        tag_tokens_by_tag: list[list[str]] = [_TOKEN_RE.findall(t.lower()) for t in tags]
        title_tokens = _TOKEN_RE.findall((scenario.get("title") or "").lower())
        proc_stem = (scenario.get("process_name") or "").lower().removesuffix(".exe")

        score = 0.0
        matched_query_tokens = 0
        for qtok in query_tokens:
            best_tok_score = 0.0

            if proc_stem and (qtok == proc_stem or (len(qtok) >= 4 and proc_stem.startswith(qtok))):
                best_tok_score = max(best_tok_score, 2.5)

            for tag_toks in tag_tokens_by_tag:
                for ttok in tag_toks:
                    if qtok == ttok:
                        best_tok_score = max(best_tok_score, 3.0)
                    elif len(qtok) >= 4 and len(ttok) >= 4:
                        # Handle inflections like "калькуляторе" vs "калькулятор", "открой" vs "открыть"
                        prefix_len = min(len(qtok), len(ttok))
                        if prefix_len >= 4 and (qtok[:5] == ttok[:5] or qtok[:4] == ttok[:4]):
                            best_tok_score = max(best_tok_score, 2.0)
                    elif len(qtok) >= 3 and ttok.startswith(qtok):
                        best_tok_score = max(best_tok_score, 1.5)

            for ttok in title_tokens:
                if qtok == ttok:
                    best_tok_score = max(best_tok_score, 1.5)
                elif len(qtok) >= 4 and len(ttok) >= 4 and qtok[:4] == ttok[:4]:
                    best_tok_score = max(best_tok_score, 1.0)

            if best_tok_score > 0:
                matched_query_tokens += 1
                score += best_tok_score

        if matched_query_tokens == 0:
            return 0.0
        # Reward queries that cover a larger share of tokens
        coverage = matched_query_tokens / max(len(query_tokens), 1)
        return score + coverage * 1.5

    def search(
        self,
        query: str,
        open_processes: list[str] | None = None,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        tokens = _tokenize_query(query)
        if not tokens:
            return []

        fts_scores: dict[int, float] = {}
        fts_query = " OR ".join(f'"{tok}"*' for tok in tokens[:12])

        with self._lock, self._session() as conn:
            try:
                fts_rows = conn.execute(
                    """
                    SELECT s.id, bm25(scenarios_fts, 2.0, 3.0, 1.5) AS rank
                    FROM scenarios_fts
                    JOIN scenarios s ON s.id = scenarios_fts.rowid
                    WHERE scenarios_fts MATCH ?
                    ORDER BY rank
                    LIMIT ?
                    """,
                    (fts_query, max(limit * 5, 20)),
                ).fetchall()
                for row in fts_rows:
                    # bm25 returns negative values (more negative = better)
                    fts_scores[int(row["id"])] = max(0.0, -float(row["rank"]))
            except sqlite3.OperationalError as e:
                logging.warning(f"[ScenarioStore] FTS5 search fallback due to query error: {e}")

            all_rows = conn.execute("SELECT * FROM scenarios").fetchall()

        open_set = {p.lower() for p in (open_processes or []) if p}
        scored: list[tuple[float, dict[str, Any]]] = []
        for row in all_rows:
            item = self._row_to_dict(row)
            fts_part = min(fts_scores.get(item["id"], 0.0), 10.0)
            lex_part = self._python_lexical_score(tokens, item)
            base_score = fts_part + lex_part
            if base_score < 1.5:
                continue

            proc = (item.get("process_name") or "").lower()
            proc_bonus = 1.5 if proc and proc in open_set else 0.0
            popularity_bonus = min(item["use_count"] * 0.1, 0.5)
            total_score = base_score + proc_bonus + popularity_bonus
            scored.append((total_score, item))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[:limit]]


def format_scenarios_for_orchestrator(scenarios: list[dict[str, Any]]) -> str:
    """Format matched scenarios as compact prompt hints for the Atlas orchestrator."""
    if not scenarios:
        return ""
    lines: list[str] = []
    for idx, sc in enumerate(scenarios, start=1):
        proc = f" [{sc['process_name']}]" if sc.get("process_name") else ""
        lines.append(f"{idx}. {sc['title']}{proc}")
        lines.append(f"   Steps: {sc['orchestrator_steps']}")
        if sc.get("avoid_notes"):
            lines.append(f"   Avoid: {sc['avoid_notes']}")
    return "\n".join(lines)


def format_hints_for_window_agent(scenarios: list[dict[str, Any]]) -> str:
    """Format process-specific window_hints for the Window Agent."""
    hints: list[str] = []
    for sc in scenarios:
        wh = (sc.get("window_hints") or "").strip()
        if wh:
            hints.append(f"- {sc['title']}: {wh}")
    return "\n".join(hints)


_DEFAULT_STORE: ScenarioStore | None = None
_STORE_INIT_LOCK = threading.Lock()


def get_scenario_store() -> ScenarioStore:
    """Return the process-wide default ScenarioStore singleton."""
    global _DEFAULT_STORE
    if _DEFAULT_STORE is None:
        with _STORE_INIT_LOCK:
            if _DEFAULT_STORE is None:
                _DEFAULT_STORE = ScenarioStore()
    return _DEFAULT_STORE
