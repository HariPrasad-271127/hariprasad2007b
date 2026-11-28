/*
 * RenewGrid Monitor — ESP32 Edge Telemetry Example
 * Reads sensors, syncs UTC time via NTP, buffers up to 50 readings
 * when WiFi is offline, and flushes them as a single batch to POST /api/ingest.
 */
#include <WiFi.h>
#include <HTTPClient.h>
#include <time.h>

const char* WIFI_SSID   = "YOUR_WIFI_SSID";
const char* WIFI_PASS   = "YOUR_WIFI_PASSWORD";
const char* INGEST_URL  = "http://YOUR_SERVER_IP:5000/api/ingest";
const char* API_KEY     = "YOUR_STATION_API_KEY";

const char* NTP_SERVER  = "pool.ntp.org";
const int MAX_BUFFER    = 50;

struct Reading {
  char timestamp[25];
  float voltage_v;
  float current_a;
  float sunlight_wm2;
  float power_kw;
};

Reading buffer[MAX_BUFFER];
int bufCount = 0;

void getIsoTimestamp(char* out, size_t len) {
  struct tm timeinfo;
  if (getLocalTime(&timeinfo, 2000)) {
    strftime(out, len, "%Y-%m-%dT%H:%M:%SZ", &timeinfo);
  } else {
    snprintf(out, len, ""); // Server assigns timestamp if empty
  }
}

Reading readSensors() {
  Reading r;
  getIsoTimestamp(r.timestamp, sizeof(r.timestamp));
  // Replace analogRead() scaling with your calibrated sensor formulas
  r.voltage_v    = 380.0 + (analogRead(34) / 4095.0) * 20.0;
  r.current_a    = 100.0 + (analogRead(35) / 4095.0) * 20.0;
  r.sunlight_wm2 = (analogRead(32) / 4095.0) * 1000.0;
  r.power_kw     = (r.voltage_v * r.current_a) / 1000.0;
  return r;
}

bool sendBatch() {
  if (WiFi.status() != WL_CONNECTED || bufCount == 0) return false;

  HTTPClient http;
  http.begin(INGEST_URL);
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-API-Key", API_KEY);

  String json = "[";
  for (int i = 0; i < bufCount; i++) {
    if (i > 0) json += ",";
    json += "{";
    if (strlen(buffer[i].timestamp) > 0) {
      json += "\"timestamp\":\"" + String(buffer[i].timestamp) + "\",";
    }
    json += "\"voltage_v\":" + String(buffer[i].voltage_v, 2) + ",";
    json += "\"current_a\":" + String(buffer[i].current_a, 2) + ",";
    json += "\"sunlight_wm2\":" + String(buffer[i].sunlight_wm2, 1) + ",";
    json += "\"power_kw\":" + String(buffer[i].power_kw, 2);
    json += "}";
  }
  json += "]";

  int code = http.POST(json);
  http.end();
  if (code >= 200 && code < 300) {
    bufCount = 0;
    return true;
  }
  return false;
}

void setup() {
  Serial.begin(115200);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  configTime(0, 0, NTP_SERVER);
}

void loop() {
  Reading r = readSensors();
  if (bufCount < MAX_BUFFER) {
    buffer[bufCount++] = r;
  } else {
    // Shift oldest out if buffer full
    for (int i = 1; i < MAX_BUFFER; i++) buffer[i - 1] = buffer[i];
    buffer[MAX_BUFFER - 1] = r;
  }

  if (WiFi.status() == WL_CONNECTED) {
    sendBatch();
  }
  delay(2000);
}

