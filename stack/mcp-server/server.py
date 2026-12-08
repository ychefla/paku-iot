#!/usr/bin/env python3
"""
Paku MCP server — lets Claude read sensor data and control the heat pump.

Streamable HTTP MCP endpoint, proxied by Caddy at https://{PAKU_DOMAIN}/mcp.
Auth is a shared secret (MCP_TOKEN), accepted either in the path
(/mcp/<token> — claude.ai custom connectors have no header field) or as
"Authorization: Bearer <token>" on /mcp (Claude Code: claude mcp add --header).

Tools:
    get_status      latest reading, alert limits and limit breaches per sensor
    get_history     bucketed time series for one device
    get_heatpump    current heat pump state
    get_ecoflow     latest EcoFlow power station readings (battery, power flows, temperatures)
    get_ecoflow_history  bucketed EcoFlow time series
    set_heatpump    change heat pump settings; every change is announced in Telegram

Data comes from Postgres (read-only session), heat pump commands go over MQTT
exactly like the Telegram bot's (see paku-iot docs/mqtt_schema.md):
    {site}/climate/heatpump/data      latest state (subscribed)
    {site}/climate/heatpump/control   commands (published, never retained)
    {site}/climate/heatpump/result    {"ok": bool, "error": str}

Environment:
    MCP_TOKEN (all MCP requests are rejected while unset)
    PGHOST, PGPORT, PGUSER, PGPASSWORD, PGDATABASE
    MQTT_HOST (default mosquitto), MQTT_PORT (default 1883)
    HEATPUMP_SITES (comma-separated, default honkaranta)
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (optional, change notifications)
"""

import asyncio
import hmac
import json
import logging
import os
import queue
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Optional

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("paku-mcp")

RESULT_TIMEOUT_S = 20
APPLY_WAIT_S = 45      # power on/off takes ~20 s to show up in the data
MAX_HISTORY_HOURS = 24 * 31
MAX_HISTORY_POINTS = 150

MODES = ("HEAT", "DRY", "COOL", "FAN", "AUTO")
FANS = ("AUTO", "QUIET", "1", "2", "3", "4")
VANES = ("AUTO", "1", "2", "3", "4", "5", "SWING")
WIDE_VANES = ("<<", "<", "|", ">", ">>", "<>", "SWING")
MODE_NAMES = {"HEAT": "lämmitys", "COOL": "jäähdytys", "DRY": "kuivaus", "FAN": "puhallus", "AUTO": "auto"}

# command field -> metric name in {site}/climate/heatpump/data
COMMAND_METRICS = {
    "mode": "mode", "temperature": "target_temp_c", "fan": "fan",
    "vane": "vane", "wide_vane": "wide_vane",
}

INSTRUCTIONS = """\
Paku IoT: sensor data and heat pump control for two sites.
- site "paku": a camper van. site "honkaranta": a summer cabin (Finland), with a
  Mitsubishi air-source heat pump ("ILP") controlled over its CN105 port.
- Sensors are RuuviTags named ruuvi_<location> (e.g. ruuvi_indoor, ruuvi_basement,
  ruuvi_outdoor at honkaranta). Times are Europe/Helsinki.
- EcoFlow power station data (battery, solar, power flows): get_ecoflow, get_ecoflow_history.
- get_status is the quick health check: latest values plus any alert limit breaches.
- Only change heat pump settings when the user asks for it. Every change is
  announced in the owner's Telegram chat.
"""


# ---------------------------------------------------------------------
# Pure helpers (unit tested)
# ---------------------------------------------------------------------
def authorize(path: str, authorization: Optional[str], token: str) -> Optional[str]:
    """Return the internal MCP path for an authorized request, else None."""
    if not token:
        return None
    if path in ("/mcp", "/mcp/"):
        if authorization and hmac.compare_digest(authorization, f"Bearer {token}"):
            return "/mcp"
        return None
    if path.startswith("/mcp/"):
        if hmac.compare_digest(path[len("/mcp/"):].rstrip("/"), token):
            return "/mcp"
    return None


