"""SQLite database helpers with WAL mode for RenewGrid Monitor."""
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

DB_PATH = os.environ.get("RENEWGRID_DB", os.path.join(os.path.dirname(__file__), "renewgrid.db"))


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@contextmanager
def get_conn(db_path: str | None = None):
    """Yield a thread-safe SQLite connection configured with WAL mode and Row factory."""
    path = db_path or DB_PATH
    conn = sqlite3.connect(path, timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str | None = None) -> None:
    """Create all tables and indexes if they do not exist."""
    with get_conn(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS stations (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                source_type TEXT NOT NULL,
                location TEXT NOT NULL,
                capacity_kw REAL NOT NULL,
                api_key TEXT NOT NULL UNIQUE,
                lat REAL DEFAULT 0.0,
                lon REAL DEFAULT 0.0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                station_id TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                power_kw REAL NOT NULL,
                voltage_v REAL,
                current_a REAL,
                sunlight_wm2 REAL,
                wind_ms REAL,
                rpm REAL,
                flow_m3s REAL,
                water_level_pct REAL,
                temp_c REAL,
                fuel_pct REAL,
                expected_kw REAL NOT NULL DEFAULT 0.0,
                raw_json TEXT,
                FOREIGN KEY (station_id) REFERENCES stations(id) ON DELETE CASCADE,
                UNIQUE(station_id, timestamp)
            );
            CREATE INDEX IF NOT EXISTS idx_readings_station_ts ON readings(station_id, timestamp DESC);

            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                station_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                severity TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                part TEXT NOT NULL,
                message TEXT NOT NULL,
                suggested_action TEXT NOT NULL,
                created_at TEXT NOT NULL,
                acknowledged_at TEXT,
                resolved_at TEXT,
                FOREIGN KEY (station_id) REFERENCES stations(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_alerts_status ON alerts(status, station_id);

            CREATE TABLE IF NOT EXISTS cells (
                id TEXT PRIMARY KEY,
                voltage_v REAL NOT NULL,
                resistance_mohm REAL NOT NULL,
                capacity_pct REAL NOT NULL,
                temp_c REAL NOT NULL,
                nominal_kwh REAL NOT NULL DEFAULT 0.01,
                soc_pct REAL NOT NULL DEFAULT 80.0,
                grade TEXT NOT NULL,
                grade_reason TEXT NOT NULL,
                location TEXT NOT NULL DEFAULT 'Main Bank',
                station_id TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (station_id) REFERENCES stations(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS cell_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cell_id TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                voltage_v REAL NOT NULL,
                resistance_mohm REAL NOT NULL,
                capacity_pct REAL NOT NULL,
                temp_c REAL NOT NULL,
                soc_pct REAL NOT NULL,
                FOREIGN KEY (cell_id) REFERENCES cells(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_cell_hist ON cell_history(cell_id, timestamp DESC);

            CREATE TABLE IF NOT EXISTS listings (
                id TEXT PRIMARY KEY,
                cell_id TEXT,
                title TEXT NOT NULL,
                grade TEXT NOT NULL,
                expected_cycles INTEGER NOT NULL,
                price_inr REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'available',
                created_at TEXT NOT NULL,
                FOREIGN KEY (cell_id) REFERENCES cells(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS enquiries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                listing_id TEXT NOT NULL,
                name TEXT NOT NULL,
                contact TEXT NOT NULL,
                message TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY (listing_id) REFERENCES listings(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS centres (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                address TEXT NOT NULL,
                hours TEXT NOT NULL,
                cells_collected INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS dropoffs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                contact TEXT NOT NULL,
                cell_count INTEGER NOT NULL,
                centre_name TEXT NOT NULL,
                preferred_date TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );
            """
        )


def prune_old_readings(days: int = 30, db_path: str | None = None) -> int:
    """Delete readings older than `days` days. Returns number of deleted rows."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()
    with get_conn(db_path) as conn:
        cur = conn.execute("DELETE FROM readings WHERE timestamp < ?", (cutoff,))
        return cur.rowcount

