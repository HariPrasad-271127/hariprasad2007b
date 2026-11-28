"""Flask application entry point and REST/SSE routes for RenewGrid Monitor."""
import io
import json
import os
import secrets
import time
from functools import wraps

from flask import Flask, Response, jsonify, request, send_from_directory
from flask_cors import CORS

from core import (
    check_rate_limit,
    export_csv,
    get_daily_report,
    get_forecast_summary,
    get_overview_summary,
    get_stations_summary,
    get_suitability_summary,
    ingest_readings,
)
from db import get_conn, init_db, utc_now_iso
from engine import CFG, grade_cell
from sim import inject_fault, seed_if_empty, start_simulator

# Optional QR image support
try:
    import qrcode
    HAS_QRCODE = True
except ImportError:
    HAS_QRCODE = False


def create_app(db_path: str | None = None, enable_sim: bool | None = None) -> Flask:
    """Application factory for RenewGrid Monitor."""
    app = Flask(__name__, static_folder="static", static_url_path="/static")
    CORS(app)

    admin_token = os.environ.get("ADMIN_TOKEN")
    if not admin_token:
        admin_token = secrets.token_urlsafe(24)
        print(f"[RenewGrid] ADMIN_TOKEN not set; generated startup token: {admin_token}")
    app.config["ADMIN_TOKEN"] = admin_token
    app.config["DB_PATH"] = db_path

    init_db(db_path)
    seed_if_empty(db_path)

    should_sim = enable_sim if enable_sim is not None else (os.environ.get("SIMULATE", "0") == "1")
    if should_sim:
        start_simulator(db_path)

    # ------------------------------------------------------------------
    # Auth Decorators & Error Handlers
    # ------------------------------------------------------------------
    def require_admin(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            tok = request.headers.get("X-Admin-Token", "")
            if not secrets.compare_digest(tok, app.config["ADMIN_TOKEN"]):
                return jsonify({"error": "Unauthorized: valid X-Admin-Token required."}), 401
            return fn(*args, **kwargs)
        return wrapper

    @app.errorhandler(400)
    @app.errorhandler(404)
    @app.errorhandler(405)
    @app.errorhandler(500)
    def json_error(err):
        code = getattr(err, "code", 500)
        return jsonify({"error": getattr(err, "description", str(err))}), code

    # ------------------------------------------------------------------
    # Frontend Root
    # ------------------------------------------------------------------
    @app.route("/")
    def index():
        static_index = os.path.join(app.static_folder, "index.html")
        if os.path.exists(static_index):
            return send_from_directory(app.static_folder, "index.html")
        return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "index.html")

    # ------------------------------------------------------------------
    # 1. Device Ingest
    # ------------------------------------------------------------------
    @app.route("/api/ingest", methods=["POST"])
    def api_ingest():
        api_key = request.headers.get("X-API-Key", "").strip()
        if not api_key:
            return jsonify({"error": "Missing X-API-Key header."}), 401

        with get_conn(db_path) as conn:
            st = conn.execute("SELECT * FROM stations WHERE api_key = ?", (api_key,)).fetchone()
        if not st:
            return jsonify({"error": "Invalid station API key."}), 403

        payload = request.get_json(silent=True)
        if payload is None:
            return jsonify({"error": "Invalid or missing JSON body."}), 400

        try:
            res = ingest_readings(dict(st), payload, db_path=db_path)
            return jsonify({"status": "ok", "station_id": st["id"], **res}), 201
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    # ------------------------------------------------------------------
    # 2. Stations, Overview, Readings & SSE Stream
    # ------------------------------------------------------------------
    @app.route("/api/stations", methods=["GET"])
    def api_get_stations():
        return jsonify(get_stations_summary(db_path))

    @app.route("/api/stations", methods=["POST"])
    @require_admin
    def api_create_station():
        data = request.get_json(silent=True) or {}
        for req in ("id", "name", "source_type", "location", "capacity_kw"):
            if req not in data:
                return jsonify({"error": f"Missing required field '{req}'."}), 400
        api_key = data.get("api_key") or f"dev_{secrets.token_hex(12)}"
        try:
            cap = float(data["capacity_kw"])
        except (TypeError, ValueError):
            return jsonify({"error": "capacity_kw must be numeric."}), 400

        with get_conn(db_path) as conn:
            conn.execute(
                "INSERT INTO stations (id, name, source_type, location, capacity_kw, api_key, lat, lon, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (data["id"], data["name"], data["source_type"], data["location"], cap, api_key, float(data.get("lat", 0)), float(data.get("lon", 0)), utc_now_iso()),
            )
        return jsonify({"id": data["id"], "api_key": api_key, "status": "created"}), 201

    @app.route("/api/overview", methods=["GET"])
    def api_overview():
        return jsonify(get_overview_summary(db_path))

    @app.route("/api/readings", methods=["GET"])
    def api_readings():
        station = request.args.get("station")
        ts_from = request.args.get("from")
        ts_to = request.args.get("to")
        limit = min(1000, max(1, request.args.get("limit", default=100, type=int)))

        clauses, params = [], []
        if station:
            clauses.append("station_id = ?")
            params.append(station)
        if ts_from:
            clauses.append("timestamp >= ?")
            params.append(ts_from)
        if ts_to:
            clauses.append("timestamp <= ?")
            params.append(ts_to)

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM readings {where} ORDER BY timestamp DESC, id DESC LIMIT ?"
        params.append(limit)
        with get_conn(db_path) as conn:
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        return jsonify(rows)

    @app.route("/api/stream", methods=["GET"])
    def api_stream():
        def event_gen():
            while True:
                snapshot = {
                    "overview": get_overview_summary(db_path),
                    "stations": get_stations_summary(db_path),
                }
                yield f"data: {json.dumps(snapshot)}\n\n"
                time.sleep(2)

        return Response(event_gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------------
    # 3. Alerts (List, Ack, Resolve)
    # ------------------------------------------------------------------
    @app.route("/api/alerts", methods=["GET"])
    def api_alerts():
        status = request.args.get("status")
        severity = request.args.get("severity")
        station = request.args.get("station")
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if severity:
            clauses.append("severity = ?")
            params.append(severity)
        if station:
            clauses.append("station_id = ?")
            params.append(station)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with get_conn(db_path) as conn:
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM alerts {where} ORDER BY id DESC LIMIT 200", params).fetchall()]
        return jsonify(rows)

    @app.route("/api/alerts/<int:alert_id>/ack", methods=["POST"])
    @require_admin
    def api_ack_alert(alert_id: int):
        with get_conn(db_path) as conn:
            cur = conn.execute("UPDATE alerts SET status = 'acknowledged', acknowledged_at = ? WHERE id = ? AND status = 'open'", (utc_now_iso(), alert_id))
            if cur.rowcount == 0:
                return jsonify({"error": "Open alert not found."}), 404
        return jsonify({"id": alert_id, "status": "acknowledged"})

    @app.route("/api/alerts/<int:alert_id>/resolve", methods=["POST"])
    @require_admin
    def api_resolve_alert(alert_id: int):
        with get_conn(db_path) as conn:
            cur = conn.execute("UPDATE alerts SET status = 'resolved', resolved_at = ? WHERE id = ? AND status != 'resolved'", (utc_now_iso(), alert_id))
            if cur.rowcount == 0:
                return jsonify({"error": "Unresolved alert not found."}), 404
        return jsonify({"id": alert_id, "status": "resolved"})

    # ------------------------------------------------------------------
    # 4. Suitability & Forecast
    # ------------------------------------------------------------------
    @app.route("/api/suitability", methods=["GET"])
    def api_suitability():
        overrides = {
            "cloud_cover": request.args.get("cloud_cover", type=float),
            "wind_ms": request.args.get("wind_ms", type=float),
            "water_level_pct": request.args.get("water_level_pct", type=float),
            "fuel_pct": request.args.get("fuel_pct", type=float),
        }
        return jsonify(get_suitability_summary(overrides, db_path))

    @app.route("/api/forecast", methods=["GET"])
    def api_forecast():
        hours = min(24, max(1, request.args.get("hours", default=6, type=int)))
        return jsonify(get_forecast_summary(hours, db_path))

    # ------------------------------------------------------------------
    # 5. Battery Grading, Cells CRUD, History, Passport & QR
    # ------------------------------------------------------------------
    @app.route("/api/grade", methods=["POST"])
    def api_grade():
        d = request.get_json(silent=True) or {}
        try:
            v = float(d["voltage_v"])
            r = float(d["resistance_mohm"])
            cap = float(d["capacity_pct"])
            t = float(d["temp_c"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "Provide numeric voltage_v, resistance_mohm, capacity_pct, temp_c."}), 400
        grade, failed = grade_cell(v, r, cap, t)
        return jsonify({"grade": grade, "failed_rules": failed, "thresholds": CFG["cell_grading"]})

    @app.route("/api/cells", methods=["GET"])
    def api_list_cells():
        with get_conn(db_path) as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM cells ORDER BY id").fetchall()]
        return jsonify(rows)

    @app.route("/api/cells", methods=["POST"])
    @require_admin
    def api_create_cell():
        d = request.get_json(silent=True) or {}
        try:
            cid = str(d["id"])
            v, r, cap, t = float(d["voltage_v"]), float(d["resistance_mohm"]), float(d["capacity_pct"]), float(d["temp_c"])
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "Provide id, voltage_v, resistance_mohm, capacity_pct, temp_c."}), 400

        grade, failed = grade_cell(v, r, cap, t)
        reason = "All Good thresholds met" if not failed else "; ".join(failed)
        now = utc_now_iso()
        with get_conn(db_path) as conn:
            conn.execute(
                """INSERT INTO cells (id, voltage_v, resistance_mohm, capacity_pct, temp_c, nominal_kwh, soc_pct, grade, grade_reason, location, station_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (cid, v, r, cap, t, float(d.get("nominal_kwh", 10.0)), float(d.get("soc_pct", 80.0)), grade, reason, d.get("location", "Main Bank"), d.get("station_id"), now),
            )
            conn.execute(
                "INSERT INTO cell_history (cell_id, timestamp, voltage_v, resistance_mohm, capacity_pct, temp_c, soc_pct) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cid, now, v, r, cap, t, float(d.get("soc_pct", 80.0))),
            )
        return jsonify({"id": cid, "grade": grade, "failed_rules": failed}), 201

    @app.route("/api/cells/<cell_id>", methods=["GET", "PUT", "DELETE"])
    def api_cell_detail(cell_id: str):
        if request.method == "GET":
            with get_conn(db_path) as conn:
                row = conn.execute("SELECT * FROM cells WHERE id = ?", (cell_id,)).fetchone()
            return (jsonify(dict(row)), 200) if row else (jsonify({"error": "Cell not found."}), 404)

        tok = request.headers.get("X-Admin-Token", "")
        if not secrets.compare_digest(tok, app.config["ADMIN_TOKEN"]):
            return jsonify({"error": "Unauthorized."}), 401

        if request.method == "DELETE":
            with get_conn(db_path) as conn:
                cur = conn.execute("DELETE FROM cells WHERE id = ?", (cell_id,))
            return (jsonify({"deleted": cell_id}), 200) if cur.rowcount else (jsonify({"error": "Cell not found."}), 404)

        d = request.get_json(silent=True) or {}
        with get_conn(db_path) as conn:
            existing = conn.execute("SELECT * FROM cells WHERE id = ?", (cell_id,)).fetchone()
            if not existing:
                return jsonify({"error": "Cell not found."}), 404
            v = float(d.get("voltage_v", existing["voltage_v"]))
            r = float(d.get("resistance_mohm", existing["resistance_mohm"]))
            cap = float(d.get("capacity_pct", existing["capacity_pct"]))
            t = float(d.get("temp_c", existing["temp_c"]))
            soc = float(d.get("soc_pct", existing["soc_pct"]))
            grade, failed = grade_cell(v, r, cap, t)
            reason = "All Good thresholds met" if not failed else "; ".join(failed)
            conn.execute(
                "UPDATE cells SET voltage_v=?, resistance_mohm=?, capacity_pct=?, temp_c=?, soc_pct=?, grade=?, grade_reason=?, location=? WHERE id=?",
                (v, r, cap, t, soc, grade, reason, d.get("location", existing["location"]), cell_id),
            )
        return jsonify({"id": cell_id, "grade": grade, "failed_rules": failed})

    @app.route("/api/cells/<cell_id>/history", methods=["POST"])
    @require_admin
    def api_add_cell_history(cell_id: str):
        d = request.get_json(silent=True) or {}
        with get_conn(db_path) as conn:
            if not conn.execute("SELECT 1 FROM cells WHERE id = ?", (cell_id,)).fetchone():
                return jsonify({"error": "Cell not found."}), 404
            conn.execute(
                "INSERT INTO cell_history (cell_id, timestamp, voltage_v, resistance_mohm, capacity_pct, temp_c, soc_pct) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cell_id, utc_now_iso(), float(d["voltage_v"]), float(d["resistance_mohm"]), float(d["capacity_pct"]), float(d["temp_c"]), float(d.get("soc_pct", 80.0))),
            )
        return jsonify({"status": "recorded"}), 201

    @app.route("/api/cells/<cell_id>/passport", methods=["GET"])
    def api_cell_passport(cell_id: str):
        with get_conn(db_path) as conn:
            cell = conn.execute("SELECT * FROM cells WHERE id = ?", (cell_id,)).fetchone()
            if not cell:
                return jsonify({"error": "Cell not found."}), 404
            hist = [dict(h) for h in conn.execute("SELECT * FROM cell_history WHERE cell_id = ? ORDER BY timestamp ASC", (cell_id,)).fetchall()]
        return jsonify({"cell": dict(cell), "history": hist})

    @app.route("/api/cells/<cell_id>/qr", methods=["GET"])
    def api_cell_qr(cell_id: str):
        if not HAS_QRCODE:
            return jsonify({"error": "Optional 'qrcode' package not installed on server."}), 501
        img = qrcode.make(f"{request.host_url}#cell-{cell_id}")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return Response(buf.getvalue(), mimetype="image/png")

    # ------------------------------------------------------------------
    # 6. Marketplace, Enquiries, Centres & Dropoffs
    # ------------------------------------------------------------------
    @app.route("/api/listings", methods=["GET"])
    def api_list_listings():
        q = (request.args.get("q") or "").strip().lower()
        grade = request.args.get("grade")
        sort = request.args.get("sort", "price_asc")
        clauses, params = ["grade != 'Trash'"], []
        if grade and grade != "all":
            clauses.append("grade = ?")
            params.append(grade)
        if q:
            clauses.append("(LOWER(title) LIKE ? OR LOWER(id) LIKE ?)")
            params.extend([f"%{q}%", f"%{q}%"])
        order = {"price_asc": "price_inr ASC", "price_desc": "price_inr DESC", "life_desc": "expected_cycles DESC"}.get(sort, "price_inr ASC")
        with get_conn(db_path) as conn:
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM listings WHERE {' AND '.join(clauses)} ORDER BY {order}", params).fetchall()]
        return jsonify(rows)

    @app.route("/api/listings", methods=["POST"])
    @require_admin
    def api_create_listing():
        d = request.get_json(silent=True) or {}
        if d.get("grade") == "Trash":
            return jsonify({"error": "Trash cells cannot be listed; they must go to recycling."}), 400
        with get_conn(db_path) as conn:
            conn.execute(
                "INSERT INTO listings (id, cell_id, title, grade, expected_cycles, price_inr, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'available', ?)",
                (d["id"], d.get("cell_id"), d["title"], d["grade"], int(d["expected_cycles"]), float(d["price_inr"]), utc_now_iso()),
            )
        return jsonify({"id": d["id"], "status": "listed"}), 201

    @app.route("/api/enquiries", methods=["POST"])
    def api_create_enquiry():
        if not check_rate_limit(request.remote_addr or "unknown"):
            return jsonify({"error": "Rate limit exceeded. Try again in a minute."}), 429
        d = request.get_json(silent=True) or {}
        if not d.get("listing_id") or not d.get("name") or not d.get("contact"):
            return jsonify({"error": "Provide listing_id, name, and contact."}), 400
        with get_conn(db_path) as conn:
            conn.execute(
                "INSERT INTO enquiries (listing_id, name, contact, message, created_at) VALUES (?, ?, ?, ?, ?)",
                (d["listing_id"], d["name"], d["contact"], d.get("message", ""), utc_now_iso()),
            )
        return jsonify({"status": "submitted"}), 201

    @app.route("/api/centres", methods=["GET"])
    def api_centres():
        with get_conn(db_path) as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM centres ORDER BY id").fetchall()]
        return jsonify(rows)

    @app.route("/api/dropoffs", methods=["POST"])
    def api_dropoffs():
        if not check_rate_limit(request.remote_addr or "unknown"):
            return jsonify({"error": "Rate limit exceeded. Try again in a minute."}), 429
        d = request.get_json(silent=True) or {}
        if not d.get("name") or not d.get("contact") or not d.get("centre_name"):
            return jsonify({"error": "Provide name, contact, cell_count, and centre_name."}), 400
        with get_conn(db_path) as conn:
            conn.execute(
                "INSERT INTO dropoffs (name, contact, cell_count, centre_name, preferred_date, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (d["name"], d["contact"], int(d.get("cell_count", 1)), d["centre_name"], d.get("preferred_date", ""), utc_now_iso()),
            )
        return jsonify({"status": "submitted"}), 201

    # ------------------------------------------------------------------
    # 7. Reports, CSV Exports & Simulator Fault Injection
    # ------------------------------------------------------------------
    @app.route("/api/report/daily", methods=["GET"])
    def api_daily_report():
        return jsonify(get_daily_report(db_path))

    @app.route("/api/export/readings.csv", methods=["GET"])
    def api_export_readings():
        return Response(export_csv("readings", db_path), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=readings.csv"})

    @app.route("/api/export/alerts.csv", methods=["GET"])
    def api_export_alerts():
        return Response(export_csv("alerts", db_path), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=alerts.csv"})

    @app.route("/api/sim/fault", methods=["POST"])
    @require_admin
    def api_sim_fault():
        d = request.get_json(silent=True) or {}
        sid = d.get("station_id")
        if not sid:
            return jsonify({"error": "Provide station_id."}), 400
        mins = float(d.get("minutes", 2.0))
        until = inject_fault(sid, mins)
        return jsonify({"status": "fault_injected", "station_id": sid, "until": until})

    return app


app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, threaded=True)

