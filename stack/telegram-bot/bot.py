#!/usr/bin/env python3
"""
Paku Telegram bot — heat pump control over Telegram.

Long-polls the Telegram Bot API (same bot Grafana uses for alerts), accepts
commands only from TELEGRAM_CHAT_ID, publishes them to the heat pump control
topic and replies with the controller's result.

Commands (Finnish):
    /ilp                 status
    /ilp 21              set temperature (16..31 °C)
    /ilp päälle | pois   power on/off
    /ilp tila lämmitys   mode (lämmitys, jäähdytys, kuivaus, puhallus, auto)
    /ilp puhallin auto   fan (auto, hiljainen, 1..4)

MQTT topics (see paku-iot docs/mqtt_schema.md):
    {site}/climate/heatpump/data      latest state (subscribed)
    {site}/climate/heatpump/control   commands (published, never retained)
    {site}/climate/heatpump/result    {"ok": bool, "error": str}

Environment:
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (comma-separated allowed chats)
    MQTT_HOST (default mosquitto), MQTT_PORT (default 1883), HEATPUMP_SITE (default honkaranta)
"""

import json
import logging
import os
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Optional

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("paku-telegram-bot")

RESULT_TIMEOUT_S = 20
APPLY_WAIT_S = 45      # power on/off takes ~20 s to show up in the data
STALE_DATA_S = 300

MODES = {
    "lämmitys": "HEAT", "lammitys": "HEAT", "heat": "HEAT",
    "jäähdytys": "COOL", "jaahdytys": "COOL", "cool": "COOL",
    "kuivaus": "DRY", "dry": "DRY",
    "puhallus": "FAN", "fan": "FAN",
    "auto": "AUTO",
}
MODE_NAMES = {"HEAT": "lämmitys", "COOL": "jäähdytys", "DRY": "kuivaus", "FAN": "puhallus", "AUTO": "auto"}
FANS = {"auto": "AUTO", "hiljainen": "QUIET", "quiet": "QUIET", "1": "1", "2": "2", "3": "3", "4": "4"}

HELP_TEXT = (
    "ILP-komennot:\n"
    "/ilp — tila\n"
    "/ilp 21 — asetuslämpö (16–31 °C)\n"
    "/ilp päälle · /ilp pois\n"
    "/ilp tila lämmitys|jäähdytys|kuivaus|puhallus|auto\n"
    "/ilp puhallin auto|hiljainen|1–4"
)


# ---------------------------------------------------------------------
# Command parsing and formatting (pure functions, unit tested)
# ---------------------------------------------------------------------
@dataclass
class Parsed:
    kind: str                       # "status", "command", "help", "error"
    command: Optional[dict] = None  # JSON for the control topic
    text: str = ""                  # reply for help/error


def parse_message(text: str) -> Optional[Parsed]:
    """Parse a chat message. Returns None for messages not meant for the bot."""
    words = text.strip().split()
    if not words:
        return None
    head = words[0].lower()
    if head.startswith("/"):
        head = head[1:].split("@", 1)[0]   # "/ilp@paku_iot_bot" in group chats
    if head in ("start", "help", "apua"):
        return Parsed("help", text=HELP_TEXT)
    if head != "ilp":
        return None

    args = [w.lower() for w in words[1:]]
    if not args:
        return Parsed("status")

    arg = args[0]
    if arg in ("päälle", "paalle", "on"):
        return Parsed("command", {"power": "ON"})
    if arg in ("pois", "off"):
        return Parsed("command", {"power": "OFF"})
    if arg == "tila":
        if len(args) == 2 and args[1] in MODES:
            return Parsed("command", {"mode": MODES[args[1]]})
        return Parsed("error", text="Tila: lämmitys, jäähdytys, kuivaus, puhallus tai auto")
    if arg == "puhallin":
        if len(args) == 2 and args[1] in FANS:
            return Parsed("command", {"fan": FANS[args[1]]})
        return Parsed("error", text="Puhallin: auto, hiljainen tai 1–4")

    try:
        temp = float(arg.replace(",", "."))
    except ValueError:
        return Parsed("help", text=HELP_TEXT)
    if not 16 <= temp <= 31:
        return Parsed("error", text="Asetuslämpö on 16–31 °C")
    # The unit takes whole degrees unless it reports half-degree support.
    return Parsed("command", {"temperature": round(temp * 2) / 2})