def validate_command(power=None, mode=None, temperature=None, fan=None,
                     vane=None, wide_vane=None) -> tuple[Optional[dict], Optional[str]]:
    """Build a control topic command. Returns (command, error)."""
    command: dict = {}
    if power is not None:
        if str(power).upper() not in ("ON", "OFF"):
            return None, "power must be ON or OFF"
        command["power"] = str(power).upper()
    for name, value, options in (("mode", mode, MODES), ("fan", fan, FANS),
                                 ("vane", vane, VANES), ("wide_vane", wide_vane, WIDE_VANES)):
        if value is None:
            continue
        value = str(value).upper()
        if value not in options:
            return None, f"{name} must be one of {', '.join(options)}"
        command[name] = value
    if temperature is not None:
        try:
            temp = float(temperature)
        except (TypeError, ValueError):
            return None, "temperature must be a number"
        if not 16 <= temp <= 31:
            return None, "temperature must be 16..31 °C"
        command["temperature"] = round(temp * 2) / 2
    if not command:
        return None, "nothing to change"
    return command, None


def command_applied(command: dict, data: Optional[dict]) -> bool:
    """True when reported heat pump data shows every setting in the command."""
    metrics = (data or {}).get("metrics") or {}
    if "power" in command and metrics.get("power") != (1 if command["power"] == "ON" else 0):
        return False
    return all(metrics.get(COMMAND_METRICS[k]) == v for k, v in command.items() if k != "power")


def describe_command(command: dict) -> str:
    """Finnish summary for the Telegram notification."""
    parts = []
    if "power" in command:
        parts.append("päälle" if command["power"] == "ON" else "pois")
    if "mode" in command:
        parts.append(f"tila {MODE_NAMES.get(command['mode'], command['mode'])}")
    if "temperature" in command:
        parts.append(f"asetuslämpö {command['temperature']:g} °C".replace(".", ","))
    if "fan" in command:
        parts.append(f"puhallin {command['fan']}")
    if "vane" in command:
        parts.append(f"pystysiivet {command['vane']}")
    if "wide_vane" in command:
        parts.append(f"vaakasiivet {command['wide_vane']}")
    return ", ".join(parts)


def sensor_breaches(row: dict) -> list[dict]:
    """Limit breaches for one alert_sensor_status row (same conditions as the Grafana rules)."""
    checks = (
        ("freeze risk", row.get("temp_avg_60min_c"), row.get("temp_min_c"), "below", "15m"),
        ("high humidity", row.get("humidity_avg_60min_percent"), row.get("humidity_max_percent"), "above", "2h"),
        ("low battery", row.get("battery_avg_24h_v"), row.get("battery_min_v"), "below", "1h"),
        ("no data", row.get("minutes_since_seen"), row.get("nodata_minutes"), "above", "0s"),
    )
    return [_breach(row, alert, value, limit, direction, pending)
            for alert, value, limit, direction, pending in checks
            if _crosses(value, limit, direction)]


def heatpump_breaches(row: dict) -> list[dict]:
    """Limit breaches for one alert_heatpump_status row (same conditions as the Grafana rules)."""
    found = []
    if row.get("connected") == 0:
        found.append(_breach(row, "controller cannot reach heat pump (CN105)", 0, 1, "below", "15m"))
    if _crosses(row.get("minutes_since_seen"), row.get("nodata_minutes"), "above"):
        found.append(_breach(row, "no data", row["minutes_since_seen"], row["nodata_minutes"], "above", "0s"))
    if row.get("power") == 0 and _crosses(row.get("room_temp_c"), row.get("off_temp_min_c"), "below"):
        found.append(_breach(row, "heat pump off and room getting cold",
                             row["room_temp_c"], row["off_temp_min_c"], "below", "30m"))
    return found


def _crosses(value, limit, direction: str) -> bool:
    if value is None or limit is None:
        return False
    return float(value) < float(limit) if direction == "below" else float(value) > float(limit)


def _breach(row: dict, alert: str, value, limit, direction: str, pending: str) -> dict:
    return {
        "site_id": row.get("site_id"), "device_id": row.get("device_id"), "alert": alert,
        "value": round(float(value), 2), "limit": float(limit), "direction": direction,
        "grafana_fires_after": pending,
    }


