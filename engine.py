"""Pure rule functions and central CFG threshold dictionary for RenewGrid Monitor."""
import math
from datetime import datetime, timezone

# ==============================================================================
# CENTRAL CONFIGURATION (All thresholds, curves, and assumptions live here)
# ==============================================================================
CFG = {
    "retention_days": 30,
    "watchdog_offline_sec": 30,

    # Assumption: Indian grid average emission factor (~0.82 kg CO2 per kWh)
    "co2_kg_per_kwh_assumption": 0.82,

    # Fault detection thresholds
    "fault": {
        "min_expected_capacity_ratio": 0.05,  # Ignore performance faults when expected < 5% capacity
        "consecutive_low_readings": 3,        # Flag fault after 3 consecutive low readings
        "warning_ratio": 0.70,                # < 70% expected => Warning
        "critical_ratio": 0.50,               # < 50% expected => Critical
        "recovery_ratio": 0.80,               # > 80% expected => Auto-resolve
    },

    # Expected power curves
    "solar_ref_wm2": 1000.0,
    "wind_curve": {
        "cut_in_ms": 3.0,
        "rated_ms": 12.0,
        "cut_out_ms": 25.0,
    },
    "hydro_ref_flow_m3s": 1.5,

    # Sane physical sensor ranges (outside => range alert)
    "sensor_ranges": {
        "power_kw": (0.0, 5000.0),
        "voltage_v": (0.0, 1500.0),
        "current_a": (0.0, 2000.0),
        "sunlight_wm2": (0.0, 1400.0),
        "wind_ms": (0.0, 60.0),
        "rpm": (0.0, 2000.0),
        "flow_m3s": (0.0, 200.0),
        "water_level_pct": (0.0, 100.0),
        "temp_c": (-30.0, 900.0),
        "fuel_pct": (0.0, 100.0),
    },

    # Suitability labels
    "suitability": {
        "good_min": 65,
        "limited_min": 35,
    },

    # Second-life Li-ion cell grading thresholds
    # NOTE: Placeholder rule engine — replace `grade_cell()` with a trained ML model later.
    "cell_grading": {
        "good": {
            "min_voltage_v": 3.60,
            "max_resistance_mohm": 60.0,
            "min_capacity_pct": 75.0,
            "max_temp_c": 32.0,
        },
        "medium": {
            "min_voltage_v": 3.20,
            "max_resistance_mohm": 120.0,
            "min_capacity_pct": 50.0,
            "max_temp_c": 40.0,
        },
    },

    # Evening-peak demand curve (kW) indexed by hour of day (0..23)
    "demand_curve_kw": [
        85, 80, 75, 72, 75, 85,
        105, 120, 130, 135, 138, 140,
        135, 130, 132, 138, 148, 165,
        185, 195, 190, 170, 140, 110,
    ],
}


def compute_expected_kw(source_type: str, capacity_kw: float, r: dict) -> float:
    """Compute expected power output (kW) from current environmental/fuel conditions."""
    st = source_type.lower()
    if st == "solar":
        wm2 = float(r.get("sunlight_wm2") or 0.0)
        ratio = max(0.0, min(1.1, wm2 / CFG["solar_ref_wm2"]))
        return round(capacity_kw * ratio, 3)

    if st == "wind":
        v = float(r.get("wind_ms") or 0.0)
        wc = CFG["wind_curve"]
        if v < wc["cut_in_ms"] or v > wc["cut_out_ms"]:
            return 0.0
        if v >= wc["rated_ms"]:
            return round(capacity_kw, 3)
        # Cubic ramp between cut-in and rated wind speed
        ratio = ((v - wc["cut_in_ms"]) / (wc["rated_ms"] - wc["cut_in_ms"])) ** 3
        return round(capacity_kw * max(0.0, min(1.0, ratio)), 3)

    if st == "hydro":
        flow = float(r.get("flow_m3s") or 0.0)
        lvl = float(r.get("water_level_pct") if r.get("water_level_pct") is not None else 80.0)
        ratio = min(1.0, (flow / CFG["hydro_ref_flow_m3s"]) * (0.5 + 0.5 * (lvl / 100.0)))
        return round(capacity_kw * max(0.0, ratio), 3)

    if st == "biomass":
        fuel = float(r.get("fuel_pct") or 0.0)
        ratio = max(0.0, min(1.0, fuel / 100.0))
        return round(capacity_kw * ratio, 3)

    return round(capacity_kw * 0.8, 3)