def _fmt_num(value: float, decimals: int = 1) -> str:
    text = f"{value:.{decimals}f}".replace(".", ",")
    return text[:-2] if text.endswith(",0") else text


def format_status(site: str, data: Optional[dict], received_at: Optional[float], now: float) -> str:
    title = f"🌡 {site.capitalize()} ILP"
    if data is None or received_at is None:
        return f"{title}\n⚠️ Ohjaimelta ei ole tullut dataa botin käynnistyksen jälkeen."
    m = data.get("metrics", {})
    age = int(now - received_at)
    lines = [title]
    if not m.get("connected"):
        lines.append("⚠️ Ohjain ei saa yhteyttä lämpöpumppuun (CN105).")
    else:
        power = "PÄÄLLÄ" if m.get("power") else "POIS"
        mode = m.get("mode", "?")
        lines.append(f"Tila: {power} · {MODE_NAMES.get(mode, mode)}")
        if m.get("target_temp_c") is not None and m.get("room_temp_c") is not None:
            lines.append(f"Asetus {_fmt_num(m['target_temp_c'])} °C · huone {_fmt_num(m['room_temp_c'])} °C")
        fan = m.get("fan", "?")
        running = "käy" if m.get("operating") else "lepää"
        hz = m.get("compressor_hz")
        compressor = f"kompressori {hz} Hz ({running})" if hz is not None else f"kompressori {running}"
        lines.append(f"Puhallin {fan} · {compressor}")
    if age > STALE_DATA_S:
        lines.append(f"⚠️ Tieto on {age // 60} min vanha.")
    else:
        lines.append(f"Päivitetty {age} s sitten")
    return "\n".join(lines)


def describe_command(command: dict) -> str:
    if "power" in command:
        return "päälle" if command["power"] == "ON" else "pois"
    if "temperature" in command:
        return f"asetuslämpö {_fmt_num(command['temperature'])} °C"
    if "mode" in command:
        return f"tila {MODE_NAMES.get(command['mode'], command['mode'])}"
    if "fan" in command:
        return f"puhallin {command['fan']}"
    return json.dumps(command)


def command_applied(command: dict, data: Optional[dict]) -> bool:
    """True when reported heat pump data already shows the command's settings."""
    metrics = (data or {}).get("metrics") or {}
    if "power" in command:
        return metrics.get("power") == (1 if command["power"] == "ON" else 0)
    if "temperature" in command:
        return metrics.get("target_temp_c") == command["temperature"]
    if "mode" in command:
        return metrics.get("mode") == command["mode"]
    if "fan" in command:
        return metrics.get("fan") == command["fan"]
    return True


# ---------------------------------------------------------------------
# Telegram + MQTT runtime
# ---------------------------------------------------------------------
class TelegramApi:
    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method: str, params: dict, timeout: float = 30) -> dict:
        data = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(self.base + method, data=data)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())

    def send(self, chat_id: int, text: str) -> None:
        try:
            self.call("sendMessage", {"chat_id": chat_id, "text": text})
        except Exception as exc:  # noqa: BLE001 — never crash on a failed reply
            logger.warning("sendMessage failed: %s", exc)


