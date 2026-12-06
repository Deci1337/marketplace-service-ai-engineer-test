"""История проходов в SQLite. Новое соединение на каждый вызов — безопасно между потоками."""
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from pathlib import Path

KEEP_RUNS = 2000  # ~1.5 суток при проходе раз в минуту

# Миграции применяются по порядку; номер = индекс + 1. Существующие не менять — только добавлять.
MIGRATIONS = [
    """
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at TEXT NOT NULL,
        finished_at TEXT NOT NULL,
        status TEXT NOT NULL,          -- ok | partial | no_file | empty_file | error
        message TEXT NOT NULL DEFAULT '',
        file_mtime TEXT,
        rows_total INTEGER NOT NULL DEFAULT 0,
        rows_bad INTEGER NOT NULL DEFAULT 0,
        sent INTEGER NOT NULL DEFAULT 0,
        updated INTEGER NOT NULL DEFAULT 0,
        failed INTEGER NOT NULL DEFAULT 0,
        not_found INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE problems (
        run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,            -- bad_row | not_found | wb_rejected
        line INTEGER,
        barcode TEXT NOT NULL DEFAULT '',
        value TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX problems_run ON problems(run_id);
    """,
    # 2: штук, вычтенных из-за собранных, но не отгруженных заказов
    "ALTER TABLE runs ADD COLUMN reserved INTEGER NOT NULL DEFAULT 0",
    # 3: коды маркировки Честного знака. Код и задание уникальны: один код — одно задание, навсегда.
    # Строка пишется ДО запроса к WB, поэтому перезапуск не прикрепит код второй раз.
    """
    CREATE TABLE marking (
        code TEXT PRIMARY KEY,
        order_id INTEGER NOT NULL UNIQUE,
        status TEXT NOT NULL,          -- reserved | in_supply | done (раньше: attaching | attached | failed)
        supply_id TEXT,
        error TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL
    )
    """,
]


@dataclass
class Problem:
    kind: str
    barcode: str = ""
    value: str = ""
    reason: str = ""
    line: int | None = None


@dataclass
class RunReport:
    started_at: str
    finished_at: str = ""
    status: str = "ok"
    message: str = ""
    file_mtime: str | None = None
    rows_total: int = 0
    rows_bad: int = 0
    sent: int = 0
    updated: int = 0
    failed: int = 0
    not_found: int = 0
    reserved: int = 0
    problems: list[Problem] = field(default_factory=list)


class Store:
    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.migrate()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def migrate(self) -> int:
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
                # миграция и номер версии в одной транзакции
                conn.executescript(f"BEGIN; {sql}; PRAGMA user_version = {i}; COMMIT;")
            return conn.execute("PRAGMA user_version").fetchone()[0]

    def save_run(self, run: RunReport) -> int:
        row = asdict(run)
        row.pop("problems")
        with closing(self._connect()) as conn, conn:
            cols = ", ".join(row)
            cur = conn.execute(f"INSERT INTO runs ({cols}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
            run_id = cur.lastrowid
            conn.executemany(
                "INSERT INTO problems (run_id, kind, line, barcode, value, reason) VALUES (?, ?, ?, ?, ?, ?)",
                [(run_id, p.kind, p.line, p.barcode, p.value, p.reason) for p in run.problems],
            )
            conn.execute("DELETE FROM runs WHERE id <= ?", (run_id - KEEP_RUNS,))
            return run_id

    def last_runs(self, limit: int = 20) -> list[dict]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def problems(self, run_id: int) -> list[dict]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT kind, line, barcode, value, reason FROM problems WHERE run_id = ? ORDER BY kind, line, barcode",
                (run_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_runs_since(self, iso_ts: str) -> int:
        with closing(self._connect()) as conn:
            return conn.execute("SELECT COUNT(*) FROM runs WHERE finished_at >= ?", (iso_ts,)).fetchone()[0]

    def marking(self) -> list[dict]:
        with closing(self._connect()) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM marking ORDER BY order_id").fetchall()]

    def marking_reserve(self, code: str, order_id: int, now: str) -> None:
        """Занять код за заданием. sqlite3.IntegrityError, если код или задание уже заняты."""
        with closing(self._connect()) as conn, conn:
            conn.execute("INSERT INTO marking (code, order_id, status, updated_at) VALUES (?, ?, 'reserved', ?)",
                         (code, order_id, now))

    def marking_update(self, order_id: int, status: str, now: str, supply_id: str | None = None, error: str = "") -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE marking SET status = ?, supply_id = COALESCE(?, supply_id), error = ?, updated_at = ? "
                         "WHERE order_id = ?", (status, supply_id, error, now, order_id))
