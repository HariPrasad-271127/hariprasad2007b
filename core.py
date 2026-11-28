"""Business logic for RenewGrid Monitor: ingest, fault engine, watchdog, battery, marketplace, reports."""
import csv
import io
import json
import math
import os
import threading
import time
from datetime import datetime, timezone

import requests

from db import get_conn, utc_now_iso
from engine import (
    CFG,
    check_sensor_ranges,
    compute_expected_kw,
    compute_forecast,
    compute_suitability,
    diagnose_fault_part,
    grade_cell,
)

# Thread-safe per-IP rate limiter for public POST endpoints
_rate_lock = threading.Lock()
_rate_buckets: dict[str, list[float]] = {}


def check_rate_limit(ip: str, limit: int = 20, window_sec: int = 60) -> bool:
    """Return True if request is allowed, False if rate-limited."""
    now = time.monotonic()
    with _rate_lock:
        arr = [t for t in _rate_buckets.get(ip, []) if now - t < window_sec]
        if len(arr) >= limit:
            _rate_buckets[ip] = arr
            return False
        arr.append(now)
        _rate_buckets[ip] = arr
        return True


def _validate_num(val, field: str, required: bool = False) -> float | None:
    """Validate numeric field, rejecting booleans, strings, NaN, and Inf."""
    if val is None:
        if required:
            raise ValueError(f"Missing required numeric field '{field}'.")
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"Field '{field}' must be a number.")
    f = float(val)
    if math.isnan(f) or math.isinf(f):
        raise ValueError(f"Field '{field}' cannot be NaN or Infinity.")
    return f


def validate_reading_payload(item: dict) -> dict:
    """Validate and normalize a single sensor reading payload."""
    if not isinstance(item, dict):
        raise ValueError("Each reading must be a JSON object.")

    ts = item.get("timestamp")
    if ts is None or ts == "":
        ts = utc_now_iso()
    elif not isinstance(ts, str):
        raise ValueError("Field 'timestamp' must be an ISO-8601 string.")

    fields = [
        "voltage_v", "current_a", "sunlight_wm2", "wind_ms",
        "rpm", "flow_m3s", "water_level_pct", "temp_c", "fuel_pct",
    ]
    cleaned = {
        "timestamp": ts,
        "power_kw": _validate_num(item.get("power_kw"), "power_kw", required=True),
    }
    for f in fields:
        cleaned[f] = _validate_num(item.get(f), f, required=False)
    cleaned["raw_json"] = json.dumps(item)
    return cleaned


def _send_webhook_async(alert_payload: dict) -> None:
    """POST Critical alert to WEBHOOK_URL in a daemon thread with 3s timeout."""
    url = os.environ.get("WEBHOOK_URL", "").strip()
    if not url:
        return

    def _post():
        try:
            requests.post(url, json=alert_payload, timeout=3)
        except Exception:
            pass

    threading.Thread(target=_post, daemon=True).start()


def _open_or_update_alert(conn, station_id: str, kind: str, severity: str, part: str, message: str, action: str) -> None:
    """Create an open alert if one of the same kind does not already exist; escalate if needed."""
    existing = conn.execute(
        "SELECT id, severity FROM alerts WHERE station_id = ? AND kind = ? AND status IN ('open', 'acknowledged') LIMIT 1",
        (station_id, kind),
    ).fetchone()
    now = utc_now_iso()
    if not existing:
        cur = conn.execute(
            """INSERT INTO alerts (station_id, kind, severity, status, part, message, suggested_action, created_at)
               VALUES (?, ?, ?, 'open', ?, ?, ?, ?)""",
            (station_id, kind, severity, part, message, action, now),
        )
        if severity == "critical":
            _send_webhook_async({
                "alert_id": cur.lastrowid,
                "station_id": station_id,
                "kind": kind,
                "severity": severity,
                "part": part,
                "message": message,
                "created_at": now,
            })
    elif existing["severity"] == "warning" and severity == "critical":
        conn.execute(
            "UPDATE alerts SET severity = 'critical', message = ?, suggested_action = ? WHERE id = ?",
            (message, action, existing["id"]),
        )
        _send_webhook_async({
            "alert_id": existing["id"],
            "station_id": station_id,
            "kind": kind,
            "severity": "critical",
            "part": part,
            "message": message,
            "created_at": now,
        })


