"""Smoke tests for RenewGrid Monitor using Flask's test client and an isolated SQLite DB."""
import os
import tempfile
import unittest

from app import create_app


class RenewGridSmokeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        os.environ["ADMIN_TOKEN"] = "test-admin-secret"
        self.app = create_app(db_path=self.tmp.name, enable_sim=False)
        self.client = self.app.test_client()
        self.admin_headers = {"X-Admin-Token": "test-admin-secret"}

    def tearDown(self):
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass

    def test_end_to_end_smoke(self):
        # 1. Create a new solar station
        res = self.client.post(
            "/api/stations",
            headers=self.admin_headers,
            json={
                "id": "test-solar",
                "name": "Test Solar Station",
                "source_type": "solar",
                "location": "Chennai",
                "capacity_kw": 50.0,
            },
        )
        self.assertEqual(res.status_code, 201, res.get_json())
        dev_key = res.get_json()["api_key"]
        dev_headers = {"X-API-Key": dev_key}

        # 2. Send 3 consecutive low readings (<50% of expected 45 kW at 900 W/m2)
        for idx in range(3):
            r = self.client.post(
                "/api/ingest",
                headers=dev_headers,
                json={
                    "timestamp": f"2026-11-28T10:00:0{idx}Z",
                    "sunlight_wm2": 900.0,
                    "voltage_v": 370.0,
                    "current_a": 40.0,
                    "power_kw": 15.0,
                },
            )
            self.assertEqual(r.status_code, 201, r.get_json())

        # Verify an open critical alert was created
        alerts = self.client.get("/api/alerts?station=test-solar&status=open").get_json()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["severity"], "critical")

        # 3. Send a good reading (>80% expected) and verify alert auto-resolves
        r_good = self.client.post(
            "/api/ingest",
            headers=dev_headers,
            json={
                "timestamp": "2026-11-28T10:00:10Z",
                "sunlight_wm2": 900.0,
                "voltage_v": 390.0,
                "current_a": 110.0,
                "power_kw": 42.0,
            },
        )
        self.assertEqual(r_good.status_code, 201)
        open_after = self.client.get("/api/alerts?station=test-solar&status=open").get_json()
        self.assertEqual(len(open_after), 0)
        resolved = self.client.get("/api/alerts?station=test-solar&status=resolved").get_json()
        self.assertEqual(len(resolved), 1)

        # 4. Grade three sample cells (Good, Medium, Trash)
        g1 = self.client.post("/api/grade", json={"voltage_v": 3.75, "resistance_mohm": 40, "capacity_pct": 88, "temp_c": 24}).get_json()
        g2 = self.client.post("/api/grade", json={"voltage_v": 3.45, "resistance_mohm": 90, "capacity_pct": 62, "temp_c": 30}).get_json()
        g3 = self.client.post("/api/grade", json={"voltage_v": 2.90, "resistance_mohm": 210, "capacity_pct": 35, "temp_c": 45}).get_json()
        self.assertEqual(g1["grade"], "Good")
        self.assertEqual(g2["grade"], "Medium")
        self.assertEqual(g3["grade"], "Trash")

        # 5. Call suitability and forecast
        suit = self.client.get("/api/suitability?cloud_cover=10&wind_ms=10").get_json()
        self.assertGreaterEqual(len(suit), 4)
        fc = self.client.get("/api/forecast?hours=6").get_json()
        self.assertEqual(fc["hours"], 6)
        self.assertEqual(len(fc["forecast"]), 6)


if __name__ == "__main__":
    unittest.main(verbosity=2)

