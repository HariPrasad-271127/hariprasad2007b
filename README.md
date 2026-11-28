# RenewGrid Monitor — Backend

Flask + SQLite (WAL mode) backend for **RenewGrid Monitor** (solar, wind, hydro, biomass monitoring + second-life Li-ion battery storage).

## Project Structure

- `app.py` — Flask routes, CORS, SSE stream, admin auth, JSON error handlers
- `core.py` — Validation, ingest, fault engine, watchdog, battery bank, marketplace, CSV/reports
- `engine.py` — Pure rule functions and central `CFG` threshold dictionary
- `db.py` — SQLite WAL-mode helpers, schema, 30-day retention pruning
- `sim.py` — Seed data and background realistic simulator (`SIMULATE=1`)
- `test_smoke.py` — Automated Flask test-client smoke suite
- `esp32_example.ino` — ESP32 sketch with NTP timestamps and 50-reading offline batch buffer
- `static/index.html` — Frontend SPA served from `/`

## Local Setup

```bash
pip install -r requirements.txt
# Run with live simulated stations:
SIMULATE=1 ADMIN_TOKEN=my-secret python app.py
```

On Windows PowerShell:
```powershell
$env:SIMULATE="1"; $env:ADMIN_TOKEN="my-secret"; python app.py
```

Run tests:
```bash
python test_smoke.py
```

## Example `curl` Commands

```bash
# 1. Overview
curl http://localhost:5000/api/overview

# 2. Stations
curl http://localhost:5000/api/stations

# 3. Create a station (admin)
curl -X POST http://localhost:5000/api/stations \
  -H "Content-Type: application/json" \
  -H "X-Admin-Token: my-secret" \
  -d '{"id":"solar-2","name":"Solar Beta","source_type":"solar","location":"Madurai","capacity_kw":40}'

# 4. Ingest a reading (device API key)
curl -X POST http://localhost:5000/api/ingest \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <station_api_key>" \
  -d '{"sunlight_wm2":850,"voltage_v":385,"current_a":95,"power_kw":36.5}'

# 5. Grade a second-life cell
curl -X POST http://localhost:5000/api/grade \
  -H "Content-Type: application/json" \
  -d '{"voltage_v":3.72,"resistance_mohm":45,"capacity_pct":84,"temp_c":25}'

# 6. Suitability with What-If overrides
curl "http://localhost:5000/api/suitability?cloud_cover=40&wind_ms=9.5"

# 7. 6-Hour Forecast
curl "http://localhost:5000/api/forecast?hours=6"

# 8. Inject demo fault (admin)
curl -X POST http://localhost:5000/api/sim/fault \
  -H "Content-Type: application/json" \
  -H "X-Admin-Token: my-secret" \
  -d '{"station_id":"solar-1","minutes":2}'
```