class HeatpumpBot:
    def __init__(self, cfg: dict):
        import paho.mqtt.client as mqtt
        from paho.mqtt.client import CallbackAPIVersion

        self.cfg = cfg
        self.site = cfg["site"]
        self.topic_data = f"{self.site}/climate/heatpump/data"
        self.topic_control = f"{self.site}/climate/heatpump/control"
        self.topic_result = f"{self.site}/climate/heatpump/result"
        self.api = TelegramApi(cfg["token"])
        self.allowed = cfg["chat_ids"]
        self.latest: Optional[dict] = None
        self.latest_at: Optional[float] = None
        self.results: "queue.Queue[dict]" = queue.Queue()
        self.command_lock = threading.Lock()

        self.mqtt = mqtt.Client(callback_api_version=CallbackAPIVersion.VERSION2,
                                client_id="paku-telegram-bot")
        self.mqtt.on_connect = self.on_connect
        self.mqtt.on_message = self.on_message

    def on_connect(self, client, userdata, flags, reason_code, properties):
        logger.info("MQTT connected (%s)", reason_code)
        client.subscribe([(self.topic_data, 0), (self.topic_result, 0)])

    def on_message(self, client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Ignoring non-JSON message on %s", msg.topic)
            return
        if msg.topic == self.topic_data:
            self.latest, self.latest_at = payload, time.time()
        elif msg.topic == self.topic_result:
            self.results.put(payload)

    def run_command(self, chat_id: int, command: dict) -> None:
        with self.command_lock:
            while not self.results.empty():      # drop stale results
                self.results.get_nowait()
            self.mqtt.publish(self.topic_control, json.dumps(command), qos=1, retain=False)
            what = describe_command(command)
            try:
                result = self.results.get(timeout=RESULT_TIMEOUT_S)
            except queue.Empty:
                self.api.send(chat_id, f"❌ {what}: ohjain ei vastannut {RESULT_TIMEOUT_S} s kuluessa.")
                return
            if not result.get("ok"):
                self.api.send(chat_id, f"❌ {what}: {result.get('error', 'tuntematon virhe')}")
                return
            # The data published right after the result still shows the old
            # settings; the heat pump confirms the change ~10 s later.
            deadline = time.time() + APPLY_WAIT_S
            while time.time() < deadline and not command_applied(command, self.latest):
                time.sleep(0.5)
            if command_applied(command, self.latest):
                header = f"✅ {what}"
            else:
                header = (f"⏳ {what}: ohjain kuittasi, mutta lämpöpumppu ei ole vielä "
                          f"vahvistanut muutosta. Tarkista hetken päästä: /ilp")
            self.api.send(chat_id, header + "\n\n" +
                          format_status(self.site, self.latest, self.latest_at, time.time()))

    def handle_update(self, update: dict) -> None:
        message = update.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        text = message.get("text")
        if chat_id is None or not text:
            return
        if chat_id not in self.allowed:
            logger.warning("Ignoring message from unauthorised chat %s", chat_id)
            return
        parsed = parse_message(text)
        if parsed is None:
            return
        logger.info("Chat %s: %s → %s %s", chat_id, text, parsed.kind, parsed.command or "")
        if parsed.kind == "status":
            self.api.send(chat_id, format_status(self.site, self.latest, self.latest_at, time.time()))
        elif parsed.kind == "command":
            self.run_command(chat_id, parsed.command)
        else:
            self.api.send(chat_id, parsed.text)

    def run(self) -> None:
        self.mqtt.connect_async(self.cfg["mqtt_host"], self.cfg["mqtt_port"])
        self.mqtt.loop_start()
        offset = None
        logger.info("Polling Telegram for %s heat pump commands", self.site)
        while True:
            try:
                params = {"timeout": 50, "allowed_updates": json.dumps(["message"])}
                if offset is not None:
                    params["offset"] = offset
                resp = self.api.call("getUpdates", params, timeout=60)
                for update in resp.get("result", []):
                    offset = update["update_id"] + 1
                    self.handle_update(update)
            except urllib.error.HTTPError as exc:
                # 409 = another getUpdates consumer or a webhook is set
                logger.error("Telegram getUpdates HTTP %s", exc.code)
                time.sleep(30)
            except Exception as exc:  # noqa: BLE001 — keep polling through network errors
                logger.warning("Telegram polling error: %s", exc)
                time.sleep(10)


def load_config() -> Optional[dict]:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chats = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chats:
        return None
    return {
        "token": token,
        "chat_ids": {int(c) for c in chats.split(",") if c.strip()},
        "mqtt_host": os.getenv("MQTT_HOST", "mosquitto"),
        "mqtt_port": int(os.getenv("MQTT_PORT", "1883")),
        "site": os.getenv("HEATPUMP_SITE", "honkaranta"),
    }


def main() -> None:
    cfg = load_config()
    if cfg is None:
        # Stay up quietly so `restart: always` does not loop.
        logger.warning("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not set — bot disabled")
        while True:
            time.sleep(3600)
    HeatpumpBot(cfg).run()


if __name__ == "__main__":
    main()