def diagnose_fault_part(source_type: str, r: dict) -> tuple[str, str]:
    """Identify the likely failing subsystem and suggested maintenance action."""
    st = source_type.lower()
    if st == "solar":
        v = r.get("voltage_v")
        a = r.get("current_a")
        if v is not None and v < 200:
            return "Panel String", "Check PV string wiring, MC4 connectors, and bypass diodes for open circuit."
        if a is not None and a < 15:
            return "Inverter", "Inspect inverter MPPT tracker, DC isolator, and AC grid sync."
        return "Inverter / PV Array", "Inspect inverter fault codes and check panels for heavy shading or soiling."

    if st == "wind":
        rpm = r.get("rpm")
        wind = r.get("wind_ms")
        if wind is not None and wind >= 5.0 and rpm is not None and rpm < 80:
            return "Rotor / Pitch Brake", "Inspect hydraulic pitch actuator and verify rotor brake is disengaged."
        return "Generator", "Check generator stator windings, slip rings, and gearbox coupling."

    if st == "hydro":
        flow = r.get("flow_m3s")
        lvl = r.get("water_level_pct")
        if (flow is not None and flow < 0.4) or (lvl is not None and lvl < 25):
            return "Intake", "Clear intake trash rack and inspect penstock gate valve."
        return "Turbine", "Inspect turbine runner blades, wicket gates, and bearing temperatures."

    if st == "biomass":
        fuel = r.get("fuel_pct")
        temp = r.get("temp_c")
        if fuel is not None and fuel < 20:
            return "Fuel Feed", "Inspect screw auger feeder for jamming and refill biomass hopper."
        if temp is not None and (temp < 200 or temp > 450):
            return "Furnace", "Check primary air blower, grate ash buildup, and combustion thermocouple."
        return "Fuel Feed / Furnace", "Inspect fuel moisture content and furnace draft fan."

    return "Power Stage", "Perform on-site electrical inspection."


def check_sensor_ranges(r: dict) -> list[dict]:
    """Return any sensor fields whose values fall outside sane physical bounds."""
    violations = []
    for field, (lo, hi) in CFG["sensor_ranges"].items():
        val = r.get(field)
        if val is not None and (val < lo or val > hi):
            violations.append({"field": field, "value": val, "min": lo, "max": hi})
    return violations


def grade_cell(voltage_v: float, resistance_mohm: float, capacity_pct: float, temp_c: float) -> tuple[str, list[str]]:
    """
    Stateless second-life Li-ion cell grading.
    NOTE: Replace this rule-based logic with a trained ML model (e.g. joblib/ONNX) when available.
    """
    g = CFG["cell_grading"]["good"]
    m = CFG["cell_grading"]["medium"]
    failed_trash = []
    failed_med = []

    if voltage_v < m["min_voltage_v"]:
        failed_trash.append(f"voltage_v ({voltage_v}V) < {m['min_voltage_v']}V")
    elif voltage_v < g["min_voltage_v"]:
        failed_med.append(f"voltage_v ({voltage_v}V) < {g['min_voltage_v']}V")

    if resistance_mohm > m["max_resistance_mohm"]:
        failed_trash.append(f"resistance_mohm ({resistance_mohm}mΩ) > {m['max_resistance_mohm']}mΩ")
    elif resistance_mohm > g["max_resistance_mohm"]:
        failed_med.append(f"resistance_mohm ({resistance_mohm}mΩ) > {g['max_resistance_mohm']}mΩ")

    if capacity_pct < m["min_capacity_pct"]:
        failed_trash.append(f"capacity_pct ({capacity_pct}%) < {m['min_capacity_pct']}%")
    elif capacity_pct < g["min_capacity_pct"]:
        failed_med.append(f"capacity_pct ({capacity_pct}%) < {g['min_capacity_pct']}%")

    if temp_c > m["max_temp_c"]:
        failed_trash.append(f"temp_c ({temp_c}°C) > {m['max_temp_c']}°C")
    elif temp_c > g["max_temp_c"]:
        failed_med.append(f"temp_c ({temp_c}°C) > {g['max_temp_c']}°C")

    if failed_trash:
        return "Trash", failed_trash + failed_med
    if failed_med:
        return "Medium", failed_med
    return "Good", []