def _resolve_alert_kind(conn, station_id: str, kind: str) -> None:
    """Auto-resolve any open/acknowledged alert of `kind` for `station_id`."""
    conn.execute(
        "UPDATE alerts SET status = 'resolved', resolved_at = ? WHERE station_id = ? AND kind = ? AND status IN ('open', 'acknowledged')",
        (utc_now_iso(), station_id, kind),
    )


def ingest_readings(station: dict, payload, db_path: str | None = None) -> dict:
    """Ingest one reading or a batch list for `station`, running the fault engine on each."""
    items = payload if isinstance(payload, list) else [payload]
    if not items:
        raise ValueError("Batch cannot be empty.")

    validated = [validate_reading_payload(item) for item in items]
    inserted = 0
    duplicates = 0

    with get_conn(db_path) as conn:
        # Resolve offline watchdog alert since data has arrived
        _resolve_alert_kind(conn, station["id"], "offline")

        for r in validated:
            expected_kw = compute_expected_kw(station["source_type"], station["capacity_kw"], r)
            cur = conn.execute(
                """INSERT OR IGNORE INTO readings (
                    station_id, timestamp, power_kw, voltage_v, current_a, sunlight_wm2,
                    wind_ms, rpm, flow_m3s, water_level_pct, temp_c, fuel_pct, expected_kw, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    station["id"], r["timestamp"], r["power_kw"], r["voltage_v"], r["current_a"],
                    r["sunlight_wm2"], r["wind_ms"], r["rpm"], r["flow_m3s"], r["water_level_pct"],
                    r["temp_c"], r["fuel_pct"], expected_kw, r["raw_json"],
                ),
            )
            if cur.rowcount == 0:
                duplicates += 1
                continue
            inserted += 1

            # 1. Sensor range check
            violations = check_sensor_ranges(r)
            if violations:
                v = violations[0]
                _open_or_update_alert(
                    conn, station["id"], f"range_{v['field']}", "warning",
                    f"Sensor ({v['field']})",
                    f"{v['field']}={v['value']} outside sane range [{v['min']}, {v['max']}].",
                    "Inspect sensor wiring and recalibrate ADC.",
                )

            # 2. Performance fault check (ignore if expected < 5% capacity)
            min_exp = station["capacity_kw"] * CFG["fault"]["min_expected_capacity_ratio"]
            if expected_kw >= min_exp and expected_kw > 0:
                n_req = CFG["fault"]["consecutive_low_readings"]
                recent = conn.execute(
                    "SELECT power_kw, expected_kw FROM readings WHERE station_id = ? ORDER BY timestamp DESC, id DESC LIMIT ?",
                    (station["id"], n_req),
                ).fetchall()

                latest_ratio = r["power_kw"] / expected_kw
                if len(recent) >= n_req and all(
                    row["expected_kw"] > 0 and (row["power_kw"] / row["expected_kw"]) < CFG["fault"]["warning_ratio"]
                    for row in recent
                ):
                    sev = "critical" if latest_ratio < CFG["fault"]["critical_ratio"] else "warning"
                    part, action = diagnose_fault_part(station["source_type"], r)
                    _open_or_update_alert(
                        conn, station["id"], "performance", sev, part,
                        f"Output {r['power_kw']:.1f} kW is {latest_ratio*100:.0f}% of expected {expected_kw:.1f} kW for {n_req} consecutive readings.",
                        action,
                    )
                elif latest_ratio > CFG["fault"]["recovery_ratio"]:
                    _resolve_alert_kind(conn, station["id"], "performance")

    return {"inserted": inserted, "duplicates_ignored": duplicates}


def run_watchdog(db_path: str | None = None) -> int:
    """Open 'station offline' alert if no reading received within CFG['watchdog_offline_sec']."""
    opened = 0
    now = datetime.now(timezone.utc)
    with get_conn(db_path) as conn:
        stations = conn.execute("SELECT id, name FROM stations").fetchall()
        for st in stations:
            last = conn.execute(
                "SELECT timestamp FROM readings WHERE station_id = ? ORDER BY timestamp DESC, id DESC LIMIT 1",
                (st["id"],),
            ).fetchone()
            if not last:
                continue
            try:
                last_dt = datetime.fromisoformat(last["timestamp"].replace("Z", "+00:00"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                age_sec = (now - last_dt).total_seconds()
                if age_sec > CFG["watchdog_offline_sec"]:
                    _open_or_update_alert(
                        conn, st["id"], "offline", "critical", "Telemetry / ESP32",
                        f"Station {st['name']} has sent no data for {int(age_sec)}s.",
                        "Check ESP32 Wi-Fi connectivity and power supply.",
                    )
                    opened += 1
            except ValueError:
                continue
    return opened


def get_stations_summary(db_path: str | None = None) -> list[dict]:
    """Return all stations with latest reading, status color, expected output, and open alerts."""
    now = datetime.now(timezone.utc)
    with get_conn(db_path) as conn:
        stations = conn.execute("SELECT * FROM stations ORDER BY id").fetchall()
        out = []
        for st in stations:
            latest = conn.execute(
                "SELECT * FROM readings WHERE station_id = ? ORDER BY timestamp DESC, id DESC LIMIT 1",
                (st["id"],),
            ).fetchone()
            open_alerts = conn.execute(
                "SELECT id, kind, severity, part, message, suggested_action, created_at FROM alerts WHERE station_id = ? AND status IN ('open', 'acknowledged')",
                (st["id"],),
            ).fetchall()

            status = "green"
            if any(a["kind"] == "offline" for a in open_alerts):
                status = "offline"
            elif latest:
                try:
                    dt = datetime.fromisoformat(latest["timestamp"].replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if (now - dt).total_seconds() > CFG["watchdog_offline_sec"]:
                        status = "offline"
                except ValueError:
                    pass

            if status != "offline":
                if any(a["severity"] == "critical" for a in open_alerts):
                    status = "red"
                elif any(a["severity"] == "warning" for a in open_alerts):
                    status = "yellow"

            out.append({
                "id": st["id"],
                "name": st["name"],
                "source_type": st["source_type"],
                "location": st["location"],
                "capacity_kw": st["capacity_kw"],
                "lat": st["lat"],
                "lon": st["lon"],
                "status": status,
                "expected_kw": latest["expected_kw"] if latest else 0.0,
                "latest_reading": dict(latest) if latest else None,
                "open_alerts": [dict(a) for a in open_alerts],
            })
        return out


def compute_stored_kwh(conn) -> float:
    """Stored energy = sum of Good cells' nominal_kwh * (soc_pct/100) * (capacity_pct/100)."""
    rows = conn.execute(
        "SELECT nominal_kwh, soc_pct, capacity_pct FROM cells WHERE grade = 'Good'"
    ).fetchall()
    return round(sum(r["nominal_kwh"] * (r["soc_pct"] / 100.0) * (r["capacity_pct"] / 100.0) for r in rows), 3)


def get_overview_summary(db_path: str | None = None) -> dict:
    """Return total generation kW, stored energy kWh, total available energy, alerts, and CO2 avoided today."""
    stations = get_stations_summary(db_path)
    total_gen_kw = round(sum((s["latest_reading"] or {}).get("power_kw", 0.0) for s in stations if s["status"] != "offline"), 2)
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    with get_conn(db_path) as conn:
        stored_kwh = compute_stored_kwh(conn)
        active_alerts = conn.execute("SELECT COUNT(*) AS c FROM alerts WHERE status IN ('open', 'acknowledged')").fetchone()["c"]
        # Approximate today's kWh from average power * elapsed hours or sum of 2s intervals
        today_rows = conn.execute(
            "SELECT COUNT(*) AS cnt, AVG(power_kw) AS avg_kw FROM readings WHERE timestamp LIKE ?",
            (f"{today_prefix}%",),
        ).fetchone()
        # Each simulated/polled reading ~2s, or minimum 1h integration for small sets
        today_kwh = round(((today_rows["avg_kw"] or 0.0) * max(0.01, (today_rows["cnt"] or 0) * 2 / 3600.0)), 3)
        co2_avoided_kg = round(today_kwh * CFG["co2_kg_per_kwh_assumption"], 3)

    return {
        "total_generation_kw": total_gen_kw,
        "stored_energy_kwh": stored_kwh,
        "total_available_energy": round(total_gen_kw + stored_kwh, 2),
        "active_alerts": active_alerts,
        "co2_avoided_today_kg": co2_avoided_kg,
        "co2_assumption_kg_per_kwh": CFG["co2_kg_per_kwh_assumption"],
        "timestamp": utc_now_iso(),
    }


def get_suitability_summary(overrides: dict, db_path: str | None = None) -> list[dict]:
    """Compute suitability 0-100 per source with optional what-if overrides."""
    stations = get_stations_summary(db_path)
    results = []
    for st in stations:
        r = dict(st["latest_reading"] or {})
        if overrides.get("cloud_cover") is not None and st["source_type"] == "solar":
            cloud = max(0.0, min(100.0, float(overrides["cloud_cover"])))
            r["sunlight_wm2"] = (1.0 - cloud / 100.0) * CFG["solar_ref_wm2"]
        if overrides.get("wind_ms") is not None and st["source_type"] == "wind":
            r["wind_ms"] = float(overrides["wind_ms"])
        if overrides.get("water_level_pct") is not None and st["source_type"] == "hydro":
            r["water_level_pct"] = float(overrides["water_level_pct"])
        if overrides.get("fuel_pct") is not None and st["source_type"] == "biomass":
            r["fuel_pct"] = float(overrides["fuel_pct"])

        res = compute_suitability(st["source_type"], r)
        res["station_id"] = st["id"]
        res["station_name"] = st["name"]
        results.append(res)
    return results


def get_forecast_summary(hours: int = 6, db_path: str | None = None) -> dict:
    """Return hourly supply vs demand forecast."""
    stations = get_stations_summary(db_path)
    compact = [
        {
            "id": s["id"],
            "source_type": s["source_type"],
            "capacity_kw": s["capacity_kw"],
            "latest_power_kw": (s["latest_reading"] or {}).get("power_kw", 0.0),
        }
        for s in stations
    ]
    with get_conn(db_path) as conn:
        stored_kwh = compute_stored_kwh(conn)
    return compute_forecast(compact, stored_kwh, hours=hours)


def get_daily_report(db_path: str | None = None) -> dict:
    """Generate daily performance report: kWh per source, performance ratio, ranking, CO2, cells reused."""
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with get_conn(db_path) as conn:
        stations = conn.execute("SELECT id, name, source_type, capacity_kw FROM stations").fetchall()
        items = []
        total_kwh = 0.0
        for st in stations:
            agg = conn.execute(
                """SELECT COUNT(*) AS cnt, AVG(power_kw) AS avg_p, AVG(expected_kw) AS avg_e
                   FROM readings WHERE station_id = ? AND timestamp LIKE ?""",
                (st["id"], f"{today_prefix}%"),
            ).fetchone()
            cnt = agg["cnt"] or 0
            avg_p = agg["avg_p"] or 0.0
            avg_e = agg["avg_e"] or 0.0
            kwh = round(avg_p * (cnt * 2 / 3600.0), 3)
            total_kwh += kwh
            perf_ratio = round((avg_p / avg_e) * 100, 1) if avg_e > 0 else 0.0
            items.append({
                "station_id": st["id"],
                "name": st["name"],
                "source_type": st["source_type"],
                "energy_kwh": kwh,
                "performance_ratio_pct": perf_ratio,
            })

        items.sort(key=lambda x: x["performance_ratio_pct"], reverse=True)
        for idx, item in enumerate(items, 1):
            item["rank"] = idx

        reused_cells = conn.execute("SELECT COUNT(*) AS c FROM cells WHERE grade IN ('Good', 'Medium')").fetchone()["c"]

    return {
        "date": today_prefix,
        "sources": items,
        "total_energy_kwh": round(total_kwh, 3),
        "co2_avoided_kg": round(total_kwh * CFG["co2_kg_per_kwh_assumption"], 3),
        "co2_assumption": f"{CFG['co2_kg_per_kwh_assumption']} kg CO2/kWh (Indian grid average assumption)",
        "cells_reused": reused_cells,
    }


def export_csv(table: str, db_path: str | None = None) -> str:
    """Export readings or alerts as a CSV string."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    with get_conn(db_path) as conn:
        if table == "readings":
            rows = conn.execute("SELECT station_id, timestamp, power_kw, expected_kw, voltage_v, current_a, wind_ms, flow_m3s, temp_c FROM readings ORDER BY timestamp DESC LIMIT 1000").fetchall()
            writer.writerow(["station_id", "timestamp", "power_kw", "expected_kw", "voltage_v", "current_a", "wind_ms", "flow_m3s", "temp_c"])
        else:
            rows = conn.execute("SELECT id, station_id, kind, severity, status, part, message, suggested_action, created_at, resolved_at FROM alerts ORDER BY id DESC LIMIT 1000").fetchall()
            writer.writerow(["id", "station_id", "kind", "severity", "status", "part", "message", "suggested_action", "created_at", "resolved_at"])
        for r in rows:
            writer.writerow(list(r))
    return buf.getvalue()

