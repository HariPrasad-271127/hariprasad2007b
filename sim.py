"""Seed data and realistic background simulator for RenewGrid Monitor."""
import math
import random
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from core import ingest_readings, run_watchdog
from db import get_conn, prune_old_readings, utc_now_iso
from engine import CFG, grade_cell

_fault_lock = threading.Lock()
_injected_faults: dict[str, float] = {}  # station_id -> monotonic expiry timestamp
_sim_started = False


def inject_fault(station_id: str, minutes: float = 2.0) -> str:
    """Inject a simulated low-output fault on `station_id` for `minutes` minutes."""
    until = time.monotonic() + max(0.1, float(minutes)) * 60.0
    with _fault_lock:
        _injected_faults[station_id] = until
    return datetime.fromtimestamp(time.time() + minutes * 60.0, tz=timezone.utc).replace(microsecond=0).isoformat()


def _is_fault_injected(station_id: str) -> bool:
    now = time.monotonic()
    with _fault_lock:
        exp = _injected_faults.get(station_id)
        if exp and now < exp:
            return True
        _injected_faults.pop(station_id, None)
        return False


def seed_if_empty(db_path: str | None = None) -> None:
    """Seed initial stations, cells, listings, and collection centres if DB is empty."""
    now = utc_now_iso()
    with get_conn(db_path) as conn:
        cnt = conn.execute("SELECT COUNT(*) AS c FROM stations").fetchone()["c"]
        if cnt == 0:
            stations = [
                ("solar-1",   "Solar Farm Alpha",      "solar",   "Ramanathapuram, TN", 45.0, f"dev_{secrets.token_hex(12)}", 9.36, 78.83),
                ("wind-1",    "Wind Park Bravo",       "wind",    "Tirunelveli, TN",    60.0, f"dev_{secrets.token_hex(12)}", 8.71, 77.75),
                ("hydro-1",   "Hydro Station Charlie", "hydro",   "Mettur Dam, TN",     80.0, f"dev_{secrets.token_hex(12)}", 11.78, 77.80),
                ("biomass-1", "Biomass Plant Delta",   "biomass", "Erode, TN",          35.0, f"dev_{secrets.token_hex(12)}", 11.34, 77.71),
            ]
            conn.executemany(
                "INSERT INTO stations (id, name, source_type, location, capacity_kw, api_key, lat, lon, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(s[0], s[1], s[2], s[3], s[4], s[5], s[6], s[7], now) for s in stations],
            )

        if conn.execute("SELECT COUNT(*) AS c FROM cells").fetchone()["c"] == 0:
            sample_cells = [
                ("CELL-001", 3.72, 42,  87, 24, 12.0, 82, "Rack A1 · Ramanathapuram", "solar-1"),
                ("CELL-002", 3.65, 68,  70, 27, 8.0,  75, "Backup Bay · Tirunelveli", "wind-1"),
                ("CELL-003", 3.10, 150, 45, 35, 5.0,  30, "Recycle Bay · Mettur",     "hydro-1"),
                ("CELL-004", 3.80, 38,  92, 22, 14.0, 88, "Rack A2 · Ramanathapuram", "solar-1"),
                ("CELL-005", 2.90, 220, 32, 42, 4.0,  15, "Recycle Bin · Erode",      "biomass-1"),
                ("CELL-006", 3.68, 55,  81, 25, 11.0, 80, "Rack B1 · Tirunelveli",    "wind-1"),
                ("CELL-007", 3.55, 85,  64, 30, 7.5,  65, "Backup Bay · Mettur",      "hydro-1"),
                ("CELL-008", 3.75, 40,  89, 23, 13.5, 85, "Rack A3 · Ramanathapuram", "solar-1"),
            ]
            for cid, v, r, cap, t, nom, soc, loc, st_id in sample_cells:
                grade, failed = grade_cell(v, r, cap, t)
                reason = "All Good thresholds met" if not failed else "; ".join(failed)
                conn.execute(
                    """INSERT INTO cells (id, voltage_v, resistance_mohm, capacity_pct, temp_c, nominal_kwh, soc_pct, grade, grade_reason, location, station_id, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (cid, v, r, cap, t, nom, soc, grade, reason, loc, st_id, now),
                )
                for d in range(3, 0, -1):
                    ts = (datetime.now(timezone.utc) - timedelta(days=d)).replace(microsecond=0).isoformat()
                    conn.execute(
                        "INSERT INTO cell_history (cell_id, timestamp, voltage_v, resistance_mohm, capacity_pct, temp_c, soc_pct) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (cid, ts, v, r, min(100.0, cap + d * 0.5), t, soc),
                    )

        if conn.execute("SELECT COUNT(*) AS c FROM listings").fetchone()["c"] == 0:
            listings = [
                ("LIST-001", "CELL-004", "14 kWh Second-Life Solar Pack (CELL-004)", "Good",   1800, 4800.0),
                ("LIST-002", "CELL-006", "11 kWh Second-Life Wind Module (CELL-006)", "Good",  1500, 3900.0),
                ("LIST-003", "CELL-002", "8 kWh Backup Storage Unit (CELL-002)",      "Medium", 900,  1600.0),
                ("LIST-004", "CELL-007", "7.5 kWh Hydro Backup Cell (CELL-007)",      "Medium", 750,  1250.0),
            ]
            conn.executemany(
                "INSERT INTO listings (id, cell_id, title, grade, expected_cycles, price_inr, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'available', ?)",
                [(l[0], l[1], l[2], l[3], l[4], l[5], now) for l in listings],
            )

        if conn.execute("SELECT COUNT(*) AS c FROM centres").fetchone()["c"] == 0:
            centres = [
                ("Chennai – Anna Nagar Centre", "52, 7th Ave, Anna Nagar, Chennai", "Mon–Sat 9am–6pm", 240),
                ("Coimbatore – Peelamedu Hub",  "14, Avinashi Rd, Peelamedu, CBE",  "Mon–Fri 9am–5pm", 180),
                ("Madurai – Bypass Road Depot", "88, Bypass Rd, Madurai",           "Tue–Sun 10am–5pm", 95),
            ]
            conn.executemany(
                "INSERT INTO centres (name, address, hours, cells_collected) VALUES (?, ?, ?, ?)",
                centres,
            )


def start_simulator(db_path: str | None = None) -> None:
    """Start the background sensor simulator thread (idempotent)."""
    global _sim_started
    if _sim_started:
        return
    _sim_started = True

    def _loop():
        step = 0
        wind_base = 8.5
        biomass_fuel = 68.0
        while True:
            step += 1
            try:
                with get_conn(db_path) as conn:
                    stations = [dict(r) for r in conn.execute("SELECT * FROM stations").fetchall()]

                for st in stations:
                    sid = st["id"]
                    stype = st["source_type"]
                    cap = st["capacity_kw"]
                    faulted = _is_fault_injected(sid)

                    if stype == "solar":
                        day = max(0.35, math.sin((step % 60) / 60 * math.pi))
                        cloud = 0.55 if random.random() < 0.12 else 1.0
                        wm2 = round(min(1000.0, max(120.0, 900.0 * day * cloud + random.uniform(-25, 25))), 1)
                        power = round(cap * (wm2 / 1000.0) * (0.35 if faulted else random.uniform(0.92, 1.02)), 2)
                        reading = {"sunlight_wm2": wm2, "voltage_v": round(360 + wm2 * 0.04, 1), "current_a": round(power * 1000 / 390, 1), "power_kw": power}
                    elif stype == "wind":
                        wind_base = min(13.5, max(4.5, wind_base + random.uniform(-0.6, 0.6)))
                        gust = random.uniform(1.5, 3.5) if random.random() < 0.18 else 0.0
                        w_ms = round(wind_base + gust, 2)
                        ratio = 1.0 if w_ms >= 12.0 else ((w_ms - 3.0) / 9.0) ** 3
                        power = round(cap * ratio * (0.32 if faulted else random.uniform(0.9, 1.03)), 2)
                        reading = {"wind_ms": w_ms, "rpm": round(w_ms * 36), "power_kw": power}
                    elif stype == "hydro":
                        flow = round(1.22 + math.sin(step * 0.08) * 0.08, 2)
                        lvl = round(78.0 + math.sin(step * 0.05) * 4.0, 1)
                        power = round(cap * min(1.0, (flow / 1.5) * (0.5 + 0.5 * lvl / 100.0)) * (0.38 if faulted else random.uniform(0.95, 1.01)), 2)
                        reading = {"flow_m3s": flow, "water_level_pct": lvl, "power_kw": power}
                    else:
                        if step % 6 == 0:
                            biomass_fuel = float(random.choice([58, 64, 70, 74, 62]))
                        power = round(cap * (biomass_fuel / 100.0) * (0.35 if faulted else random.uniform(0.94, 1.02)), 2)
                        reading = {"fuel_pct": biomass_fuel, "temp_c": round(265 + biomass_fuel * 0.4, 1), "power_kw": power}

                    ingest_readings(st, reading, db_path=db_path)

                if step % 5 == 0:
                    run_watchdog(db_path=db_path)
                if step % 300 == 0:
                    prune_old_readings(CFG["retention_days"], db_path=db_path)
            except Exception:
                pass
            time.sleep(2)

    threading.Thread(target=_loop, daemon=True, name="renewgrid-sim").start()