def compute_suitability(source_type: str, r: dict) -> dict:
    """Compute 0-100 suitability score, label, and reason for a renewable source."""
    st = source_type.lower()
    if st == "solar":
        wm2 = float(r.get("sunlight_wm2") if r.get("sunlight_wm2") is not None else 750.0)
        score = max(0, min(100, round((wm2 / CFG["solar_ref_wm2"]) * 100)))
        reason = f"Solar irradiance at {wm2:.0f} W/m²."
    elif st == "wind":
        v = float(r.get("wind_ms") if r.get("wind_ms") is not None else 7.5)
        wc = CFG["wind_curve"]
        if v < wc["cut_in_ms"] or v > wc["cut_out_ms"]:
            score = 0
            reason = f"Wind {v:.1f} m/s is outside operating window ({wc['cut_in_ms']}–{wc['cut_out_ms']} m/s)."
        else:
            score = max(0, min(100, round((v / wc["rated_ms"]) * 100)))
            reason = f"Wind speed at {v:.1f} m/s."
    elif st == "hydro":
        lvl = float(r.get("water_level_pct") if r.get("water_level_pct") is not None else 75.0)
        score = max(0, min(100, round(lvl)))
        reason = f"Reservoir water level at {lvl:.0f}%."
    elif st == "biomass":
        fuel = float(r.get("fuel_pct") if r.get("fuel_pct") is not None else 68.0)
        score = max(0, min(100, round(fuel)))
        reason = f"Biomass fuel stock at {fuel:.0f}%."
    else:
        score = 50
        reason = "Default operational baseline."

    if score >= CFG["suitability"]["good_min"]:
        label = "Good"
    elif score >= CFG["suitability"]["limited_min"]:
        label = "Limited"
    else:
        label = "Not suitable"

    return {"source_type": st, "score": score, "label": label, "reason": reason}


def compute_forecast(stations_latest: list[dict], stored_kwh: float, hours: int = 6, start_hour: int | None = None) -> dict:
    """
    Forecast hourly supply vs demand using a solar daytime curve, persistence for
    wind/hydro/biomass, evening-peak demand curve, and battery bank deficit coverage.
    """
    now_hr = start_hour if start_hour is not None else datetime.now(timezone.utc).hour
    battery_kwh = float(stored_kwh)
    hourly = []
    first_shortage_hour = None

    for h in range(hours):
        hr = (now_hr + h) % 24
        # Solar bell curve peaking at 12:00
        solar_factor = max(0.0, math.sin(max(0.0, min(math.pi, (hr - 6) / 12 * math.pi)))) if 6 <= hr <= 18 else 0.0

        supply_kw = 0.0
        for st in stations_latest:
            if st["source_type"] == "solar":
                supply_kw += st["capacity_kw"] * solar_factor * 0.9
            else:
                supply_kw += st["latest_power_kw"]

        demand_kw = float(CFG["demand_curve_kw"][hr])
        net_kw = supply_kw - demand_kw

        if net_kw >= 0:
            battery_kwh = min(80.0, battery_kwh + net_kw * 0.25)
            unmet_kw = 0.0
        else:
            deficit = abs(net_kw)
            covered = min(battery_kwh, deficit)
            battery_kwh -= covered
            unmet_kw = round(deficit - covered, 2)
            if unmet_kw > 0 and first_shortage_hour is None:
                first_shortage_hour = h + 1

        hourly.append({
            "hour_offset": h + 1,
            "hour_of_day": hr,
            "supply_kw": round(supply_kw, 2),
            "demand_kw": round(demand_kw, 2),
            "battery_remaining_kwh": round(battery_kwh, 2),
            "shortage_kw": unmet_kw,
        })

    return {
        "hours": hours,
        "first_shortage_hour": first_shortage_hour,
        "shortage_expected": first_shortage_hour is not None,
        "forecast": hourly,
    }