def bucket_minutes(hours: float) -> int:
    """Bucket size that keeps a history query at most MAX_HISTORY_POINTS points."""
    return max(5, -(-int(hours * 60) // MAX_HISTORY_POINTS))


def jsonable(value: Any) -> Any:
    """Make DB rows JSON friendly: ISO timestamps, rounded floats."""
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        return round(value, 2)
    return value


# ---------------------------------------------------------------------
# Postgres (read-only)
# ---------------------------------------------------------------------
STATUS_SQL = """
WITH latest AS (
    SELECT DISTINCT ON (site_id, device_id) site_id, device_id, location, ts, metrics
    FROM measurements
    WHERE system = 'sensors'
      AND ts > now() - interval '14 days'
      AND (%(site)s::text IS NULL OR site_id = %(site)s)
    ORDER BY site_id, device_id, ts DESC
)
SELECT l.site_id, l.device_id, l.location, l.ts AS last_seen, l.metrics AS latest,
       s.minutes_since_seen,
       s.temp_c AS temp_avg_60min_c,
       s.humidity_percent AS humidity_avg_60min_percent,
       s.battery_v AS battery_avg_24h_v,
       s.temp_min_c, s.humidity_max_percent, s.battery_min_v, s.nodata_minutes
FROM latest l
JOIN alert_sensor_status s USING (site_id, device_id)
ORDER BY l.site_id, l.device_id
"""

HEATPUMP_STATUS_SQL = """
SELECT * FROM alert_heatpump_status
WHERE (%(site)s::text IS NULL OR site_id = %(site)s)
"""

HEATPUMP_LATEST_SQL = """
SELECT ts, metrics FROM measurements
WHERE site_id = %(site)s AND system = 'climate' AND device_id = 'heatpump'
ORDER BY ts DESC LIMIT 1
"""


ECOFLOW_COLUMNS = (
    "soc_percent", "remain_time_min", "watts_in_sum", "watts_out_sum", "ac_out_watts",
    "dc_out_watts", "typec_out_watts", "usb_out_watts", "pv_in_watts", "car_watts",
    "inv_input_watts", "inv_out_temp", "bms_temp", "bms_max_cell_temp", "bms_min_cell_temp",
    "mppt_temp", "inv_ac_in_vol", "inv_out_vol", "bms_amp", "bms_vol", "bms_remain_cap",
    "bms_full_cap", "bms_cycles", "wifi_rssi",
)
ECOFLOW_DEFAULT_METRICS = ["soc_percent", "watts_in_sum", "watts_out_sum", "pv_in_watts"]

ECOFLOW_LATEST_SQL = """
SELECT DISTINCT ON (device_sn) *,
       round(extract(epoch FROM now() - ts) / 60) AS minutes_since_seen
FROM ecoflow_measurements
WHERE ts > now() - interval '14 days'
  AND (%(device)s::text IS NULL OR device_sn = %(device)s)
ORDER BY device_sn, ts DESC
"""


def ecoflow_history_sql(columns: list[str]) -> str:
    # Column names are validated against ECOFLOW_COLUMNS before they reach this point.
    avgs = ", ".join(f"avg({c}::float8) AS {c}" for c in columns)
    return f"""
SELECT date_bin(%(bucket)s * interval '1 minute', ts, TIMESTAMPTZ '2000-01-01') AS t, {avgs}
FROM ecoflow_measurements
WHERE device_sn = %(device)s AND ts > now() - %(hours)s * interval '1 hour'
GROUP BY 1 ORDER BY 1
"""


def db_query(sql: str, params: dict) -> list[dict]:
    import psycopg
    from psycopg.rows import dict_row

    # Connection parameters come from the PG* environment variables.
    with psycopg.connect(
        "", connect_timeout=5, row_factory=dict_row,
        options="-c default_transaction_read_only=on -c TimeZone=Europe/Helsinki",
    ) as conn:
        return conn.execute(sql, params).fetchall()


def history_sql(metric_count: int) -> str:
    # Metric names are bound parameters; non-numeric values (e.g. mode) become NULL.
    columns = ", ".join(
        f"avg(CASE WHEN jsonb_typeof(metrics->%(m{i})s) = 'number' "
        f"THEN (metrics->>%(m{i})s)::float8 END) AS m{i}"
        for i in range(metric_count)
    )
    return f"""
SELECT date_bin(%(bucket)s * interval '1 minute', ts, TIMESTAMPTZ '2000-01-01') AS t, {columns}
FROM measurements
WHERE site_id = %(site)s AND device_id = %(device)s
  AND ts > now() - %(hours)s * interval '1 hour'
GROUP BY 1 ORDER BY 1
"""


# ---------------------------------------------------------------------
# MQTT heat pump link + Telegram notifications
# ---------------------------------------------------------------------
class Heatpumps:
    def __init__(self, host: str, port: int, sites: list[str]):
        import paho.mqtt.client as mqtt
        from paho.mqtt.client import CallbackAPIVersion

        self.host, self.port, self.sites = host, port, sites
        self.latest: dict[str, tuple[dict, float]] = {}
        self.results: dict[str, "queue.Queue[dict]"] = {s: queue.Queue() for s in sites}
        self.locks = {s: asyncio.Lock() for s in sites}
        self.mqtt = mqtt.Client(callback_api_version=CallbackAPIVersion.VERSION2,
                                client_id="paku-mcp-server")
        self.mqtt.on_connect = self.on_connect
        self.mqtt.on_message = self.on_message

    def start(self) -> None:
        self.mqtt.connect_async(self.host, self.port)
        self.mqtt.loop_start()

    def on_connect(self, client, userdata, flags, reason_code, properties):
        logger.info("MQTT connected (%s)", reason_code)
        for site in self.sites:
            client.subscribe([(f"{site}/climate/heatpump/data", 0),
                              (f"{site}/climate/heatpump/result", 0)])

    def on_message(self, client, userdata, msg):
        site, _, leaf = msg.topic.partition("/climate/heatpump/")
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Ignoring non-JSON message on %s", msg.topic)
            return
        if leaf == "data":
            self.latest[site] = (payload, time.time())
        elif leaf == "result" and site in self.results:
            self.results[site].put(payload)

    def current(self, site: str) -> Optional[dict]:
        entry = self.latest.get(site)
        return entry[0] if entry else None

    async def send(self, site: str, command: dict) -> dict:
        results = self.results[site]
        async with self.locks[site]:
            while not results.empty():           # drop stale results
                results.get_nowait()
            self.mqtt.publish(f"{site}/climate/heatpump/control", json.dumps(command),
                              qos=1, retain=False)
            deadline = time.time() + RESULT_TIMEOUT_S
            while results.empty() and time.time() < deadline:
                await asyncio.sleep(0.2)
            if results.empty():
                return {"ok": False, "error": f"controller did not answer within {RESULT_TIMEOUT_S} s"}
            result = results.get_nowait()
            if not result.get("ok"):
                return {"ok": False, "error": result.get("error", "unknown error")}
            # The controller acks at once; the heat pump confirms ~10 s later.
            deadline = time.time() + APPLY_WAIT_S
            while not command_applied(command, self.current(site)) and time.time() < deadline:
                await asyncio.sleep(0.5)
            return {"ok": True, "confirmed": command_applied(command, self.current(site))}


def notify_telegram(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chats = [c.strip() for c in os.getenv("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
    for chat in chats if token else []:
        try:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage",
                                   data=data, timeout=10).read()
        except Exception as exc:  # noqa: BLE001 — a failed notification must not fail the tool
            logger.warning("Telegram notification failed: %s", exc)


# ---------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------
def build_server(heatpumps: Heatpumps):
    from mcp.server.mcpserver import MCPServer
    from mcp.types import ToolAnnotations

    mcp = MCPServer(name="paku", title="Paku IoT", instructions=INSTRUCTIONS)
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    @mcp.tool(annotations=read_only)
    async def get_status(site: Optional[Literal["paku", "honkaranta"]] = None) -> dict:
        """Latest reading of every sensor and the heat pump, with alert limits.

        Returns per-site sensor rows (latest metrics, 60 min temperature/humidity
        averages, 24 h battery average, alert limits) plus the heat pump status,
        and a list of current limit breaches. A breach becomes a Grafana/Telegram
        alert once it has lasted "grafana_fires_after". Leave site empty for all sites.
        """
        params = {"site": site}
        sensors = await asyncio.to_thread(db_query, STATUS_SQL, params)
        pumps = await asyncio.to_thread(db_query, HEATPUMP_STATUS_SQL, params)
        sites: dict[str, dict] = {}
        for row in sensors:
            sites.setdefault(row["site_id"], {"sensors": [], "heatpump": None})["sensors"].append(row)
        for row in pumps:
            sites.setdefault(row["site_id"], {"sensors": [], "heatpump": None})["heatpump"] = row
        breaches = [b for r in sensors for b in sensor_breaches(r)]
        breaches += [b for r in pumps for b in heatpump_breaches(r)]
        return jsonable({"sites": sites, "breaches": breaches})

    @mcp.tool(annotations=read_only)
    async def get_history(site: Literal["paku", "honkaranta"], device_id: str, hours: float = 24,
                          metrics: Optional[list[str]] = None) -> dict:
        """Time series for one device, averaged into at most 150 buckets.

        device_id as reported by get_status (e.g. "ruuvi_indoor", "heatpump").
        metrics are names inside the device's metrics JSON; defaults are
        temperature_c and humidity_percent for sensors, and room_temp_c,
        target_temp_c, power and compressor_hz for the heat pump. hours max 744.
        """
        hours = min(max(float(hours), 0.25), MAX_HISTORY_HOURS)
        if not metrics:
            metrics = (["room_temp_c", "target_temp_c", "power", "compressor_hz"]
                       if device_id == "heatpump" else ["temperature_c", "humidity_percent"])
        if len(metrics) > 6 or not all(re.fullmatch(r"[a-z0-9_]{1,40}", m) for m in metrics):
            return {"error": "metrics: up to 6 names of [a-z0-9_]"}
        bucket = bucket_minutes(hours)
        params = {"site": site, "device": device_id, "hours": hours, "bucket": bucket}
        params.update({f"m{i}": m for i, m in enumerate(metrics)})
        rows = await asyncio.to_thread(db_query, history_sql(len(metrics)), params)
        points = [{"t": r["t"], **{m: r[f"m{i}"] for i, m in enumerate(metrics)}} for r in rows]
        return jsonable({"site": site, "device_id": device_id, "hours": hours,
                         "bucket_minutes": bucket, "points": points})

    @mcp.tool(annotations=read_only)
    async def get_heatpump(site: str = "honkaranta") -> dict:
        """Current heat pump state: power, mode, setpoint, room temperature, fan, vanes, compressor.

        connected=0 means the controller cannot talk to the heat pump.
        """
        if site not in heatpumps.sites:
            return {"error": f"no heat pump at {site}; sites: {', '.join(heatpumps.sites)}"}
        entry = heatpumps.latest.get(site)
        if entry:
            payload, received = entry
            return jsonable({"site": site, "age_seconds": int(time.time() - received),
                             "metrics": payload.get("metrics", {})})
        rows = await asyncio.to_thread(db_query, HEATPUMP_LATEST_SQL, {"site": site})
        if not rows:
            return {"error": "no heat pump data"}
        return jsonable({"site": site, "measured_at": rows[0]["ts"], "metrics": rows[0]["metrics"]})

    @mcp.tool(annotations=read_only)
    async def get_ecoflow(device_sn: Optional[str] = None) -> dict:
        """Latest EcoFlow power station readings (all devices unless device_sn is given).

        Includes battery soc_percent, remain_time_min, power in/out (watts_in_sum,
        watts_out_sum, pv_in_watts, ac_out_watts ...), temperatures, voltages and
        battery cycles. minutes_since_seen shows how stale the reading is.
        """
        rows = await asyncio.to_thread(db_query, ECOFLOW_LATEST_SQL, {"device": device_sn})
        if not rows:
            return {"error": "no EcoFlow data in the last 14 days"}
        for row in rows:
            row.pop("id", None)
        return jsonable({"devices": rows})

    @mcp.tool(annotations=read_only)
    async def get_ecoflow_history(device_sn: str, hours: float = 24,
                                  metrics: Optional[list[str]] = None) -> dict:
        """EcoFlow time series, averaged into at most 150 buckets.

        device_sn as reported by get_ecoflow. metrics (up to 6) are column names such as soc_percent,
        watts_in_sum, watts_out_sum, pv_in_watts, ac_out_watts, bms_temp, bms_vol, bms_cycles
        (an invalid name returns the full list). Defaults: soc_percent, watts_in_sum, watts_out_sum, pv_in_watts. hours max 744.
        """
        hours = min(max(float(hours), 0.25), MAX_HISTORY_HOURS)
        metrics = metrics or ECOFLOW_DEFAULT_METRICS
        if len(metrics) > 6 or any(m not in ECOFLOW_COLUMNS for m in metrics):
            return {"error": "metrics: up to 6 of " + ", ".join(ECOFLOW_COLUMNS)}
        bucket = bucket_minutes(hours)
        params = {"device": device_sn, "hours": hours, "bucket": bucket}
        rows = await asyncio.to_thread(db_query, ecoflow_history_sql(metrics), params)
        return jsonable({"device_sn": device_sn, "hours": hours, "bucket_minutes": bucket,
                         "points": rows})

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                          idempotent_hint=True, open_world_hint=True))
    async def set_heatpump(
        power: Optional[Literal["ON", "OFF"]] = None,
        mode: Optional[Literal["HEAT", "DRY", "COOL", "FAN", "AUTO"]] = None,
        temperature: Optional[float] = None,
        fan: Optional[Literal["AUTO", "QUIET", "1", "2", "3", "4"]] = None,
        vane: Optional[Literal["AUTO", "1", "2", "3", "4", "5", "SWING"]] = None,
        wide_vane: Optional[Literal["<<", "<", "|", ">", ">>", "<>", "SWING"]] = None,
        site: str = "honkaranta",
    ) -> dict:
        """Change heat pump settings. Give only the fields to change.

        temperature is the setpoint, 16–31 °C (rounded to 0.5). vane is vertical
        airflow, wide_vane horizontal. Waits for the controller to ack and the heat
        pump to report the new state (up to ~65 s); "confirmed": false means the ack
        came but the new state was not reported yet. The change is announced in Telegram.
        """
        if site not in heatpumps.sites:
            return {"ok": False, "error": f"no heat pump at {site}; sites: {', '.join(heatpumps.sites)}"}
        command, error = validate_command(power, mode, temperature, fan, vane, wide_vane)
        if error:
            return {"ok": False, "error": error}
        logger.info("set_heatpump %s %s", site, command)
        result = await heatpumps.send(site, command)
        what = describe_command(command)
        if not result["ok"]:
            mark = f"❌ {result['error']}"
        else:
            mark = "✅" if result["confirmed"] else "⏳ kuitattu, ei vielä vahvistettu"
        await asyncio.to_thread(notify_telegram, f"🤖 Claude → {site.capitalize()} ILP: {what} {mark}")
        return jsonable({**result, "command": command, "state": (heatpumps.current(site) or {}).get("metrics")})

    return mcp


def protect(app, token: str):
    """ASGI wrapper: token check, /health, and rewrite of /mcp/<token> to /mcp."""
    from starlette.datastructures import Headers
    from starlette.responses import PlainTextResponse

    async def wrapped(scope, receive, send):
        if scope["type"] != "http":                 # lifespan
            return await app(scope, receive, send)
        if scope["path"] == "/health":
            return await PlainTextResponse("ok")(scope, receive, send)
        path = authorize(scope["path"], Headers(scope=scope).get("authorization"), token)
        if path is None:
            return await PlainTextResponse("unauthorized", status_code=401)(scope, receive, send)
        await app(dict(scope, path=path, raw_path=path.encode()), receive, send)

    return wrapped


def main() -> None:
    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    token = os.getenv("MCP_TOKEN", "").strip()
    if not token:
        logger.warning("MCP_TOKEN not set — all MCP requests will be rejected")
    sites = [s.strip() for s in os.getenv("HEATPUMP_SITES", "honkaranta").split(",") if s.strip()]
    heatpumps = Heatpumps(os.getenv("MQTT_HOST", "mosquitto"), int(os.getenv("MQTT_PORT", "1883")), sites)
    heatpumps.start()

    app = build_server(heatpumps).streamable_http_app(
        stateless_http=True, json_response=True, host="0.0.0.0",
        # Public endpoint behind Caddy, guarded by the token: Host checks
        # (DNS rebinding protection for local servers) do not apply.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    # access_log off: the request path contains the token.
    uvicorn.run(protect(app, token), host="0.0.0.0", port=8000, access_log=False)


if __name__ == "__main__":
    main()
