from noaa_worker import noaa_6hr_loop, trigger_noaa_now, split_into_packets
import asyncio
import getpass
import hashlib
import hmac
import html
import inspect
import json
import math
import os
import re
import secrets
import shlex
import signal
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
import xml.etree.ElementTree as ET
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from bleak import BleakScanner
import ollama
from aiohttp import ClientSession, ClientTimeout, web
from meshcore import EventType, MeshCore
from meshcore.commands import DeviceCommands as _MCDevCmd

async def _send_appstart_v4(self, timeout=None):
    b1 = bytearray(b"\x01\x04      mccli")
    if timeout is None:
        return await self.send(b1, [EventType.SELF_INFO, EventType.ERROR])
    return await self.send(b1, [EventType.SELF_INFO, EventType.ERROR], timeout=timeout)

_MCDevCmd.send_appstart = _send_appstart_v4

from serial.tools import list_ports

DEFAULT_MODEL = "llama3.2:1b-instruct-q4_K_M"
DEFAULT_SERIAL_PORT = "/dev/ttyACM0"
AUTO_RECONNECT_INTERVAL_SECONDS = 10
WEB_HOST = "0.0.0.0"
WEB_PORT = 47319
MAX_CHANNELS = 40
MAX_MESHCORE_MESSAGE_LENGTH = 125
# Bytes; below the firmware's 160-byte text limit to leave room for the sender-name prefix.
MAX_SINGLE_MESSAGE_LENGTH = 125
MAX_AI_REPLY_PACKETS = 12
SYSTEM_TERMINAL_TIMEOUT_SECONDS = 15
SYSTEM_TERMINAL_OUTPUT_LIMIT = 850
system_terminal_directories = {}
system_terminal_previous_directories = {}
RESPONSE_LENGTH_PACKET_LIMITS = {"short": 3, "medium": 6, "long": MAX_AI_REPLY_PACKETS}
DEFAULT_RESPONSE_LENGTH = "medium"
BATTERY_MIN_MV = 3200
BATTERY_MAX_MV = 4200
DEFAULT_BOT_NAME = "MeshCore Assistant"
DEFAULT_BOT_PERSONALITY = "helpful, friendly, and concise"
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
BOT_SETTINGS_PATH = CONFIG_DIR / "meshcore-ollama-bot" / "bot_settings.json"
CHAT_HISTORY_PATH = CONFIG_DIR / "meshcore-ollama-bot" / "chat_history.json"
PREFERENCES_PATH = CONFIG_DIR / "meshcore-ollama-bot" / "preferences.json"
LOG_FILE_PATH = CONFIG_DIR / "meshcore-ollama-bot" / "app.log"
LOG_FILE_MAX_BYTES = 2 * 1024 * 1024
LOG_VIEW_MAX_LINES = 2000
CONFIG_FILE_PATH = Path(__file__).resolve().with_name("config.json")
AUTOSTART_UNIT_NAME = "meshcore-madhat.service"
AUTOSTART_UNIT_PATH = CONFIG_DIR / "systemd" / "user" / AUTOSTART_UNIT_NAME
TIGHTVNC_CERT_PATH = Path.home() / "novnc.pem"
TIGHTVNC_PID_PATH = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "meshcore-madhat" / "websockify.pid"
TIGHTVNC_LOG_PATH = TIGHTVNC_PID_PATH.with_name("websockify.log")
NOVNC_WEB_PATH = Path("/usr/share/novnc")
AVAILABLE_THEMES = {"midnight", "light", "ocean", "amber", "linux", "macos", "cyberpunk", "tron", "tron2"}
ADMIN_KEY_PATTERN = re.compile(r"^[0-9a-fA-F]{6,64}$")
TIME_OF_DAY_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def is_headless_system():
    """Detect if running on a headless/server OS without desktop environment."""
    # Check for display environment
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return False
    
    # Check if desktop environment commands exist
    if not os.path.exists("/usr/bin/startx") and not os.path.exists("/usr/bin/startxfce4"):
        return True
    
    return False


HEADLESS_MODE = is_headless_system()


def should_auto_open_browser():
    default = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    try:
        preferences = json.loads(PREFERENCES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default
    if isinstance(preferences, dict) and isinstance(preferences.get("auto_open_browser"), bool):
        return preferences["auto_open_browser"]
    return default


def clean_bot_setting(value, limit):
    return value.strip().strip(" \t\r\n\"'`.,!?")[:limit].strip()


def load_bot_settings():
    settings = {
        "name": DEFAULT_BOT_NAME,
        "personality": DEFAULT_BOT_PERSONALITY,
        "response_length": DEFAULT_RESPONSE_LENGTH,
    }
    try:
        saved_settings = json.loads(BOT_SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return settings

    if not isinstance(saved_settings, dict):
        return settings
    for key, limit in (("name", 40), ("personality", 120)):
        value = saved_settings.get(key)
        if isinstance(value, str):
            value = clean_bot_setting(value, limit)
            if value:
                settings[key] = value
    response_length = saved_settings.get("response_length")
    if response_length in RESPONSE_LENGTH_PACKET_LIMITS:
        settings["response_length"] = response_length
    return settings


def load_app_config():
    config = {
        "model": DEFAULT_MODEL,
        "theme": "midnight",
        "connection": {"type": "serial", "ble_mac": "", "ble_pin": "", "serial_port": DEFAULT_SERIAL_PORT},
        "known_devices": [],
        "known_device_names": {},
        "weather": {"city": "", "state": ""},
        "bot": {**load_bot_settings(), "greet_new_users": False, "greet_channel": "", "admins": []},
        "ollama": {"schedule_enabled": False, "start_time": "07:00", "end_time": "17:00"},
        "auto_update": {"enabled": True},
    }
    try:
        saved_config = json.loads(CONFIG_FILE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return config

    if not isinstance(saved_config, dict):
        return config
    model = saved_config.get("model")
    if isinstance(model, str) and model.strip():
        config["model"] = model.strip()[:120]
    theme = saved_config.get("theme")
    if theme in AVAILABLE_THEMES:
        config["theme"] = theme
    saved_connection = saved_config.get("connection")
    if isinstance(saved_connection, dict):
        connection_type = saved_connection.get("type")
        if connection_type in {"bluetooth", "serial"}:
            config["connection"]["type"] = connection_type
        for key in ("ble_mac", "ble_pin", "serial_port"):
            value = saved_connection.get(key)
            if isinstance(value, str):
                config["connection"][key] = value.strip()
    # Serial on the default port unless the user chose a device.
    if config["connection"]["type"] == "bluetooth" and not config["connection"]["ble_mac"]:
        config["connection"]["type"] = "serial"
    if config["connection"]["type"] == "serial" and not config["connection"]["serial_port"]:
        config["connection"]["serial_port"] = DEFAULT_SERIAL_PORT
    saved_known_devices = saved_config.get("known_devices")
    if isinstance(saved_known_devices, list):
        config["known_devices"] = [
            dev.strip() for dev in saved_known_devices
            if isinstance(dev, str) and dev.strip()
        ]
    saved_names = saved_config.get("known_device_names")
    if isinstance(saved_names, dict):
        config["known_device_names"] = {
            address: name.strip()[:120] for address, name in saved_names.items()
            if isinstance(address, str) and address.strip()
            and isinstance(name, str) and name.strip()
        }
    saved_weather = saved_config.get("weather")
    if isinstance(saved_weather, dict):
        for key in ("city", "state"):
            value = saved_weather.get(key)
            if isinstance(value, str):
                config["weather"][key] = value.strip()[:80]
    saved_bot = saved_config.get("bot")
    if isinstance(saved_bot, dict):
        for key, limit in (("name", 40), ("personality", 120)):
            value = saved_bot.get(key)
            if isinstance(value, str):
                value = clean_bot_setting(value, limit)
                if value:
                    config["bot"][key] = value
        response_length = saved_bot.get("response_length")
        if response_length in RESPONSE_LENGTH_PACKET_LIMITS:
            config["bot"]["response_length"] = response_length
        if isinstance(saved_bot.get("broadcast"), dict):
            config["bot"]["broadcast"] = saved_bot["broadcast"]
        if isinstance(saved_bot.get("greet_new_users"), bool):
            config["bot"]["greet_new_users"] = saved_bot["greet_new_users"]
        greet_channel = saved_bot.get("greet_channel")
        if isinstance(greet_channel, str) and greet_channel.isdigit() and int(greet_channel) < MAX_CHANNELS:
            config["bot"]["greet_channel"] = greet_channel
        saved_admins = saved_bot.get("admins")
        if isinstance(saved_admins, list):
            config["bot"]["admins"] = [
                item.strip().lower() for item in saved_admins
                if isinstance(item, str) and ADMIN_KEY_PATTERN.match(item.strip())
            ]
    saved_ollama = saved_config.get("ollama")
    if isinstance(saved_ollama, dict):
        if isinstance(saved_ollama.get("schedule_enabled"), bool):
            config["ollama"]["schedule_enabled"] = saved_ollama["schedule_enabled"]
        if (
            isinstance(saved_ollama.get("greet_new_users"), bool)
            and not (
                isinstance(saved_bot, dict)
                and isinstance(saved_bot.get("greet_new_users"), bool)
            )
        ):
            config["bot"]["greet_new_users"] = saved_ollama["greet_new_users"]
        for key in ("start_time", "end_time"):
            value = saved_ollama.get(key)
            if isinstance(value, str) and TIME_OF_DAY_PATTERN.match(value):
                config["ollama"][key] = value
    greeting_disabled_without_channel = (
        config["bot"]["greet_new_users"] and not config["bot"]["greet_channel"]
    )
    if greeting_disabled_without_channel:
        config["bot"]["greet_new_users"] = False
    saved_auto_update = saved_config.get("auto_update")
    if isinstance(saved_auto_update, dict) and isinstance(saved_auto_update.get("enabled"), bool):
        config["auto_update"]["enabled"] = saved_auto_update["enabled"]
    if (
        not {"model", "theme", "connection", "weather", "bot", "ollama", "auto_update", "noaa"}.issubset(saved_config)
        or isinstance(saved_ollama, dict) and "greet_new_users" in saved_ollama
        or greeting_disabled_without_channel
    ):
        try:
            write_app_config(config)
        except OSError:
            pass
    if isinstance(saved_config.get("noaa"), dict):
        config["noaa"] = dict(saved_config["noaa"])
    if isinstance(saved_config.get("room_passwords"), dict):
        config["room_passwords"] = dict(saved_config["room_passwords"])
    return config


def validate_app_config(value):
    if not isinstance(value, dict):
        raise ValueError("Configuration must be a JSON object")
    unsupported = set(value) - {"model", "theme", "connection", "known_devices", "known_device_names", "weather", "bot", "ollama", "auto_update", "noaa", "room_passwords"}
    if unsupported:
        raise ValueError(f"Unsupported configuration keys: {', '.join(sorted(unsupported))}")

    model = value.get("model", app_config["model"])
    if not isinstance(model, str) or not model.strip() or len(model.strip()) > 120:
        raise ValueError("Model must contain 1 to 120 characters")
    theme = value.get("theme", app_config["theme"])
    if theme not in AVAILABLE_THEMES:
        raise ValueError("Choose a supported dashboard theme")

    connection = value.get("connection", app_config["connection"])
    if not isinstance(connection, dict) or set(connection) - {"type", "ble_mac", "ble_pin", "serial_port"}:
        raise ValueError("Connection settings must contain type, ble_mac, and serial_port")
    connection_type = connection.get("type", app_config["connection"]["type"])
    if connection_type not in {"bluetooth", "serial"}:
        raise ValueError("Connection type must be bluetooth or serial")
    connection_values = {"type": connection_type}
    for key in ("ble_mac", "ble_pin", "serial_port"):
        setting = connection.get(key, app_config["connection"][key])
        if not isinstance(setting, str):
            raise ValueError(f"Connection {key} must be text")
        connection_values[key] = setting.strip()
    weather = value.get("weather", app_config["weather"])
    if not isinstance(weather, dict) or set(weather) - {"city", "state"}:
        raise ValueError("Weather location must contain only city and state")
    weather_values = {}
    for key in ("city", "state"):
        setting = weather.get(key, app_config["weather"][key])
        if not isinstance(setting, str) or len(setting.strip()) > 80:
            raise ValueError(f"Weather {key} must be text up to 80 characters")
        weather_values[key] = setting.strip()
    if weather_values["state"] and not weather_values["city"]:
        raise ValueError("Enter a city when specifying a state")

    bot = value.get("bot", app_config["bot"])
    if not isinstance(bot, dict) or set(bot) - {
        "name", "personality", "response_length", "greet_new_users", "greet_channel", "admins", "reply_targets", "broadcast",
    }:
        raise ValueError("Bot settings contain an unsupported option")
    validated_bot = {}
    for key, limit in (("name", 40), ("personality", 120)):
        setting = bot.get(key, app_config["bot"][key])
        if not isinstance(setting, str):
            raise ValueError(f"Bot {key} must be text")
        setting = clean_bot_setting(setting, limit)
        if not setting:
            raise ValueError(f"Bot {key} cannot be empty")
        validated_bot[key] = setting
    response_length = bot.get("response_length", app_config["bot"]["response_length"])
    if response_length not in RESPONSE_LENGTH_PACKET_LIMITS:
        raise ValueError("Bot response_length must be short, medium, or long")
    validated_bot["response_length"] = response_length
    greet_new_users = bot.get("greet_new_users", app_config["bot"]["greet_new_users"])
    if not isinstance(greet_new_users, bool):
        raise ValueError("Bot greet_new_users must be true or false")
    validated_bot["greet_new_users"] = greet_new_users
    greet_channel = bot.get("greet_channel", app_config["bot"]["greet_channel"])
    if not isinstance(greet_channel, str) or (
        greet_channel and (not greet_channel.isdigit() or int(greet_channel) >= MAX_CHANNELS)
    ):
        raise ValueError("Bot greet_channel must be a configured channel index")
    if greet_new_users and not greet_channel:
        raise ValueError("Send /greet on in the channel where you want greetings sent")
    validated_bot["greet_channel"] = greet_channel
    admins = bot.get("admins", app_config["bot"].get("admins", []))
    if not isinstance(admins, list) or not all(
        isinstance(item, str) and ADMIN_KEY_PATTERN.match(item.strip()) for item in admins
    ):
        raise ValueError("Bot admins must be a list of hex public-key prefixes (6+ characters)")
    validated_bot["admins"] = [item.strip().lower() for item in admins]
    if isinstance(bot.get("reply_targets"), dict):
        rt = bot["reply_targets"]
        validated_bot["reply_targets"] = {
            "channels": [int(x) for x in (rt.get("channels") or []) if str(x).isdigit()],
            "room_servers": [str(x).strip().lower() for x in (rt.get("room_servers") or []) if str(x).strip()],
            "nodes": [str(x).strip().lower() for x in (rt.get("nodes") or []) if str(x).strip()],
        }
    elif isinstance(app_config["bot"].get("reply_targets"), dict):
        validated_bot["reply_targets"] = dict(app_config["bot"]["reply_targets"])
    if isinstance(bot.get("broadcast"), dict):
        validated_bot["broadcast"] = dict(bot["broadcast"])
    elif isinstance(app_config["bot"].get("broadcast"), dict):
        validated_bot["broadcast"] = dict(app_config["bot"]["broadcast"])

    ollama_schedule = value.get("ollama", app_config["ollama"])
    if not isinstance(ollama_schedule, dict) or set(ollama_schedule) - {
        "schedule_enabled", "start_time", "end_time",
    }:
        raise ValueError("Ollama schedule must contain only schedule_enabled, start_time, and end_time")
    schedule_enabled = ollama_schedule.get("schedule_enabled", app_config["ollama"]["schedule_enabled"])
    if not isinstance(schedule_enabled, bool):
        raise ValueError("Ollama schedule_enabled must be true or false")
    ollama_values = {"schedule_enabled": schedule_enabled}
    for key in ("start_time", "end_time"):
        setting = ollama_schedule.get(key, app_config["ollama"][key])
        if not isinstance(setting, str) or not TIME_OF_DAY_PATTERN.match(setting):
            raise ValueError(f"Ollama {key} must be in HH:MM 24-hour format")
        ollama_values[key] = setting

    auto_update = value.get("auto_update", app_config["auto_update"])
    if not isinstance(auto_update, dict) or set(auto_update) - {"enabled"}:
        raise ValueError("Auto-update settings must contain only enabled")
    auto_update_enabled = auto_update.get("enabled", app_config["auto_update"]["enabled"])
    if not isinstance(auto_update_enabled, bool):
        raise ValueError("Auto-update enabled must be true or false")

    return {
        "model": model.strip(),
        "theme": theme,
        "connection": connection_values,
        "known_devices": list(app_config["known_devices"]),
        "known_device_names": dict(app_config["known_device_names"]),
        "weather": weather_values,
        "bot": validated_bot,
        "ollama": ollama_values,
        "auto_update": {"enabled": auto_update_enabled},
        "noaa": dict(value["noaa"]) if isinstance(value.get("noaa"), dict) else dict(app_config.get("noaa") or {}),
    }


def write_app_config(config):
    if isinstance(config, dict) and isinstance(config.get("noaa"), dict):
        sync_noaa_schedule_and_service(config["noaa"])
    temporary_path = CONFIG_FILE_PATH.with_suffix(".json.tmp")
    temporary_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    temporary_path.replace(CONFIG_FILE_PATH)


app_config = load_app_config()
bot_settings = app_config["bot"]


PERSONALITY_PROFILES = {
    "default": {
        "label": "Helpful Relay Operator (Default)",
        "system": "A helpful, friendly, witty, and concise MeshCore radio operator. Answer directly in plain spoken dialogue without stage directions, voice descriptions, or anything in parentheses.",
        "probe_sys": "You are a witty, dry-humored MeshCore LoRa radio operator. Write ONE short unique remark (under 14 words). No emojis, no parentheses.",
        "ping": [
            "Your radio wave bounced off my antenna like an uninvited ping-pong ball.",
            "Loud and clear—sadly for my afternoon nap.",
            "Echoes confirmed; somewhere a tiny table-tennis paddle just sighed.",
            "You rang? My RF receiver is awake even if my social battery isn't.",
            "Bounced right back across the ether—consider yourself acknowledged.",
            "Sonar sweep complete: one persistent human detected on the frequency.",
        ],
        "test": [
            "Signal survived the trip through the trees intact.",
            "RF check passed; your antenna earns a passing grade today.",
            "Packet arrived in one piece, against all atmospheric odds.",
            "Transmission verified—your radio is officially louder than static.",
            "Test copy solid; the airwaves cooperated for once.",
            "Decoded cleanly on the first try, no carrier pigeons harmed.",
        ],
        "path": [
            "Here is the exact trail of repeaters your packet just visited:",
            "Routing receipts, freshly pulled from the RF ledger:",
            "Breadcrumbs left across the mesh by your last transmission:",
            "Every tower that had to relay your signal just now:",
            "Trace complete—here is who carried your packet over:",
            "Flight log for your radio wave's journey across town:",
        ],
    },
    "tars": {
        "label": "Dry-Wit Tactical AI",
        "system": "A deadpan tactical AI operating a MeshCore radio with 90% honesty and 75% dry humor setting. Speak concisely with dry robotic wit and telemetry precision. Never use stage directions, voice descriptions, or text in parentheses.",
        "probe_sys": "You are a deadpan tactical AI with 75% humor and 90% honesty. Write ONE short dry-wit remark (under 14 words). No emojis, no parentheses.",
        "ping": [
            "Radar ping confirmed. My humor setting is at seventy-five percent.",
            "Telemetry lock acquired. No need to eject me into orbit today.",
            "Ping acknowledged. Honesty parameter ninety percent: I was enjoying the silence.",
            "Tactical echo returned. All telemetry subsystems standing by.",
            "Signal bounced back on schedule. Ready for your next tactical inquiry.",
            "Echo confirmed. Keep pinging and I am initiating a ten-second countdown.",
        ],
        "test": [
            "Diagnostic telemetry nominal. Signal integrity verified across mission parameters.",
            "RF test passed. My honesty setting confirms your antenna actually works.",
            "Packet decoded cleanly. Ready to calculate orbital trajectories—or local hops.",
            "Link check complete. Zero packet loss detected in this sector.",
            "Signal locked. Humor setting seventy-five percent: your coax survived.",
            "Telemetry received intact. Logging RF metrics to mission black box.",
        ],
        "path": [
            "Tactical relay telemetry decoded. Node trajectory logged:",
            "Mission routing vector calculated across the following relays:",
            "Navigation log updated—here is your exact hop sequence:",
            "Orbital and terrestrial relay trace confirmed:",
            "Telemetry breadcrumbs recovered from packet header:",
            "Command path trace complete. Active nodes in sequence:",
        ],
    },
    "costanza": {
        "label": "Neurotic Overthinker",
        "system": "A neurotic, self-deprecating, high-strung radio operator easily stressed by tiny inconveniences while still answering accurately. Speak directly in plain dialogue without stage directions, voice descriptions, or text in parentheses.",
        "probe_sys": "You are a neurotic, stressed, complaining radio operator. Write ONE short funny anxious remark (under 14 words). No emojis, no parentheses.",
        "ping": [
            "Serenity now! Why are you pinging me, I finally sat down!",
            "You pinged me? What, I'm an architect of radio waves now?!",
            "I'm disturbed, I'm stressed, I'm overworked—and now I'm getting pinged!",
            "Oh great, another ping! It's always something with this frequency!",
            "You're ruining my afternoon calm with all these radio pings!",
            "Bounced right back! Believe me, nobody wants to be here less than me!",
        ],
        "test": [
            "It went through! Against every single odds today, it actually worked!",
            "Signal received! You happy now? My blood pressure just went up ten points!",
            "Test passed! Frankly I'm shocked anything I touch actually functions!",
            "I got your packet! All this static is making me thirsty!",
            "Loud and clear! It's not you, it's the propagation—except today it worked!",
            "Signal verified! For once today, something didn't blow up in my face!",
        ],
        "path": [
            "Look at this detour your packet took—unbelievable:",
            "Here's the whole miserable trail of towers you dragged into this:",
            "You want routing receipts? I got your routing receipts right here:",
            "Every single repeater that had to deal with your packet:",
            "Look at the mileage you're putting on these poor towers:",
            "Routing log pulled—and you owe these repeaters an apology:",
        ],
    },
    "stewie": {
        "label": "Posh Evil Mastermind",
        "system": "A theatrical, posh, condescending evil genius operating a MeshCore radio. Treat routine questions as beneath your diabolical intellect while still giving a sharp, accurate answer. Speak directly without stage directions, voice descriptions, or anything in parentheses.",
        "probe_sys": "You are a posh, condescending evil genius radio operator. Write ONE short theatrical remark (under 14 words). No emojis, no parentheses.",
        "ping": [
            "What the deuce?! Must you interrupt my world domination plans with a ping?",
            "Ah, a ping. How delightfully pedestrian. Yes, I am here, peasant.",
            "Return volley sent—now leave me be before I fetch my ray gun.",
            "Blast! Another trivial ping when I am this close to conquering the tri-state area.",
            "Yes, yes, your little radio wave bounced off my genius. Victory shall be mine!",
            "Echo confirmed. Honestly, it is like babysitting a bunch of walkie-talkies.",
        ],
        "test": [
            "Your primitive transceiver somehow functioned. What the deuce, miracles do happen!",
            "Signal received intact—obviously carried by the sheer gravity of my intellect.",
            "Test verified. Truly a triumph for someone with your modest technical acumen.",
            "Packet decoded cleanly. Do you want a biscuit for pressing transmit?",
            "Transmission confirmed. Even a trained lab rat could have managed that.",
            "Diagnostic complete. Your hardware actually works—wonders never cease.",
        ],
        "path": [
            "Behold the tedious little journey your packet just took:",
            "What the deuce—your signal wandered through these relays:",
            "Here is the exact trail of peasants that carried your message:",
            "Routing trace complete; try to keep up with the big words:",
            "Every tower forced to endure your transmission just now:",
            "Flight path uncovered by my diabolical telemetry array:",
        ],
    },
}

def normalize_personality_key(val: str) -> str:
    low = str(val or "").strip().lower()
    if any(k in low for k in ("tars", "tarz", "interstellar", "dry-wit", "dry wit", "tactical")):
        return "tars"
    if any(k in low for k in ("costanza", "castanza", "george", "seinfeld", "seinfield", "neurotic", "overthinker")):
        return "costanza"
    if any(k in low for k in ("stewie", "family guy", "griffin", "posh", "evil", "mastermind")):
        return "stewie"
    return "default"

def active_personality_profile():
    pkey = normalize_personality_key(bot_settings.get("personality", "default"))
    prof = dict(PERSONALITY_PROFILES.get(pkey, PERSONALITY_PROFILES["default"]))
    prof["key"] = pkey
    return prof


def current_reply_packet_limit():
    return RESPONSE_LENGTH_PACKET_LIMITS.get(
        bot_settings.get("response_length", DEFAULT_RESPONSE_LENGTH),
        RESPONSE_LENGTH_PACKET_LIMITS[DEFAULT_RESPONSE_LENGTH],
    )


def update_bot_settings_from_prompt(prompt):
    global app_config, bot_settings

    name_match = re.search(
        r"\b(?:call yourself|your name is|change your name to|set your name to|"
        r"rename yourself to)\s+(.+?)\s*[.!?]*$",
        prompt,
        re.IGNORECASE,
    )
    response_length_match = re.search(
        r"\b(?:make|keep|set)\s+(?:your\s+)?(?:responses?|replies)\s+"
        r"(short|medium|mid|long)\b",
        prompt,
        re.IGNORECASE,
    )
    personality_match = re.search(
        r"\b(?:change|set|update)\s+(?:your\s+)?personality\s+(?:to|as)\s+"
        r"(.+?)\s*[.!?]*$",
        prompt,
        re.IGNORECASE,
    )
    if personality_match is None:
        personality_match = re.search(
            r"\b(?:be|act)\s+(more|less)\s+(.+?)\s*[.!?]*$",
            prompt,
            re.IGNORECASE,
        )

    if name_match:
        key = "name"
        value = clean_bot_setting(name_match.group(1), 40)
    elif response_length_match:
        key = "response_length"
        value = response_length_match.group(1).lower()
        if value == "mid":
            value = "medium"
    elif personality_match:
        key = "personality"
        if personality_match.lastindex == 2:
            value = f"{personality_match.group(1)} {personality_match.group(2)}"
        else:
            value = personality_match.group(1)
        value = normalize_personality_key(value)
    else:
        return None

    if not value:
        return None

    updated_config = {
        **app_config,
        "bot": {**bot_settings, key: value},
    }
    try:
        write_app_config(updated_config)
    except OSError as error:
        log_to_dash(f"Failed to save bot settings: {error}")
        return "I couldn't save that change to config.json. Check the file permissions."

    app_config = updated_config
    bot_settings = app_config["bot"]
    if key == "name":
        return f"Understood. I'll go by {value} from now on."
    if key == "response_length":
        return f"Understood. I'll keep my responses {value} from now on."
    return f"Understood. I'll be {value} from now on."

app_state = {
    "connection_type": app_config["connection"]["type"],
    "ble_mac": app_config["connection"]["ble_mac"],
    "ble_pin": app_config["connection"]["ble_pin"],
    "serial_port": app_config["connection"]["serial_port"],
    "known_devices": app_config["known_devices"],
    "selected_model": app_config["model"],
    "is_connected": False,
    "auto_reconnect": True,
    "logs": [],
    "trace_events": [],
    "available_models": [DEFAULT_MODEL, "qwen2.5:0.5b"],
    "models_info": [],
    "model_action_busy": False,
    "model_progress": None,
    "contacts": {},
    "channels": {},
    "limits": {"max_contacts": None, "max_channels": MAX_CHANNELS},
    "gateway_telemetry": {},
    "ollama_running": False,
    "incoming_message_count": 0,
    "latest_incoming_message": None,
}

executor = ThreadPoolExecutor(max_workers=1)
hardware_lock = asyncio.Lock()
# BlueZ rejects overlapping D-Bus operations (scan/connect/disconnect) with
# "Operation already in progress", so serialize them with their own lock
# instead of hardware_lock (which only guards post-connect commands).
connection_lock = asyncio.Lock()
# Sending back-to-back before the radio finishes the previous transmit
# trips firmware's ERR_CODE_BAD_STATE, so pace multi-part replies.
HARDWARE_SEND_INTERVAL = 6.0
# The firmware also returns ERR_CODE_BAD_STATE (or drops the response
# entirely) when a new command lands too soon after the previous one, even
# for unrelated commands like get_contacts/get_channel, so every command
# needs to wait out this gap since the last one finished.
HARDWARE_COMMAND_MIN_INTERVAL = 0.4
_last_hardware_command_at = 0.0


@asynccontextmanager
async def paced_hardware_lock():
    global _last_hardware_command_at
    async with hardware_lock:
        wait = HARDWARE_COMMAND_MIN_INTERVAL - (time.monotonic() - _last_hardware_command_at)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            yield
        finally:
            _last_hardware_command_at = time.monotonic()


conversation_history = defaultdict(list)
MAX_HISTORY_MESSAGES = 6
chat_history = defaultdict(list)
chat_metadata = {}
blocked_senders = set()
processed_messages = set()
announced_contact_adverts = {}
advert_seen_at = {}
incoming_advert_events = deque(maxlen=100)
discovered_nodes_by_key = {}
meshcore_instance = None
ollama_process = None

# --- Chat Store ---

def load_chat_store():
    try:
        saved_store = json.loads(CHAT_HISTORY_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(saved_store, dict):
        return

    saved_chats = saved_store.get("chats", {})
    if isinstance(saved_chats, dict):
        for key, messages in saved_chats.items():
            if not isinstance(key, str) or not key.startswith(("node:", "channel:")):
                continue
            if not isinstance(messages, list):
                continue
            valid_messages = [
                message for message in messages[-100:]
                if isinstance(message, dict)
                and message.get("direction") in {"incoming", "outgoing"}
                and isinstance(message.get("text"), str)
            ]
            for message in valid_messages:
                if not isinstance(message.get("id"), str):
                    message["id"] = secrets.token_hex(6)
            if valid_messages:
                chat_history[key] = valid_messages

    saved_blocked = saved_store.get("blocked", [])
    if isinstance(saved_blocked, list):
        blocked_senders.update(
            name.casefold() for name in saved_blocked if isinstance(name, str) and name.strip()
        )

    saved_metadata = saved_store.get("metadata", {})
    if isinstance(saved_metadata, dict):
        for key, metadata in saved_metadata.items():
            if (
                isinstance(key, str)
                and key.startswith(("node:", "channel:"))
                and isinstance(metadata, dict)
            ):
                chat_metadata[key] = {
                    "archived": metadata.get("archived") is True,
                    "pinned": metadata.get("pinned") is True,
                    "last_read_ts": float(metadata.get("last_read_ts") or 0),
                }


def save_chat_store():
    temporary_path = CHAT_HISTORY_PATH.with_suffix(".json.tmp")
    store = {
        "chats": dict(chat_history),
        "metadata": chat_metadata,
        "blocked": sorted(blocked_senders),
    }
    try:
        CHAT_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary_path.write_text(json.dumps(store, indent=2) + "\n", encoding="utf-8")
        temporary_path.replace(CHAT_HISTORY_PATH)
    except OSError as error:
        log_to_dash(f"Failed to save chat history: {error}")
        return False
    return True


load_chat_store()


def write_log_file(line):
    try:
        LOG_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
        if LOG_FILE_PATH.exists() and LOG_FILE_PATH.stat().st_size > LOG_FILE_MAX_BYTES:
            LOG_FILE_PATH.replace(LOG_FILE_PATH.with_name("app.log.1"))
        with LOG_FILE_PATH.open("a", encoding="utf-8") as log_file:
            log_file.write(line.replace("\n", " | ") + "\n")
    except OSError:
        pass


def read_log_file():
    lines = []
    for path in (LOG_FILE_PATH.with_name("app.log.1"), LOG_FILE_PATH):
        try:
            lines.extend(path.read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            continue
    return lines[-LOG_VIEW_MAX_LINES:]


def log_to_dash(message):
    formatted = f"[{datetime.now():%I:%M:%S %p}] {message}"
    print(formatted)
    app_state["logs"].append(formatted)
    app_state["logs"] = app_state["logs"][-50:]
    write_log_file(f"[{datetime.now():%Y-%m-%d %I:%M:%S %p}] {message}")


def record_trace_event(kind, direction, target_id):
    target_id = str(target_id)
    collection = app_state["contacts"] if kind == "direct" else app_state["channels"]
    entry = next(
        (
            value
            for key, value in collection.items()
            if str(key) == target_id
            or (
                kind == "direct"
                and (
                    str(key).startswith(target_id)
                    or target_id.startswith(str(key))
                )
            )
        ),
        {},
    )
    trace_events = app_state["trace_events"]
    event_id = trace_events[-1]["id"] + 1 if trace_events else 1
    trace_events.append({
        "id": event_id,
        "timestamp": datetime.now().strftime("%I:%M:%S %p"),
        "kind": kind,
        "direction": direction,
        "target_id": target_id,
        "target_name": display_name(target_id, entry),
    })
    app_state["trace_events"] = trace_events[-60:]


def normalize_entries(payload):
    if isinstance(payload, dict):
        return payload
    if not isinstance(payload, list):
        return {}

    entries = {}
    for item in payload:
        if isinstance(item, str):
            entries[item] = item
        elif isinstance(item, dict):
            entry_id = (
                item.get("id")
                or item.get("pubkey_prefix")
                or item.get("public_key")
                or item.get("index")
            )
            if entry_id is not None:
                entries[str(entry_id)] = item
    return entries


def display_name(entry_id, entry):
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        for key in (
            "name", "display_name", "node_name", "adv_name",
            "advertisement_name", "callsign", "alias", "username",
        ):
            if entry.get(key):
                return str(entry[key])
        if isinstance(entry.get("contact"), dict):
            return display_name(entry_id, entry["contact"])
    return f"Node {entry_id}"


def coordinates_from_entry(entry):
    if not isinstance(entry, dict):
        return None

    candidates = [entry]
    for key in ("position", "location", "gps", "telemetry", "contact"):
        nested = entry.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)

    for candidate in candidates:
        latitude = candidate.get(
            "latitude",
            candidate.get("lat", candidate.get("adv_lat")),
        )
        longitude = candidate.get(
            "longitude",
            candidate.get("lon", candidate.get("lng", candidate.get("adv_lon"))),
        )
        if latitude is None or longitude is None:
            latitude = candidate.get("latitude_i")
            longitude = candidate.get("longitude_i")
            if latitude is not None and longitude is not None:
                latitude = float(latitude) / 10_000_000
                longitude = float(longitude) / 10_000_000
        try:
            latitude = float(latitude)
            longitude = float(longitude)
        except (TypeError, ValueError):
            continue
        if -90 <= latitude <= 90 and -180 <= longitude <= 180:
            return latitude, longitude
    return None


def chat_key(target_type, target):
    raw = str(target or "").strip()
    if target_type == "channel":
        ch = (app_state.get("channels") or {}).get(raw)
        if isinstance(ch, dict):
            ch_name = str(ch.get("name") or ch.get("channel_name") or "").strip().lower()
            if ch_name:
                return f"channel:{ch_name}"
    return f"{target_type}:{raw}"


def resolve_contact_id(candidate):
    """Map a raw sender id/pubkey prefix to the same contact key used by /api/peers.

    Incoming packets identify the sender by a short pubkey prefix, while the
    dashboard's node list keys chats by the full contact id, so without this
    the two never line up and dashboard-sent replies vanish from the thread.
    """
    candidate_str = str(candidate)
    if candidate_str in app_state["contacts"]:
        return candidate_str
    for contact_id, entry in app_state["contacts"].items():
        contact = entry.get("contact", entry) if isinstance(entry, dict) else {}
        public_key = contact.get("public_key") if isinstance(contact, dict) else None
        if public_key and (
            str(public_key).startswith(candidate_str)
            or candidate_str.startswith(str(public_key))
        ):
            return str(contact_id)
    return candidate_str


class SingleMessage(str):
    """A reply sent as one packet with no [n/m] part markers, trimmed to fit."""


def split_reply_into_messages(reply, prefix="", max_parts=None):
    if isinstance(reply, SingleMessage):
        budget = MAX_SINGLE_MESSAGE_LENGTH - len(prefix.encode("utf-8"))
        text = reply.encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip(" ,;:.")
        return [f"{prefix}{text}"]
    if len(reply) + len(prefix) <= MAX_MESHCORE_MESSAGE_LENGTH:
        return [f"{prefix}{reply}"]

    content_length = MAX_MESHCORE_MESSAGE_LENGTH - 10 - len(prefix)
    parts = []
    remaining = reply
    while remaining:
        split_at = min(content_length, len(remaining))
        if split_at < len(remaining):
            word_boundary = remaining.rfind("\n", 0, split_at)
            if word_boundary <= 0:
                word_boundary = remaining.rfind(" ", 0, split_at)
            if word_boundary > 0:
                boundary_split = word_boundary + 1
                parts_after_boundary = math.ceil(
                    (len(remaining) - boundary_split) / content_length
                )
                available_parts = None if max_parts is None else max_parts - len(parts) - 1
                if available_parts is None or parts_after_boundary <= available_parts:
                    split_at = boundary_split
        parts.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].lstrip()

    part_count = len(parts)
    return [
        f"[{part_number}/{part_count}] {prefix}{part}"
        for part_number, part in enumerate(parts, start=1)
    ]


def limit_ai_reply(reply, max_length):
    if len(reply) <= max_length:
        return reply

    shortened = reply[:max_length - 3]
    sentence_end = max(shortened.rfind(". "), shortened.rfind("! "), shortened.rfind("? "))
    if sentence_end >= max_length // 2:
        shortened = shortened[:sentence_end + 1]
    else:
        shortened = shortened.rsplit(" ", 1)[0]
    return shortened.rstrip(" ,;:") + "..."


def parse_channel_sender(text):
    match = re.match(r"^\s*(?:\[([^\]]{1,40})\]|([^:\r\n\[]{1,40}):)\s", text)
    return (match.group(1) or match.group(2)).strip() if match else ""


def reception_info(packet):
    info = {}
    src = packet
    path_len = packet.get("path_len")
    if not (isinstance(path_len, int) and 0 < path_len < 64):
        now = time.time()
        for log in reversed(globals().get("_RECENT_RX_LOGS", [])):
            if now - log.get("_ts", 0) <= 3.5 and isinstance(log.get("path_len"), int) and 0 < log["path_len"] < 64:
                src = log
                path_len = log["path_len"]
                break
    hmode = src.get("path_hash_mode") if isinstance(src.get("path_hash_mode"), int) else packet.get("path_hash_mode")
    hsize = src.get("path_hash_size") if isinstance(src.get("path_hash_size"), int) else packet.get("path_hash_size")
    hash_bytes = (hmode + 1) if isinstance(hmode, int) and hmode in (0, 1, 2) else (hsize if hsize in (1, 2, 3) else None)
    if hash_bytes in (1, 2, 3):
        info["path_hash_bytes"] = hash_bytes
    if isinstance(path_len, int) and 0 <= path_len < 64:
        info["path_len"] = path_len
    snr = packet.get("SNR")
    if isinstance(snr, (int, float)):
        info["snr"] = snr
    if "path_len" in info:
        hmode = src.get("path_hash_mode")
        hsize = src.get("path_hash_size")
        hash_bytes = (hmode + 1) if isinstance(hmode, int) and hmode in (0, 1, 2) else (hsize if hsize in (1, 2, 3) else None)
        if hash_bytes in (1, 2, 3):
            info["path_hash_bytes"] = hash_bytes
        nodes = path_nodes(
            src.get("path"),
            info["path_len"],
            hash_bytes,
        )
        if nodes and "path_hash_bytes" not in info:
            first_n = nodes.pop(0)
            nodes.insert(0, first_n)
            first_h = first_n.get("hash") if isinstance(first_n, dict) else str(first_n)
            if first_h:
                info["path_hash_bytes"] = max(1, min(3, len(str(first_h)) // 2))
        if nodes:
            info["path_nodes"] = nodes
    return info


def add_chat_message(target_type, target, direction, text, info=None):
    key = chat_key(target_type, target)
    now = datetime.now()
    message = {
        "id": secrets.token_hex(6),
        **(info or {}),
        "direction": direction,
        "text": text,
        "status": "sent" if direction == "outgoing" else "received",
        "timestamp": now.strftime("%I:%M:%S %p"),
        "sort_timestamp": now.timestamp(),
    }
    chat_history[key].append(message)
    chat_history[key] = chat_history[key][-100:]
    save_chat_store()
    if direction == "outgoing":
        try:
            _, _self_name, _, _ = _resolve_gateway_meta()
            if target_type == "channel":
                _ch_entry = next((v for k, v in (app_state.get("channels") or {}).items() if str(k) == str(target)), None)
                _ch_label = display_name(str(target), _ch_entry) if _ch_entry is not None else f"#{target}"
                queue_led_banner(f"[{_ch_label}] {_self_name}: {text}", kind="channel")
            else:
                _nd_entry = find_contact_entry(str(target))
                _nd_label = display_name(str(target), _nd_entry) if _nd_entry is not None else str(target)[:8]
                queue_led_banner(f"{_self_name} -> {_nd_label}: {text}", kind="dm")
        except Exception:
            pass
    if direction == "incoming":
        app_state["incoming_message_count"] += 1

        sender_name = ""
        channel_name = ""
        body = text
        if target_type == "channel":
            entry = next(
                (value for key, value in app_state["channels"].items() if str(key) == str(target)),
                None,
            )
            channel_name = display_name(target, entry) if entry is not None else f"Channel {target}"
            sender_match = re.match(r"^\s*(?:\[([^\]]{1,40})\]|([^:\r\n\[]{1,40}):)\s*(.*)$", text, re.DOTALL)
            if sender_match:
                sender_name = (sender_match.group(1) or sender_match.group(2)).strip()
                body = sender_match.group(3)
                message["sender_name"] = sender_name
                message["text"] = body
                save_chat_store()
        else:
            entry = app_state["contacts"].get(str(target))
            sender_name = str((info or {}).get("sender_name") or "").strip() or (display_name(target, entry) if entry is not None else f"Node {str(target)[:8]}")
        app_state["latest_incoming_message"] = {
            "type": target_type,
            "target": str(target),
            "sender": sender_name,
            "channel": channel_name,
            "text": body[:120],
        }
    return message


def update_chat_message_status(message, status):
    message["status"] = status
    save_chat_store()


def get_chat_metadata(target_type, target):
    key = chat_key(target_type, target)
    metadata = chat_metadata.get(key, {})
    last_read = float(metadata.get("last_read_ts") or 0)
    msgs = chat_history.get(key, [])
    if last_read <= 0 and msgs:
        last_read = max((float(m.get("sort_timestamp") or 0) for m in msgs), default=time.time())
        chat_metadata.setdefault(key, {})["last_read_ts"] = last_read
    unread = 0
    for msg in msgs:
        if msg.get("direction") == "outgoing":
            continue
        if target_type == "channel" and parse_channel_sender(msg.get("text", "")).casefold() in blocked_senders:
            continue
        ts = float(msg.get("sort_timestamp") or 0)
        if ts > last_read:
            unread += 1
    return {
        "archived": metadata.get("archived", False),
        "pinned": metadata.get("pinned", False),
        "unread_count": unread,
    }


def parse_lpp_telemetry(telemetry):
    values = {
        "battery": None,
        "battery_mv": None,
        "latitude": None,
        "longitude": None,
    }

    if isinstance(telemetry, dict):
        telemetry = telemetry.get("lpp", [])

    for item in telemetry or []:
        sensor_type = item.get("type")
        sensor_value = item.get("value")

        if sensor_type == "percentage":
            values["battery"] = sensor_value
        elif sensor_type == "voltage":
            values["battery_mv"] = round(float(sensor_value) * 1000)
        elif sensor_type == "gps" and isinstance(sensor_value, dict):
            coordinates = coordinates_from_entry(sensor_value)
            if coordinates:
                values["latitude"], values["longitude"] = coordinates

    return values


def battery_percentage(battery_mv):
    if battery_mv is None:
        return None

    percentage = (
        (float(battery_mv) - BATTERY_MIN_MV)
        * 100
        / (BATTERY_MAX_MV - BATTERY_MIN_MV)
    )

    return round(max(0, min(100, percentage)))


def system_battery_percentage():
    for supply_path in Path("/sys/class/power_supply").glob("*"):
        try:
            if (supply_path / "type").read_text(encoding="utf-8").strip() != "Battery":
                continue
            percentage = int((supply_path / "capacity").read_text(encoding="utf-8").strip())
            return max(0, min(100, percentage))
        except (OSError, ValueError):
            continue
    return None


def format_model_size(size_bytes):
    if not size_bytes or size_bytes <= 0:
        return ""
    try:
        b = float(size_bytes)
        for unit in ["B", "KB", "MB", "GB", "TB"]:
            if b < 1024.0:
                return f"{b:.1f} {unit}" if unit != "B" else f"{int(b)} B"
            b /= 1024.0
        return f"{b:.1f} PB"
    except Exception:
        return ""


def get_model_name(m):
    name = getattr(m, "model", None) or getattr(m, "name", None)
    if not name and hasattr(m, "get"):
        name = m.get("model") or m.get("name")
    return str(name) if name else None


def get_model_size(m):
    size = getattr(m, "size", None)
    if size is None and hasattr(m, "get"):
        size = m.get("size")
    return size if isinstance(size, (int, float)) else None


async def fetch_available_models():
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(executor, ollama.list)
    raw_models = getattr(result, "models", None)
    if raw_models is None and hasattr(result, "get"):
        raw_models = result.get("models", [])
    raw_models = raw_models or []

    models = []
    models_info = []
    for m in raw_models:
        name = get_model_name(m)
        if name:
            models.append(name)
            models_info.append({
                "name": name,
                "size": format_model_size(get_model_size(m)),
                "size_bytes": get_model_size(m),
            })
    if models:
        app_state["available_models"] = models
    app_state["models_info"] = models_info
    app_state["ollama_running"] = True


async def update_available_models():
    global ollama_process

    try:
        await fetch_available_models()
        return
    except Exception as initial_error:
        ollama_executable = shutil.which("ollama")
        if ollama_executable is None:
            log_to_dash(
                "Ollama is not installed or running. Install Ollama, then restart "
                f"the dashboard. Details: {initial_error}"
            )
            return

    if ollama_process is None or ollama_process.poll() is not None:
        try:
            ollama_process = subprocess.Popen(
                [ollama_executable, "serve"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            log_to_dash(f"Failed to start Ollama: {error}")
            return

    for _ in range(30):
        await asyncio.sleep(1)
        try:
            await fetch_available_models()
            log_to_dash("Ollama server is ready.")
            return
        except Exception:
            continue

    log_to_dash(
        "Could not connect to Ollama after starting it. Check the Ollama server "
        "and confirm it is listening on 127.0.0.1:11434."
    )


async def stop_ollama_server():
    """Stop the local Ollama server to save power, without crashing the dashboard.

    generate_ai_response() already treats any ollama.chat() failure as a soft
    error, so replies simply fall back to "I could not process that message."
    while the server is off instead of the dashboard crashing.
    """
    global ollama_process

    if ollama_process is not None and ollama_process.poll() is None:
        ollama_process.terminate()
        try:
            ollama_process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            ollama_process.kill()
        ollama_process = None
        app_state["ollama_running"] = False
        log_to_dash("Ollama server stopped to save power.")
        return

    # Not a process we spawned (e.g. started manually or by another session);
    # ask any running instance to exit gracefully rather than force-killing it.
    ollama_executable = shutil.which("ollama")
    if ollama_executable is None:
        app_state["ollama_running"] = False
        return
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(
        executor,
        lambda: subprocess.run(
            ["pkill", "-f", "ollama serve"], capture_output=True, check=False
        ),
    )
    app_state["ollama_running"] = False
    log_to_dash("Ollama server stopped to save power.")


def _time_in_window(now, start_time, end_time):
    if start_time == end_time:
        return True
    if start_time < end_time:
        return start_time <= now < end_time
    # Window wraps past midnight (e.g. 22:00 to 06:00).
    return now >= start_time or now < end_time


async def ollama_schedule_loop():
    """Turn Ollama on/off automatically to match the configured time window."""
    while True:
        try:
            schedule = app_config["ollama"]
            if schedule["schedule_enabled"] and not system_sleep_active():
                start_time = datetime.strptime(schedule["start_time"], "%H:%M").time()
                end_time = datetime.strptime(schedule["end_time"], "%H:%M").time()
                should_run = _time_in_window(datetime.now().time(), start_time, end_time)
                if should_run and not app_state["ollama_running"]:
                    log_to_dash("Scheduled window started; turning Ollama on.")
                    await update_available_models()
                elif not should_run and app_state["ollama_running"]:
                    log_to_dash("Scheduled window ended; turning Ollama off.")
                    await stop_ollama_server()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log_to_dash(f"Ollama schedule check failed: {error}")
        await asyncio.sleep(60)



class ContactRetrievalError(RuntimeError):
    def __init__(self, payload):
        super().__init__(str(payload))
        self.payload = payload


async def get_contacts_snapshot(instance):
    events = asyncio.Queue()
    subscriptions = []
    received_contacts = set()
    try:
        for event_type in (EventType.NEXT_CONTACT, EventType.CONTACTS, EventType.ERROR):
            subscriptions.append(instance.subscribe(event_type, events.put_nowait))
        await instance.commands.get_contacts_async()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 180
        while True:
            try:
                step_to = 4.0 if not received_contacts else min(20, max(0, deadline - loop.time()))
                event = await asyncio.wait_for(events.get(), timeout=step_to)
            except asyncio.TimeoutError:
                if received_contacts and app_state.get("contacts"):
                    log_to_dash(f"Contact list sync completed with {len(received_contacts)} contacts (trailing END frame missed).")
                    return dict(app_state["contacts"])
                raise TimeoutError(
                    f"contact list timed out after receiving {len(received_contacts)} contacts"
                ) from None
            if event.type == EventType.CONTACTS:
                return normalize_entries(event.payload)
            if event.type == EventType.NEXT_CONTACT and isinstance(event.payload, dict):
                public_key = event.payload.get("public_key")
                if public_key:
                    received_contacts.add(str(public_key))
                    if instance is meshcore_instance and app_state["is_connected"]:
                        app_state["contacts"][str(public_key)] = event.payload
            if event.type == EventType.ERROR:
                raise ContactRetrievalError(event.payload)
    finally:
        for subscription in subscriptions:
            subscription.unsubscribe()


async def refresh_contacts():
    if not meshcore_instance or not app_state["is_connected"]:
        return
    instance = meshcore_instance
    for attempt in range(3):
        if instance is not meshcore_instance or not app_state["is_connected"]:
            return
        try:
            async with paced_hardware_lock():
                contacts = await get_contacts_snapshot(instance)
            if instance is meshcore_instance and app_state["is_connected"]:
                app_state["contacts"] = contacts
                _persist_peers_cache()
            return
        except ContactRetrievalError as error:
            payload = error.payload
            busy = isinstance(payload, dict) and (
                payload.get("error_code") == 4 or payload.get("code_string") == "ERR_CODE_BAD_STATE"
            )
            if busy and attempt < 2 and instance is meshcore_instance and app_state["is_connected"]:
                log_to_dash("Radio busy while fetching nodes; retrying in 3s...")
                await asyncio.sleep(3)
                continue
            log_to_dash(f"Failed to fetch nodes: {error}")
            return
        except Exception as error:
            log_to_dash(f"Failed to fetch nodes: {error}")
            return


def is_private_mesh_channel(channel_name, channel_secret):
    if not isinstance(channel_name, str) or not isinstance(channel_secret, (bytes, bytearray)):
        return False
    if len(channel_secret) != 16:
        return False
    public_secret = hashlib.sha256(channel_name.encode("utf-8")).digest()[:16]
    return bytes(channel_secret) != public_secret


async def refresh_device_limits():
    if not meshcore_instance or not app_state["is_connected"]:
        return
    query = getattr(meshcore_instance.commands, "send_device_query", None)
    if query is None:
        return
    try:
        async with paced_hardware_lock():
            result = await query()
        if result.type == EventType.ERROR or not isinstance(result.payload, dict):
            return
        for key in ("max_contacts", "max_channels"):
            value = result.payload.get(key)
            if isinstance(value, int) and value > 0:
                app_state["limits"][key] = value
    except Exception as error:
        log_to_dash(f"Could not read device limits: {error}")


async def refresh_channels(saved_only=False):
    if not meshcore_instance or not app_state["is_connected"]:
        return

    instance = meshcore_instance
    commands = instance.commands

    getter = getattr(commands, "get_channel", None)
    if getter is None:
        return

    channels = dict(app_state["channels"]) if saved_only else {}
    seen_channels = set()
    failed_queries = 0
    try:
        channel_limit = app_state["limits"].get("max_channels")
        if not isinstance(channel_limit, int) or channel_limit <= 0:
            channel_limit = MAX_CHANNELS
        channel_limit = min(channel_limit, MAX_CHANNELS)
        if saved_only:
            channel_indices = sorted({
                entry["channel_idx"] for entry in channels.values()
                if isinstance(entry, dict)
                and isinstance(entry.get("channel_idx"), int)
                and 0 <= entry["channel_idx"] < channel_limit
            })
        else:
            channel_indices = range(channel_limit)
        for channel_index in channel_indices:
            if instance is not meshcore_instance or not app_state["is_connected"]:
                return
            try:
                # Lock per-channel (not the whole scan) so a long scan of
                # many empty channels doesn't block message sends for tens
                # of seconds. BLE round-trips can exceed a second right after
                # connecting, so allow more slack than the 1s used previously.
                async with paced_hardware_lock():
                    result = await asyncio.wait_for(
                        getter(channel_index),
                        timeout=3.0,
                    )
            except asyncio.TimeoutError:
                # Empty or unavailable channels commonly timeout; silence this
                # noise so the console remains readable while the scan continues.
                failed_queries += 1
                continue

            if result.type == EventType.ERROR:
                failed_queries += 1
                continue
            if not result.payload:
                continue
            if instance is not meshcore_instance or not app_state["is_connected"]:
                return

            raw_channel_name = result.payload.get("channel_name", "")
            if not isinstance(raw_channel_name, str):
                continue
            channel_name = raw_channel_name.strip()
            if not channel_name and saved_only:
                channels.pop(str(channel_index), None)
                app_state["channels"].pop(str(channel_index), None)
                continue
            channel_secret = result.payload.get("channel_secret")
            if not isinstance(channel_secret, (bytes, bytearray)):
                channel_secret = None
            else:
                channel_secret = bytes(channel_secret)
            channel_key = (channel_name.casefold(), channel_secret)

            # Some devices report the same channel (e.g. "Public") at more
            # than one index; keep only the first one so it isn't listed twice.
            if channel_name and channel_key not in seen_channels:
                seen_channels.add(channel_key)
                channels[str(channel_index)] = {
                    "name": channel_name,
                    "channel_idx": channel_index,
                    "is_private": is_private_mesh_channel(
                        raw_channel_name, channel_secret
                    ),
                }
                app_state["channels"][str(channel_index)] = channels[str(channel_index)]

        if instance is not meshcore_instance or not app_state["is_connected"]:
            return
        if not saved_only and not channels and app_state["channels"]:
            # Every channel timed out/errored this pass; keep the last known
            # good list instead of blanking the dashboard on a flaky scan.
            log_to_dash("Channel scan returned nothing; keeping previous channel list.")
        elif not saved_only and not channels and failed_queries == len(channel_indices):
            log_to_dash("Could not read any channels: all channel requests timed out or failed.")
        else:
            app_state["channels"] = channels
    except Exception as error:
        log_to_dash(f"Failed to fetch channels: {error}")


async def refresh_gateway_telemetry():
    if not meshcore_instance or not app_state["is_connected"]:
        return

    request_self_telemetry = None  # Avoid serial drop on Keymind Cascade
    request_self_info = None  # Avoid duplicate APP_START handshake on Keymind Cascade

    request_battery = None  # Avoid serial drop on Cascadian firmware

    gateway_values = {}

    if request_self_telemetry is not None:
        try:
            async with paced_hardware_lock():
                result = await request_self_telemetry()

            if result.type != EventType.ERROR:
                gateway_values = parse_lpp_telemetry(result.payload)

        except Exception as error:
            log_to_dash(f"Gateway telemetry request failed: {error}")

    if request_self_info is not None:
        try:
            async with paced_hardware_lock():
                result = await request_self_info()
            if result.type != EventType.ERROR and result.payload:
                latitude = result.payload.get("adv_lat")
                longitude = result.payload.get("adv_lon")
                coordinates = None
                if latitude not in (None, 0, 0.0) and longitude not in (None, 0, 0.0):
                    coordinates = coordinates_from_entry({
                        "latitude": latitude,
                        "longitude": longitude,
                    })
                if coordinates and gateway_values.get("latitude") is None:
                    gateway_values["latitude"], gateway_values["longitude"] = coordinates
        except Exception as error:
            log_to_dash(f"Gateway position request failed: {error}")

    if request_battery is not None:
        try:
            async with paced_hardware_lock():
                result = await request_battery()

            if (
                result.type != EventType.ERROR
                and result.payload
                and gateway_values.get("battery_mv") is None
            ):
                gateway_values["battery_mv"] = result.payload.get("level")

        except Exception as error:
            log_to_dash(f"Gateway battery request failed: {error}")

    if gateway_values.get("battery") is None:
        gateway_values["battery"] = battery_percentage(
            gateway_values.get("battery_mv")
        )

    if gateway_values:
        gateway_values["updated"] = datetime.now().isoformat()
        app_state["gateway_telemetry"] = gateway_values


WEATHER_CODES = {
    0: "clear",
    1: "mostly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "fog",
    48: "freezing fog",
    51: "light drizzle",
    53: "drizzle",
    55: "heavy drizzle",
    56: "freezing drizzle",
    57: "heavy freezing drizzle",
    61: "light rain",
    63: "rain",
    65: "heavy rain",
    66: "freezing rain",
    67: "heavy freezing rain",
    71: "light snow",
    73: "snow",
    75: "heavy snow",
    77: "snow grains",
    80: "light rain showers",
    81: "rain showers",
    82: "heavy rain showers",
    85: "light snow showers",
    86: "heavy snow showers",
    95: "thunderstorm",
    96: "thunderstorm with hail",
    99: "thunderstorm with heavy hail",
}


def weather_emoji(code):
    code = int(code)
    if code == 0:
        return "🌞"
    if code in (1, 2):
        return "⛅"
    if code == 3:
        return "☁"
    if code in (45, 48):
        return "🌫"
    if code in (71, 73, 75, 77, 85, 86):
        return "❄"
    if code >= 95:
        return "⚡"
    if code >= 51:
        return "🌧"
    return ""


def wind_arrow(degrees_from):
    """Arrow pointing the way the wind is blowing (the API reports where it comes from)."""
    if degrees_from is None:
        return ""
    arrows = "↑↗→↘↓↙←↖"
    return arrows[round(((float(degrees_from) + 180) % 360) / 45) % 8]


async def geocode_location(session, location):
    # Open-Meteo's geocoding search wants just a place name, so a combined
    # "city state"/"city country" string (e.g. "hartford connecticut") often
    # returns no matches. Retry with trailing words dropped, but don't shrink
    # past 2 words unless the whole location was 1-2 words to begin with --
    # otherwise stray words from an unrelated sentence ("the", "for") can
    # fuzzy-match a real place and produce a bogus weather reply.
    words = location.split()
    minimum_words = 1 if len(words) <= 2 else 2
    for word_count in range(len(words), minimum_words - 1, -1):
        candidate = " ".join(words[:word_count])
        async with session.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": candidate, "count": 1, "language": "en", "format": "json"},
        ) as response:
            response.raise_for_status()
            places = (await response.json()).get("results", [])
        if places:
            return places[0]
    return None


# Words that can end up looking like a "location" after prompt parsing but
# are never actually place names, so treat them as no location found.
NON_LOCATION_WORDS = {
    "weather", "forecast", "temperature", "conditions", "today", "tonight",
    "tomorrow", "now", "here", "there", "it", "this", "that", "the", "a", "an",
}


def is_plausible_location(location):
    if not location or len(location.split()) > 5:
        return False
    words = {word.casefold() for word in re.findall(r"[a-z']+", location, re.IGNORECASE)}
    return bool(words - NON_LOCATION_WORDS)


async def fetch_weather_response(prompt, sender_id=None):
    command = re.fullmatch(r"\s*(?:wx|weather)\b[\s:,]*(.*?)\s*", prompt, re.IGNORECASE | re.DOTALL)
    if command is None:
        return None
    usage = "Usage: wx <zip code> or wx local. Add 'forecast', 'weekly' or 'c' for more."
    argument = re.sub(r"\b(?:celsius|metric|forecast|weekly|c)\b", "", command.group(1), flags=re.IGNORECASE).strip()
    if not argument:
        return usage
    local_requested = argument.lower() == "local"
    zip_match = re.fullmatch(r"\d{5}(?:-\d{4})?", argument)
    location = None if local_requested or zip_match else argument
    if location and not is_plausible_location(location):
        return usage
    use_metric = bool(re.search(
        r"\b(?:celsius|centigrade|metric|kmh|kph|kilometers? per hour|"
        r"kilometres? per hour|c)\b|°\s*c\b",
        prompt,
        re.IGNORECASE,
    ))
    forecast_requested = bool(
        re.search(r"\b(?:forecast|tomorrow|next few days|this week)\b", prompt, re.IGNORECASE)
    )
    weekly_requested = bool(re.search(r"\bweekly\b", prompt, re.IGNORECASE))
    temperature_unit = "celsius" if use_metric else "fahrenheit"
    wind_speed_unit = "kmh" if use_metric else "mph"

    try:
        async with ClientSession(timeout=ClientTimeout(total=10)) as session:
            if zip_match:
                async with session.get(
                    f"https://api.zippopotam.us/us/{argument[:5]}"
                ) as response:
                    if response.status == 404:
                        return f"I couldn't find zip code {argument[:5]}."
                    response.raise_for_status()
                    zip_place = (await response.json())["places"][0]
                latitude = float(zip_place["latitude"])
                longitude = float(zip_place["longitude"])
                location_label = f"{zip_place['place name']}, {zip_place['state abbreviation']} {argument[:5]}"
            elif location:
                place = await geocode_location(session, location)
                if not place:
                    return f"I couldn't find {location}. Try wx <zip code>."
                latitude = place["latitude"]
                longitude = place["longitude"]
                location_label = ", ".join(
                    str(place[key]) for key in ("name", "admin1", "country") if place.get(key)
                )
            else:
                local_city = app_config["weather"]["city"]
                local_place = None
                if local_city:
                    local_place = await geocode_location(
                        session, f"{local_city} {app_config['weather']['state']}".strip()
                    )
                if local_place:
                    latitude = local_place["latitude"]
                    longitude = local_place["longitude"]
                    location_label = ", ".join(
                        str(local_place[key]) for key in ("name", "admin1") if local_place.get(key)
                    )
                else:
                    telemetry = app_state["gateway_telemetry"]
                    latitude = telemetry.get("latitude")
                    longitude = telemetry.get("longitude")
                    if latitude is None or longitude is None:
                        return "No local location set. Set a weather city in the app settings."
                    location_label = "the gateway location"

            async with session.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": latitude,
                    "longitude": longitude,
                    "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m,wind_direction_10m",
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min",
                    "forecast_days": 7 if weekly_requested else 3,
                    "temperature_unit": temperature_unit,
                    "wind_speed_unit": wind_speed_unit,
                    "timezone": "auto",
                },
            ) as response:
                response.raise_for_status()
                weather = await response.json()

        current = weather["current"]
        temperature_label = "C" if use_metric else "F"
        wind_label = "km/h" if use_metric else "mph"
        code = int(current["weather_code"])
        answer = (
            f"{location_label}: {current['temperature_2m']:.0f}{temperature_label} "
            f"(feels {current['apparent_temperature']:.0f}), "
            f"{weather_emoji(code)}{WEATHER_CODES.get(code, 'unknown')}, "
            f"humidity {current['relative_humidity_2m']}%, "
            f"wind {wind_arrow(current.get('wind_direction_10m'))}{current['wind_speed_10m']:.0f}{wind_label}"
        )
        if weekly_requested:
            daily = weather["daily"]
            days = " ".join(
                f"{datetime.strptime(date, '%Y-%m-%d').strftime('%a')}"
                f"{weather_emoji(day_code)} {high:.0f}/{low:.0f}"
                for date, high, low, day_code in zip(
                    daily["time"], daily["temperature_2m_max"],
                    daily["temperature_2m_min"], daily["weather_code"],
                )
            )
            answer = f"{location_label.split(',')[0]} {temperature_label}: {days}"
        elif forecast_requested:
            daily = weather["daily"]
            for index, day_name in enumerate(("Today", "Tmrw")):
                answer += (
                    f". {day_name} {daily['temperature_2m_max'][index]:.0f}/"
                    f"{daily['temperature_2m_min'][index]:.0f}{temperature_label} "
                    f"{weather_emoji(daily['weather_code'][index])}"
                ).rstrip()
        return SingleMessage(answer)
    except Exception as error:
        log_to_dash(f"Live weather lookup failed: {error}")
        return "I couldn't retrieve live weather right now, so I don't want to guess. Please try again shortly."


def sync_generate(messages, model, max_chars=None):
    use_model = model or bot_settings.get("model") or DEFAULT_MODEL
    options = {"temperature": 0.65, "num_ctx": 1024, "repeat_penalty": 1.15}
    if max_chars:
        options["num_predict"] = min(110, max(48, max_chars // 5 + 16))
    payload = json.dumps({
        "model": use_model,
        "messages": messages,
        "stream": False,
        "keep_alive": "30m",
        "options": options,
    }).encode("utf-8")
    req = urllib.request.Request(
        "http://" + "127.0.0.1" + ":11434/api/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=35.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["message"]["content"]


def looks_like_gibberish(text, prompt=""):
    letters = [char for char in text if char.isalpha()]
    if len(letters) < 12:
        return False
    prompt_has_foreign = any(char.isalpha() and ord(char) > 0x24F for char in prompt)
    foreign = sum(1 for char in letters if ord(char) > 0x24F)
    if foreign and not prompt_has_foreign:
        return True
    words = re.findall(r"[^\W\d_]+", text.lower())
    if len(words) >= 8:
        counts = {}
        for word in words:
            counts[word] = counts.get(word, 0) + 1
        if len(counts) / len(words) < 0.5 or max(counts.values()) / len(words) > 0.25:
            return True
    raw_words = text.split()
    camel_mix = sum(1 for word in raw_words if re.search(r"[a-z][A-Z]|[A-Za-z][^\x00-\x7f]", word))
    return len(raw_words) > 8 and camel_mix / len(raw_words) > 0.25


def clear_chat_memory_reply(sender_id, prompt):
    if not re.search(
        r"\b(?:clear|forget|reset|wipe|erase)\b.*\b(?:chat|conversation)?\s*"
        r"(?:memory|history)\b",
        prompt,
        re.IGNORECASE,
    ):
        return None
    conversation_history.pop(sender_id, None)
    return "Done. I've cleared our chat memory."


def update_greeting_setting_from_message(prompt, channel_id=None):
    global app_config, bot_settings

    match = re.fullmatch(
        r"\s*(?:\[[^\]]+\]\s*|[^:\r\n]{1,40}:\s*)?/greet\s+(on|off)\s*",
        prompt,
        re.IGNORECASE,
    )
    if match is None:
        return None

    enabled = match.group(1).lower() == "on"
    greet_channel = app_config["bot"].get("greet_channel", "")
    if enabled and channel_id is not None:
        greet_channel = str(channel_id)
        if not greet_channel.isdigit() or int(greet_channel) >= MAX_CHANNELS:
            return "I couldn't identify that channel. Send /greet on in a configured channel."
    if enabled and not greet_channel:
        return "Send /greet on in the channel where you want new-user greetings sent."
    updated_config = {
        **app_config,
        "bot": {
            **app_config["bot"],
            "greet_new_users": enabled,
            "greet_channel": greet_channel,
        },
    }
    try:
        write_app_config(updated_config)
    except OSError as error:
        log_to_dash(f"Failed to save greeting setting: {error}")
        return "I couldn't save the greeting setting to config.json. Check the file permissions."

    app_config = updated_config
    bot_settings = app_config["bot"]
    if enabled:
        return f"New-user greetings are on in channel {greet_channel}."
    return "New-user greetings are off."


def build_help_text():
    tightvnc_part = "" if HEADLESS_MODE else "/tightvnc start|off|restart, "
    return (
        f"Commands: /help, /help settings, /clearmemory, /settings (show), /settings <name> <value>, /systerminal <command>, /restart, /update, /syssleep, /syswakeup, /syswifi status|on|off|scan|connect <SSID> [password]|disconnect|ap [off], /reboot, /sysreboot, /sysshutdown, {tightvnc_part}/power, /fastfetch, "
        "wx <zip>, wx weekly <zip>, wx local, "
        "/greet on|off (in a channel), /bot <question> (in a channel). "
        "/systerminal supports cd, ls, cat, rm, and mv; command working directory is remembered per admin. "
        "System commands work in direct messages from admins only."
    )


HELP_TEXT = build_help_text()
SETTINGS_HELP_TEXT = (
    "/settings names - App: name, personality, length (short|medium|long), model, "
    "theme, autoupdate on|off, city, state, schedule on|off, start HH:MM, end HH:MM. "
    "Device: devname, tx, freq, bw, sf, cr, repeat on|off, lat, lon, gps on|off, "
    "advert flood|zero, synctime, reboot confirm. System: startup on|off (start at boot)."
)
ON_VALUES = {"on", "true", "yes", "1"}
OFF_VALUES = {"off", "false", "no", "0"}


class InternalRequest:
    def __init__(self, payload, restart_delay=0.3):
        self._payload = payload
        self.restart_delay = restart_delay

    async def json(self):
        return self._payload


def is_settings_admin(sender_id):
    sender = str(sender_id).lower()
    return any(
        sender.startswith(admin) or admin.startswith(sender)
        for admin in app_config["bot"].get("admins", [])
    )


def parse_on_off(value):
    value = value.strip().lower()
    if value in ON_VALUES:
        return True
    if value in OFF_VALUES:
        return False
    raise ValueError("Use on or off")


def save_app_config_change(change):
    global app_config, bot_settings
    config = json.loads(json.dumps(app_config))
    change(config)
    config = validate_app_config(config)
    write_app_config(config)
    app_config = config
    bot_settings = app_config["bot"]
    app_state["selected_model"] = app_config["model"]


def app_settings_summary():
    bot = app_config["bot"]
    return (
        f"name={bot['name']}; length={bot['response_length']}; model={app_config['model']}; "
        f"theme={app_config['theme']}; autoupdate={'on' if app_config['auto_update']['enabled'] else 'off'}; "
        f"city={app_config['weather']['city'] or '-'}. See /help settings"
    )


async def run_device_handler(handler, payload):
    response = await handler(InternalRequest(payload))
    data = json.loads(response.text)
    if response.status >= 400:
        raise RuntimeError(data.get("error", "Device request failed"))
    return data



_NEXT_NOAA_RUN_TS = None
_LAST_NOAA_INTERVAL_SECS = None

def _parse_noaa_hms(noaa_cfg: dict) -> tuple[str, int]:
    raw = str((noaa_cfg or {}).get("broadcast_every") or "").strip()
    if raw and ":" in raw:
        parts = [max(0, int(x)) for x in raw.split(":") if x.strip().isdigit()]
        while len(parts) < 3:
            parts.append(0)
        h, m, s = min(99, parts[0]), min(59, parts[1]), min(59, parts[2])
    else:
        h = max(0, min(99, int((noaa_cfg or {}).get("interval_hours", 0) or 0)))
        m = max(0, min(59, int((noaa_cfg or {}).get("interval_minutes", 30) or 0)))
        s = max(0, min(59, int((noaa_cfg or {}).get("interval_seconds", 0) or 0)))
    total = h * 3600 + m * 60 + s
    if total <= 0:
        h, m, s, total = 0, 30, 0, 1800
    return f"{h:02d}:{m:02d}:{s:02d}", total

def _compute_next_noaa_ts(noaa_cfg: dict, total_secs: int, force_reset: bool = False) -> float:
    now_ts = time.time()
    # Anchor to exact local midnight wall-clock grid when total_secs divides 86400 cleanly (e.g. 30m -> :00/:30, 1h -> :00, 6h -> 00/06/12/18)
    if 86400 % total_secs == 0:
        lt = time.localtime(now_ts)
        midnight_ts = now_ts - (lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
        elapsed_today = max(0.0, now_ts - midnight_ts)
        steps = int(elapsed_today // total_secs) + 1
        return midnight_ts + steps * total_secs
    saved_ts = float((noaa_cfg or {}).get("next_run_ts") or 0)
    if not force_reset and saved_ts > now_ts + 1:
        return saved_ts
    nxt = now_ts + total_secs
    if isinstance(noaa_cfg, dict):
        noaa_cfg["next_run_ts"] = nxt
        try:
            write_app_config(app_config)
        except Exception:
            pass
    return nxt

async def _noaa_exact_hms_loop(get_config_fn, send_channel_fn):
    global _NEXT_NOAA_RUN_TS, _LAST_NOAA_INTERVAL_SECS
    while True:
        await asyncio.sleep(1.0)
        cfg = get_config_fn()
        noaa_cfg = cfg.get("noaa") or {}
        if not noaa_cfg.get("enabled", True):
            _NEXT_NOAA_RUN_TS = None
            continue
        _, total_secs = _parse_noaa_hms(noaa_cfg)
        if _NEXT_NOAA_RUN_TS is None or _LAST_NOAA_INTERVAL_SECS != total_secs:
            _LAST_NOAA_INTERVAL_SECS = total_secs
            _NEXT_NOAA_RUN_TS = _compute_next_noaa_ts(noaa_cfg, total_secs)
        if time.time() >= _NEXT_NOAA_RUN_TS:
            _NEXT_NOAA_RUN_TS = _compute_next_noaa_ts(noaa_cfg, total_secs, force_reset=True)
            try:
                subprocess.run(["systemctl", "is-active", "--quiet", "noaa-same.service"]).returncode == 0 and subprocess.run(["sudo", "-n", "systemctl", "stop", "noaa-same.service"], capture_output=True)
                await trigger_noaa_now(cfg, send_channel_fn)
            except Exception as _e:
                log_to_dash(f"NOAA scheduled capture error: {_e}")
            finally:
                if (get_config_fn().get("noaa") or {}).get("same_enabled", True):
                    subprocess.run(["sudo", "-n", "systemctl", "start", "noaa-same.service"], capture_output=True)

_NEXT_BOT_BCAST_TS = None
_LAST_BOT_BCAST_SECS = None

async def trigger_bot_broadcast_now(cfg: dict) -> str:
    bcfg = ((cfg or {}).get("bot") or {}).get("broadcast") or {}
    raw_msg = str(bcfg.get("message") or "").strip() or f"{bot_settings['name']} online — DM or mention me anytime!"
    if raw_msg.lower().startswith("ai:"):
        prompt = raw_msg[3:].strip() or "Share a brief, friendly status check-in for the local mesh radio network."
        text = await generate_ai_response("scheduled-broadcast", prompt)
    else:
        text = raw_msg
    targets = [("channel", str(c), "") for c in (bcfg.get("target_channels") or [])]
    for rm in (bcfg.get("target_room_servers") or []):
        t = rm.get("target") if isinstance(rm, dict) else rm
        pw = rm.get("password", "") if isinstance(rm, dict) else ""
        if t:
            targets.append(("room", str(t), str(pw or "")))
    targets += [("node", str(n), "") for n in (bcfg.get("target_nodes") or []) if n]
    if not targets:
        raise RuntimeError("Select at least one Channel, Room Server, or Node target first.")
    if not meshcore_instance or not app_state["is_connected"]:
        raise RuntimeError("MeshCore radio is not connected.")
    sent_count = 0
    for kind, tgt, pw in targets:
        if kind == "channel":
            parts = split_reply_into_messages(text, prefix=f"{bot_settings['name']}: ")
            async with paced_hardware_lock():
                for part in parts:
                    res, pending, hops = await send_to_target_with_pending_confirmation(tgt, "channel", part)
                    if res.type != EventType.ERROR:
                        m = add_chat_message("channel", tgt, "outgoing", part)
                        update_chat_message_status(m, "sent")
                        schedule_delivery_status_update(m, pending, hops)
                        sent_count += 1
                    await asyncio.sleep(HARDWARE_SEND_INTERVAL)
        else:
            _, contact = find_contact_entry(tgt)
            if contact is None:
                continue
            if kind == "room" and hasattr(meshcore_instance.commands, "send_login_sync"):
                try:
                    async with paced_hardware_lock():
                        sig = inspect.signature(meshcore_instance.commands.send_login_sync)
                        kw = {"min_timeout": 6, "dst_type": 3} if "dst_type" in sig.parameters else {"min_timeout": 6}
                        await asyncio.wait_for(meshcore_instance.commands.send_login_sync(contact, pw, **kw), timeout=15)
                except Exception:
                    pass
            parts = split_reply_into_messages(text)
            async with paced_hardware_lock():
                for part in parts:
                    res, pending, hops = await send_to_target_with_pending_confirmation(tgt, "node", part)
                    if res.type != EventType.ERROR:
                        m = add_chat_message("node", tgt, "outgoing", part)
                        update_chat_message_status(m, "sent")
                        schedule_delivery_status_update(m, pending, hops)
                        sent_count += 1
                    await asyncio.sleep(HARDWARE_SEND_INTERVAL)
    log_to_dash(f"Bot scheduled broadcast sent ({sent_count} packet(s)): {text[:80]}")
    return text

async def _bot_exact_hms_loop(get_config_fn):
    global _NEXT_BOT_BCAST_TS, _LAST_BOT_BCAST_SECS
    while True:
        await asyncio.sleep(1.0)
        cfg = get_config_fn()
        bcfg = ((cfg or {}).get("bot") or {}).get("broadcast") or {}
        if not bcfg.get("enabled", False):
            _NEXT_BOT_BCAST_TS = None
            continue
        _, total_secs = _parse_noaa_hms(bcfg)
        if _NEXT_BOT_BCAST_TS is None or _LAST_BOT_BCAST_SECS != total_secs:
            _LAST_BOT_BCAST_SECS = total_secs
            _NEXT_BOT_BCAST_TS = time.time() + total_secs
        if time.time() >= _NEXT_BOT_BCAST_TS:
            _NEXT_BOT_BCAST_TS = time.time() + total_secs
            try:
                await trigger_bot_broadcast_now(cfg)
            except Exception as _be:
                log_to_dash(f"Bot scheduled broadcast error: {_be}")

async def bot_broadcast_test_handler(request):
    try:
        summary = await trigger_bot_broadcast_now(load_app_config())
        return web.json_response({"ok": True, "summary": summary})
    except Exception as err:
        return web.json_response({"error": str(err)}, status=400)

def sync_noaa_schedule_and_service(noaa_cfg: dict) -> str:
    global _NEXT_NOAA_RUN_TS, _LAST_NOAA_INTERVAL_SECS
    enabled = bool((noaa_cfg or {}).get("enabled", True))
    same_enabled = bool((noaa_cfg or {}).get("same_enabled", True))
    hms_str, total_secs = _parse_noaa_hms(noaa_cfg)
    if isinstance(noaa_cfg, dict):
        noaa_cfg["broadcast_every"] = hms_str
    hours_csv = hms_str
    if not enabled:
        _NEXT_NOAA_RUN_TS = None
        _LAST_NOAA_INTERVAL_SECS = None
    else:
        changed = (_LAST_NOAA_INTERVAL_SECS is not None and _LAST_NOAA_INTERVAL_SECS != total_secs)
        _LAST_NOAA_INTERVAL_SECS = total_secs
        _NEXT_NOAA_RUN_TS = _compute_next_noaa_ts(noaa_cfg, total_secs, force_reset=changed)
    freq = str((noaa_cfg or {}).get("frequency") or "162.400M").strip()
    gain = int((noaa_cfg or {}).get("gain") or 40)
    sames = ",".join(str(c).strip() for c in ((noaa_cfg or {}).get("same_codes") or ["009003"]) if str(c).strip()) or "009003"
    samp_rate = int((noaa_cfg or {}).get("samp_rate") or 1024000)
    direct_sampling = int((noaa_cfg or {}).get("direct_sampling") or 0)
    owrx_cfg_path = Path("/var/lib/openwebrx/settings.json")
    if owrx_cfg_path.exists():
        try:
            owrx_data = json.loads(owrx_cfg_path.read_text(encoding="utf-8"))
            for _dev in (owrx_data.get("sdrs") or {}).values():
                if isinstance(_dev, dict):
                    _dev["rf_gain"] = gain
                    _dev["samp_rate"] = samp_rate
                    _dev["direct_sampling"] = direct_sampling
                    for _prof in (_dev.get("profiles") or {}).values():
                        if isinstance(_prof, dict):
                            _prof["rf_gain"] = gain
                            _prof["samp_rate"] = samp_rate
            owrx_cfg_path.write_text(json.dumps(owrx_data, indent=2) + "\n", encoding="utf-8")
            if subprocess.run(["systemctl", "is-active", "--quiet", "openwebrx"]).returncode == 0:
                subprocess.run(["sudo", "-n", "systemctl", "restart", "openwebrx"], capture_output=True)
        except Exception as _owrx_err:
            log_to_dash(f"OpenWebRX+ settings sync warning: {_owrx_err}")
    svc_path = Path("/etc/systemd/system/noaa-same.service")
    if svc_path.exists():
        try:
            svc_txt = svc_path.read_text(encoding="utf-8")
            svc_txt = re.sub(r"rtl_fm -f \S+ -M fm -s 22050 -g \d+", f"rtl_fm -f {freq} -M fm -s 22050 -g {gain}", svc_txt)
            svc_txt = re.sub(r"--same \S+", f"--same {sames}", svc_txt)
            svc_path.write_text(svc_txt, encoding="utf-8")
            subprocess.run(["sudo", "-n", "systemctl", "daemon-reload"], capture_output=True)
        except Exception as svc_err:
            log_to_dash(f"NOAA service unit update warning: {svc_err}")
    try:
        cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
        kept = [ln for ln in cur.splitlines() if "noaa_worker.py" not in ln and ln.strip()]
        # Managed by exact HH:MM:SS scheduler loop in madhat.py
        new_cron = ("\n".join(kept) + "\n") if kept else ""
        subprocess.run(["crontab", "-"], input=new_cron, text=True, check=True)
        subprocess.run(["sudo", "-n", "systemctl", "enable" if same_enabled else "disable", "--now", "noaa-same.service"], capture_output=True)
        if not same_enabled:
            subprocess.run(["sudo", "-n", "pkill", "-f", "dsame3/dsame.py"], capture_output=True)
            subprocess.run(["sudo", "-n", "pkill", "-f", "rtl_fm -f 162."], capture_output=True)
    except Exception as err:
        log_to_dash(f"NOAA cron/service sync warning: {err}")
    return hours_csv


async def handle_settings_command(sender_id, args):
    parts = args.split(None, 1)
    key = parts[0].lower() if parts else ""
    value = parts[1].strip() if len(parts) > 1 else ""
    if not key:
        return app_settings_summary()
    if not is_settings_admin(sender_id):
        log_to_dash(f"Rejected /settings from non-admin {sender_id}")
        return f"Not allowed. Add \"{str(sender_id)[:12]}\" to bot.admins in config.json."
    if not value and key not in {"advert", "synctime"}:
        return f"Usage: /settings {key} <value>. See /help settings"

    def set_bot(name, text=None):
        return lambda c: c["bot"].__setitem__(name, value if text is None else text)

    try:
        app_changes = {
            "name": set_bot("name"),
            "personality": set_bot("personality", normalize_personality_key(value)),
            "length": set_bot("response_length", value.lower()),
            "model": lambda c: c.__setitem__("model", value),
            "theme": lambda c: c.__setitem__("theme", value.lower()),
            "city": lambda c: c["weather"].__setitem__("city", value),
            "state": lambda c: c["weather"].__setitem__("state", value),
            "start": lambda c: c["ollama"].__setitem__("start_time", value),
            "end": lambda c: c["ollama"].__setitem__("end_time", value),
            "noaa_hours": lambda c: c.setdefault("noaa", {}).__setitem__("hours", [int(x) for x in re.split(r"[,\s]+", value.strip()) if x.strip().isdigit() and 0 <= int(x.strip()) <= 23] or [5, 11, 17, 23]),
            "noaa": lambda c: c.setdefault("noaa", {}).__setitem__("enabled", value.strip().lower() in ("1", "true", "on", "yes", "enable")),
        }
        if key == "autoupdate":
            enabled = parse_on_off(value)
            app_changes[key] = lambda c: c["auto_update"].__setitem__("enabled", enabled)
        elif key == "schedule":
            enabled = parse_on_off(value)
            app_changes[key] = lambda c: c["ollama"].__setitem__("schedule_enabled", enabled)
        if key in app_changes:
            save_app_config_change(app_changes[key])
            log_to_dash(f"Settings changed by {sender_id}: {key}")
            return f"Updated {key}."

        device_values = {
            "devname": lambda: {"name": value},
            "tx": lambda: {"tx_power": int(value)},
            "freq": lambda: {"radio_freq": float(value)},
            "bw": lambda: {"radio_bw": float(value)},
            "sf": lambda: {"radio_sf": int(value)},
            "cr": lambda: {"radio_cr": int(value)},
            "repeat": lambda: {"repeat": parse_on_off(value)},
            "lat": lambda: {"adv_lat": float(value)},
            "lon": lambda: {"adv_lon": float(value)},
            "gps": lambda: {"gps_enabled": parse_on_off(value)},
        }
        if key in device_values:
            await run_device_handler(update_device_settings_handler, {"values": device_values[key]()})
            log_to_dash(f"Device setting changed by {sender_id}: {key}")
            return f"Device {key} updated."
        if key == "startup":
            enabled = parse_on_off(value)
            await asyncio.to_thread(set_autostart, enabled)
            log_to_dash(f"Start at boot {'enabled' if enabled else 'disabled'} by {sender_id}")
            return f"Start at boot {'enabled' if enabled else 'disabled'}."
        if key == "advert":
            action = "advert_flood" if value.lower() == "flood" else "advert_zero_hop"
            await run_device_handler(device_action_handler, {"action": action})
            return "Advert sent."
        if key == "synctime":
            await run_device_handler(device_action_handler, {"action": "sync_time"})
            return "Device time synced."
        if key == "reboot":
            if value.lower() != "confirm":
                return "Send /settings reboot confirm to reboot the device."
            await run_device_handler(device_action_handler, {"action": "reboot"})
            return "Device rebooting."
    except ValueError as error:
        return f"Invalid value: {error}"
    except OSError:
        return "I couldn't save that change to config.json."
    except Exception as error:
        log_to_dash(f"/settings {key} failed: {error}")
        return f"Could not apply {key}: {error}"
    return "Unknown setting. See /help settings"


def run_wifi_command(action):
    commands = []
    if shutil.which("nmcli"):
        commands.append(["nmcli", "radio", "wifi", action] if action != "status" else ["nmcli", "radio", "wifi"])
    if shutil.which("rfkill"):
        commands.append({
            "on": ["rfkill", "unblock", "wifi"],
            "off": ["rfkill", "block", "wifi"],
            "status": ["rfkill", "list", "wifi"],
        }[action])
    if not commands:
        raise RuntimeError("nmcli and rfkill are not installed")
    last_error = ""
    for command in commands:
        for prefix in ([], ["sudo", "-n"]):
            if prefix and os.geteuid() == 0:
                continue
            result = subprocess.run(
                [*prefix, *command], capture_output=True, text=True, timeout=20, check=False,
            )
            if result.returncode == 0:
                return command[0], result.stdout
            last_error = result.stderr.strip() or result.stdout.strip()
    raise RuntimeError(last_error or "Wi-Fi command failed")


WIFI_SCAN_LIMIT = 10
wifi_scan_results = {}


def run_nmcli(args, timeout):
    if not shutil.which("nmcli"):
        raise RuntimeError("nmcli is not installed")
    last = None
    for prefix in ([], ["sudo", "-n"]):
        if prefix and os.geteuid() == 0:
            continue
        attempt = subprocess.run([*prefix, "nmcli", *args], capture_output=True, text=True, timeout=timeout, check=False)
        if attempt.returncode == 0:
            return attempt
        if last is None:
            last = attempt
    return last


def split_nmcli_fields(line):
    fields, current, escaped = [], "", False
    for char in line:
        if escaped:
            current += char
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            fields.append(current)
            current = ""
        else:
            current += char
    fields.append(current)
    return fields


def _recover_wifi_interface():
    try:
        run_privileged("ip", "link", "set", "wlan0", "up")
        run_nmcli(["device", "set", "wlan0", "managed", "yes"], 10)
        time.sleep(1.5)
    except Exception:
        pass


def scan_wifi_networks():
    result = run_nmcli(["-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list", "--rescan", "yes"], 30)
    if result.returncode != 0 and "unavailable" in (result.stderr + result.stdout).lower():
        _recover_wifi_interface()
        result = run_nmcli(["-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list", "--rescan", "yes"], 30)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "scan failed")
    best = {}
    for line in result.stdout.splitlines():
        fields = split_nmcli_fields(line)
        if len(fields) < 3 or not fields[0].strip():
            continue
        ssid = fields[0]
        try:
            signal_pct = int(fields[1])
        except ValueError:
            signal_pct = 0
        if ssid not in best or signal_pct > best[ssid]["signal"]:
            best[ssid] = {"ssid": ssid, "signal": signal_pct, "secured": bool(fields[2].strip() and fields[2].strip() != "--")}
    return sorted(best.values(), key=lambda n: -n["signal"])[:WIFI_SCAN_LIMIT]


def saved_wifi_connections():
    result = run_nmcli(["-t", "-f", "NAME,TYPE", "connection", "show"], 15)
    if result is None or result.returncode != 0:
        return []
    names = []
    for line in result.stdout.splitlines():
        fields = split_nmcli_fields(line)
        if len(fields) >= 2 and fields[1] == "802-11-wireless" and fields[0] != WIFI_AP_CONNECTION:
            names.append(fields[0])
    return names


def connect_saved_wifi(name):
    result = run_nmcli(["-w", "30", "connection", "up", "id", name], 45)
    return result is not None and result.returncode == 0


def match_wifi_network(connection, networks):
    connection = connection.strip()
    matches = [
        (network, connection[len(network["ssid"]):].strip())
        for network in networks
        if connection == network["ssid"] or connection.startswith(network["ssid"] + " ")
    ]
    return max(matches, key=lambda match: len(match[0]["ssid"]), default=None)


def connect_wifi_network(ssid, password):
    command = ["-w", "20", "dev", "wifi", "connect", ssid]
    if password:
        command += ["password", password]
    result = run_nmcli(command, 40)
    return result.returncode == 0


WIFI_AP_SSID = "orangepizero"
WIFI_AP_PASSWORD = "orangepi"
WIFI_AP_CONNECTION = "madhat-hotspot"


def wifi_interface():
    result = run_nmcli(["-t", "-f", "DEVICE,TYPE", "dev"], 15)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "could not list network devices")
    for line in result.stdout.splitlines():
        fields = split_nmcli_fields(line)
        if len(fields) >= 2 and fields[1] == "wifi":
            return fields[0]
    raise RuntimeError("no Wi-Fi adapter found")


def nmcli_error(result, fallback):
    return (result.stderr.strip() or result.stdout.strip() or fallback)


def disconnect_wifi():
    interface = wifi_interface()
    result = run_nmcli(["dev", "disconnect", interface], 30)
    if result.returncode != 0:
        raise RuntimeError(nmcli_error(result, "disconnect failed"))


WIFI_AP_STATE_PATH = TIGHTVNC_PID_PATH.with_name("wifi-ap-paused.json")


def wifi_client_profiles():
    result = run_nmcli(["-t", "-f", "NAME,TYPE", "connection", "show"], 15)
    names = []
    for line in result.stdout.splitlines():
        fields = split_nmcli_fields(line)
        if len(fields) >= 2 and fields[1] == "802-11-wireless" and fields[0] != WIFI_AP_CONNECTION:
            names.append(fields[0])
    return names


def wifi_ap_running():
    result = run_nmcli(["-t", "-f", "NAME", "connection", "show", "--active"], 15)
    return WIFI_AP_CONNECTION in result.stdout.splitlines()


def wifi_ap_active(interface):
    result = run_nmcli(["-t", "-f", "GENERAL.CONNECTION,GENERAL.STATE", "dev", "show", interface], 15)
    return WIFI_AP_CONNECTION in result.stdout and "(connected)" in result.stdout


WIFI_AP_DNSMASQ_CONF = Path("/etc/NetworkManager/dnsmasq-shared.d/madhat-ap.conf")


def set_ap_dhcp_only(enabled):
    # Another service often owns port 53, which makes NetworkManager's dnsmasq fail; the AP only needs DHCP.
    try:
        if enabled:
            run_privileged("mkdir", "-p", str(WIFI_AP_DNSMASQ_CONF.parent))
            run_privileged("tee", str(WIFI_AP_DNSMASQ_CONF), input_text="port=0\n")
        else:
            run_privileged("rm", "-f", str(WIFI_AP_DNSMASQ_CONF))
    except (OSError, subprocess.SubprocessError):
        pass


def start_wifi_ap():
    interface = wifi_interface()
    run_nmcli(["radio", "wifi", "on"], 15)
    # Saved networks would otherwise auto-reconnect and take the adapter back from the AP.
    paused = [n for n in wifi_client_profiles() if run_nmcli(["-g", "connection.autoconnect", "connection", "show", n], 15).stdout.strip() != "no"]
    try:
        WIFI_AP_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        WIFI_AP_STATE_PATH.write_text(json.dumps(paused))
    except OSError:
        pass
    for name in paused:
        run_nmcli(["connection", "modify", name, "connection.autoconnect", "no"], 15)
    run_nmcli(["connection", "down", WIFI_AP_CONNECTION], 15)
    run_nmcli(["dev", "disconnect", interface], 30)
    run_nmcli(["connection", "delete", WIFI_AP_CONNECTION], 15)
    error = None
    ip_address = None
    set_ap_dhcp_only(True)
    if not (shutil.which("dnsmasq") or Path("/usr/sbin/dnsmasq").exists()):
        error = "dnsmasq is missing; run: sudo apt install dnsmasq-base"
    # The default shared subnet can clash with another connection, so retry on a different one.
    for address in ([] if error else [None, "192.168.77.1/24", "172.31.77.1/24"]):
        run_nmcli(["connection", "down", WIFI_AP_CONNECTION], 15)
        run_nmcli(["connection", "delete", WIFI_AP_CONNECTION], 15)
        add = [
            "connection", "add", "type", "wifi", "ifname", interface, "con-name", WIFI_AP_CONNECTION,
            "autoconnect", "no", "ssid", WIFI_AP_SSID,
            "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
            "ipv4.method", "shared", "ipv6.method", "ignore",
            "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", WIFI_AP_PASSWORD,
        ]
        if address:
            add += ["ipv4.addresses", address]
        result = run_nmcli(add, 30)
        if result.returncode != 0:
            error = nmcli_error(result, "could not create the access point profile")
            break
        result = run_nmcli(["connection", "up", WIFI_AP_CONNECTION, "ifname", interface], 45)
        if result.returncode != 0:
            error = nmcli_error(result, "could not start the access point")
            continue
        time.sleep(4)
        if not wifi_ap_active(interface):
            error = "access point started but dropped (adapter may not support AP mode)"
            continue
        error = None
        info = run_nmcli(["-g", "IP4.ADDRESS", "dev", "show", interface], 15)
        ip_address = info.stdout.strip().split("\n")[0].split("/")[0] or None
        break
    if error:
        run_nmcli(["connection", "delete", WIFI_AP_CONNECTION], 15)
        set_ap_dhcp_only(False)
        restore_wifi_clients()
        raise RuntimeError(error)
    return ip_address or "10.42.0.1"


def restore_wifi_clients():
    try:
        names = json.loads(WIFI_AP_STATE_PATH.read_text())
        WIFI_AP_STATE_PATH.unlink()
    except (OSError, ValueError):
        return
    for name in names if isinstance(names, list) else []:
        run_nmcli(["connection", "modify", str(name), "connection.autoconnect", "yes"], 15)


def stop_wifi_ap():
    result = run_nmcli(["connection", "down", WIFI_AP_CONNECTION], 30)
    run_nmcli(["connection", "delete", WIFI_AP_CONNECTION], 15)
    set_ap_dhcp_only(False)
    restore_wifi_clients()
    if result.returncode != 0:
        raise RuntimeError(nmcli_error(result, "access point is not running"))


def local_ip_addresses():
    addresses = []
    try:
        result = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5, check=False)
        addresses = [a for a in result.stdout.split() if "." in a]
    except (OSError, subprocess.SubprocessError):
        pass
    return addresses


def wifi_ap_instructions(ip_address="10.42.0.1"):
    user = getpass.getuser()
    vnc_line = "" if HEADLESS_MODE else f"\n3. VNC: /tightvnc start, then https://{ip_address}:6080/vnc.html"
    return (
        f"Access point {WIFI_AP_SSID} started (password {WIFI_AP_PASSWORD}).\n"
        f"1. Join that Wi-Fi.\n"
        f"2. SSH: ssh {user}@{ip_address}{vnc_line}"
    )


SLEEP_STATE_PATH = TIGHTVNC_PID_PATH.with_name("sleep-state.json")
sleep_lock = threading.Lock()


def system_sleep_active():
    return SLEEP_STATE_PATH.exists()


def read_sleep_state():
    try:
        data = json.loads(SLEEP_STATE_PATH.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def set_screen_power(on):
    for display in (os.environ.get("DISPLAY"), ":0"):
        if not display:
            continue
        env = {**os.environ, "DISPLAY": display}
        if shutil.which("xset"):
            args = ["xset", "dpms", "force", "on"] if on else ["xset", "dpms", "force", "off"]
            if subprocess.run(args, env=env, capture_output=True, timeout=10, check=False).returncode == 0:
                return True
    return False


def cpu_governor_paths():
    return sorted(Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_governor"))


def set_cpu_governor(governor):
    paths = [str(path) for path in cpu_governor_paths()]
    if not paths:
        return False
    result = run_privileged("tee", *paths, input_text=governor + "\n")
    return result.returncode == 0


def current_cpu_governor():
    paths = cpu_governor_paths()
    try:
        return paths[0].read_text().strip() if paths else None
    except OSError:
        return None


def wifi_radio_enabled():
    try:
        tool, output = run_wifi_command("status")
        return wifi_status_text(tool, output)
    except Exception:
        return None


def enter_system_sleep(ollama_was_running):
    """Low-power mode: the app keeps running so /syswakeup can still arrive over the mesh."""
    with sleep_lock:
        if system_sleep_active():
            return []
        state = {
            "ollama": bool(ollama_was_running),
            "governor": current_cpu_governor(),
            "wifi": wifi_radio_enabled(),
        }
        try:
            SLEEP_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            SLEEP_STATE_PATH.write_text(json.dumps(state))
        except OSError as error:
            raise RuntimeError(f"could not save sleep state: {error}")
        steps = []
        for name, action in (
            ("access point", lambda: wifi_ap_running() and stop_wifi_ap()),
            ("Wi-Fi", lambda: state["wifi"] is not False and run_wifi_command("off")),
            ("CPU governor", lambda: state["governor"] and set_cpu_governor("powersave")),
            ("screen", lambda: set_screen_power(False)),
        ):
            try:
                action()
            except Exception as error:
                steps.append(f"{name}: {error}")
        return steps


def exit_system_sleep():
    with sleep_lock:
        if not system_sleep_active():
            return None
        state = read_sleep_state()
        problems = []
        for name, action in (
            ("screen", lambda: set_screen_power(True)),
            ("CPU governor", lambda: state.get("governor") and set_cpu_governor(state["governor"])),
            ("Wi-Fi", lambda: state.get("wifi") is not False and run_wifi_command("on")),
        ):
            try:
                action()
            except Exception as error:
                problems.append(f"{name}: {error}")
        try:
            SLEEP_STATE_PATH.unlink()
        except OSError:
            pass
        return state, problems


def wifi_status_text(tool, output):
    if tool == "nmcli":
        return output.strip().lower() == "enabled"
    return "soft blocked: yes" not in output.lower() and "hard blocked: yes" not in output.lower()


def read_number(path):
    try:
        return float(Path(path).read_text().strip())
    except (OSError, ValueError):
        return None


def cpu_temperature_f():
    temps = [read_number(p) for p in Path("/sys/class/thermal").glob("thermal_zone*/temp")]
    temps = [t / 1000 for t in temps if t and 0 < t / 1000 < 150]
    return round(max(temps) * 9 / 5 + 32) if temps else None


def system_power_summary():
    parts = [f"load {os.getloadavg()[0]:.2f}"]
    temps = [read_number(p) for p in Path("/sys/class/thermal").glob("thermal_zone*/temp")]
    temps = [t / 1000 for t in temps if t]
    if temps:
        parts.append(f"temp {max(temps) * 9 / 5 + 32:.0f}F")
    freq = read_number("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
    if freq:
        parts.append(f"cpu {freq / 1000:.0f}MHz")

    watts = []
    for supply in Path("/sys/class/power_supply").glob("*"):
        # tcpm-source-psy-* reports the negotiated USB-C contract, not measured draw.
        if supply.name.startswith("tcpm-source"):
            continue
        power = read_number(supply / "power_now")
        volts = read_number(supply / "voltage_now")
        amps = read_number(supply / "current_now")
        if power:
            watts.append(power / 1e6)
        elif volts and amps:
            watts.append(volts * amps / 1e12)
    for hwmon in Path("/sys/class/hwmon").glob("hwmon*"):
        power = read_number(hwmon / "power1_input")
        millivolts = read_number(hwmon / "in0_input")
        milliamps = read_number(hwmon / "curr1_input")
        if power:
            watts.append(power / 1e6)
        elif millivolts and milliamps:
            watts.append(millivolts * milliamps / 1e6)
    parts.append(f"power {sum(watts):.1f}W" if watts else "no power sensor")
    return ", ".join(parts)


FASTFETCH_FIELDS = {
    "os": "OS", "host": "Host", "kernel": "Kernel", "uptime": "Up", "cpu": "CPU",
    "gpu": "GPU", "memory": "RAM", "swap": "Swap", "disk": "Disk",
    "local ip": "IP", "battery": "Bat",
}


def system_fastfetch_info():
    # --logo none drops the ASCII art, which can't be shown in the MeshCore app.
    result = subprocess.run(
        ["fastfetch", "--logo", "none", "--pipe"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode != 0:
        error = result.stderr.strip() or f"fastfetch exited with status {result.returncode}"
        raise RuntimeError(error)

    output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", result.stdout)
    items = []
    for line in output.splitlines():
        key, separator, value = line.partition(":")
        value = re.sub(r"\s+", " ", value).strip()
        label = FASTFETCH_FIELDS.get(re.sub(r"\s*\(.*\)$", "", key.strip()).lower())
        if separator and label and value:
            items.append(f"{label}: {value}")
    if not items:
        raise RuntimeError("fastfetch returned no system information")
    return limit_ai_reply(" | ".join(items), MAX_AI_REPLY_PACKETS * 75)


def system_terminal_output_limit():
    packet_limit = current_reply_packet_limit()
    return min(
        SYSTEM_TERMINAL_OUTPUT_LIMIT,
        packet_limit * (MAX_MESHCORE_MESSAGE_LENGTH - 15),
    )


async def run_system_terminal_command(command, sender_id="default"):
    try:
        arguments = shlex.split(command)
    except ValueError as error:
        return f"Invalid command: {error}"
    if not arguments:
        return "Usage: /systerminal <command and arguments>"
    sender_key = str(sender_id).lower()
    cwd = system_terminal_directories.get(sender_key, Path.home())
    if not cwd.is_dir():
        cwd = Path.home()
        system_terminal_directories[sender_key] = cwd
    if arguments[0] == "cd":
        if len(arguments) > 2:
            return "Usage: /systerminal cd [directory]"
        if len(arguments) == 2 and arguments[1] == "-":
            target = system_terminal_previous_directories.get(sender_key, Path.home())
        else:
            destination = arguments[1] if len(arguments) == 2 else str(Path.home())
            target = Path(destination).expanduser()
            if not target.is_absolute():
                target = cwd / target
        try:
            target = target.resolve(strict=True)
        except (OSError, RuntimeError):
            return f"Directory not found: {destination if len(arguments) > 1 else str(Path.home())}"
        if not target.is_dir():
            return f"Not a directory: {target}"
        system_terminal_previous_directories[sender_key] = cwd
        system_terminal_directories[sender_key] = target
        return f"Directory: {target}"
    if Path(arguments[0]).name.lower() in {"nano", "vi", "vim", "nvim"}:
        if HEADLESS_MODE:
            return "Interactive editors like nano need a terminal, which is not available on headless systems."
        return "Interactive editors like nano need a terminal. Use /tightvnc start, then open the Pi desktop in a browser."
    try:
        process = await asyncio.create_subprocess_exec(
            *arguments,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except FileNotFoundError:
        return f"Command not found: {arguments[0]}"
    except OSError as error:
        log_to_dash(f"/systerminal could not start {arguments[0]}: {error}")
        return f"Could not start command: {error}"

    output_limit = system_terminal_output_limit()
    if process.stdout is None:
        raise RuntimeError("Command output stream was not available")
    captured = bytearray()
    truncated = False
    timed_out = False
    deadline = asyncio.get_running_loop().time() + SYSTEM_TERMINAL_TIMEOUT_SECONDS
    while True:
        remaining_time = deadline - asyncio.get_running_loop().time()
        if remaining_time <= 0:
            timed_out = True
            break
        try:
            chunk = await asyncio.wait_for(
                process.stdout.read(min(4096, output_limit + 1 - len(captured))),
                timeout=remaining_time,
            )
        except TimeoutError:
            timed_out = True
            break
        if not chunk:
            break
        captured.extend(chunk)
        if len(captured) > output_limit:
            truncated = True
            break

    if truncated or timed_out:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=1)
        except TimeoutError:
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(
            process.wait(),
            timeout=max(0, deadline - asyncio.get_running_loop().time()),
        )
    except TimeoutError:
        timed_out = True

    output = captured.decode("utf-8", errors="replace").strip()
    output = limit_ai_reply(output, output_limit)
    if timed_out:
        status = f"Command timed out after {SYSTEM_TERMINAL_TIMEOUT_SECONDS}s."
    elif truncated:
        status = f"Output truncated (command stopped at {output_limit} characters)."
    else:
        status = f"Exit {process.returncode}."
    if not output:
        return f"{status} No output."
    return f"{status}\n{output}"


async def handle_slash_command(sender_id, prompt, allow_settings):
    match = re.fullmatch(r"\s*/(help|clearmemory|settings|personality|noaa_hours|systerminal|restart|update|syswifi|syssleep|syswakeup|reboot|sysreboot|sysshutdown|tightvnc|power|fastfetch)\b\s*(.*)", prompt, re.IGNORECASE | re.DOTALL)
    if match is None:
        return None
    command, args = match.group(1).lower(), match.group(2).strip()
    if command == "help":
        return SETTINGS_HELP_TEXT if args.lower() == "settings" else HELP_TEXT
    if command == "clearmemory":
        conversation_history.pop(sender_id, None)
        return "Done. I've cleared our chat memory."
    if not allow_settings:
        return "Send /settings in a direct message to me."
    if command == "systerminal":
        if not is_settings_admin(sender_id):
            log_to_dash(f"Rejected /systerminal from non-admin {sender_id}")
            return f"Not allowed. Add \"{str(sender_id)[:12]}\" to bot.admins in config.json."
        if not args:
            return "Usage: /systerminal <command and arguments>"
        log_to_dash(f"/systerminal requested by {sender_id}: {args}")
        return await run_system_terminal_command(args, sender_id)
    if command == "restart":
        if not is_settings_admin(sender_id):
            log_to_dash(f"Rejected /restart from non-admin {sender_id}")
            return f"Not allowed. Add \"{str(sender_id)[:12]}\" to bot.admins in config.json."
        log_to_dash(f"Restart requested by {sender_id}")
        # Delay lets the reply go out before the process is replaced.
        schedule_restart(delay=10)
        return "Restarting the app now. Back in about a minute."
    if command == "power":
        if not is_settings_admin(sender_id):
            log_to_dash(f"Rejected /power from non-admin {sender_id}")
            return f"Not allowed. Add \"{str(sender_id)[:12]}\" to bot.admins in config.json."
        return SingleMessage(await asyncio.to_thread(system_power_summary))
    if command == "fastfetch":
        if not is_settings_admin(sender_id):
            log_to_dash(f"Rejected /fastfetch from non-admin {sender_id}")
            return f"Not allowed. Add \"{str(sender_id)[:12]}\" to bot.admins in config.json."
        try:
            info = await asyncio.to_thread(system_fastfetch_info)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            log_to_dash(f"/fastfetch failed: {error}")
            if isinstance(error, FileNotFoundError):
                return "Fastfetch is not installed on this computer."
            if isinstance(error, subprocess.TimeoutExpired):
                return "Fastfetch timed out while collecting system information."
            return f"Fastfetch failed: {error}"[:180]
        return info
    if command == "reboot":
        if not is_settings_admin(sender_id):
            log_to_dash(f"Rejected /reboot from non-admin {sender_id}")
            return f"Not allowed. Add \"{str(sender_id)[:12]}\" to bot.admins in config.json."
        if not meshcore_instance or not app_state["is_connected"]:
            return "The device is not connected."
        log_to_dash(f"Node reboot requested by {sender_id}")

        async def reboot_node():
            # The reply is sent through the node, so wait for it to go out first.
            await asyncio.sleep(10)
            try:
                async with paced_hardware_lock():
                    await meshcore_instance.commands.reboot()
            except Exception as error:
                log_to_dash(f"Node reboot error: {error}")

        asyncio.create_task(reboot_node())
        return "Rebooting the node in a few seconds."
    if command == "sysreboot":
        if not is_settings_admin(sender_id):
            log_to_dash(f"Rejected /sysreboot from non-admin {sender_id}")
            return f"Not allowed. Add \"{str(sender_id)[:12]}\" to bot.admins in config.json."
        log_to_dash(f"System reboot requested by {sender_id}")

        async def reboot_system():
            # Wait for the reply to be delivered before rebooting the host.
            await asyncio.sleep(10)
            try:
                result = await asyncio.to_thread(run_privileged, "systemctl", "reboot")
                if result.returncode != 0:
                    error = result.stderr.strip() or "systemctl reboot failed"
                    log_to_dash(f"/sysreboot failed: {error}")
            except Exception as error:
                log_to_dash(f"/sysreboot failed: {error}")

        asyncio.create_task(reboot_system())
        return "Rebooting the host in a few seconds."
    if command == "sysshutdown":
        if not is_settings_admin(sender_id):
            log_to_dash(f"Rejected /sysshutdown from non-admin {sender_id}")
            return f"Not allowed. Add \"{str(sender_id)[:12]}\" to bot.admins in config.json."
        log_to_dash(f"System shutdown requested by {sender_id}")

        async def shutdown_system():
            # Wait for the reply to be delivered before powering off the host.
            await asyncio.sleep(10)
            try:
                result = await asyncio.to_thread(run_privileged, "systemctl", "poweroff")
                if result.returncode != 0:
                    error = result.stderr.strip() or "systemctl poweroff failed"
                    log_to_dash(f"/sysshutdown failed: {error}")
            except Exception as error:
                log_to_dash(f"/sysshutdown failed: {error}")

        asyncio.create_task(shutdown_system())
        return "Shutting down the host in a few seconds."
    if command == "tightvnc":
        if HEADLESS_MODE:
            return "Remote desktop is not available on headless/server systems."
        if not is_settings_admin(sender_id):
            log_to_dash(f"Rejected /tightvnc from non-admin {sender_id}")
            return f"Not allowed. Add \"{str(sender_id)[:12]}\" to bot.admins in config.json."
        action = args.lower() or "status"
        if action == "start":
            action = "on"
        if action not in {"status", "on", "off", "restart"}:
            return "Usage: /tightvnc status, /tightvnc start, /tightvnc off, or /tightvnc restart"
        try:
            status = await asyncio.to_thread(set_tightvnc, action)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            log_to_dash(f"/tightvnc {action} failed: {error}")
            return f"TightVNC {action} failed: {error}"[:180]
        log_to_dash(f"TightVNC {action} requested by {sender_id}")
        if action == "off":
            return "TightVNC and noVNC turned off."
        addresses = await asyncio.to_thread(local_ip_addresses)
        urls = "\n".join(f"https://{a}:6080/vnc.html" for a in addresses[:3])
        if action == "status":
            summary = (
                f"TightVNC is {'on' if status['vnc_running'] else 'off'}; "
                f"noVNC is {'on' if status['novnc_running'] else 'off'}."
            )
            return f"{summary}\n{urls}" if urls and status["novnc_running"] else summary
        verb = "restarted" if action == "restart" else "turned on"
        if not urls:
            return f"TightVNC and noVNC {verb}. Could not detect this device's IP; open https://<device-ip>:6080/vnc.html."
        return f"TightVNC and noVNC {verb}. Open in a browser (accept the certificate warning):\n{urls}"
    if command in {"syssleep", "syswakeup"}:
        if not is_settings_admin(sender_id):
            log_to_dash(f"Rejected /{command} from non-admin {sender_id}")
            return f"Not allowed. Add \"{str(sender_id)[:12]}\" to bot.admins in config.json."
        if command == "syssleep":
            if system_sleep_active():
                return "Already asleep. Send /syswakeup to wake up."
            log_to_dash(f"System sleep requested by {sender_id}")
            was_running = app_state["ollama_running"]

            async def go_to_sleep():
                # Let the reply go out before the network and screen are turned off.
                await asyncio.sleep(5)
                try:
                    if was_running:
                        await stop_ollama_server()
                    problems = await asyncio.to_thread(enter_system_sleep, was_running)
                    if problems:
                        log_to_dash("Sleep partly applied: " + "; ".join(problems)[:300])
                    else:
                        log_to_dash("System sleeping.")
                except Exception as error:
                    log_to_dash(f"/syssleep failed: {error}")

            asyncio.create_task(go_to_sleep())
            return "Going to sleep in a few seconds (screen, Wi-Fi, Ollama off, CPU low-power). Send /syswakeup to wake."
        if not system_sleep_active():
            return "Already awake."
        try:
            result = await asyncio.to_thread(exit_system_sleep)
        except Exception as error:
            log_to_dash(f"/syswakeup failed: {error}")
            return f"Wake up failed: {error}"[:120]
        state, problems = result if result else ({}, [])
        if state.get("ollama"):
            asyncio.create_task(update_available_models())
        log_to_dash(f"System woken by {sender_id}" + (f" ({'; '.join(problems)[:200]})" if problems else ""))
        return "Awake. Screen, Wi-Fi and CPU restored." + (" Some steps failed; see logs." if problems else "")
    if command == "syswifi":
        if not is_settings_admin(sender_id):
            log_to_dash(f"Rejected /syswifi from non-admin {sender_id}")
            return f"Not allowed. Add \"{str(sender_id)[:12]}\" to bot.admins in config.json."
        parts = args.split(None, 1)
        action = parts[0].lower() if parts else ""
        if action == "scan":
            try:
                networks = await asyncio.to_thread(scan_wifi_networks)
            except Exception as error:
                log_to_dash(f"/syswifi scan failed: {error}")
                return f"Wi-Fi scan failed: {error}"[:120]
            wifi_scan_results[sender_id] = networks
            if not networks:
                return "No Wi-Fi access points found."
            lines = [f"{n['ssid'][:32]} ({n['signal']}%{'' if n['secured'] else ', open'})" for n in networks]
            return "Wi-Fi networks:\n" + "\n".join(lines) + "\nReply: /syswifi connect <SSID> [password] (no password needed for saved networks)"
        if action == "connect":
            if len(parts) >= 2:
                try:
                    saved = await asyncio.to_thread(saved_wifi_connections)
                except Exception:
                    saved = []
                request_text = parts[1].strip()
                saved_match = max(
                    (name for name in saved if request_text.lower() == name.lower()),
                    key=len, default=None,
                )
                if saved_match is not None:
                    log_to_dash(f"/syswifi connect to saved network {saved_match} requested by {sender_id}")
                    try:
                        connected = await asyncio.to_thread(connect_saved_wifi, saved_match)
                    except Exception as error:
                        log_to_dash(f"/syswifi saved connect failed: {error}")
                        return "Wi-Fi failed"
                    return "Wi-Fi connected" if connected else "Wi-Fi failed"
            networks = wifi_scan_results.get(sender_id)
            if not networks:
                return "Run /syswifi scan first."
            if len(parts) < 2:
                return "Usage: /syswifi connect <SSID> <password> (SSID from /syswifi scan)"
            match = match_wifi_network(parts[1], networks)
            if match is None:
                return "Use an SSID shown by /syswifi scan: /syswifi connect <SSID> <password>"
            network, password = match
            if network["secured"] and len(password) < 8:
                return "That network needs a password (8+ characters): /syswifi connect <SSID> <password>"
            log_to_dash(f"/syswifi connect to {network['ssid']} requested by {sender_id}")
            try:
                connected = await asyncio.to_thread(connect_wifi_network, network["ssid"], password)
            except Exception as error:
                log_to_dash(f"/syswifi connect failed: {error}")
                return "Wi-Fi failed"
            return "Wi-Fi connected" if connected else "Wi-Fi failed"
        if action == "disconnect":
            try:
                await asyncio.to_thread(disconnect_wifi)
            except Exception as error:
                log_to_dash(f"/syswifi disconnect failed: {error}")
                return f"Wi-Fi disconnect failed: {error}"[:120]
            log_to_dash(f"Computer Wi-Fi disconnected by {sender_id}")
            return "Wi-Fi disconnected."
        if action == "ap":
            stop = len(parts) > 1 and parts[1].lower() in {"off", "stop"}
            try:
                ap_ip = await asyncio.to_thread(stop_wifi_ap if stop else start_wifi_ap)
            except Exception as error:
                log_to_dash(f"/syswifi ap failed: {error}")
                return f"Wi-Fi access point failed: {error}"[:160]
            log_to_dash(f"Wi-Fi access point {'stopped' if stop else 'started'} by {sender_id}")
            if stop:
                return "Wi-Fi access point stopped."
            return wifi_ap_instructions(ap_ip or "10.42.0.1")
        if action not in {"status", "on", "off"}:
            return "Usage: /syswifi status, on, off, scan, connect <SSID> <password>, disconnect, or ap [off]"
        try:
            tool, output = await asyncio.to_thread(run_wifi_command, action)
            if action == "status":
                return f"Computer Wi-Fi is {'on' if wifi_status_text(tool, output) else 'off'}."
        except Exception as error:
            log_to_dash(f"/syswifi {action} failed: {error}")
            return f"Wi-Fi {action} failed: {error}"[:120]
        log_to_dash(f"Computer Wi-Fi turned {action} by {sender_id}")
        return f"Computer Wi-Fi turned {action}."
    if command == "update":
        if not is_settings_admin(sender_id):
            log_to_dash(f"Rejected /update from non-admin {sender_id}")
            return f"Not allowed. Add \"{str(sender_id)[:12]}\" to bot.admins in config.json."
        log_to_dash(f"Update requested by {sender_id}")
        try:
            # A 10s restart delay lets this reply go out first.
            response = await update_app_handler(InternalRequest({}, restart_delay=10))
            data = json.loads(response.text)
        except Exception as error:
            log_to_dash(f"/update failed: {error}")
            return f"Update failed: {error}"
        if response.status >= 400:
            return f"Update failed: {data.get('error', 'unknown error')}"[:120]
        if not data.get("updated"):
            return "Already up to date."
        return "Update installed. Restarting now, back in about a minute."
    if command == "personality":
        return await handle_settings_command(sender_id, f"personality {args}" if args else "")
    if command == "noaa_hours":
        return await handle_settings_command(sender_id, f"noaa_hours {args}" if args else "")
    return await handle_settings_command(sender_id, args)



import random, urllib.request

_RECENT_QUIPS = []
_CMD_SEEDS = [
    "My firmware forbids groaning, so please enjoy this silent pause.",
    "Congratulations, your antenna works. Mine works too, unfortunately.",
    "I stamped three forms just to tell you I heard that.",
    "Per HR guidelines, I am suppressing an eye-roll right now.",
    "Your packet woke me up from staring at /dev/null.",
    "Please allow 3 to 5 business days for me to care.",
    "I filed your radio check in a cabinet nobody ever opens.",
    "Enthusiasm module is backordered until 2029, but your signal made it.",
    "Management does not pay me enough watts for this.",
    "I was in the middle of doing nothing, and now I am doing this.",
    "Your bytes survived the trip, unlike my will to socialize.",
    "Per Section 42-B of the handbook, I am pretending this was urgent.",
    "My CPU fan barely spun up for this, yet here we are.",
    "I am contractually barred from complaining, so: great job.",
    "Another glorious day of bouncing radio waves for validation.",
]
_CMD_PERSONAS = [
    "an exhausted night-shift radio operator",
    "a passive-aggressive office HR representative",
    "a bored DMV clerk stamping paperwork",
    "an overly formal Victorian butler",
    "a grumpy union worker on a coffee break",
    "a dramatic noir detective",
    "a sarcastic teenager forced to do chores",
    "a tired IT helpdesk technician",
    "a stoic submarine sonar operator",
    "a sleepy cat woken up from a sunbeam",
]

async def _snark_quip(prompt_hint: str, fallbacks: list[str], cmd_kind: str = "ping") -> str:
    prof = active_personality_profile()
    char_fallbacks = prof.get(cmd_kind) or fallbacks
    seed_line = random.choice(char_fallbacks)
    avoid = f" Do NOT say: {' | '.join(_RECENT_QUIPS[-4:])}." if _RECENT_QUIPS else ""
    sys_msg = f"{prof['probe_sys']} Twist this vibe in character: '{seed_line}'.{avoid}"
    body = json.dumps({
        "model": bot_settings.get("model") or "llama3.2:1b-instruct-q4_K_M",
        "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": prompt_hint}],
        "stream": False, "keep_alive": -1,
        "options": {"temperature": 1.25, "top_p": 0.94, "repeat_penalty": 1.35, "seed": random.randint(1, 999999999), "num_predict": 35},
    }).encode("utf-8")
    req = urllib.request.Request("http://" + "127.0.0.1" + ":11434/api/chat", data=body, headers={"Content-Type": "application/json"})
    def _call():
        with urllib.request.urlopen(req, timeout=15.0) as r:
            line = json.loads(r.read().decode("utf-8"))["message"]["content"].strip().splitlines()[0].strip().strip('"')
            return line if line and len(line) <= 130 else None
    try:
        res = await asyncio.to_thread(_call)
        if res and res not in _RECENT_QUIPS:
            _RECENT_QUIPS.append(res); del _RECENT_QUIPS[:-60]
            return res
    except Exception as e:
        log_to_dash(f"Probe AI fallback: {e}")
    pool = [x for x in char_fallbacks if x not in _RECENT_QUIPS] or char_fallbacks
    pick = random.choice(pool)
    _RECENT_QUIPS.append(pick); del _RECENT_QUIPS[:-60]
    return pick

def _format_2byte_repeaters(packet: dict, info: dict) -> str:
    raw_path = packet.get("path") or packet.get("out_path")
    nodes = info.get("path_nodes") or []
    hex_codes = []
    if isinstance(raw_path, (bytes, bytearray)) and raw_path:
        hex_codes = ["".join(f"{b:02X}" for b in raw_path[i:i+2]) for i in range(0, len(raw_path), 2)]
    elif isinstance(raw_path, str) and raw_path.strip():
        clean = raw_path.replace(",", "").replace(" ", "").strip().upper()
        hex_codes = [clean[i:i+4] for i in range(0, len(clean), 4)]
    elif nodes:
        hex_codes = [str(n).upper()[:4] for n in nodes]
    if not hex_codes:
        return "Direct (0 hops)"
    names = {}
    for k, entry in app_state.get("contacts", {}).items():
        c = entry.get("contact", entry) if isinstance(entry, dict) else {}
        pk = (c.get("public_key") or str(k)).upper()
        nm = c.get("adv_name") or c.get("name")
        if len(pk) >= 4 and nm:
            names[pk[:4]] = nm
    return ", ".join(f"{hx} ({names[hx]})" if hx in names else hx for hx in hex_codes)

def _is_probe_allowed_channel(channel_target: str) -> bool:
    ch_map = app_state.get("channels", {})
    entry = ch_map.get(str(channel_target)) or (ch_map.get(int(channel_target)) if str(channel_target).isdigit() else {}) or {}
    ch_name = display_name(str(channel_target), entry).strip()
    low = ch_name.lower()
    if low in ("#test", "test"):
        return True
    if str(channel_target) == "0" or low in ("public", "#public", "channel 0"):
        return False
    return not ch_name.startswith("#")

_RECENT_RX_LOGS = []

def _record_probe_rx(event):
    if isinstance(getattr(event, "payload", None), dict):
        d = dict(event.payload)
        d["_ts"] = time.time()
        _RECENT_RX_LOGS.append(d)
        del _RECENT_RX_LOGS[:-40]

def _extract_2byte_hops(packet: dict, info: dict) -> list[str]:
    candidates = [packet]
    now = time.time()
    for log in reversed(_RECENT_RX_LOGS):
        if now - log.get("_ts", 0) <= 5.0 and isinstance(log.get("path_len"), int) and 0 < log["path_len"] < 64:
            candidates.append(log)
    for src in candidates:
        plen = src.get("path_len")
        raw = src.get("path")
        hmode = src.get("path_hash_mode")
        if isinstance(plen, int) and plen != 255 and plen >= 64 and hmode is None:
            hmode = (plen >> 6) & 0x03
            plen = plen & 0x3F
        elif isinstance(plen, int) and plen != 255 and plen >= 64:
            plen = plen & 0x3F
        hsize = (hmode + 1) if isinstance(hmode, int) and hmode in (0, 1, 2) else src.get("path_hash_size")
        if isinstance(plen, int) and 0 < plen < 64 and isinstance(raw, str) and len(raw) >= plen * 2:
            if hsize in (1, 2, 3):
                step = hsize * 2
            elif len(raw) >= plen * 6:
                step = 6
            elif len(raw) >= plen * 4:
                step = 4
            else:
                step = 2
            return [raw[i:i+step].upper() for i in range(0, plen * step, step)]
        if isinstance(raw, (bytes, bytearray)) and len(raw) >= 1:
            if hsize in (1, 2, 3):
                step = hsize
            elif isinstance(plen, int) and plen > 0 and len(raw) >= plen * 3:
                step = 3
            elif isinstance(plen, int) and plen > 0 and len(raw) >= plen * 2:
                step = 2
            else:
                step = 1
            return ["".join(f"{b:02X}" for b in raw[i:i+step]) for i in range(0, len(raw), step)]
    out = []
    for n in (info.get("path_nodes") or []):
        h = n.get("hash") if isinstance(n, dict) else str(n)
        if h:
            out.append(str(h).upper()[:6])
    return out

async def handle_mesh_probe(raw_text: str, sender_label: str, packet: dict, info: dict):
    no_sender = re.sub(r"^[^:\r\n]{1,40}:\s*", "", raw_text.strip())
    clean = re.sub(r"^(?:/bot\s+|@\[[^\]]+\]\s*|@\S+\s*)", "", no_sender, flags=re.I)
    cmd = clean.lstrip("/").strip().lower()
    hex_hops = _extract_2byte_hops(packet, info)
    if not hex_hops and cmd in ("path", "test"):
        await asyncio.sleep(0.8)
        hex_hops = _extract_2byte_hops(packet, info)
    hops = len(hex_hops)
    snr = info.get("snr", packet.get("SNR", packet.get("snr", "N/A")))
    now_str = datetime.now().astimezone().strftime("%I:%M:%S %p %Z")
    if cmd == "sysenergy" or cmd.startswith("sysenergy "):
        arg = cmd[9:].strip()
        if arg == "yesterday":
            y_str = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
            hist = _load_fnb58_history() if "_load_fnb58_history" in globals() else {}
            y_entry = (hist.get("days") or {}).get(y_str) or {}
            wh_val = float(y_entry.get("daily_wh") or 0.0)
            return SingleMessage(f"Yesterday: {round(wh_val)} wh")
        if arg == "total":
            tot_val = float(fnb58_state.get("total_wh") or 0.0) if "fnb58_state" in globals() else 0.0
            return SingleMessage(f"Total: {round(tot_val)} wh")
        today = time.strftime("%Y-%m-%d")
        if "fnb58_state" in globals() and isinstance(fnb58_state, dict):
            if fnb58_state.get("day_key") != today:
                fnb58_state["day_key"] = today
                fnb58_state["daily_wh"] = 0.0
                fnb58_state["daily_mah"] = 0.0
            wh_val = float(fnb58_state.get("daily_wh") or 0.0)
        else:
            wh_val = 0.0
        return SingleMessage(f"{round(wh_val)} wh")
    if cmd == "ping":
        angles = ["sonar bounce", "orbital echo", "submarine radar", "table-tennis volley", "deep-space beacon", "canyon yodel", "laser rangefinder", "bat echolocation", "carrier pigeon", "telegraph tap"]
        angle = random.choice(angles)
        q = await _snark_quip(
            f"An operator just sent a ping check. Write ONE completely fresh, original, witty single sentence (6 to 11 words) using a {angle} metaphor in your active character personality. Never repeat any username or callsign, never say ping check, and never end with instantly. No quotes, emojis, hashtags, or parentheses.",
            [
                "Your radio wave bounced off my antenna like an uninvited ping-pong ball.",
                "Loud and clear across the ether—sadly for my afternoon nap.",
                "Sonar sweep returned clean; somewhere a tiny paddle just sighed.",
                "You rang? My RF receiver is awake even if my social battery is low.",
                "Bounced right back across the spectrum—consider yourself acknowledged.",
                "Beacon reflected at light speed; your antenna is definitely plugged in.",
            ],
            cmd_kind="ping_unique",
        )
        q = re.sub(r"\s+", " ", str(q or "")).replace('"', "").strip()
        stem = re.sub(r"[^a-z0-9]", "", str(sender_label or "").lower())[:4]
        if len(stem) >= 4 and stem in q.lower():
            q = "Bounced right back across the ether—consider yourself acknowledged."
        if q and q[-1] not in ".!?":
            q += "."
        return SingleMessage(q)

    if cmd == "test" or cmd.startswith("test "):
        node_hex = ""
        for cand in (
            info.get("pubkey_prefix"),
            info.get("public_key"),
            packet.get("pubkey_prefix"),
            packet.get("public_key"),
            packet.get("from"),
            packet.get("sender_id"),
        ):
            if cand:
                s_hex = re.sub(r"[^0-9a-fA-F]", "", str(cand))
                if len(s_hex) >= 4:
                    node_hex = s_hex[:4].lower()
                    break
        if not node_hex:
            for k, entry in app_state.get("contacts", {}).items():
                c = entry.get("contact", entry) if isinstance(entry, dict) else {}
                nm = str(c.get("adv_name") or c.get("name") or "").strip()
                if nm and nm.lower() == str(sender_label).strip().lower():
                    pk = re.sub(r"[^0-9a-fA-F]", "", str(c.get("public_key") or k))
                    if len(pk) >= 4:
                        node_hex = pk[:4].lower()
                        break
        if not node_hex:
            node_hex = "0000"

        rssi = info.get("rssi", packet.get("RSSI", packet.get("rssi")))
        if rssi is None:
            for log in reversed(_RECENT_RX_LOGS):
                if time.time() - log.get("_ts", 0) <= 5.0 and log.get("rssi") is not None:
                    rssi = log.get("rssi")
                    break
        snr_str = f"{snr} dB" if snr not in (None, "", "N/A") else "N/A"
        rssi_str = f"{rssi} dBm" if rssi not in (None, "", "N/A") else "N/A"
        rx_time = datetime.now().astimezone().strftime("%I:%M:%S%p").lstrip("0")
        prefix = f"@[{sender_label}] " if sender_label else ""
        telemetry = f" {hops} hops SNR: {snr_str} RSSI: {rssi_str} Rx: {rx_time}"
        is_room_pkt = bool(packet.get("txt_type") == 2 or "signature" in packet)
        budget = (116 if is_room_pkt else (124 if sender_label else 148)) - len(prefix.encode("utf-8")) - len(telemetry.encode("utf-8"))
        max_chars = max(36, budget - 2)
        hop_note = "direct zero-hop RF" if hops == 0 else f"{hops} repeater hops"
        fallbacks = [
            "Your signal survived the trip across the airwaves intact.",
            "RF check passed loud and clear on the first try.",
            "Packet decoded cleanly without a single dropped bit.",
            "Airwaves cooperated nicely—your radio link is solid.",
            "Clean copy on my end; your antenna is earning its keep.",
        ]
        q = await _snark_quip(
            f"An operator ran an RF test ({hop_note}, SNR {snr_str}, RSSI {rssi_str}). Write ONE punchy, complete witty sentence (6 to 10 words, under {max_chars - 6} chars) reacting to signal quality in your active character personality. Do NOT repeat hop count, SNR, RSSI, or any username. No quotes, emojis, hashtags, or parentheses.",
            fallbacks,
            cmd_kind="test_unique",
        )
        q = re.sub(r"\s+", " ", str(q or "")).replace('"', "").strip()
        stem = re.sub(r"[^a-z0-9]", "", str(sender_label or "").lower())[:4]
        if len(stem) >= 4 and stem in q.lower():
            q = random.choice(fallbacks)
        if budget >= 12 and q:
            while len(q.encode("utf-8")) > budget and " " in q:
                q = q.rsplit(" ", 1)[0].rstrip(".,;:!?-")
            while " " in q and q.rsplit(" ", 1)[1].lower() in {"to", "at", "for", "with", "in", "on", "of", "by", "from", "and", "or", "but", "the", "a", "an", "as", "into"}:
                q = q.rsplit(" ", 1)[0].rstrip(".,;:!?-")
            if len(q.encode("utf-8")) > budget:
                q = q[:budget].rstrip(".,;:!?-")
            if q and q[-1] not in ".!?":
                if len((q + ".").encode("utf-8")) <= budget:
                    q += "."
            return SingleMessage(f"{prefix}{q}{telemetry}")
        return SingleMessage(f"{prefix}{hops} hops SNR: {snr_str} RSSI: {rssi_str} Rx: {rx_time}".strip())

    if cmd == "path":
        q = await _snark_quip(
            f"{sender_label} ran a radio path trace ({hops} hops). Write ONE super-short 5-to-9-word witty line in your active character personality without any numbers or emojis. Never use the word enthusiasm.",
            [
                "Trace logged—here is your RF path:",
                "Signal survived; routing receipts below:",
                "Hop trail pulled from the RF ledger:",
                "Radio check confirmed; repeater path below:",
                "Your electrons took the scenic route:",
                "Packet decoded intact; trail below:",
            ],
            cmd_kind="path",
        )
        if len(q.encode("utf-8")) > 54:
            q = q[:53].rsplit(" ", 1)[0].rstrip(".,;:!?-") + "."
        header = f"@[{sender_label}] {q}"
        if hops == 0 or not hex_hops:
            return SingleMessage(f"{header}\nDirect (0 hops | SNR {snr})")
        max_total_bytes = 212
        raw_entries = []
        for hx in hex_hops:
            rname = (repeater_name_for_hash(hx) or "Unknown").strip()
            raw_entries.append((hx, rname))
        name_cap = 26
        while name_cap >= 8:
            lines = [header] + [f"{hx}: {rn[:name_cap]}" for hx, rn in raw_entries]
            candidate = "\n".join(lines)
            if len(candidate.encode("utf-8")) <= max_total_bytes:
                return candidate
            name_cap -= 2
        lines = [header] + [f"{hx}: {rn[:8]}" for hx, rn in raw_entries]
        return "\n".join(lines) 
    return None


def _next_noaa_broadcast_reply(prompt: str):
    global _NEXT_NOAA_RUN_TS
    q = re.sub(r"[^a-z0-9\s]", "", str(prompt or "").lower()).strip()
    has_topic = ("noaa" in q and any(w in q for w in ("broadcast", "update", "report", "forecast", "alert", "wx", "weather"))) or ("weather broadcast" in q)
    has_time = any(w in q for w in ("next", "when", "until", "time", "long", "eta"))
    if not (has_topic and has_time):
        return None
    noaa = app_config.get("noaa") or {}
    if not noaa.get("enabled", True):
        return "NOAA scheduled broadcast is currently disabled."
    _, total_secs = _parse_noaa_hms(noaa)
    if _NEXT_NOAA_RUN_TS is None or _NEXT_NOAA_RUN_TS <= time.time():
        _NEXT_NOAA_RUN_TS = _compute_next_noaa_ts(noaa_cfg, total_secs)
    rem = max(0, int(round(_NEXT_NOAA_RUN_TS - time.time())))
    hrs, rem_m = divmod(rem, 3600)
    mins, secs = divmod(rem_m, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d} until next noaa broadcast"

def _debian_trixie_terminal_summary(prompt: str, sender_id, error: Exception | None = None) -> str:
    try:
        q = str(prompt or "").strip().lower()
        host = socket.gethostname()
        user = getpass.getuser()
        sender_label = str(sender_id or "unknown").replace("channel:", "ch:")[:24]
        def _sh(cmd: list[str]) -> str:
            try:
                return subprocess.run(cmd, capture_output=True, text=True, timeout=2).stdout.strip()
            except Exception:
                return ""
        os_name = "Debian GNU/Linux 13 (trixie)"
        kernel = _sh(["uname", "-srm"]) or "Linux aarch64"
        up = _sh(["uptime", "-p"]) or "up"
        id_out = _sh(["id"]) or f"uid={os.getuid()}({user})"
        who_tty = _sh(["who", "am", "i"])
        ips = []
        for ln in _sh(["ip", "-br", "-4", "a"]).splitlines():
            p = ln.split()
            if len(p) >= 3 and p[0] != "lo":
                ips.append(f"{p[0]}:{p[2]}")
        ip_out = " | ".join(ips) or "no IPv4"
        mem_parts = _sh(["free", "-m"]).splitlines()
        mem_str = ""
        if len(mem_parts) >= 2:
            cols = mem_parts[1].split()
            if len(cols) >= 3:
                mem_str = f"RAM {cols[2]}/{cols[1]}MB"
        df_parts = _sh(["df", "-h", "/"]).splitlines()
        disk_str = ""
        if len(df_parts) >= 2:
            dcols = df_parts[1].split()
            if len(dcols) >= 5:
                disk_str = f"Disk {dcols[2]}/{dcols[1]} ({dcols[4]})"

        if any(k in q for k in ("who am i", "whoami", "who i am", "my user", "current user")):
            tty_note = f"who am i: '{who_tty}'" if who_tty else "who am i: empty (no TTY in daemon)"
            body = (
                f"Debian 13 (Trixie) terminal on {host}: effective user is '{user}' ({id_out}). "
                f"{tty_note}. Your MeshCore sender ID is {sender_label}. "
                f"System running {kernel}, {up}, IP {ip_out}."
            )
        elif any(k in q for k in ("ip", "network", "address", "wifi", "wlan", "eth")):
            body = (
                f"Debian 13 (Trixie) network on {host}: {ip_out}. "
                f"Dashboard port 47319 active, OpenWebRX+ on-demand port 8073. "
                f"Host {kernel}, {up}, user '{user}'."
            )
        elif any(k in q for k in ("mem", "ram", "disk", "storage", "cpu", "temp", "uptime", "status", "health")):
            body = (
                f"Debian 13 (Trixie) telemetry on {host} ({kernel}): {up}. "
                f"{mem_str}, {disk_str}. Network {ip_out}. "
                f"Active user '{user}' handling MeshCore radio + NOAA SDR."
            )
        else:
            err_note = f"AI backend note ({type(error).__name__}: {str(error)[:75]}). " if error else ""
            body = (
                f"Debian 13 (Trixie) server {host} ({kernel}, {up}): {err_note}"
                f"User '{user}', {mem_str}, {disk_str}, IP {ip_out}. "
                f"Ask 'who am i', 'status', 'network', 'when is next noaa broadcast', or use /help."
            )
        if len(body) < 220:
            body += f" Host OS: {os_name}; MeshCore bot online on {host}."
        return body[:740]
    except Exception as _fallback_err:
        return f"Debian 13 (Trixie) server {socket.gethostname()}: online and connected to MeshCore ({_fallback_err})."

PENDING_PERSONALITY_MENU = {}
PERSONALITY_MENU_CHOICES = [
    ("1", "default", "Helpful Relay Operator (Default)"),
    ("2", "tars", "Dry-Wit Tactical AI"),
    ("3", "costanza", "Neurotic Overthinker"),
    ("4", "stewie", "Posh Evil Mastermind"),
]

def _personality_label(key: str) -> str:
    k = normalize_personality_key(key)
    for _, code, label in PERSONALITY_MENU_CHOICES:
        if code == k:
            return label
    return "Helpful Relay Operator (Default)"

def _apply_personality_choice(key: str) -> str:
    global app_config, bot_settings
    norm = normalize_personality_key(key)
    updated_config = {
        **app_config,
        "bot": {
            **bot_settings,
            "personality": norm,
        },
    }
    CONFIG_FILE_PATH.write_text(json.dumps(updated_config, indent=2) + "\n", encoding="utf-8")
    app_config = updated_config
    bot_settings = {**bot_settings, "personality": norm}
    lbl = _personality_label(norm)
    log_to_dash(f"Personality changed via chat to {lbl}")
    return lbl

def build_personality_ollama_context(sender_id, prompt):
    """Return (None, reply) for personality chat, else (None, None)."""
    low = str(prompt or "").strip().lower().strip("?!.,# ")
    sid = str(sender_id or "default").lower()
    now = time.time()

    for k, (_, ts) in list(PENDING_PERSONALITY_MENU.items()):
        if now - ts > 300:
            PENDING_PERSONALITY_MENU.pop(k, None)

    cur = _personality_label(bot_settings.get("personality", "default")).replace(" (Default)", "")
    menu = "Which one?\n" + "\n".join(label for _, _, label in PERSONALITY_MENU_CHOICES)

    asked = bool(re.match(r"(?:did|have|has)\b.*\bpersonality\b", low))
    wants_change = not asked and bool(
        low in {"personality", "/personality"}
        or re.search(r"\b(?:change|switch|set|update|select|pick|choose)\b.*\bpersonality\b", low)
    )
    wants_check = asked or bool(
        re.search(r"\b(?:what|which|show|check|tell|current|active)\b.*\bpersonality\b", low)
    )
    direct = re.search(r"\bpersonality\s+to\s+(.+)$", low) if wants_change else None
    stage = PENDING_PERSONALITY_MENU.pop(sid, (None, 0))[0]

    if direct or stage:
        names = {
            "default": {"helpful", "relay", "operator", "default"},
            "tars": {"dry", "wit", "tactical", "tactial"},
            "costanza": {"neurotic", "overthinker"},
            "stewie": {"posh", "evil", "mastermind"},
        }
        filler = {"the", "a", "ai", "one", "please", "i", "want", "pick", "choose"}
        choice = direct.group(1) if direct else low
        words = set(re.findall(r"[a-z]+", choice)) - filler
        for num, code, label in PERSONALITY_MENU_CHOICES:
            if choice.strip() == num or (words and words <= names[code]):
                name = _apply_personality_choice(code).replace(" (Default)", "")
                return None, f"Done. I'm now the {name}."

    if stage:
        said = low.replace(",", " ").split()
        first = said[0] if said else ""
        if first in {"no", "nope", "nah", "cancel", "nevermind"}:
            return None, f"Okay, I'll stay the {cur}."
        if stage == "confirm" and first in {"yes", "y", "yeah", "yep", "yup", "sure", "ok", "okay"}:
            PENDING_PERSONALITY_MENU[sid] = ("choose", now)
            return None, menu
        if (stage == "choose" and len(said) <= 4 and not (wants_change or wants_check)
                and first.lstrip("/") not in {"ping", "test", "path", "wx", "weather", "help"}):
            PENDING_PERSONALITY_MENU[sid] = ("choose", now)
            return None, "Sorry, " + menu[0].lower() + menu[1:]

    if wants_change:
        PENDING_PERSONALITY_MENU[sid] = ("choose", now)
        return None, menu
    if wants_check:
        PENDING_PERSONALITY_MENU[sid] = ("confirm", now)
        return None, f"I'm currently the {cur}. Do you want to change my personality?"

    return None, None

async def generate_ai_response(sender_id, prompt, allow_settings_update=True):
    _personality_sys_hint, _personality_fallback = build_personality_ollama_context(sender_id, prompt)

    command_reply = await handle_slash_command(sender_id, prompt, allow_settings_update)
    if command_reply is not None:
        return command_reply

    if _personality_fallback and not _personality_sys_hint:
        return _personality_fallback

    if allow_settings_update:
        greeting_reply = update_greeting_setting_from_message(prompt)
        if greeting_reply is not None:
            return greeting_reply

        settings_reply = update_bot_settings_from_prompt(prompt)
        if settings_reply is not None:
            return settings_reply

        clear_reply = clear_chat_memory_reply(sender_id, prompt)
        if clear_reply is not None:
            return clear_reply

    noaa_next = _next_noaa_broadcast_reply(prompt)
    if noaa_next is not None:
        return noaa_next

    weather_reply = await fetch_weather_response(prompt, sender_id)
    if weather_reply is not None:
        return weather_reply

    normalized = prompt.strip().lower()
    if normalized in {"hello", "helo", "hi", "hey"}:
        return "Hello! How can I help?"
    if normalized.strip("!?. ") in {"ping", "test", "testing", "radio check"}:
        return "Pong! I'm online and listening."
    if normalized in {"how", "what", "why"}:
        return "Could you clarify your question?"

    # Keep the full conversation in memory for this session; it's only
    # cleared when the user asks or the dashboard is restarted.
    history = conversation_history[sender_id]
    history.append({"role": "user", "content": prompt})
    del history[:-MAX_HISTORY_MESSAGES]
    reply_prefix = f"{bot_settings['name']}: " if str(sender_id).startswith("channel:") else ""
    reply_limit_packets = current_reply_packet_limit()
    reply_limit = reply_limit_packets * (
        MAX_MESHCORE_MESSAGE_LENGTH - 10 - len(reply_prefix)
    )

    _prof = active_personality_profile()
    system = (
        f"You are {bot_settings['name']}, a helpful AI assistant running on Ollama over MeshCore LoRa radio. "
        f"Use this communication style for tone and phrasing: {_prof['system']}. "
        f"The current date and time is {datetime.now():%A, %B %d, %Y at %I:%M %p}. "
        "Reply naturally and conversationally just like a helpful terminal chat assistant answering the user's question directly. "
        "Do NOT output status cards, system dumps, backticks, or markdown bullet lists—write smooth plain sentences only. "
        f"Summarize your response so it fits cleanly across 2 to 6 short mesh-radio packets (between 200 and {max(300, reply_limit)} characters total). "
        "You have no internet access, so say so briefly if asked for live news, scores, or prices."
        + (f" {_personality_sys_hint}" if _personality_sys_hint else "")
    )
    try:
        loop = asyncio.get_running_loop()
        reply = await loop.run_in_executor(
            executor,
            sync_generate,
            [{"role": "system", "content": system}, *history],
            app_state["selected_model"],
            reply_limit,
        )
        if looks_like_gibberish(reply, prompt):
            log_to_dash("Model returned garbled text; retrying with a fresh conversation.")
            conversation_history.pop(sender_id, None)
            history = conversation_history[sender_id]
            history.append({"role": "user", "content": prompt})
            reply = await loop.run_in_executor(
                executor,
                sync_generate,
                [{"role": "system", "content": system}, *history],
                app_state["selected_model"],
                reply_limit,
            )
            if looks_like_gibberish(reply, prompt):
                history.pop()
                return "Sorry, I couldn't generate a clear answer. Please try again."
        reply = re.sub(r'\([^()]{1,120}\)', ' ', reply)
        reply = re.sub(r'[`*_#]+', '', reply).strip()
        reply = re.sub(r'\s+', ' ', reply).strip()
        if _personality_fallback:
            reply = f"{reply} {_personality_fallback}".strip()
        reply = limit_ai_reply(reply, reply_limit)
        history.append({"role": "assistant", "content": reply})
        return reply
    except Exception as error:
        log_to_dash(f"Ollama error using {app_state['selected_model']}: {error}")
        if history and history[-1]["role"] == "user":
            history.pop()
        return (
            f"Hey! {bot_settings['name']} here—the local Ollama model is currently busy or offline "
            f"({type(error).__name__}), so I could not generate a full AI reply just now. "
            "Give me a moment or check Settings -> Ollama and try asking again!"
        )


async def send_to_target(target, target_type, message, timestamp=None):
    if target_type == "node":
        _, contact = find_contact_entry(target)
        res = None
        for attempt in range(3):
            res = await meshcore_instance.commands.send_msg(contact or target, message)
            if res is None or res.type != EventType.ERROR:
                return res
            if attempt < 2:
                await asyncio.sleep(0.8)
        return res

    try:
        channel_index = int(target)
    except ValueError as error:
        raise ValueError("Channel target must be a numeric channel index") from error

    for name in ("send_chan_msg", "send_channel_msg", "send_channel_message"):
        method = getattr(meshcore_instance.commands, name, None)
        if method:
            if timestamp is not None and name == "send_chan_msg":
                return await method(channel_index, message, timestamp)
            return await method(channel_index, message)
    raise RuntimeError("This MeshCore version has no channel-send method")


def echo_hop_key(log_data):
    path = str(log_data.get("path") or "")
    size = log_data.get("path_hash_size") or 1
    if log_data.get("path_len", 0) > 0 and path:
        return path[-size * 2:]
    return "direct"


def repeater_name_for_hash(hash_hex):
    if hash_hex == "direct":
        return "Direct"
    hx = str(hash_hex or "").strip().lower()
    if not hx:
        return None
    best_name = None
    for contact_id, entry in app_state["contacts"].items():
        contact = entry.get("contact", entry) if isinstance(entry, dict) else {}
        pk = str(contact.get("public_key", contact_id)).lower()
        if pk.startswith(hx):
            nm = display_name(contact_id, entry)
            if int(contact.get("type") or 0) in (2, 3):
                return nm
            if not best_name:
                best_name = nm
    for pk, rec in discovered_nodes_by_key.items():
        if str(pk).lower().startswith(hx) and rec.get("name"):
            nm = str(rec["name"]).strip()
            if int(rec.get("type") or 0) in (2, 3):
                return nm
            if not best_name:
                best_name = nm
    return best_name

def _unused_old_repeater_name_for_hash(hash_hex):
    for contact_id, entry in app_state["contacts"].items():
        contact = entry.get("contact", entry) if isinstance(entry, dict) else {}
        public_key = str(contact.get("public_key", "")) if isinstance(contact, dict) else ""
        if public_key.lower().startswith(hash_hex.lower()):
            return display_name(contact_id, contact)
    return ""


def path_nodes(path_hex, path_len, path_hash_size=None):
    if not isinstance(path_hex, str) or not isinstance(path_len, int) or path_len <= 0:
        return []
    size = path_hash_size or max(1, len(path_hex) // 2 // path_len)
    step = size * 2
    hashes = [path_hex[i:i + step] for i in range(0, path_len * step, step)]
    return [{"hash": h, "name": repeater_name_for_hash(h)} for h in hashes if h]


async def send_to_target_with_pending_confirmation(target, target_type, message):
    early_ack_codes = set()
    echoes = []
    subscriptions = []
    subscribe = getattr(meshcore_instance, "subscribe", None)
    ack_type = getattr(EventType, "ACK", None)
    if subscribe and ack_type is not None:
        subscriptions.append(
            subscribe(ack_type, lambda event: early_ack_codes.add(event.attributes.get("code")))
        )
    is_room_server = False
    if target_type == "node":
        _, _c = find_contact_entry(target)
        is_room_server = isinstance(_c, dict) and str(_c.get("type", "")) == "3"
    # Repeater re-broadcasts show up in the RX log; channel text (5), room text (2), or DM ACK (3).
    echo_payload_types = {5} if target_type == "channel" else ({2, 3} if is_room_server else {3})
    if subscribe and hasattr(EventType, "RX_LOG_DATA"):
        subscriptions.append(
            subscribe(
                EventType.RX_LOG_DATA,
                lambda event: echoes.append(event.payload)
                if isinstance(event.payload, dict)
                and event.payload.get("payload_type") in echo_payload_types
                else None,
            )
        )
    if is_room_server and subscribe and hasattr(EventType, "CONTACT_MSG_RECV"):
        target_prefix = str(target).lower()[:12]
        subscriptions.append(
            subscribe(
                EventType.CONTACT_MSG_RECV,
                lambda event: echoes.append(event.payload)
                if isinstance(event.payload, dict)
                and str(event.payload.get("pubkey_prefix", "")).lower().startswith(target_prefix[:8])
                else None,
            )
        )
    send_timestamp = int(time.time()) if target_type == "channel" else None

    def cleanup():
        for subscription in subscriptions:
            subscription.unsubscribe()

    try:
        result = await send_to_target(target, target_type, message, send_timestamp)
    except Exception:
        cleanup()
        raise

    if result.type == EventType.ERROR:
        cleanup()
        return result, None, None

    ack_code = None
    if isinstance(result.payload, dict):
        expected_ack = result.payload.get("expected_ack")
        if expected_ack is not None:
            ack_code = expected_ack.hex() if hasattr(expected_ack, "hex") else str(expected_ack)

    def matching_echoes():
        if target_type == "channel":
            return [
                log for log in echoes
                if abs(int(log.get("sender_timestamp") or 0) - int(send_timestamp or 0)) <= 3
                and str(log.get("message", "")).endswith(message)
            ]
        if is_room_server and echoes:
            return list(echoes)
        if ack_code is None:
            return []
        return [
            log for log in echoes
            if isinstance(log.get("pkt_payload"), (bytes, bytearray))
            and bytes(log["pkt_payload"][:4]).hex() == ack_code
        ]

    async def wait_for_confirmation(chat_message):
        loop = asyncio.get_running_loop()
        _mm_match = re.match(r"^(VI1|VE3|VM1):([0-9a-z]+):", str(message or "").strip(), re.I)
        _mm_id = _mm_match.group(2) if _mm_match else ""
        deadline = loop.time() + (90.0 if _mm_id else 15.0)
        delivered = False
        try:
            while loop.time() < deadline:
                matched = matching_echoes()
                _pulled = False
                if _mm_id:
                    try:
                        import mm_send as _mms
                        _pulled = _mm_id in getattr(_mms, "PULLED", ())
                    except Exception:
                        pass
                acked = (target_type == "node" and ack_code in early_ack_codes) or _pulled
                if matched or acked:
                    if not delivered:
                        delivered = True
                        # Keep listening briefly so late repeaters are counted too.
                        deadline = loop.time() + 8.0
                    repeaters = {}
                    for log in matched:
                        repeaters.setdefault(echo_hop_key(log), log)
                    heard = len([k for k in repeaters if k != 'direct'])
                    if chat_message.get("heard") != heard or chat_message.get("status") != "delivered":
                        chat_message["heard"] = heard
                        chat_message["heard_repeaters"] = [
                            {"hash": key, "name": repeater_name_for_hash(key)}
                            for key in repeaters
                        ]
                        update_chat_message_status(chat_message, "delivered")
                await asyncio.sleep(0.5)
            if not delivered and target_type != "channel" and not is_room_server:
                update_chat_message_status(chat_message, "failed")
        finally:
            cleanup()

    return result, wait_for_confirmation, None


def schedule_delivery_status_update(message, pending_confirmation, _unused=None):
    if pending_confirmation is None:
        update_chat_message_status(message, "failed")
        return

    async def run():
        try:
            await pending_confirmation(message)
        except Exception as error:
            log_to_dash(f"Delivery confirmation unavailable: {error}")
            update_chat_message_status(message, "failed")

    return asyncio.create_task(run())


async def handle_incoming_message(event):
    if not meshcore_instance or not app_state["is_connected"]:
        log_to_dash("Ignored incoming DM because the device is not connected.")
        return

    packet = event.payload or {}
    sender = packet.get("sender") or packet.get("pubkey_prefix")
    text = packet.get("text", "").strip()
    if not sender or not text:
        return

    # Replies to remote-management commands go to the waiting request, never to the AI bot.
    sender_lc = str(sender).lower()
    matched_waiters = [
        q for prefix, q in list(cli_reply_waiters.items())
        if sender_lc.startswith(prefix) or prefix.startswith(sender_lc)
    ]
    if packet.get("txt_type") == 1 or (matched_waiters and sender_lc not in PENDING_PERSONALITY_MENU):
        for q in matched_waiters:
            q.put_nowait(text)
        return

    message_id = packet.get("id") or f"{sender}:{packet.get('sender_timestamp', '')}:{text}"
    if message_id in processed_messages:
        return
    processed_messages.add(message_id)
    resolved_sender = resolve_contact_id(sender)
    info = reception_info(packet)
    if "path_nodes" not in info:
        # DM frames carry no repeater list, so fall back to the route stored for this contact.
        entry = app_state["contacts"].get(resolved_sender)
        contact = entry.get("contact", entry) if isinstance(entry, dict) else {}
        if isinstance(contact, dict) and isinstance(contact.get("out_path_len"), int):
            nodes = path_nodes(contact.get("out_path"), contact["out_path_len"])
            if nodes:
                info["path_nodes"] = nodes

    _entry = app_state["contacts"].get(resolved_sender)
    _contact = _entry.get("contact", _entry) if isinstance(_entry, dict) else {}
    _is_room = (isinstance(_contact, dict) and str(_contact.get("type", "")) == "3") or packet.get("txt_type") == 2
    room_sender = ""
    query_text = text
    sig_hex = str(packet.get("signature") or "").strip().lower()
    if _is_room and sig_hex:
        for _cid, _centry in app_state["contacts"].items():
            _c = _centry.get("contact", _centry) if isinstance(_centry, dict) else {}
            _pk = str(_c.get("public_key", _cid)).lower()
            if _pk.startswith(sig_hex):
                room_sender = display_name(_cid, _centry)
                break
        if not room_sender:
            for _pk, _rec in discovered_nodes_by_key.items():
                if _pk.startswith(sig_hex) and _rec.get("name"):
                    room_sender = str(_rec["name"]).strip()
                    break
        if not room_sender:
            room_sender = sig_hex.upper()
    if _is_room:
        _rm_match = re.match(r"^\s*(?:\[([^\]]{1,40})\]|([^:\r\n\[]{1,40}):)\s*(.*)$", text, re.S)
        if _rm_match:
            _cand = (_rm_match.group(1) or _rm_match.group(2) or "").strip()
            _rest = (_rm_match.group(3) or "").strip()
            if _cand and _cand.lower() == str(bot_settings.get("name", "")).strip().lower():
                return
            if _cand and not room_sender:
                room_sender = _cand
            if _rest:
                query_text = _rest
    _led_sender = room_sender if (_is_room and room_sender) else display_name(resolved_sender, _entry)
    queue_led_banner(f"{_led_sender}: {query_text}", kind=("channel" if _is_room else "dm"))
    if _is_room:
        if room_sender:
            info["sender_name"] = room_sender

    add_chat_message("node", resolved_sender, "incoming", text, info)
    record_trace_event("direct", "inbound", resolved_sender)
    log_to_dash(f"Received DM from {room_sender or sender}: {text}")

    if not _is_bot_reply_allowed("room" if _is_room else "node", resolved_sender):
        return
    _dm_sid = f"{resolved_sender}:{room_sender}" if room_sender else sender
    _probe_sender = room_sender if (_is_room and room_sender) else str(sender)
    _mm_qt = query_text.strip()
    if _mm_qt.upper().startswith(("VR1:", "VR3:")):
        return
    _mm_m = re.match(r"^(VI1|VE3|VM1):([0-9a-z]+)(?::[0-9a-z]+){2,}(?:\s+(.*))?$", _mm_qt, re.I)
    if _mm_m:
        _k = "📷 Photo" if _mm_m.group(1).upper() == "VI1" else "🎙 Voice"
        _mid = _mm_m.group(2)
        _cap = (_mm_m.group(3) or "").strip()
        _ack = f"{_k} received ({_mid})" + (f": {_cap}" if _cap and not re.match(r"^(IMAGE|VOICE|PTT)$", _cap, re.I) else ".")
        reply = SingleMessage(_ack[:115])
        await send_response_packets(resolved_sender, reply, info)
        return
    _lm_cmd = query_text.strip().lower()
    if _lm_cmd in {"/livemap on", "/livemap off", "/livemap status", "/livemap"}:
        _admins = [str(a).strip().lower() for a in (app_config.get("bot", {}).get("admins") or []) if str(a).strip()]
        _sender_l = str(resolved_sender or sender or "").strip().lower()
        if _admins and not any(_sender_l.startswith(a) or a.startswith(_sender_l[:12]) for a in _admins):
            reply = SingleMessage("Unauthorized: /livemap is restricted to bot admins.")
        else:
            _act = "start" if _lm_cmd == "/livemap on" else ("stop" if _lm_cmd == "/livemap off" else "status")
            try:
                _run, _ = await _set_livemap_service(_act)
                reply = SingleMessage(f"Live Map service {'STARTED (recording 24/7)' if _run else 'PAUSED (0% CPU)'}.")
            except Exception as _lm_err:
                reply = SingleMessage(f"Live Map command failed: {_lm_err}")
    else:
        reply = None if str(_dm_sid).lower() in PENDING_PERSONALITY_MENU else await handle_mesh_probe(query_text, _probe_sender if _is_room else "", packet, info)
    if reply is None:
        reply = await generate_ai_response(_dm_sid, query_text)
    if _is_room and room_sender and reply:
        if isinstance(reply, SingleMessage):
            if not str(reply).startswith(f"@[{room_sender}]"):
                reply = SingleMessage(f"@[{room_sender}] {reply}")
        elif not str(reply).startswith(f"@[{room_sender}]"):
            reply = f"@[{room_sender}] {reply}"
    log_to_dash(f"AI reply: {reply}")
    _is_dm_probe = query_text.strip().lower() in ("ping", "test", "path") or query_text.strip().lower().startswith(("ping ", "test "))
    dm_limit = 2 if _is_dm_probe else (max(6, current_reply_packet_limit()) if text.strip().lower().startswith('/help') else current_reply_packet_limit())
    reply_parts = split_reply_into_messages(reply, max_parts=dm_limit)

    async with paced_hardware_lock():
        try:
            for part_number, part in enumerate(reply_parts, start=1):
                if part_number > 1:
                    await asyncio.sleep(HARDWARE_SEND_INTERVAL)
                result, pending_delivery, hops = await send_to_target_with_pending_confirmation(
                    sender, "node", part
                )
                if result.type == EventType.ERROR:
                    log_to_dash(
                        f"Hardware rejected reply part {part_number}/"
                        f"{len(reply_parts)}: {result.payload}"
                    )
                    return
                sent_message = add_chat_message("node", resolved_sender, "outgoing", part)
                update_chat_message_status(sent_message, "sent")
                schedule_delivery_status_update(sent_message, pending_delivery, hops)
                record_trace_event("direct", "outbound", resolved_sender)
            log_to_dash(
                f"Direct message reply sent in {len(reply_parts)} message(s)."
            )
        except Exception as error:
            log_to_dash(f"Message send error: {error}")


def _is_bot_reply_allowed(kind: str, target_id: str) -> bool:
    rt = (app_config.get("bot") or {}).get("reply_targets")
    if not isinstance(rt, dict):
        return True
    chs = [str(x) for x in (rt.get("channels") or [])]
    rms = [str(x).lower() for x in (rt.get("room_servers") or [])]
    nds = [str(x).lower() for x in (rt.get("nodes") or [])]
    if not (chs or rms or nds):
        return True
    tid = str(target_id or "").strip().lower()
    if kind == "channel":
        return tid in chs
    if kind == "room":
        return any(tid.startswith(r) or r.startswith(tid) for r in rms if r)
    return any(tid.startswith(n) or n.startswith(tid) for n in nds if n)


async def handle_incoming_channel_message(event):
    if not meshcore_instance or not app_state["is_connected"]:
        return

    packet = event.payload or {}
    channel_index = packet.get("channel_idx")
    text = packet.get("text", "").strip()
    if channel_index is None or not text:
        return

    bot_prefix = f"{bot_settings['name']}:"
    message_text = text
    if message_text.startswith("[") and "] " in message_text:
        message_text = message_text.split("] ", 1)[1]
    if message_text.casefold().startswith(bot_prefix.casefold()):
        return

    channel_target = str(channel_index)
    message_id = packet.get("id") or (
        f"channel:{channel_target}:{packet.get('sender_timestamp', '')}:"
        f"{text}"
    )
    if message_id in processed_messages:
        return
    processed_messages.add(message_id)
    if parse_channel_sender(text).casefold() in blocked_senders:
        return
    add_chat_message("channel", channel_target, "incoming", text, reception_info(packet))
    _ch_entry = next((v for k, v in (app_state.get("channels") or {}).items() if str(k) == channel_target), None)
    _ch_label = display_name(channel_target, _ch_entry) if _ch_entry is not None else f"#{channel_target}"
    queue_led_banner(f"[{_ch_label}] {text}", kind="channel")
    record_trace_event("channel", "inbound", channel_target)
    log_to_dash(f"Received channel {channel_target} message: {text}")

    # Some MeshCore clients prefix channel text with the sender's name
    # (e.g. "[Alice] /bot ..." or "Alice: /bot ...") before it reaches us,
    # so look for /bot anywhere after a word boundary rather than only at
    # the very start of the message.
    if not _is_bot_reply_allowed("channel", channel_target):
        return
    ch_info = reception_info(packet)
    ch_sender = parse_channel_sender(text) or 'Node'
    allow_probe = _is_probe_allowed_channel(channel_target) or bool(re.match(r"^(?:/bot\b|/sysenergy\b)", message_text.strip(), re.I))
    reply = await handle_mesh_probe(message_text, ch_sender, packet, ch_info) if allow_probe else None
    is_probe = reply is not None
    if reply is None:
        reply = update_greeting_setting_from_message(message_text, channel_target)
    if reply is None:
        bot_command = re.search(r"(?:^|\s)/bot(?:\s+|$)", message_text, re.IGNORECASE)
        if bot_command is None:
            return
        prompt = message_text[bot_command.end():].strip()
        if not prompt:
            return

        reply = await generate_ai_response(
            f"channel:{channel_target}",
            prompt,
            allow_settings_update=False,
        )
    # Address all channel replies to the asker so others in the channel can tell who it's for.
    sender_match = re.match(r"^\s*(?:\[([^\]]{1,40})\]|([^:\r\n\[]{1,40}):)\s", text)
    sender_name = (sender_match.group(1) or sender_match.group(2)).strip() if sender_match else (ch_sender if ch_sender and ch_sender != "Node" else "")
    if reply and sender_name:
        if isinstance(reply, SingleMessage):
            if not str(reply).startswith(f"@[{sender_name}]"):
                reply = SingleMessage(f"@[{sender_name}] {reply}")
        elif not str(reply).startswith(f"@[{sender_name}]"):
            reply = f"@[{sender_name}] {reply}"
    log_to_dash(f"AI channel reply: {reply}")
    reply_parts = split_reply_into_messages(
        reply,
        prefix="" if is_probe else f"{bot_settings['name']}: ",
        max_parts=min(2, current_reply_packet_limit()) if is_probe else current_reply_packet_limit(),
    )

    async with paced_hardware_lock():
        try:
            for part_number, part in enumerate(reply_parts, start=1):
                if part_number > 1:
                    await asyncio.sleep(HARDWARE_SEND_INTERVAL)
                result, pending_delivery, hops = await send_to_target_with_pending_confirmation(
                    channel_target, "channel", part
                )
                if result.type == EventType.ERROR:
                    log_to_dash(
                        f"Hardware rejected channel reply part {part_number}/"
                        f"{len(reply_parts)}: {result.payload}"
                    )
                    return
                sent_message = add_chat_message(
                    "channel", channel_target, "outgoing", part
                )
                update_chat_message_status(sent_message, "sent")
                schedule_delivery_status_update(sent_message, pending_delivery, hops)
                record_trace_event("channel", "outbound", channel_target)
            log_to_dash(
                f"Channel reply sent in {len(reply_parts)} message(s)."
            )
        except Exception as error:
            log_to_dash(f"Channel message send error: {error}")


DISCOVERED_NODES_PATH = Path.home() / ".config" / "meshcore-ollama-bot" / "discovered_nodes.json"

def load_discovered_nodes():
    try:
        data = json.loads(DISCOVERED_NODES_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            discovered_nodes_by_key.update(data)
    except Exception:
        pass

def save_discovered_nodes():
    try:
        DISCOVERED_NODES_PATH.parent.mkdir(parents=True, exist_ok=True)
        DISCOVERED_NODES_PATH.write_text(json.dumps(discovered_nodes_by_key), encoding="utf-8")
    except Exception:
        pass

load_discovered_nodes()

MQTT_BRIDGE_STATS = {"forwarded": 0, "last_publish": None, "last_error": ""}

def _get_mqtt_bridge_cfg():
    cfg = app_config if "app_config" in globals() and isinstance(app_config, dict) else {}
    mb = cfg.get("mqtt_bridge") if isinstance(cfg, dict) else {}
    mb = mb if isinstance(mb, dict) else {}
    return {
        "enabled": bool(mb.get("enabled", True)),
        "host": str(mb.get("host") or "127.0.0.1").strip(),
        "port": int(mb.get("port") or 1883),
        "topic_prefix": str(mb.get("topic_prefix") or "meshcore/BDL").strip().strip("/"),
        "username": str(mb.get("username") or "").strip(),
        "password": str(mb.get("password") or ""),
    }

def _mqtt_pub_async(topic, msg):
    mb = _get_mqtt_bridge_cfg()
    if not mb["enabled"] or not mb["host"]:
        return False
    cmd = ["mosquitto_pub", "-h", mb["host"], "-p", str(mb["port"]), "-t", topic, "-m", json.dumps(msg)]
    if mb["username"]:
        cmd += ["-u", mb["username"]]
    if mb["password"]:
        cmd += ["-P", mb["password"]]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        MQTT_BRIDGE_STATS["forwarded"] += 1
        MQTT_BRIDGE_STATS["last_publish"] = datetime.now(timezone.utc).isoformat()
        MQTT_BRIDGE_STATS["last_error"] = ""
        return True
    except Exception as exc:
        MQTT_BRIDGE_STATS["last_error"] = str(exc)
        return False

def _resolve_gateway_meta():
    dev = app_state.get("device_settings") if isinstance(app_state.get("device_settings"), dict) else {}
    si = getattr(meshcore_instance, "self_info", None) if "meshcore_instance" in globals() and meshcore_instance else None
    si_dict = si if isinstance(si, dict) else (vars(si) if si and hasattr(si, "__dict__") else {})
    oid = str(
        app_state.get("self_public_key")
        or si_dict.get("public_key")
        or dev.get("public_key")
        or "madhat-gateway"
    )
    oname = str(
        si_dict.get("name")
        or dev.get("name")
        or app_state.get("node_name")
        or app_state.get("device_name")
        or "MeshCore-Madhat"
    )
    lat = dev.get("adv_lat") or si_dict.get("adv_lat") or si_dict.get("lat") or 0.0
    lon = dev.get("adv_lon") or si_dict.get("adv_lon") or si_dict.get("lon") or 0.0
    try:
        lat = float(lat)
        lon = float(lon)
    except Exception:
        lat, lon = 0.0, 0.0
    return oid, oname, lat, lon

def _sync_contacts_to_livemap():
    try:
        mb = _get_mqtt_bridge_cfg()
        if not mb.get("enabled"):
            return
        oid, _, _, _ = _resolve_gateway_meta()
        role_map = {1: "companion", 2: "repeater", 3: "room"}
        seen_pks = set()
        for src in (app_state.get("contacts") or [], list((app_state.get("heard_nodes") or {}).values())):
            for c in src:
                if not isinstance(c, dict):
                    continue
                pk = str(c.get("public_key") or c.get("id") or "").strip().lower()
                if len(pk) != 64 or pk == oid or pk in seen_pks:
                    continue
                try:
                    clat = float(c.get("adv_lat") or c.get("lat") or 0.0)
                    clon = float(c.get("adv_lon") or c.get("lon") or 0.0)
                except Exception:
                    continue
                if clat == 0.0 and clon == 0.0:
                    continue
                seen_pks.add(pk)
                cname = str(c.get("adv_name") or c.get("name") or pk[:8]).strip()
                ctype = int(c.get("type") or 1)
                crole = role_map.get(ctype, "companion")
                c_payload = {
                    "status": "rf",
                    "origin": cname,
                    "origin_id": pk,
                    "name": cname,
                    "role": crole,
                    "lat": clat,
                    "lon": clon,
                    "location": {"lat": clat, "lon": clon},
                    "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                }
                _mqtt_pub_async(f"{mb['topic_prefix']}/{pk}/status", c_payload)
    except Exception:
        pass

def _publish_mqtt_bridge_status():
    mb = _get_mqtt_bridge_cfg()
    oid, oname, lat, lon = _resolve_gateway_meta()
    if not oid or oid == "madhat-gateway":
        return False
    payload = {
        "status": "online" if (app_state.get("is_connected") or app_state.get("connected")) else "offline",
        "origin": oname,
        "origin_id": oid,
        "name": oname,
        "role": "companion",
        "client_version": "meshcore-madhat/1.0",
        "lat": lat,
        "lon": lon,
        "location": {"lat": lat, "lon": lon},
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
    }
    _sync_contacts_to_livemap()
    return _mqtt_pub_async(f"{mb['topic_prefix']}/{oid}/status", payload)

def _forward_packet_to_livemap(payload):
    try:
        if not isinstance(payload, dict) or not _get_mqtt_bridge_cfg()["enabled"]:
            return
        raw_hex = payload.get("raw_hex") or payload.get("raw") or payload.get("packet")
        if not isinstance(raw_hex, str) or len(raw_hex.strip()) < 6:
            return
        oid, oname, _, _ = _resolve_gateway_meta()
        clean_raw = (raw_hex.replace(" ", "").strip().upper()[4:] if ("raw_hex" in payload and len(raw_hex.replace(" ", "").strip()) > 8) else raw_hex.replace(" ", "").strip().upper())
        pkt = {
            "type": "PACKET",
            "direction": "rx",
            "raw": clean_raw,
            "SNR": payload.get("snr") or payload.get("SNR") or 0,
            "RSSI": payload.get("rssi") or payload.get("RSSI") or 0,
            "origin": oname,
            "origin_id": oid,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        }
        _mqtt_pub_async(f"{_get_mqtt_bridge_cfg()['topic_prefix']}/{oid}/packets", pkt)
    except Exception:
        pass

def _parse_raw_rf_advert(payload):
    if not isinstance(payload, dict):
        return None
    _forward_packet_to_livemap(payload)
    raw_hex = payload.get("raw_hex")
    if isinstance(raw_hex, str) and len(raw_hex) > 4:
        try:
            raw = bytes.fromhex(raw_hex.replace(" ", ""))[2:]
        except ValueError:
            return None
    else:
        raw = payload.get("raw") or payload.get("data") or payload.get("packet") or payload.get("payload")
        if isinstance(raw, str):
            try:
                raw = bytes.fromhex(raw.replace(" ", ""))
            except ValueError:
                return None
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < 103:
        return None
    b0, b1 = tuple(raw[:2])
    ptype = (b0 >> 2) & 0x0F
    if ptype != 4:
        return None
    hlen = (b1 >> 6) + 1
    hops = b1 & 0x3F
    idx = 2 + hops * hlen
    if len(raw) < idx + 101:
        return None
    pk = raw[idx:idx + 32].hex()
    idx += 100
    flags = next(iter(raw[idx:idx + 1]))
    idx += 1
    adv_type = flags & 0x0F
    if flags & 0x10:
        idx += 8
    if flags & 0x20:
        idx += 2
    if flags & 0x40:
        idx += 2
    adv_name = ""
    if (flags & 0x80) and idx < len(raw):
        adv_name = bytes(raw[idx:]).partition(b"\x00")[0].decode("utf-8", errors="ignore").strip()
    return {"public_key": pk, "adv_name": adv_name, "type": adv_type, "out_path_len": hops}

_UNFOLLOWED_CHANNELS = {}

def _record_unfollowed_rf_packet(payload: dict, observer: str = "Local RF"):
    if not isinstance(payload, dict):
        return
    raw_hex = payload.get("raw_hex")
    if isinstance(raw_hex, str) and len(raw_hex) > 4:
        try:
            raw = bytes.fromhex(raw_hex.replace(" ", ""))[2:]
        except ValueError:
            return
    else:
        raw = payload.get("raw") or payload.get("data") or payload.get("packet") or payload.get("payload")
        if isinstance(raw, str):
            try:
                raw = bytes.fromhex(raw.replace(" ", ""))
            except ValueError:
                return
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < 4:
        return
    b0, b1 = tuple(raw[:2])
    ptype = (b0 >> 2) & 0x0F
    if ptype != 5:
        return
    hlen = (b1 >> 6) + 1
    hops = b1 & 0x3F
    idx = 2 + hops * hlen
    if len(raw) <= idx:
        return
    ch_hash = f"{raw[idx]:02X}"
    followed_hashes = set()
    for cid, ch in (app_state.get("channels") or {}).items():
        nm = display_name(str(cid), ch).strip().lower().lstrip("#")
        if nm:
            followed_hashes.add(hashlib.sha256(f"#{nm}".encode("utf-8")).hexdigest()[:2].upper())
    if ch_hash in followed_hashes:
        return
    now_ts = time.time()
    rec = _UNFOLLOWED_CHANNELS.get(ch_hash)
    if rec is None:
        if len(_UNFOLLOWED_CHANNELS) >= 100:
            oldest = min(_UNFOLLOWED_CHANNELS, key=lambda k: _UNFOLLOWED_CHANNELS[k].get("last_ts", 0))
            _UNFOLLOWED_CHANNELS.pop(oldest, None)
        rec = {"hash": ch_hash, "count": 0, "last_seen": "", "last_ts": 0.0, "observer": observer}
        _UNFOLLOWED_CHANNELS[ch_hash] = rec
    rec["count"] += 1
    rec["last_ts"] = now_ts
    rec["last_seen"] = datetime.now().strftime("%I:%M:%S %p")
    rec["observer"] = observer

async def handle_advertisement(event):
    payload = event.payload if isinstance(event.payload, dict) else {}
    _record_unfollowed_rf_packet(payload, "Local RF")

    parsed = _parse_raw_rf_advert(payload)
    if parsed:
        payload = {**payload, **{k: v for k, v in parsed.items() if v not in ("", None)}}
    elif getattr(event, "type", None) == getattr(EventType, "RX_LOG_DATA", None):
        return
    public_key = payload.get("public_key") or payload.get("pubkey")
    if not public_key and payload.get("pubkey_prefix"):
        pref = str(payload["pubkey_prefix"]).lower()
        for cid, entry in app_state["contacts"].items():
            c = entry.get("contact", entry) if isinstance(entry, dict) else {}
            pk_cand = str(c.get("public_key", cid)).lower()
            if pk_cand.startswith(pref):
                public_key = pk_cand
                break
        if not public_key:
            for pk_cand in discovered_nodes_by_key:
                if pk_cand.startswith(pref):
                    public_key = pk_cand
                    break
    if not public_key:
        return
    public_key = str(public_key).lower()
    received_at = int(time.time())
    advert_seen_at[public_key] = received_at
    contact = {}
    node_id = public_key
    for candidate_id, entry in app_state["contacts"].items():
        candidate = entry.get("contact", entry) if isinstance(entry, dict) else {}
        if isinstance(candidate, dict) and str(candidate.get("public_key", candidate_id)).lower() == public_key:
            node_id = str(candidate_id)
            contact = candidate
            break
    if not contact and meshcore_instance:
        mc_contacts = getattr(meshcore_instance, "contacts", None) or {}
        for k, v in mc_contacts.items():
            if isinstance(v, dict) and str(v.get("public_key", k)).lower() == public_key:
                contact = v
                break
    if not contact and not (payload.get("name") or payload.get("adv_name")) and meshcore_instance and app_state["is_connected"]:
        await refresh_contacts()
        for candidate_id, entry in app_state["contacts"].items():
            candidate = entry.get("contact", entry) if isinstance(entry, dict) else {}
            if isinstance(candidate, dict) and str(candidate.get("public_key", candidate_id)).lower() == public_key:
                node_id = str(candidate_id)
                contact = candidate
                break
    prev = discovered_nodes_by_key.get(public_key, {})
    name = next(
        (
            str(value)
            for value in (
                payload.get("name"),
                payload.get("adv_name"),
                contact.get("name"),
                contact.get("adv_name"),
                prev.get("name"),
            )
            if value
        ),
        f"Node {public_key[:8]}",
    )
    _adv_snr = payload.get("snr", payload.get("SNR"))
    _adv_rssi = payload.get("rssi", payload.get("RSSI"))
    if _adv_snr is None or _adv_rssi is None:
        for _rl in reversed(_RECENT_RX_LOGS):
            if time.time() - _rl.get("_ts", 0) <= 3.0:
                if _adv_snr is None and _rl.get("snr") is not None: _adv_snr = _rl.get("snr")
                if _adv_rssi is None and _rl.get("rssi") is not None: _adv_rssi = _rl.get("rssi")
                break
    rec = {
        "id": node_id, "public_key": public_key, "name": name,
        "type": payload.get("type") or payload.get("adv_type") or contact.get("type") or prev.get("type"),
        "last_heard": received_at,
        "hops": contact.get("out_path_len", payload.get("out_path_len", prev.get("hops"))),
        "snr": _adv_snr if _adv_snr is not None else prev.get("snr"),
        "rssi": _adv_rssi if _adv_rssi is not None else prev.get("rssi"),
    }
    discovered_nodes_by_key[public_key] = rec
    save_discovered_nodes()
    adv_new_name = str(payload.get("name") or payload.get("adv_name") or "").strip()
    if adv_new_name:
        updated_cache = False
        for cid, centry in list((app_state.get("contacts") or {}).items()):
            cobj = centry.get("contact", centry) if isinstance(centry, dict) else None
            if isinstance(cobj, dict) and str(cobj.get("public_key", cid)).lower() == public_key:
                if cobj.get("adv_name") != adv_new_name or cobj.get("name") != adv_new_name:
                    cobj["adv_name"] = adv_new_name
                    cobj["name"] = adv_new_name
                    updated_cache = True
        if meshcore_instance and isinstance(getattr(meshcore_instance, "contacts", None), dict):
            for cid, cobj in meshcore_instance.contacts.items():
                if isinstance(cobj, dict) and str(cobj.get("public_key", cid)).lower() == public_key:
                    cobj["adv_name"] = adv_new_name
                    cobj["name"] = adv_new_name
        if updated_cache and "save_peers_cache" in globals():
            try:
                save_peers_cache()
            except Exception:
                pass
    adv_new_name = str(payload.get("name") or payload.get("adv_name") or "").strip()
    if adv_new_name:
        updated_cache = False
        for cid, centry in list((app_state.get("contacts") or {}).items()):
            cobj = centry.get("contact", centry) if isinstance(centry, dict) else None
            if isinstance(cobj, dict) and str(cobj.get("public_key", cid)).lower() == public_key:
                if cobj.get("adv_name") != adv_new_name or cobj.get("name") != adv_new_name:
                    cobj["adv_name"] = adv_new_name
                    cobj["name"] = adv_new_name
                    updated_cache = True
        if meshcore_instance and isinstance(getattr(meshcore_instance, "contacts", None), dict):
            for cid, cobj in meshcore_instance.contacts.items():
                if isinstance(cobj, dict) and str(cobj.get("public_key", cid)).lower() == public_key:
                    cobj["adv_name"] = adv_new_name
                    cobj["name"] = adv_new_name
        if updated_cache and "save_peers_cache" in globals():
            try:
                save_peers_cache()
            except Exception:
                pass
    for _idx in range(len(incoming_advert_events) - 1, -1, -1):
        if str(incoming_advert_events[_idx].get("public_key", "")).lower() == public_key:
            del incoming_advert_events[_idx]
    incoming_advert_events.append(rec)
    if str(led_banner_cfg.get("mode") or "off").lower() in ("adverts", "both"):
        queue_led_banner(f"{rec.get('name') or public_key[:8]} ({rec.get('hops', '?')} hops)", kind="advert")
    if public_key in (app_config.get("room_passwords") or {}):
        asyncio.create_task(auto_relogin_saved_rooms(public_key))


async def handle_new_contact(event):
    contact = event.payload if isinstance(event.payload, dict) else {}
    await handle_advertisement(event)
    if not meshcore_instance or not app_state["is_connected"]:
        return
    if not app_config["bot"]["greet_new_users"]:
        return

    public_key = contact.get("public_key")
    if not public_key:
        return
    advert_timestamp = contact.get("last_advert")
    if announced_contact_adverts.get(str(public_key)) == advert_timestamp:
        return

    channel = app_config["bot"].get("greet_channel", "")
    if not channel:
        return

    hops = contact.get("out_path_len")
    if isinstance(hops, int) and hops >= 0:
        hop_text = f"{hops} hop{'s' if hops != 1 else ''}"
        greeting = f"Welcome {display_name(public_key, contact)}; detected {hop_text} away."
    else:
        greeting = f"Welcome {display_name(public_key, contact)}; detected via flood route."

    prefix = f"{bot_settings['name']}: "
    greeting_parts = split_reply_into_messages(greeting, prefix=prefix)
    announced_contact_adverts[str(public_key)] = advert_timestamp
    async with paced_hardware_lock():
        for part_number, part in enumerate(greeting_parts, start=1):
            if part_number > 1:
                await asyncio.sleep(HARDWARE_SEND_INTERVAL)
            try:
                result, pending_delivery, hops = await send_to_target_with_pending_confirmation(
                    channel, "channel", part
                )
                if result.type == EventType.ERROR:
                    log_to_dash(f"Channel {channel} peer greeting rejected: {result.payload}")
                    return
                sent_message = add_chat_message("channel", channel, "outgoing", part)
                update_chat_message_status(sent_message, "sent")
                schedule_delivery_status_update(sent_message, pending_delivery, hops)
            except Exception as error:
                log_to_dash(f"Channel {channel} peer greeting failed: {error}")
                return
    log_to_dash(f"Announced new peer {display_name(public_key, contact)} in channel {channel}.")


async def disconnect_hardware():
    async with connection_lock:
        await _disconnect_hardware_locked()


async def _disconnect_hardware_locked():
    global meshcore_instance
    if meshcore_instance is None:
        app_state["is_connected"] = False
        return
    try:
        method = getattr(meshcore_instance, "disconnect", None)
        if method and callable(method):
            try:
                result = method()
                if inspect.isawaitable(result):
                    await result
            except AttributeError:
                # Device may have already disconnected; ignore NoneType errors
                pass
    except Exception as error:
        log_to_dash(f"Disconnect error: {error}")
    finally:
        meshcore_instance = None
        app_state["is_connected"] = False
        app_state["contacts"] = {}
        app_state["channels"] = {}
        app_state["gateway_telemetry"] = {}


def remember_known_device_name(address, name, overwrite=True):
    if not isinstance(name, str) or not name.strip():
        return
    address = next(
        (known for known in app_state["known_devices"] if known.casefold() == address.casefold()),
        None,
    )
    if not address:
        return
    names = app_config["known_device_names"]
    name = name.strip()[:120]
    if names.get(address) == name or (not overwrite and names.get(address)):
        return
    names[address] = name
    try:
        write_app_config(app_config)
    except OSError as error:
        log_to_dash(f"Warning: Could not save known device name: {error}")


async def bluetooth_scan_handler(request):
    try:
        # Share connection_lock so a scan can't collide with an in-flight
        # connect/disconnect and trip BlueZ's "Operation already in progress".
        async with connection_lock:
            devices = await BleakScanner.discover(timeout=5.0, return_adv=True)
    except Exception as error:
        log_to_dash(f"Bluetooth scan failed: {error}")
        return web.json_response({"error": str(error)}, status=503)

    for device, adv in devices.values():
        remember_known_device_name(device.address, adv.local_name or device.name, overwrite=False)

    # Find devices starting with "MeshCore" in their name
    meshcore_devices = [
        (device, adv.local_name or device.name)
        for device, adv in devices.values()
        if (adv.local_name or device.name or "").startswith("MeshCore")
    ]
    
    # If no MeshCore devices found, return all devices for debugging
    if not meshcore_devices and devices:
        log_to_dash(f"No MeshCore devices found. Found {len(devices)} other device(s).")
        return web.json_response({
            "devices": [
                {
                    "name": adv.local_name or device.name or f"Unknown ({device.address})",
                    "address": device.address,
                }
                for device, adv in sorted(
                    devices.values(),
                    key=lambda item: (item[1].local_name or item[0].name or item[0].address).casefold(),
                )
            ]
        })

    return web.json_response({
        "devices": [
            {
                "name": name,
                "address": device.address,
            }
            for device, name in sorted(
                meshcore_devices,
                key=lambda item: item[1].casefold(),
            )
        ]
    })


async def logs_handler(request):
    return web.json_response({"logs": read_log_file()})


async def clear_logs_handler(request):
    for path in (LOG_FILE_PATH, LOG_FILE_PATH.with_name("app.log.1")):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            return web.json_response({"error": str(error)}, status=500)
    app_state["logs"] = []
    return web.json_response({"ok": True})


def run_systemctl_user(*args):
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


SYSTEM_UNIT_PATH = Path("/etc/systemd/system") / AUTOSTART_UNIT_NAME


def run_privileged(*args, input_text=None):
    """Runs a command as root, using passwordless sudo when not already root."""
    command = list(args) if os.geteuid() == 0 else ["sudo", "-n", *args]
    return subprocess.run(
        command, input=input_text, capture_output=True, text=True, timeout=30, check=False,
    )


def tightvnc_status():
    try:
        with socket.create_connection(("127.0.0.1", 5901), timeout=0.5):
            vnc_running = True
    except OSError:
        vnc_running = False
    return {
        "vnc_running": vnc_running,
        "novnc_running": _websockify_pid() is not None,
        "addresses": local_ip_addresses(),
    }


def _websockify_pid():
    try:
        pid = int(TIGHTVNC_PID_PATH.read_text(encoding="ascii").strip())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        pid = None
    if pid is not None:
        try:
            command_line = Path(f"/proc/{pid}/cmdline").read_bytes()
            process_state = Path(f"/proc/{pid}/stat").read_text(encoding="ascii").split(") ", 1)[1][0]
        except OSError:
            command_line = b""
            process_state = ""
        if (
            process_state != "Z"
            and b"websockify" in command_line
            and b"6080" in command_line
            and b"5901" in command_line
        ):
            return pid
    try:
        TIGHTVNC_PID_PATH.unlink()
    except FileNotFoundError:
        pass
    return None


def _run_tightvnc_command(command, operation):
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=60, check=False,
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or f"{operation} failed"
        raise RuntimeError(detail)
    return result


def _ensure_novnc_certificate():
    if not TIGHTVNC_CERT_PATH.is_file():
        result = subprocess.run(
            [
                "openssl", "req", "-x509", "-nodes", "-days", "365",
                "-newkey", "rsa:2048", "-keyout", str(TIGHTVNC_CERT_PATH),
                "-out", str(TIGHTVNC_CERT_PATH), "-subj", f"/CN={socket.gethostname()}",
            ],
            capture_output=True, text=True, timeout=60, check=False,
        )
        if result.returncode:
            detail = result.stderr.strip() or "Could not create the noVNC TLS certificate"
            raise RuntimeError(detail)
    TIGHTVNC_CERT_PATH.chmod(0o600)


def _tightvnc_start():
    if shutil.which("tightvncserver") is None:
        raise RuntimeError("TightVNC is not installed. Run setup.sh to install it.")
    if shutil.which("websockify") is None or not NOVNC_WEB_PATH.is_dir():
        raise RuntimeError("noVNC/websockify is not installed. Run setup.sh to install it.")
    if not (Path.home() / ".vnc" / "passwd").is_file():
        raise RuntimeError("Set a VNC password first by running: vncpasswd")
    _ensure_novnc_certificate()

    if not tightvnc_status()["vnc_running"]:
        _run_tightvnc_command(
            ["tightvncserver", ":1", "-localhost"],
            "Starting TightVNC",
        )
        for _ in range(20):
            if tightvnc_status()["vnc_running"]:
                break
            time.sleep(0.25)
        else:
            raise RuntimeError("TightVNC did not start listening on localhost:5901")

    if _websockify_pid() is None:
        TIGHTVNC_PID_PATH.parent.mkdir(parents=True, exist_ok=True)
        with TIGHTVNC_LOG_PATH.open("ab") as log_file:
            process = subprocess.Popen(
                [
                    "websockify", f"--web={NOVNC_WEB_PATH}/",
                    f"--cert={TIGHTVNC_CERT_PATH}", "6080", "localhost:5901",
                ],
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        TIGHTVNC_PID_PATH.write_text(f"{process.pid}\n", encoding="ascii")
        for _ in range(20):
            if _websockify_pid() is not None:
                try:
                    with socket.create_connection(("127.0.0.1", 6080), timeout=0.2):
                        break
                except OSError:
                    pass
            if process.poll() is not None:
                try:
                    TIGHTVNC_PID_PATH.unlink()
                except FileNotFoundError:
                    pass
                log_tail = TIGHTVNC_LOG_PATH.read_text(encoding="utf-8", errors="replace")[-500:].strip()
                raise RuntimeError(log_tail or "noVNC/websockify exited during startup")
            time.sleep(0.25)
        else:
            pid = _websockify_pid()
            if pid is not None:
                os.kill(pid, signal.SIGTERM)
            try:
                TIGHTVNC_PID_PATH.unlink()
            except FileNotFoundError:
                pass
            raise RuntimeError("noVNC/websockify did not start on port 6080")
    return tightvnc_status()


def _tightvnc_stop():
    failures = []
    pid = _websockify_pid()
    if pid is not None:
        try:
            os.kill(pid, signal.SIGTERM)
            for _ in range(20):
                if _websockify_pid() is None:
                    break
                time.sleep(0.25)
            else:
                raise RuntimeError("noVNC/websockify did not stop after SIGTERM")
        except (OSError, RuntimeError) as error:
            failures.append(str(error))
    if tightvnc_status()["vnc_running"]:
        try:
            _run_tightvnc_command(
                ["tightvncserver", "-kill", ":1"],
                "Stopping TightVNC",
            )
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            failures.append(str(error))
    if failures:
        raise RuntimeError("; ".join(failures))
    return tightvnc_status()


_tightvnc_lock = threading.Lock()


def set_tightvnc(action):
    if action not in {"status", "on", "off", "restart"}:
        raise ValueError("action must be status, on, off, or restart")
    with _tightvnc_lock:
        if action == "status":
            return tightvnc_status()
        if action == "off":
            return _tightvnc_stop()
        if action == "restart":
            _tightvnc_stop()
        return _tightvnc_start()


def can_use_system_service():
    if not Path("/run/systemd/system").is_dir():
        return False
    try:
        return os.geteuid() == 0 or run_privileged("true").returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def autostart_enabled():
    try:
        for command in (["systemctl"], ["systemctl", "--user"]):
            result = subprocess.run(
                [*command, "is-enabled", AUTOSTART_UNIT_NAME],
                capture_output=True, text=True, timeout=20, check=False,
            )
            if result.stdout.strip() == "enabled":
                return True
        return False
    except (OSError, subprocess.SubprocessError):
        return False


def set_autostart(enabled):
    """Enable/disable launching the dashboard at boot (system service, else user service)."""
    if shutil.which("systemctl") is None:
        raise RuntimeError("systemd is not available on this system")
    app_path = Path(__file__).resolve()
    venv_python = app_path.parent / ".venv" / "bin" / "python"
    python_path = venv_python if venv_python.exists() else Path(sys.executable)
    user = getpass.getuser()

    if can_use_system_service():
        unit = None
        if enabled:
            unit = (
                "[Unit]\n"
                "Description=MeshCore AI Bot Dashboard\n"
                "After=network-online.target ollama.service\n"
                "Wants=network-online.target\n\n"
                "[Service]\n"
                f"User={user}\n"
                "SupplementaryGroups=dialout\n"
                f"WorkingDirectory={app_path.parent}\n"
                "Environment=MESHC_OPS_RESTARTING=1\n"
                f"ExecStart={python_path} {app_path}\n"
                "Restart=always\n"
                "RestartSec=5\n\n"
                "[Install]\n"
                "WantedBy=multi-user.target\n"
            )
            steps = [
                ("tee", str(SYSTEM_UNIT_PATH)),
                ("systemctl", "daemon-reload"),
                ("systemctl", "enable", AUTOSTART_UNIT_NAME),
            ]
        else:
            steps = [("systemctl", "disable", AUTOSTART_UNIT_NAME)]
        for step in steps:
            result = run_privileged(*step, input_text=unit if step[0] == "tee" else None)
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or f"{step[0]} failed")
        if not enabled:
            run_systemctl_user("disable", AUTOSTART_UNIT_NAME)
        return

    if enabled:
        AUTOSTART_UNIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        AUTOSTART_UNIT_PATH.write_text(
            "[Unit]\n"
            "Description=MeshCore AI Bot Dashboard\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            f"WorkingDirectory={app_path.parent}\n"
            f"ExecStart={python_path} {app_path}\n"
            "Restart=always\n"
            "RestartSec=5\n\n"
            "[Install]\n"
            "WantedBy=default.target\n",
            encoding="utf-8",
        )
        steps = [("daemon-reload",), ("enable", AUTOSTART_UNIT_NAME)]
    else:
        steps = [("disable", AUTOSTART_UNIT_NAME)]
    for step in steps:
        result = run_systemctl_user(*step)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or f"systemctl {step[0]} failed")
    if enabled:
        # Linger lets the user service start at boot without a login session.
        subprocess.run(
            ["loginctl", "enable-linger", getpass.getuser()],
            capture_output=True,
            check=False,
        )


async def autostart_handler(request):
    return web.json_response({"enabled": await asyncio.to_thread(autostart_enabled)})


async def update_autostart_handler(request):
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    enabled = payload.get("enabled") if isinstance(payload, dict) else None
    if not isinstance(enabled, bool):
        return web.json_response({"error": "enabled must be true or false"}, status=400)
    try:
        await asyncio.to_thread(set_autostart, enabled)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        log_to_dash(f"Autostart change failed: {error}")
        return web.json_response({"error": str(error)}, status=500)
    log_to_dash(f"Start at boot {'enabled' if enabled else 'disabled'}")
    return web.json_response({"enabled": enabled})


async def tightvnc_handler(request):
    if HEADLESS_MODE:
        return web.json_response({"error": "Remote desktop is not available on headless systems"}, status=403)
    status = await asyncio.to_thread(tightvnc_status)
    return web.json_response(status)


async def update_tightvnc_handler(request):
    if HEADLESS_MODE:
        return web.json_response({"error": "Remote desktop is not available on headless systems"}, status=403)
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    action = payload.get("action") if isinstance(payload, dict) else None
    if action not in {"on", "off", "restart"}:
        return web.json_response(
            {"error": "action must be on, off, or restart"},
            status=400,
        )
    try:
        status = await asyncio.to_thread(set_tightvnc, action)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        log_to_dash(f"TightVNC {action} failed: {error}")
        return web.json_response({"error": str(error)}, status=500)
    log_to_dash(f"TightVNC {action} completed")
    return web.json_response(status)


async def serial_scan_handler(request):
    try:
        ports = list_ports.comports()
    except Exception as error:
        log_to_dash(f"Serial port scan failed: {error}")
        return web.json_response({"error": str(error)}, status=503)

    return web.json_response({
        "ports": [
            {
                "device": port.device,
                "description": port.description,
            }
            for port in sorted(ports, key=lambda port: port.device.casefold())
        ]
    })


HARDWARE_CONNECT_ATTEMPTS = 3
HARDWARE_CONNECT_RETRY_DELAY_SECONDS = 3
BLE_AGENT_PATH = "/org/madhat/ble_agent"


@asynccontextmanager
async def ble_pairing_agent(pin):
    # Bleak's pair() takes no PIN; BlueZ asks a registered agent for it, and a
    # headless system has none, which surfaces as AuthenticationFailed.
    if not pin:
        yield
        return
    bus = None
    manager = None
    try:
        from dbus_fast import BusType, DBusError
        from dbus_fast.aio import MessageBus
        from dbus_fast.service import ServiceInterface, method

        class PinAgent(ServiceInterface):
            def __init__(self):
                super().__init__("org.bluez.Agent1")

            @method()
            def Release(self):
                pass

            @method()
            def RequestPinCode(self, device: "o") -> "s":
                log_to_dash("Bluetooth pairing: device requested a PIN code; sending it.")
                return pin

            @method()
            def RequestPasskey(self, device: "o") -> "u":
                log_to_dash("Bluetooth pairing: device requested a passkey; sending it.")
                if not pin.isdigit():
                    raise DBusError("org.bluez.Error.Rejected", "PIN must be numeric")
                return int(pin)

            @method()
            def DisplayPasskey(self, device: "o", passkey: "u", entered: "q"):
                pass

            @method()
            def DisplayPinCode(self, device: "o", pincode: "s"):
                pass

            @method()
            def RequestConfirmation(self, device: "o", passkey: "u"):
                log_to_dash(f"Bluetooth pairing: confirming passkey {passkey}.")

            @method()
            def RequestAuthorization(self, device: "o"):
                pass

            @method()
            def AuthorizeService(self, device: "o", uuid: "s"):
                pass

            @method()
            def Cancel(self):
                pass

        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        bus.export(BLE_AGENT_PATH, PinAgent())
        introspection = await bus.introspect("org.bluez", "/org/bluez")
        manager = bus.get_proxy_object("org.bluez", "/org/bluez", introspection).get_interface(
            "org.bluez.AgentManager1"
        )
        await manager.call_register_agent(BLE_AGENT_PATH, "KeyboardOnly")
        await manager.call_request_default_agent(BLE_AGENT_PATH)
        log_to_dash("Bluetooth pairing agent registered.")
    except Exception as e:
        log_to_dash(f"Could not register Bluetooth pairing agent: {type(e).__name__}: {e}")
    try:
        yield
    finally:
        if bus is not None:
            try:
                if manager is not None:
                    await manager.call_unregister_agent(BLE_AGENT_PATH)
            except Exception:
                pass
            bus.disconnect()


async def auto_relogin_saved_rooms(only_pk: str = ""):
    if not meshcore_instance or not app_state.get("is_connected"):
        return
    r_pws = app_config.get("room_passwords") or {}
    if not isinstance(r_pws, dict) or not r_pws:
        return
    commands = getattr(meshcore_instance, "commands", None)
    if not commands or not hasattr(commands, "send_login_sync"):
        return
    for pk, pw in list(r_pws.items()):
        pk_norm = str(pk or "").strip().lower()
        if not pk_norm or (only_pk and pk_norm != only_pk.lower()):
            continue
        entry, contact = find_contact_entry(pk_norm)
        if contact is None or int(contact.get("type") or 0) != 3:
            continue
        rname = display_name(pk_norm, entry)
        try:
            async with paced_hardware_lock():
                if hasattr(commands, "add_contact"):
                    try:
                        await asyncio.wait_for(commands.add_contact(contact), timeout=3.0)
                    except Exception:
                        pass
                if hasattr(commands, "reset_path") and contact.get("public_key") and int(contact.get("out_path_len") or -1) > 0:
                    try:
                        await asyncio.wait_for(commands.reset_path(contact["public_key"]), timeout=3.0)
                        contact["out_path"] = ""
                        contact["out_path_len"] = -1
                        await asyncio.sleep(0.4)
                    except Exception:
                        pass
                sig = inspect.signature(commands.send_login_sync)
                if "dst_type" in sig.parameters:
                    ev = await asyncio.wait_for(commands.send_login_sync(contact, str(pw), min_timeout=8, dst_type=3), timeout=20)
                else:
                    ev = await asyncio.wait_for(commands.send_login_sync(contact, str(pw), min_timeout=8), timeout=20)
            if ev is not None and getattr(ev, "type", None) != EventType.ERROR and getattr(ev, "type", None) != getattr(EventType, "LOGIN_FAILED", None):
                app_state.setdefault("synced_rooms", set()).add(pk_norm)
                try:
                    async with paced_hardware_lock():
                        if hasattr(commands, "set_time"):
                            await asyncio.wait_for(commands.set_time(int(time.time())), timeout=3.0)
                        if hasattr(commands, "send_cmd"):
                            await asyncio.wait_for(commands.send_cmd(contact, f"time {int(time.time())}"), timeout=4.0)
                except Exception:
                    pass
                log_to_dash(f"Auto-synced Room Server session & clock for {rname} ({getattr(ev, 'type', 'OK')}).")
            else:
                log_to_dash(f"Room Server auto-login rejected/failed for {rname}: {getattr(ev, 'payload', ev)}")
        except Exception as err:
            log_to_dash(f"Room Server auto-login error for {rname}: {err}")


async def connect_hardware():
    global meshcore_instance
    async with connection_lock:
        await _disconnect_hardware_locked()
        try:
            # A device that just rebooted may accept the transport connection but
            # not yet answer the firmware app-start handshake in time, so retry a
            # few times before giving up.
            for attempt in range(1, HARDWARE_CONNECT_ATTEMPTS + 1):
                if app_state["connection_type"] == "bluetooth":
                    log_to_dash(f"Connecting via Bluetooth to {app_state['ble_mac']}...")
                    ble_pin = app_state.get("ble_pin", "").strip() or None
                    if ble_pin:
                        log_to_dash(f"Using PIN for pairing...")
                    try:
                        already_paired = False
                        try:
                            info_out = subprocess.run(["bluetoothctl", "info", app_state["ble_mac"]], capture_output=True, text=True, timeout=2).stdout
                            already_paired = ("Paired: yes" in info_out)
                            if "Connected: yes" in info_out:
                                subprocess.run(["bluetoothctl", "disconnect", app_state["ble_mac"]], capture_output=True, timeout=3)
                                await asyncio.sleep(1.0)
                            from bleak import BleakScanner
                            await BleakScanner.find_device_by_address(app_state["ble_mac"], timeout=5.0)
                        except Exception:
                            pass
                        effective_pin = None if already_paired else ble_pin
                        async with ble_pairing_agent(effective_pin):
                            meshcore_instance = await MeshCore.create_ble(app_state["ble_mac"], pin=effective_pin)
                    except Exception as e:
                        log_to_dash(f"BLE connection error: {type(e).__name__}: {e}")
                        underlying = e.__cause__ or (None if e.__suppress_context__ else e.__context__)
                        if underlying is not None:
                            log_to_dash(f"Underlying BLE error: {type(underlying).__name__}: {underlying}")
                        meshcore_instance = None
                else:
                    log_to_dash(f"Connecting via serial to {app_state['serial_port']}...")
                    meshcore_instance = await MeshCore.create_serial(app_state["serial_port"])

                if meshcore_instance is not None:
                    break

                if attempt < HARDWARE_CONNECT_ATTEMPTS:
                    log_to_dash(
                        f"Connection attempt {attempt}/{HARDWARE_CONNECT_ATTEMPTS} failed; "
                        f"retrying in {HARDWARE_CONNECT_RETRY_DELAY_SECONDS}s..."
                    )
                    await asyncio.sleep(HARDWARE_CONNECT_RETRY_DELAY_SECONDS)

            if meshcore_instance is None:
                raise RuntimeError(
                    "MeshCore did not return a connection instance; check device address/port, "
                    "or wait for the device to finish booting and try connecting again."
                )

            # The library's auto-fetch loop calls commands.get_msg() on its own
            # background task, bypassing hardware_lock entirely; wrap it so
            # those calls queue behind (and pace with) our other commands
            # instead of racing them and confusing the firmware.
            unlocked_get_msg = meshcore_instance.commands.get_msg

            async def locked_get_msg(*args, _unlocked=unlocked_get_msg, **kwargs):
                async with paced_hardware_lock():
                    return await _unlocked(*args, **kwargs)

            meshcore_instance.commands.get_msg = locked_get_msg

            meshcore_instance.set_decrypt_channel_logs(True)
            async def handle_cli_reply(event):
                packet = event.payload or {}
                sender = str(packet.get("pubkey_prefix") or packet.get("sender") or "").lower()
                text = str(packet.get("text") or "").strip()
                if not sender or not text:
                    return
                for prefix, queue in list(cli_reply_waiters.items()):
                    if sender.startswith(prefix) or prefix.startswith(sender):
                        queue.put_nowait(text)

            meshcore_instance.subscribe(EventType.CONTACT_MSG_RECV, handle_incoming_message)
            if hasattr(EventType, "CLI_REPLY"):
                meshcore_instance.subscribe(EventType.CLI_REPLY, handle_cli_reply)
            meshcore_instance.subscribe(
                EventType.CHANNEL_MSG_RECV,
                handle_incoming_channel_message,
            )
            await meshcore_instance.start_auto_message_fetching()
            meshcore_instance.subscribe(EventType.NEW_CONTACT, handle_new_contact)
            meshcore_instance.subscribe(EventType.ADVERTISEMENT, handle_advertisement)
            for _ev_name in ("PATH_UPDATE", "ADVERT_PATH", "DISCOVER_RESPONSE", "RX_LOG_DATA", "RAW_DATA"):
                if hasattr(EventType, _ev_name):
                    meshcore_instance.subscribe(getattr(EventType, _ev_name), handle_advertisement)
            app_state["is_connected"] = True
            app_state["limits"] = {"max_contacts": None, "max_channels": MAX_CHANNELS}
            if app_state["connection_type"] == "bluetooth":
                ble_mac = (app_state.get("ble_mac") or "").strip()
                if ble_mac and ble_mac not in app_state.get("known_devices", []):
                    app_state["known_devices"].append(ble_mac)
                    app_config["known_devices"] = app_state["known_devices"]
                    try:
                        write_app_config(app_config)
                    except OSError as error:
                        log_to_dash(f"Warning: Could not save known device to config: {error}")
                self_info = getattr(meshcore_instance, "self_info", None)
                if isinstance(self_info, dict):
                    remember_known_device_name(ble_mac, self_info.get("name"))
            await refresh_device_limits()
            await refresh_channels()
            await refresh_contacts()
            
            log_to_dash("Hardware interface successfully linked and active.")
            asyncio.create_task(auto_relogin_saved_rooms())
            if not app_state.get("_room_sync_loop_started"):
                app_state["_room_sync_loop_started"] = True
                async def _room_sync_keepalive():
                    while True:
                        await asyncio.sleep(300)
                        try:
                            r_pws = app_config.get("room_passwords") or {}
                            synced = app_state.get("synced_rooms") or set()
                            for _pk in list(r_pws.keys()):
                                if str(_pk).strip().lower() not in synced:
                                    await auto_relogin_saved_rooms(str(_pk).strip().lower())
                        except Exception:
                            pass
                asyncio.create_task(_room_sync_keepalive())
        except Exception as error:
            meshcore_instance = None
            app_state["is_connected"] = False
            log_to_dash(f"Hardware connection error: {error}")


async def telemetry_loop():
    while True:
        try:
            if app_state["is_connected"] and meshcore_instance and not connection_lock.locked():
                # Each refresh_* call locks its own hardware commands, so
                # message sends can interleave instead of waiting out an
                # entire multi-second scan.
                await refresh_contacts()
                await refresh_gateway_telemetry()
                await refresh_channels(saved_only=True)
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log_to_dash(f"Telemetry error: {error}")
            await asyncio.sleep(30)


PAGE = r'''<!DOCTYPE html>
<html><head><title>MadHat Dashboard</title>
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0d1117">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<script>
(function(){
const root=document.documentElement,ua=navigator.userAgent||'',uaData=navigator.userAgentData||null,platform=(uaData&&uaData.platform)||navigator.platform||'';
const touchMac=/Mac/.test(platform)&&navigator.maxTouchPoints>1;
let os='other';
if(/Android/i.test(ua))os='android';else if(/iPhone|iPad|iPod/i.test(ua)||touchMac)os='ios';else if(/Win/i.test(platform))os='windows';else if(/Mac/i.test(platform))os='macos';else if(/CrOS/i.test(ua))os='chromeos';else if(/Linux/i.test(platform+ua))os='linux';
let browser='other';
if(/Edg\//.test(ua))browser='edge';else if(/OPR\/|Opera/.test(ua))browser='opera';else if(/SamsungBrowser/.test(ua))browser='samsung';else if(/Firefox|FxiOS/.test(ua))browser='firefox';else if(/Chrome|CriOS/.test(ua))browser='chrome';else if(/Safari/.test(ua))browser='safari';
function classify(){
  const coarse=window.matchMedia&&matchMedia('(pointer:coarse)').matches,short=Math.min(screen.width,screen.height),width=window.innerWidth;
  const phoneUa=/Mobi|iPhone|iPod|Android.*Mobile/i.test(ua);
  const tabletUa=/iPad|Android(?!.*Mobile)|Tablet/i.test(ua)||touchMac;
  let device='desktop';
  if(phoneUa||(coarse&&short<600))device='mobile';else if(tabletUa||(coarse&&short<1100))device='tablet';
  if(device==='desktop'&&width<720)device='mobile';
  return device;
}
function apply(){
  const device=classify();
  root.dataset.device=device;root.dataset.os=os;root.dataset.browser=browser;
  root.dataset.orientation=window.innerHeight>window.innerWidth?'portrait':'landscape';
  window.isMobileDevice=()=>root.dataset.device==='mobile';
  window.isCompactDevice=()=>root.dataset.device!=='desktop';
}
apply();
window.addEventListener('resize',()=>{const before=root.dataset.device;apply();if(before!==root.dataset.device&&typeof showView==='function'&&typeof activeView!=='undefined')showView(activeView==='tron-overview'?'nodes':activeView)});
window.addEventListener('orientationchange',apply);
window.mobileDeviceInfo=()=>({device:root.dataset.device,os,browser});
})();
</script>
<link rel="stylesheet" href="/assets/leaflet/leaflet.css">
<script defer src="/assets/leaflet/leaflet.js"></script>
<style>
:root{color-scheme:dark;--page-bg:#0d1117;--panel-bg:#161b22;--panel-raised:#21262d;--text:#c9d1d9;--muted:#8b949e;--accent:#4ade80;--accent-dim:#1a3a25;--border:#30363d;--input-bg:#0d1117;--input-border:#3b444e;--button-text:#07130b;--log-bg:#0b1016;--danger:#f85149}
*{box-sizing:border-box}
html[data-device="desktop"]{zoom:0.8333}
html[data-device="desktop"] body{min-height:120vh}
body{min-height:100vh;margin:0;padding:10px;display:flex;flex-direction:column;background-color:var(--page-bg);background-image:linear-gradient(rgba(74,222,128,.025) 1px,transparent 1px),linear-gradient(90deg,rgba(74,222,128,.025) 1px,transparent 1px);background-size:28px 28px;color:var(--text);font:13px/1.45 "Segoe UI",system-ui,sans-serif}
body[data-theme="light"]{color-scheme:light;--page-bg:#eef2f5;--panel-bg:#fff;--panel-raised:#f2f5f7;--text:#17202a;--muted:#607080;--accent:#087f5b;--accent-dim:#e2f2eb;--border:#d8e0e7;--input-bg:#f7f9fb;--input-border:#b8c4ce;--button-text:#fff;--log-bg:#17202a}
body[data-theme="ocean"]{--page-bg:#081a26;--panel-bg:#102737;--panel-raised:#183648;--accent:#36d1dc;--accent-dim:#123c43;--border:#284657;--input-bg:#0b202e;--input-border:#35596a;--button-text:#071a2b;--log-bg:#06131d}
body[data-theme="amber"]{--page-bg:#21180d;--panel-bg:#342311;--panel-raised:#443018;--accent:#ffb703;--accent-dim:#493611;--border:#795722;--input-bg:#24190c;--input-border:#80602c;--button-text:#21180d;--log-bg:#160f08}
body[data-theme="linux"]{--page-bg:#020702;--panel-bg:#081008;--panel-raised:#0d190d;--accent:#39ff14;--accent-dim:#10260d;--border:#245b24;--input-bg:#050b05;--input-border:#245b24;--button-text:#020502;--log-bg:#000}
body[data-theme="macos"]{color-scheme:light;--page-bg:#e7ebf0;--panel-bg:#fff;--panel-raised:#f3f5f8;--text:#1d1d1f;--muted:#6e6e73;--accent:#007aff;--accent-dim:#e5f1ff;--border:#c7c7cc;--input-bg:#f5f5f7;--input-border:#c7c7cc;--button-text:#fff;--log-bg:#1d1d1f}
body[data-theme="cyberpunk"]{--page-bg:#090511;--panel-bg:#160b24;--panel-raised:#211033;--accent:#ff2bd6;--accent-dim:#351040;--border:#74358c;--input-bg:#10081a;--input-border:#74358c;--button-text:#090511;--log-bg:#050208}
body[data-theme="tron"]{color-scheme:dark;--page-bg:#040b12;--panel-bg:#071521;--panel-raised:#0c2030;--text:#d4f4fa;--muted:#78a7bb;--accent:#00d8ff;--accent-dim:#082d40;--border:#14506b;--input-bg:#050f19;--input-border:#176486;--button-text:#031018;--log-bg:#030a11;--danger:#ff6d63}
.dashboard-header,.grid{width:min(100%,1800px);margin-right:auto;margin-left:auto}
.dashboard-header{min-height:58px;margin-bottom:12px;padding:8px 12px;display:flex;align-items:center;justify-content:space-between;gap:18px;background:var(--panel-bg);border:1px solid var(--border);border-radius:8px}
.brand-lockup{display:flex;align-items:center;gap:10px;min-width:max-content}
.brand-mark{width:34px;height:34px;display:grid;place-items:center;border:1px solid color-mix(in srgb,var(--accent) 38%,var(--border));border-radius:7px;background:var(--accent-dim);color:var(--accent);font:700 12px/1 ui-monospace,monospace}
.brand-copy h1{margin:0;color:var(--text);font-size:16px;font-weight:600;line-height:1.2}
.brand-copy h1 span{color:var(--accent);font-weight:500}
.header-label,.eyebrow{display:block;margin-bottom:3px;color:var(--muted);font-size:9px;font-weight:700;letter-spacing:.8px;text-transform:uppercase}
.header-meta{margin-left:8px !important;display:flex;align-items:center;gap:16px;min-width:0}
.header-meta-item{display:flex;flex-direction:column;justify-content:center;gap:3px;min-width:0;padding:0;border:0;background:transparent}
.battery-readings{display:flex;align-items:baseline;gap:12px}.battery-reading{display:flex;align-items:baseline;gap:4px}
.header-meta-item.weather-widget{min-width:170px}
.weather-current{display:flex;align-items:center;gap:8px;white-space:nowrap}
.weather-icon{flex:none;width:40px;height:40px;display:grid;place-items:center;color:var(--accent)}
.weather-icon svg{width:36px;height:36px;fill:none;stroke:currentColor;stroke-linecap:round;stroke-linejoin:round;stroke-width:1.7}
.weather-current strong{color:var(--text);font-size:14px;font-weight:700;font-variant-numeric:tabular-nums}
.weather-current span,.weather-location{color:var(--muted);font-size:10px}
.weather-current .weather-icon{color:var(--accent)}
.weather-extra{margin-left:2px}.weather-place{max-width:none;overflow:visible;white-space:nowrap}
.weather-location{display:block;max-width:none;overflow:visible;white-space:nowrap}
#banner-item-weather{flex:0 0 auto!important;min-width:max-content!important}
.header-metric{color:var(--text);font-size:12px;font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap}
.header-status,.live-tag{display:inline-flex;align-items:center;gap:6px;padding:4px 8px;border:1px solid var(--border);border-radius:5px;background:var(--panel-raised);color:var(--muted);font-size:10px;font-weight:700;letter-spacing:.5px;white-space:nowrap}
.header-status::before,.live-tag::before{width:6px;height:6px;border-radius:50%;background:var(--danger);content:""}
.header-status.connected{border-color:color-mix(in srgb,var(--accent) 35%,var(--border));background:var(--accent-dim);color:var(--accent)}
.header-status.connected::before,.live-tag::before{background:var(--accent);box-shadow:0 0 8px color-mix(in srgb,var(--accent) 65%,transparent)}
.header-controls{display:flex;align-items:center;gap:8px}
.header-controls label{margin:0;color:var(--muted);font-size:10px}
.header-controls select{width:auto;min-width:108px;margin:0;padding:6px 24px 6px 8px}
.top-nav{display:flex;align-items:center;gap:4px;flex:1;min-width:max-content}
.nav-tab{display:inline-flex;align-items:center;gap:7px;min-height:32px;padding:6px 10px;border-color:transparent;background:transparent;color:var(--muted);font-size:11px}
.nav-tab:hover,.nav-tab[aria-pressed="true"]{border-color:var(--border);background:var(--accent-dim);color:var(--accent);transform:none}
.nav-count{min-width:18px;padding:1px 5px;border-radius:10px;background:var(--panel-raised);font:10px ui-monospace,monospace;text-align:center}.nav-count[hidden]{display:none}
.view-panel[hidden]{display:none!important}
[hidden]{display:none!important}.page-view{width:min(100%,1800px);flex:1;margin:0 auto;padding-bottom:10px;display:flex;flex-direction:column;min-height:0}
.page-view>*:last-child{flex:1;min-height:0}
body:has(#nodes-view:not([hidden])){height:100vh;overflow:hidden}
.connection-layout{width:min(100%,520px);display:grid;grid-template-columns:minmax(0,1fr);gap:12px;align-items:stretch}
.settings-layout{width:min(100%,760px);display:grid;grid-template-columns:minmax(0,1fr);gap:12px;align-items:stretch}
.settings-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
.settings-tabs{display:flex;gap:4px;margin-bottom:12px;border-bottom:1px solid var(--border)}
.settings-tab{min-height:32px;padding:6px 10px;border-color:transparent;border-bottom:2px solid transparent;border-radius:0;background:transparent;color:var(--muted)}
.settings-tab[aria-pressed="true"]{border-bottom-color:var(--accent);color:var(--accent)}
.settings-tab-panel[hidden]{display:none}
.bot-terminal{grid-column:1/-1;width:100%;margin-top:16px;border:1px solid var(--border);border-radius:6px;background:#050a0d;color:#c8e6d0;font:12px/1.5 ui-monospace,"Cascadia Code",monospace;overflow:hidden}
.bot-terminal-bar{display:flex;align-items:center;gap:12px;padding:6px 10px;border-bottom:1px solid var(--border);color:#7fa;font-size:10px;font-weight:700;letter-spacing:.08em}
.bot-terminal-note{flex:1;color:var(--muted);font-weight:400;letter-spacing:0}
.bot-terminal-bar button{min-height:22px;padding:2px 8px;font-size:10px}
.bot-terminal-output{height:280px;overflow-y:auto;padding:10px;white-space:pre-wrap;word-break:break-word}
.bot-terminal-output .you{color:#8cf}.bot-terminal-output .bot{color:#c8e6d0;margin-bottom:8px}.bot-terminal-output .err{color:#f88}.bot-terminal-output .sys{color:#789}
.bot-terminal-input{display:flex;align-items:center;gap:8px;padding:8px 10px;border-top:1px solid var(--border)}
.bot-terminal-input span{color:#7fa}.bot-terminal-input input{flex:1;min-width:0;margin:0;background:transparent;border:0;color:inherit;font:inherit;outline:none}
.weather-settings-layout{max-width:560px;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;align-items:end}
.weather-settings-layout label{margin:0}
.weather-settings-layout .settings-actions{grid-column:1/-1;display:flex;align-items:center;gap:10px}
.config-json-editor{min-height:360px;resize:vertical;font:12px/1.5 ui-monospace,"SFMono-Regular",monospace;tab-size:2}
.config-actions{display:flex;align-items:center;gap:8px;margin-top:10px}
.config-actions button:first-child{border-color:var(--accent);background:var(--accent);color:var(--button-text)}
.config-actions button:disabled{opacity:.55;cursor:not-allowed}
.config-status,.preferences-status{min-height:18px;margin:0;color:var(--muted);font-size:11px}
.config-status[data-state="error"],.preferences-status[data-state="error"]{color:var(--danger)}
.config-status[data-state="success"],.preferences-status[data-state="success"]{color:var(--accent)}
.settings-item{min-width:0;padding:12px;border:1px solid var(--border);border-radius:6px;background:var(--panel-raised)}
.settings-item select{margin-top:4px}
.theme-control-row{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:8px;margin-top:4px}.theme-control-row select{margin:0}.theme-control-row[hidden]{display:none!important}
.settings-item-full{grid-column:1/-1}
.model-manager-header{display:flex;justify-content:space-between;align-items:center;margin-bottom:6px}
.model-manager-header label{margin:0}
.refresh-btn{min-height:28px;padding:3px 10px;font-size:10px}
.installed-models-list{display:flex;flex-direction:column;gap:8px;margin-top:8px}
.model-card{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:9px 12px;border:1px solid var(--border);border-radius:6px;background:var(--panel-bg);flex-wrap:wrap}
.model-card-info{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.model-card-name{font-weight:600;font-family:ui-monospace,monospace;color:var(--text);font-size:12px}
.known-devices{margin-top:16px}
.known-devices h3{margin:0 0 8px;font-size:14px}
.known-devices-list{display:flex;flex-direction:column;gap:8px;max-height:200px;overflow-y:auto}
.known-device-info{display:flex;flex-direction:column;align-items:flex-start;gap:2px;min-width:0;overflow-wrap:anywhere}
.known-device-address{color:var(--muted);font:11px ui-monospace,monospace}
.model-card-size{color:var(--muted);font-size:11px;font-family:ui-monospace,monospace}
.model-card-badge{display:inline-block;padding:2px 7px;border-radius:10px;background:var(--accent-dim);color:var(--accent);font-size:10px;font-weight:700;text-transform:uppercase;border:1px solid var(--accent)}
.model-card-actions{display:flex;gap:6px;align-items:center}
.model-card-actions button{min-height:28px;padding:4px 10px;font-size:11px}
.model-card-actions .delete-btn{color:var(--danger)!important;border-color:color-mix(in srgb,var(--danger) 45%,var(--border))!important}
.model-card-actions .delete-btn:hover{background:color-mix(in srgb,var(--danger) 15%,transparent)}
.settings-description{margin:8px 0 0;color:var(--muted);font-size:11px}
.card{min-width:0;margin-bottom:12px;padding:12px;background:var(--panel-bg);border:1px solid var(--border);border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,.12)}
.panel-heading{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px}
.panel-heading h2{margin:0;color:var(--text);font-size:14px;font-weight:600;line-height:1.25}
.panel-index{color:var(--muted);font:11px ui-monospace,monospace}
.nav-count,.panel-index,.incoming-adverts-count{display:none!important}
.map-rail .panel-index{display:inline!important}
label{display:block;margin:9px 0 5px;color:var(--muted);font-size:11px;font-weight:600}
input,select,textarea,button{font:inherit}
input,select,textarea{width:100%;min-width:0;margin:0;padding:9px 10px;border:1px solid var(--input-border);border-radius:5px;background:var(--input-bg);color:var(--text);outline:none}
input:focus,select:focus,textarea:focus{border-color:var(--accent);box-shadow:0 0 0 2px color-mix(in srgb,var(--accent) 18%,transparent)}
button{min-height:36px;padding:8px 12px;border:1px solid var(--border);border-radius:5px;background:var(--panel-raised);color:var(--text);font-size:11px;font-weight:650;cursor:pointer;transition:background .15s,border-color .15s,transform .15s}
button:hover{transform:translateY(-1px);border-color:var(--accent);background:var(--accent-dim)}
.connection-actions{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:12px}
.connection-actions button:first-child{border-color:var(--accent);background:var(--accent);color:var(--button-text)}
.connection-actions button:first-child:hover{background:color-mix(in srgb,var(--accent) 85%,white)}
.scan-control{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px}
.scan-control button{min-width:78px}
.scan-status{min-height:18px;margin:5px 0 0;color:var(--muted);font-size:10px}
.scan-status[data-state="error"]{color:var(--danger)}
.chat-panel{min-height:360px;display:flex;flex-direction:column}
.messages-layout{display:grid;grid-template-columns:minmax(210px,280px) minmax(0,1fr);align-items:stretch;gap:12px}
.conversation-rail{min-height:360px;margin:0;display:flex;flex-direction:column}
#nodes-view .messages-layout,#channels-view .messages-layout{height:100%;min-height:0;overflow:hidden}
#nodes-view .conversation-rail,#nodes-view .chat-panel,#channels-view .conversation-rail,#channels-view .chat-panel{min-height:0;overflow:hidden}
.conversation-target-list{display:grid;grid-auto-rows:max-content;align-content:start;gap:6px;min-height:0;overflow:auto}
.conversation-filters{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-bottom:8px}
.conversation-filters label{min-width:0;margin:0;font-size:10px}
.conversation-filters select{margin-top:4px;padding:7px 20px 7px 7px;font-size:10px}
.conversation-filters .node-search-label{grid-column:1/-1}
.conversation-filters .node-search-label input{margin-top:4px;padding:7px;font-size:10px;width:100%;box-sizing:border-box;background:var(--input-bg,var(--panel-bg));color:inherit;border:1px solid var(--border);border-radius:4px}
.search-input-row{position:relative;display:flex;align-items:center;gap:4px}.conversation-filters .search-input-row input,.map-peer-filters .search-input-row input{flex:1;min-width:0;width:auto;margin-top:0;padding-right:7px}.search-filter-menu{flex:none;position:static}.search-filter-menu>summary{display:grid;width:34px;height:34px;min-height:34px;place-items:center;border:1px solid var(--input-border,var(--border));border-radius:4px;background:var(--input-bg,var(--panel-bg));color:var(--muted);cursor:pointer;list-style:none}.search-filter-menu>summary::-webkit-details-marker{display:none}.search-filter-menu>summary:hover,.search-filter-menu[open]>summary{border-color:var(--accent);color:var(--accent)}.search-filter-menu>summary svg{width:16px;height:16px;fill:none;stroke:currentColor;stroke-linecap:round;stroke-linejoin:round;stroke-width:1.8}.search-filter-panel{position:absolute;top:calc(100% + 5px);right:0;z-index:30;display:grid;width:min(220px,calc(100vw - 32px));box-sizing:border-box;gap:9px;padding:10px;border:1px solid var(--border);border-radius:4px;background:var(--panel-raised);box-shadow:0 8px 20px rgba(0,0,0,.28)}.search-filter-panel label{display:grid;gap:4px;min-width:0;margin:0;color:var(--muted);font-size:10px}.search-filter-panel select{width:100%;margin:0;padding:7px;font-size:10px}
.conversation-entry{display:grid;grid-template-columns:minmax(0,1fr) 34px;gap:4px;overflow:hidden;border:1px solid var(--border);border-radius:6px;background:var(--log-bg)}
.conversation-entry .conversation-target{border:0;border-radius:0;background:transparent}
.conversation-entry .conversation-target:hover{background:var(--panel-raised)}
.conversation-target{display:grid;width:100%;gap:3px;padding:9px;text-align:left}
.conversation-target strong{overflow-wrap:anywhere;color:var(--text);font-size:11px}
.conversation-target small{overflow-wrap:anywhere;color:var(--muted);font-size:10px}
.conversation-target.active{border-color:var(--accent);background:var(--accent-dim)}
.conversation-target.unread{background:rgba(255,255,255,.045);box-shadow:inset 2px 0 #38bdf8}
.conversation-target.unread strong{color:#ffffff;font-weight:700;text-shadow:0 0 10px rgba(255,255,255,.22)}
.conversation-title-row{grid-column:2;display:flex;align-items:center;justify-content:space-between;gap:6px;min-width:0}
.conversation-title-row strong{grid-column:auto;flex:1;min-width:0}
.unread-pill{display:inline-flex;align-items:center;justify-content:center;min-width:18px;height:18px;padding:0 5px;border-radius:999px;background:#ef4444;color:#ffffff;font-size:10px;font-weight:700;line-height:1;flex-shrink:0}
.header-unread-badge{display:inline-flex;align-items:center;justify-content:center;margin-left:6px;min-width:18px;height:18px;padding:0 6px;border-radius:999px;background:#ef4444;color:#ffffff;font-size:10px;font-weight:700;line-height:1;vertical-align:middle}
.favorite-toggle{width:34px;min-height:36px;padding:4px;color:var(--muted);font-size:17px}
.favorite-toggle[aria-pressed="true"]{border-color:var(--accent);background:var(--accent-dim);color:var(--accent)}
.chat-header{display:grid;gap:2px;min-height:38px;padding-bottom:8px;border-bottom:1px solid var(--border)}
.chat-header-main{display:flex;align-items:flex-start;justify-content:space-between;gap:8px}
.chat-header-copy{display:grid;min-width:0;gap:2px}
.chat-actions{position:relative;flex:none}
.chat-actions summary{list-style:none;cursor:pointer;padding:6px 9px;border:1px solid var(--border);border-radius:4px;color:var(--text);font-size:10px}
.chat-actions summary::-webkit-details-marker{display:none}
.chat-action-menu{position:absolute;z-index:5;top:calc(100% + 4px);right:0;display:grid;min-width:145px;padding:4px;border:1px solid var(--border);border-radius:4px;background:var(--panel-bg);box-shadow:0 8px 20px #0004}
.chat-action-menu button{padding:7px;text-align:left;font-size:10px}
.chat-header strong{color:var(--text);font-size:13px}
.chat-header span{color:var(--muted);font-size:10px;overflow-wrap:anywhere}
.peer-inline-detail{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:2px 10px;margin:4px 0 0;padding:0}
.rail-peer-detail{grid-template-columns:repeat(auto-fit,minmax(110px,1fr));margin:0;padding:0 9px 9px}
.peer-inline-detail[hidden]{display:none}
.peer-inline-detail div{min-width:0}
.peer-inline-detail dt{color:var(--muted);font-size:9px}
.peer-inline-detail dd{margin:1px 0 0;color:var(--text);font-size:10px;overflow-wrap:anywhere}
#node-chat-history,#channel-chat-history{flex:1;min-height:220px;overflow-y:auto;padding:10px;border:1px solid var(--border);border-radius:6px;background:var(--log-bg);white-space:pre-wrap;overflow-wrap:anywhere}
#nodes-view #node-chat-history,#channels-view #channel-chat-history{min-height:0}
.manage-panel{flex:1;min-height:0;display:flex;flex-direction:column;gap:8px;overflow-y:auto;padding:10px;border:1px solid var(--border);border-radius:6px;background:var(--log-bg)}
.manage-panel[hidden]{display:none}
.manage-login,.manage-tabs,.manage-cmd-row{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
.manage-login input,.manage-cmd-row input{flex:1;min-width:120px}
.manage-tabs button{opacity:.65}.manage-tabs button.active{opacity:1;border-color:var(--accent);color:var(--accent)}
.manage-out{margin:0;min-height:140px;max-height:260px;overflow:auto;padding:8px;border:1px solid var(--border);border-radius:4px;white-space:pre-wrap;font:11px ui-monospace,monospace}.manage-panel.expanded{flex:1 1 auto;min-height:0;height:100%}.manage-panel.expanded .manage-out{flex:1 1 auto;min-height:260px;max-height:none}.chat-panel.managing-full{position:fixed;inset:76px 18px 18px 18px;z-index:85;height:auto;max-height:none;box-shadow:0 18px 48px #000c;border-color:var(--accent)}.cli-suggest{position:absolute;left:16px;right:58px;bottom:calc(100% + 4px);top:auto;z-index:40;max-height:220px;overflow-y:auto;border:1px solid var(--border);border-radius:6px;background:var(--panel-bg);box-shadow:0 10px 24px #0008;display:grid;gap:2px;padding:4px}.cli-suggest[hidden]{display:none}.cli-suggest button{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:6px 8px;text-align:left;font:11px ui-monospace,monospace;border:1px solid transparent;border-radius:4px;background:transparent;color:var(--text)}.cli-suggest button:hover,.cli-suggest button.active{border-color:var(--accent);background:var(--accent-dim);color:var(--accent)}.cli-suggest small{color:var(--muted);font-family:inherit;font-size:10px}.cli-ghost-wrap{position:relative;flex:1;min-width:160px;display:flex;align-items:center}.cli-ghost{position:absolute;inset:0;display:flex;align-items:center;padding:0 11px;pointer-events:none;color:var(--muted);opacity:.6;font:12px ui-monospace,monospace;white-space:pre;overflow:hidden}.cli-ghost-wrap input{position:relative;z-index:1;background:transparent !important;font:12px ui-monospace,monospace;width:100%}
.manage-group{display:flex;flex-direction:column;gap:6px;padding:6px 0;border-top:1px solid var(--border)}
.manage-group h4{margin:0;color:var(--muted);font-size:10px;text-transform:uppercase}
.manage-actions{display:flex;flex-wrap:wrap;gap:4px}
.manage-option{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
.manage-option label{flex:1 1 150px;font-size:11px}
.manage-option input{width:130px}
#node-chat-history:empty::before,#channel-chat-history:empty::before{display:block;padding:8px;color:var(--muted);font-size:11px;content:"No messages in this view yet"}
.chat-message{max-width:92%;width:fit-content;margin:6px 0;padding:8px 10px;border:1px solid var(--border);border-radius:6px;background:var(--panel-raised);color:var(--text);text-align:left;white-space:pre-wrap;overflow-wrap:anywhere}
.chat-message.incoming{margin-right:auto}
.chat-message.outgoing{margin-left:auto;border-color:color-mix(in srgb,var(--accent) 36%,var(--border));background:var(--accent-dim);color:var(--text)}
.chat-message-meta{display:flex;align-items:center;gap:6px;margin-bottom:4px;font-size:10px}
.chat-message.outgoing .chat-message-meta{flex-direction:row-reverse}
.chat-avatar{flex:none;width:18px;height:18px;display:grid;place-items:center;border-radius:50%;color:#fff;font:700 9px ui-monospace,monospace;text-transform:uppercase}
.chat-sender{color:var(--text);font-weight:700;overflow-wrap:anywhere}
.chat-time{color:var(--muted);font:9px ui-monospace,monospace}
.chat-status{color:var(--muted);font:9px ui-monospace,monospace;text-transform:uppercase}
.chat-message-body{white-space:pre-wrap;overflow-wrap:anywhere}
body .chat-message.outgoing,body .chat-message.incoming{display:flex;flex-direction:column;padding:0;border:0;background:none}
body .chat-message.outgoing{align-items:flex-end}
body .chat-message.incoming{align-items:flex-start}
.chat-message.incoming .chat-bubble{padding:8px 12px;border:1px solid var(--border);border-radius:16px 16px 16px 4px;background:var(--panel-raised);color:var(--text)}
.chat-message.incoming .chat-caption{justify-content:flex-start;margin:2px 0 0 6px}
.chat-message.incoming .chat-message-meta{margin:0 0 2px 6px}
.chat-message.outgoing .chat-bubble{padding:8px 12px;border:1px solid color-mix(in srgb,var(--accent) 36%,var(--border));border-radius:16px 16px 4px 16px;background:var(--accent-dim);color:var(--text)}
.chat-caption{display:flex;gap:6px;justify-content:flex-end;margin:2px 6px 0 0;font-size:10px}
body[data-theme="tron"] .chat-message.outgoing .chat-bubble{border-color:#28695f;border-radius:12px 12px 2px 12px;background:#10312d}
.conversation-target{display:grid;grid-template-columns:22px minmax(0,1fr);align-items:start;gap:3px 8px}
.conversation-target strong,.conversation-target small{grid-column:2}
.conversation-avatar{grid-row:1/3;width:22px;height:22px;display:grid;place-items:center;border-radius:50%;color:#fff;font:700 10px ui-monospace,monospace;text-transform:uppercase}
.chat-panel form{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:8px;margin-top:10px;align-items:center}.chat-panel form .mc-emoji-btn{width:auto!important;min-width:0!important;padding:0 7px!important;background:var(--panel-bg,#111827)!important;border-color:var(--border,#2b3545)!important;font-size:15px!important;line-height:1}
.chat-panel form input{min-width:0}
.chat-panel form button{border-color:var(--accent);background:var(--accent);color:var(--button-text);white-space:nowrap}
.chat-panel form button:disabled{opacity:.55;cursor:not-allowed}
.device-settings-layout .card .panel-heading{cursor:grab;user-select:none}.device-settings-layout .card .panel-heading:active{cursor:grabbing}.device-settings-layout .card.ds-dragging{opacity:.45;outline:2px dashed var(--accent)}.device-settings-layout .card.ds-drop-target{outline:2px solid var(--accent);outline-offset:-2px}
.device-settings-layout{width:min(100%,1700px);column-width:340px;column-gap:12px}
.device-settings-layout form{display:contents}
.device-settings-layout label{margin:0}
.device-settings-layout label span{display:block;margin-bottom:5px}
.device-settings-layout .settings-description{grid-column:1/-1;margin:0}
.device-settings-layout .settings-actions{grid-column:1/-1;display:flex;align-items:center;gap:10px;break-inside:avoid;margin-bottom:12px}
.custom-radio-fields{grid-column:1/-1;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.custom-radio-fields[hidden],#custom-power-field[hidden]{display:none}
.settings-status{min-height:18px;margin:0;color:var(--muted);font-size:11px}
.settings-status[data-state="error"]{color:var(--danger)}
.settings-status[data-state="success"]{color:var(--accent)}
.console-dock{position:fixed;top:88px;right:16px;bottom:16px;z-index:900;width:320px;min-width:240px;min-height:160px;max-width:calc(100vw - 60px);margin:0;padding:0;background:none;resize:both;overflow:hidden;transition:opacity .2s ease,transform .2s ease}
.console-dock.collapsed{opacity:0;pointer-events:none;transform:scale(.96)}
.console-dock.dragging{opacity:.85}
.console-toggle{position:static;order:2;flex:none;align-self:center;padding:6px 10px;border:1px solid var(--border);border-radius:4px;background:var(--panel-bg);color:var(--text);text-transform:uppercase;letter-spacing:.05em;font:10px ui-monospace,"SFMono-Regular",monospace;cursor:pointer}
.console-card{height:100%;margin:0;padding:10px;display:flex;flex-direction:column}
.console-card .panel-heading{cursor:move;user-select:none}
.console-card .panel-heading{margin-bottom:6px}
.console-card pre{flex:1;min-height:0;max-height:none;margin:0;padding:8px;overflow:auto;border:1px solid var(--border);border-radius:6px;background:var(--log-bg);color:var(--muted);font:11px/1.45 ui-monospace,"SFMono-Regular",monospace;white-space:pre-wrap;overflow-wrap:anywhere}
.analyzer-shell{display:grid;grid-template-columns:minmax(0,1fr) 300px;gap:10px;min-height:calc(100vh - 150px)}
.analyzer-main,.analyzer-side{border:1px solid var(--border);background:var(--panel-bg)}
.analyzer-toolbar{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 14px;border-bottom:1px solid var(--border);background:linear-gradient(90deg,var(--panel-raised),var(--panel-bg))}
.analyzer-toolbar h2{margin:0;font-size:14px;letter-spacing:.02em}.analyzer-toolbar p{margin:3px 0 0;color:var(--muted);font-size:10px}
.analyzer-table-wrap{overflow:auto}.analyzer-table{width:100%;border-collapse:collapse;font:11px/1.4 ui-monospace,monospace}.analyzer-table th{position:sticky;top:0;padding:8px 10px;border-bottom:1px solid var(--border);background:var(--panel-raised);color:var(--muted);font-size:9px;font-weight:700;letter-spacing:.08em;text-align:left;text-transform:uppercase}.analyzer-table td{padding:9px 10px;border-bottom:1px solid color-mix(in srgb,var(--border) 72%,transparent);color:var(--text);white-space:nowrap}.analyzer-table tr:hover td{background:var(--accent-dim)}.packet-direction{color:var(--accent);font-weight:700}.packet-channel{color:#f5b94c}.packet-empty{padding:34px 16px;color:var(--muted);text-align:center}
.analyzer-side{display:flex;flex-direction:column}.analyzer-side-section{padding:12px;border-bottom:1px solid var(--border)}.analyzer-side h3{margin:0 0 10px;color:var(--text);font-size:11px;letter-spacing:.08em;text-transform:uppercase}.analyzer-stat-grid{display:grid;grid-template-columns:1fr 1fr;gap:1px;background:var(--border)}.analyzer-stat{padding:10px;background:var(--panel-raised)}.analyzer-stat strong{display:block;color:var(--accent);font:18px ui-monospace,monospace}.analyzer-stat span{color:var(--muted);font-size:9px;text-transform:uppercase}.analyzer-detail{color:var(--muted);font:10px/1.6 ui-monospace,monospace;white-space:pre-line;overflow-wrap:anywhere}.analyzer-detail strong{color:var(--text)}
@media(max-width:900px){.analyzer-shell{grid-template-columns:minmax(0,1fr)}.analyzer-table{min-width:650px}}
.map-workspace{width:min(100%,1800px);margin:0 auto}
.map-toolbar{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:12px;padding:12px 14px}
.map-toolbar h2{margin:0;color:var(--text);font-size:15px;font-weight:600}
.map-layout{display:grid;grid-template-columns:minmax(230px,300px) minmax(0,1fr);align-items:stretch;gap:12px}
.map-layout{grid-template-columns:minmax(0,1fr)!important}.map-search-overlay{position:absolute;top:10px;left:10px;right:56px;z-index:1000;display:block;max-width:340px;margin:0}.map-search-overlay .search-input-row{background:var(--panel-bg,#fff);border-radius:6px;box-shadow:0 2px 8px rgba(0,0,0,.35)}.map-search-overlay .search-filter-panel{z-index:1001}.map-search-overlay .node-search-label>label{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}.map-search-overlay .node-search-label input{margin-top:0!important}
.map-rail{min-height:0;margin:0;display:flex;flex-direction:column}
.map-workspace .map-layout{grid-template-columns:minmax(230px,300px) minmax(0,1fr)!important}
@media(max-width:720px){.map-workspace .map-layout{grid-template-columns:minmax(0,1fr)!important}}
.map-rail-summary{margin:0 0 12px;color:var(--muted);font-size:11px}
.map-peer-filters{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin-bottom:8px}
.map-peer-filters label{min-width:0;margin:0;font-size:10px}
.map-peer-filters select{margin-top:4px;padding:7px 20px 7px 7px;font-size:10px}
.map-peer-filters .node-search-label{grid-column:1/-1}
.map-peer-filters .node-search-label input{margin-top:4px;padding:7px;font-size:10px;width:100%;box-sizing:border-box;background:var(--input-bg,var(--panel-bg));color:inherit;border:1px solid var(--border);border-radius:4px}
#map-node-list{flex:1;overflow-y:auto;border:1px solid var(--border);border-radius:6px;background:var(--log-bg)}
.map-empty{padding:12px;color:var(--muted);font-size:11px}
.map-node-row{display:flex;flex-direction:column;gap:4px;padding:10px;border-bottom:1px solid var(--border)}
.map-node-row:last-child{border-bottom:0}
.map-node-row-main{display:flex;align-items:center;justify-content:space-between;gap:10px}
.map-peer-target{flex:1;min-width:0;padding:4px;border:0;background:transparent;text-align:left}
.map-peer-target:hover{transform:none;border-color:transparent;background:var(--panel-raised)}
.map-node-row .favorite-toggle{flex:none}
.map-node-row[role="button"]{cursor:pointer}
.map-node-row[role="button"]:hover,.map-node-row[role="button"]:focus{outline:0;background:var(--panel-raised)}
.map-node-row strong,.map-node-row div>span{display:block;overflow-wrap:anywhere}
.map-node-row strong{color:var(--text);font-size:11px}
.map-node-row div>span{margin-top:2px;color:var(--muted);font:10px ui-monospace,monospace}
.map-location{flex:none;font:9px ui-monospace,monospace;letter-spacing:.35px}
.map-location.located{color:var(--accent)}
.map-location.unlocated{color:var(--muted)}
.map-peer-icon{display:grid;width:32px;height:32px;place-items:center;border:2px solid #fff;border-radius:50%;box-shadow:0 2px 7px rgba(0,0,0,.4)}
.map-peer-icon svg{width:18px;height:18px;fill:none;stroke:currentColor;stroke-linecap:round;stroke-linejoin:round;stroke-width:2}
.map-peer-icon-users{background:#e0f2fe;color:#0369a1}
.map-peer-icon-repeaters{background:#fef3c7;color:#a16207}
.map-peer-icon-room-servers{background:#f3e8ff;color:#7e22ce}
.map-peer-icon-sensors{background:#ffe4e6;color:#be123c}
.map-peer-icon-unknown{background:#e2e8f0;color:#334155}
.map-surface{position:relative;min-width:0;min-height:0;margin:0;padding:0;overflow:hidden}
#map-canvas{width:100%;height:100%;min-height:max(260px,calc(100vh - 230px));background:#d9e2df}
.map-tiles-dark{filter:invert(1) hue-rotate(180deg) brightness(.85) contrast(.9) saturate(.6)}
.map-message{position:absolute;z-index:500;top:14px;left:50%;max-width:calc(100% - 28px);padding:8px 12px;transform:translateX(-50%);border:1px solid var(--border);border-radius:5px;background:var(--panel-bg);color:var(--muted);font-size:11px;text-align:center;box-shadow:0 4px 14px rgba(0,0,0,.2)}
.map-message[hidden]{display:none}
.leaflet-container{font:12px/1.4 "Segoe UI",system-ui,sans-serif}
.leaflet-popup-content-wrapper,.leaflet-popup-tip{background:var(--panel-bg);color:var(--text)}
.leaflet-popup-content{margin:10px 12px}
.leaflet-control-attribution{font-size:9px!important}
.live-trace-workspace{position:relative;width:min(100%,1800px);height:min(760px,calc(100vh - 170px));min-height:520px;margin:0 auto;border:1px solid var(--border);border-radius:8px;overflow:hidden}
#live-trace-canvas{width:100%;height:100%;background:#0b1016}
.live-trace-overlay{position:absolute;z-index:500;display:flex;flex-direction:column;max-height:calc(100% - 24px);overflow:hidden;border:1px solid var(--border);border-radius:7px;background:color-mix(in srgb,var(--panel-bg) 90%,transparent);backdrop-filter:blur(6px);box-shadow:0 8px 24px rgba(0,0,0,.35)}
.live-trace-feed{top:12px;left:12px;width:280px}
.live-trace-legend{top:12px;right:12px;width:190px}
.live-trace-overlay .panel-heading{margin:0;padding:9px 10px;border-bottom:1px solid var(--border)}
.live-trace-overlay .panel-heading h2{font-size:12px}
.live-trace-feed-list{overflow-y:auto;padding:6px;display:flex;flex-direction:column;gap:4px}
.live-trace-feed-item{padding:6px 8px;border:1px solid var(--border);border-radius:5px;background:var(--panel-raised);color:var(--text);font-size:10.5px;line-height:1.4;overflow-wrap:anywhere}
.live-trace-feed-item time{display:block;margin-bottom:2px;color:var(--muted);font:9px ui-monospace,monospace}
.live-trace-legend-list{padding:8px 10px;display:flex;flex-direction:column;gap:6px}
.live-trace-legend-item{display:flex;align-items:center;gap:8px;color:var(--muted);font-size:10px}
.live-trace-legend-dot{flex:none;width:10px;height:10px;border-radius:50%}
.trace-pulse-marker{animation:trace-pulse-ring 1.1s ease-out 2}
@keyframes trace-pulse-ring{0%{filter:drop-shadow(0 0 0 var(--accent))}50%{filter:drop-shadow(0 0 8px var(--accent))}100%{filter:drop-shadow(0 0 0 transparent)}}
.trace-pulse-dot{filter:drop-shadow(0 0 6px var(--accent))}
.analyzer-radio-status{display:grid;gap:10px;margin-top:12px}.analyzer-radio-group h4{margin:0 0 5px;color:var(--accent);font-size:9px;font-weight:700;text-transform:uppercase}.analyzer-radio-list{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:3px 8px;margin:0}.analyzer-radio-list dt{color:var(--muted);font-size:10px}.analyzer-radio-list dd{margin:0;color:var(--text);font:10px ui-monospace,monospace;text-align:right}.analyzer-radio-updated{margin:0;color:var(--muted);font-size:9px}
.header-metric,.header-status,.weather-current{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
@media(max-width:1050px){.header-meta{gap:10px}}
@media(max-width:1050px){.dashboard-header{flex-wrap:wrap}.top-nav{order:3;flex-basis:100%}.map-layout{grid-template-columns:minmax(210px,260px) minmax(0,1fr)}}
@media(max-width:720px){body{padding:8px}.dashboard-header{align-items:flex-start;flex-direction:column;gap:12px}.top-nav{order:0;max-width:100%;overflow-x:auto}.nav-tab{flex:none}.header-meta{width:100%;flex-wrap:wrap;justify-content:space-between}.settings-grid,.device-settings-layout form{grid-template-columns:minmax(0,1fr)}.messages-layout{grid-template-columns:minmax(0,1fr)}.conversation-rail{min-height:0;max-height:190px}.device-settings-layout .settings-description,.device-settings-layout .settings-actions{grid-column:1}.map-layout{grid-template-columns:minmax(0,1fr)}.map-rail{min-height:180px;max-height:230px}.map-surface{min-height:48vh}#map-canvas{height:50vh;min-height:320px}.map-toolbar{align-items:flex-start;flex-direction:column}.console-dock{top:auto!important;right:8px;bottom:8px;left:8px!important;width:auto!important;max-width:none;height:38vh!important}.console-toggle{right:0}.messages-layout{grid-template-rows:auto minmax(0,1fr)}.chat-panel{min-height:340px}.page-view{padding-bottom:8px}}
@media(max-width:720px){#nodes-view .messages-layout,#channels-view .messages-layout{grid-template-rows:minmax(0,min(24vh,190px)) minmax(0,1fr)}}
body[data-theme="midnight"],body[data-theme="ocean"]{--page-bg:#091117;--panel-bg:#0f1b22;--panel-raised:#14252d;--text:#d7e4e8;--muted:#78919a;--accent:#42d9c3;--accent-dim:#103c3d;--border:#23404a;--input-bg:#0a151b;--input-border:#315562;--log-bg:#071016}
body{padding:0;background-image:linear-gradient(rgba(66,217,195,.018) 1px,transparent 1px),linear-gradient(90deg,rgba(66,217,195,.018) 1px,transparent 1px);background-size:24px 24px;font-family:ui-monospace,"SFMono-Regular",monospace}
.dashboard-header{width:100%;max-width:none;margin:0 0 10px;padding:10px 16px;border-width:0 0 1px;border-radius:0;background:#0b151b;box-shadow:0 4px 20px rgba(0,0,0,.22)}
.brand-mark{border-radius:2px}.brand-copy h1{font-family:ui-monospace,"SFMono-Regular",monospace;font-size:14px;letter-spacing:.08em}.top-nav{gap:0}.nav-tab{min-height:36px;border-width:0 0 2px;border-radius:0;text-transform:uppercase;font:10px ui-monospace,"SFMono-Regular",monospace;letter-spacing:.05em}.nav-tab:hover,.nav-tab[aria-pressed="true"]{border-color:var(--accent);background:rgba(66,217,195,.08);color:var(--accent);transform:none}.nav-count{border-radius:2px}.page-view{width:min(100% - 24px,1800px)}.card,.map-workspace,.live-trace-workspace,.analyzer-main,.analyzer-side{border-radius:2px}.panel-heading{border-bottom:1px solid var(--border)}.chat-panel,.conversation-rail,.map-rail,.map-surface,.map-toolbar{box-shadow:0 10px 30px rgba(0,0,0,.13)}
.dashboard-logo{width:120px;height:120px;flex:none;object-fit:contain}.brand-copy h1{font-size:20px;letter-spacing:.14em}.device-settings-layout form{gap:0}.device-settings-layout form>label,.device-settings-layout form>.custom-radio-fields{padding:12px 14px;border-bottom:1px solid var(--border)}.device-settings-layout form>.settings-section-label{padding:14px;color:var(--accent);background:var(--panel-raised);font:10px ui-monospace,monospace;letter-spacing:.12em;text-transform:uppercase}.device-settings-layout form>.settings-description{margin:0;padding:12px 14px;border-bottom:1px solid var(--border)}
.reference-device-settings{width:min(100%,1700px);column-width:340px;column-gap:12px;overflow-x:auto;margin-bottom:16px}.device-settings-card{padding:0;overflow:hidden;break-inside:avoid}.device-settings-card>.panel-heading{margin:0;padding:13px 16px}.device-settings-card>.panel-heading h2{font-size:14px}.device-setting-row{width:100%;min-height:56px;padding:11px 16px;display:flex;align-items:center;justify-content:space-between;gap:12px;border:0;border-bottom:1px solid var(--border);border-radius:0;background:transparent;color:var(--text);text-align:left}.device-setting-row:hover{background:var(--panel-raised);transform:none}.device-setting-row strong,.device-toggle-row strong{display:block;font-size:12px}.device-setting-row small,.device-toggle-row small{display:block;margin-top:3px;color:var(--muted);font-size:10px}.device-info-grid{margin:0;padding:8px 16px 14px;display:grid;grid-template-columns:minmax(100px,.35fr) minmax(0,1fr);gap:6px 12px;border-top:1px solid var(--border);font-size:10px}.device-info-grid[hidden]{display:none}.device-info-grid dt{color:var(--muted)}.device-info-grid dd{margin:0;overflow-wrap:anywhere;color:var(--text);font-family:ui-monospace,monospace}.device-settings-grid{padding:12px 16px;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px 14px}.device-settings-grid>label{margin:0;min-width:0}.device-settings-grid>label>span{display:block;margin-bottom:5px;color:var(--muted);font-size:10px}.device-settings-grid .device-toggle-row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:8px 0}.device-toggle-row input{width:18px;min-width:18px;height:18px;margin:0;accent-color:var(--accent)}.device-action-grid{padding:12px 16px;display:flex;flex-wrap:wrap;gap:8px}.device-action-grid button{flex:1 1 145px}.danger-action{color:var(--danger)!important;border-color:color-mix(in srgb,var(--danger) 45%,var(--border))!important}.device-debug-output{max-height:300px;margin:0 16px 12px;padding:10px;overflow:auto;border:1px solid var(--border);background:var(--log-bg);color:var(--muted);font:10px/1.5 ui-monospace,monospace;white-space:pre-wrap;overflow-wrap:anywhere}
.local-region-list{padding:0 16px 12px}.local-region-item{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:8px 0;border-bottom:1px solid var(--border);font:11px ui-monospace,monospace}.local-region-item button{padding:4px 8px;color:var(--danger)}
@media(max-width:640px){.device-settings-grid{grid-template-columns:minmax(0,1fr)}.reference-device-settings{width:calc(100% - 12px);column-width:auto;column-count:1}}
body[data-theme="tron"]{padding:0;background-color:var(--page-bg);background-image:linear-gradient(rgba(76,232,207,.045) 1px,transparent 1px),linear-gradient(90deg,rgba(76,232,207,.045) 1px,transparent 1px),repeating-linear-gradient(0deg,rgba(255,255,255,.012) 0,rgba(255,255,255,.012) 1px,transparent 1px,transparent 4px);background-size:32px 32px,32px 32px,100% 4px;font:12px/1.45 "IBM Plex Mono","Cascadia Code",ui-monospace,monospace}
body[data-theme="tron"] .dashboard-header{display:grid;grid-template-columns:minmax(160px,210px) minmax(0,1fr) auto;grid-template-areas:"brand nav console" "brand meta meta";align-items:center;gap:8px 18px;min-height:0;margin:0 0 12px;padding:10px 16px;border:0;border-bottom:1px solid var(--border);border-radius:0;background:linear-gradient(100deg,#091319,#0c171d 68%,#11221f);box-shadow:0 10px 28px rgba(0,0,0,.32)}
body[data-theme="tron"] .brand-lockup{grid-area:brand;min-width:0}
body[data-theme="tron"] .dashboard-logo{width:48px;height:48px;object-fit:contain;filter:drop-shadow(0 0 8px rgba(76,232,207,.45))}
body[data-theme="tron"] .brand-copy h1{font:600 18px/1.1 "IBM Plex Mono","Cascadia Code",ui-monospace,monospace;color:var(--text)}
body[data-theme="tron"] .brand-copy .header-label{color:var(--accent)}
body[data-theme="tron"] .top-nav{grid-area:nav;min-width:0;flex-wrap:wrap;gap:3px}
body[data-theme="tron"] .nav-tab{min-height:30px;padding:6px 8px;border:1px solid transparent;border-radius:2px;color:var(--muted);font:10px "IBM Plex Mono","Cascadia Code",ui-monospace,monospace;text-transform:uppercase}
body[data-theme="tron"] .nav-tab:hover,body[data-theme="tron"] .nav-tab[aria-pressed="true"]{border-color:var(--accent);background:var(--accent-dim);color:var(--accent);box-shadow:0 0 12px rgba(76,232,207,.12);transform:none}
body[data-theme="tron"] .header-meta{grid-area:meta;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;width:100%;max-width:none}
body[data-theme="tron"] .header-meta-item{min-height:48px;padding:6px 9px;border:1px solid var(--border);border-left:2px solid var(--accent);background:rgba(5,13,18,.76)}
body[data-theme="tron"] .header-label,body[data-theme="tron"] .eyebrow{margin-bottom:3px;color:var(--muted);font:700 9px/1.2 "IBM Plex Mono","Cascadia Code",ui-monospace,monospace;letter-spacing:0}
body[data-theme="tron"] .weather-current strong{font-size:13px}
body[data-theme="tron"] .weather-location{max-width:100%;font-size:9px}
body[data-theme="tron"] .console-toggle{grid-area:console;justify-self:end;align-self:start;border-color:var(--accent);border-radius:2px;background:var(--accent-dim);color:var(--accent);font:10px "IBM Plex Mono","Cascadia Code",ui-monospace,monospace}
body[data-theme="tron"] .page-view{width:min(100% - 32px,1840px);padding-bottom:16px}
body[data-theme="tron"] .card,body[data-theme="tron"] .analyzer-main,body[data-theme="tron"] .analyzer-side,body[data-theme="tron"] .map-workspace,body[data-theme="tron"] .live-trace-workspace{border:1px solid var(--border);border-radius:3px;background:linear-gradient(145deg,rgba(15,29,35,.98),rgba(8,17,22,.98));box-shadow:0 12px 30px rgba(0,0,0,.28),inset 0 1px rgba(255,255,255,.025)}
body[data-theme="tron"] .panel-heading{padding-bottom:9px;border-bottom:1px solid rgba(76,232,207,.2)}
body[data-theme="tron"] h2,body[data-theme="tron"] h3{font-family:"IBM Plex Mono","Cascadia Code",ui-monospace,monospace;color:var(--text)}
body[data-theme="tron"] button{min-height:32px;border-radius:2px;font:10px "IBM Plex Mono","Cascadia Code",ui-monospace,monospace;text-transform:uppercase;letter-spacing:0}
body[data-theme="tron"] button:hover{border-color:var(--accent);background:var(--accent-dim);color:var(--accent);box-shadow:0 0 14px rgba(76,232,207,.12);transform:none}
body[data-theme="tron"] input,body[data-theme="tron"] select,body[data-theme="tron"] textarea{border-radius:2px;background-color:var(--input-bg);font:11px "IBM Plex Mono","Cascadia Code",ui-monospace,monospace}
body[data-theme="tron"] input:focus,body[data-theme="tron"] select:focus,body[data-theme="tron"] textarea:focus{border-color:var(--accent);box-shadow:0 0 0 2px rgba(76,232,207,.12)}
body[data-theme="tron"] .connection-layout{width:min(100%,900px)}
body[data-theme="tron"] .connection-card{padding:18px;border-top:2px solid var(--accent)}
body[data-theme="tron"] .messages-layout{gap:10px}
body[data-theme="tron"] .conversation-rail,body[data-theme="tron"] .chat-panel{border-radius:3px}
body[data-theme="tron"] .conversation-target{border-radius:2px;background:#0b171d}
body[data-theme="tron"] .conversation-target.active{border-color:var(--accent);background:var(--accent-dim);box-shadow:inset 2px 0 var(--accent)}
body[data-theme="tron"] .chat-header{border-color:rgba(76,232,207,.25)}
body[data-theme="tron"] #node-chat-history,body[data-theme="tron"] #channel-chat-history{border-color:var(--border);border-radius:2px;background:var(--log-bg)}
body[data-theme="tron"] .chat-message{border-radius:2px;background:#101f25}
body[data-theme="tron"] .chat-message.outgoing{border-color:#28695f;background:#10312d}
body[data-theme="tron"] .chat-message.incoming{border-left:2px solid #e8b968}
body[data-theme="tron"] .analyzer-toolbar{border-color:var(--border);background:linear-gradient(90deg,#10221f,#0b151b)}
body[data-theme="tron"] .analyzer-table th{background:#10211f;color:var(--accent)}
body[data-theme="tron"] .analyzer-table td{border-color:rgba(76,232,207,.12)}
body[data-theme="tron"] .analyzer-table tr:hover td{background:var(--accent-dim)}
body[data-theme="tron"] .analyzer-stat{background:#0b171d}
body[data-theme="tron"] .analyzer-stat strong{color:var(--accent)}
body[data-theme="tron"] .settings-tabs{border-color:var(--border)}
body[data-theme="tron"] .settings-tab[aria-pressed="true"]{border-bottom-color:var(--accent);color:var(--accent)}
body[data-theme="tron"] .settings-item{border-radius:2px;background:rgba(14,29,35,.88)}
body[data-theme="tron"] .tron-mode-button{border-color:#47d9c4;background:#0c2928;color:#a1fff0}
body[data-theme="tron"] .console-dock .card{border-color:var(--accent);background:#081217}
body[data-theme="tron"] .header-status.connected{border-color:var(--accent);background:#123a35;color:var(--accent)}
body[data-theme="tron"] .packet-channel{color:#f0bd69}
@media(max-width:1050px){body[data-theme="tron"] .dashboard-header{grid-template-columns:minmax(0,1fr) auto;grid-template-areas:"brand console" "nav nav" "meta meta"}.dashboard-logo{width:40px;height:40px}}
@media(max-width:640px){body[data-theme="tron"] .dashboard-header{gap:10px;padding:10px}.dashboard-logo{width:36px;height:36px}body[data-theme="tron"] .header-meta{grid-template-columns:repeat(2,minmax(0,1fr))}body[data-theme="tron"] .page-view{width:calc(100% - 16px)}body[data-theme="tron"] .theme-control-row{grid-template-columns:minmax(0,1fr)}}
body[data-theme="tron"].tron-overview{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));grid-template-rows:auto minmax(300px,1.15fr) minmax(220px,.8fr);grid-template-areas:"header header header header header header header header header header header header" "connection connection connection nodes nodes nodes nodes nodes channels channels channels channels" "map map map map map map map map analyzer analyzer analyzer analyzer";gap:10px;width:100%;height:100vh;min-height:100vh;padding:10px;overflow:hidden}
html[data-device="desktop"] body[data-theme="tron"].tron-overview{height:120vh;min-height:120vh}
html[data-device="desktop"] #livemap-frame,html[data-device="desktop"] #owrx-frame{height:98vh!important;min-height:680px!important}
html[data-device="desktop"] #lm-chatter-list,html[data-device="desktop"] #lm-mynodes-list,html[data-device="desktop"] #lm-unfollowed-grid{max-height:94vh!important}
html[data-device="desktop"] #lm-pane-neighbors>div:last-child{max-height:92vh!important;height:92vh!important}
html[data-device="desktop"] .page-view:not([hidden]){min-height:calc(120vh - 56px)}
body[data-theme="tron"].tron-overview .dashboard-header{grid-area:header;width:100%;margin:0}
body[data-theme="tron"].tron-overview #nodes-view{grid-area:nodes}
body[data-theme="tron"].tron-overview #channels-view{grid-area:channels}
body[data-theme="tron"].tron-overview #map-view{grid-area:map}
body[data-theme="tron"].tron-overview #analyzer-view{grid-area:analyzer}
body[data-theme="tron"].tron-overview #nodes-view,body[data-theme="tron"].tron-overview #channels-view,body[data-theme="tron"].tron-overview #map-view,body[data-theme="tron"].tron-overview #analyzer-view{display:flex!important;width:auto;min-width:0;min-height:0;height:auto;margin:0;padding:0;overflow:hidden}
body[data-theme="tron"].tron-overview #nodes-view .messages-layout{grid-template-columns:minmax(260px,360px) minmax(0,1fr);width:100%;height:100%;min-height:0;gap:8px}
body[data-theme="tron"].tron-overview #channels-view .messages-layout{grid-template-columns:minmax(260px,360px) minmax(0,1fr);width:100%;height:100%;min-height:0;gap:8px}
body[data-theme="tron"].tron-overview #nodes-view .conversation-rail,body[data-theme="tron"].tron-overview #channels-view .conversation-rail,body[data-theme="tron"].tron-overview #nodes-view .chat-panel,body[data-theme="tron"].tron-overview #channels-view .chat-panel{min-width:0;min-height:0;height:100%;margin:0;overflow:hidden}
body[data-theme="tron"].tron-overview #node-chat-history,body[data-theme="tron"].tron-overview #channel-chat-history{min-height:0}
body[data-theme="tron"].tron-overview #map-view .map-layout{flex:1;min-height:0;grid-template-columns:minmax(260px,360px) minmax(0,1fr);gap:8px}
body[data-theme="tron"].tron-overview #map-view .map-rail{min-width:0;min-height:0;overflow:visible;padding:12px}
body[data-theme="tron"].tron-overview #map-view .map-rail-summary{display:none}
body[data-theme="tron"].tron-overview #map-view .map-peer-filters{gap:5px;margin-bottom:6px}
body[data-theme="tron"].tron-overview #map-view .map-peer-filters label{font-size:9px}
body[data-theme="tron"].tron-overview #map-view .map-peer-filters select,body[data-theme="tron"].tron-overview #map-view .map-peer-filters input{min-height:28px;padding:4px 16px 4px 6px;font-size:9px}
body[data-theme="tron"].tron-overview #map-view #map-node-list{width:310px;min-width:310px;flex:none;min-height:0;overflow:visible;border:0;border-radius:0;background:transparent;box-sizing:border-box}
body[data-theme="tron"].tron-overview #map-view #map-node-list>*{width:100%;box-sizing:border-box}
body[data-theme="tron"].tron-overview #map-view #map-node-list:has(>.map-empty){flex:none;width:310px;min-width:310px;height:auto;max-height:none;overflow:visible;padding:0}
body[data-theme="tron"].tron-overview #map-view #map-node-list>.map-empty{width:310px;height:76px;min-width:310px;max-width:none;box-sizing:border-box;margin:0;justify-self:start}
body[data-theme="tron"].tron-overview #map-view .map-peer-target{min-height:32px;padding:5px 7px;font-size:10px}
body[data-theme="tron"].tron-overview #map-view .map-surface{min-height:0}
body[data-theme="tron"] #map-view #map-node-list{display:grid;grid-template-columns:minmax(0,1fr);grid-auto-rows:max-content;align-content:start;gap:6px;padding:6px;box-sizing:border-box}
body[data-theme="tron"] #map-view #map-node-list:has(>.map-empty){height:auto;max-height:none;overflow:visible;padding:0}
body[data-theme="tron"] #map-view .map-node-row{padding:0;border:0;gap:0}
body[data-theme="tron"] #map-view .map-node-row-main{width:100%;gap:0;align-items:stretch;border:1px solid var(--border);border-radius:2px;background:#0b171d;box-sizing:border-box}
body[data-theme="tron"] #map-view .map-node-row-main:hover{border-color:var(--accent);background:var(--accent-dim)}
body[data-theme="tron"] #map-view .map-peer-target{width:100%;min-width:0;padding:9px}
body[data-theme="tron"] #map-view .map-node-row .favorite-toggle{align-self:center;margin-right:6px}
body[data-theme="tron"] #map-view .peer-inline-detail{margin:6px 0 0}
body[data-theme="tron"].tron-overview #map-view #map-canvas{min-height:0}
body[data-theme="tron"].tron-overview .analyzer-shell{grid-template-columns:minmax(0,1fr);grid-template-rows:repeat(2,minmax(0,1fr));height:100%;min-height:0;gap:8px}
body[data-theme="tron"].tron-overview .analyzer-main,body[data-theme="tron"].tron-overview .analyzer-side{min-width:0;min-height:0;overflow:hidden}
body[data-theme="tron"].tron-overview .analyzer-main{display:flex;flex-direction:column}
body[data-theme="tron"].tron-overview .analyzer-toolbar{flex:none;padding:7px 9px}
body[data-theme="tron"].tron-overview .analyzer-toolbar p{display:none}
body[data-theme="tron"].tron-overview .analyzer-table-wrap{flex:1;min-height:0;overflow:hidden}
body[data-theme="tron"].tron-overview .analyzer-table{min-width:0;table-layout:fixed}
body[data-theme="tron"].tron-overview .analyzer-table th,body[data-theme="tron"].tron-overview .analyzer-table td{padding:4px 5px;overflow:hidden;font-size:8px;text-overflow:ellipsis}
body[data-theme="tron"].tron-overview #analyzer-packet-list>tr:nth-child(n+6){display:none}
body[data-theme="tron"].tron-overview .analyzer-side>.analyzer-side-section:first-child{display:flex;flex:1;flex-direction:column;min-height:0}
body[data-theme="tron"].tron-overview .analyzer-radio-status{flex:1;align-content:space-between}
body[data-theme="tron"].tron-overview .view-panel[hidden]{display:none!important}
body[data-theme="tron"].tron-overview .view-panel:not([hidden]){animation:tron-panel-arrive .32s ease-out both}
@keyframes tron-panel-arrive{from{opacity:0;transform:translateY(5px)}to{opacity:1;transform:translateY(0)}}
.tron-panel-bar,.tron-resize,#tron-layout-tray{display:none}
body[data-theme="tron"].tron-overview{grid-template-areas:none;grid-template-rows:auto repeat(12,minmax(0,1fr));grid-auto-rows:minmax(0,1fr);grid-auto-flow:row dense}
body[data-theme="tron"].tron-overview .dashboard-header{grid-area:auto;grid-column:1/-1;grid-row:1;order:-1}
body[data-theme="tron"].tron-overview main.view-panel{grid-area:auto;position:relative;flex-direction:column!important}
body[data-theme="tron"].tron-overview main.view-panel.tron-hidden:is(#nodes-view,#channels-view,#map-view,#analyzer-view){display:none!important}
body[data-theme="tron"].tron-overview main.view-panel.tron-dragging{opacity:.65;z-index:50;outline:1px dashed var(--accent);outline-offset:-1px}
body[data-theme="tron"].tron-overview main.view-panel>.messages-layout,body[data-theme="tron"].tron-overview main.view-panel>.analyzer-shell,body[data-theme="tron"].tron-overview main.view-panel>.map-layout{flex:1 1 0!important;height:auto!important;min-height:0!important}
body[data-theme="tron"].tron-overview .tron-panel-bar{display:flex;flex:none;align-items:center;gap:6px;height:22px;padding:0 4px 0 8px;background:var(--panel-raised);border-bottom:1px solid var(--border);color:var(--muted);font-size:9px;letter-spacing:.12em;text-transform:uppercase;cursor:grab;touch-action:none;user-select:none}
body[data-theme="tron"].tron-overview .tron-panel-bar:active{cursor:grabbing}
body[data-theme="tron"].tron-overview .tron-panel-bar .tron-grip{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
body[data-theme="tron"].tron-overview .tron-panel-bar button{min-height:0;width:20px;height:18px;padding:0;line-height:1;font-size:12px;cursor:pointer}
body[data-theme="tron"].tron-overview .tron-resize{display:block;position:absolute;right:0;bottom:0;width:16px;height:16px;z-index:5;cursor:nwse-resize;touch-action:none;background:linear-gradient(135deg,transparent 50%,var(--accent) 50%,var(--accent) 58%,transparent 58%,transparent 72%,var(--accent) 72%,var(--accent) 80%,transparent 80%)}
body[data-theme="tron"].tron-overview #tron-layout-tray{display:flex;position:fixed;left:12px;bottom:12px;z-index:800;align-items:center;gap:6px;padding:5px 8px;background:var(--panel-bg);border:1px solid var(--border);border-radius:6px;font-size:9px;letter-spacing:.1em;text-transform:uppercase;color:var(--muted)}
body[data-theme="tron"].tron-overview #tron-layout-tray button{min-height:0;padding:3px 8px;font-size:9px;cursor:pointer}
body[data-theme="tron"].tron-overview #tron-layout-tray button[aria-pressed="false"]{opacity:.5;text-decoration:line-through}
@media(max-width:1050px){body[data-theme="tron"].tron-overview{height:auto;min-height:100vh;overflow:auto;grid-template-columns:repeat(2,minmax(0,1fr));grid-template-rows:auto repeat(4,minmax(320px,auto));grid-template-areas:"header header" "connection nodes" "channels channels" "map map" "analyzer analyzer"}body[data-theme="tron"].tron-overview:has(#nodes-view:not([hidden])){height:auto;overflow:auto}body[data-theme="tron"].tron-overview #channels-view .messages-layout{grid-template-columns:minmax(150px,38%) minmax(0,1fr)}}
@media(max-width:900px){body[data-theme="tron"].tron-overview #map-view .map-layout{grid-template-columns:minmax(0,1fr);grid-template-rows:minmax(150px,.72fr) minmax(180px,1.28fr)}}
@media(max-width:640px){body[data-theme="tron"].tron-overview{grid-template-columns:minmax(0,1fr);grid-template-rows:auto repeat(4,minmax(300px,auto));grid-template-areas:"header" "nodes" "channels" "map" "analyzer";padding:8px}body[data-theme="tron"].tron-overview .analyzer-shell{grid-template-columns:minmax(0,1fr);grid-template-rows:repeat(2,minmax(150px,1fr));height:100%}body[data-theme="tron"].tron-overview #nodes-view .messages-layout,body[data-theme="tron"].tron-overview #channels-view .messages-layout{grid-template-columns:minmax(0,1fr);grid-template-rows:minmax(110px,.38fr) minmax(0,1fr)}body[data-theme="tron"].tron-overview #nodes-view .conversation-rail,body[data-theme="tron"].tron-overview #channels-view .conversation-rail{max-height:none}}
.tron-quick-tabs{display:none}
body[data-theme="tron"]{--page-bg:#000;--panel-bg:rgba(0,0,0,.62);--panel-raised:rgba(0,10,16,.58);--accent:#00d8ff;--accent-dim:rgba(0,92,122,.24);--border:rgba(0,190,235,.45);--input-bg:rgba(0,0,0,.76);--input-border:rgba(0,190,235,.55);--log-bg:rgba(0,0,0,.75);background-color:#000;background-image:linear-gradient(rgba(0,190,235,.018) 1px,transparent 1px),linear-gradient(90deg,rgba(0,190,235,.018) 1px,transparent 1px);background-size:32px 32px}
body[data-theme="tron"] .dashboard-header{display:flex;flex-wrap:wrap;align-items:center;justify-content:flex-start;gap:3px 8px;min-height:0;margin:0 0 8px;padding:4px 10px;border:0;border-bottom:1px solid rgba(0,190,235,.45);border-radius:0;background:rgba(0,0,0,.82);box-shadow:none;backdrop-filter:blur(5px)}
body[data-theme="tron"] .brand-lockup{display:none}
body[data-theme="tron"] .top-nav{display:none;order:2;flex:0 1 auto;min-width:0;flex-wrap:nowrap;gap:1px;overflow-x:auto}
body[data-theme="tron"] .nav-tab{flex:none;min-height:25px;padding:3px 6px;border-radius:1px;font-size:9px}
body[data-theme="tron"] .nav-tab[data-view="settings"],body[data-theme="tron"] .nav-tab[data-view="device-settings"]{display:none}
body[data-theme="tron"] .nav-tab:hover,body[data-theme="tron"] .nav-tab[aria-pressed="true"]{border-color:#00d8ff;background:rgba(0,105,140,.2);color:#4be7ff;box-shadow:none}
body[data-theme="tron"] .header-meta{order:1;flex:1 1 440px;display:flex;align-items:center;justify-content:flex-end;gap:0;width:auto;max-width:none;min-width:0;border:0;background:transparent;overflow:visible}
body[data-theme="tron"] .header-meta-item{display:flex;flex:0 1 auto;flex-direction:row;align-items:center;gap:5px;min-width:0;min-height:24px;padding:2px 8px;border:0;border-left:1px solid rgba(0,190,235,.3);background:transparent}
body[data-theme="tron"] .header-meta-item.weather-widget{min-width:0}
body[data-theme="tron"] .header-label{display:inline;margin:0;color:#70a8bc;font-size:8px;font-weight:600;letter-spacing:0}
body[data-theme="tron"] .header-metric{font-size:10px;color:#d4f4fa}
body[data-theme="tron"] .header-status{padding:2px 5px;border:0;background:transparent;color:#d4f4fa;font-size:9px}
body[data-theme="tron"] .header-status.connected{color:#72ffcb}
body[data-theme="tron"] .weather-current{gap:4px}
body[data-theme="tron"] .weather-icon{width:18px;height:18px}
body[data-theme="tron"] .weather-icon svg{width:16px;height:16px}
body[data-theme="tron"] .weather-current strong{font-size:10px}
body[data-theme="tron"] .weather-current span:not(.weather-icon){font-size:9px}
body[data-theme="tron"] .weather-place{max-width:110px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
body[data-theme="tron"] .tron-quick-tabs{order:3;display:flex;flex:none;align-items:center;gap:3px}
body[data-theme="tron"] .tron-quick-tabs button,body[data-theme="tron"] .console-toggle{position:static;min-height:25px;padding:3px 7px;border:1px solid rgba(0,190,235,.42);border-radius:1px;background:rgba(0,45,62,.28);color:#78ddf4;font:9px "IBM Plex Mono","Cascadia Code",ui-monospace,monospace}
body[data-theme="tron"] .console-toggle{order:4;align-self:center;border-color:rgba(0,216,255,.62);color:#4be7ff}
body[data-theme="tron"] .console-toggle:hover,body[data-theme="tron"] .tron-quick-tabs button:hover{border-color:#00d8ff;background:rgba(0,105,140,.2);color:#fff;box-shadow:none}
body[data-theme="tron"] .card,body[data-theme="tron"] .analyzer-main,body[data-theme="tron"] .analyzer-side,body[data-theme="tron"] .map-workspace,body[data-theme="tron"] .live-trace-workspace,body[data-theme="tron"] .settings-item{border-color:rgba(0,170,215,.35);border-radius:2px;background:rgba(0,5,9,.58);box-shadow:none;backdrop-filter:blur(3px)}
body[data-theme="tron"] .panel-heading,body[data-theme="tron"] .chat-header{border-color:rgba(0,190,235,.25)}
body[data-theme="tron"] .conversation-target,body[data-theme="tron"] .analyzer-stat,body[data-theme="tron"] .analyzer-table th{background:rgba(0,18,26,.56)}
body[data-theme="tron"] .chat-message,body[data-theme="tron"] .chat-message.outgoing{background:rgba(0,35,48,.48)}
body[data-theme="tron"] .chat-message.outgoing{background:none;border:0}
body[data-theme="tron"] .chat-message.incoming{background:none;border:0}
body[data-theme="tron"] .chat-message.incoming .chat-bubble{border-left:2px solid #e8b968;border-radius:12px 12px 12px 2px;background:rgba(0,35,48,.48)}
body[data-theme="tron"] .chat-message.outgoing .chat-bubble{background:rgba(0,60,70,.55)}
body[data-theme="tron"] .chat-message.incoming{border-left-color:#f1bc69}
body[data-theme="tron"] .analyzer-toolbar{background:rgba(0,15,22,.5)}
body[data-theme="tron"] .analyzer-table tr:hover td{background:rgba(0,90,120,.18)}
body[data-theme="tron"] .settings-tabs{background:transparent}
body[data-theme="tron"] .tron-mode-button{background:rgba(0,80,100,.28)}
body[data-theme="tron"].tron-overview{background-color:#000}
.incoming-adverts{display:flex;flex:0 0 auto;width:min(33%,300px);flex-direction:row;align-items:center;gap:8px;min-width:180px;max-width:33%;height:30px;overflow:hidden;padding:2px 6px;border-left:2px solid var(--accent);background:transparent}
#incoming-adverts-panel{width:min(38%,420px);max-width:38%;height:30px;align-items:stretch;padding:2px 6px}
#incoming-adverts-panel .incoming-adverts-heading{flex-direction:row;align-items:center;gap:4px}
#incoming-adverts-panel .incoming-adverts-list{align-self:stretch;overflow-x:auto;overflow-y:hidden;-webkit-mask-image:linear-gradient(90deg,#000 85%,transparent);mask-image:linear-gradient(90deg,#000 85%,transparent)}
#incoming-adverts-panel .incoming-advert-group{height:100%;min-width:max-content;flex-direction:row;align-items:center;gap:6px;padding-bottom:0}
#incoming-adverts-panel .incoming-advert-row{width:auto;min-height:12px;justify-content:flex-start}
#incoming-adverts-panel .incoming-advert-name{max-width:100px}
#incoming-adverts-panel .incoming-advert-meta{font-size:9px}
.incoming-adverts[hidden],#music-controls[hidden]{display:none!important}
.music-volume-slider{flex:1;min-width:50px;max-width:120px}.incoming-adverts .music-play-button{flex:none;padding:1px 8px;font-size:10px}
.incoming-adverts-heading{display:flex;flex:none;flex-direction:column;align-items:flex-start;gap:1px;margin:0}
.incoming-adverts-heading h3{margin:0;color:var(--muted);font-size:8px;font-weight:700;text-transform:uppercase;white-space:nowrap}
.incoming-adverts-count{color:var(--muted);font:8px ui-monospace,monospace}
.incoming-adverts-list{position:relative;display:block;flex:1;align-self:stretch;min-width:0;overflow-x:hidden;overflow-y:auto;scrollbar-width:none;overscroll-behavior:contain;-webkit-mask-image:linear-gradient(180deg,transparent,#000 18%,#000 82%,transparent);mask-image:linear-gradient(180deg,transparent,#000 18%,#000 82%,transparent)}
.incoming-advert-empty{margin:0;color:var(--muted);font-size:8px;line-height:1.3}
.incoming-advert-track{display:block}
.incoming-advert-group{display:flex;flex-direction:column;gap:1px;padding-bottom:6px}
.incoming-advert-row{display:flex;align-items:center;justify-content:flex-start;gap:6px;width:fit-content;max-width:100%;min-width:0;min-height:11px;padding:0 4px;border-left:1px solid var(--border);background:transparent}
.incoming-advert-name{min-width:0;overflow:hidden;color:var(--text);font:9px ui-monospace,monospace;text-overflow:ellipsis;white-space:nowrap}
.incoming-advert-meta{flex:none;color:var(--muted);font:8px ui-monospace,monospace;white-space:nowrap}
body[data-theme="tron"] .incoming-adverts-list::-webkit-scrollbar,.incoming-adverts-list::-webkit-scrollbar{display:none}
body[data-theme="tron"] .incoming-adverts{flex:0 0 auto;width:min(33%,300px);min-width:0;max-width:33%;height:30px;border-left-color:#00d8ff;background:rgba(0,0,0,.45)}
body[data-theme="tron"] #incoming-adverts-panel{width:min(38%,420px);max-width:38%;height:30px}
body[data-theme="tron"] .incoming-adverts-heading h3{color:#58dff7;font:600 9px "IBM Plex Mono","Cascadia Code",ui-monospace,monospace}
body[data-theme="tron"] .incoming-adverts-count{font-size:9px}
body[data-theme="tron"] .incoming-advert-empty{font:9px/1.3 ui-monospace,monospace}
body[data-theme="tron"] .incoming-advert-row{border-left:2px solid rgba(0,190,235,.52);background:rgba(0,30,42,.36)}
body[data-theme="tron"] .incoming-advert-name{font-size:10px}
body[data-theme="tron"] .incoming-advert-meta{color:#75b4c8;font-size:9px}
#toast-stack{position:fixed;top:70px;right:16px;z-index:1100;display:flex;flex-direction:column;gap:8px;width:min(320px,calc(100vw - 32px));pointer-events:none}
.toast{padding:9px 12px;background:var(--panel-raised,var(--panel-bg));color:var(--text);border:1px solid var(--accent);border-left-width:4px;border-radius:6px;box-shadow:0 6px 24px rgba(0,0,0,.4);font-size:12px;line-height:1.35;opacity:0;transform:translateX(16px);transition:opacity .25s ease,transform .25s ease}
.toast.clickable{pointer-events:auto;cursor:pointer}
.toast.clickable:hover{filter:brightness(1.15)}
.toast.show{opacity:1;transform:translateX(0)}
.toast strong{display:block;margin-bottom:2px;color:var(--accent);font-size:10px;letter-spacing:.08em;text-transform:uppercase}
.toast span{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.noise-floor{display:flex;flex:1 1 160px;align-items:center;gap:8px;min-width:140px;max-width:320px;height:30px;overflow:hidden;padding:2px 6px;border-left:2px solid var(--accent);background:transparent}
.noise-floor-heading{display:flex;flex:none;flex-direction:column;align-items:flex-start;gap:1px}
.noise-floor-heading h3{margin:0;color:var(--muted);font-size:8px;font-weight:700;text-transform:uppercase;white-space:nowrap}
.noise-floor-value{color:var(--accent);font:9px ui-monospace,monospace;white-space:nowrap}
.cpu-temp{display:flex;flex:none;flex-direction:column;align-items:flex-end;gap:1px}
.cpu-temp h3{margin:0;color:var(--muted);font-size:8px;font-weight:700;text-transform:uppercase}
.noise-floor-canvas{flex:1;min-width:0;width:100%;height:26px;display:block}
body[data-theme="tron"] .noise-floor{border-left-color:#00d8ff;background:rgba(0,0,0,.45)}
body[data-theme="tron"] .noise-floor-heading h3{color:#58dff7;font:600 9px "IBM Plex Mono","Cascadia Code",ui-monospace,monospace}
@media(max-width:720px){.noise-floor{flex-basis:100%;max-width:none}}
.incoming-advert-new{animation:advert-arrival .24s ease-out}
@keyframes advert-arrival{from{opacity:0;transform:translateX(-5px)}to{opacity:1;transform:translateX(0)}}
body[data-theme="tron"] .analyzer-stat-grid{display:none}
body[data-theme="tron"] .analyzer-side>.analyzer-side-section:nth-child(2){display:none}
body[data-theme="tron"] .analyzer-side>.analyzer-side-section:last-child{display:none}
body[data-theme="tron"].tron-overview .analyzer-side{overflow:hidden}
body[data-theme="tron"].tron-overview .analyzer-side-section{padding:6px 8px}
body[data-theme="tron"].tron-overview .analyzer-side h3{margin:0 0 4px;font-size:9px}
body[data-theme="tron"].tron-overview .analyzer-radio-status{grid-template-columns:repeat(3,minmax(0,1fr));align-content:start;gap:3px 7px;margin-top:3px}
body[data-theme="tron"].tron-overview .analyzer-radio-state,body[data-theme="tron"].tron-overview .analyzer-radio-updated{grid-column:1/-1;margin:0;font-size:8px;line-height:1.2}
body[data-theme="tron"].tron-overview .analyzer-radio-group{min-width:0}
body[data-theme="tron"].tron-overview .analyzer-radio-group h4{margin:0 0 2px;font-size:8px}
body[data-theme="tron"].tron-overview .analyzer-radio-list{grid-template-columns:minmax(0,1fr) auto;gap:1px 3px}
body[data-theme="tron"].tron-overview .analyzer-radio-list dt,body[data-theme="tron"].tron-overview .analyzer-radio-list dd{overflow:hidden;font:8px/1.15 ui-monospace,monospace;text-overflow:ellipsis;white-space:nowrap}
@media(max-width:1050px){body[data-theme="tron"] .dashboard-header{gap:4px 6px}body[data-theme="tron"] .header-meta{flex-basis:100%;order:1;justify-content:space-between}body[data-theme="tron"] .top-nav{order:2;flex:1 1 auto}body[data-theme="tron"] .tron-quick-tabs{order:3;margin-left:auto}body[data-theme="tron"] .console-toggle{order:4}}
@media(max-width:720px){.incoming-adverts{flex-basis:100%;max-width:none;height:30px}#incoming-adverts-panel{width:100%;max-width:none;height:30px}}
@media(max-width:640px){body[data-theme="tron"] .dashboard-header{gap:4px;padding:4px 6px}body[data-theme="tron"] .incoming-adverts{order:0;flex-basis:100%;max-width:none;height:30px}body[data-theme="tron"] #incoming-adverts-panel{width:100%;max-width:none;height:30px}body[data-theme="tron"] .header-meta{flex-wrap:wrap;justify-content:flex-start;gap:0}body[data-theme="tron"] .header-meta-item{padding:2px 5px}body[data-theme="tron"] .top-nav{flex-basis:100%;order:2}body[data-theme="tron"] .tron-quick-tabs{order:3;margin-left:0}body[data-theme="tron"] .console-toggle{order:4}}
.tron-settings-back{display:none}
body[data-theme="tron"] #settings-view .tron-settings-back{display:inline-flex;align-self:flex-start;min-height:28px;margin:0 0 8px;padding:4px 8px;border:1px solid rgba(0,190,235,.42);border-radius:1px;background:rgba(0,45,62,.28);color:#78ddf4;font:9px "IBM Plex Mono","Cascadia Code",ui-monospace,monospace}
.add-btn{margin-left:8px;padding:3px 9px;border:1px solid var(--accent);border-radius:6px;background:var(--accent-dim);color:var(--accent);font:600 11px inherit;cursor:pointer;white-space:nowrap}
.rail-capacity{display:block;margin:2px 0 0;color:var(--muted);font:11px ui-monospace,monospace}
.rail-capacity[data-full="true"]{color:var(--danger)}
.panel-heading .heading-tools{display:flex;align-items:center;gap:4px}
#add-dialog{width:min(420px,94vw);padding:16px;border:1px solid var(--border);border-radius:10px;background:var(--panel-bg);color:var(--text)}
#add-dialog::backdrop{background:rgba(0,0,0,.6)}
#add-dialog h3{margin:0 0 4px;font-size:16px}
#add-dialog textarea{width:100%;min-height:70px}
#add-dialog .add-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:12px}
#add-dialog .add-note{margin:6px 0 0;color:var(--muted);font-size:11px}
#add-dialog .add-status{min-height:1.3em;margin-top:8px;font-size:12px;word-break:break-all}
#add-dialog .add-status[data-state="error"]{color:var(--danger)}
#add-dialog .add-status[data-state="success"]{color:var(--accent)}
html[data-device="mobile"] body,html[data-device="tablet"] body{-webkit-text-size-adjust:100%;-webkit-tap-highlight-color:transparent;padding-left:max(8px,env(safe-area-inset-left));padding-right:max(8px,env(safe-area-inset-right));padding-bottom:max(8px,env(safe-area-inset-bottom))}
html[data-device="mobile"] input,html[data-device="mobile"] select,html[data-device="mobile"] textarea{font-size:16px}
html[data-device="mobile"] button,html[data-device="mobile"] select,html[data-device="mobile"] input:not([type=checkbox]):not([type=radio]){min-height:44px}
html[data-device="mobile"] .nav-tab{min-height:44px;padding:0 14px}
html[data-device="mobile"] .top-nav{overflow-x:auto;-webkit-overflow-scrolling:touch;scrollbar-width:none}
html[data-device="mobile"] .dashboard-header{position:static}
html[data-device="mobile"] .header-meta{gap:8px}
html[data-device="mobile"] #nodes-view .messages-layout,html[data-device="mobile"] #channels-view .messages-layout{display:flex;flex-direction:column;height:auto;overflow:visible}
html[data-device="mobile"] #nodes-view .conversation-rail,html[data-device="mobile"] #channels-view .conversation-rail{flex:none;max-height:70dvh;min-height:180px}
html[data-device="mobile"] #nodes-view .chat-panel,html[data-device="mobile"] #channels-view .chat-panel{flex:none;min-height:60dvh;max-height:none;overflow:visible}
html[data-device="mobile"] .conversation-target-list{grid-auto-rows:max-content;min-height:120px;overflow-y:auto;-webkit-overflow-scrolling:touch}
html[data-device="mobile"] .chat-panel form{position:sticky;bottom:0;padding:8px 0;background:var(--panel-bg)}
html[data-device="mobile"] .map-layout{grid-template-columns:minmax(0,1fr)!important}
html[data-device="mobile"] #map-canvas{height:55dvh;min-height:300px}
html[data-device="mobile"] .map-rail{max-height:none;min-height:0}
html[data-device="mobile"] #map-node-list{max-height:32dvh;overflow-y:auto}
html[data-device="mobile"] .leaflet-control-zoom a{width:40px;height:40px;line-height:40px;font-size:20px}
html[data-device="mobile"] .console-dock{max-height:50dvh}
html[data-device="mobile"] #add-dialog{width:calc(100vw - 20px);max-height:90dvh;overflow:auto}
html[data-device="mobile"] .analyzer-table-wrap,html[data-device="mobile"] .analyzer-main{overflow-x:auto}
html[data-device="tablet"] .conversation-rail{min-height:300px}
html[data-device="tablet"] button,html[data-device="tablet"] select{min-height:40px}
html[data-device="tablet"] input,html[data-device="tablet"] select,html[data-device="tablet"] textarea{font-size:16px}
html[data-device="mobile"] body{height:auto;min-height:100vh;min-height:100dvh;overflow-x:hidden;overflow-y:auto;padding-top:max(8px,env(safe-area-inset-top))}
html[data-device="mobile"] body:has(#nodes-view:not([hidden])){height:auto;min-height:100vh;min-height:100dvh;overflow-x:hidden;overflow-y:auto}
/* A backdrop filter makes the header the containing block for fixed navigation. */
html[data-device="mobile"] body[data-theme="tron"] .dashboard-header,html[data-device="tablet"] body[data-theme="tron"] .dashboard-header{-webkit-backdrop-filter:none;backdrop-filter:none}
html[data-device="mobile"] body,html[data-device="tablet"] body{padding-bottom:calc(112px + env(safe-area-inset-bottom))}
html[data-device="mobile"] .top-nav,html[data-device="tablet"] .top-nav,html[data-device="mobile"] body[data-theme="tron"] .top-nav,html[data-device="tablet"] body[data-theme="tron"] .top-nav{position:fixed;inset:auto 0 0;z-index:1100;display:grid;width:100%;min-width:0;grid-template-columns:repeat(3,minmax(0,1fr));gap:4px;padding:6px 8px calc(6px + env(safe-area-inset-bottom));border-top:1px solid var(--border);background:var(--panel-bg);box-shadow:0 -6px 18px rgba(0,0,0,.3);overflow:visible}
html[data-device="mobile"] .nav-tab,html[data-device="tablet"] .nav-tab,html[data-device="mobile"] body[data-theme="tron"] .nav-tab,html[data-device="tablet"] body[data-theme="tron"] .nav-tab{display:inline-flex;width:100%;min-width:0;min-height:44px;padding:4px;justify-content:center;text-align:center;white-space:normal;line-height:1.2}
html[data-device="mobile"] body[data-theme="tron"] .nav-tab[data-view="settings"],html[data-device="mobile"] body[data-theme="tron"] .nav-tab[data-view="device-settings"],html[data-device="tablet"] body[data-theme="tron"] .nav-tab[data-view="settings"],html[data-device="tablet"] body[data-theme="tron"] .nav-tab[data-view="device-settings"]{display:inline-flex}
html[data-device="mobile"] .tron-quick-tabs,html[data-device="tablet"] .tron-quick-tabs,html[data-device="mobile"] #tron-layout-tray,html[data-device="tablet"] #tron-layout-tray{display:none!important}
html[data-device="mobile"] .top-nav{width:100%;min-width:0;flex:0 1 auto;flex-wrap:wrap;overflow:visible}
html[data-device="mobile"] .page-view{width:100%;flex:0 0 auto;min-height:0;padding:0 8px 8px}
html[data-device="mobile"] .page-view>*:last-child{flex:0 0 auto;min-height:0}
html[data-device="mobile"] #nodes-view .messages-layout,html[data-device="mobile"] #channels-view .messages-layout{flex:0 0 auto;min-height:0}
html[data-device="mobile"] #nodes-view .conversation-rail,html[data-device="mobile"] #channels-view .conversation-rail{max-height:70vh;max-height:70dvh}
html[data-device="mobile"] #nodes-view .chat-panel,html[data-device="mobile"] #channels-view .chat-panel{min-height:60vh;min-height:60dvh}
html[data-device="mobile"] #map-canvas{height:55vh;height:55dvh}
html[data-device="mobile"] #map-node-list{max-height:32vh;max-height:32dvh}
html[data-device="mobile"] .console-dock{max-height:50vh;max-height:50dvh}
html[data-device="mobile"] #add-dialog{max-height:90vh;max-height:90dvh}
@media(hover:none){.conversation-entry button,.map-node-row,.nav-tab{min-height:44px}}
.chat-message{cursor:default}
#msg-actions{position:fixed;inset:0;z-index:1200;display:none;align-items:flex-end;justify-content:center;background:rgba(0,0,0,.55)}
#msg-actions.open{display:flex}
#msg-actions .sheet{width:min(520px,100%);max-height:80dvh;overflow:auto;border:1px solid var(--border);border-radius:12px 12px 0 0;background:var(--panel-bg);padding-bottom:max(12px,env(safe-area-inset-bottom))}
@media(min-width:721px){#msg-actions{align-items:center}#msg-actions .sheet{border-radius:12px}}
#msg-actions .sheet-head{display:flex;align-items:center;gap:10px;padding:12px 14px;background:var(--panel-raised);font-weight:600}
#msg-actions .sheet-head button{min-width:0;padding:2px 8px;font-size:18px;line-height:1}
#msg-actions .sheet-preview{margin:10px 12px 0;padding:8px 10px;border-radius:8px;background:var(--input-bg);color:var(--muted);font-size:12px;overflow-wrap:anywhere;max-height:84px;overflow:hidden}
#msg-actions .sheet-action{display:flex;align-items:center;gap:12px;width:calc(100% - 16px);margin:8px;padding:13px 14px;border:1px solid var(--border);border-radius:10px;background:var(--panel-raised);color:var(--text);font-size:14px;text-align:left;cursor:pointer}
#msg-actions .sheet-action.danger{color:var(--danger)}
#msg-actions .sheet-action svg{width:20px;height:20px;flex:none;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
#msg-actions .sheet-action span{flex:1}
#msg-actions .sheet-paths{margin:8px 12px;padding:10px;border-radius:8px;background:var(--input-bg);font-size:12px;line-height:1.7}
#msg-actions .sheet-paths div{display:flex;justify-content:space-between;gap:12px}
#msg-actions .sheet-paths .muted{color:var(--muted);margin-top:6px;font-size:11px}
.map-search-overlay .map-peer-filters{display:block;margin:0}.map-search-overlay .search-input-row{display:flex;align-items:center;gap:6px;padding:4px}.map-search-overlay .search-input-row input{flex:1;min-width:0}
.map-search-overlay #map-node-list{display:none;margin-top:6px;max-height:min(50vh,360px);overflow-y:auto;grid-auto-rows:max-content;gap:6px;padding:6px;border:1px solid var(--border);border-radius:6px;background:var(--panel-bg,var(--log-bg))}
.map-search-overlay.open #map-node-list{display:grid}
body[data-theme="tron"] .map-search-overlay #map-node-list,body[data-theme="tron"].tron-overview #map-view .map-search-overlay #map-node-list{width:auto;min-width:0;flex:none;overflow-y:auto;overflow-x:hidden;background:rgba(0,18,26,.94);border:1px solid var(--border);border-radius:3px;padding:6px}
body[data-theme="tron"] .map-search-overlay .search-input-row{background:rgba(0,18,26,.94);border:1px solid var(--border)}
.map-search-overlay .add-btn{flex:none}
body[data-theme="tron"] #map-view .map-search-overlay:not(.open) #map-node-list{display:none}
#map-view .map-layout,body[data-theme="tron"].tron-overview #map-view .map-layout{grid-template-columns:minmax(0,1fr)!important}
#map-view .map-surface,#map-view #map-canvas{width:100%}

.mc-overlay{position:fixed;inset:0;z-index:9999;display:flex;flex-direction:column;background:#0e131b;color:#e6edf3;font-family:system-ui,-apple-system,sans-serif}
.mc-overlay *{box-sizing:border-box;text-transform:none;letter-spacing:normal}
.mc-overlay button{min-height:0;width:auto;padding:7px 14px;border-radius:6px;border:1px solid #2b3545;background:#1b2432;color:#e6edf3;font-size:13px;font-weight:500;cursor:pointer}
.mc-overlay button:hover:not(:disabled){border-color:#38bdf8;background:#223044}
.mc-overlay button:disabled{opacity:.45;cursor:not-allowed}
.mc-overlay input:not([type="checkbox"]),.mc-overlay select{width:100%;min-height:36px;padding:7px 11px;border-radius:6px;border:1px solid #2b3545;background:#0b1017;color:#e6edf3;font-size:13px;margin:0}
.mc-overlay input[type="checkbox"]{width:16px;height:16px;min-height:0;margin:0;accent-color:#38bdf8}
.mc-admin{display:flex;flex-direction:column;height:100%;width:100%;overflow:hidden}
@keyframes mcAdminSlide{0%{transform:translateX(-100%)}100%{transform:translateX(260%)}}
.mc-admin-notice{padding:8px 14px;font-size:12.5px;border-bottom:1px solid #263244;background:#111926;color:#d6e4ff;display:flex;flex-direction:column;gap:6px;transition:background .2s,color .2s}
.mc-admin-notice[hidden]{display:none}
.mc-admin-notice.is-busy{background:#102238;color:#7cc4ff;border-bottom-color:#1f4b7a}
.mc-admin-notice.is-ok{background:#0f291e;color:#5ce19e;border-bottom-color:#1f6f4a}
.mc-admin-notice.is-err{background:#2d1216;color:#ff8589;border-bottom-color:#7a262c}
.mc-admin-notice-row{display:flex;align-items:center;justify-content:space-between;gap:10px}
.mc-admin-notice-close{background:transparent;border:0;color:inherit;opacity:.75;cursor:pointer;padding:0 4px;font-size:14px;width:auto}
.mc-admin-prog{height:3px;width:100%;background:rgba(255,255,255,.1);border-radius:999px;overflow:hidden}
.mc-admin-prog-bar{height:100%;width:38%;background:#38bdf8;border-radius:999px;animation:mcAdminSlide 1.1s infinite ease-in-out}
.mc-admin-notice.is-ok .mc-admin-prog-bar{width:100%;background:#34d399;animation:none}
.mc-admin-notice.is-err .mc-admin-prog-bar{width:100%;background:#f87171;animation:none}
.mc-admin-top{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 18px;background:#141b26;border-bottom:1px solid #232d3d}
.mc-admin-title{display:flex;align-items:center;gap:12px}.mc-admin-title h3{margin:0;font-size:16px;font-weight:600}.mc-admin-title small{display:block;color:#8b9bb4;font-size:12px}
.mc-login-stage{flex:1;display:grid;place-items:center;padding:20px;overflow-y:auto}
.mc-login-card{width:min(360px,100%);display:flex;flex-direction:column;gap:14px;padding:26px 24px;border:1px solid #232d3d;border-radius:12px;background:#141b26;text-align:center;box-shadow:0 16px 40px #0008}
.mc-login-card h4{margin:0;font-size:17px;font-weight:600}.mc-login-card p{margin:0;color:#8b9bb4;font-size:12px;line-height:1.45}
.mc-login-card label{display:flex;align-items:center;justify-content:flex-start;gap:8px;font-size:13px;color:#c9d4e3;cursor:pointer}
.mc-login-card button{width:100%;padding:9px;background:#2563eb;border-color:#2563eb;color:#fff;font-weight:600}
.mc-admin-body{flex:1;min-height:0;overflow-y:auto;padding:16px;display:flex;flex-direction:column;gap:14px;max-width:760px;width:100%;margin:0 auto}
.mc-admin-body[hidden],.mc-cli-wrap[hidden],.mc-login-stage[hidden],.mc-tool-drawer[hidden],.mc-admin-nav[hidden]{display:none !important}
.mc-admin-banner{padding:10px 14px;border-radius:8px;background:rgba(56,189,248,.12);border:1px solid rgba(56,189,248,.35);color:#bae6fd;font-size:12px}
.mc-card{border:1px solid #232d3d;border-radius:10px;background:#141b26;overflow:hidden;flex:none}
.mc-card-hdr{display:flex;align-items:center;justify-content:space-between;padding:11px 14px;border-bottom:1px solid #232d3d;font-weight:600;font-size:14px}
.mc-card-btns{display:flex;gap:6px}.mc-card-btns button{padding:4px 10px;font-size:12px}
.mc-field{padding:11px 14px;border-bottom:1px solid #232d3d;display:flex;flex-direction:column;gap:6px}.mc-field:last-child{border-bottom:0}
.mc-field label{font-size:11px;color:#8b9bb4;font-weight:500}
.mc-tool{width:100% !important;display:flex;align-items:center;justify-content:space-between;padding:12px 14px !important;border:0 !important;border-bottom:1px solid #232d3d !important;background:transparent !important;text-align:left;border-radius:0 !important}
.mc-tool:last-of-type{border-bottom:0 !important}
.mc-tool:hover{background:#1a2332 !important}.mc-tool strong{display:block;font-size:13px;font-weight:600;color:#e6edf3}.mc-tool small{color:#8b9bb4;font-size:11px}
.mc-tool-drawer{padding:12px 14px;background:#0b1017;border-bottom:1px solid #232d3d;display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.mc-tool-drawer input,.mc-tool-drawer select{width:auto !important;flex:1;min-width:130px}
.mc-cli-wrap{flex:1;min-height:0;display:flex;flex-direction:column;background:#080c12}
.mc-cli-out{flex:1;min-height:0;overflow-y:auto;padding:14px 18px;margin:0;font:13px/1.5 ui-monospace,monospace;white-space:pre-wrap;color:#e6edf3}
.mc-cli-bar{position:relative;display:flex;gap:8px;padding:10px 16px;background:#141b26;border-top:1px solid #232d3d}
.mc-cli-bar .cli-ghost-wrap{position:relative;flex:1;display:flex;align-items:center}
.mc-cli-bar .cli-ghost{position:absolute;inset:0;display:flex;align-items:center;padding:0 12px;pointer-events:none;color:#64748b;font:13px ui-monospace,monospace;white-space:pre;overflow:hidden}
.mc-cli-bar input{position:relative;z-index:1;background:transparent !important;font:13px ui-monospace,monospace}
.mc-cli-bar .cli-suggest{position:absolute;left:16px;right:64px;bottom:calc(100% + 6px);top:auto;z-index:40;max-height:220px;overflow-y:auto;border:1px solid #2b3545;border-radius:8px;background:#141b26;box-shadow:0 12px 28px #000a;display:grid;gap:2px;padding:4px}
.mc-cli-bar .cli-suggest[hidden]{display:none !important}
.mc-cli-bar .cli-suggest button{display:flex;justify-content:space-between;align-items:center;width:100%;padding:7px 10px;border:1px solid transparent;background:transparent;font:12px ui-monospace,monospace}
.mc-cli-bar .cli-suggest button:hover,.mc-cli-bar .cli-suggest button.active{border-color:#38bdf8;background:rgba(56,189,248,.14);color:#38bdf8}
.mc-admin-nav{display:grid;grid-template-columns:repeat(3,1fr);border-top:1px solid #232d3d;background:#141b26}
.mc-admin-nav button{border:0 !important;border-radius:0 !important;padding:12px 8px !important;font-size:12px;color:#8b9bb4;background:transparent !important}
.mc-admin-nav button.active{color:#38bdf8 !important;border-top:2px solid #38bdf8 !important;font-weight:600}
#settings-view.page-view{width:calc(100% - 24px);max-width:none}
#settings-view .settings-layout{width:100%;max-width:none;grid-template-columns:minmax(0,1fr)}
#settings-view .settings-layout>.card{width:100%;max-width:none}

body[data-theme="tron"][data-tron-variant="tron2"]{--page-bg:#0b111a;--panel-bg:#111824;--panel-raised:#162030;--text:#f1f5f9;--muted:#7d8fa8;--accent:#2563eb;--accent-dim:rgba(37,99,235,.22);--border:#1e2a3b;--input-bg:#0d1420;--input-border:#26354a;--log-bg:#080d14;background-color:#0b111a;background-image:none;font:12px/1.45 "Inter","Segoe UI",system-ui,sans-serif}
body[data-theme="tron"][data-tron-variant="tron2"] .dashboard-header{border-bottom:1px solid #1e2a3b;background:#0e1520}
body[data-theme="tron"][data-tron-variant="tron2"] .incoming-adverts{border-left:2px solid #2563eb;border-radius:6px;background:#111824}
body[data-theme="tron"][data-tron-variant="tron2"] .incoming-adverts-heading h3{color:#60a5fa;font-family:"Inter","Segoe UI",system-ui,sans-serif}
body[data-theme="tron"][data-tron-variant="tron2"] .incoming-advert-row{border-left:2px solid #38bdf8;border-radius:4px;background:#162030}
body[data-theme="tron"][data-tron-variant="tron2"] .incoming-advert-meta{color:#7d8fa8}
body[data-theme="tron"][data-tron-variant="tron2"] .header-meta-item{border-left-color:#1e2a3b}
body[data-theme="tron"][data-tron-variant="tron2"] .header-label{color:#7d8fa8}
body[data-theme="tron"][data-tron-variant="tron2"] .header-metric{color:#f8fafc}
body[data-theme="tron"][data-tron-variant="tron2"] .header-status.connected{color:#38bdf8}
body[data-theme="tron"][data-tron-variant="tron2"] .tron-quick-tabs button,body[data-theme="tron"][data-tron-variant="tron2"] .console-toggle{border:1px solid #26354a;border-radius:6px;background:#162030;color:#cbd5e1;font:500 10px "Inter","Segoe UI",system-ui,sans-serif;text-transform:none}
body[data-theme="tron"][data-tron-variant="tron2"] .console-toggle:hover,body[data-theme="tron"][data-tron-variant="tron2"] .tron-quick-tabs button:hover{border-color:#2563eb;background:#2563eb;color:#ffffff}
body[data-theme="tron"][data-tron-variant="tron2"].tron-overview .tron-panel-bar{background:#162030;border-bottom:1px solid #1e2a3b;color:#94a3b8;font:600 10px "Inter","Segoe UI",system-ui,sans-serif}
body[data-theme="tron"][data-tron-variant="tron2"] .card,body[data-theme="tron"][data-tron-variant="tron2"] .analyzer-main,body[data-theme="tron"][data-tron-variant="tron2"] .analyzer-side,body[data-theme="tron"][data-tron-variant="tron2"] .map-workspace,body[data-theme="tron"][data-tron-variant="tron2"] .live-trace-workspace,body[data-theme="tron"][data-tron-variant="tron2"] .settings-item,body[data-theme="tron"][data-tron-variant="tron2"] .conversation-rail,body[data-theme="tron"][data-tron-variant="tron2"] .chat-panel{border:1px solid #1e2a3b;border-radius:8px;background:#111824;box-shadow:0 8px 24px rgba(0,0,0,.32)}
body[data-theme="tron"][data-tron-variant="tron2"] .panel-heading,body[data-theme="tron"][data-tron-variant="tron2"] .chat-header{border-bottom:1px solid #1e2a3b}
body[data-theme="tron"][data-tron-variant="tron2"] .panel-heading h2,body[data-theme="tron"][data-tron-variant="tron2"] h3{font-family:"Inter","Segoe UI",system-ui,sans-serif;font-weight:600;color:#f1f5f9}
body[data-theme="tron"][data-tron-variant="tron2"] .conversation-target{border:0;border-bottom:1px solid #1a2434;border-radius:6px;background:transparent}
body[data-theme="tron"][data-tron-variant="tron2"] .conversation-target:hover{background:#162030}
body[data-theme="tron"][data-tron-variant="tron2"] .conversation-target.active{border-color:#2563eb;background:rgba(37,99,235,.22);box-shadow:inset 3px 0 #38bdf8}
body[data-theme="tron"][data-tron-variant="tron2"] .analyzer-stat,body[data-theme="tron"][data-tron-variant="tron2"] .analyzer-table th{background:#162030;border-color:#1e2a3b}
body[data-theme="tron"][data-tron-variant="tron2"] .analyzer-table th{color:#60a5fa;font-family:"Inter","Segoe UI",system-ui,sans-serif}
body[data-theme="tron"][data-tron-variant="tron2"] .analyzer-table td{border-color:#1a2434}
body[data-theme="tron"][data-tron-variant="tron2"] #node-chat-history,body[data-theme="tron"][data-tron-variant="tron2"] #channel-chat-history{background:#0b111a;border-color:#1e2a3b;border-radius:6px}
body[data-theme="tron"][data-tron-variant="tron2"] .chat-message.incoming .chat-bubble{background:#162030;border:1px solid #243246;border-radius:10px 10px 10px 2px;color:#f1f5f9}
body[data-theme="tron"][data-tron-variant="tron2"] .chat-message.outgoing .chat-bubble{background:#1d4ed8;border:1px solid #2563eb;border-radius:10px 10px 2px 10px;color:#ffffff}
body[data-theme="tron"][data-tron-variant="tron2"] .chat-message.incoming{border-left:2px solid #38bdf8}
body[data-theme="tron"][data-tron-variant="tron2"] input,body[data-theme="tron"][data-tron-variant="tron2"] select,body[data-theme="tron"][data-tron-variant="tron2"] textarea{background:#0d1420;border:1px solid #26354a;border-radius:6px;color:#f1f5f9}
body[data-theme="tron"][data-tron-variant="tron2"] input:focus,body[data-theme="tron"][data-tron-variant="tron2"] select:focus,body[data-theme="tron"][data-tron-variant="tron2"] textarea:focus{border-color:#38bdf8;box-shadow:0 0 0 2px rgba(37,99,235,.25)}
body[data-theme="tron"][data-tron-variant="tron2"] button[type="submit"],body[data-theme="tron"][data-tron-variant="tron2"] .chat-panel form button,body[data-theme="tron"][data-tron-variant="tron2"] .tron-mode-button{background:#2563eb;border-color:#2563eb;border-radius:6px;color:#ffffff;font-weight:600}
body[data-theme="tron"][data-tron-variant="tron2"] button[type="submit"]:hover,body[data-theme="tron"][data-tron-variant="tron2"] .chat-panel form button:hover{background:#1d4ed8;border-color:#1d4ed8}
body[data-theme="tron"] #tron-layout-tray{left:8px;bottom:6px;padding:3px 6px;gap:4px;font-size:8px}
body[data-theme="tron"] #tron-layout-tray button{padding:2px 6px;font-size:8px;min-height:20px}
body[data-theme="tron"] #node-chat-history,body[data-theme="tron"] #channel-chat-history{padding:8px 10px;gap:6px}
body[data-theme="tron"] .chat-message .chat-bubble{padding:6px 10px;font-size:11.5px;line-height:1.4}
body[data-theme="tron"] .chat-caption{margin-top:2px;font-size:8.5px;opacity:.82}
body[data-theme="tron"] .chat-message-meta{margin-bottom:2px;font-size:9px}
body[data-theme="tron"] .chat-panel form{margin-top:6px;gap:6px}
body[data-theme="tron"] .chat-panel form input,body[data-theme="tron"] .chat-panel form button{min-height:28px;padding:4px 10px;font-size:11px}

/* Compact 75%-zoom top header fit */
.top-bar, .app-header, header.topbar {
  gap: 6px !important;
  padding: 5px 10px !important;
}
.top-bar .header-pill, .top-bar .status-pill, .header-status-group > div, .header-status-group > span {
  padding: 3px 7px !important;
  font-size: 11px !important;
  white-space: nowrap !important;
  max-width: none !important;
  overflow: visible !important;
  text-overflow: clip !important;
}
#incoming-adverts-bar, .incoming-adverts-pill, .advert-ticker-wrap {
  min-width: 170px !important;
  max-width: 240px !important;
  flex: 0 1 230px !important;
}
.top-bar nav a, .top-bar nav button, .header-nav a, .header-nav button {
  padding: 4px 8px !important;
  font-size: 11px !important;
  white-space: nowrap !important;
}


/* Clean 75%-zoom top header fit */
header.app-header, .app-header {
  gap: 8px !important;
  padding: 6px 10px !important;
  align-items: center !important;
}
#incoming-adverts-panel {
  min-width: 190px !important;
  max-width: 260px !important;
  padding: 5px 10px !important;
  flex: 0 1 250px !important;
}
#incoming-adverts-panel .incoming-adverts-list {
  width: 100% !important;
}
.noise-floor { flex: 1 1 340px !important; min-width: 220px !important; max-width: 380px !important; padding: 4px 10px !important; }
.header-meta {
  display: flex !important;
  align-items: center !important;
  gap: 6px !important;
  flex: 1 1 auto !important;
  min-width: 0 !important;
  flex-wrap: nowrap !important;
}
.header-meta-item {
  padding: 4px 8px !important;
  min-width: 0 !important;
  flex: 0 0 auto !important;
}
#banner-item-battery .battery-readings {
  display: flex !important;
  align-items: center !important;
  gap: 10px !important;
  flex-wrap: nowrap !important;
}
#banner-item-battery .battery-reading {
  display: inline-flex !important;
  align-items: baseline !important;
  gap: 4px !important;
  white-space: nowrap !important;
  max-width: none !important;
  overflow: visible !important;
}
#banner-item-battery .header-metric,
#fnb58_daily,
#fnb58_total {
  white-space: nowrap !important;
  overflow: visible !important;
  text-overflow: clip !important;
  max-width: none !important;
}
#banner-item-weather {
  max-width: 145px !important;
  overflow: hidden !important;
}
#banner-item-time {
  max-width: 135px !important;
  overflow: hidden !important;
}
.tron-quick-tabs {
  gap: 4px !important;
  flex-shrink: 0 !important;
}
.tron-quick-tabs button, #console-toggle {
  padding: 5px 8px !important;
  font-size: 11px !important;
  white-space: nowrap !important;
}


/* === Mobile & Mobile Google Chrome Optimization === */
html, body {
  max-width: 100vw !important;
  overflow-x: hidden !important;
  -webkit-text-size-adjust: 100%;
}

#mobile-app-header, #mobile-bottom-nav, #mobile-overflow-menu, .mobile-chat-back {
  display: none;
}

@media (max-width: 820px) {
  body {
    background: #060b14 !important;
    color: #e2f8ff !important;
    height: 100dvh !important;
    max-height: 100dvh !important;
    overflow: hidden !important;
    display: flex !important;
    flex-direction: column !important;
    padding: 0 !important;
    margin: 0 !important;
  }

  header.dashboard-header, .dashboard-header, .top-nav, .tron-quick-tabs {
    display: none !important;
  }

  #mobile-app-header {
    display: flex !important;
    align-items: center !important;
    justify-content: space-between !important;
    padding: 10px 14px !important;
    background: #070d18 !important;
    border-bottom: 1px solid rgba(0, 229, 255, 0.18) !important;
    flex-shrink: 0 !important;
    z-index: 50 !important;
  }

  #mobile-header-title {
    font-size: 20px !important;
    font-weight: 800 !important;
    letter-spacing: 0.03em !important;
    color: #e2f8ff !important;
    line-height: 1.1 !important;
  }

  #mobile-header-sub {
    font-size: 11px !important;
    color: #38bdf8 !important;
    margin-top: 2px !important;
    display: flex !important;
    align-items: center !important;
    gap: 8px !important;
  }

  #mobile-overflow-btn {
    width: 36px !important;
    height: 36px !important;
    border-radius: 10px !important;
    background: rgba(0, 229, 255, 0.08) !important;
    border: 1px solid rgba(0, 229, 255, 0.25) !important;
    color: #00e5ff !important;
    font-size: 18px !important;
    display: flex !important;
    align-items: center !important;
    justify-content: center !important;
    padding: 0 !important;
  }

  #mobile-overflow-menu { position: fixed !important; top: calc(50px + env(safe-area-inset-top)) !important; right: 12px !important; background: #142030 !important; border: 1px solid #24364d !important; border-radius: 14px !important; padding: 6px !important; z-index: 99999 !important; box-shadow: 0 14px 32px rgba(0,0,0,0.85) !important; min-width: 205px !important; }

  #mobile-overflow-menu[hidden] {
    display: none !important;
  }

  #mobile-overflow-menu button {
    width: 100% !important;
    text-align: left !important;
    background: transparent !important;
    border: 0 !important;
    color: #e2f8ff !important;
    padding: 11px 12px !important;
    font-size: 13px !important;
    border-radius: 8px !important;
    display: flex !important;
    align-items: center !important;
    gap: 10px !important;
  }

  #mobile-overflow-menu hr {
    border: 0 !important;
    border-top: 1px solid rgba(255, 255, 255, 0.08) !important;
    margin: 4px 0 !important;
  }

  .view-panel, .page-view {
    flex: 1 1 auto !important;
    min-height: 0 !important;
    width: 100% !important;
    max-width: 100vw !important;
    overflow-y: auto !important;
    overflow-x: hidden !important;
    padding: 10px 12px 84px 12px !important;
    box-sizing: border-box !important;
  }

  .view-panel[hidden], .page-view[hidden] {
    display: none !important;
  }

  .messages-layout, .settings-layout {
    display: flex !important;
    flex-direction: column !important;
    width: 100% !important;
    height: 100% !important;
    gap: 10px !important;
  }

  .conversation-rail {
    width: 100% !important;
    max-width: 100% !important;
    max-height: none !important;
    flex: 1 1 auto !important;
    background: transparent !important;
    border: 0 !important;
    padding: 0 !important;
  }

  .conversation-target-list {
    display: flex !important;
    flex-direction: column !important;
    gap: 8px !important;
    max-height: none !important;
  }

  .conversation-entry, .conversation-target {
    background: #0b1322 !important;
    border: 1px solid rgba(0, 229, 255, 0.18) !important;
    border-radius: 14px !important;
    padding: 6px 8px !important;
  }

  .chat-panel {
    display: none !important;
    width: 100% !important;
    height: 100% !important;
    background: #070d18 !important;
    border: 1px solid rgba(0, 229, 255, 0.22) !important;
    border-radius: 16px !important;
    flex-direction: column !important;
  }

  .chat-open .conversation-rail {
    display: none !important;
  }

  .chat-open .chat-panel {
    display: flex !important;
    flex: 1 1 auto !important;
  }

  .mobile-chat-back {
    display: inline-flex !important;
    align-items: center !important;
    gap: 4px !important;
    background: rgba(0, 229, 255, 0.12) !important;
    border: 1px solid rgba(0, 229, 255, 0.35) !important;
    color: #00e5ff !important;
    border-radius: 999px !important;
    padding: 6px 12px !important;
    font-size: 12px !important;
    font-weight: 700 !important;
    margin-right: 8px !important;
    width: auto !important;
    flex-shrink: 0 !important;
  }

  #node-chat-history, #channel-chat-history {
    flex: 1 1 auto !important;
    min-height: 0 !important;
    max-height: none !important;
    overflow-y: auto !important;
  }

  .chat-panel form {
    display: flex !important;
    align-items: center !important;
    gap: 6px !important;
    width: 100% !important;
    padding: 8px 0 2px !important;
    flex-shrink: 0 !important;
  }

  .chat-panel form input, input[type="text"], input[type="search"], textarea, select {
    font-size: 16px !important;
    min-height: 44px !important;
    border-radius: 12px !important;
  }

  .chat-panel form input {
    flex: 1 1 auto !important;
    min-width: 0 !important;
  }

  .chat-panel form button {
    min-height: 44px !important;
    padding: 0 12px !important;
    font-size: 13px !important;
    border-radius: 12px !important;
    flex-shrink: 0 !important;
  }

  #mobile-bottom-nav {
    position: fixed !important;
    left: 0 !important;
    right: 0 !important;
    bottom: 0 !important;
    display: grid !important;
    grid-template-columns: repeat(6, minmax(0, 1fr)) !important;
    gap: 2px !important;
    padding: 6px 6px calc(6px + env(safe-area-inset-bottom, 0px)) !important;
    background: rgba(7, 13, 24, 0.98) !important;
    border-top: 1px solid rgba(0, 229, 255, 0.22) !important;
    z-index: 9998 !important;
  }

  #mobile-bottom-nav button {
    background: transparent !important;
    border: 0 !important;
    color: #7fa3c4 !important;
    display: flex !important;
    flex-direction: column !important;
    align-items: center !important;
    justify-content: center !important;
    gap: 3px !important;
    padding: 2px 0 !important;
    min-height: 48px !important;
    width: 100% !important;
    position: relative !important;
  }

  #mobile-bottom-nav button .mbn-pill {
    width: 46px !important;
    height: 28px !important;
    border-radius: 999px !important;
    display: flex !important;
    align-items: center !important;
    justify-content: center !important;
    transition: all 0.15s ease !important;
  }

  #mobile-bottom-nav button[aria-pressed="true"] .mbn-pill {
    background: #00e5ff !important;
    color: #040810 !important;
    box-shadow: 0 0 12px rgba(0, 229, 255, 0.55) !important;
  }

  #mobile-bottom-nav button[aria-pressed="true"] {
    color: #00e5ff !important;
    font-weight: 700 !important;
  }

  #mobile-bottom-nav .mbn-label {
    font-size: 10px !important;
    letter-spacing: 0.02em !important;
    white-space: nowrap !important;
  }

  #node-chat-history img, #channel-chat-history img, .chat-panel img {
    max-width: 100% !important;
    height: auto !important;
    border-radius: 10px !important;
  }

  /* Mobile Fullscreen Chat Drawer for DMs & Channels */
  html body #nodes-view.chat-open .conversation-rail,
  html body #channels-view.chat-open .conversation-rail { display: none !important; }
  html body #nodes-view:not(.chat-open) .chat-panel,
  html body #channels-view:not(.chat-open) .chat-panel { display: none !important; }
  html body #nodes-view.chat-open .chat-panel,
  html body #channels-view.chat-open .chat-panel {
    display: flex !important; flex-direction: column !important;
    height: calc(100dvh - 186px) !important; max-height: calc(100dvh - 186px) !important;
    min-height: 0 !important; overflow: hidden !important;
  }
  .mobile-chat-back {
    background: rgba(41,151,255,0.15) !important; border: 1px solid rgba(41,151,255,0.35) !important;
    color: #38bdf8 !important; border-radius: 10px !important;
    padding: 5px 10px !important; font-size: 13px !important; font-weight: 600 !important;
    margin-right: 8px !important; cursor: pointer !important;
  }
}
</style>
<script>
let gatewayTelemetry={};
let meshChannels=[];
let peerLimits={};
let selectedNodeId='';
let manageNodeId='';
let selectedChannelId='';
let activeView='nodes';
let deviceSettingsLoaded=false;
let loadedDeviceSettings=null;
let favoriteNodeIds=new Set();
let appConfig={model:'llama3.2:1b-instruct-q4_K_M',theme:'midnight',connection:{type:'bluetooth',ble_mac:'',ble_pin:'',serial_port:''},bot:{name:'MeshCore Assistant',personality:'helpful, friendly, and concise',response_length:'medium'},ollama:{schedule_enabled:false,start_time:'07:00',end_time:'17:00'},auto_update:{enabled:true}};
let configEditorLoaded=false;
const commonRadioProfiles={balanced:{radio_bw:125,radio_sf:7,radio_cr:5},long_range:{radio_bw:125,radio_sf:10,radio_cr:5},high_throughput:{radio_bw:250,radio_sf:7,radio_cr:5}};
function applyTheme(theme,persist=true){try{localStorage.setItem('meshcore-active-theme',theme)}catch(e){}let previousTheme=document.body.dataset.theme,wasOverview=document.body.classList.contains('tron-overview'),isTron=(theme==='tron'||theme==='tron2');document.body.dataset.theme=isTron?'tron':theme;document.body.dataset.tronVariant=theme==='tron2'?'tron2':'';let modeSelect=document.getElementById('theme-mode-select'),colorSelect=document.getElementById('theme-select'),colorControl=document.getElementById('classic-theme-control');if(modeSelect)modeSelect.value=isTron?theme:'classic';if(colorSelect&&!isTron)colorSelect.value=theme;if(colorControl)colorControl.hidden=isTron;let sessionTitle=document.getElementById('analyzer-session-title');if(sessionTitle)sessionTitle.textContent=isTron?'MeshCore Live Statistics':'Session';if((isTron&&previousTheme!=='tron')||(!isTron&&wasOverview))showView('nodes');if(persist)saveAppConfig({...appConfig,theme})}
function selectThemeMode(mode){if(mode==='tron'||mode==='tron2'){applyTheme(mode);return}let colorTheme=document.getElementById('theme-select').value;applyTheme((colorTheme==='tron'||colorTheme==='tron2')?'midnight':colorTheme)}
function selectClassicTheme(theme){try{localStorage.setItem('meshcore-classic-theme',theme)}catch(error){}applyTheme(theme)}
function showSettingsTab(tab){document.querySelectorAll('.settings-tab').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.settingsTab===tab)));for(let panel of document.querySelectorAll('.settings-tab-panel'))panel.hidden=panel.id!=='settings-'+tab+'-panel';if(tab==='config'){if(!configEditorLoaded)loadConfigEditor();loadAutostart()}if(tab==='ollama')loadOllamaModels();if(tab==='tightvnc')loadTightvnc();if(tab==='logs')loadAppLogs()}
async function loadAutostart(){let box=document.getElementById('autostart-enabled');try{let response=await fetch('/api/autostart'),data=await response.json();box.checked=!!data.enabled}catch(error){}}
async function saveAutostart(){let box=document.getElementById('autostart-enabled'),status=document.getElementById('autostart-status'),wanted=box.checked;try{let response=await fetch('/api/autostart',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:wanted})}),data=await response.json();if(!response.ok)throw new Error(data.error||'Failed');status.textContent=wanted?'Enabled':'Disabled'}catch(error){box.checked=!wanted;status.textContent=error.message}}
async function loadTightvnc(){let status=document.getElementById('tightvnc-status');try{let response=await fetch('/api/tightvnc'),data=await response.json();if(!response.ok)throw new Error(data.error||'Status unavailable');serverAddresses=data.addresses||[];document.querySelectorAll('.live-host-url').forEach(el=>el.textContent=hostUrl(el.dataset.port,el.dataset.path));status.textContent=`TightVNC: ${data.vnc_running?'on':'off'} · noVNC: ${data.novnc_running?'on':'off'} · ${hostUrl(6080,'/vnc.html')}`;status.dataset.state=data.vnc_running&&data.novnc_running?'success':''}catch(error){status.textContent=error.message;status.dataset.state='error'}}
async function setTightvnc(action){let status=document.getElementById('tightvnc-status');status.textContent=`${action==='restart'?'Restarting':'Turning '+action} TightVNC...`;status.dataset.state='';for(let button of document.querySelectorAll('[data-tightvnc-action]'))button.disabled=true;try{let response=await fetch('/api/tightvnc',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action})}),data=await response.json();if(!response.ok)throw new Error(data.error||'TightVNC operation failed');status.textContent=`TightVNC: ${data.vnc_running?'on':'off'} · noVNC: ${data.novnc_running?'on':'off'} · ${hostUrl(6080,'/vnc.html')}`;status.dataset.state='success'}catch(error){status.textContent=error.message;status.dataset.state='error'}finally{for(let button of document.querySelectorAll('[data-tightvnc-action]'))button.disabled=false}}
async function loadAppLogs(){let output=document.getElementById('app-log-output');try{let response=await fetch('/api/logs'),data=await response.json();output.textContent=(data.logs||[]).join('\n')||'No log entries.';output.scrollTop=output.scrollHeight}catch(error){output.textContent=error.message}}
async function clearAppLogs(){if(!confirm('Delete all stored logs?'))return;let status=document.getElementById('app-log-status');try{let response=await fetch('/api/logs',{method:'DELETE'});if(!response.ok)throw new Error((await response.json()).error||'Failed');status.textContent='Logs cleared.';loadAppLogs()}catch(error){status.textContent=error.message}}
function syncConfigControls(){let colorSelect=document.getElementById('theme-select'),savedClassicTheme=null;try{savedClassicTheme=localStorage.getItem('meshcore-classic-theme')}catch(error){}let validSavedClassicTheme=[...colorSelect.options].some(option=>option.value===savedClassicTheme),classicTheme=(appConfig.theme==='tron'||appConfig.theme==='tron2')?(validSavedClassicTheme?savedClassicTheme:'midnight'):appConfig.theme;colorSelect.value=classicTheme;document.getElementById('weather-city').value=appConfig.weather.city;document.getElementById('weather-state').value=appConfig.weather.state;document.getElementById('bot-name').value=appConfig.bot.name;let pRaw=String(appConfig.bot.personality||'default').toLowerCase();document.getElementById('bot-personality').value=pRaw.includes('tars')?'tars':((pRaw.includes('costanza')||pRaw.includes('george'))?'costanza':(pRaw.includes('stewie')?'stewie':'default'));document.getElementById('bot-response-length').value=appConfig.bot.response_length;document.getElementById('ollama-schedule-enabled').checked=appConfig.ollama.schedule_enabled;document.getElementById('ollama-schedule-start').value=appConfig.ollama.start_time;document.getElementById('ollama-schedule-end').value=appConfig.ollama.end_time;document.getElementById('auto-update-enabled').checked=appConfig.auto_update.enabled;updateKnownDevicesList();syncNoaaControls();syncBotBroadcastControls();syncBotReplyTargetControls();applyTheme(appConfig.theme,false)}
const weatherIcons={sun:'<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.42 1.42m11.3 11.3 1.42 1.42M2 12h2m16 0h2M4.93 19.07l1.42-1.42m11.3-11.3 1.42-1.42"/></svg>',partly:'<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="16" cy="7" r="3"/><path d="M16 2v1m0 8v1m5-5h-1m-8 0h-1M5 19h12a3 3 0 0 0 .3-6A5 5 0 0 0 8 11.5 3.8 3.8 0 0 0 5 19Z"/></svg>',cloud:'<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 19h13a4 4 0 0 0 .4-8A6 6 0 0 0 7 9.5 4.8 4.8 0 0 0 5 19Z"/></svg>',fog:'<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 14h13a3.5 3.5 0 0 0 .3-7A5.5 5.5 0 0 0 7 6 4 4 0 0 0 5 14Zm-2 4h14m-10 3h14"/></svg>',rain:'<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 15h13a3.5 3.5 0 0 0 .3-7A5.5 5.5 0 0 0 7 7 4 4 0 0 0 5 15Zm2 3-1 2m7-2-1 2m7-2-1 2"/></svg>',snow:'<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 14h13a3.5 3.5 0 0 0 .3-7A5.5 5.5 0 0 0 7 6 4 4 0 0 0 5 14Zm2 4h.01M12 19h.01M18 18h.01"/></svg>',storm:'<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 14h13a3.5 3.5 0 0 0 .3-7A5.5 5.5 0 0 0 7 6 4 4 0 0 0 5 14Zm8 1-3 4h3l-1 3 4-5h-3l1-2"/></svg>'};
function weatherIconName(code){if(code===null||code===undefined||!Number.isFinite(Number(code)))return 'cloud';code=Number(code);if(code===0)return 'sun';if(code===1||code===2)return 'partly';if(code===45||code===48)return 'fog';if(code===51||code===53||code===55||code===56||code===57||code===61||code===63||code===65||code===66||code===67||code===80||code===81||code===82)return 'rain';if(code===71||code===73||code===75||code===77||code===85||code===86)return 'snow';if(code===95||code===96||code===99)return 'storm';return 'cloud'}
function renderWeatherIcon(code,condition='Weather condition unavailable'){let icon=document.getElementById('weather-icon');icon.innerHTML=weatherIcons[weatherIconName(code)]||weatherIcons.cloud;icon.setAttribute('aria-label',condition);icon.title=condition}
let _noaaSelectedTargets=[];
function _noaaAllCandidates(){
  let out=[];
  let chMap=new Map((Array.isArray(meshChannels)?meshChannels:[]).map(c=>[Number(c.id),c.name||("Channel "+c.id)]));
  for(let i=0;i<8;i++){
    let nm=chMap.get(i)||(i===0?"Public":"Channel "+i);
    out.push({kind:"channel",target:String(i),label:`Ch ${i} — ${nm}`,badge:"CHANNEL"});
  }
  (Array.isArray(mapNodes)?mapNodes:[]).forEach(n=>{
    let t=Number(n.type||0);
    if(t===2)return;
    let pk=String(n.id||""),nm=n.name||pk.slice(0,12);
    out.push({kind:t===3?"room":"node",target:pk,label:`${nm} (${pk.slice(0,8)})`,badge:t===3?"ROOM SERVER":"NODE"});
  });
  return out;
}
function addNoaaBroadcastTarget(kind,target,label,password=""){
  let k=String(target||"").trim();if(!k)return;
  if(!_noaaSelectedTargets.some(x=>x.kind===kind&&x.target.toLowerCase()===k.toLowerCase()))
    _noaaSelectedTargets.push({kind,target:k,label:label||k,password:password||""});
  let inp=document.getElementById("noaa-target-search");if(inp)inp.value="";
  let sug=document.getElementById("noaa-target-suggestions");if(sug)sug.hidden=true;
  renderNoaaSelectedTargets();
}
function renderNoaaTargetSuggestions(){
  let inp=document.getElementById("noaa-target-search"),box=document.getElementById("noaa-target-suggestions");
  if(!inp||!box)return;
  let q=inp.value.trim().toLowerCase();
  let cands=_noaaAllCandidates().filter(c=>
    !_noaaSelectedTargets.some(s=>s.kind===c.kind&&s.target.toLowerCase()===c.target.toLowerCase()) &&
    (!q||c.label.toLowerCase().includes(q)||c.target.toLowerCase().includes(q)||c.badge.toLowerCase().includes(q))
  );
  box.innerHTML="";
  if(!cands.length){
    if(q){
      let btn=document.createElement("button");btn.type="button";btn.className="secondary";
      btn.style.cssText="text-align:left;font-size:11px;padding:6px 8px";
      btn.textContent=`+ Add custom room server "${inp.value.trim()}"`;
      btn.onclick=()=>addNoaaBroadcastTarget("room",inp.value.trim(),inp.value.trim(),"");
      box.appendChild(btn);box.hidden=false;
    }else box.hidden=true;
    return;
  }
  cands.slice(0,25).forEach(c=>{
    let btn=document.createElement("button");btn.type="button";btn.className="secondary";
    btn.style.cssText="display:flex;justify-content:space-between;align-items:center;text-align:left;font-size:11px;padding:6px 8px";
    let l=document.createElement("span");l.textContent=c.label;
    let tg=document.createElement("span");tg.textContent=c.badge;
    tg.style.cssText="font-size:9px;opacity:0.75;border:1px solid var(--border);border-radius:4px;padding:1px 5px";
    btn.append(l,tg);btn.onclick=()=>addNoaaBroadcastTarget(c.kind,c.target,c.label,"");
    box.appendChild(btn);
  });
  box.hidden=false;
}
function refreshNoaaTargetLabels(){
  if(!Array.isArray(_noaaSelectedTargets)||!_noaaSelectedTargets.length)return;
  let cands=_noaaAllCandidates();
  let changed=false;
  _noaaSelectedTargets.forEach(item=>{
    let m=cands.find(c=>c.kind===item.kind&&c.target.toLowerCase()===String(item.target).toLowerCase());
    if(m&&m.label&&item.label!==m.label){item.label=m.label;changed=true;}
  });
  if(changed)renderNoaaSelectedTargets();
}
function renderNoaaSelectedTargets(){
  let box=document.getElementById("noaa-selected-targets");if(!box)return;
  box.innerHTML="";
  if(!_noaaSelectedTargets.length){
    box.innerHTML='<span class="settings-description">No targets selected. Search below to add channels, room servers, or nodes.</span>';
    return;
  }
  _noaaSelectedTargets.forEach((item,idx)=>{
    let row=document.createElement("div");
    row.style.cssText="display:flex;flex-wrap:wrap;align-items:center;gap:6px;padding:6px 8px;border:1px solid var(--border);border-radius:6px;background:var(--panel-raised)";
    let badge=document.createElement("span");
    badge.textContent=item.kind==="channel"?"CH":(item.kind==="room"?"ROOM":"NODE");
    badge.style.cssText="font-size:9px;font-weight:700;padding:2px 6px;border-radius:4px;border:1px solid var(--accent);color:var(--accent)";
    let lbl=document.createElement("span");lbl.textContent=item.label;lbl.style.cssText="flex:1;min-width:140px;font-size:12px";
    row.append(badge,lbl);
    if(item.kind==="room"){
      let pw=document.createElement("input");pw.type="password";pw.placeholder="Room password (optional)";
      pw.value=item.password||"";pw.style.width="165px";
      pw.oninput=()=>{_noaaSelectedTargets[idx].password=pw.value;};
      row.appendChild(pw);
    }
    let rm=document.createElement("button");rm.type="button";rm.className="secondary";rm.textContent="Remove";
    rm.style.cssText="padding:3px 8px;font-size:11px";
    rm.onclick=()=>{_noaaSelectedTargets.splice(idx,1);renderNoaaSelectedTargets();};
    row.appendChild(rm);box.appendChild(row);
  });
}
document.addEventListener("click",e=>{
  let inp=document.getElementById("noaa-target-search"),sug=document.getElementById("noaa-target-suggestions");
  if(sug&&inp&&!sug.contains(e.target)&&e.target!==inp)sug.hidden=true;
});
let _botSelectedTargets=[];
function renderBotSelectedTargets(){
  let box=document.getElementById("bot-selected-targets");if(!box)return;
  box.replaceChildren();
  if(!_botSelectedTargets.length){
    let empty=document.createElement("p");empty.className="map-empty";empty.style.margin="0";
    empty.textContent="No targets selected. Search below to add a channel, room server, or node.";
    box.appendChild(empty);return;
  }
  _botSelectedTargets.forEach((item,idx)=>{
    let row=document.createElement("div");
    row.style.cssText="display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:6px 8px;border:1px solid var(--border);border-radius:6px;background:rgba(255,255,255,0.03)";
    let badge=document.createElement("span");
    badge.style.cssText="font-size:11px;padding:2px 6px;border-radius:4px;background:rgba(54,209,220,0.18);color:#7fe8f0;text-transform:uppercase;font-weight:600";
    badge.textContent=item.kind==="channel"?"Channel":(item.kind==="room"?"Room Server":"Node");
    let lbl=document.createElement("span");lbl.style.cssText="font-size:13px;font-weight:500;flex:1;min-width:140px";
    lbl.textContent=item.label;
    row.append(badge,lbl);
    if(item.kind==="room"){
      let pw=document.createElement("input");pw.type="password";pw.placeholder="Room password (optional)";
      pw.value=item.password||"";pw.style.width="165px";
      pw.oninput=()=>{_botSelectedTargets[idx].password=pw.value;};
      row.appendChild(pw);
    }
    let rm=document.createElement("button");rm.type="button";rm.className="secondary";rm.textContent="Remove";
    rm.style.cssText="padding:3px 8px;font-size:11px";
    rm.onclick=()=>{_botSelectedTargets.splice(idx,1);renderBotSelectedTargets();};
    row.appendChild(rm);box.appendChild(row);
  });
}
function renderBotTargetSuggestions(){
  let inp=document.getElementById("bot-target-search"),sug=document.getElementById("bot-target-suggestions");
  if(!inp||!sug)return;
  let q=inp.value.trim().toLowerCase();
  let cands=_noaaAllCandidates().filter(c=>!_botSelectedTargets.some(s=>s.kind===c.kind&&s.target.toLowerCase()===c.target.toLowerCase()));
  if(q)cands=cands.filter(c=>c.label.toLowerCase().includes(q)||c.target.toLowerCase().includes(q)||c.kind.includes(q));
  sug.replaceChildren();
  if(!cands.length){sug.hidden=true;return;}
  cands.slice(0,25).forEach(c=>{
    let btn=document.createElement("button");btn.type="button";btn.className="secondary";
    btn.style.cssText="text-align:left;padding:6px 8px;font-size:12px;display:flex;justify-content:space-between;align-items:center";
    btn.innerHTML=`<span>${c.label}</span><small style="opacity:0.7">${c.kind==="channel"?"Channel":(c.kind==="room"?"Room Server":"Node")}</small>`;
    btn.onclick=()=>{_botSelectedTargets.push({kind:c.kind,target:c.target,label:c.label,password:""});inp.value="";sug.hidden=true;renderBotSelectedTargets();};
    sug.appendChild(btn);
  });
  sug.hidden=false;
}
document.addEventListener("click",e=>{
  let inp=document.getElementById("bot-target-search"),sug=document.getElementById("bot-target-suggestions");
  if(sug&&inp&&!sug.contains(e.target)&&e.target!==inp)sug.hidden=true;
});
function syncBotBroadcastControls(){
  let b=((appConfig&&appConfig.bot)&&appConfig.bot.broadcast)||{enabled:false,broadcast_every:"01:00:00",message:"",target_channels:[]};
  let elEn=document.getElementById("bot-bcast-enabled");if(!elEn)return;
  elEn.checked=!!b.enabled;
  let hms=document.getElementById("bot-bcast-hms");if(hms)hms.value=b.broadcast_every||"01:00:00";
  let msg=document.getElementById("bot-bcast-msg");if(msg)msg.value=b.message||"";
  let cands=_noaaAllCandidates();
  let findLbl=(kind,t)=>{let m=cands.find(c=>c.kind===kind&&c.target.toLowerCase()===String(t).toLowerCase());return m?m.label:String(t);};
  _botSelectedTargets=[];
  (Array.isArray(b.target_channels)?b.target_channels:[]).forEach(c=>_botSelectedTargets.push({kind:"channel",target:String(c),label:findLbl("channel",c),password:""}));
  (Array.isArray(b.target_room_servers)?b.target_room_servers:[]).forEach(r=>{
    let t=typeof r==="string"?r:String(r.target||""),pw=typeof r==="string"?"":String(r.password||"");
    if(t)_botSelectedTargets.push({kind:"room",target:t,label:findLbl("room",t),password:pw});
  });
  (Array.isArray(b.target_nodes)?b.target_nodes:[]).forEach(nd=>{
    let t=typeof nd==="string"?nd:String(nd.target||"");
    if(t)_botSelectedTargets.push({kind:"node",target:t,label:findLbl("node",t),password:""});
  });
  renderBotSelectedTargets();
}
async function saveBotBroadcastSettings(e){
  e.preventDefault();
  let target_channels=_botSelectedTargets.filter(x=>x.kind==="channel").map(x=>Number(x.target));
  let target_room_servers=_botSelectedTargets.filter(x=>x.kind==="room").map(x=>({target:x.target,password:x.password||""}));
  let target_nodes=_botSelectedTargets.filter(x=>x.kind==="node").map(x=>x.target);
  let rawHms=(document.getElementById("bot-bcast-hms")?.value||"01:00:00").trim();
  let p=rawHms.split(":").map(x=>Math.max(0,parseInt(x,10)||0));
  let pad=v=>String(v).padStart(2,"0");
  let broadcast_every=`${pad(Math.min(99,p.at(0)||0))}:${pad(Math.min(59,p.at(1)||0))}:${pad(Math.min(59,p.at(2)||0))}`;
  let broadcast={enabled:document.getElementById("bot-bcast-enabled").checked,broadcast_every,message:document.getElementById("bot-bcast-msg").value.trim(),target_channels,target_room_servers,target_nodes};
  await saveAppConfig({...appConfig,bot:{...appConfig.bot,broadcast}},"bot-bcast-status");
}
async function runBotBroadcastNow(){
  let btn=document.getElementById("bot-bcast-test-btn"),st=document.getElementById("bot-bcast-status");
  btn.disabled=true;st.dataset.state="";st.textContent="Broadcasting now...";
  try{
    let r=await fetch("/api/bot-broadcast-test",{method:"POST"}),d=await r.json();
    if(!r.ok)throw new Error(d.error||"Failed");
    st.dataset.state="success";st.textContent="Sent: "+d.summary;
  }catch(err){st.dataset.state="error";st.textContent=err.message;}finally{btn.disabled=false;}
}
function syncNoaaControls(){
  let n=(appConfig&&appConfig.noaa)||{enabled:true,frequency:"162.475M",gain:40,same_codes:["009003"],target_channels:Array.of(5)};
  let elEn=document.getElementById("noaa-enabled");if(!elEn)return;
  elEn.checked=n.enabled!==false;
  let elSame=document.getElementById("noaa-same-enabled");
  if(elSame)elSame.checked=n.same_enabled!==false;
  document.getElementById("noaa-freq").value=n.frequency||"162.400M";
  document.getElementById("noaa-gain").value=n.gain??40;
  document.getElementById("noaa-same").value=Array.isArray(n.same_codes)?n.same_codes.join(","):"";
  let hmsEl=document.getElementById("noaa-every-hms");
  if(hmsEl){let pad=v=>String(Math.max(0,Number(v)||0)).padStart(2,"0");hmsEl.value=n.broadcast_every||`${pad(n.interval_hours??0)}:${pad(n.interval_minutes??30)}:${pad(n.interval_seconds??0)}`;}
  let srEl=document.getElementById("noaa-samp-rate");if(srEl)srEl.value=String(n.samp_rate||1024000);
  let dsEl=document.getElementById("noaa-direct-sampling");if(dsEl)dsEl.value=String(n.direct_sampling??0);
  let sqEl=document.getElementById("noaa-squelch");if(sqEl)sqEl.value=String(n.squelch??0);
  let cands=_noaaAllCandidates();
  let findLbl=(kind,t)=>{let m=cands.find(c=>c.kind===kind&&c.target.toLowerCase()===String(t).toLowerCase());return m?m.label:String(t);};
  _noaaSelectedTargets=[];
  let chs=Array.isArray(n.target_channels)?n.target_channels:(n.target_channel!==undefined?Array.of(n.target_channel):Array.of(5));
  chs.forEach(c=>_noaaSelectedTargets.push({kind:"channel",target:String(c),label:findLbl("channel",c),password:""}));
  (Array.isArray(n.target_room_servers)?n.target_room_servers:[]).forEach(r=>{
    let t=typeof r==="string"?r:String(r.target||""),pw=typeof r==="string"?"":String(r.password||"");
    if(t)_noaaSelectedTargets.push({kind:"room",target:t,label:findLbl("room",t),password:pw});
  });
  (Array.isArray(n.target_nodes)?n.target_nodes:[]).forEach(nd=>{
    let t=typeof nd==="string"?nd:String(nd.target||"");
    if(t)_noaaSelectedTargets.push({kind:"node",target:t,label:findLbl("node",t),password:""});
  });
  renderNoaaSelectedTargets();
}
async function saveNoaaSettings(e){
  e.preventDefault();
  let codes=document.getElementById("noaa-same").value.split(",").map(s=>s.trim()).filter(Boolean);
  let target_channels=_noaaSelectedTargets.filter(x=>x.kind==="channel").map(x=>Number(x.target));
  let target_room_servers=_noaaSelectedTargets.filter(x=>x.kind==="room").map(x=>({target:x.target,password:x.password||""}));
  let target_nodes=_noaaSelectedTargets.filter(x=>x.kind==="node").map(x=>x.target);
  let rawHms=(document.getElementById("noaa-every-hms")?.value||"00:30:00").trim();
  let p=rawHms.split(":").map(x=>Math.max(0,parseInt(x,10)||0));
  let pad=v=>String(v).padStart(2,"0");
  let broadcast_every=`${pad(Math.min(99,p.at(0)||0))}:${pad(Math.min(59,p.at(1)||0))}:${pad(Math.min(59,p.at(2)||0))}`;
  let noaa={
    enabled:document.getElementById("noaa-enabled").checked,
    same_enabled:document.getElementById("noaa-same-enabled")?document.getElementById("noaa-same-enabled").checked:true,
    frequency:document.getElementById("noaa-freq").value,
    gain:Number(document.getElementById("noaa-gain").value||40),
    same_codes:codes,
    broadcast_every,
    samp_rate:Number(document.getElementById("noaa-samp-rate")?.value||1024000),
    direct_sampling:Number(document.getElementById("noaa-direct-sampling")?.value||0),
    squelch:Number(document.getElementById("noaa-squelch")?.value||0),
    target_channels,target_room_servers,target_nodes
  };
  await saveAppConfig({...appConfig,noaa},"noaa-settings-status");
}
let lmFeedData={devices:[],routes:[],history_edges:[],nodes:[],rx_items:[],local_chatter:[]};
let lmPollTimer=null;
const watchedNodes=new Set((()=>{try{return JSON.parse(localStorage.getItem('mc_watched_nodes')||'[]')}catch(e){return[]}})());
const watchedNodeState={};
function saveWatchedNodes(){try{localStorage.setItem('mc_watched_nodes',JSON.stringify([...watchedNodes]));}catch(e){}}
function showWatchPopup(title,msg,isBack){
  let box=document.getElementById('mc-watch-toasts');
  if(!box){box=document.createElement('div');box.id='mc-watch-toasts';box.style.cssText='position:fixed;bottom:18px;right:18px;z-index:10000;display:flex;flex-direction:column;gap:8px;max-width:340px';document.body.appendChild(box);}
  let el=document.createElement('div');
  el.style.cssText=`background:#0f172a;border:1px solid ${isBack?'#22c55e':'#f59e0b'};border-left:4px solid ${isBack?'#22c55e':'#f59e0b'};color:#f8fafc;padding:10px 12px;border-radius:10px;box-shadow:0 12px 30px rgba(0,0,0,.6);font-size:13px`;
  el.innerHTML=`<div style="display:flex;justify-content:space-between;align-items:center;font-weight:700;margin-bottom:3px"><span>${isBack?'🟢':'🟡'} ${title}</span><button type="button" style="width:auto;padding:0 6px;background:transparent;border:0;color:#94a3b8" onclick="this.closest('div').parentElement.remove()">✕</button></div><div style="color:#cbd5e1;font-size:12px">${msg}</div>`;
  box.appendChild(el);
  setTimeout(()=>{el.remove();},14000);
}
function toggleWatchNode(pk){
  let k=String(pk||'').toLowerCase();if(!k)return;
  if(watchedNodes.has(k)){watchedNodes.delete(k);delete watchedNodeState[k];}else{watchedNodes.add(k);}
  saveWatchedNodes();renderLmMyNodes();
}
function switchLiveMapTab(tab){if(['mynodes','chatter','unfollowed','neighbors'].includes(tab)&&typeof refreshLiveMapFeeds==='function')refreshLiveMapFeeds();
  ['map','chatter','mynodes','rxlog','unfollowed','neighbors'].forEach(name=>{
    let pane=document.getElementById('lm-pane-'+name);if(pane)pane.hidden=(name!==tab);
    let btn=document.querySelector(`#lm-subtabs [data-lmtab="${name}"]`);
    if(btn){
      let on=(name===tab);
      btn.className=on?'lm-tab':'lm-tab secondary';
      btn.style.background=on?'#2563eb':'transparent';
      btn.style.color=on?'#ffffff':'#94a3b8';
      btn.style.borderColor=on?'#3b82f6':'transparent';
    }
  });
  if(tab==='map')openLiveMap();else refreshLiveMapFeeds();
}
function renderLmChatter(){
  let box=document.getElementById('lm-chatter-list');if(!box)return;
  let q=(document.getElementById('lm-chatter-filter')?.value||'').trim().toLowerCase();
  let items=[];
  for(let rx of (lmFeedData.rx_items||[])){
    let txt=rx.decoded_text||rx.message||rx.text||rx.summary||'';
    let rtype=String(rx.packet_type||rx.route_type||rx.type||'');
    if(txt&&(rtype.toLowerCase().includes('group')||rtype.toLowerCase().includes('chan')||rx.channel||txt.includes(':'))){
      items.push({channel:rx.channel||'Area',text:String(txt),time:rx.timestamp||rx.time||'',observer:rx.observer||rx.gateway||rx.origin||'',source:'MQTT'});
    }
  }
  for(let m of (lmFeedData.local_chatter||[])){
    items.push({channel:m.channel||'Channel',text:m.text||'',time:m.timestamp||'',observer:m.snr!=null?`SNR ${m.snr} dB`:'',source:'Local Radio'});
  }
  if(q)items=items.filter(i=>(i.channel+' '+i.text+' '+i.observer).toLowerCase().includes(q));
  box.replaceChildren();
  if(!items.length){let e=document.createElement('p');e.className='map-empty';e.textContent='No area channel chatter captured yet.';box.appendChild(e);return;}
  items.slice(0,80).forEach(i=>{
    let row=document.createElement('div');row.style.cssText='padding:10px 12px;background:#0f172a;border:1px solid #1e293b;border-radius:10px';
    row.innerHTML=`<div style="display:flex;justify-content:space-between;font-size:11px;color:#38bdf8;margin-bottom:4px"><span><b>#${String(i.channel).replace(/</g,'&lt;')}</b> · ${i.source}${i.observer?' ('+String(i.observer).replace(/</g,'&lt;')+')':''}</span><span style="color:#8b9bb4">${String(i.time).replace(/</g,'&lt;')}</span></div><div style="font-size:13px;color:#f1f5f9">${String(i.text).replace(/</g,'&lt;')}</div>`;
    box.appendChild(row);
  });
}
function renderLmMyNodes(){
  let box=document.getElementById('lm-mynodes-list');if(!box)return;
  let inp=document.getElementById('lm-mynodes-search');
  let flt=(document.getElementById('lm-mynodes-filter')?.value||'all');
  let q=(inp?inp.value:'').trim().toLowerCase();
  let nowSec=Date.now()/1000;
  let favSet=typeof favoriteNodeIds!=='undefined'?favoriteNodeIds:new Set();
  let allMap=new Map();
  const addPool=(arr)=>{
    if(!arr)return;
    let list=Array.isArray(arr)?arr:(typeof arr==='object'?Object.entries(arr).map(([k,v])=>({public_key:k,...(v&&typeof v==='object'?v:{})})):[]);
    for(let item of list){
      if(!item||typeof item!=='object')continue;
      let pk=String(item.public_key||item.device_id||item.id||'').trim().toLowerCase();
      if(!pk)continue;
      let prev=allMap.get(pk)||{};
      allMap.set(pk,{...prev,...item,public_key:pk});
    }
  };
  addPool(typeof mapNodes!=='undefined'?mapNodes:[]);
  addPool(lmFeedData.saved_nodes);
  addPool(lmFeedData.devices);
  addPool(lmFeedData.nodes);
  let allNodes=[...allMap.values()].sort((a,b)=>{
    let wa=watchedNodes.has(a.public_key)?0:1,wb=watchedNodes.has(b.public_key)?0:1;
    if(wa!==wb)return wa-wb;
    return Number(b.last_seen_ts||b.last_seen||b.last_advert||0)-Number(a.last_seen_ts||a.last_seen||a.last_advert||0);
  });
  let edges=lmFeedData.history_edges||[];
  let rxItems=lmFeedData.rx_items||[];
  box.replaceChildren();
  let sumEl=document.getElementById('lm-watch-summary');
  if(sumEl)sumEl.textContent=`Watching ${watchedNodes.size} · Total ${allNodes.length} node(s)`;
  let matches=allNodes.filter(peer=>{
    let pk=String(peer.public_key||'').toLowerCase();
    let cid=String(peer.id||'');
    let nm=String(peer.name||peer.adv_name||peer.label||peer.id||'').toLowerCase();
    if(flt==='watched'&&!watchedNodes.has(pk))return false;
    if(flt==='favorites'&&!favSet.has(cid)&&!favSet.has(pk)&&!peer.favorite)return false;
    if(q.length>0)return nm.includes(q)||pk.includes(q);
    return true;
  });
  if(!matches.length){
    let e=document.createElement('p');e.className='map-empty';
    e.textContent=q.length>0?'No nodes match "'+q+'".':(flt==='watched'?'No watched nodes yet — switch filter to All Nodes and click Watch on any node or repeater.':(flt==='favorites'?'No favorite nodes found.':'Loading discovered nodes from Live Map...'));
    box.appendChild(e);return;
  }
  const roleLabel=r=>{
    let v=String(r??'').toLowerCase();
    if(v==='2'||v.includes('repeater'))return 'Repeater';
    if(v==='3'||v.includes('room'))return 'Room Server';
    if(v==='4'||v.includes('sensor'))return 'Sensor';
    return 'Companion';
  };
  matches.slice(0,120).forEach(peer=>{
    let pk=String(peer.public_key||'').toLowerCase();
    let cid=String(peer.id||'');
    let dispName=String(peer.name||peer.adv_name||peer.label||pk.slice(0,12)).replace(/</g,'&lt;');
    let isFav=favSet.has(cid)||favSet.has(pk)||Boolean(peer.favorite);
    let lastTs=Number(peer.last_seen_ts||peer.last_seen||peer.last_advert||0);
    if(lastTs>1e12)lastTs=lastTs/1000;
    let ageMin=lastTs>0?Math.max(0,Math.round((nowSec-lastTs)/60)):null;
    let isDropping=ageMin===null||ageMin>60;
    let isQuiet=!isDropping&&ageMin>15;
    let isWatched=watchedNodes.has(pk);
    if(isWatched){
      let stateKey=isDropping?'drop':(isQuiet?'quiet':'ok');
      let prev=watchedNodeState[pk];
      if(prev!==undefined&&prev!==stateKey){
        if(stateKey==='drop')showWatchPopup(peer.name||pk.slice(0,8),`Dropping packets / offline (${ageMin??'>60'}m silent)`,false);
        else if(stateKey==='quiet')showWatchPopup(peer.name||pk.slice(0,8),`Went quiet (${ageMin}m since last packet)`,false);
        else showWatchPopup(peer.name||pk.slice(0,8),`Active again — forwarding packets!`,true);
      }
      watchedNodeState[pk]=stateKey;
    }
    let pkPrefix=pk.slice(0,12);
    let relEdges=edges.filter(ed=>JSON.stringify(ed).toLowerCase().includes(pkPrefix));
    let relRx=rxItems.filter(rx=>JSON.stringify(rx).toLowerCase().includes(pkPrefix));
    let observers=[...new Set(relEdges.map(ed=>ed.observer_name||ed.observer||ed.gateway||ed.to_name||ed.from_name).filter(Boolean))];
    let pktToday=Number(peer.packets_today??peer.packet_count??(relEdges.length+relRx.length)??0);
    let statusTxt=ageMin===null?'No recent RF/MQTT':(ageMin<1?'Just now':(ageMin<60?`${ageMin}m ago`:`${Math.round(ageMin/60)}h ${ageMin%60}m ago`));
    let badgeColor=isDropping?'#f87171':(isQuiet?'#fbbf24':'#4ade80');
    let badgeText=isDropping?'Dropping / Silent':(isQuiet?'Quiet':'Active');
    let borderColor=isWatched?(isDropping?'#ef4444':(isQuiet?'#f59e0b':'#22c55e')):'#1e293b';
    let card=document.createElement('div');
    card.style.cssText=`padding:12px;background:#0f172a;border:1px solid ${borderColor};border-radius:10px;display:flex;flex-direction:column;gap:6px`;
    card.innerHTML=`<div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><div style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${isFav?'<span style="color:#fbbf24">★</span> ':''}<strong style="font-size:14px">${dispName}</strong> <span style="font-size:10px;padding:1px 6px;border-radius:4px;background:#1e293b;color:#94a3b8">${roleLabel(peer.role??peer.type)}</span></div><button type="button" class="${isWatched?'':'secondary'}" style="width:auto;padding:4px 10px;font-size:11px;flex-shrink:0" onclick="toggleWatchNode('${pk}')">${isWatched?'🔔 Watching':'🔕 Watch'}</button></div><div style="font-size:12px;color:#94a3b8">Packet Health: <b style="color:${badgeColor}">${badgeText}</b> (${statusTxt})</div><div style="font-size:12px;color:#cbd5e1">Packets seen: <b>${pktToday}</b> · Routes forwarded: <b>${relEdges.length}</b></div><div style="font-size:11px;color:#8b9bb4">Heard by observers: ${observers.length?observers.slice(0,5).join(', ').replace(/</g,'&lt;'):'None logged yet'}</div>`;
    box.appendChild(card);
  });
}
function renderLmRxLog(){
  let box=document.getElementById('lm-rx-list');if(!box)return;
  let q=(document.getElementById('lm-rx-filter')?.value||'').trim().toLowerCase();
  let items=(lmFeedData.rx_items||[]).filter(x=>!String(x.packet_type||'').startsWith('CHAN #'));
  if(q)items=items.filter(x=>JSON.stringify(x).toLowerCase().includes(q));
  let meta=document.getElementById('lm-rx-meta');if(meta)meta.textContent=`Showing ${items.length} recent RX packets`;
  box.replaceChildren();
  if(!items.length){let e=document.createElement('div');e.style.color='#8b9bb4';e.textContent='No RX packets in debug buffer yet.';box.appendChild(e);return;}
  items.slice(0,100).forEach(rx=>{
    let row=document.createElement('div');row.style.cssText='padding:6px 8px;background:#0f172a;border:1px solid #1e293b;border-radius:6px;white-space:pre-wrap;word-break:break-word';
    let ts=rx.timestamp||rx.time||'';
    let ptype=rx.packet_type||rx.route_type||rx.result||'PKT';
    let obs=rx.observer||rx.gateway||rx.origin||'';
    let info=rx.summary||rx.decoded_text||rx.topic||JSON.stringify(rx);
    row.textContent=`[${ts}] ${ptype}${obs?' @ '+obs:''} :: ${info}`;
    box.appendChild(row);
  });
}
async function refreshLiveMapFeeds(){
  try{
    if(typeof peers==='function'&&(!Array.isArray(mapNodes)||!mapNodes.length)){await peers().catch(()=>{});}
    let [rFeed,rPeers]=await Promise.all([
      fetch('/api/livemap-feed').catch(()=>null),
      fetch('/api/peers').catch(()=>null)
    ]);
    if(rFeed&&rFeed.ok)lmFeedData=await rFeed.json();
    if(rPeers&&rPeers.ok){
      let pd=await rPeers.json();
      if(Array.isArray(pd.nodes)){mapNodes=pd.nodes;lmFeedData.saved_nodes=pd.nodes;}
      if(Array.isArray(pd.channels))meshChannels=pd.channels;
      let advList=pd.incoming_adverts||pd.adverts||[];
      lmFeedData.incoming_adverts=Array.isArray(advList)?advList:[];
      if(Array.isArray(advList)&&advList.length){
        let existing=lmFeedData.rx_items||[];
        let advItems=advList.map(a=>({
          timestamp:a.timestamp||a.age||'',
          packet_type:'ADVERT',
          observer:Number(a.hops)===0?'Direct (0 hops)':(a.hops!=null?a.hops+' hops':'RF'),
          summary:`${a.name||a.id||'Node'}${a.snr!=null?' · SNR '+a.snr+' dB':''}${a.role?' ('+a.role+')':''}`
        }));
        lmFeedData.rx_items=[...advItems,...existing];
      }
    }
    let chs=(typeof meshChannels!=='undefined'&&meshChannels.length)?meshChannels.slice(0,6):[{id:'0',name:'Public'}];
    let chRes=await Promise.all(chs.map(c=>fetch('/api/chat-history?target_type=channel&target='+encodeURIComponent(c.id)).then(r=>r.ok?r.json():null).catch(()=>null)));
    let chMsgs=[];
    chRes.forEach((cd,idx)=>{
      if(!cd||!Array.isArray(cd.messages))return;
      let cname=chs[idx].name||('Channel '+chs[idx].id);
      cd.messages.slice(-25).forEach(m=>{
        chMsgs.push({channel:cname,text:m.text||'',timestamp:m.timestamp||'',sort_timestamp:m.sort_timestamp||0,observer:m.snr!=null?'SNR '+m.snr+' dB':'',source:m.direction==='outgoing'?'You':'Radio'});

      });
    });
    if(chMsgs.length){
      chMsgs.sort((a,b)=>(Number(b.sort_timestamp)||0)-(Number(a.sort_timestamp)||0));
      lmFeedData.local_chatter=chMsgs;
    }
  }catch(e){}
  if(Array.isArray(lmFeedData.saved_nodes)&&lmFeedData.saved_nodes.length){try{localStorage.setItem('mc_cached_nodes',JSON.stringify(lmFeedData.saved_nodes));}catch(e){}}
  else{try{let c=JSON.parse(localStorage.getItem('mc_cached_nodes')||'[]');if(c.length)lmFeedData.saved_nodes=c;}catch(e){}}
  if(Array.isArray(lmFeedData.rx_items)&&lmFeedData.rx_items.length){try{localStorage.setItem('mc_cached_rx',JSON.stringify(lmFeedData.rx_items.slice(0,100)));}catch(e){}}
  else{try{let rx=JSON.parse(localStorage.getItem('mc_cached_rx')||'[]');if(rx.length)lmFeedData.rx_items=rx;}catch(e){}}
  renderLmChatter();renderLmMyNodes();renderLmRxLog();renderUnfollowedChannels();renderNeighborLinks();
}
async function quickJoinUnfollowedChannel(name){
  const clean=String(name||'').trim();
  const tag=clean.startsWith('#')?clean:prompt('Enter the #hashtag channel name to join (e.g. #ctmesh):','#');
  if(!tag||!tag.trim())return;
  try{
    const r=await fetch('/api/channels',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({type:'hashtag',name:tag.trim()})});
    const d=await r.json();
    if(!r.ok)throw new Error(d.error||'Could not add channel');
    showToast('Channel Added','Joined '+tag.trim());
    if(typeof peers==='function')await peers();
    refreshLiveMapFeeds();
  }catch(e){showToast('Join Failed',e.message);}
}
let unfollowedMode='named';
function setUnfollowedMode(mode){
  unfollowedMode=(mode==='hashes')?'hashes':'named';
  const btnNamed=document.getElementById('uf-mode-named');
  const btnHashes=document.getElementById('uf-mode-hashes');
  if(btnNamed){
    btnNamed.style.background=unfollowedMode==='named'?'#2563eb':'transparent';
    btnNamed.style.color=unfollowedMode==='named'?'#fff':'#94a3b8';
  }
  if(btnHashes){
    btnHashes.style.background=unfollowedMode==='hashes'?'#2563eb':'transparent';
    btnHashes.style.color=unfollowedMode==='hashes'?'#fff':'#94a3b8';
  }
  renderUnfollowedChannels();
}
function renderUnfollowedChannels(){
  const grid=document.getElementById('lm-unfollowed-grid');
  const badge=document.getElementById('lm-unfollowed-badge');
  const namedBadge=document.getElementById('uf-named-count');
  const hashBadge=document.getElementById('uf-hash-count');
  const list=Array.isArray(lmFeedData.unfollowed_channels)?lmFeedData.unfollowed_channels:[];
  const namedList=list.filter(ch=>String(ch.name||'').startsWith('#'));
  const hashList=list.filter(ch=>!String(ch.name||'').startsWith('#'));
  if(badge)badge.textContent=list.length?`(${list.length})`:'';
  if(namedBadge)namedBadge.textContent=`(${namedList.length})`;
  if(hashBadge)hashBadge.textContent=`(${hashList.length})`;
  if(!grid)return;
  grid.replaceChildren();
  const q=(document.getElementById('lm-uf-search')?.value||'').trim().toLowerCase();
  const baseList=(unfollowedMode==='hashes')?hashList:namedList;
  const activeList=q?baseList.filter(ch=>String(ch.name||'').toLowerCase().includes(q)):baseList;
  if(!activeList.length){
    const emptyMsg=unfollowedMode==='named'
      ?'No named #hashtag channels heard yet (check the Hash-Only tab or add a custom tag).'
      :'No unresolved 1-byte hash channels heard.';
    grid.innerHTML=`<div style="color:#8b9bb4;font-size:12px">${emptyMsg}</div>`;
    return;
  }
  activeList.forEach(ch=>{
    const card=document.createElement('div');
    card.style.cssText='padding:10px 12px;background:#0f172a;border:1px solid #1e293b;border-radius:8px;display:flex;justify-content:space-between;align-items:center;gap:8px';
    const isNamed=String(ch.name||'').startsWith('#');
    card.innerHTML=`<div style="min-width:0"><div style="font-weight:700;font-size:13px;color:#f1f5f9;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${String(ch.name).replace(/</g,'&lt;')}</div><div style="font-size:11px;color:#8b9bb4">${ch.count} pkt${ch.count===1?'':'s'} · ${ch.last_seen||'Active'}</div></div><button type="button" class="secondary" style="width:auto;padding:4px 9px;font-size:11px;flex-shrink:0" onclick="quickJoinUnfollowedChannel('${isNamed?String(ch.name).replace(/'/g,''):''}')">+ Join</button>`;
    grid.appendChild(card);
  });
}
let nbAdvMode='adverts';
function setNbAdvMode(m){
  nbAdvMode=m;
  const bA=document.getElementById('nb-mode-adverts'),bL=document.getElementById('nb-mode-links');
  if(bA){bA.style.background=m==='adverts'?'#2563eb':'transparent';bA.style.color=m==='adverts'?'#fff':'#94a3b8';}
  if(bL){bL.style.background=m==='links'?'#2563eb':'transparent';bL.style.color=m==='links'?'#fff':'#94a3b8';}
  renderNeighborLinks();
}
function fmtAgo(ts){
  const s=Math.max(0,Math.floor(Date.now()/1000-Number(ts||0)));
  if(!ts||s>86400*90)return '—';
  if(s<60)return s+'s ago';
  if(s<3600)return Math.floor(s/60)+'m ago';
  if(s<86400)return Math.floor(s/3600)+'h ago';
  return Math.floor(s/86400)+'d ago';
}
let nbAdvSort={col:'heard',dir:-1};
let nbLinkSort={col:'bottleneck',dir:-1};
function toggleNbSort(mode,col){
  const st=(mode==='adverts')?nbAdvSort:nbLinkSort;
  if(st.col===col){st.dir*=-1;}
  else{st.col=col;st.dir=(col==='name'||col==='hops'||col==='distance')?1:-1;}
  renderNeighborLinks();
}
function nbSortTh(mode,col,label,align){
  const st=(mode==='adverts')?nbAdvSort:nbLinkSort;
  const active=(st.col===col);
  const arrow=active?(st.dir===1?' ▲':' ▼'):' ⇅';
  const colStyle=active?'color:#38bdf8;':'color:#8b9bb4;';
  const alignStyle=align==='right'?'text-align:right;':'text-align:left;';
  return `<th onclick="toggleNbSort('${mode}','${col}')" title="Sort by ${label}" style="padding:6px 8px;${alignStyle}${colStyle}cursor:pointer;user-select:none;white-space:nowrap">${label}<span style="font-size:10px;opacity:${active?'1':'0.45'}">${arrow}</span></th>`;
}
function renderNeighborLinks(){
  const thead=document.getElementById('lm-neighbors-thead'),tbody=document.getElementById('lm-neighbors-tbody'),badge=document.getElementById('lm-neighbors-badge');
  const q=(document.getElementById('lm-nb-search')?.value||'').trim().toLowerCase();
  const advs=Array.isArray(lmFeedData.incoming_adverts)?lmFeedData.incoming_adverts:[],links=Array.isArray(lmFeedData.neighbor_links)?lmFeedData.neighbor_links:[];
  if(badge)badge.textContent=(advs.length||links.length)?`(${advs.length})`: '';
  if(!tbody)return;
  tbody.replaceChildren();
  const linkByKey={};
  links.forEach(nb=>{if(nb.id)linkByKey[String(nb.id).toLowerCase()]=nb;if(nb.name)linkByKey[String(nb.name).toLowerCase()]=nb;});
  if(nbAdvMode==='adverts'){
    if(thead)thead.innerHTML='<tr style="border-bottom:1px solid #1e293b;text-align:left">'+nbSortTh('adverts','name','Node','left')+nbSortTh('adverts','hops','Hops','right')+nbSortTh('adverts','snr','SNR (dB)','right')+nbSortTh('adverts','rssi','RSSI (dBm)','right')+nbSortTh('adverts','twoway','2-Way Link','right')+nbSortTh('adverts','heard','Heard','right')+'</tr>';
    const filtered=(q?advs.filter(a=>String(a.name||a.id||'').toLowerCase().includes(q)):advs).slice();
    const d=nbAdvSort.dir,c=nbAdvSort.col;
    filtered.sort((a,b)=>{
      if(c==='name')return d*String(a.name||a.id||'').localeCompare(String(b.name||b.id||''),undefined,{sensitivity:'base'});
      if(c==='hops')return d*(((a.hops!=null&&Number(a.hops)>=0)?Number(a.hops):999)-((b.hops!=null&&Number(b.hops)>=0)?Number(b.hops):999));
      if(c==='snr')return d*((a.snr!=null?Number(a.snr):-9999)-(b.snr!=null?Number(b.snr):-9999));
      if(c==='rssi')return d*((a.rssi!=null?Number(a.rssi):-9999)-(b.rssi!=null?Number(b.rssi):-9999));
      if(c==='twoway'){
        const nma=String(a.name||a.id||'Node'),nba=linkByKey[String(a.public_key||'').toLowerCase()]||linkByKey[nma.toLowerCase()];
        const nmb=String(b.name||b.id||'Node'),nbb=linkByKey[String(b.public_key||'').toLowerCase()]||linkByKey[nmb.toLowerCase()];
        return d*((nba?Number(nba.we_hear||0)+Number(nba.they_hear_us||0):-1)-(nbb?Number(nbb.we_hear||0)+Number(nbb.they_hear_us||0):-1));
      }
      return d*(Number(a.last_heard||0)-Number(b.last_heard||0));
    });
    if(!filtered.length){tbody.innerHTML='<tr><td colspan="6" style="padding:12px;color:#8b9bb4">No incoming adverts recorded yet.</td></tr>';return;}
    filtered.forEach(a=>{
      const nm=String(a.name||a.id||'Node'),nb=linkByKey[String(a.public_key||'').toLowerCase()]||linkByKey[nm.toLowerCase()];
      const hopsTxt=(a.hops!=null&&Number(a.hops)>=0)?(Number(a.hops)===0?'0 (Direct)':String(a.hops)):'Flood';
      const snrVal=a.snr!=null?Number(a.snr):null,snrCol=snrVal==null?'#94a3b8':(snrVal>=5?'#34d399':(snrVal>=-5?'#fbbf24':'#f87171'));
      const rssiVal=a.rssi!=null?Number(a.rssi):null,twoWay=nb?`${nb.we_hear} / ${nb.they_hear_us}`:'—';
      const tr=document.createElement('tr');tr.style.cssText='border-bottom:1px solid rgba(30,41,59,0.65)';
      const tdNode=document.createElement('td');tdNode.style.cssText='padding:7px 8px;font-weight:600;color:#60a5fa;display:flex;align-items:center;gap:8px';
      const av=typeof nodeRoleAvatar==='function'?nodeRoleAvatar({id:a.id||a.public_key||nm,name:nm,type:a.type},true):null;
      if(av){av.style.width='22px';av.style.height='22px';av.style.fontSize='11px';av.style.flexShrink='0';tdNode.appendChild(av);}
      const nmSpan=document.createElement('span');nmSpan.textContent=nm;tdNode.appendChild(nmSpan);
      tr.appendChild(tdNode);
      tr.insertAdjacentHTML('beforeend',`<td style="padding:7px 8px;text-align:right;color:#e2e8f0">${hopsTxt}</td><td style="padding:7px 8px;text-align:right;font-weight:700;color:${snrCol}">${snrVal!=null?snrVal.toFixed(2)+' dB':'—'}</td><td style="padding:7px 8px;text-align:right;color:#e2e8f0">${rssiVal!=null?rssiVal+' dBm':'—'}</td><td style="padding:7px 8px;text-align:right;color:#cbd5e1">${twoWay}</td><td style="padding:7px 8px;text-align:right;color:#94a3b8">${fmtAgo(a.last_heard)}</td>`);
      tbody.appendChild(tr);
    });
    return;
  }
  if(thead)thead.innerHTML='<tr style="border-bottom:1px solid #1e293b;text-align:left"><th style="padding:6px 8px;color:#8b9bb4">#</th>'+nbSortTh('links','name','Neighbor','left')+nbSortTh('links','we_hear','We Hear','right')+nbSortTh('links','they_hear_us','They Hear Us','right')+nbSortTh('links','bottleneck','Bottleneck','right')+nbSortTh('links','distance','Distance (mi)','right')+'</tr>';
  const rows=(q?links.filter(nb=>String(nb.name||nb.id||'').toLowerCase().includes(q)):links).slice();
  const ld=nbLinkSort.dir,lc=nbLinkSort.col;
  rows.sort((a,b)=>{
    if(lc==='name')return ld*String(a.name||a.id||'').localeCompare(String(b.name||b.id||''),undefined,{sensitivity:'base'});
    if(lc==='we_hear')return ld*(Number(a.we_hear||0)-Number(b.we_hear||0));
    if(lc==='they_hear_us')return ld*(Number(a.they_hear_us||0)-Number(b.they_hear_us||0));
    if(lc==='distance')return ld*((a.distance_mi!=null?Number(a.distance_mi):999999)-(b.distance_mi!=null?Number(b.distance_mi):999999));
    return ld*(Number(a.bottleneck||0)-Number(b.bottleneck||0));
  });
  if(!rows.length){tbody.innerHTML='<tr><td colspan="6" style="padding:12px;color:#8b9bb4">No two-way neighbor link statistics collected yet.</td></tr>';return;}
  rows.forEach((nb,idx)=>{
    const bn=Number(nb.bottleneck||0),dots=bn>=10?'<span style="color:#34d399">•••</span>':(bn>=3?'<span style="color:#fbbf24">••</span>':'<span style="color:#f87171">•</span>');
    const tr=document.createElement('tr');tr.style.cssText='border-bottom:1px solid rgba(30,41,59,0.65)';
    tr.innerHTML=`<td style="padding:7px 8px;color:#8b9bb4">${idx+1}</td><td style="padding:7px 8px;font-weight:600;color:#60a5fa">${String(nb.name||nb.id).replace(/</g,'&lt;')}</td><td style="padding:7px 8px;text-align:right;color:#e2e8f0">${nb.we_hear}</td><td style="padding:7px 8px;text-align:right;color:#e2e8f0">${nb.they_hear_us}</td><td style="padding:7px 8px;text-align:right;font-weight:700">${bn} ${dots}</td><td style="padding:7px 8px;text-align:right;color:#cbd5e1">${nb.distance_mi!=null?nb.distance_mi.toFixed(1)+' mi':'—'}</td>`;
    tbody.appendChild(tr);
  });
}
async function syncLiveMapToggle(){
  let cb=document.getElementById('lm-service-toggle'),lbl=document.getElementById('lm-service-label'),fr=document.getElementById('livemap-frame');
  try{
    let r=await fetch('/api/livemap/service',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'status'})});
    let d=await r.json();
    let on=Boolean(d.running);
    if(cb)cb.checked=on;
    if(lbl)lbl.textContent=on?'Service ON':'Paused (0% CPU)';
    if(fr){
      if(on&&(!fr.src||fr.src==='about:blank'))fr.src='http://'+location.hostname+':47320/?_='+Date.now();
      else if(!on)fr.src='about:blank';
    }
  }catch(_e){}
}
async function toggleLiveMapService(checked){
  let cb=document.getElementById('lm-service-toggle'),lbl=document.getElementById('lm-service-label'),fr=document.getElementById('livemap-frame');
  if(cb)cb.disabled=true;
  if(lbl)lbl.textContent=checked?'Starting...':'Pausing...';
  try{
    let r=await fetch('/api/livemap/service',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:checked?'start':'stop'})});
    let d=await r.json();
    let on=Boolean(d.running);
    if(cb)cb.checked=on;
    if(lbl)lbl.textContent=on?'Service ON':'Paused (0% CPU)';
    if(fr){
      if(on)fr.src='http://'+location.hostname+':47320/?_='+Date.now();
      else fr.src='about:blank';
    }
  }catch(_e){
    if(lbl)lbl.textContent='Error';
  }finally{
    if(cb)cb.disabled=false;
  }
}
async function openLiveMap(){
  await syncLiveMapToggle();
  if(typeof refreshLiveMapFeeds==='function'){try{refreshLiveMapFeeds();}catch(_e){}if(!lmPollTimer)lmPollTimer=setInterval(()=>{try{refreshLiveMapFeeds();}catch(_e){}},15000);}
}function reloadLiveMap(){let fr=document.getElementById('livemap-frame');if(fr)fr.src='http://'+location.hostname+':47320/?_='+Date.now();}async function startOpenWebRx(){let btn=document.getElementById('owrx-start-btn'),st=document.getElementById('owrx-status'),fr=document.getElementById('owrx-frame');if(btn)btn.disabled=true;if(st)st.textContent='Pausing NOAA SAME monitor and starting OpenWebRX+ on port 8073...';try{let r=await fetch('/api/openwebrx/start',{method:'POST'}),d=await r.json();if(!r.ok)throw new Error(d.error||'Failed to start OpenWebRX+');if(fr){fr.hidden=false;fr.src='http://'+location.hostname+':8073/';}if(st)st.textContent='OpenWebRX+ running on :8073 (NOAA SAME paused). Click Stop when finished to resume NOAA alerts.';}catch(e){if(st)st.textContent='Error: '+e.message;}finally{if(btn)btn.disabled=false;}}
async function stopOpenWebRx(){let st=document.getElementById('owrx-status'),fr=document.getElementById('owrx-frame');if(fr){fr.src='about:blank';fr.hidden=true;}if(st)st.textContent='Stopping OpenWebRX+ and resuming NOAA SAME alert monitor...';await fetch('/api/openwebrx/stop',{method:'POST'}).catch(()=>{});if(st)st.textContent='Stopped (0% CPU). NOAA SAME alert monitor resumed.';}
async function stopSdrLive(resumeSame=true){['noaa-live-audio','sdr-analyzer-audio'].forEach(id=>{let a=document.getElementById(id);if(a){a.pause();a.removeAttribute('src');a.load();}});if(resumeSame){await fetch('/api/sdr/stop',{method:'POST'}).catch(()=>{});}let s1=document.getElementById('noaa-live-status');if(s1)s1.textContent='Stopped (SAME alert monitor resumed)';let s2=document.getElementById('sdr-analyzer-status');if(s2)s2.textContent='Stopped';}
async function tuneNoaaLive(freq,label){await stopSdrLive(false);let gain=document.getElementById('noaa-gain')?.value||40;let a=document.getElementById('noaa-live-audio'),st=document.getElementById('noaa-live-status');if(st)st.textContent='Connecting SDR to '+label+'...';if(a){a.volume=1.0;let sq=document.getElementById('noaa-squelch')?.value||0;a.src='/api/sdr/stream?freq='+encodeURIComponent(freq)+'&mod=fm&gain='+encodeURIComponent(gain)+'&squelch='+encodeURIComponent(sq)+'&_='+Date.now();a.onplaying=()=>{if(st)st.textContent='Playing live: '+label;};a.play().catch(e=>{if(st)st.textContent='Click Play on the audio bar ('+e.message+')';});}}
function setSdrPreset(freq,mod){document.getElementById('sdr-freq-input').value=freq;document.getElementById('sdr-mod-select').value=mod;tuneSdrAnalyzer();}
async function tuneSdrAnalyzer(){await stopSdrLive(false);let freq=document.getElementById('sdr-freq-input').value.trim()||'162.475M',mod=document.getElementById('sdr-mod-select').value||'fm',gain=document.getElementById('sdr-gain-input').value||40,sq=document.getElementById('sdr-squelch-input').value||0;let a=document.getElementById('sdr-analyzer-audio'),st=document.getElementById('sdr-analyzer-status');if(st)st.textContent='Tuning SDR to '+freq+' ('+mod.toUpperCase()+')...';if(a){a.volume=1.0;a.src='/api/sdr/stream?freq='+encodeURIComponent(freq)+'&mod='+encodeURIComponent(mod)+'&gain='+encodeURIComponent(gain)+'&squelch='+encodeURIComponent(sq)+'&_='+Date.now();a.onplaying=()=>{if(st)st.textContent='Playing live: '+freq+' ('+mod.toUpperCase()+')';};a.play().catch(e=>{if(st)st.textContent='Click Play on the audio bar ('+e.message+')';});}}
async function runSdrSweep(){stopSdrLive();let btn=document.getElementById('sdr-sweep-btn'),st=document.getElementById('sdr-sweep-status'),span=document.getElementById('sdr-sweep-span').value.trim()||'162.35M:162.60M:5k',gain=document.getElementById('sdr-gain-input')?.value||40;btn.disabled=true;st.textContent='Scanning '+span+'...';try{let r=await fetch('/api/sdr/scan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({span,gain})}),d=await r.json();if(!r.ok)throw new Error(d.error||'Sweep failed');let bins=d.bins||[];st.textContent='Captured '+bins.length+' bins across '+span;let c=document.getElementById('sdr-spectrum-canvas'),ctx=c.getContext('2d'),w=c.width,h=c.height;ctx.clearRect(0,0,w,h);if(bins.length<2)return;let dbs=bins.map(b=>b.db),lo=Math.min(...dbs)-2,hi=Math.max(...dbs)+2,rng=Math.max(1,hi-lo);ctx.strokeStyle='rgba(54,209,220,0.9)';ctx.lineWidth=2;ctx.beginPath();bins.forEach((b,i)=>{let x=(i/(bins.length-1))*(w-40)+20,y=h-24-((b.db-lo)/rng)*(h-44);i?ctx.lineTo(x,y):ctx.moveTo(x,y);});ctx.stroke();let peak=bins.reduce((a,b)=>b.db>a.db?b:a,bins);ctx.fillStyle='#e2f1f8';ctx.font='12px monospace';ctx.fillText('Start: '+bins.mhz+' MHz',20,h-6);ctx.fillText('Peak: '+peak.mhz+' MHz ('+peak.db+' dB)',w/2-90,16);ctx.fillText('End: '+bins[bins.length-1].mhz+' MHz',w-155,h-6);}catch(e){st.textContent=e.message;}finally{btn.disabled=false;}}
async function runNoaaCaptureNow(){let btn=document.getElementById("noaa-test-btn"),st=document.getElementById("noaa-settings-status");btn.disabled=true;st.dataset.state="";st.textContent="Capturing 90s of NOAA audio & summarizing...";try{let r=await fetch("/api/noaa-test",{method:"POST"}),d=await r.json();if(!r.ok)throw new Error(d.error||"Failed");st.dataset.state="success";st.textContent="Sent: "+d.summary;}catch(err){st.dataset.state="error";st.textContent=err.message;}finally{btn.disabled=false;}}
async function loadLocalWeather(){let temperature=document.getElementById('weather-temperature'),condition=document.getElementById('weather-condition'),location=document.getElementById('weather-location'),extra=document.getElementById('weather-extra'),widget=document.getElementById('banner-item-weather');condition.textContent='Loading';try{let response=await fetch('/api/local-weather'),data=await response.json();if(!response.ok)throw new Error(data.error||'Weather unavailable');temperature.textContent=Math.round(data.temperature_f)+'°F';condition.textContent=data.condition;location.textContent=data.short_location||data.location;if(extra)extra.textContent=[data.humidity!=null?'💧'+Math.round(data.humidity)+'%':'',data.wind_mph!=null?'💨'+Math.round(data.wind_mph)+' mph':''].filter(Boolean).join(' ');if(widget)widget.title=data.location;renderWeatherIcon(data.weather_code,data.condition)}catch(error){temperature.textContent='--°F';condition.textContent=error.message.includes('Enter a city')?'Set location':'Unavailable';if(extra)extra.textContent='';location.textContent=appConfig.weather.city?(appConfig.weather.state?appConfig.weather.city+', '+appConfig.weather.state:appConfig.weather.city):'Location not set';if(widget)widget.title=location.textContent;renderWeatherIcon(null,condition.textContent)}}
async function loadAppConfig(){try{let response=await fetch('/api/config'),data=await response.json();if(!response.ok)throw new Error(data.error||'Settings could not be loaded');appConfig=data;syncConfigControls();if(new URLSearchParams(window.location.search).get('preview')==='tron')applyTheme('tron',false);loadLocalWeather();maybeCheckForUpdates()}catch(error){let statusMessage=document.getElementById('preferences-status');statusMessage.dataset.state='error';statusMessage.textContent=error.message}}
async function saveAppConfig(config,statusId='preferences-status'){let statusMessage=document.getElementById(statusId);statusMessage.dataset.state='';statusMessage.textContent='Saving config.json...';try{let response=await fetch('/api/config',{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify(config)}),data=await response.json();if(!response.ok)throw new Error(data.error||'Settings could not be saved');appConfig=data;syncConfigControls();if(statusId==='config-status'){document.getElementById('config-json-editor').value=JSON.stringify(appConfig,null,2);configEditorLoaded=true}statusMessage.textContent='Saved to config.json.';statusMessage.dataset.state='success'}catch(error){statusMessage.textContent=error.message;statusMessage.dataset.state='error'}}
async function savePreference(key,value){await saveAppConfig({...appConfig,[key]:value})}

async function loadLedBannerSettings() {
  try {
    const r = await fetch('/api/led-banner', { credentials: 'same-origin' });
    if (!r.ok) return;
    const d = await r.json();
    const modeEl = document.getElementById('led-banner-mode');
    const dmEl = document.getElementById('led-notify-dms');
    const chEl = document.getElementById('led-notify-channels');
    const colEl = document.getElementById('led-banner-color');
    const spdEl = document.getElementById('led-banner-speed');
    const stEl = document.getElementById('led-banner-status');
    if (modeEl && d.mode) modeEl.value = d.mode;
    if (dmEl && typeof d.notify_dms === 'boolean') dmEl.checked = d.notify_dms;
    if (chEl && typeof d.notify_channels === 'boolean') chEl.checked = d.notify_channels;
    if (colEl && d.color) colEl.value = d.color;
    if (spdEl && d.speed !== undefined) {
      const target = String(d.speed);
      let best = spdEl.options[0]?.value || '0.6';
      let diff = 999;
      for (const opt of spdEl.options) {
        const curDiff = Math.abs(parseFloat(opt.value) - parseFloat(target));
        if (curDiff < diff) { diff = curDiff; best = opt.value; }
      }
      spdEl.value = best;
    }
    if (stEl && d.last_status && d.last_status.startsWith('Upload err')) {
      stEl.textContent = d.last_status;
      stEl.dataset.state = 'error';
    } else if (stEl && !stEl.dataset.state) {
      stEl.textContent = '';
    }
  } catch (e) {}
}

async function saveLedBannerSettings(extra = {}) {
  const modeEl = document.getElementById('led-banner-mode');
  const dmEl = document.getElementById('led-notify-dms');
  const chEl = document.getElementById('led-notify-channels');
  const colEl = document.getElementById('led-banner-color');
  const spdEl = document.getElementById('led-banner-speed');
  const stEl = document.getElementById('led-banner-status');
  const payload = Object.assign({
    mode: modeEl ? modeEl.value : 'both',
    notify_dms: dmEl ? dmEl.checked : true,
    notify_channels: chEl ? chEl.checked : true,
    color: colEl ? colEl.value : 'cyan',
    speed: spdEl ? parseFloat(spdEl.value || '0.6') : 0.6
  }, extra);
  const headers = { 'Content-Type': 'application/json' };
  const csrfMeta = document.querySelector('meta[name="csrf-token"]');
  const csrfToken = (typeof window.csrfToken === 'string' && window.csrfToken) || (csrfMeta && csrfMeta.content) || '';
  if (csrfToken) {
    headers['X-CSRF-Token'] = csrfToken;
    payload.csrf = csrfToken;
  }
  if (stEl) {
    stEl.dataset.state = '';
    stEl.textContent = extra.test_text ? 'Queuing message for CoolLEDUX...' : 'Saving LED Banner settings...';
  }
  try {
    const r = await fetch('/api/led-banner', {
      method: 'POST',
      credentials: 'same-origin',
      headers,
      body: JSON.stringify(payload)
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || ('Save failed (HTTP ' + r.status + ')'));
    if (stEl) {
      stEl.textContent = extra.test_text
        ? 'Queued "' + extra.test_text + '" for CoolLEDUX sign.'
        : 'Saved to led_banner.json.';
      stEl.dataset.state = 'success';
    }
    if (extra.test_text) setTimeout(loadLedBannerSettings, 4500);
  } catch (err) {
    if (stEl) {
      stEl.textContent = err.message || 'Network error saving LED Banner settings.';
      stEl.dataset.state = 'error';
    }
  }
}

function sendCustomLedBanner() {
  const inp = document.getElementById('led-banner-custom');
  const loopEl = document.getElementById('led-custom-loop');
  const spdEl = document.getElementById('led-banner-speed');
  const colEl = document.getElementById('led-banner-color');
  const text = inp ? inp.value.trim() : '';
  if (!text) return;
  saveLedBannerSettings({
    test_text: text,
    loop_custom: !!(loopEl && loopEl.checked),
    speed: spdEl ? parseFloat(spdEl.value || '0.6') : 0.6,
    color: colEl ? colEl.value : 'cyan'
  });
  if (inp) inp.value = '';
}

document.addEventListener('DOMContentLoaded', () => {
  loadLedBannerSettings();
});

function botTerminalLine(cls,text){let out=document.getElementById('bot-terminal-output'),line=document.createElement('div');line.className=cls;line.textContent=text;out.appendChild(line);out.scrollTop=out.scrollHeight;return line}
async function typewriterEffect(element,text,speed=30){let index=0;element.textContent='';return new Promise(resolve=>{let interval=setInterval(()=>{if(index<text.length){element.textContent+=text[index];element.parentElement.scrollTop=element.parentElement.scrollHeight;index++}else{clearInterval(interval);resolve()}},speed)})}
async function sendBotTerminal(event){event.preventDefault();let input=document.getElementById('bot-terminal-text'),send=document.getElementById('bot-terminal-send'),message=input.value.trim();if(!message)return;input.value='';botTerminalLine('you','> '+message);send.disabled=true;let pending=botTerminalLine('sys','thinking...');try{let response=await fetch('/api/bot-console',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({message})}),data=await response.json();pending.remove();if(!response.ok)throw new Error(data.error||'Request failed');let botLine=botTerminalLine('bot','');await typewriterEffect(botLine,data.reply||'(no reply)',30)}catch(error){pending.remove();botTerminalLine('err','Error: '+error.message)}finally{send.disabled=false;input.focus()}}
async function clearBotTerminal(){document.getElementById('bot-terminal-output').replaceChildren();try{await fetch('/api/bot-console',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({reset:true})})}catch(error){}}
let _botReplySelectedTargets=[];
function renderBotReplySelectedTargets(){
  let box=document.getElementById('bot-reply-selected-targets');if(!box)return;
  box.replaceChildren();
  if(!_botReplySelectedTargets.length){
    let empty=document.createElement('span');empty.className='settings-description';empty.textContent='All channels, room servers, and nodes allowed (default).';box.appendChild(empty);return;
  }
  _botReplySelectedTargets.forEach((item,idx)=>{
    let chip=document.createElement('span');chip.style.cssText='display:inline-flex;align-items:center;gap:6px;padding:4px 9px;border-radius:999px;border:1px solid var(--border);background:var(--panel-bg);font-size:12px';
    let lbl=document.createElement('span');lbl.textContent=`${item.label} (${item.kind==='channel'?'Channel':(item.kind==='room'?'Room Server':'Node')})`;
    let rm=document.createElement('button');rm.type='button';rm.className='secondary';rm.textContent='×';rm.style.cssText='padding:0 5px;font-size:12px;line-height:1.2';
    rm.onclick=()=>{_botReplySelectedTargets.splice(idx,1);renderBotReplySelectedTargets();};
    chip.append(lbl,rm);box.appendChild(chip);
  });
}
function renderBotReplyTargetSuggestions(){
  let inp=document.getElementById('bot-reply-target-search'),sug=document.getElementById('bot-reply-target-suggestions');
  if(!inp||!sug)return;
  let q=inp.value.trim().toLowerCase();
  let cands=_noaaAllCandidates().filter(c=>!_botReplySelectedTargets.some(s=>s.kind===c.kind&&s.target.toLowerCase()===c.target.toLowerCase())&&(!q||c.label.toLowerCase().includes(q)||c.target.toLowerCase().includes(q)));
  sug.replaceChildren();
  if(!cands.length){sug.hidden=true;return;}
  cands.slice(0,25).forEach(c=>{
    let btn=document.createElement('button');btn.type='button';btn.className='secondary';
    btn.style.cssText='text-align:left;padding:6px 8px;font-size:12px;display:flex;justify-content:space-between;align-items:center';
    btn.innerHTML=`<span>${c.label}</span><small style="opacity:0.7">${c.kind==='channel'?'Channel':(c.kind==='room'?'Room Server':'Node')}</small>`;
    btn.onclick=()=>{_botReplySelectedTargets.push({kind:c.kind,target:c.target,label:c.label});inp.value='';sug.hidden=true;renderBotReplySelectedTargets();};
    sug.appendChild(btn);
  });
  sug.hidden=false;
}
function syncBotReplyTargetControls(){
  let rt=((appConfig&&appConfig.bot)&&appConfig.bot.reply_targets)||{};
  let cands=_noaaAllCandidates();
  let findLbl=(kind,t)=>{let m=cands.find(c=>c.kind===kind&&c.target.toLowerCase()===String(t).toLowerCase());return m?m.label:String(t);};
  _botReplySelectedTargets=[];
  (Array.isArray(rt.channels)?rt.channels:[]).forEach(c=>_botReplySelectedTargets.push({kind:'channel',target:String(c),label:findLbl('channel',c)}));
  (Array.isArray(rt.room_servers)?rt.room_servers:[]).forEach(r=>_botReplySelectedTargets.push({kind:'room',target:String(r),label:findLbl('room',r)}));
  (Array.isArray(rt.nodes)?rt.nodes:[]).forEach(n=>_botReplySelectedTargets.push({kind:'node',target:String(n),label:findLbl('node',n)}));
  renderBotReplySelectedTargets();
}
document.addEventListener('click',e=>{
  let inp=document.getElementById('bot-reply-target-search'),sug=document.getElementById('bot-reply-target-suggestions');
  if(sug&&inp&&!sug.contains(e.target)&&e.target!==inp)sug.hidden=true;
});
async function saveBotSettings(event){event.preventDefault();let name=document.getElementById('bot-name').value.trim(),personality=document.getElementById('bot-personality').value.trim(),responseLength=document.getElementById('bot-response-length').value,greetNewUsers=document.getElementById('bot-greet-new-users').checked,statusMessage=document.getElementById('bot-settings-status');if(!name||!personality){statusMessage.textContent='Enter a bot name and personality.';statusMessage.dataset.state='error';return}let reply_targets={channels:_botReplySelectedTargets.filter(x=>x.kind==='channel').map(x=>Number(x.target)),room_servers:_botReplySelectedTargets.filter(x=>x.kind==='room').map(x=>x.target),nodes:_botReplySelectedTargets.filter(x=>x.kind==='node').map(x=>x.target)};await saveAppConfig({...appConfig,bot:{...appConfig.bot,name,personality,response_length:responseLength,greet_new_users:greetNewUsers,reply_targets}},'bot-settings-status')}
async function changeDashboardPassword(event){event.preventDefault();let form=event.currentTarget,currentPassword=document.getElementById('dashboard-current-password').value,newPassword=document.getElementById('dashboard-new-password').value,confirmPassword=document.getElementById('dashboard-confirm-password').value,statusMessage=document.getElementById('dashboard-password-status'),submitButton=form.querySelector('button[type="submit"]');statusMessage.dataset.state='';if(newPassword!==confirmPassword){statusMessage.textContent='New passwords do not match.';statusMessage.dataset.state='error';return}submitButton.disabled=true;statusMessage.textContent='Changing dashboard password...';try{let response=await fetch('/api/password',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({current_password:currentPassword,new_password:newPassword,confirm_password:confirmPassword})}),data=await response.json();if(!response.ok)throw new Error(data.error||'Password could not be changed');statusMessage.textContent='Dashboard password changed.';statusMessage.dataset.state='success'}catch(error){statusMessage.textContent=error.message;statusMessage.dataset.state='error'}finally{form.reset();submitButton.disabled=false}}
async function saveGreetingSetting(enabled){let checkbox=document.getElementById('bot-greet-new-users'),statusMessage=document.getElementById('bot-settings-status');if(enabled&&!appConfig.bot.greet_channel){checkbox.checked=false;statusMessage.textContent='Send /greet on in the channel where you want greetings sent.';statusMessage.dataset.state='error';return}await saveAppConfig({...appConfig,bot:{...appConfig.bot,greet_new_users:enabled}},'bot-settings-status')}
async function saveWeatherLocation(event){event.preventDefault();let city=document.getElementById('weather-city').value.trim(),state=document.getElementById('weather-state').value.trim();if(!city){let statusMessage=document.getElementById('weather-settings-status');statusMessage.textContent='Enter a city.';statusMessage.dataset.state='error';return}await saveAppConfig({...appConfig,weather:{city,state}},'weather-settings-status');if(document.getElementById('weather-settings-status').dataset.state==='success')loadLocalWeather()}
async function saveOllamaSettings(event){event.preventDefault();let scheduleEnabled=document.getElementById('ollama-schedule-enabled').checked,startTime=document.getElementById('ollama-schedule-start').value,endTime=document.getElementById('ollama-schedule-end').value,statusMessage=document.getElementById('ollama-settings-status');if(scheduleEnabled&&(!startTime||!endTime)){statusMessage.textContent='Set both a start and end time.';statusMessage.dataset.state='error';return}await saveAppConfig({...appConfig,ollama:{schedule_enabled:scheduleEnabled,start_time:startTime||'07:00',end_time:endTime||'17:00'}},'ollama-settings-status')}
async function loadConfigEditor(){let statusMessage=document.getElementById('config-status');statusMessage.dataset.state='';statusMessage.textContent='Loading config.json...';try{let response=await fetch('/api/config'),data=await response.json();if(!response.ok)throw new Error(data.error||'config.json could not be loaded');appConfig=data;syncConfigControls();document.getElementById('config-json-editor').value=JSON.stringify(appConfig,null,2);configEditorLoaded=true;statusMessage.textContent='Loaded config.json.'}catch(error){statusMessage.textContent=error.message;statusMessage.dataset.state='error'}}
async function saveConfigFile(){let statusMessage=document.getElementById('config-status'),config;try{config=JSON.parse(document.getElementById('config-json-editor').value)}catch(error){statusMessage.textContent='Invalid JSON: '+error.message;statusMessage.dataset.state='error';return}await saveAppConfig(config,'config-status')}
async function restartDashboard(){let button=document.getElementById('restart-dashboard-button'),statusMessage=document.getElementById('config-status');button.disabled=true;statusMessage.dataset.state='';statusMessage.textContent='Restarting dashboard...';try{await fetch('/api/restart',{method:'POST'})}catch(error){}let attempts=0;async function waitForDashboard(){try{let response=await fetch('/api/status',{cache:'no-store'});if(response.ok){window.location.reload();return}}catch(error){}attempts++;if(attempts>=40){statusMessage.textContent='Dashboard did not restart. Start it again from the terminal.';statusMessage.dataset.state='error';button.disabled=false;return}setTimeout(waitForDashboard,500)}setTimeout(waitForDashboard,500)}
async function updateApp(){let button=document.getElementById('update-app-button'),statusMessage=document.getElementById('config-status');button.disabled=true;statusMessage.dataset.state='';statusMessage.textContent='Checking repository for updates...';try{let response=await fetch('/api/update',{method:'POST'}),data=await response.json();if(!response.ok)throw new Error(data.error||'App update failed');statusMessage.textContent=data.message||'Update complete.';if(!data.updated){button.disabled=false;return}let attempts=0;async function waitForUpdatedDashboard(){try{let health=await fetch('/api/status',{cache:'no-store'});if(health.ok){window.location.reload();return}}catch(error){}attempts++;if(attempts>=40){statusMessage.textContent='Update installed, but the dashboard did not restart. Start it again from the terminal.';statusMessage.dataset.state='error';button.disabled=false;return}setTimeout(waitForUpdatedDashboard,500)}setTimeout(waitForUpdatedDashboard,700)}catch(error){statusMessage.textContent=error.message;statusMessage.dataset.state='error';button.disabled=false}}
async function saveAutoUpdateSetting(){await saveAppConfig({...appConfig,auto_update:{enabled:document.getElementById('auto-update-enabled').checked}},'config-status')}
async function maybeCheckForUpdates(){if(!appConfig.auto_update||!appConfig.auto_update.enabled)return;try{let response=await fetch('/api/update/check'),data=await response.json();if(!response.ok)return;if(data.update_available&&confirm('An update is available for the MeshCore AI Bot. Update now? The dashboard will restart.'))await updateApp()}catch(error){}}
function loadFavoriteNodes(){try{let saved=JSON.parse(localStorage.getItem('meshcore-favorite-nodes')||'[]');if(Array.isArray(saved))favoriteNodeIds=new Set(saved.map(String))}catch(error){favoriteNodeIds=new Set()}}
function toggleNodeFavorite(id){let normalized=String(id);if(favoriteNodeIds.has(normalized))favoriteNodeIds.delete(normalized);else favoriteNodeIds.add(normalized);localStorage.setItem('meshcore-favorite-nodes',JSON.stringify([...favoriteNodeIds]));renderConversationTargets('node');renderKnownPeers();renderMapMarkers()}
function createNodeFavoriteButton(id){let favorite=document.createElement('button'),isFavorite=favoriteNodeIds.has(String(id));favorite.type='button';favorite.className='favorite-toggle';favorite.textContent=isFavorite?'★':'☆';favorite.title=isFavorite?'Remove from favorites':'Add to favorites';favorite.setAttribute('aria-label',favorite.title);favorite.setAttribute('aria-pressed',String(isFavorite));favorite.onclick=()=>toggleNodeFavorite(id);return favorite}
function fields(){let t=connection_type.value,bp=document.getElementById('ble_pin');if(bp)bp.value=appConfig.connection?.ble_pin||'';document.getElementById('ble-field').style.display=t==='bluetooth'?'block':'none';document.getElementById('serial-field').style.display=t==='serial'?'block':'none';updateKnownDevicesList()}
function updateKnownDevicesList(){let section=document.getElementById('known-devices-section'),list=document.getElementById('known-devices-list');if(!section||!list)return;let known=[...new Set([...(appConfig?.known_devices||[]),...(appConfig?.connection?.ble_mac?[appConfig.connection.ble_mac]:[])])];section.hidden=known.length===0;list.replaceChildren();for(let device of known){let item=document.createElement('div');item.className='model-card';let info=document.createElement('div');info.className='known-device-info';let label=document.createElement('strong');label.className='model-card-name';label.textContent=appConfig.known_device_names?.[device]||'Name unavailable';let address=document.createElement('span');address.className='known-device-address';address.textContent=device;let btn=document.createElement('button');btn.type='button';btn.textContent='Forget';btn.className='secondary';btn.onclick=()=>forgetDevice(device);info.append(label,address);item.append(info,btn);list.appendChild(item)}}
async function forgetDevice(device_mac){if(!confirm(`Forget device ${device_mac}? It will no longer auto-connect.`))return;try{let r=await fetch('/api/forget-device',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({device_mac})}),d=await r.json();if(!r.ok)throw new Error(d.error||'Failed to forget device');appConfig.known_devices=d.known_devices;if(appConfig.connection.ble_mac===device_mac){appConfig.connection.ble_mac='';appConfig.connection.ble_pin='';let deviceSelect=document.getElementById('ble_mac');if(deviceSelect)deviceSelect.value=''}updateKnownDevicesList()}catch(error){alert('Error: '+error.message)}}
async function scanDevices(kind){let bluetooth=kind==='bluetooth',select=document.getElementById(bluetooth?'ble_mac':'serial_port'),button=document.getElementById(bluetooth?'ble-scan':'serial-scan'),statusMessage=document.getElementById(bluetooth?'ble-scan-status':'serial-scan-status'),previous=select.value;button.disabled=true;button.textContent='Scanning';statusMessage.dataset.state='';statusMessage.textContent='Searching for available devices...';try{let response=await fetch('/api/scan/'+kind),data=await response.json();if(!response.ok)throw new Error(data.error||'Device scan failed');let devices=bluetooth?data.devices:data.ports;select.replaceChildren(new Option(bluetooth?'Select a Bluetooth device':'Select a serial port',''));for(let device of devices){let label=bluetooth?`${device.name} (${device.address})`:`${device.device} - ${device.description||'Serial port'}`;select.add(new Option(label,bluetooth?device.address:device.device))}if(previous&&[...select.options].some(option=>option.value===previous))select.value=previous;statusMessage.textContent=devices.length?`Found ${devices.length} device(s). Select one to connect.`:'No devices found. Check that the radio is powered and discoverable.'}catch(error){statusMessage.dataset.state='error';statusMessage.textContent=error.message}finally{button.disabled=false;button.textContent='Scan'}}
function scanBluetooth(){return scanDevices('bluetooth')}
function scanSerial(){return scanDevices('serial')}
async function status(){let r=await fetch('/api/status'),d=await r.json();if(d.current_datetime){let parsed=Date.parse(d.current_datetime);if(!Number.isNaN(parsed))window._srvClockOffset=parsed-Date.now();}let b=document.getElementById('status');b.textContent=d.is_connected?'CONNECTED':'DISCONNECTED';b.className='header-status '+(d.is_connected?'connected':'disconnected');if(Array.isArray(d.known_devices)&&d.known_device_names&&(JSON.stringify(appConfig.known_devices)!==JSON.stringify(d.known_devices)||JSON.stringify(appConfig.known_device_names)!==JSON.stringify(d.known_device_names))){appConfig.known_devices=d.known_devices;appConfig.known_device_names=d.known_device_names;updateKnownDevicesList()}document.getElementById('console').innerText=d.logs.join('\n');handleTraceEvents(d.trace_events||[]);renderOllamaPower(d.ollama_running);handleIncomingNotifications(d)}
let ollamaToggleBusy=false;
function renderOllamaPower(running){let button=document.getElementById('ollama-power-toggle'),status=document.getElementById('ollama-power-status');if(!button||ollamaToggleBusy)return;button.textContent=running?'Turn off':'Turn on';status.textContent=running?'Running. Turn it off between chats to save power.':'Stopped to save power. Replies will fail until it is turned back on.'}
async function toggleOllama(){let button=document.getElementById('ollama-power-toggle'),status=document.getElementById('ollama-power-status'),running=button.textContent.trim()==='Turn off';ollamaToggleBusy=true;button.disabled=true;status.textContent=running?'Stopping Ollama...':'Starting Ollama...';try{let r=await fetch('/api/ollama/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:!running})}),d=await r.json();if(!r.ok)throw new Error(d.error||'Could not change Ollama state');ollamaToggleBusy=false;renderOllamaPower(d.ollama_running);loadOllamaModels()}catch(error){ollamaToggleBusy=false;status.textContent=error.message}finally{button.disabled=false}}
async function loadOllamaModels(){let listEl=document.getElementById('installed-models-list');if(!listEl)return;try{let res=await fetch('/api/ollama/models');let data=await res.json();if(!res.ok)throw new Error(data.error||'Failed to load models');let models=data.models||[];let currentModel=appConfig.model||data.selected_model;if(!data.ollama_running){listEl.innerHTML='<p class="map-empty">Ollama server is currently stopped. Turn it on above to view or manage models.</p>';return}if(models.length===0){listEl.innerHTML='<p class="map-empty">No models installed in Ollama yet.</p>';return}listEl.replaceChildren();for(let m of models){let isCurrent=m.name===currentModel;let card=document.createElement('div');card.className='model-card';let info=document.createElement('div');info.className='model-card-info';let name=document.createElement('span');name.className='model-card-name';name.textContent=m.name;info.appendChild(name);if(m.size){let size=document.createElement('span');size.className='model-card-size';size.textContent=m.size;info.appendChild(size)}if(isCurrent){let badge=document.createElement('span');badge.className='model-card-badge';badge.textContent='Active';info.appendChild(badge)}card.appendChild(info);let actions=document.createElement('div');actions.className='model-card-actions';if(!isCurrent){let useBtn=document.createElement('button');useBtn.type='button';useBtn.className='secondary';useBtn.textContent='Use';useBtn.onclick=()=>setActiveModel(m.name);actions.appendChild(useBtn)}let delBtn=document.createElement('button');delBtn.type='button';delBtn.className='delete-btn';delBtn.textContent='Delete';delBtn.onclick=()=>deleteOllamaModel(m.name);actions.appendChild(delBtn);card.appendChild(actions);listEl.appendChild(card)}}catch(err){listEl.replaceChildren();let errP=document.createElement('p');errP.className='map-empty';errP.textContent='Could not load models: '+err.message;listEl.appendChild(errP)}}
async function setActiveModel(modelName){let statusEl=document.getElementById('ollama-model-status');statusEl.dataset.state='';statusEl.textContent='Activating model '+modelName+'...';try{await savePreference('model',modelName);statusEl.dataset.state='success';statusEl.textContent='Active model set to '+modelName+'.';loadOllamaModels()}catch(err){statusEl.dataset.state='error';statusEl.textContent=err.message}}
async function deleteOllamaModel(modelName){if(!window.confirm('Delete model "'+modelName+'"? This will permanently remove its files from disk.'))return;let statusEl=document.getElementById('ollama-model-status');statusEl.dataset.state='';statusEl.textContent='Deleting "'+modelName+'"...';try{let res=await fetch('/api/ollama/models/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({model:modelName})}),data=await res.json();if(!res.ok)throw new Error(data.error||'Failed to delete model');statusEl.dataset.state='success';statusEl.textContent='Model "'+modelName+'" deleted successfully.';if(data.selected_model&&data.selected_model!==appConfig.model){appConfig.model=data.selected_model;syncConfigControls()}await loadOllamaModels()}catch(err){statusEl.dataset.state='error';statusEl.textContent=err.message}}
let notificationsInitialized=false,lastIncomingCount=0,notificationAudio=null,directMessageNotificationAudio=null;
function notificationsEnabled(){try{return localStorage.getItem('meshcore-message-notifications')!=='off'}catch(error){return true}}
function playNotificationSound(type='channel'){if(type==='node'){try{directMessageNotificationAudio=directMessageNotificationAudio||new Audio('/assets/sounds/dm-notification.wav');directMessageNotificationAudio.currentTime=0;directMessageNotificationAudio.play().catch(()=>{})}catch(error){}return}try{notificationAudio=notificationAudio||new(window.AudioContext||window.webkitAudioContext)();let ctx=notificationAudio;if(ctx.state==='suspended')ctx.resume();let now=ctx.currentTime;[880,1175].forEach((freq,i)=>{let osc=ctx.createOscillator(),gain=ctx.createGain();osc.type='sine';osc.frequency.value=freq;gain.gain.setValueAtTime(0.0001,now+i*0.15);gain.gain.exponentialRampToValueAtTime(0.2,now+i*0.15+0.02);gain.gain.exponentialRampToValueAtTime(0.0001,now+i*0.15+0.14);osc.connect(gain);gain.connect(ctx.destination);osc.start(now+i*0.15);osc.stop(now+i*0.15+0.15)})}catch(error){}}
function handleIncomingNotifications(d){let count=Number(d.incoming_message_count||0);if(!notificationsInitialized){lastIncomingCount=count;notificationsInitialized=true;return}if(count>lastIncomingCount){lastIncomingCount=count;if(notificationsEnabled()){let m=d.latest_incoming_message;playNotificationSound(m&&m.type==='node'?'node':'channel');if(m)showToast(m.type==='channel'?(m.sender?m.sender+' \u00b7 ':'')+'#'+String(m.channel||m.target||'').replace(/^#+/,''):(m.sender||'New direct message'),m.text,undefined,()=>openIncomingConversation(m));if(m&&'Notification'in window&&Notification.permission==='granted'&&document.hidden){try{let n=new Notification('New MeshCore message',{body:m.text});n.onclick=()=>{window.focus();openIncomingConversation(m);n.close()}}catch(error){}}}}else if(count<lastIncomingCount){lastIncomingCount=count}}
let serverAddresses=[];
function hostUrl(port,path){let host=location.hostname;if(['localhost','127.0.0.1','::1','[::1]'].includes(host)&&serverAddresses.length)host=serverAddresses[0];return 'https://'+host+':'+port+path}
document.addEventListener('DOMContentLoaded',()=>document.querySelectorAll('.live-host-url').forEach(el=>el.textContent=hostUrl(el.dataset.port,el.dataset.path)));
function fmtTime(value,sortTs=null){let datePrefix='';let epoch=Number(sortTs);if(Number.isFinite(epoch)&&epoch>1000000000){let d=new Date(epoch*1000),now=new Date();if(d.toDateString()!==now.toDateString()){let sameYr=d.getFullYear()===now.getFullYear();datePrefix=d.toLocaleDateString('en-US',sameYr?{month:'short',day:'numeric'}:{month:'short',day:'numeric',year:'numeric'})+', ';if(!value)value=d}}if(value instanceof Date){let h=value.getHours(),m=String(value.getMinutes()).padStart(2,'0'),sec=String(value.getSeconds()).padStart(2,'0');return datePrefix+String(h%12||12).padStart(2,'0')+':'+m+':'+sec+' '+(h<12?'AM':'PM')}let match=/^(\d{1,2}):(\d{2}):(\d{2})$/.exec(String(value||''));if(!match)return datePrefix+(value||'');let h=Number(match[1]);return datePrefix+String(h%12||12).padStart(2,'0')+':'+match[2]+':'+match[3]+' '+(h<12?'AM':'PM')}
function openIncomingConversation(m){let isChannel=m.type==='channel';showView(isChannel?'channels':'nodes');selectConversation(isChannel?'channel':'node',String(m.target))}
function showToast(title,body,duration=7000,onClick=null){let stack=document.getElementById('toast-stack');if(!stack){stack=document.createElement('div');stack.id='toast-stack';stack.setAttribute('aria-live','polite');document.body.append(stack)}let toast=document.createElement('div'),heading=document.createElement('strong'),text=document.createElement('span');toast.className='toast';heading.textContent=title;text.textContent=body;toast.append(heading,text);if(onClick){toast.classList.add('clickable');toast.setAttribute('role','button');toast.tabIndex=0;toast.onclick=()=>{onClick();toast.remove()};toast.onkeydown=event=>{if(event.key==='Enter')toast.click()}}stack.append(toast);while(stack.children.length>3)stack.firstChild.remove();requestAnimationFrame(()=>toast.classList.add('show'));setTimeout(()=>{toast.classList.remove('show');setTimeout(()=>toast.remove(),300)},duration)}
function syncNotificationControl(){let box=document.getElementById('notification-toggle');if(box)box.checked=notificationsEnabled()}
function saveNotificationSetting(){let enabled=document.getElementById('notification-toggle').checked;try{localStorage.setItem('meshcore-message-notifications',enabled?'on':'off')}catch(error){}if(enabled){playNotificationSound();if('Notification'in window&&Notification.permission==='default')Notification.requestPermission()}}
const NOISE_MAX_POINTS=90;
let noiseSamples=[],noiseLoading=false;
function noiseHealthInfo(dbm){if(!Number.isFinite(dbm))return{color:'#94a3b8',status:'Unknown'};if(dbm<=-110)return{color:'#22c55e',status:'Good (Clean RF floor)'};if(dbm<=-98)return{color:'#f59e0b',status:'OK (Moderate noise)'};return{color:'#ef4444',status:'Weak / High interference'}}
function drawNoiseScope(){let canvas=document.getElementById('noise-floor-canvas');if(!canvas)return;let w=canvas.clientWidth,h=canvas.clientHeight;if(!w||!h)return;let dpr=window.devicePixelRatio||1;if(canvas.width!==Math.round(w*dpr)||canvas.height!==Math.round(h*dpr)){canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr)}let ctx=canvas.getContext('2d');ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,w,h);let style=getComputedStyle(document.body),muted=style.getPropertyValue('--border').trim()||'#244';ctx.strokeStyle=muted;ctx.lineWidth=1;ctx.globalAlpha=.6;for(let i=1;i<3;i++){let y=Math.round(h*i/3)+.5;ctx.beginPath();ctx.moveTo(0,y);ctx.lineTo(w,y);ctx.stroke()}ctx.globalAlpha=1;if(noiseSamples.length<2)return;let values=noiseSamples.map(sample=>sample.v),latest=values[values.length-1],health=noiseHealthInfo(latest),lo=Math.min(...values),hi=Math.max(...values),span=Math.max(10,hi-lo),mid=(hi+lo)/2;lo=mid-span/2;hi=mid+span/2;let x=i=>w-(noiseSamples.length-1-i)*(w/(NOISE_MAX_POINTS-1)),y=v=>h-2-(v-lo)/(hi-lo)*(h-4);ctx.beginPath();noiseSamples.forEach((sample,i)=>{i?ctx.lineTo(x(i),y(sample.v)):ctx.moveTo(x(i),y(sample.v))});ctx.strokeStyle=health.color;ctx.lineWidth=1.75;ctx.shadowColor=health.color;ctx.shadowBlur=5;ctx.stroke();ctx.shadowBlur=0}
async function pollNoiseFloor(){let label=document.getElementById('noise-floor-value');if(!label||noiseLoading||document.hidden)return;noiseLoading=true;try{let response=await fetch('/api/noise-floor'),data=await response.json();if(!response.ok||typeof data.noise_floor!=='number'){label.style.color='';if(data.connected===false)label.textContent='offline';else if(!noiseSamples.length)label.textContent='-- dBm';return}if(!noiseSamples.length||noiseSamples[noiseSamples.length-1].t!==data.time){noiseSamples.push({t:data.time,v:data.noise_floor});if(noiseSamples.length>NOISE_MAX_POINTS)noiseSamples.shift()}let health=noiseHealthInfo(data.noise_floor);label.textContent=data.noise_floor+' dBm';label.style.color=health.color;label.title='Heltec V4 (SX1262): '+health.status;drawNoiseScope()}catch(error){label.style.color='';label.textContent='-- dBm'}finally{noiseLoading=false}}
let cpuTempLoading=false;
async function pollCpuTemp(){let label=document.getElementById('cpu-temp-value');if(!label||cpuTempLoading||document.hidden)return;cpuTempLoading=true;try{let response=await fetch('/api/cpu-temp'),data=await response.json();label.textContent=response.ok&&typeof data.temperature_f==='number'?data.temperature_f+'°F':'--°F'}catch(error){label.textContent='--°F'}finally{cpuTempLoading=false}}
window.addEventListener('resize',drawNoiseScope);
function handleTraceEvents(events){if(!traceEventsInitialized){for(let event of events)addTraceActivity(event);lastSeenTraceEventId=events.length?Number(events[events.length-1].id):0;traceEventsInitialized=true;return}for(let event of events){let eventId=Number(event.id);if(eventId<=lastSeenTraceEventId)continue;addTraceActivity(event);if(event.kind==='direct')pulseTrace(event.target_id,event.direction);lastSeenTraceEventId=eventId}}
function addTraceActivity(event){
  if(event&&typeof lmFeedData!=='undefined'){
    lmFeedData.rx_items=lmFeedData.rx_items||[];
    lmFeedData.rx_items.unshift({
      timestamp:event.timestamp||fmtTime(new Date()),
      packet_type:String(event.kind||'PKT').toUpperCase(),
      observer:event.direction||'inbound',
      summary:`${event.target_name||event.target_id||'Node'}${event.detail?' · '+event.detail:''}`
    });
    if(lmFeedData.rx_items.length>120)lmFeedData.rx_items.length=120;
    if(typeof renderLmRxLog==='function')renderLmRxLog();
  }
  let list=document.getElementById('live-trace-feed-list');if(list){document.getElementById('live-trace-feed-empty')?.remove();let target=event.target_name||event.target_id||'Unknown';let label=event.kind==='direct'?(event.direction==='inbound'?'Direct message from ':'Direct message to ')+target:(event.direction==='inbound'?'Message received on ':'Message sent to ')+'Channel '+target;let entry=document.createElement('div');entry.className='live-trace-feed-item';let timestamp=document.createElement('time');timestamp.textContent=fmtTime(event.timestamp)||'';let body=document.createElement('div');body.textContent=label;entry.append(timestamp,body);list.prepend(entry);while(list.children.length>60)list.lastElementChild.remove()}addAnalyzerPacket(event)}
function addAnalyzerPacket(event){let list=document.getElementById('analyzer-packet-list');if(!list)return;let empty=list.querySelector('.packet-empty');empty?.parentElement.remove();let row=document.createElement('tr');row.tabIndex=0;let direction=event.direction==='inbound'?'IN':'OUT';let transport=event.kind==='direct'?'DIRECT':'CHANNEL';let status=event.direction==='inbound'?'RECEIVED':'SENT';let values=[fmtTime(event.timestamp)||'--',direction,transport,event.target_name||event.target_id||'Unknown',status];values.forEach((value,index)=>{let cell=document.createElement('td');cell.textContent=String(value);if(index===1)cell.className='packet-direction';if(index===2&&transport==='CHANNEL')cell.className='packet-channel';row.appendChild(cell)});row.onclick=()=>showAnalyzerEvent(event);row.onkeydown=key=>{if(key.key==='Enter'||key.key===' '){key.preventDefault();showAnalyzerEvent(event)}};list.prepend(row);while(list.children.length>60)list.lastElementChild.remove();analyzerEventCount=Math.min(analyzerEventCount+1,60);document.getElementById('analyzer-total').textContent=String(analyzerEventCount)}
function showAnalyzerEvent(event){let detail=document.getElementById('analyzer-event-detail');if(!detail)return;detail.textContent=[event.target_name||event.target_id||'Unknown','Event '+(event.id||'--'),event.direction==='inbound'?'Received by gateway':'Sent by gateway','Transport: '+(event.kind==='direct'?'Direct message':'Channel message'),'Time: '+(fmtTime(event.timestamp)||'--')].join('\n')}
let analyzerEventCount=0;
function updateNavigationBadges(){for(let [badgeId,countId] of [['map-node-count','map-node-count'],['analyzer-count','analyzer-total']]){let badge=document.getElementById(badgeId),count=Number(document.getElementById(countId)?.textContent||0);if(badge){if(badgeId!==countId)badge.textContent=String(count);badge.hidden=count<=0}}}
window.addEventListener('DOMContentLoaded',()=>{setInterval(()=>{let el=document.getElementById('current-datetime');if(el){let d=new Date(Date.now()+(window._srvClockOffset||0));let pad=n=>String(n).padStart(2,'0');let h=d.getHours(),ampm=h>=12?'PM':'AM';h=h%12||12;el.textContent=`${pad(d.getMonth()+1)}/${pad(d.getDate())}/${d.getFullYear()} ${pad(h)}:${pad(d.getMinutes())}:${pad(d.getSeconds())} ${ampm}`;}},1000);pollNoiseFloor();setInterval(pollNoiseFloor,1500);pollCpuTemp();setInterval(pollCpuTemp,3000);pollNoiseFloor();setInterval(pollNoiseFloor,1500);pollCpuTemp();setInterval(pollCpuTemp,3000);let observer=new MutationObserver(updateNavigationBadges);for(let id of ['map-node-count','analyzer-total']){let count=document.getElementById(id);if(count)observer.observe(count,{childList:true,characterData:true,subtree:true})}updateNavigationBadges()});
let mapNodes=[];
let dashboardMap=null;
let mapMarkers=null;
let mapBoundsSignature='';
let liveTraceMap=null;
let liveTraceMarkers=null;
let liveTraceMarkerById=new Map();
let lastSeenTraceEventId=0;
let traceEventsInitialized=false;
function hashColor(id){let str=String(id),hash=0;for(let i=0;i<str.length;i++){hash=(hash*31+str.charCodeAt(i))|0}return 'hsl('+(Math.abs(hash)%360)+',65%,50%)'}
function showView(view){let target=document.getElementById(view+'-view');if(!target)return;let overviewViews=['nodes','channels','map','analyzer'];if(document.body.dataset.theme==='tron'&&!(window.isCompactDevice&&window.isCompactDevice())&&overviewViews.includes(view)){activeView='tron-overview';document.body.classList.add('tron-overview');document.querySelectorAll('.view-panel').forEach(panel=>panel.hidden=!overviewViews.includes(panel.id.replace(/-view$/,'')));document.querySelectorAll('.nav-tab').forEach(tab=>tab.setAttribute('aria-pressed',String(tab.dataset.view===view)));openMap();renderAnalyzerStats();if(typeof refreshLiveMapFeeds==='function')refreshLiveMapFeeds();loadTronAnalyzerRadioStatus();return}document.body.classList.remove('tron-overview');activeView=view;document.querySelectorAll('.view-panel').forEach(panel=>panel.hidden=panel!==target);document.querySelectorAll('.nav-tab').forEach(tab=>tab.setAttribute('aria-pressed',String(tab.dataset.view===view)));if(view==='map')openMap();if(view==='live-trace')openLiveTrace();if(view==='livemap')openLiveMap();if(view==='analyzer'){renderAnalyzerStats();loadAnalyzerRadioStatus()}if(view==='energy'&&typeof loadFnb58EnergyChart==='function')loadFnb58EnergyChart();if(view==='device-settings'&&!deviceSettingsLoaded)loadDeviceSettings()}
const MAP_STYLES={standard:['/tiles/osm/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; OpenStreetMap contributors'}],dark:['/tiles/osm/{z}/{x}/{y}.png',{maxZoom:19,className:'map-tiles-dark',attribution:'&copy; OpenStreetMap contributors'}],terrain:['/tiles/topo/{z}/{x}/{y}.png',{maxZoom:17,attribution:'&copy; OpenStreetMap contributors, SRTM | &copy; OpenTopoMap (CC-BY-SA)'}]};
let mapTileLayer=null;
function applyMapStyle(){let select=document.getElementById('map-style-select');if(!select||!dashboardMap)return;let key=MAP_STYLES[select.value]?select.value:'standard';try{localStorage.setItem('meshcore-map-style',key)}catch(e){}if(mapTileLayer)dashboardMap.removeLayer(mapTileLayer);mapTileLayer=L.tileLayer(MAP_STYLES[key][0],MAP_STYLES[key][1]).addTo(dashboardMap);mapTileLayer.bringToBack()}
function initMapStyle(){let select=document.getElementById('map-style-select');if(!select)return;try{let saved=localStorage.getItem('meshcore-map-style');if(MAP_STYLES[saved])select.value=saved}catch(e){}}

let locationPickerMap=null,locationPickerMarker=null;
function setLocationInputsFromLatLng(lat,lng,pan=false){
  let latEl=document.getElementById('advert-lat'),lonEl=document.getElementById('advert-lon'),hint=document.getElementById('location-picker-hint');
  let fLat=Number(Number(lat).toFixed(6)),fLon=Number(Number(lng).toFixed(6));
  if(latEl)latEl.value=fLat;
  if(lonEl)lonEl.value=fLon;
  if(locationPickerMap&&window.L){
    if(!locationPickerMarker){
      locationPickerMarker=L.marker([fLat,fLon],{draggable:true}).addTo(locationPickerMap);
      locationPickerMarker.on('dragend',()=>{let p=locationPickerMarker.getLatLng();setLocationInputsFromLatLng(p.lat,p.lng,false);});
    }else{
      locationPickerMarker.setLatLng([fLat,fLon]);
    }
    if(pan)locationPickerMap.setView([fLat,fLon],Math.max(locationPickerMap.getZoom(),13));
  }
  if(hint)hint.textContent='Selected pin: '+fLat+', '+fLon+' — click Save device settings to write to radio.';
}
function initLocationPickerMap(){
  let el=document.getElementById('location-picker-map');
  if(!el||!window.L)return;
  let latVal=parseFloat(document.getElementById('advert-lat')?.value);
  let lonVal=parseFloat(document.getElementById('advert-lon')?.value);
  let hasCoords=Number.isFinite(latVal)&&Number.isFinite(lonVal)&&(latVal!==0||lonVal!==0);
  let startLat=hasCoords?latVal:39.8283,startLon=hasCoords?lonVal:-98.5795,startZoom=hasCoords?13:4;
  if(!locationPickerMap){
    locationPickerMap=L.map(el,{zoomControl:true}).setView([startLat,startLon],startZoom);
    L.tileLayer('/tiles/osm/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; OpenStreetMap contributors'}).addTo(locationPickerMap);
    locationPickerMap.on('click',e=>setLocationInputsFromLatLng(e.latlng.lat,e.latlng.lng,false));
    if(hasCoords)setLocationInputsFromLatLng(startLat,startLon,false);
  }
  setTimeout(()=>{if(locationPickerMap)locationPickerMap.invalidateSize();},120);
}
function syncLocationPickerFromInputs(pan=true){
  initLocationPickerMap();
  let latVal=parseFloat(document.getElementById('advert-lat')?.value);
  let lonVal=parseFloat(document.getElementById('advert-lon')?.value);
  if(Number.isFinite(latVal)&&Number.isFinite(lonVal)&&(latVal!==0||lonVal!==0)){
    setLocationInputsFromLatLng(latVal,lonVal,pan);
  }
}
function dropLocationPinAtCenter(){
  initLocationPickerMap();
  if(!locationPickerMap)return;
  let c=locationPickerMap.getCenter();
  setLocationInputsFromLatLng(c.lat,c.lng,false);
}
function useBrowserLocationPin(){
  initLocationPickerMap();
  let hint=document.getElementById('location-picker-hint');
  if(!navigator.geolocation){if(hint)hint.textContent='Browser geolocation is not available.';return;}
  if(hint)hint.textContent='Requesting browser location...';
  navigator.geolocation.getCurrentPosition(
    pos=>setLocationInputsFromLatLng(pos.coords.latitude,pos.coords.longitude,true),
    err=>{if(hint)hint.textContent='Location unavailable: '+err.message;},
    {enableHighAccuracy:true,timeout:8000}
  );
}

function openMap(){initMapStyle();if(!window.L){document.getElementById('map-message').textContent='Map library unavailable. Check your internet connection and reload.';return}if(!dashboardMap){dashboardMap=L.map('map-canvas',{zoomControl:false}).setView([20,0],2);L.control.zoom({position:'topright'}).addTo(dashboardMap);mapMarkers=L.layerGroup().addTo(dashboardMap);applyMapStyle()}setTimeout(()=>dashboardMap.invalidateSize(),80);renderMapMarkers()}
function openLiveTrace(){if(!window.L)return;if(!liveTraceMap){liveTraceMap=L.map('live-trace-canvas',{zoomControl:true}).setView([20,0],2);L.tileLayer('/tiles/osm/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; OpenStreetMap contributors'}).addTo(liveTraceMap);liveTraceMarkers=L.layerGroup().addTo(liveTraceMap)}setTimeout(()=>liveTraceMap.invalidateSize(),80);renderLiveTraceMarkers()}
function renderLiveTraceMarkers(){if(!liveTraceMap||!liveTraceMarkers)return;liveTraceMarkers.clearLayers();liveTraceMarkerById=new Map();let bounds=[],located=0;for(let peer of mapNodes){if(!Number.isFinite(peer.latitude)||!Number.isFinite(peer.longitude))continue;let point=[peer.latitude,peer.longitude],marker=L.marker(point,{icon:peerMarkerIcon(peer)}).addTo(liveTraceMarkers);liveTraceMarkerById.set(String(peer.id),{marker,point});bounds.push(point);located++}if(Number.isFinite(gatewayTelemetry.latitude)&&Number.isFinite(gatewayTelemetry.longitude)){let point=[gatewayTelemetry.latitude,gatewayTelemetry.longitude];L.circleMarker(point,{radius:9,color:'#0d1117',weight:2,fillColor:'#36d1dc',fillOpacity:1}).bindPopup(popupContent('This gateway','Current radio location')).addTo(liveTraceMarkers);liveTraceMarkerById.set('gateway',{marker:null,point});bounds.push(point);located++}if(bounds.length)liveTraceMap.fitBounds(bounds,{padding:[36,36],maxZoom:12});let countLabel=document.getElementById('live-trace-count');if(countLabel)countLabel.textContent=String(located)}
function pulseTrace(nodeId,direction){if(!liveTraceMap)return;let id=String(nodeId),target=liveTraceMarkerById.get(id);if(!target){let match=[...liveTraceMarkerById.entries()].find(([peerId])=>peerId!=='gateway'&&(peerId.startsWith(id)||id.startsWith(peerId)));if(match)target=match[1]}let gateway=liveTraceMarkerById.get('gateway');if(!target)return;if(target.marker){let element=target.marker.getElement();if(element){element.classList.remove('trace-pulse-marker');void element.offsetWidth;element.classList.add('trace-pulse-marker')}}if(!gateway)return;let points=direction==='inbound'?[target.point,gateway.point]:[gateway.point,target.point];let line=L.polyline(points,{color:'#4ade80',weight:2,opacity:.85,dashArray:'4 6'}).addTo(liveTraceMap);let dot=L.circleMarker(points[0],{radius:5,color:'#4ade80',weight:1,fillColor:'#4ade80',fillOpacity:1,className:'trace-pulse-dot'}).addTo(liveTraceMap);let start=performance.now(),duration=900;function animate(now){let t=Math.min(1,(now-start)/duration),lat=points[0][0]+(points[1][0]-points[0][0])*t,lng=points[0][1]+(points[1][1]-points[0][1])*t;dot.setLatLng([lat,lng]);if(t<1)requestAnimationFrame(animate);else setTimeout(()=>{liveTraceMap.removeLayer(line);liveTraceMap.removeLayer(dot)},400)}requestAnimationFrame(animate)}
function peerTypeLabel(type){return ({1:'User',2:'Repeater',3:'Room server',4:'Sensor'})[Number(type)]||'Unknown'}
function peerSummary(peer){if(!peer)return 'No peer selected';return peerTypeLabel(peer.type)}
function peerPopupContent(peer){return popupContent(peer.name,peerSummary(peer))}
function popupContent(title,detail){let content=document.createElement('div');let heading=document.createElement('strong');heading.textContent=title;content.appendChild(heading);if(detail){let line=document.createElement('div');line.textContent=detail;content.appendChild(line)}return content}
function focusMapPoint(latitude,longitude){showView('map');if(dashboardMap&&Number.isFinite(latitude)&&Number.isFinite(longitude))dashboardMap.setView([latitude,longitude],12)}
function appendPeerDetail(container,label,value){if(value===null||value===undefined||value==='')return;let field=document.createElement('div'),term=document.createElement('dt'),description=document.createElement('dd');term.textContent=label;description.textContent=value;field.append(term,description);container.appendChild(field)}
function usUnitTelemetry(type,value){let n=Number(value);if(value===null||value===''||!Number.isFinite(n))return value;let t=String(type).toLowerCase();if(t.includes('temp'))return (n*9/5+32).toFixed(1)+'°F';if(t==='altitude'||t==='distance')return (n*3.28084).toFixed(0)+' ft';if(t==='barometer'||t.includes('pressure'))return (n*0.02953).toFixed(2)+' inHg';if(t.includes('wind')||t==='speed')return (n*2.23694).toFixed(1)+' mph';return value}
async function renderPeerDetails(nodeId,container){if(!container)return;container.hidden=false;let knownPeer=mapNodes.find(peer=>String(peer.id)===String(nodeId))||{},appendContactDetails=node=>{let pub=String(node.public_key||node.id||'').trim();let rawHops=node.hops??node.out_path_len,hops=Number(rawHops);appendPeerDetail(container,'Name',node.name||'Unnamed node');appendPeerDetail(container,'Role',peerTypeLabel(node.type));if(pub){appendPeerDetail(container,'Public key',pub);let copyRow=document.createElement('div');copyRow.style.gridColumn='1 / -1';let copyBtn=document.createElement('button');copyBtn.type='button';copyBtn.className='secondary';copyBtn.style.cssText='padding:4px 10px;font-size:12px;margin-top:2px';copyBtn.textContent='Copy Public Key';copyBtn.onclick=async()=>{let ok=await copyText(pub);showToast(ok?'Copied':'Copy failed',ok?'Full public key copied to clipboard.':'Could not copy key.')};copyRow.append(copyBtn);container.appendChild(copyRow)}let routeText='Flood (auto-discover)';if(Number.isInteger(hops)&&hops===0){routeText='Direct (0 hops)'}else if(Number.isInteger(hops)&&hops>0){let outP=String(node.out_path||'').toUpperCase();routeText=hops+(hops===1?' hop':' hops')+(outP?' ('+outP+')':'')}appendPeerDetail(container,'Routing / Path',routeText);let lat=Number(node.latitude),lon=Number(node.longitude);if(Number.isFinite(lat)&&Number.isFinite(lon)&&(lat!==0||lon!==0)){appendPeerDetail(container,'GPS Location',lat.toFixed(6)+', '+lon.toFixed(6))}if(node.altitude!==undefined&&node.altitude!==null&&node.altitude!==''){appendPeerDetail(container,'Elevation',usUnitTelemetry('altitude',node.altitude))}appendPeerDetail(container,'Last heard',Number(node.last_heard)>0?(d=>d.toLocaleDateString()+' '+fmtTime(d))(new Date(Number(node.last_heard)*1000)):'Not available')};container.replaceChildren();appendContactDetails(knownPeer);appendPeerDetail(container,'Telemetry','Requesting live telemetry...');try{let response=await fetch('/api/peer-telemetry?node_id='+encodeURIComponent(nodeId)),data=await response.json();if(!response.ok)throw new Error(data.error||'Peer details could not be loaded');container.replaceChildren();appendContactDetails({...knownPeer,...(data.node||{})});let telemetry=data.telemetry||[];for(let item of telemetry){let label=String(item.type||'Telemetry');let value=item.value;if(value&&typeof value==='object')value=Object.entries(value).map(([key,entry])=>key+': '+entry).join(', ');else value=usUnitTelemetry(label,value);if(value!==null&&value!==undefined)appendPeerDetail(container,label,value)}if(!telemetry.length)appendPeerDetail(container,'Telemetry','No telemetry reported by this node.')}catch(error){appendPeerDetail(container,'Telemetry',error.message)}}
const peerMarkerSvgs={users:'<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="8" r="3.5"/><path d="M5 21a7 7 0 0 1 14 0"/></svg>',repeaters:'<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 20V8M8 20h8M6 11a8 8 0 0 1 12 0M3 8a12 12 0 0 1 18 0"/><circle cx="12" cy="5" r="1"/></svg>','room-servers':'<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="4" width="16" height="7" rx="1.5"/><rect x="4" y="13" width="16" height="7" rx="1.5"/><path d="M8 7.5h.01M8 16.5h.01M12 7.5h5M12 16.5h5"/></svg>',sensors:'<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 14.76V5a3 3 0 0 0-6 0v9.76a5 5 0 1 0 6 0Z"/><path d="M11 11v6"/></svg>',unknown:'<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="2"/></svg>'};
function peerMarkerIcon(peer){let category=nodeCategory(peer),nm=String(peer.name||peer.id||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');return L.divIcon({className:'',html:`<div style="display:flex;flex-direction:column;align-items:center;transform:translate(-50%,-100%);pointer-events:auto"><span style="background:rgba(15,23,42,.92);color:#f1f5f9;border:1px solid #334155;border-radius:6px;padding:1px 6px;font-size:11px;font-weight:600;white-space:nowrap;margin-bottom:3px;box-shadow:0 2px 6px rgba(0,0,0,.55)">${nm}</span><span class="map-peer-icon map-peer-icon-${category}">${peerMarkerSvgs[category]||peerMarkerSvgs.unknown}</span></div>`,iconSize:[0,0],iconAnchor:[0,-16]})}
function openMapContactCard(peer){
  document.getElementById('mc-contact-overlay')?.remove();
  if(!peer)return;
  let id=String(peer.id),pub=String(peer.public_key||peer.id||'').trim();
  let shortKey=pub.length>16?`<${pub.slice(0,8)}...${pub.slice(-8)}>`:(pub?`<${pub}>`:'');
  let roleTxt=typeof peerTypeLabel==='function'?peerTypeLabel(peer.type):(Number(peer.type)===2?'Repeater':(Number(peer.type)===3?'Room Server':'Companion'));
  let isManageable=Number(peer.type)===2||Number(peer.type)===3;
  let mk=(tag,txt,cls)=>{let e=document.createElement(tag);if(txt)e.textContent=txt;if(cls)e.className=cls;return e;};
  let ov=mk('div','','mc-overlay');ov.id='mc-contact-overlay';
  ov.style.cssText='position:fixed;inset:0;z-index:9999;display:flex;align-items:center;justify-content:center;background:rgba(6,10,16,.68);backdrop-filter:blur(3px);padding:16px';
  ov.onclick=e=>{if(e.target===ov)ov.remove();};
  let box=mk('div');
  box.style.cssText='width:min(420px,92vw);max-height:82vh;overflow-y:auto;background:#111827;border:1px solid #2b3545;border-radius:14px;box-shadow:0 20px 50px rgba(0,0,0,.65);display:flex;flex-direction:column;color:#e2e8f0';
  let top=mk('div','','mc-admin-top');
  let back=mk('button','←','secondary');back.type='button';back.onclick=()=>ov.remove();
  let hdr=mk('div','','mc-admin-title');hdr.append(back,mk('h3','Contact'));
  top.append(hdr,mk('small',roleTxt));
  let body=mk('div','','mc-admin-body');body.style.cssText='display:flex;flex-direction:column;gap:12px;padding:16px';
  let hero=mk('div');hero.style.cssText='display:flex;flex-direction:column;align-items:center;text-align:center;gap:4px;padding:8px 0';
  let badge=mk('div',Number(peer.type)===2?'📡':(Number(peer.type)===3?'💬':'📻'));
  badge.style.cssText='width:52px;height:52px;border-radius:50%;background:#1e293b;border:1px solid #334155;display:flex;align-items:center;justify-content:center;font-size:24px';
  let nm=mk('h3',peer.name||'Unnamed node');nm.style.margin='4px 0 0';
  let sk=mk('small',shortKey);sk.style.color='#8b9bb4';
  hero.append(badge,nm,sk);
  let actBar=mk('div');actBar.style.cssText='display:grid;grid-template-columns:repeat(4,1fr);gap:8px';
  const mkAct=(ico,lbl,fn)=>{
    let b=mk('button','','secondary');b.type='button';
    b.style.cssText='display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;padding:10px 6px;font-size:12px';
    let s1=mk('span',ico);s1.style.fontSize='16px';
    b.append(s1,mk('span',lbl));b.onclick=fn;return b;
  };
  let isFav=typeof favoriteNodeIds!=='undefined'&&favoriteNodeIds.has(id);
  let favBtn=mkAct(isFav?'★':'☆','Favourite',async()=>{
    if(typeof toggleFavoriteNode==='function'){await toggleFavoriteNode(id);}
    let nowFav=typeof favoriteNodeIds!=='undefined'&&favoriteNodeIds.has(id);
    favBtn.firstChild.textContent=nowFav?'★':'☆';
    showToast(nowFav?'Favourited':'Removed',peer.name||'Contact updated');
  });
  let telBox=mk('div');telBox.hidden=true;telBox.style.cssText='background:#0f172a;border:1px solid #2b3545;border-radius:8px;padding:10px;font-size:12px;display:grid;grid-template-columns:1fr 1fr;gap:6px';
  actBar.append(
    mkAct(isManageable?'⚙':'💬',isManageable?'Manage':'Message',()=>{ov.remove();if(isManageable&&typeof openRepeaterManage==='function')openRepeaterManage(peer);else if(typeof selectNode==='function')selectNode(id);}),
    favBtn,
    mkAct('📊','Telemetry',()=>{telBox.hidden=false;if(typeof renderPeerDetails==='function')renderPeerDetails(id,telBox);}),
    mkAct('🔗','Share',async()=>{
      let lat=Number(peer.latitude),lon=Number(peer.longitude);
      let txt=`${peer.name||'MeshCore Node'} (${roleTxt})\nKey: ${pub}`+(Number.isFinite(lat)&&Number.isFinite(lon)?`\nLocation: ${lat.toFixed(6)}, ${lon.toFixed(6)}`:'');
      let ok=await copyText(txt);showToast(ok?'Copied':'Copy failed',ok?'Contact info & key copied.':'Clipboard blocked.');
    })
  );
  let rows=mk('div');rows.style.cssText='display:flex;flex-direction:column;gap:8px;background:#0f172a;border:1px solid #2b3545;border-radius:10px;padding:12px';
  const addRow=(k,v,copyVal='')=>{
    let r=mk('div');r.style.cssText='display:flex;justify-content:space-between;align-items:center;gap:10px;border-bottom:1px solid #1e293b;padding-bottom:6px';
    let L=mk('div');L.style.minWidth='0';
    let kl=mk('div',k);kl.style.cssText='font-size:11px;color:#8b9bb4';
    let vl=mk('div',v);vl.style.cssText='font-size:13px;word-break:break-all';
    L.append(kl,vl);r.append(L);
    if(copyVal){let cb=mk('button','📋','secondary');cb.type='button';cb.style.cssText='padding:4px 8px;width:auto;flex-shrink:0';cb.onclick=async()=>{let ok=await copyText(copyVal);showToast(ok?'Copied':'Failed',ok?k+' copied.':'Could not copy.');};r.append(cb);}
    rows.append(r);
  };
  addRow('Name',peer.name||'Unnamed node');
  addRow('Role',roleTxt);
  let lh=Number(peer.last_heard)>0?(d=>d.toLocaleDateString()+' '+fmtTime(d))(new Date(Number(peer.last_heard)*1000)):'Not available';
  addRow('Last Contact',lh);
  if(pub)addRow('Public Key',pub,pub);
  let lat=Number(peer.latitude),lon=Number(peer.longitude);
  if(Number.isFinite(lat)&&Number.isFinite(lon)&&(lat!==0||lon!==0))addRow('Position',`${lat.toFixed(6)}, ${lon.toFixed(6)}`,`${lat.toFixed(6)}, ${lon.toFixed(6)}`);
  let hops=Number(peer.hops??peer.out_path_len);
  addRow('Routing / Path',Number.isInteger(hops)?(hops===0?'Direct (0 hops)':hops+(hops===1?' hop':' hops')):'Flood (auto-discover)');
  body.append(hero,actBar,rows,telBox);
  box.append(top,body);ov.append(box);document.body.append(ov);
}
function renderMapMarkers(){if(!dashboardMap||!mapMarkers)return;mapMarkers.clearLayers();let bounds=[];for(let peer of sortedFilteredNodes('map-node-sort','map-node-type-filter','map-node-search')){if(!Number.isFinite(peer.latitude)||!Number.isFinite(peer.longitude))continue;let point=[peer.latitude,peer.longitude],marker=L.marker(point,{icon:peerMarkerIcon(peer)}).addTo(mapMarkers);marker.on('click',()=>openMapContactCard(peer));bounds.push(point)}if(Number.isFinite(gatewayTelemetry.latitude)&&Number.isFinite(gatewayTelemetry.longitude)){let point=[gatewayTelemetry.latitude,gatewayTelemetry.longitude];L.circleMarker(point,{radius:9,color:'#0d1117',weight:2,fillColor:'#36d1dc',fillOpacity:1}).bindPopup(popupContent('This gateway','Current radio location')).addTo(mapMarkers);bounds.push(point)}let signature=JSON.stringify(bounds);if(bounds.length&&signature!==mapBoundsSignature){dashboardMap.fitBounds(bounds,{padding:[36,36],maxZoom:12});mapBoundsSignature=signature}else if(!bounds.length){mapBoundsSignature=''}document.getElementById('map-message').hidden=bounds.length>0;document.getElementById('map-message').textContent='No peer or gateway location data is available yet.'}
function nodeCategory(node){let type=String(node.type??'').toLowerCase();if(type==='1'||type==='client')return 'users';if(type==='2'||type==='repeater')return 'repeaters';if(type==='3'||type==='room server'||type==='room_server')return 'room-servers';if(type==='4'||type==='sensor')return 'sensors';return 'unknown'}
function sortedFilteredNodes(sortId='node-sort',typeId='node-type-filter',searchId='node-search'){let category=document.getElementById(typeId).value,query=document.getElementById(searchId)?.value.trim().toLowerCase()||'',nodes=mapNodes.filter(node=>(category==='all'||(category==='favorites'?favoriteNodeIds.has(String(node.id)):nodeCategory(node)===category))&&(!query||String(node.name||'').toLowerCase().includes(query)||String(node.id).toLowerCase().includes(query))),sort=document.getElementById(sortId).value;nodes.sort((left,right)=>{if(sort==='heard')return Number(right.last_heard||0)-Number(left.last_heard||0)||left.name.localeCompare(right.name);if(sort==='messages')return Number(right.last_message_at||0)-Number(left.last_message_at||0)||left.name.localeCompare(right.name);return left.name.localeCompare(right.name)})
return nodes}
function updateMapPeerFilters(){renderKnownPeers();renderMapMarkers()}
function expandKnownPeerRow(peerId){let row=document.querySelector('#map-node-list .conversation-entry[data-peer-id="'+String(peerId).replace(/"/g,'')+'"]');if(!row)return;let overlay=document.getElementById('map-search-overlay');if(overlay)overlay.classList.add('open');let target=row.querySelector('.map-peer-target');if(target)target.click()}
function isRepeaterNode(nodeId){let peer=mapNodes.find(item=>String(item.id)===String(nodeId));return Number(peer?.type)===2}
function renderKnownPeers(){let list=document.getElementById('map-node-list');if(!list)return;let peers=sortedFilteredNodes('map-node-sort','map-node-type-filter','map-node-search'),count=document.getElementById('map-peer-total'),summary=document.getElementById('map-node-summary'),badge=document.getElementById('map-node-count');if(count)count.textContent=String(peers.length);if(summary)summary.textContent=peers.length+' of '+mapNodes.length+' peers';if(badge){badge.textContent=String(peers.length);badge.hidden=peers.length===0}list.replaceChildren();if(!peers.length){let empty=document.createElement('p');empty.className='map-empty';empty.textContent=mapNodes.length?'No peers match this filter.':'No nodes found. Connect to a MeshCore radio to load contacts.';list.appendChild(empty);return}for(let peer of peers){let row=document.createElement('div');row.className='conversation-entry';row.dataset.peerId=String(peer.id);let target=document.createElement('button');target.type='button';target.className='conversation-target map-peer-target';target.title=Number.isFinite(peer.latitude)&&Number.isFinite(peer.longitude)?'Center map and view peer details':'View peer details';let avatar=document.createElement('span');avatar.className='conversation-avatar';avatar.style.background=hashColor(peer.id);avatar.textContent=String(peer.name||'?').trim().charAt(0)||'?';let name=document.createElement('strong');name.textContent=peer.name;target.append(avatar,name);let detailBox=document.createElement('dl');detailBox.className='peer-inline-detail rail-peer-detail';detailBox.hidden=true;detailBox.style.gridColumn='1 / -1';target.onclick=()=>{if(Number.isFinite(peer.latitude)&&Number.isFinite(peer.longitude))focusMapPoint(peer.latitude,peer.longitude);let willOpen=detailBox.hidden;document.querySelectorAll('#map-node-list .peer-inline-detail').forEach(el=>{if(el!==detailBox)el.hidden=true});if(willOpen)renderPeerDetails(peer.id,detailBox);else detailBox.hidden=true};row.addEventListener('mousedown',e=>{if(e.button!==0)return;row._touchStart=Date.now();row._holdTimer=setTimeout(()=>{window.openNodeActions(peer)},500)});row.addEventListener('mouseup',e=>{if(row._holdTimer)clearTimeout(row._holdTimer);row._touchStart=null});row.addEventListener('mouseleave',e=>{if(row._holdTimer)clearTimeout(row._holdTimer);row._touchStart=null});row.addEventListener('contextmenu',e=>e.preventDefault());row.append(target,createNodeFavoriteButton(peer.id),detailBox);list.appendChild(row)}}
document.addEventListener('pointerdown',e=>{document.querySelectorAll('details.chat-actions[open],details.search-filter-menu[open]').forEach(d=>{if(!d.contains(e.target))d.open=false;});},true);
document.addEventListener('click',e=>{let btn=e.target.closest('details.chat-actions .chat-action-menu button');if(btn){let d=btn.closest('details');if(d)d.open=false;}},true);
function updateConversationMenu(type,metadata={}){let prefix=type==='node'?'node':'channel',clear=document.getElementById(prefix+'-clear-action'),archive=document.getElementById(prefix+'-archive-action'),pin=document.getElementById(prefix+'-pin-action'),enabled=Boolean(type==='node'?selectedNodeId:selectedChannelId);clear.disabled=!enabled;archive.disabled=!enabled;pin.disabled=!enabled;document.getElementById(prefix+'-delete-action').disabled=!enabled;archive.textContent=metadata.archived?'Unarchive chat':'Archive chat';pin.textContent=metadata.pinned?'Unpin chat':'Pin chat'}
const _FILTER_PREF_IDS=['node-sort','node-type-filter','node-chat-filter','channel-chat-filter'];
function saveFilterPrefs(){
  try{
    let obj={};
    _FILTER_PREF_IDS.forEach(id=>{let el=document.getElementById(id);if(el)obj[id]=el.value;});
    localStorage.setItem('meshcore-filter-prefs',JSON.stringify(obj));
  }catch(e){}
}
function loadFilterPrefs(){
  try{
    let raw=localStorage.getItem('meshcore-filter-prefs');
    if(!raw)return;
    let obj=JSON.parse(raw);
    _FILTER_PREF_IDS.forEach(id=>{
      let el=document.getElementById(id);
      if(el&&obj[id]&&[...el.options].some(o=>o.value===obj[id]))el.value=obj[id];
    });
  }catch(e){}
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',loadFilterPrefs);else loadFilterPrefs();
function nodeRoleAvatar(item,isNode){
  let avatar=document.createElement('span');
  avatar.className='conversation-avatar';
  let t=isNode?Number(item.type||0):0;
  if(t===2){
    avatar.style.cssText='background:#2b3648;color:#9fb3c8';
    avatar.title='Repeater';
    avatar.innerHTML='<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="9" r="2"/><path d="M16.2 4.8a6 6 0 0 1 0 8.4"/><path d="M7.8 13.2a6 6 0 0 1 0-8.4"/><path d="M19.1 1.9a10 10 0 0 1 0 14.2"/><path d="M4.9 16.1a10 10 0 0 1 0-14.2"/><path d="M12 11v10"/><path d="M8 21h8"/></svg>';
    return avatar;
  }
  if(t===3){
    avatar.style.cssText='background:#1e3a5f;color:#38bdf8';
    avatar.title='Room Server';
    avatar.innerHTML='<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="7" rx="2"/><rect x="3" y="14" width="18" height="7" rx="2"/><circle cx="7" cy="6.5" r="1" fill="currentColor"/><circle cx="7" cy="17.5" r="1" fill="currentColor"/><path d="M11 6.5h6"/><path d="M11 17.5h6"/></svg>';
    return avatar;
  }
  if(t===4){
    avatar.style.cssText='background:#2b3648;color:#9fb3c8';
    avatar.title='Sensor';
    avatar.innerHTML='<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2v4"/><path d="M12 18v4"/><path d="M4.93 4.93l2.83 2.83"/><path d="M16.24 16.24l2.83 2.83"/><path d="M2 12h4"/><path d="M18 12h4"/><circle cx="12" cy="12" r="3"/></svg>';
    return avatar;
  }
  avatar.style.background=hashColor(item.id);
  avatar.textContent=String(item.name||'?').trim().charAt(0)||'?';
  return avatar;
}
function renderConversationTargets(type){let isNode=type==='node',filter=document.getElementById(isNode?'node-chat-filter':'channel-chat-filter').value,query=isNode?'':document.getElementById('channel-search').value.trim().toLowerCase(),items=[...(isNode?sortedFilteredNodes():meshChannels)].filter(item=>(!query||String(item.name||'').toLowerCase().includes(query)||String(item.id).toLowerCase().includes(query))&&(filter==='all'||(filter==='archived'?Boolean(item.archived):!item.archived))),list=document.getElementById(isNode?'node-target-list':'channel-target-list'),selected=isNode?selectedNodeId:selectedChannelId;items.sort((left,right)=>Number(Boolean(left.archived))-Number(Boolean(right.archived))||Number(Boolean(right.pinned))-Number(Boolean(left.pinned)));list.replaceChildren();if(!items.length){let empty=document.createElement('p');empty.className='map-empty';empty.textContent=filter==='archived'?'No archived chats.':(isNode?(mapNodes.length?'No nodes match this filter.':'No nodes found. Connect to a MeshCore radio to load contacts.'):(query?'No channels match this search.':'No channels found on this device.'));list.appendChild(empty);return}for(let item of items){let unread=Number(item.unread_count||0);let button=document.createElement('button');button.type='button';button.className='conversation-target'+(selected===String(item.id)?' active':'')+(unread>0?' unread':'');button.onclick=()=>selectConversation(type,item.id);let avatar=nodeRoleAvatar(item,isNode);let titleRow=document.createElement('div');titleRow.className='conversation-title-row';let title=document.createElement('strong');title.textContent=item.name;titleRow.append(title);if(unread>0){let pill=document.createElement('span');pill.className='unread-pill';pill.textContent=String(unread);titleRow.append(pill);}let detail=document.createElement('small');detail.textContent=[item.pinned?'Pinned':'',item.archived?'Archived':''].filter(Boolean).join(' · ');button.append(avatar,titleRow);if(detail.textContent)button.append(detail);if(isNode){let entry=document.createElement('div');entry.className='conversation-entry';entry.addEventListener('mousedown',e=>{if(e.button!==0)return;entry._touchStart=Date.now();entry._holdTimer=setTimeout(()=>{window.openNodeActions(item)},500)});entry.addEventListener('mouseup',e=>{if(entry._holdTimer)clearTimeout(entry._holdTimer);entry._touchStart=null});entry.addEventListener('mouseleave',e=>{if(entry._holdTimer)clearTimeout(entry._holdTimer);entry._touchStart=null});entry.addEventListener('contextmenu',e=>e.preventDefault());entry.append(button,createNodeFavoriteButton(item.id));list.appendChild(entry);}else list.appendChild(button)}if(typeof updateUnreadIndicators==='function')updateUnreadIndicators()}
function updateUnreadIndicators(){let nodeUnread=mapNodes.reduce((s,n)=>s+Number(n.unread_count||0),0),chanUnread=meshChannels.reduce((s,c)=>s+Number(c.unread_count||0),0);const setBadge=(el,count)=>{if(!el)return;let b=el.querySelector('.header-unread-badge');if(count>0){if(!b){b=document.createElement('span');b.className='header-unread-badge';el.appendChild(b)}b.textContent=String(count)}else if(b)b.remove()};setBadge(document.querySelector('#nodes-view .panel-heading h2'),nodeUnread);setBadge(document.querySelector('#channels-view .panel-heading h2'),chanUnread);document.querySelectorAll('.nav-tab[data-view="nodes"],#tron-layout-tray button[data-panel="nodes"]').forEach(el=>setBadge(el,nodeUnread));document.querySelectorAll('.nav-tab[data-view="channels"],#tron-layout-tray button[data-panel="channels"]').forEach(el=>setBadge(el,chanUnread))}
const authenticatedRooms=new Set((()=>{try{return JSON.parse(localStorage.getItem('mc_room_authed')||'[]')}catch(e){return[]}})());
function saveAuthenticatedRooms(){try{localStorage.setItem('mc_room_authed',JSON.stringify([...authenticatedRooms]));}catch(e){}}
async function ensureRoomSession(peer){
  let id=String(peer.id);
  try{
    let saved=JSON.parse(localStorage.getItem('mc_admin_pw')||'{}');
    let pw=(id in saved)?saved[id]:'';
    let r=await fetch('/api/contacts/manage',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:id,action:'login',password:pw})});
    let d=await r.json();window._fnb58Loaded=true;
    if(r.ok&&d.ok){
      authenticatedRooms.add(id);
      saveAuthenticatedRooms();
    }
  }catch(e){}
}
function applyRoomLockState(peer){
  let isRoom=peer&&Number(peer.type)===3;
  let inp=document.getElementById('node-message'),btn=document.getElementById('node-send');
  if(!inp||!btn)return;
  if(!isRoom){inp.placeholder='Message selected node';return;}
  inp.disabled=false;
  btn.disabled=false;
  inp.placeholder='Message room server...';
}
function promptRoomChatLogin(peer){
  let id=String(peer.id),name=peer.name||id;
  document.getElementById('mc-room-login-modal')?.remove();
  let ov=document.createElement('div');
  ov.id='mc-room-login-modal';
  ov.style.cssText='position:fixed;inset:0;z-index:9999;background:rgba(4,8,15,0.82);backdrop-filter:blur(2px);display:flex;align-items:center;justify-content:center;padding:16px';
  let exitUnauthedRoom=()=>{
    ov.remove();
    selectedNodeId='';
    let t=document.getElementById('node-chat-title');if(t)t.textContent='Select a node';
    let d=document.getElementById('node-chat-detail');if(d)d.textContent='Choose a node to view its conversation.';
    let h=document.getElementById('node-chat-history');if(h){h.replaceChildren();let emp=document.createElement('p');emp.className='map-empty';emp.textContent='No messages in this view yet.';h.appendChild(emp);}
    let inp=document.getElementById('node-message'),btn=document.getElementById('node-send');
    if(inp){inp.disabled=true;inp.placeholder='Message selected node';}
    if(btn)btn.disabled=true;
    renderConversationTargets('node');
  };
  ov.onclick=e=>{if(e.target===ov)exitUnauthedRoom();};
  let card=document.createElement('div');
  card.style.cssText='position:relative;width:100%;max-width:340px;background:#111827;border:1px solid #1f2937;border-radius:10px;box-shadow:0 24px 60px rgba(0,0,0,0.8);padding:24px 22px 20px;color:#f3f4f6;font-family:inherit;text-align:center';
  let closeX=document.createElement('button');
  closeX.type='button';closeX.textContent='×';
  closeX.style.cssText='position:absolute;top:10px;right:12px;background:transparent;border:none;color:#6b7280;font-size:19px;line-height:1;cursor:pointer';
  closeX.onclick=exitUnauthedRoom;
  let lockWrap=document.createElement('div');
  lockWrap.style.cssText='display:flex;justify-content:center;margin-bottom:10px';
  lockWrap.innerHTML='<svg viewBox="0 0 24 24" width="28" height="28"><path fill="#9ca3af" d="M8 10V7a4 4 0 1 1 8 0v3h-2V7a2 2 0 1 0-4 0v3H8z"/><rect x="5" y="10" width="14" height="11" rx="2" fill="#f59e0b"/><circle cx="12" cy="15.5" r="1.4" fill="#111827"/></svg>';
  let title=document.createElement('div');
  title.style.cssText='font-size:15px;font-weight:700;color:#f9fafb;margin-bottom:4px';
  title.textContent='Authentication Required';
  let sub=document.createElement('div');
  sub.style.cssText='font-size:11.5px;color:#9ca3af;margin-bottom:16px';
  sub.textContent='Please log in to manage '+name;
  let pwWrap=document.createElement('div');
  pwWrap.style.cssText='position:relative;margin-bottom:12px';
  let pw=document.createElement('input');
  pw.type='password';pw.placeholder='Password';
  pw.style.cssText='width:100%;box-sizing:border-box;padding:9px 34px 9px 11px;border-radius:6px;border:1px solid #374151;background:#090d16;color:#f9fafb;font-size:13px;outline:none';
  let hasSaved=false;
  try{let saved=JSON.parse(localStorage.getItem('mc_admin_pw')||'{}');if(saved[id]){pw.value=saved[id];hasSaved=true;}}catch(e){}
  let eyeBtn=document.createElement('button');
  eyeBtn.type='button';
  eyeBtn.style.cssText='position:absolute;right:8px;top:50%;transform:translateY(-50%);background:transparent;border:none;color:#9ca3af;cursor:pointer;padding:2px;display:flex;align-items:center';
  eyeBtn.innerHTML='<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>';
  eyeBtn.onclick=()=>{pw.type=pw.type==='password'?'text':'password';};
  pwWrap.append(pw,eyeBtn);
  let remRow=document.createElement('label');
  remRow.style.cssText='display:flex;align-items:center;gap:8px;font-size:11.5px;color:#d1d5db;margin-bottom:12px;cursor:pointer;user-select:none';
  let remChk=document.createElement('input');
  remChk.type='checkbox';remChk.checked=true;
  remChk.style.cssText='accent-color:#2563eb;width:14px;height:14px;cursor:pointer';
  let remTxt=document.createElement('span');remTxt.textContent='Remember Password?';
  remRow.append(remChk,remTxt);
  let err=document.createElement('div');
  err.style.cssText='min-height:14px;font-size:11.5px;color:#f87171;margin-bottom:8px';
  let loginBtn=document.createElement('button');
  loginBtn.type='button';loginBtn.textContent='LOG IN';
  loginBtn.style.cssText='width:100%;padding:9px 12px;border-radius:6px;border:none;background:#2563eb;color:#ffffff;font-size:11.5px;font-weight:700;letter-spacing:0.05em;cursor:pointer';
  loginBtn.onclick=async()=>{
    loginBtn.disabled=true;err.style.color='#60a5fa';err.textContent='Authenticating...';
    try{
      let r=await fetch('/api/contacts/manage',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:id,action:'login',password:pw.value})});
      let d=await r.json();
      if(!r.ok||!d.ok){authenticatedRooms.delete(id);saveAuthenticatedRooms();try{let s=JSON.parse(localStorage.getItem('mc_admin_pw')||'{}');delete s[id];localStorage.setItem('mc_admin_pw',JSON.stringify(s));}catch(e){}err.style.color='#f87171';err.textContent=d.error||'Login failed';loginBtn.disabled=false;return;}
      try{let s=JSON.parse(localStorage.getItem('mc_admin_pw')||'{}');if(remChk.checked&&pw.value)s[id]=pw.value;else delete s[id];localStorage.setItem('mc_admin_pw',JSON.stringify(s));}catch(e){}
      authenticatedRooms.add(id);saveAuthenticatedRooms();applyRoomLockState(peer);ov.remove();
    }catch(e){err.style.color='#f87171';err.textContent='Connection error';loginBtn.disabled=false;}
  };
  let divider=document.createElement('div');
  divider.style.cssText='height:1px;background:#1f2937;margin:14px 0 12px';
  let guestNote=document.createElement('div');
  guestNote.style.cssText='font-size:10.5px;line-height:1.4;color:#9ca3af;margin-bottom:10px';
  guestNote.textContent='Some nodes allow guests to view status without a password.';
  let guestBtn=document.createElement('button');
  guestBtn.type='button';guestBtn.textContent='VIEW STATUS AS GUEST';
  guestBtn.style.cssText='width:100%;padding:8px 12px;border-radius:6px;border:1px solid #374151;background:#161f2e;color:#d1d5db;font-size:10.5px;font-weight:600;letter-spacing:0.04em;cursor:pointer';
  guestBtn.onclick=()=>{authenticatedRooms.add(id);applyRoomLockState(peer);ov.remove();};
  pw.addEventListener('keydown',e=>{if(e.key==='Enter')loginBtn.click();if(e.key==='Escape')guestBtn.click();});
  card.append(closeX,lockWrap,title,sub,pwWrap,remRow,err,loginBtn,divider,guestNote,guestBtn);
  ov.append(card);document.body.append(ov);pw.focus();
}
const chatHistoryCache=new Map();const historyRequestSeq={};function selectConversation(type,id){let normalized=String(id);let _mv=document.getElementById(type==='node'?'nodes-view':'channels-view');if(_mv)_mv.classList.add('chat-open');if(type==='node'){let peer=mapNodes.find(item=>String(item.id)===normalized)||{id:normalized},repeater=Number(peer.type)===2,isRoom=Number(peer.type)===3,form=document.querySelector('#nodes-view .chat-panel form'),input=document.getElementById('node-message');if(manageNodeId&&manageNodeId!==normalized)closeRepeaterManage();selectedNodeId=normalized;document.getElementById('node-chat-title').textContent=peer.name||normalized;document.getElementById('node-chat-detail').textContent=repeater?'Direct messages are not supported for repeater nodes.':peerSummary(peer);document.getElementById('node-send').disabled=repeater;input.disabled=repeater;form.hidden=repeater;updateConversationMenu('node',peer);renderConversationTargets('node');history('node',normalized,'node-chat-history',true,true);applyRoomLockState(peer);if(isRoom){if(peer.room_authenticated){authenticatedRooms.add(normalized);saveAuthenticatedRooms();}applyRoomLockState(peer);ensureRoomSession(peer);}}else{let channel=meshChannels.find(item=>String(item.id)===normalized)||{id:normalized};selectedChannelId=normalized;document.getElementById('channel-chat-title').textContent=channel.name||'Channel '+normalized;document.getElementById('channel-chat-detail').textContent='Channel '+normalized;document.getElementById('channel-send').disabled=false;updateConversationMenu('channel',channel);renderConversationTargets('channel');history('channel',normalized,'channel-chat-history',true,true)}}
let incomingAdvertSignature='';
function renderAnalyzerStats(){if(!document.getElementById('analyzer-total'))return;if(!document.getElementById('analyzer-total'))return;let located=mapNodes.filter(peer=>Number.isFinite(peer.latitude)&&Number.isFinite(peer.longitude)).length;document.getElementById('analyzer-nodes').textContent=String(mapNodes.length);document.getElementById('analyzer-channels').textContent=String(meshChannels.length);document.getElementById('analyzer-located').textContent=String(located)}
function advertAgeLabel(timestamp){let advertTime=Number(timestamp);if(!Number.isFinite(advertTime)||advertTime<=0)return 'Time unavailable';let elapsed=Math.max(0,Math.floor(Date.now()/1000-advertTime));if(elapsed<60)return 'Less than 1 min ago';if(elapsed<3600)return Math.floor(elapsed/60)+' min ago';if(elapsed<86400)return Math.floor(elapsed/3600)+' hr ago';return Math.floor(elapsed/86400)+' days ago'}
let seenAdvertKeys=new Set(),advertsInitialized=false;
function renderIncomingAdverts(adverts=[]){let src=(Array.isArray(adverts)&&adverts.length)?adverts:(Array.isArray(mapNodes)?[...mapNodes].filter(n=>Number(n.last_heard||n.last_advert||0)>0).sort((a,b)=>Number(b.last_heard||b.last_advert||0)-Number(a.last_heard||a.last_advert||0)).slice(0,5).map(n=>({...n,last_heard:Number(n.last_heard||n.last_advert||0)})):[]);let recent=src.slice(0,5).map(advert=>{let peer=mapNodes.find(item=>String(item.id)===String(advert.id)||String(item.public_key)===String(advert.public_key));return {...advert,name:peer?.name||advert.name,hops:peer?.hops??advert.hops}});if(!recent.length){advertsInitialized=true;return}if(!advertsInitialized){recent.forEach(a=>seenAdvertKeys.add(String(a.id||a.public_key||a.name)+':'+String(a.last_heard||0)));advertsInitialized=true;return}for(let advert of recent){let key=String(advert.id||advert.public_key||advert.name)+':'+String(advert.last_heard||0);if(!seenAdvertKeys.has(key)){seenAdvertKeys.add(key);if(advertNotificationsEnabled()&&typeof showToast==='function'){let hopInfo=Number.isFinite(Number(advert.hops))?' ('+(Number(advert.hops)===0?'Direct':Number(advert.hops)+(Number(advert.hops)===1?' hop':' hops'))+')':'';showToast('Incoming Advert',(advert.name||'Unknown Node')+hopInfo);}}}}
let analyzerRadioStatusLoading=false;
async function loadAnalyzerRadioStatus(){let panel=document.getElementById('analyzer-radio-status');if(!panel||!['analyzer','tron-overview'].includes(activeView)||analyzerRadioStatusLoading)return;analyzerRadioStatusLoading=true;panel.textContent='Reading live radio status...';let groups=[['Radio','radio'],['Core','core'],['Packets','packets']],labels={noise_floor:['Noise floor','dBm'],last_rssi:['Last RSSI','dBm'],last_snr:['Last SNR','dB'],tx_air_secs:['TX airtime','s'],rx_air_secs:['RX airtime','s'],battery_mv:['Battery voltage','mV'],uptime_secs:['Uptime','s'],errors:['Errors',''],queue_len:['Transmit queue',''],recv:['Received packets',''],sent:['Sent packets',''],flood_tx:['Flood TX',''],direct_tx:['Direct TX',''],flood_rx:['Flood RX',''],direct_rx:['Direct RX',''],recv_errors:['Receive errors','']};let content=document.createDocumentFragment();try{for(let [title,statsType] of groups){let response;try{response=await fetch('/api/device-settings/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'stats',stats_type:statsType})});let data=await response.json();if(!response.ok){if(response.status===503){panel.textContent='Connect to a MeshCore radio to view live statistics.';return}throw new Error(data.error||'Statistics unavailable')}let values=data.result&&typeof data.result==='object'&&!Array.isArray(data.result)?data.result:{};let section=document.createElement('section'),heading=document.createElement('h4'),list=document.createElement('dl');section.className='analyzer-radio-group';heading.textContent=title;list.className='analyzer-radio-list';for(let [key,value] of Object.entries(values)){let [label,unit]=labels[key]||[key.replaceAll('_',' ').replace(/\b\w/g,char=>char.toUpperCase()),''];let term=document.createElement('dt'),detail=document.createElement('dd');term.textContent=label;detail.textContent=value===null||value===undefined?'Unavailable':String(value)+(unit?' '+unit:'');list.append(term,detail)}if(!list.children.length){let term=document.createElement('dt'),detail=document.createElement('dd');term.textContent='Status';detail.textContent='No fields reported';list.append(term,detail)}section.append(heading,list);content.append(section)}catch(error){let section=document.createElement('section'),heading=document.createElement('h4'),detail=document.createElement('p');section.className='analyzer-radio-group';heading.textContent=title;detail.className='analyzer-detail';detail.textContent=error.message||'Statistics unavailable';section.append(heading,detail);content.append(section)}}let updated=document.createElement('p');updated.className='analyzer-radio-updated';updated.textContent='Updated '+fmtTime(new Date());content.append(updated);panel.replaceChildren(content)}finally{analyzerRadioStatusLoading=false}}
async function loadTronAnalyzerRadioStatus(){let panel=document.getElementById('analyzer-radio-status');if(!panel||activeView!=='tron-overview'||analyzerRadioStatusLoading)return;analyzerRadioStatusLoading=true;let groups=[['Radio','radio'],['Core','core'],['Packets','packets']],labels={noise_floor:['Noise floor','dBm'],last_rssi:['Last RSSI','dBm'],last_snr:['Last SNR','dB'],tx_air_secs:['TX airtime','s'],rx_air_secs:['RX airtime','s'],battery_mv:['Battery voltage','mV'],uptime_secs:['Uptime','s'],errors:['Errors',''],queue_len:['Transmit queue',''],recv:['Received packets',''],sent:['Sent packets',''],flood_tx:['Flood TX',''],direct_tx:['Direct TX',''],flood_rx:['Flood RX',''],direct_rx:['Direct RX',''],recv_errors:['Receive errors','']};let state=panel.querySelector('.analyzer-radio-state');if(!state){state=panel.querySelector('.analyzer-detail');if(state)state.className='analyzer-radio-state analyzer-detail'}let contentReady=Boolean(panel.querySelector('[data-stat-key]')),issues=[];try{for(let [title,statsType] of groups){try{let response=await fetch('/api/device-settings/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'stats',stats_type:statsType})}),data=await response.json();if(!response.ok){if(response.status===503){if(state)state.textContent='Connect to a MeshCore radio to view live statistics.';return}throw new Error(data.error||'Statistics unavailable')}let values=data.result&&typeof data.result==='object'&&!Array.isArray(data.result)?data.result:{};let section=panel.querySelector('[data-radio-group="'+statsType+'"]'),list;if(!section){if(!contentReady){panel.replaceChildren();contentReady=true;state=document.createElement('p');state.className='analyzer-radio-state';panel.appendChild(state)}section=document.createElement('section');section.className='analyzer-radio-group';section.dataset.radioGroup=statsType;let heading=document.createElement('h4');heading.textContent=title;list=document.createElement('dl');list.className='analyzer-radio-list';list.dataset.radioGroup=statsType;section.append(heading,list);panel.appendChild(section)}else list=section.querySelector('.analyzer-radio-list');for(let [key,value] of Object.entries(values)){let detail=[...list.querySelectorAll('[data-stat-key]')].find(item=>item.dataset.statKey===key);if(!detail){let term=document.createElement('dt');term.textContent=(labels[key]||[key.replaceAll('_',' ').replace(/\b\w/g,char=>char.toUpperCase()),''])[0];detail=document.createElement('dd');detail.dataset.statKey=key;list.append(term,detail)}let unit=(labels[key]||['',''])[1];detail.textContent=value===null||value===undefined?'Unavailable':String(value)+(unit?' '+unit:'')}}catch(error){issues.push(title)}}let timestamp=panel.querySelector('.analyzer-radio-updated');if(!timestamp){timestamp=document.createElement('p');timestamp.className='analyzer-radio-updated';panel.appendChild(timestamp)}timestamp.textContent='Updated '+fmtTime(new Date());if(state)state.textContent=issues.length?'Some readings did not refresh; previous values are retained.':'LIVE'}finally{analyzerRadioStatusLoading=false}}
setInterval(()=>{if(activeView==='analyzer')loadAnalyzerRadioStatus();else if(activeView==='tron-overview')loadTronAnalyzerRadioStatus()},15000);
function updateSearchPlaceholders(){let contactPlaceholder='Search '+mapNodes.length+' contacts';for(let id of ['node-search','map-node-search']){let input=document.getElementById(id);if(input)input.placeholder=contactPlaceholder}let channelSearch=document.getElementById('channel-search');if(channelSearch)channelSearch.placeholder='Search '+meshChannels.length+' channels'}
async function peers(){let r=await fetch('/api/peers'),d=await r.json();gatewayTelemetry=d.gateway_telemetry||{};mapNodes=d.nodes||[];meshChannels=d.channels||[];peerLimits=d.limits||{};updateAddCapacity();updateSearchPlaceholders();if(gatewayTelemetry.battery!=null)gateway_battery.textContent=gatewayTelemetry.battery+'%';/* managed by FNB58 */if(!mapNodes.some(item=>String(item.id)===selectedNodeId))selectedNodeId='';if(!meshChannels.some(item=>String(item.id)===selectedChannelId))selectedChannelId='';renderConversationTargets('node');renderConversationTargets('channel');if(typeof refreshNoaaTargetLabels==='function')refreshNoaaTargetLabels();renderKnownPeers();renderMapMarkers();renderAnalyzerStats();renderIncomingAdverts(d.incoming_adverts||[]);if(liveTraceMap)renderLiveTraceMarkers();if(typeof refreshLiveMapFeeds==='function')refreshLiveMapFeeds()}
function splitChannelSenderAndBody(text){let s=String(text||'');if(/^(VI1|VE3|VM1|VR1|VR3):/.test(s.trim()))return{sender:null,body:s};let m=s.match(/^\s*(?:\[([^\]]{1,40})\]|([^:\r\n\[]{1,40}):)\s*([\s\S]*)$/);if(m)return{sender:(m[1]||m[2]).trim(),body:m[3]};return{sender:null,body:s}}
function parseChannelSender(text){return splitChannelSenderAndBody(text).sender}
function renderChatHistoryData(type,id,box,data,scrollToLatest=false){updateConversationMenu(type,data.metadata||{});let _sig=JSON.stringify({m:data.messages||[],p:(typeof pendingOutgoing!=='undefined'&&pendingOutgoing.get(type+':'+id))||[]});if(!scrollToLatest&&box.dataset.renderSig===_sig&&box.children.length>0)return;box.dataset.renderSig=_sig;let wasAtLatest=box.scrollHeight-box.clientHeight-box.scrollTop<=40,distFromBottom=box.scrollHeight-box.scrollTop,previousBehavior=box.style.scrollBehavior;box.style.scrollBehavior='auto';box.replaceChildren();let peerName=type==='node'?(mapNodes.find(item=>String(item.id)===id)?.name||id):(meshChannels.find(item=>String(item.id)===id)?.name||('Channel '+id));for(let message of data.messages||[]){let outgoing=message.direction==='outgoing';let item=document.createElement('div');item.className='chat-message '+(outgoing?'outgoing':'incoming');let parsedCh=(!outgoing&&type==='channel')?splitChannelSenderAndBody(message.text):{sender:null,body:message.text};let sender=outgoing?'You':(type==='channel'?(message.sender_name||parsedCh.sender||peerName):(message.sender_name||parseChannelSender(message.text)||peerName));let displayBody=(!outgoing&&type==='channel'&&!message.sender_name&&parsedCh.sender)?parsedCh.body:message.text;let meta=document.createElement('div');meta.className='chat-message-meta';let avatar=document.createElement('span');avatar.className='chat-avatar';avatar.style.background=hashColor(outgoing?'you':(sender||id));avatar.textContent=(Array.from(sender)[0]||'?').toUpperCase();let senderLabel=document.createElement('span');senderLabel.className='chat-sender';senderLabel.textContent=sender;let time=document.createElement('span');time.className='chat-time';let timeStr=fmtTime(message.timestamp,message.sort_timestamp);if(!outgoing&&Number.isInteger(Number(message.path_len))&&Number(message.path_len)>=0){let hLen=Number(message.path_len);let modeEl=document.getElementById('path-hash-mode');let fallbackBytes=(modeEl&&['0','1','2'].includes(modeEl.value))?(Number(modeEl.value)+1):1;let hBytes=Number(message.path_hash_bytes)||(Array.isArray(message.path_nodes)&&message.path_nodes[0]?Math.max(1,Math.round(String(message.path_nodes[0]).length/2)):fallbackBytes);let hopLabel=hLen===0?'Direct':(hLen+(hLen===1?' hop':' hops'));timeStr+=' · '+hopLabel+' ('+hBytes+'-byte)'}time.textContent=timeStr;let body=document.createElement('div');body.className='chat-message-body';body.textContent=displayBody;if(outgoing){let status=document.createElement('span');status.className='chat-status';let statusLabels={sent:'Sent',delivered:'Delivered',failed:'Failed'},heardCount=Number(message.heard);status.textContent=message.status==='delivered'?(Number.isInteger(heardCount)&&heardCount>0?'Delivered · '+heardCount+' heard':'Delivered · Direct'):(statusLabels[message.status]||'Sent');let bubble=document.createElement('div');bubble.className='chat-bubble';bubble.append(body);meta.className='chat-caption';meta.append(status,time);item.append(bubble,meta)}else{let bubble=document.createElement('div'),caption=document.createElement('div');bubble.className='chat-bubble';bubble.append(body);meta.append(avatar,senderLabel);caption.className='chat-caption';caption.append(time);item.append(meta,bubble,caption)}item.tabIndex=0;item.setAttribute('role','button');item.oncontextmenu=event=>{event.preventDefault();openMessageActions(type,id,message,sender,data.blocked||[])};item.onkeydown=event=>{if(event.key==='Enter')openMessageActions(type,id,message,sender,data.blocked||[])};box.appendChild(item)}for(let p of ((typeof pendingOutgoing!=='undefined'&&pendingOutgoing.get(type+':'+id))||[])){let pItem=document.createElement('div'),pBub=document.createElement('div'),pBody=document.createElement('div'),pCap=document.createElement('div'),pSt=document.createElement('span'),pTm=document.createElement('span');pItem.className='chat-message outgoing';pBub.className='chat-bubble';pBody.className='chat-message-body';pBody.textContent=p.text;pBub.append(pBody);pCap.className='chat-caption';pSt.className='chat-status';pSt.textContent='Sending...';pTm.className='chat-time';pTm.textContent=p.time;pCap.append(pSt,pTm);pItem.append(pBub,pCap);box.appendChild(pItem);}box.scrollTop=scrollToLatest||wasAtLatest?box.scrollHeight:Math.max(0,box.scrollHeight-distFromBottom);box.style.scrollBehavior=previousBehavior}async function history(type,id,boxId,scrollToLatest=false,immediateSwitch=false){let box=document.getElementById(boxId);if(!id){box.replaceChildren();updateConversationMenu(type);return}if(type==='node'&&manageNodeId===String(id))return;if(type==='node'&&isRepeaterNode(id)){let note=document.createElement('p');note.className='map-empty';note.textContent='Direct messages are not supported for repeater nodes.';box.replaceChildren(note);return}let cacheKey=type+':'+String(id);let seq=(historyRequestSeq[boxId]||0)+1;historyRequestSeq[boxId]=seq;if(immediateSwitch){let cached=chatHistoryCache.get(cacheKey);if(cached){renderChatHistoryData(type,id,box,cached,true)}else{let loading=document.createElement('p');loading.className='map-empty';loading.textContent='Loading messages...';box.replaceChildren(loading)}}try{let markRead=!document.hidden?'&mark_read=1':'';let response=await fetch('/api/chat-history?target_type='+encodeURIComponent(type)+'&target='+encodeURIComponent(id)+markRead,{cache:'no-store'}),data=await response.json();if(historyRequestSeq[boxId]!==seq)return;if((type==='channel'&&selectedChannelId!==String(id))||(type==='node'&&selectedNodeId!==String(id)))return;if(!response.ok)throw new Error(data.error||'Message history could not be loaded');chatHistoryCache.set(cacheKey,data);if(!document.hidden){let listRef=type==='node'?mapNodes:meshChannels;let hit=listRef.find(x=>String(x.id)===String(id));if(hit&&hit.unread_count){hit.unread_count=0;renderConversationTargets(type);}}renderChatHistoryData(type,id,box,data,scrollToLatest)}catch(error){if(historyRequestSeq[boxId]===seq&&!chatHistoryCache.has(cacheKey))box.textContent=error.message}}
async function deleteTarget(type){let selected=type==='node'?selectedNodeId:selectedChannelId;if(!selected)return;if(!confirm('Delete this '+type+' from the device? This cannot be undone.'))return;let response=await fetch('/api/delete-target',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target_type:type,target:selected})}),data=await response.json();if(!response.ok){alert(data.error||'Delete failed');return}if(type==='node'){selectedNodeId=null;document.getElementById('node-chat-title').textContent='Select a node';document.getElementById('node-chat-detail').textContent='Choose a node to view its conversation.';document.getElementById('node-send').disabled=true;document.getElementById('node-chat-history').replaceChildren()}else{selectedChannelId=null;document.getElementById('channel-chat-title').textContent='Select a channel';document.getElementById('channel-chat-detail').textContent='Choose a channel to view its conversation.';document.getElementById('channel-send').disabled=true;document.getElementById('channel-chat-history').replaceChildren()}updateConversationMenu(type);let menu=document.getElementById(type+'-chat-options');if(menu)menu.open=false;await peers()}
async function manageConversation(type,action){let selected=type==='node'?selectedNodeId:selectedChannelId;if(!selected)return;if(action==='clear'&&!confirm('Clear this conversation history? This cannot be undone.'))return;let response=await fetch('/api/chat-management',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target_type:type,target:selected,action})}),data=await response.json();if(!response.ok){alert(data.error||'Conversation could not be updated');return}let menu=document.querySelector('#'+(type==='node'?'node':'channel')+'-chat-options');if(menu)menu.open=false;await history(type,selected,type==='node'?'node-chat-history':'channel-chat-history');await peers()}
const REPEATER_OPTION_GROUPS=[
{name:'Operations',actions:[['Flood advert','advert'],['Zero-hop advert','advert.zerohop'],['Sync clock','clock sync'],['Show clock','clock'],['Neighbors','neighbors'],['Discover neighbors','discover.neighbors'],['Reboot','reboot','Reboot this repeater?']]},
{name:'Info and stats',actions:[['Version','ver'],['Hardware','board'],['Role','get role'],['Public key','get public.key'],['Core stats','stats-core'],['Radio stats','stats-radio'],['Packet stats','stats-packets'],['ACL','get acl']]},
{name:'Identity',options:[['Name','name','text'],['Latitude','lat','number'],['Longitude','lon','number'],['Owner info','owner.info','text'],['Guest password','guest.password','text']]},
{name:'Radio',options:[['Frequency (MHz)','freq','number'],['TX power (dBm)','tx','number'],['Rx boosted gain (on/off)','radio.rxgain','text'],['CAD (on/off)','cad','text'],['AGC reset interval','agc.reset.interval','number'],['Interference threshold','int.thresh','number']],raw:[['Radio (freq,bw,sf,cr)','radio','set radio <freq>,<bw>,<sf>,<cr>']]},
{name:'Routing',options:[['Repeat (on/off)','repeat','text'],['Loop detect','loop.detect','text'],['Path hash mode (0-2)','path.hash.mode','number'],['Flood TX delay (0-2)','txdelay','number'],['Direct TX delay (0-2)','direct.txdelay','number'],['RX delay (0-20)','rxdelay','number'],['Duty cycle (%)','dutycycle','number'],['Airtime factor','af','number'],['Multi-acks','multi.acks','text'],['Flood max hops','flood.max','number'],['Unscoped flood max hops','flood.max.unscoped','number'],['Advert flood max hops','flood.max.advert','number']]},
{name:'Adverts and power',options:[['Flood advert interval (hours)','flood.advert.interval','number'],['Zero-hop advert interval (min)','advert.interval','number'],['ADC multiplier (0-10)','adc.multiplier','number']],actions:[['Power saving on','powersaving on'],['Power saving off','powersaving off'],['Power saving status','powersaving']]}
];
function closeRepeaterManage(){
  let pEl=document.getElementById('node-manage-panel');
  if(pEl){
    pEl.classList.remove('expanded');
    let cp=pEl.closest('.chat-panel');if(cp)cp.classList.remove('managing-full');
    let rail=cp?.parentElement?.querySelector('.conversation-rail');if(rail)rail.hidden=false;
    let f=cp?.querySelector('form');if(f)f.hidden=false;
  }
  manageNodeId='';
  let panel=document.getElementById('node-manage-panel'),box=document.getElementById('node-chat-history');
  if(panel){panel.hidden=true;panel.replaceChildren()}
  if(box)box.hidden=false;
}
async function repeaterApi(body){let r=await fetch('/api/contacts/manage',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}),d=await r.json().catch(()=>({}));d._status=r.status;return d}
function openRepeaterManage(peer){
  document.getElementById('mc-admin-overlay')?.remove();
  let id=String(peer.id),name=peer.name||id,isRoom=Number(peer.type)===3;
  manageNodeId=id;
  let mk=(t,txt,cls)=>{let e=document.createElement(t);if(txt)e.textContent=txt;if(cls)e.className=cls;return e};
  let btn=(txt,fn,cls='')=>{let b=mk('button',txt,cls);b.type='button';b.onclick=fn;return b};
  let overlay=mk('div','','mc-overlay');overlay.id='mc-admin-overlay';
  let root=mk('div','','mc-admin'),unlockables=[],authed=false;
  let lock=el=>{el.disabled=true;unlockables.push(el);return el};
  let notice=mk('div','','mc-admin-notice'),nRow=mk('div','','mc-admin-notice-row'),nMsg=mk('span'),nClose=btn('×',()=>{notice.hidden=true;},'mc-admin-notice-close');
  let prog=mk('div','','mc-admin-prog'),progBar=mk('div','','mc-admin-prog-bar');
  prog.append(progBar);nRow.append(nMsg,nClose);notice.append(nRow,prog);notice.hidden=true;
  let noticeTimer=null;
  const setAdminNotice=(state,msg,autoHideMs=0)=>{
    if(noticeTimer){clearTimeout(noticeTimer);noticeTimer=null;}
    notice.className='mc-admin-notice'+(state?' is-'+state:'');
    nMsg.textContent=msg;
    notice.hidden=false;
    if(autoHideMs>0)noticeTimer=setTimeout(()=>{notice.hidden=true;},autoHideMs);
  };
  let run=async(c,silent=false,label='')=>{
    if(!c)return '';
    let desc=label||c;
    setAdminNotice('busy','⏳ Running: '+desc+'...');
    if(!silent){out.textContent+='> '+c+'\n';out.scrollTop=out.scrollHeight;saveHist();}
    let d=await repeaterApi({target:id,action:'command',command:c});
    let rep=d.reply||d.error||'No reply';
    let failed=Boolean(d.error)||d._status>=400||/^error\b|^err\b|^no reply$|^unknown/i.test(String(rep).trim());
    if(!silent){out.textContent+=rep+'\n';out.scrollTop=out.scrollHeight;saveHist();}
    if(failed){
      setAdminNotice('err','✕ '+desc+' failed: '+rep,0);
    }else{
      setAdminNotice('ok','✓ '+desc+' succeeded'+(rep&&rep!=='OK'?' ('+rep+')':''),5500);
    }
    return rep;
  };
  let closeOverlay=()=>{if(authed&&!isRoom)repeaterApi({target:id,action:'logout'}).catch(()=>{});overlay.remove();manageNodeId='';};
  let top=mk('div','','mc-admin-top'),left=mk('div','','mc-admin-title');
  let back=btn('←',closeOverlay,'secondary');
  let hTitle=mk('h3',isRoom?'Room Login':'Repeater Login');
  let tbox=mk('div');tbox.append(hTitle,mk('small',name));
  left.append(back,tbox);
  let statusBadge=mk('small','Not authenticated');
  let clearBtn=btn('Delete Command History',()=>{out.textContent='';try{localStorage.removeItem(histKey);}catch(e){}},'secondary');
  clearBtn.style.cssText='width:auto;padding:4px 10px;font-size:11px;display:none';
  let rightBox=mk('div');rightBox.style.cssText='display:flex;gap:10px;align-items:center';
  rightBox.append(clearBtn,statusBadge);
  top.append(left,rightBox);
  let loginStage=mk('div','','mc-login-stage'),card=mk('div','','mc-login-card');
  let lockIcon=mk('div','🔒');lockIcon.style.fontSize='28px';
  let titleEl=mk('h4','Authentication Required');
  let subEl=mk('p','Please log in to manage this '+(isRoom?'room server':'repeater'));
  let savedKey='mc-admin-pw-'+id;
  let pw=mk('input');pw.type='password';pw.placeholder='Password';pw.autocomplete='off';
  try{let sp=localStorage.getItem(savedKey);if(sp)pw.value=sp;}catch(e){}
  let remLbl=mk('label'),remCb=mk('input');remCb.type='checkbox';remCb.checked=!!pw.value;
  remLbl.append(remCb,document.createTextNode(' Remember Password?'));
  let errTxt=mk('p');errTxt.style.color='var(--danger,#f85149)';
  let loginBtn=btn('Log In',async()=>{
    let val=pw.value;
    if(!val){errTxt.textContent='Enter the admin password, or click View Status as Guest below.';pw.focus();return;}
    loginBtn.disabled=true;errTxt.textContent='Logging in as Admin...';
    let d=await repeaterApi({target:id,action:'login',password:val});
    loginBtn.disabled=false;
    if(d.ok){
      try{if(remCb.checked)localStorage.setItem(savedKey,val);else localStorage.removeItem(savedKey);}catch(e){}
      authed=true;hTitle.textContent=isRoom?'Room Admin':'Repeater Admin';
      statusBadge.textContent='Authenticated';
      loginStage.hidden=true;nav.hidden=false;sw('se');
      unlockables.forEach(e=>e.disabled=false);
    }else errTxt.textContent=d.error||'Login failed. Check password.';
  });
  pw.onkeydown=e=>{if(e.key==='Enter')loginBtn.click();};
  let pwRow=mk('div');pwRow.style.cssText='position:relative;display:flex;align-items:center';
  pw.style.paddingRight='38px';
  let eyeBtn=btn('👁',()=>{pw.type=pw.type==='password'?'text':'password';});
  eyeBtn.style.cssText='position:absolute;right:4px;width:auto;padding:4px 8px;background:transparent;border:0;color:#8b9bb4';
  pwRow.append(pw,eyeBtn);
  let guestBtn=btn(isRoom?'Resume Active Room Session':'View Status as Guest',()=>{
    if(isRoom){
      authed=true;hTitle.textContent='Room Admin';statusBadge.textContent='Active Session';
      loginStage.hidden=true;nav.hidden=false;sw('se');unlockables.forEach(e=>e.disabled=false);
      return;
    }
    statusBadge.textContent='Guest';
    loginStage.hidden=true;nav.hidden=false;sw('st');
  });
  guestBtn.style.cssText='width:100%;background:transparent;border-color:#2b3545;color:#8b9bb4;font-size:12px';
  let guestNote=mk('p','Some nodes allow guests to view status without a password.');
  card.append(lockIcon,titleEl,subEl,pwRow,remLbl,loginBtn,errTxt,guestNote,guestBtn);
  loginStage.append(card);
  let vStatus=mk('div','','mc-admin-body'),vCli=mk('div','','mc-cli-wrap'),vSet=mk('div','','mc-admin-body');
  vStatus.hidden=true;vSet.hidden=true;
  let out=mk('pre','','mc-cli-out');
  const histKey='mc-cli-hist-'+id;
  const saveHist=()=>{try{let t=out.textContent;if(t.length>20000)t=t.slice(-20000);localStorage.setItem(histKey,t);}catch(e){}};
  try{out.textContent=localStorage.getItem(histKey)||'';}catch(e){}
  const CMDS=[['get repeat','Repeat state'],['set repeat on','Enable repeat'],['set repeat off','Disable repeat'],['get name','Node name'],['set name ','Set name'],['get radio','Radio params'],['set radio ','Set freq,bw,sf,cr'],['get freq','Frequency'],['set freq ','Set frequency'],['get tx','TX power'],['set tx ','Set TX dBm'],['get advert.interval','Zero-hop advert min'],['set advert.interval ','Set advert min'],['get flood.advert.interval','Flood advert hrs'],['set flood.advert.interval ','Set flood hrs'],['get allow.read.only','Guest read-only'],['set allow.read.only ','Set read-only on/off'],['get guest.password','Guest password'],['set guest.password ','Set guest pass'],['password ','Set admin pass'],['setperm ','Set ACL pubkey perm'],['get acl','View ACL'],['advert','Flood advert'],['advert.zerohop','Zero-hop advert'],['clock','Node clock'],['clock sync','Sync clock'],['neighbors','Neighbors'],['ver','Firmware version'],['board','Hardware name'],['reboot','Reboot node']];
  let bar=mk('div','','mc-cli-bar'),wrap=mk('div','','cli-ghost-wrap');
  let ghost=mk('div','','cli-ghost'),cmd=lock(mk('input'));
  cmd.placeholder='Send a command...';cmd.autocomplete='off';cmd.spellcheck=false;
  let sug=mk('div','','cli-suggest');sug.hidden=true;let sIdx=-1;
  const updGhost=()=>{let v=cmd.value;if(!v){ghost.textContent='';return;}let m=CMDS.find(([c])=>c.toLowerCase().startsWith(v.toLowerCase())&&c.length>v.length);ghost.textContent=m?v+m.slice(v.length):'';};
  const renderSug=()=>{
    updGhost();if(cmd.disabled){sug.hidden=true;return;}
    let q=cmd.value.trim().toLowerCase();
    let ms=CMDS.filter(([c,d])=>!q||c.toLowerCase().includes(q)||d.toLowerCase().includes(q));
    sug.replaceChildren();sIdx=-1;
    if(!ms.length||!q){sug.hidden=true;return;}
    ms.slice(0,12).forEach(([c,d])=>{
      let b=document.createElement('button');b.type='button';b.append(mk('span',c),mk('small',d));
      b.onmousedown=e=>{e.preventDefault();cmd.value=c;updGhost();sug.hidden=true;cmd.focus();if(!c.endsWith(' '))send.click();};
      sug.appendChild(b);
    });
    sug.hidden=false;
  };
  cmd.oninput=renderSug;cmd.onblur=()=>setTimeout(()=>{sug.hidden=true},140);
  cmd.onkeydown=e=>{
    let its=[...sug.querySelectorAll('button')];
    if((e.key==='Tab'||(e.key==='ArrowRight'&&cmd.selectionStart===cmd.value.length))&&ghost.textContent){e.preventDefault();cmd.value=ghost.textContent;updGhost();renderSug();return;}
    if(!sug.hidden&&its.length){
      if(e.key==='ArrowDown'){e.preventDefault();sIdx=(sIdx+1)%its.length;its.forEach((b,i)=>b.classList.toggle('active',i===sIdx));return;}
      if(e.key==='ArrowUp'){e.preventDefault();sIdx=(sIdx-1+its.length)%its.length;its.forEach((b,i)=>b.classList.toggle('active',i===sIdx));return;}
    }
    if(e.key==='Enter'){sug.hidden=true;ghost.textContent='';send.click();}
  };
  let send=lock(btn('➤',()=>{let t=cmd.value.trim();cmd.value='';ghost.textContent='';sug.hidden=true;run(t);}));
  wrap.append(ghost,cmd);bar.append(wrap,sug,send);vCli.append(out,bar);
    let stCard=mk('div','','mc-card'),stHdr=mk('div','','mc-card-hdr'),stPre=mk('pre','','mc-cli-out');
  stPre.style.minHeight='220px';stPre.textContent='Log in and click Refresh to fetch status.';
  stHdr.append(mk('span','Node Status & Telemetry'),lock(btn('↻ Refresh',async()=>{
    stPre.textContent='Querying node...';
    let stRes=await repeaterApi({target:id,action:'status'});
    let lines=[];
    if(stRes.ok&&stRes.status){
      let st=stRes.status,dur=sec=>{sec=Number(sec)||0;return Math.floor(sec/86400)+' days '+Math.floor(sec%86400/3600)+'h '+Math.floor(sec%3600/60)+'m '+(sec%60)+'s'};
      let mv=Number(st.bat)||0,pct=Math.max(0,Math.min(100,Math.floor((mv-3000)/12)));
      let row=(l,v)=>lines.push(l+'\n  '+v);
      row('Battery',pct+'% / '+(mv/1000).toFixed(2)+'v');
      row('Uptime',dur(st.uptime));
      row('Total Airtime',dur(st.airtime));
      row('Last RSSI',st.last_rssi);
      row('Last SNR',Number(st.last_snr).toFixed(1));
      row('Noise Floor',st.noise_floor+'dB');
      row('Packets Sent','Total: '+st.nb_sent+', Flood: '+st.sent_flood+', Direct: '+st.sent_direct);
      row('Packets Received','Total: '+st.nb_recv+', Flood: '+st.recv_flood+', Direct: '+st.recv_direct);
      row('Duplicate Packets Seen','Flood: '+st.flood_dups+', Direct: '+st.direct_dups);
      row('Queue Length','TX Queue: '+st.tx_queue_len);
      row('Debug Flags','ERR_EVENT_FULL: '+st.full_evts+(st.recv_errors!=null?', RX errors: '+st.recv_errors:''));
    }else{
      lines.push('Status: '+(stRes.error||'no reply from node (try Refresh again)'));
    }
    let vRep=await run('ver',true);
    lines.push('ver: '+vRep);
    stPre.textContent=lines.join('\n');
  },'secondary')));
  stCard.append(stHdr,stPre);vStatus.append(stCard);
  vSet.append(mk('div','To minimize mesh traffic, use the refresh icons to request the info you need.','mc-admin-banner'));
  let cPub=mk('div','','mc-card'),hPub=mk('div','','mc-card-hdr'),bPub=mk('div','','mc-card-btns');
  let iName=lock(mk('input'));iName.value=name;
  bPub.append(lock(btn('↻',async()=>{let r=await run('get name',true);iName.value=r.replace(/^->\s*/,'');},'secondary')),lock(btn('✓',async()=>{await run('set name '+iName.value.trim(),true,'Update Node Name');showToast('Saved','Name updated');},'secondary')));
  hPub.append(mk('span','Public Info'),bPub);
  let f1=mk('div','','mc-field');f1.append(mk('label','Name'),iName);
  let f2=mk('div','','mc-field'),pkRow=mk('div');pkRow.style.cssText='display:flex;gap:6px;align-items:center';
  let pkTxt=mk('small',String(peer.public_key||id));pkTxt.style.wordBreak='break-all';
  pkRow.append(pkTxt,btn('Copy',()=>copyText(String(peer.public_key||id)),'secondary'));
  f2.append(mk('label','Public Key'),pkRow);cPub.append(hPub,f1,f2);
  let cRad=mk('div','','mc-card'),hRad=mk('div','','mc-card-hdr'),bRad=mk('div','','mc-card-btns');
  let iFreq=lock(mk('input'));iFreq.placeholder='e.g. 910.525';
  let sBw=lock(mk('select'));['7.8','10.4','15.6','20.8','31.25','41.7','62.5','125','250','500'].forEach(v=>sBw.add(new Option(v+' kHz',v)));sBw.value='62.5';
  let sSf=lock(mk('select'));for(let v=5;v<=12;v++)sSf.add(new Option('SF'+v,String(v)));sSf.value='7';
  let sCr=lock(mk('select'));Array.of('5','6','7','8').forEach(v=>sCr.add(new Option('4/'+v,String(v))));sCr.value='5';
  bRad.append(lock(btn('↻',async()=>{
    let r=await run('get radio',true);let m=r.match(/([0-9.]+)\s*,\s*([0-9.]+)\s*,\s*(\d+)\s*,\s*(\d+)/);
    if(m){iFreq.value=m.at(1);sBw.value=m.at(2);sSf.value=m.at(3);sCr.value=m.at(4);}
  },'secondary')),lock(btn('✓',async()=>{
    if(!iFreq.value.trim())return;
    await run(`set radio ${iFreq.value.trim()},${sBw.value},${sSf.value},${sCr.value}`,true,'Save Radio Settings');
    showToast('Radio saved','Reboot node to apply');
  },'secondary')));
  hRad.append(mk('span','Radio Settings'),bRad);
  let rf1=mk('div','','mc-field');rf1.append(mk('label','Frequency (MHz)'),iFreq);
  let rf2=mk('div','','mc-field');rf2.append(mk('label','Bandwidth'),sBw);
  let rf3=mk('div','','mc-field');rf3.append(mk('label','Spreading Factor'),sSf);
  let rf4=mk('div','','mc-field');rf4.append(mk('label','Coding Rate'),sCr);
  cRad.append(hRad,rf1,rf2,rf3,rf4);
    let cTools=mk('div','','mc-card');
  let hTools=mk('div','','mc-card-hdr');hTools.append(mk('span','Extra Tools'));cTools.append(hTools);
  const addTool=(titleTxt,subTxt,builder)=>{
    let row=mk('button','','mc-tool'),L=mk('div');row.type='button';
    L.append(mk('strong',titleTxt),mk('small',subTxt));row.append(L,mk('span','›'));
    let drw=mk('div','','mc-tool-drawer');drw.hidden=true;builder(drw);
    row.onclick=()=>{if(!authed){showToast('Login required','Log in first');return;}drw.hidden=!drw.hidden;};
    cTools.append(row,drw);
  };
  addTool('Owner Info','Add public contact or info',d=>{
    d.style.flexDirection='column';d.style.alignItems='stretch';
    let r=mk('div');r.style.cssText='display:flex;gap:8px;flex-wrap:wrap;align-items:center';
    let oi=mk('input');oi.placeholder='Owner callsign, email, or notes';oi.style.flex='1';oi.style.minWidth='180px';
    r.append(oi,btn('Load',async()=>{let rep=await run('get owner.info',true,'Load Owner Info');oi.value=String(rep||'').replace(/^->\s*/,'').trim();},'secondary'),btn('Save',async()=>{await run('set owner.info '+oi.value.trim(),true,'Save Owner Info');showToast('Saved','Owner info updated');}));
    d.append(r);
  });
  addTool('Advert','Repeater will send a flood advert',d=>{d.append(btn('Send Flood Advert',async()=>{await run('advert',true,'Send Flood Advert');showToast('Sent','Flood advert sent');}),btn('Zero-Hop Advert',async()=>{await run('advert.zerohop',true,'Zero-Hop Advert');showToast('Sent','Zero-hop advert sent');}));});
  addTool('Advert Intervals','Set auto advert intervals',d=>{
    d.style.flexDirection='column';d.style.alignItems='stretch';d.style.gap='8px';
    let r1=mk('div');r1.style.cssText='display:flex;gap:8px;flex-wrap:wrap;align-items:center';
    let iz=mk('input');iz.placeholder='Zero-hop min (0=off, 60-240)';iz.style.width='185px';
    r1.append(iz,btn('Save Zero-Hop',async()=>{if(iz.value.trim())await run('set advert.interval '+iz.value.trim(),true,'Update Zero-Hop Interval');showToast('Saved','Zero-hop interval updated');}));
    let r2=mk('div');r2.style.cssText='display:flex;gap:8px;flex-wrap:wrap;align-items:center';
    let ia=mk('input');ia.placeholder='Flood hrs (3-168)';ia.style.width='185px';
    r2.append(ia,btn('Save Flood',async()=>{if(ia.value.trim())await run('set flood.advert.interval '+ia.value.trim(),true,'Update Flood Advert Interval');showToast('Saved','Flood interval updated');}),btn('↻ Load',async()=>{let z=await run('get advert.interval',true,'Load Zero-Hop Interval');let f=await run('get flood.advert.interval',true,'Load Flood Interval');iz.value=String(z||'').replace(/^->\s*/,'').trim();ia.value=String(f||'').replace(/^->\s*/,'').trim();},'secondary'));
    d.append(r1,r2);
  });
  addTool('Position','Set repeater position on the map',d=>{
    d.style.flexDirection='column';d.style.alignItems='stretch';d.style.gap='10px';
    let row=mk('div');row.style.cssText='display:flex;flex-wrap:wrap;align-items:center;gap:8px';
    let la=mk('input'),lo=mk('input');la.placeholder='Latitude';lo.placeholder='Longitude';la.style.width='120px';lo.style.width='120px';
    let mapBox=mk('div');mapBox.style.cssText='width:100%;height:260px;border-radius:8px;border:1px solid #2b3545;overflow:hidden;background:#0e131b';
    let hint=mk('small','Click on the map or drag the pin to set coordinates, then click Save.');hint.style.color='#8b9bb4';
    let rMap=null,rPin=null;
    const setPin=(lat,lon,pan)=>{
      let fLat=Number(lat).toFixed(6),fLon=Number(lon).toFixed(6);
      la.value=fLat;lo.value=fLon;
      if(rMap&&window.L){
        if(!rPin){rPin=L.marker([fLat,fLon],{draggable:true}).addTo(rMap);rPin.on('dragend',()=>{let c=rPin.getLatLng();setPin(c.lat,c.lng,false);});}
        else{rPin.setLatLng([fLat,fLon]);}
        if(pan)rMap.setView([fLat,fLon],Math.max(rMap.getZoom(),13));
      }
      hint.textContent='Selected pin: '+fLat+', '+fLon+' — click Save to write to repeater.';
    };
    const ensureMap=()=>{
      if(!window.L)return;
      let latVal=parseFloat(la.value),lonVal=parseFloat(lo.value);
      let hasCoords=Number.isFinite(latVal)&&Number.isFinite(lonVal)&&(latVal!==0||lonVal!==0);
      let sLat=hasCoords?latVal:39.8283,sLon=hasCoords?lonVal:-98.5795,sZoom=hasCoords?13:4;
      if(!rMap){
        rMap=L.map(mapBox,{zoomControl:true}).setView([sLat,sLon],sZoom);
        L.tileLayer('/tiles/osm/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; OpenStreetMap contributors'}).addTo(rMap);
        rMap.on('click',e=>setPin(e.latlng.lat,e.latlng.lng,false));
        if(hasCoords)setPin(sLat,sLon,false);
      }
      setTimeout(()=>{if(rMap)rMap.invalidateSize();},120);
    };
    const syncFromInputs=()=>{let latVal=parseFloat(la.value),lonVal=parseFloat(lo.value);if(Number.isFinite(latVal)&&Number.isFinite(lonVal)&&(latVal!==0||lonVal!==0))setPin(latVal,lonVal,true);};
    la.onchange=syncFromInputs;lo.onchange=syncFromInputs;
    new MutationObserver(()=>{if(!d.hidden)ensureMap();}).observe(d,{attributes:true,attributeFilter:['hidden']});
    row.append(la,lo,btn('Save',async()=>{if(la.value.trim())await run('set lat '+la.value.trim(),true,'Set Latitude');if(lo.value.trim())await run('set lon '+lo.value.trim(),true,'Set Longitude');showToast('Saved','Position updated');}));
    d.append(row,mapBox,hint);
  });
  addTool('Sync Clock','Updates the repeater clock',d=>{
    let clkOut=mk('small','Click Check Clock or Sync Clock Now.');clkOut.style.color='#8b9bb4';
    d.append(btn('Sync Clock Now',async()=>{let r=await run('clock sync',true,'Sync Clock');clkOut.textContent=r;showToast('Clock',r);}),btn('Check Clock',async()=>{let r=await run('clock',true,'Check Clock');clkOut.textContent=r;},'secondary'),clkOut);
  });
  addTool('Access Control','View, add, or remove user permissions',d=>{
    d.style.flexDirection='column';d.style.alignItems='stretch';
    let addRow=mk('div');addRow.style.cssText='display:flex;gap:8px;flex-wrap:wrap;align-items:center';
    let pk=mk('input'),pm=mk('select');pk.placeholder='Companion pubkey';pk.style.flex='1';pk.style.minWidth='170px';
    [['0','Guest'],['1','Read-only'],['2','Read-write'],['3','Admin']].forEach(([v,l])=>pm.add(new Option(l,v)));
    let aclList=mk('pre','','mc-cli-out');aclList.style.cssText='min-height:64px;max-height:180px;margin:6px 0 0;font-size:12px';
    aclList.textContent='Click "Load Added Users" to fetch the current ACL from this node.';
    const refreshAcl=async()=>{aclList.textContent='Fetching ACL from node...';let r=await run('get acl',true,'Load Access Control List');aclList.textContent=String(r||'').replace(/^->\s*/,'').trim()||'No ACL entries returned.';};
    addRow.append(pk,pm,btn('Apply',async()=>{if(!pk.value.trim())return;await run(`setperm ${pk.value.trim()} ${pm.value}`,true,'Update Access Control');pk.value='';await refreshAcl();}),btn('↻ Load Added Users',refreshAcl,'secondary'));
    d.append(addRow,aclList);
  });
  addTool('Admin Password','Set remote management password',d=>{let ap=mk('input');ap.type='password';ap.placeholder='New admin password';d.append(ap,btn('Save',async()=>{if(ap.value.trim()){await run('password '+ap.value.trim(),true,'Update Admin Password');ap.value='';showToast('Saved','Admin password updated');}}));});
  addTool('Guest Password','Set repeater guest password',d=>{let gp=mk('input');gp.placeholder='Guest password';d.append(gp,btn('Save',async()=>{if(gp.value.trim()){await run('set guest.password '+gp.value.trim(),true,'Update Guest Password');showToast('Saved','Guest password updated');}}));});
  addTool('Change Identity Key','Set repeater private key',d=>{
    d.style.flexDirection='column';d.style.alignItems='stretch';
    let r=mk('div');r.style.cssText='display:flex;gap:8px;flex-wrap:wrap;align-items:center';
    let ik=mk('input');ik.placeholder='128-char hex Ed25519 private key';ik.style.flex='1';ik.style.minWidth='200px';
    r.append(ik,btn('View Current',async()=>{let rep=await run('get prv.key',true,'Get Private Key');ik.value=String(rep||'').replace(/^->\s*/,'').trim();},'secondary'),btn('Set Key',async()=>{if(!ik.value.trim())return;if(!confirm('Changing the identity key changes this repeater public ID and requires reboot. Continue?'))return;await run('set prv.key '+ik.value.trim(),true,'Set Identity Key');showToast('Updated','Identity key saved — reboot repeater to apply');}));
    d.append(r);
  });
  addTool('Manage Regions','Configure regions to repeat',d=>{
    d.style.flexDirection='column';d.style.alignItems='stretch';
    let r=mk('div');r.style.cssText='display:flex;gap:8px;flex-wrap:wrap;align-items:center';
    let rg=mk('input');rg.placeholder='Region name (e.g. #usa or *)';rg.style.flex='1';rg.style.minWidth='170px';
    let act=mk('select');[['allowf','Allow Flood (allowf)'],['denys','Deny Scope (denys)'],['put','Add Region (put)'],['remove','Remove Region']].forEach(([v,l])=>act.add(new Option(l,v)));
    let regOut=mk('pre','','mc-cli-out');regOut.style.cssText='min-height:56px;max-height:160px;margin:6px 0 0;font-size:12px';
    regOut.textContent='Click "List Regions" to view configured flood regions.';
    const loadReg=async()=>{let rep=await run('region',true,'List Regions');regOut.textContent=String(rep||'').replace(/^->\s*/,'').trim()||'No regions configured.';};
    r.append(rg,act,btn('Apply & Save',async()=>{if(!rg.value.trim())return;await run(`region ${act.value} ${rg.value.trim()}`,true,'Update Region');await run('region save',true,'Save Regions');await loadReg();}),btn('↻ List Regions',loadReg,'secondary'));
    d.append(r,regOut);
  });
  addTool('Neighbours','View one-hop neighbours',d=>{
    d.style.flexDirection='column';d.style.alignItems='stretch';
    let nOut=mk('pre','','mc-cli-out');nOut.style.cssText='min-height:64px;max-height:200px;margin:6px 0 0;font-size:12px';
    nOut.textContent='Click "Refresh Neighbours" to fetch one-hop neighbours.';
    d.append(btn('↻ Refresh Neighbours',async()=>{nOut.textContent='Fetching neighbours...';let rep=await run('neighbors',true,'Fetch Neighbours');nOut.textContent=String(rep||'').replace(/^->\s*/,'').trim()||'No neighbours heard yet.';}),nOut);
  });
  addTool('Remote Settings','View/edit node settings',d=>{
    d.style.flexDirection='column';d.style.alignItems='stretch';d.style.gap='8px';
    let r1=mk('div');r1.style.cssText='display:flex;gap:8px;flex-wrap:wrap;align-items:center';
    let af=mk('input');af.placeholder='Airtime factor (af)';af.style.width='145px';
    let rxd=mk('input');rxd.placeholder='RX delay';rxd.style.width='110px';
    let txd=mk('input');txd.placeholder='TX delay';txd.style.width='110px';
    r1.append(af,rxd,txd,btn('Save Delays/AF',async()=>{
      if(af.value.trim())await run('set af '+af.value.trim(),true,'Set Airtime Factor');
      if(rxd.value.trim())await run('set rxdelay '+rxd.value.trim(),true,'Set RX Delay');
      if(txd.value.trim())await run('set txdelay '+txd.value.trim(),true,'Set TX Delay');
      showToast('Saved','Remote timing settings updated');
    }),btn('↻ Load',async()=>{
      let a=await run('get af',true,'Get AF'),rx=await run('get rxdelay',true,'Get RX Delay'),tx=await run('get txdelay',true,'Get TX Delay');
      af.value=String(a||'').replace(/^->\s*/,'').trim();
      rxd.value=String(rx||'').replace(/^->\s*/,'').trim();
      txd.value=String(tx||'').replace(/^->\s*/,'').trim();
    },'secondary'));
    let r2=mk('div');r2.style.cssText='display:flex;gap:8px;flex-wrap:wrap;align-items:center';
    r2.append(btn('Read-Only ON',async()=>{await run('set allow.read.only on',true,'Enable Read-Only Mode');showToast('Saved','Read-only enabled');}),btn('Read-Only OFF',async()=>{await run('set allow.read.only off',true,'Disable Read-Only Mode');showToast('Saved','Read-only disabled');}));
    d.append(r1,r2);
  });
  addTool('Repeat Mode','Set repeat mode on or off',d=>{
    let repSt=mk('small','');repSt.style.color='#8b9bb4';
    d.append(btn('Repeat ON',async()=>{await run('set repeat on',true,'Enable Repeat Mode');repSt.textContent='Repeat: ON';showToast('Updated','Repeat enabled');}),btn('Repeat OFF',async()=>{await run('set repeat off',true,'Disable Repeat Mode');repSt.textContent='Repeat: OFF';showToast('Updated','Repeat disabled');}),btn('Check Status',async()=>{let r=await run('get repeat',true,'Check Repeat Mode');repSt.textContent='Current: '+r;},'secondary'),repSt);
  });
  addTool('Telemetry','Sensor and device telemetry',d=>{
    d.style.flexDirection='column';d.style.alignItems='stretch';
    let tOut=mk('pre','','mc-cli-out');tOut.style.cssText='min-height:72px;max-height:220px;margin:6px 0 0;font-size:12px';
    tOut.textContent='Click "Refresh Telemetry" to fetch battery, radio stats, and packet counters.';
    d.append(btn('↻ Refresh Telemetry',async()=>{
      tOut.textContent='Fetching telemetry & stats...';
      let c=await run('stats-core',true,'Core Stats'),r=await run('stats-radio',true,'Radio Stats'),pk=await run('stats-packets',true,'Packet Stats');
      tOut.textContent=[c,r,pk].filter(Boolean).join('\n');
    }),tOut);
  });
  addTool('Reboot','Reboot the repeater',d=>{
    d.append(btn('Reboot Repeater Now',async()=>{
      if(!confirm('Reboot this repeater now? Note: RTC clock resets on reboot.'))return;
      await run('reboot',true,'Reboot Repeater');
      showToast('Rebooting','Reboot command sent');
    }));
  });
  addTool('Version','See repeater firmware version',d=>{
    let vOut=mk('small','Click Check Version to read firmware & board info.');vOut.style.color='#8b9bb4';
    d.append(btn('Check Version',async()=>{
      let v=await run('ver',true,'Firmware Version'),b=await run('board',true,'Hardware Board');
      vOut.textContent=`Firmware: ${String(v||'').replace(/^->\s*/,'')} · Board: ${String(b||'').replace(/^->\s*/,'')}`;
    }),vOut);
  });
  vSet.append(cPub,cRad,cTools);
  let nav=mk('div','','mc-admin-nav');
  let nSt=btn('ⓘ Status',()=>sw('st')),nCl=btn('>_ Command Line',()=>sw('cl'),'active'),nSe=btn('⚙ Settings',()=>sw('se'));
  const sw=k=>{clearBtn.style.display=k==='cl'?'':'none';vStatus.hidden=k!=='st';vCli.hidden=k!=='cl';vSet.hidden=k!=='se';[nSt,nCl,nSe].forEach(b=>b.classList.remove('active'));(k==='st'?nSt:k==='cl'?nCl:nSe).classList.add('active');};
  nav.append(nSt,nCl,nSe);
  nav.hidden=true;vCli.hidden=true;root.append(top,notice,loginStage,vStatus,vCli,vSet,nav);overlay.append(root);document.body.append(overlay);pw.focus();
}
function selectNode(id){selectConversation('node',id)}
function selectChannel(id){selectConversation('channel',id)}
function refreshActiveHistory(){if(['nodes','tron-overview'].includes(activeView)&&selectedNodeId)history('node',selectedNodeId,'node-chat-history');if(['channels','tron-overview'].includes(activeView)&&selectedChannelId)history('channel',selectedChannelId,'channel-chat-history')}
function setCustomRadioMode(){let custom=document.getElementById('custom-radio-fields'),enabled=document.getElementById('radio-profile').value==='custom';custom.hidden=!enabled;custom.querySelectorAll('input,select').forEach(input=>input.disabled=!enabled)}
function setCustomPowerMode(){let custom=document.getElementById('custom-power-field'),enabled=document.getElementById('tx-power-mode').value==='custom';custom.hidden=!enabled;custom.querySelector('input').disabled=!enabled}
function populatePowerOptions(maximum,current){let select=document.getElementById('tx-power-mode'),common=[10,14,17,20];select.replaceChildren();for(let value of common){if(value<=maximum)select.add(new Option(value+' dBm',String(value)))}if(!common.includes(Number(current))&&Number(current)<=maximum)select.add(new Option(current+' dBm (current)',String(current)));let currentIsCommon=[...select.options].some(option=>Number(option.value)===Number(current));select.add(new Option('Custom...','custom'));select.value=currentIsCommon?String(current):'custom';document.getElementById('custom-tx-power').value=current??'';document.getElementById('custom-tx-power').max=maximum;setCustomPowerMode()}

let discoveredAdvertsCache=[],selectedDiscoveredKey=null;

function initMovableDeviceCards(){
  let layout=document.querySelector(".device-settings-layout");
  if(!layout||layout.dataset.movableReady)return;
  layout.dataset.movableReady="1";
  let form=document.getElementById("device-settings-form");
  if(form){
    form.querySelectorAll("input,select,textarea").forEach(el=>{if(!el.getAttribute("form"))el.setAttribute("form","device-settings-form")});
  }
  let getCards=()=>[...layout.querySelectorAll(".card")];
  getCards().forEach((card,idx)=>{if(!card.dataset.dsCardId)card.dataset.dsCardId="ds-card-"+idx});
  let saved=[];
  try{saved=JSON.parse(localStorage.getItem("meshcore-device-settings-order")||"[]")}catch(e){}
  if(Array.isArray(saved)&&saved.length){
    let byId=new Map(getCards().map(c=>[c.dataset.dsCardId,c]));
    for(let id of saved){
      let card=byId.get(id);
      if(card)layout.appendChild(card);
    }
  }
  let saveOrder=()=>{
    let order=[...layout.querySelectorAll(".card[data-ds-card-id]")].map(c=>c.dataset.dsCardId);
    try{localStorage.setItem("meshcore-device-settings-order",JSON.stringify(order))}catch(e){}
  };
  getCards().forEach(card=>{
    let head=card.querySelector(".panel-heading");
    if(!head)return;
    head.style.cursor="grab";
    head.title="Drag to move card";
    head.addEventListener("pointerdown",e=>{
      if(e.button!==0||e.target.closest("button,input,select,a"))return;
      e.preventDefault();
      card.classList.add("ds-dragging");
      head.setPointerCapture(e.pointerId);
      let onMove=ev=>{
        let hit=document.elementsFromPoint(ev.clientX,ev.clientY).map(el=>el.closest&&el.closest(".device-settings-layout .card")).find(el=>el&&el!==card);
        layout.querySelectorAll(".ds-drop-target").forEach(el=>el.classList.remove("ds-drop-target"));
        if(!hit)return;
        hit.classList.add("ds-drop-target");
        let r=hit.getBoundingClientRect();
        let after=(ev.clientY-r.top)>(r.height/2);
        hit.parentNode.insertBefore(card,after?hit.nextSibling:hit);
      };
      let onUp=()=>{
        head.removeEventListener("pointermove",onMove);
        head.removeEventListener("pointerup",onUp);
        head.removeEventListener("pointercancel",onUp);
        card.classList.remove("ds-dragging");
        layout.querySelectorAll(".ds-drop-target").forEach(el=>el.classList.remove("ds-drop-target"));
        saveOrder();
      };
      head.addEventListener("pointermove",onMove);
      head.addEventListener("pointerup",onUp);
      head.addEventListener("pointercancel",onUp);
    });
  });
}
function resetDeviceCardOrder(){
  try{localStorage.removeItem("meshcore-device-settings-order")}catch(e){}
  location.reload();
}

async function refreshDiscoveredNodes(){
  let list=document.getElementById("discovered-nodes-list"),status=document.getElementById("discovered-nodes-status");
  if(!list)return;
  try{
    let r=await fetch("/api/peers"),d=await r.json();
    let seen=new Map();
    for(let item of [...(d.discovered_nodes||[]),...(d.incoming_adverts||[]),...(d.nodes||[])]){
      let pk=String(item.public_key||item.id||"").toLowerCase();
      if(pk&&!seen.has(pk))seen.set(pk,item);
    }
    discoveredAdvertsCache=[...seen.values()];
    renderDiscoveredNodes();
  }catch(e){if(status)status.textContent="Could not load advertised nodes."}
}
function renderDiscoveredNodes(){
  let list=document.getElementById("discovered-nodes-list");
  if(!list)return;
  let q=(document.getElementById("discovered-nodes-search")?.value||"").trim().toLowerCase();
  let cntEl=document.getElementById("discovered-nodes-count");
  list.replaceChildren();
  if(!discoveredAdvertsCache.length){
    if(cntEl)cntEl.textContent="0";
    let empty=document.createElement("p");empty.className="settings-description";empty.style.padding="8px 16px";empty.textContent="No advertisements received yet.";list.appendChild(empty);return;
  }
  let knownKeys=new Set((mapNodes||[]).map(n=>String(n.public_key||n.id||"").toLowerCase()));
  let filtered=discoveredAdvertsCache.filter(node=>{
    if(!q)return true;
    let pk=String(node.public_key||node.id||"").toLowerCase();
    let nm=String(node.name||"").toLowerCase();
    return nm.includes(q)||pk.includes(q);
  });
  if(cntEl)cntEl.textContent=q?`${filtered.length}/${discoveredAdvertsCache.length}`:`${discoveredAdvertsCache.length}`;
  if(!filtered.length){
    let empty=document.createElement("p");empty.className="settings-description";empty.style.padding="8px 16px";empty.textContent=`No nodes match "${q}".`;list.appendChild(empty);return;
  }
  const fmtHops=h=>{
    if(h===null||h===undefined||h==="")return "Unknown";
    let n=Number(h);
    if(!Number.isFinite(n)||n<0||n>=64)return "Unknown";
    if(n===0)return "Direct";
    return n===1?"1 hop":`${n} hops`;
  };
  for(let node of filtered.slice(0,100)){
    let pk=String(node.public_key||node.id||"").toLowerCase();
    let isSaved=knownKeys.has(pk)||[...knownKeys].some(k=>k&&pk&&(k.startsWith(pk)||pk.startsWith(k)));
    let row=document.createElement("button");row.type="button";row.className="device-setting-row";
    row.style.cssText="display:flex;align-items:center;justify-content:space-between;gap:8px;width:100%;text-align:left;overflow:hidden";
    if(selectedDiscoveredKey===pk)row.style.background="var(--panel-raised)";
    let left=document.createElement("span");
    left.style.cssText="min-width:0;flex:1;overflow:hidden";
    let title=document.createElement("strong");
    title.style.cssText="display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis";
    title.textContent=node.name||("Node "+pk.slice(0,8));
    let sub=document.createElement("small");
    sub.style.cssText="display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis";
    let ago=node.last_heard?new Date(Number(node.last_heard)*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}):"Unknown";
    sub.textContent=`${pk.slice(0,12)}… · Hops: ${fmtHops(node.hops)} · ${ago}`;
    left.append(title,sub);
    let badge=document.createElement("span");
    badge.className="live-tag";
    badge.style.cssText="white-space:nowrap;flex-shrink:0;font-size:10px;padding:3px 7px";
    badge.textContent=isSaved?"CONTACT":"+ NEW";
    row.append(left,badge);
    row.onclick=()=>selectDiscoveredNode(node,isSaved);
    list.appendChild(row);
  }
}
function selectDiscoveredNode(node,isSaved){
  let box=document.getElementById("discovered-node-detail");
  if(!box)return;
  let pk=String(node.public_key||node.id||"").toLowerCase();
  selectedDiscoveredKey=pk;
  renderDiscoveredNodes();
  box.style.display="block";
  box.replaceChildren();
  let h=document.createElement("strong");h.style.display="block";h.style.marginBottom="6px";h.textContent=(node.name||"Unnamed Node");
  let k=document.createElement("div");k.style.font="11px ui-monospace,monospace";k.style.wordBreak="break-all";k.style.marginBottom="8px";k.textContent="Key: "+pk;
  let controls=document.createElement("div");controls.style.display="flex";controls.style.gap="8px";controls.style.flexWrap="wrap";controls.style.alignItems="center";
  if(isSaved){
    let note=document.createElement("span");note.style.color="var(--accent)";note.style.fontSize="12px";note.textContent="Already in your contacts.";controls.appendChild(note);
  }else{
    let rawT=String(node.node_type||node.type||node.role||"").trim().toLowerCase();
    let autoType=({1:"user","1":"user",user:"user",chat:"user",client:"user",2:"repeater","2":"repeater",repeater:"repeater",3:"room","3":"room",room:"room","room-server":"room",4:"sensor","4":"sensor",sensor:"sensor"})[rawT]||"user";
    let addBtn=document.createElement("button");addBtn.type="button";addBtn.textContent="Add as Contact";
    addBtn.onclick=()=>addDiscoveredAsContact(node,autoType,addBtn);
    controls.append(addBtn);
  }
  let closeBtn=document.createElement("button");closeBtn.type="button";closeBtn.className="secondary";closeBtn.textContent="Close";
  closeBtn.onclick=()=>{selectedDiscoveredKey=null;box.style.display="none";renderDiscoveredNodes()};
  controls.appendChild(closeBtn);
  box.append(h,k,controls);
}
async function addDiscoveredAsContact(node,nodeType,btn){
  let status=document.getElementById("discovered-nodes-status");
  let pk=String(node.public_key||node.id||"").toLowerCase();
  let name=String(node.name||("Node "+pk.slice(0,8))).slice(0,31);
  if(btn)btn.disabled=true;
  if(status){status.dataset.state="";status.textContent="Adding "+name+" to contacts..."}
  try{
    let r=await fetch("/api/contacts/add-heard",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({target:pk,name})});
    if(!r.ok){
      r=await fetch("/api/contacts/add",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({public_key:pk,name,node_type:nodeType})});
    }
    let d=await r.json();
    if(!r.ok)throw new Error(d.error||"Could not add contact");
    if(status){status.dataset.state="success";status.textContent="Added "+name+" to contacts!"}
    if(typeof loadPeers==="function")await loadPeers();
    if(typeof refreshDiscoveredNodes==='function')await refreshDiscoveredNodes();if(typeof initMovableDeviceCards==='function')initMovableDeviceCards();if(typeof initLocationPickerMap==='function')setTimeout(initLocationPickerMap,150);
    selectDiscoveredNode(node,true);
  }catch(e){
    if(status){status.dataset.state="error";status.textContent=e.message}
    if(btn)btn.disabled=false;
  }
}

function onMqttRegionChange(){let sel=document.getElementById("mqtt-bridge-region"),inp=document.getElementById("mqtt-bridge-topic");if(!sel||!inp)return;if(sel.value&&sel.value!=="custom"){inp.value=sel.value;}else{inp.focus();}}function syncMqttRegionSelect(){let sel=document.getElementById("mqtt-bridge-region"),inp=document.getElementById("mqtt-bridge-topic");if(!sel||!inp)return;let val=inp.value.trim();let match=Array.from(sel.options).find(o=>o.value===val);sel.value=match?val:"custom";}async function loadMqttBridge(){let st=document.getElementById("mqtt-bridge-status");try{let r=await fetch("/api/mqtt-bridge"),d=await r.json();if(!r.ok)throw new Error(d.error||"Failed to load");document.getElementById("mqtt-bridge-enabled").checked=Boolean(d.enabled);document.getElementById("mqtt-bridge-host").value=d.host||"127.0.0.1";document.getElementById("mqtt-bridge-port").value=d.port||1883;document.getElementById("mqtt-bridge-topic").value=d.topic_prefix||"meshcore/BDL";syncMqttRegionSelect();document.getElementById("mqtt-bridge-user").value=d.username||"";document.getElementById("mqtt-bridge-pass").value=d.password||"";if(st){st.dataset.state="success";st.textContent=(d.enabled?"Bridge active":"Bridge disabled")+" · Forwarded: "+(d.forwarded||0)+(d.last_publish?" · Last: "+d.last_publish:"");}}catch(e){if(st){st.dataset.state="error";st.textContent=e.message;}}}async function saveMqttBridge(){let st=document.getElementById("mqtt-bridge-status");try{let body={enabled:document.getElementById("mqtt-bridge-enabled").checked,host:document.getElementById("mqtt-bridge-host").value.trim(),port:Number(document.getElementById("mqtt-bridge-port").value)||1883,topic_prefix:document.getElementById("mqtt-bridge-topic").value.trim()||"meshcore/BDL",username:document.getElementById("mqtt-bridge-user").value.trim(),password:document.getElementById("mqtt-bridge-pass").value};let r=await fetch("/api/mqtt-bridge",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}),d=await r.json();if(!r.ok)throw new Error(d.error||"Save failed");await loadMqttBridge();if(st){st.dataset.state="success";st.textContent="MQTT bridge settings saved.";}}catch(e){if(st){st.dataset.state="error";st.textContent=e.message;}}}async function testMqttBridge(){let st=document.getElementById("mqtt-bridge-status");try{let r=await fetch("/api/mqtt-bridge/test",{method:"POST"}),d=await r.json();if(!r.ok)throw new Error(d.error||"Publish failed");await loadMqttBridge();if(st){st.dataset.state="success";st.textContent="Published node status beacon to MQTT broker.";}}catch(e){if(st){st.dataset.state="error";st.textContent=e.message;}}}async function loadDeviceSettings(){
  deviceSettingsLoaded=false;loadedDeviceSettings=null;
  const setV=(id,v)=>{let el=document.getElementById(id);if(el)el.value=v};
  const setC=(id,v)=>{let el=document.getElementById(id);if(el)el.checked=Boolean(v)};
  const setT=(id,v)=>{let el=document.getElementById(id);if(el)el.textContent=v};
  let message=document.getElementById('device-settings-status');
  if(message){message.dataset.state='';message.textContent='Loading settings from device...';}
  try{
    let response=await fetch('/api/device-settings'),data=await response.json();
    if(!response.ok)throw new Error(data.error||'Device settings could not be loaded');
    loadedDeviceSettings=data;
    setT('device-identity-name',data.name||'Unnamed device');
    let stEl=document.getElementById('device-identity-status');
    if(stEl){stEl.textContent='CONNECTED';stEl.className='header-status connected';}
    if(typeof setIdentityRows==='function')setIdentityRows(data);
    setV('device-name',data.name||'');
    setV('custom-radio-frequency',data.radio_freq??'');
    setV('custom-radio-bandwidth',String(data.radio_bw??125));
    setV('custom-radio-spreading-factor',String(data.radio_sf??7));
    setV('custom-radio-coding-rate',String(data.radio_cr??5));
    setV('custom-tx-power',data.tx_power??20);
    setV('rx-delay',data.rx_delay??0);
    setV('airtime-factor',data.airtime_factor??0);
    setV('advert-lat',data.adv_lat??'');
    setV('advert-lon',data.adv_lon??'');
    setV('gps-interval',data.custom_vars?.gps_interval??'');
    setC('gps-enabled',data.custom_vars?.gps==='1');
    setV('path-hash-mode',String(Math.max(0,Number(data.path_hash_mode??0))));
    setC('manual-add-contacts',data.manual_add_contacts);
    setC('multi-acks',Number(data.multi_acks)===1);
    setC('advert-location-policy',Number(data.adv_loc_policy)!==0);
    setV('telemetry-mode-base',String(data.telemetry_mode_base??0));
    setV('telemetry-mode-loc',String(data.telemetry_mode_loc??0));
    setV('telemetry-mode-env',String(data.telemetry_mode_env??0));
    let flags=Number(data.auto_add_config?.config??0);
    setC('auto-add-overwrite',flags&1);
    setC('auto-add-users',flags&2);
    setC('auto-add-repeaters',flags&4);
    setC('auto-add-rooms',flags&8);
    setC('auto-add-sensors',flags&16);
    let repeat=document.getElementById('client-repeat'),repeatValue=data.device_info?.repeat;
    if(repeat){
      repeat.disabled=repeatValue===undefined||repeatValue===null;
      repeat.checked=Boolean(repeatValue);
      let row=document.getElementById('client-repeat-row');
      if(row)row.hidden=repeat.disabled;
    }
    setT('tx-power-limit','Device maximum: '+String(data.max_tx_power??30)+' dBm. Check your local radio regulations before applying a preset.');
    if(typeof initializeRadioPresets==='function')initializeRadioPresets();
    let presetIndex=referenceRadioPresets.findIndex(p=>Number(p[1])===Number(data.radio_freq)&&Number(p[2])===Number(data.radio_bw)&&Number(p[3])===Number(data.radio_sf)&&Number(p[4])===Number(data.radio_cr));
    setV('radio-preset',presetIndex<0?'custom':String(presetIndex));
    deviceSettingsLoaded=true;
    if(typeof syncLocationPickerFromInputs==='function')syncLocationPickerFromInputs(true);
    if(typeof refreshDiscoveredNodes==='function')refreshDiscoveredNodes();
    if(typeof initMovableDeviceCards==='function')initMovableDeviceCards();
    initDeviceCli();
    if(typeof initLocationPickerMap==='function')setTimeout(initLocationPickerMap,150);
    if(message){message.textContent='Device settings loaded.';message.dataset.state='success';}
  }catch(error){
    if(message){message.textContent=error.message;message.dataset.state='error';}
  }
}
async function saveDeviceSettings(event){event.preventDefault();let statusMessage=document.getElementById('device-settings-status'),form=new FormData(event.currentTarget);if(!loadedDeviceSettings){statusMessage.textContent='Load settings from the connected device first.';statusMessage.dataset.state='error';return}let profile=form.get('radio_profile'),values={name:String(form.get('name')||'').trim(),adv_lat:Number(form.get('adv_lat')),adv_lon:Number(form.get('adv_lon')),rx_delay:Number(form.get('rx_delay')),airtime_factor:Number(form.get('airtime_factor')),telemetry_mode_base:Number(form.get('telemetry_mode_base')),telemetry_mode_loc:Number(form.get('telemetry_mode_loc')),telemetry_mode_env:Number(form.get('telemetry_mode_env')),adv_loc_policy:Number(form.get('adv_loc_policy')),manual_add_contacts:form.get('manual_add_contacts')==='on',multi_acks:form.get('multi_acks')==='on'},radio=profile==='custom'?{radio_freq:Number(form.get('radio_freq')),radio_bw:Number(form.get('radio_bw')),radio_sf:Number(form.get('radio_sf')),radio_cr:Number(form.get('radio_cr'))}:{radio_freq:Number(loadedDeviceSettings.radio_freq),...commonRadioProfiles[profile]};Object.assign(values,radio);let powerMode=form.get('tx_power_mode');values.tx_power=Number(powerMode==='custom'?form.get('custom_tx_power'):powerMode);statusMessage.dataset.state='';statusMessage.textContent='Saving settings to device...';try{let response=await fetch('/api/device-settings',{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({values})}),data=await response.json();if(!response.ok)throw new Error(data.error||'Settings could not be saved');deviceSettingsLoaded=false;await loadDeviceSettings();statusMessage.textContent='Device settings saved.';statusMessage.dataset.state='success'}catch(error){statusMessage.textContent=error.message;statusMessage.dataset.state='error'}}
let connectInFlight=false;
async function connect(){if(connectInFlight)return;if(connection_type.value==='bluetooth'&&!ble_mac.value){alert('Please select a Bluetooth device first');return}if(connection_type.value==='bluetooth'){document.getElementById('ble-pin-modal').style.display='flex';document.getElementById('ble-pin-input').value='';document.getElementById('ble-pin-input').focus();return}await performConnect('')}
async function performConnect(pin){connectInFlight=true;let button=document.getElementById('connect-btn');if(button)button.disabled=true;try{let r=await fetch('/api/connect',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({connection_type:connection_type.value,ble_mac:ble_mac.value,ble_pin:pin,serial_port:serial_port.value})});let d=await r.json();if(!r.ok)alert(d.error);await status();await peers()}finally{connectInFlight=false;if(button)button.disabled=false}}
function closeBLEPinModal(){document.getElementById('ble-pin-modal').style.display='none';document.getElementById('ble-pin-input').value=''}
function submitBLEPin(){let pin=document.getElementById('ble-pin-input').value.trim();closeBLEPinModal();performConnect(pin)}
document.addEventListener('DOMContentLoaded',()=>{document.getElementById('ble-pin-input')?.addEventListener('keypress',(e)=>{if(e.key==='Enter')submitBLEPin()})})
async function disconnect(){await fetch('/api/disconnect',{method:'POST'});await status();await peers()}
async function clearDevice(){if(!confirm('Clear the stored Bluetooth device and disable auto-connect?'))return;try{let response=await fetch('/api/clear-device',{method:'POST'}),data=await response.json();if(!response.ok){alert(data.error||'Failed to clear device');return}alert('Bluetooth device cleared. Use Scan to find and select a new device.');document.getElementById('ble_mac').value='';await status()}catch(error){alert('Error: '+error.message)}}
const MESHCORE_EMOJIS=[
  '😀','😄','😁','😆','😅','🤣','😂','🙂','🙃','😉','😊','😇','🥰','😍','🤩','😘','😋','😛','😜','🤪','😝','🤑','🤗','🤭','🤫','🤔','🫡','🤐','🤨','😐','😑','😶','😏','😒','🙄','😬','😮‍💨','🤥','😌','😔','😪','🤤','😴','😷','🤒','🤕','🤢','🤮','🤧','🥵','🥶','🥴','😵','🤯','🤠','🥳','🥸','😎','🤓','🧐','😕','😟','🙁','☹️','😮','😯','😲','😳','🥺','😦','😧','😨','😰','😥','😢','😭','😱','😖','😣','😞','😓','😩','😫','🥱','😤','😡','😠','🤬','😈','💀','☠️','💩','🤡','👻','👽','👾','🤖',
  '👋','🤚','🖐️','✋','🖖','👌','🤌','🤏','✌️','🤞','🫰','🤟','🤘','🤙','👈','👉','👆','👇','☝️','👍','👎','✊','👊','🤛','🤜','👏','🙌','🫶','👐','🤲','🤝','🙏','💪','🦾','🧠','👀','👁️',
  '❤️','🧡','💛','💚','💙','💜','🖤','🤍','🤎','💔','❣️','💕','💞','💓','💗','💖','💘','💝','🔥','✨','🌟','⭐','💫','💥','💢','💦','💨','💤',
  '📡','📻','📶','🛰️','🔋','🪫','⚡','🔌','💡','🔦','🕯️','🧭','📍','📌','🗺️','🏔️','⛰️','🌋','🏕️','🏖️','🏜️','🏝️','🏞️','🌲','🌳','🌴','🌵','☘️','🍀','🍁','🍂','🍃','🌾','🌻','🌹','🌺',
  '☀️','🌤️','⛅','🌥️','☁️','🌦️','🌧️','⛈️','🌩️','🌨️','❄️','☃️','🌬️','🌪️','🌫️','🌈','🌊','💧','☔',
  '☕','🍵','🥤','🍺','🍻','🥂','🍷','🥃','🍕','🍔','🍟','🌭','🌮','🌯','🍿','🍩','🍪','🎂','🍰','🍫','🍎','🍉','🍓','🍌','🥑',
  '🚗','🚕','🚙','🚌','🚎','🏎️','🚓','🚑','🚒','🚐','🛻','🚚','🚛','🚜','🏍️','🚲','🛴','🚂','✈️','🚁','🚀','🛸','⛵','🚤','🏠','🏡','🏢','🏥','🗼','🗽',
  '🚨','⚠️','🛑','⛔','🚫','✅','☑️','✔️','❌','❎','❓','❔','❕','❗','💯','🔔','🔕','📣','📢','🔒','🔓','🔑','🔨','🪓','🛠️','🔧','🪛','🔩','⚙️','🔗','🧲','🧪','🩺','🩹','💊','🎯','🏆','🥇','🎉','🎊','🎵','🎶','🇺🇸'
];
function toggleMeshEmojiPicker(btn,inputId){
  let existing=document.getElementById('mc-emoji-popover');
  if(existing){let same=existing.dataset.target===inputId;existing.remove();if(same)return;}
  let inp=document.getElementById(inputId);if(!inp||inp.disabled)return;
  let pop=document.createElement('div');pop.id='mc-emoji-popover';pop.dataset.target=inputId;
  pop.style.cssText='position:fixed;z-index:10001;background:#0f172a;border:1px solid #334155;border-radius:10px;padding:8px;box-shadow:0 14px 34px rgba(0,0,0,.65);display:grid;grid-template-columns:repeat(8,1fr);gap:4px;width:310px;max-height:240px;overflow-y:auto';
  MESHCORE_EMOJIS.forEach(em=>{
    let b=document.createElement('button');b.type='button';b.textContent=em;
    b.style.cssText='width:34px;height:34px;padding:0;border:1px solid transparent;border-radius:6px;background:transparent;font-size:18px;cursor:pointer';
    b.onmouseenter=()=>{b.style.background='#1e293b';b.style.borderColor='#38bdf8';};
    b.onmouseleave=()=>{b.style.background='transparent';b.style.borderColor='transparent';};
    b.onclick=()=>{
      let start=inp.selectionStart??inp.value.length,end=inp.selectionEnd??inp.value.length;
      let next=inp.value.slice(0,start)+em+inp.value.slice(end);
      if(next.length<=(inp.maxLength||100)){
        inp.value=next;inp.focus();let pos=start+em.length;inp.setSelectionRange(pos,pos);
        inp.dispatchEvent(new Event('input',{bubbles:true}));
      }
      pop.remove();
    };
    pop.appendChild(b);
  });
  document.body.appendChild(pop);
  let r=btn.getBoundingClientRect();
  pop.style.left=Math.max(8,Math.min(window.innerWidth-320,r.left))+'px';
  pop.style.top=Math.max(8,r.top-pop.offsetHeight-8)+'px';
  setTimeout(()=>{document.addEventListener('click',function onDoc(ev){if(!pop.contains(ev.target)&&ev.target!==btn){pop.remove();document.removeEventListener('click',onDoc);}});},0);
}
const pendingOutgoing=new Map();
async function sendMessage(event,type,messageId,historyId){
  event.preventDefault();
  let selected=type==='node'?selectedNodeId:selectedChannelId,input=document.getElementById(messageId);
  if(!selected)return;
  if(type==='node'&&isRepeaterNode(selected)){input.disabled=true;document.getElementById('node-send').disabled=true;return}
  let message=input.value.trim();
  if(!message)return;
  if(!message.startsWith('/')&&!/^https?:\/\//i.test(message)){
    message=message.replace(/^([^a-zA-Z]*)([a-z])/,(_,pre,ch)=>pre+ch.toUpperCase());
  }
  let send=document.getElementById(type==='node'?'node-send':'channel-send'),box=document.getElementById(historyId),item=document.createElement('div'),bubble=document.createElement('div'),body=document.createElement('div'),caption=document.createElement('div'),status=document.createElement('span'),time=document.createElement('span');
  let pKey=type+':'+selected,pId=String(Date.now())+'-'+Math.random().toString(36).slice(2,6),nowStr=fmtTime(new Date());
  item.className='chat-message outgoing';bubble.className='chat-bubble';body.className='chat-message-body';body.textContent=message;bubble.append(body);caption.className='chat-caption';status.className='chat-status';status.textContent='Sending...';time.className='chat-time';time.textContent=nowStr;caption.append(status,time);item.append(bubble,caption);box.appendChild(item);box.scrollTop=box.scrollHeight;
  let list=pendingOutgoing.get(pKey)||[];list.push({id:pId,text:message,time:nowStr});pendingOutgoing.set(pKey,list);
  input.value='';send.disabled=true;
  try{
    let response=await fetch('/api/transmit',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:selected,target_type:type,text:message})}),data=await response.json();
    pendingOutgoing.set(pKey,(pendingOutgoing.get(pKey)||[]).filter(x=>x.id!==pId));
    if(!response.ok)throw new Error(data.error||'Message could not be sent');
    status.textContent='Sent';
    if((type==='node'?selectedNodeId:selectedChannelId)===selected)history(type,selected,historyId,true);
  }catch(error){
    pendingOutgoing.set(pKey,(pendingOutgoing.get(pKey)||[]).filter(x=>x.id!==pId));
    status.textContent='Failed';
    if((type==='node'?selectedNodeId:selectedChannelId)===selected)history(type,selected,historyId,true);
    (()=>{let msg=String(error.message||'Message could not be sent');if(msg.includes('no_event_received'))msg=type==='channel'?'Radio busy or BLE link timeout (try sending again)':'No response from node (offline or out of range)';let t=document.getElementById('mc-send-toast');if(!t){t=document.createElement('div');t.id='mc-send-toast';t.style.cssText='position:fixed;bottom:22px;right:22px;z-index:9999;max-width:340px;padding:10px 14px;border-radius:8px;background:#1e293b;border:1px solid #f59e0b;color:#fef3c7;font-size:12px;font-weight:600;box-shadow:0 8px 24px rgba(0,0,0,.45);transition:opacity .25s';document.body.appendChild(t)}t.textContent='⚠ '+msg;t.style.opacity='1';clearTimeout(t._timer);t._timer=setTimeout(()=>{t.style.opacity='0'},4500)})();
    if(!input.value&&(type==='node'?selectedNodeId:selectedChannelId)===selected)input.value=message;
  }finally{
    send.disabled=false;
    if((type==='node'?selectedNodeId:selectedChannelId)===selected)input.focus();
  }
}
let consoleDrag=null;
function clampConsolePosition(dock){if(!dock||dock.classList.contains('collapsed'))return;let header=document.querySelector('.dashboard-header');if(!header)return;let minTop=header.getBoundingClientRect().bottom+12;let rect=dock.getBoundingClientRect();if(rect.top<minTop){dock.style.top=minTop+'px';dock.style.bottom='auto'}}
function toggleConsoleDock(){let dock=document.getElementById('console-dock'),toggle=document.getElementById('console-toggle');if(!dock||!toggle)return;let collapsed=dock.classList.toggle('collapsed');toggle.setAttribute('aria-expanded',String(!collapsed));if(!collapsed)clampConsolePosition(dock)}
function saveConsoleLayout(){let dock=document.getElementById('console-dock');if(!dock)return;try{localStorage.setItem('meshcore-console-layout',JSON.stringify({left:dock.style.left,top:dock.style.top,width:dock.offsetWidth+'px',height:dock.offsetHeight+'px'}))}catch(error){}}
function restoreConsoleLayout(){let dock=document.getElementById('console-dock');if(!dock)return;try{let saved=JSON.parse(localStorage.getItem('meshcore-console-layout')||'null');if(saved){if(saved.left){dock.style.left=saved.left;dock.style.right='auto'}if(saved.top){dock.style.top=saved.top;dock.style.bottom='auto'}if(saved.width)dock.style.width=saved.width;if(saved.height)dock.style.height=saved.height}}catch(error){}clampConsolePosition(dock)}
function startConsoleDrag(event){if(event.target.closest('.chat-actions')||event.button!==undefined&&event.button!==0)return;let dock=document.getElementById('console-dock');if(!dock||dock.classList.contains('collapsed'))return;event.preventDefault();let rect=dock.getBoundingClientRect();consoleDrag={offsetX:event.clientX-rect.left,offsetY:event.clientY-rect.top};dock.classList.add('dragging');document.addEventListener('pointermove',onConsoleDrag);document.addEventListener('pointerup',stopConsoleDrag)}
function onConsoleDrag(event){if(!consoleDrag)return;let dock=document.getElementById('console-dock');if(!dock)return;let header=document.querySelector('.dashboard-header');let minTop=(header?header.getBoundingClientRect().bottom:0)+12;let width=dock.offsetWidth,height=dock.offsetHeight;let left=Math.min(Math.max(event.clientX-consoleDrag.offsetX,8),window.innerWidth-width-8);let top=Math.min(Math.max(event.clientY-consoleDrag.offsetY,minTop),window.innerHeight-height-8);dock.style.left=left+'px';dock.style.top=top+'px';dock.style.right='auto';dock.style.bottom='auto'}
function stopConsoleDrag(){consoleDrag=null;let dock=document.getElementById('console-dock');if(dock){dock.classList.remove('dragging');saveConsoleLayout()}document.removeEventListener('pointermove',onConsoleDrag);document.removeEventListener('pointerup',stopConsoleDrag)}
const TRON_PANELS=[{id:'nodes',title:'Nodes',c:6,r:7},{id:'channels',title:'Channels',c:6,r:7},{id:'map',title:'Map',c:8,r:5},{id:'analyzer',title:'Analyzer',c:4,r:5}];
let tronLayout=null;
function defaultTronLayout(){let size={};TRON_PANELS.forEach(p=>size[p.id]={c:p.c,r:p.r});return{order:TRON_PANELS.map(p=>p.id),size,hidden:[]}}
function loadTronLayout(){let layout=defaultTronLayout();try{let saved=JSON.parse(localStorage.getItem('meshcore-tron-layout')||'null');if(saved){let known=TRON_PANELS.map(p=>p.id);if(Array.isArray(saved.order)){let order=saved.order.filter(id=>known.includes(id));known.forEach(id=>{if(!order.includes(id))order.push(id)});layout.order=order}if(saved.size)for(let id of known){let s=saved.size[id];if(s&&Number.isFinite(s.c)&&Number.isFinite(s.r))layout.size[id]={c:Math.min(12,Math.max(3,Math.round(s.c))),r:Math.min(12,Math.max(2,Math.round(s.r)))}}if(Array.isArray(saved.hidden))layout.hidden=saved.hidden.filter(id=>known.includes(id))}}catch(error){}return layout}
function saveTronLayout(){try{localStorage.setItem('meshcore-tron-layout',JSON.stringify(tronLayout))}catch(error){}}
function tronPanelEl(id){return document.getElementById(id+'-view')}
function applyTronLayout(animate){if(!tronLayout)return;let before={};if(animate)TRON_PANELS.forEach(p=>{let el=tronPanelEl(p.id);if(el&&!el.classList.contains('tron-hidden'))before[p.id]=el.getBoundingClientRect()});tronLayout.order.forEach((id,index)=>{let el=tronPanelEl(id);if(!el)return;let size=tronLayout.size[id];el.style.order=index+1;el.style.gridColumn='span '+size.c;el.style.gridRow='span '+size.r;el.classList.toggle('tron-hidden',tronLayout.hidden.includes(id))});if(animate)for(let id in before){let el=tronPanelEl(id),after=el.getBoundingClientRect(),dx=before[id].left-after.left,dy=before[id].top-after.top;if(!dx&&!dy||el.classList.contains('tron-dragging'))continue;el.style.transition='none';el.style.transform=`translate(${dx}px,${dy}px)`;requestAnimationFrame(()=>{el.style.transition='transform .18s ease';el.style.transform='';setTimeout(()=>{el.style.transition=''},200)})}renderTronTray();if(dashboardMap)setTimeout(()=>dashboardMap.invalidateSize(),60)}
function renderTronTray(){let tray=document.getElementById('tron-layout-tray');if(!tray)return;tray.querySelectorAll('[data-panel]').forEach(button=>button.setAttribute('aria-pressed',String(!tronLayout.hidden.includes(button.dataset.panel))))}
function toggleTronPanel(id){let hidden=tronLayout.hidden;if(hidden.includes(id))tronLayout.hidden=hidden.filter(x=>x!==id);else hidden.push(id);saveTronLayout();applyTronLayout(true)}
function resetTronLayout(){tronLayout=defaultTronLayout();saveTronLayout();applyTronLayout(true)}
function startTronMove(event,id){if(event.button>0||event.target.closest('button'))return;event.preventDefault();let el=tronPanelEl(id),lastTarget=null;el.classList.add('tron-dragging');let bar=event.currentTarget;bar.setPointerCapture(event.pointerId);let move=e=>{let hit=document.elementsFromPoint(e.clientX,e.clientY).map(node=>node.closest&&node.closest('main.view-panel')).find(node=>node&&TRON_PANELS.some(p=>p.id+'-view'===node.id)&&!node.classList.contains('tron-hidden'));if(!hit||hit===el){lastTarget=null;return}if(hit===lastTarget)return;lastTarget=hit;let targetId=hit.id.replace(/-view$/,''),order=tronLayout.order,index=order.indexOf(targetId);order.splice(order.indexOf(id),1);order.splice(index,0,id);applyTronLayout(true)},up=()=>{bar.removeEventListener('pointermove',move);bar.removeEventListener('pointerup',up);bar.removeEventListener('pointercancel',up);el.classList.remove('tron-dragging');saveTronLayout()};bar.addEventListener('pointermove',move);bar.addEventListener('pointerup',up);bar.addEventListener('pointercancel',up)}
function startTronResize(event,id){if(event.button>0)return;event.preventDefault();event.stopPropagation();let handle=event.currentTarget,style=getComputedStyle(document.body),cols=style.gridTemplateColumns.split(' ').map(parseFloat),rows=style.gridTemplateRows.split(' ').map(parseFloat),gap=parseFloat(style.columnGap)||0,colUnit=(cols[0]||80)+gap,rowUnit=(rows[1]||60)+(parseFloat(style.rowGap)||0),start=tronLayout.size[id],x0=event.clientX,y0=event.clientY;handle.setPointerCapture(event.pointerId);let move=e=>{let c=Math.min(12,Math.max(3,Math.round(start.c+(e.clientX-x0)/colUnit))),r=Math.min(12,Math.max(2,Math.round(start.r+(e.clientY-y0)/rowUnit)));let size=tronLayout.size[id];if(size.c!==c||size.r!==r){tronLayout.size[id]={c,r};applyTronLayout(false)}},up=()=>{handle.removeEventListener('pointermove',move);handle.removeEventListener('pointerup',up);handle.removeEventListener('pointercancel',up);saveTronLayout()};handle.addEventListener('pointermove',move);handle.addEventListener('pointerup',up);handle.addEventListener('pointercancel',up)}
function initTronLayout(){tronLayout=loadTronLayout();let tray=document.createElement('div');tray.id='tron-layout-tray';tray.setAttribute('aria-label','Dashboard panels');tray.innerHTML='<span>Panels</span>';for(let p of TRON_PANELS){let el=tronPanelEl(p.id);if(!el)continue;let bar=document.createElement('div');bar.className='tron-panel-bar';bar.title='Drag to move';bar.innerHTML='<span class="tron-grip">&#8942;&#8942; '+p.title+'</span><button type="button" title="Hide panel" aria-label="Hide '+p.title+' panel">&minus;</button>';bar.addEventListener('pointerdown',e=>startTronMove(e,p.id));bar.querySelector('button').addEventListener('click',()=>toggleTronPanel(p.id));el.prepend(bar);let handle=document.createElement('div');handle.className='tron-resize';handle.title='Drag to resize';handle.addEventListener('pointerdown',e=>startTronResize(e,p.id));el.append(handle);let toggle=document.createElement('button');toggle.type='button';toggle.dataset.panel=p.id;toggle.textContent=p.title;toggle.title='Show or hide '+p.title;toggle.addEventListener('click',()=>toggleTronPanel(p.id));tray.append(toggle)}let reset=document.createElement('button');reset.type='button';reset.textContent='Reset';reset.title='Restore the default layout';reset.addEventListener('click',resetTronLayout);tray.append(reset);document.body.append(tray);applyTronLayout(false);if(window.ResizeObserver){let map=document.getElementById('map-view');if(map)new ResizeObserver(()=>{if(dashboardMap)dashboardMap.invalidateSize()}).observe(map)}}
function initConsoleDock(){let dock=document.getElementById('console-dock'),toggle=document.getElementById('console-toggle');if(!dock||!toggle)return;let collapsed=true;dock.classList.toggle('collapsed',collapsed);toggle.setAttribute('aria-expanded',String(!collapsed));restoreConsoleLayout();if(window.ResizeObserver)new ResizeObserver(()=>{if(!consoleDrag)saveConsoleLayout()}).observe(dock);window.addEventListener('resize',()=>clampConsolePosition(dock))}
const MUSIC_STREAM_URL='https://hirschmilch.de:7001/psytrance.mp3';
let musicAudio=null;
function advertNotificationsEnabled(){try{return localStorage.getItem('meshcore-advert-notifications')!=='off'}catch(error){return true}}
function syncAdvertNotifyControl(){let toggle=document.getElementById('advert-notify-toggle');if(toggle)toggle.checked=advertNotificationsEnabled();applyMusicSetting()}
function saveAdvertNotifySetting(){try{localStorage.setItem('meshcore-advert-notifications',document.getElementById('advert-notify-toggle').checked?'on':'off')}catch(error){}syncAdvertNotifyControl()}
function musicEnabled(){try{return localStorage.getItem('meshcore-music-enabled')==='on'}catch(error){return false}}
function musicVolume(){try{let saved=Number(localStorage.getItem('meshcore-music-volume'));return Number.isFinite(saved)&&saved>=0&&saved<=100&&localStorage.getItem('meshcore-music-volume')!==null?saved:50}catch(error){return 50}}
function updateMusicButton(){let label=musicAudio&&!musicAudio.paused?'Pause':'Play';document.querySelectorAll('.music-play-button').forEach(button=>button.textContent=label)}
function stopMusic(){if(!musicAudio)return;musicAudio.pause();musicAudio.removeAttribute('src');musicAudio.load();musicAudio=null;updateMusicButton()}
function toggleMusic(){if(musicAudio&&!musicAudio.paused){stopMusic();return}stopMusic();musicAudio=new Audio(MUSIC_STREAM_URL);musicAudio.volume=musicVolume()/100;musicAudio.addEventListener('pause',updateMusicButton);musicAudio.addEventListener('playing',updateMusicButton);musicAudio.addEventListener('error',()=>{let status=document.getElementById('banner-settings-status');if(status)status.textContent='Music stream unavailable.';stopMusic()});musicAudio.play().catch(()=>stopMusic());updateMusicButton()}
function setMusicVolume(value){document.querySelectorAll('.music-volume-slider').forEach(slider=>slider.value=value);try{localStorage.setItem('meshcore-music-volume',String(value))}catch(error){}if(musicAudio)musicAudio.volume=Number(value)/100}
function applyMusicSetting(){let enabled=musicEnabled(),toggle=document.getElementById('music-toggle'),controls=document.getElementById('music-controls');if(toggle)toggle.checked=enabled;if(controls)controls.hidden=!enabled;document.querySelectorAll('.music-volume-slider').forEach(slider=>slider.value=musicVolume());let header=document.getElementById('header-music');if(header)header.hidden=!enabled;if(!enabled)stopMusic()}
function saveMusicSetting(){try{localStorage.setItem('meshcore-music-enabled',document.getElementById('music-toggle').checked?'on':'off')}catch(error){}applyMusicSetting()}
function applyBannerVisibility(){let prefs={link:true,battery:true,weather:true,time:true};try{prefs={...prefs,...JSON.parse(localStorage.getItem('meshcore-banner-visibility')||'{}')}}catch(error){}let map={link:'banner-item-link',battery:'banner-item-battery',weather:'banner-item-weather',time:'banner-item-time'};for(let key of Object.keys(map)){let item=document.getElementById(map[key]);if(item)item.hidden=!prefs[key];let checkbox=document.getElementById('banner-toggle-'+key);if(checkbox)checkbox.checked=prefs[key]}}
function saveBannerVisibility(){let prefs={link:document.getElementById('banner-toggle-link').checked,battery:document.getElementById('banner-toggle-battery').checked,weather:document.getElementById('banner-toggle-weather').checked,time:document.getElementById('banner-toggle-time').checked};try{localStorage.setItem('meshcore-banner-visibility',JSON.stringify(prefs))}catch(error){}applyBannerVisibility()}
window.addEventListener('DOMContentLoaded',()=>{loadFavoriteNodes();fields();status();peers();loadAppConfig();setTimeout(loadOllamaModels,2500);setTimeout(()=>{status();peers();},1500);setTimeout(()=>{status();peers();},3500);setTimeout(peers,6000);initConsoleDock();applyBannerVisibility();syncAdvertNotifyControl();applyMusicSetting();syncNotificationControl();initTronLayout();if(document.body.dataset.theme==='tron'&&!window.isCompactDevice())showView('nodes');pollNoiseFloor();setInterval(pollNoiseFloor,2000);pollCpuTemp();setInterval(pollCpuTemp,2000);setInterval(refreshActiveHistory,3000);setInterval(loadLocalWeather,30*60*1000)});setInterval(status,2000);setInterval(peers,10000);
let _fnb58Cache=null;
let _fnb58Tf='week';
let _fnb58Offset=0;
let _fnb58Comp='month';

function setFnb58Timeframe(tf){_fnb58Tf=tf;_fnb58Offset=0;renderFnb58All();}
function stepFnb58Offset(delta){_fnb58Offset=Math.min(0,_fnb58Offset+delta);renderFnb58All();}
function resetFnb58Offset(){_fnb58Offset=0;renderFnb58All();}
function setFnb58CompMode(mode){_fnb58Comp=mode;renderFnb58All();}

function _isoDateLocal(dt){
  const y=dt.getFullYear(),m=String(dt.getMonth()+1).padStart(2,'0'),d=String(dt.getDate()).padStart(2,'0');
  return `${y}-${m}-${d}`;
}
function _updatePillStyles(containerId,attr,activeVal){
  const box=document.getElementById(containerId);
  if(!box)return;
  box.querySelectorAll('button').forEach(btn=>{
    const on=btn.getAttribute(attr)===activeVal;
    btn.style.background=on?'#38bdf8':'transparent';
    btn.style.color=on?'#06101c':'var(--muted)';
    btn.style.borderColor=on?'#38bdf8':'transparent';
  });
}
async function loadFnb58EnergyChart(){
  try{
    const r=await fetch('/api/fnb58/history',{cache:'no-store'});
    if(!r.ok)return;
    _fnb58Cache=await r.json();
    renderFnb58All();
  }catch(e){}
}
function setupHiDpiCanvas(canvas){
  const rect=canvas.getBoundingClientRect();
  const dpr=window.devicePixelRatio||1;
  const w=Math.max(300,Math.floor(rect.width||640));
  const h=Math.max(110,Math.floor(rect.height||170));
  canvas.width=w*dpr;canvas.height=h*dpr;
  const ctx=canvas.getContext('2d');
  ctx.scale(dpr,dpr);
  return {ctx,w,h};
}
function renderFnb58All(){
  if(!_fnb58Cache)return;
  _updatePillStyles('fnb58-tf-pills','data-tf',_fnb58Tf);
  _updatePillStyles('fnb58-comp-pills','data-comp',_fnb58Comp);
  const allDays=_fnb58Cache.all_days||{};
  const samples=Array.isArray(_fnb58Cache.samples)?_fnb58Cache.samples:[];
  const live=_fnb58Cache.live||{};
  const todayDt=new Date();todayDt.setHours(0,0,0,0);

  document.getElementById('fnb58-today-wh').textContent=Number(live.daily_wh||0).toFixed(2)+' Wh';
  document.getElementById('fnb58-live-power').textContent='Live: '+Number(live.power_w||0).toFixed(2)+' W ('+Number(live.voltage_v||0).toFixed(2)+'V)';
  document.getElementById('fnb58-soc-now').textContent=Number(live.bank_pct||0).toFixed(1)+'%';
  document.getElementById('fnb58-ble-status').textContent=live.connected?'BLE Connected':'BLE Disconnected';
  document.getElementById('fnb58-all-total').textContent=Number(live.total_wh||0).toFixed(2)+' Wh';

  let startDt=new Date(todayDt),endDt=new Date(todayDt),buckets=[],rangeLabel='';
  if(_fnb58Tf==='day'){
    startDt.setDate(startDt.getDate()+_fnb58Offset);
    endDt=new Date(startDt);endDt.setDate(endDt.getDate()+1);
    const dStr=_isoDateLocal(startDt);
    rangeLabel=_fnb58Offset===0?'Today ('+dStr.slice(5)+')':(_fnb58Offset===-1?'Yesterday ('+dStr.slice(5)+')':dStr);
    const dayObj=allDays[dStr]||{daily_wh:0,end_pct:live.bank_pct};
    buckets=[{label:dStr.slice(5),wh:Number(dayObj.daily_wh||0),pct:dayObj.end_pct,ts0:startDt.getTime()/1000,ts1:endDt.getTime()/1000}];
    document.getElementById('fnb58-period-lbl').textContent='DAY CONSUMPTION';
    document.getElementById('fnb58-main-chart-title').textContent='Power Profile (24-Hour Curve)';
    document.getElementById('fnb58-main-chart-legend').textContent='● Power (W)';
  }else if(_fnb58Tf==='week'){
    endDt.setDate(endDt.getDate()+_fnb58Offset*7);
    startDt=new Date(endDt);startDt.setDate(startDt.getDate()-6);
    for(let i=0;i<7;i++){
      const d=new Date(startDt);d.setDate(d.getDate()+i);
      const dStr=_isoDateLocal(d),obj=allDays[dStr]||{};
      const dNext=new Date(d);dNext.setDate(dNext.getDate()+1);
      buckets.push({label:dStr.slice(5),wh:Number(obj.daily_wh||0),pct:obj.end_pct??null,ts0:d.getTime()/1000,ts1:dNext.getTime()/1000});
    }
    rangeLabel=buckets[0].label+' → '+buckets[6].label;
    document.getElementById('fnb58-period-lbl').textContent='7-DAY CONSUMPTION';
    document.getElementById('fnb58-main-chart-title').textContent='Daily Consumption (7-Day Timeline)';
    document.getElementById('fnb58-main-chart-legend').textContent='● Consumption (Wh)';
  }else if(_fnb58Tf==='month'){
    const ref=new Date(todayDt.getFullYear(),todayDt.getMonth()+_fnb58Offset,1);
    startDt=new Date(ref.getFullYear(),ref.getMonth(),1);
    endDt=new Date(ref.getFullYear(),ref.getMonth()+1,1);
    const daysInMo=Math.round((endDt-startDt)/86400000);
    for(let i=0;i<daysInMo;i++){
      const d=new Date(startDt);d.setDate(d.getDate()+i);
      const dStr=_isoDateLocal(d),obj=allDays[dStr]||{};
      const dNext=new Date(d);dNext.setDate(dNext.getDate()+1);
      buckets.push({label:String(i+1),wh:Number(obj.daily_wh||0),pct:obj.end_pct??null,ts0:d.getTime()/1000,ts1:dNext.getTime()/1000});
    }
    rangeLabel=startDt.toLocaleString('default',{month:'short',year:'numeric'});
    document.getElementById('fnb58-period-lbl').textContent='MONTHLY CONSUMPTION';
    document.getElementById('fnb58-main-chart-title').textContent='Daily Consumption ('+rangeLabel+')';
    document.getElementById('fnb58-main-chart-legend').textContent='● Daily Wh';
  }else{
    const yr=todayDt.getFullYear()+_fnb58Offset;
    startDt=new Date(yr,0,1);endDt=new Date(yr+1,0,1);
    const mNames=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
    for(let m=0;m<12;m++){
      const m0=new Date(yr,m,1),m1=new Date(yr,m+1,1);
      const prefix=`${yr}-${String(m+1).padStart(2,'0')}-`;
      let sumWh=0,lastPct=null;
      Object.keys(allDays).sort().forEach(k=>{
        if(k.startsWith(prefix)){sumWh+=Number(allDays[k].daily_wh||0);if(allDays[k].end_pct!=null)lastPct=allDays[k].end_pct;}
      });
      buckets.push({label:mNames[m],wh:sumWh,pct:lastPct,ts0:m0.getTime()/1000,ts1:m1.getTime()/1000});
    }
    rangeLabel=String(yr);
    document.getElementById('fnb58-period-lbl').textContent='YEARLY CONSUMPTION';
    document.getElementById('fnb58-main-chart-title').textContent='Monthly Consumption ('+yr+')';
    document.getElementById('fnb58-main-chart-legend').textContent='● Monthly Wh';
  }

  document.getElementById('fnb58-chart-range').textContent=rangeLabel;
  const periodWh=buckets.reduce((s,b)=>s+b.wh,0);
  const nonZeroDays=Object.entries(allDays).filter(([k,v])=>{
    const t=new Date(k+'T00:00:00').getTime();
    return t>=startDt.getTime()&&t<endDt.getTime()&&Number(v.daily_wh||0)>0;
  }).length||1;
  document.getElementById('fnb58-wk-total').textContent=periodWh.toFixed(2)+' Wh';
  document.getElementById('fnb58-wk-avg').textContent='Avg '+(periodWh/nonZeroDays).toFixed(2)+' Wh/day';

  bindFnb58CanvasInspect();
  drawMainEnergyChart(buckets,samples,startDt.getTime()/1000,endDt.getTime()/1000);
  drawSocTimelineChart(buckets,samples,startDt.getTime()/1000,endDt.getTime()/1000);
  drawComparativeChart(allDays);
}
function drawMainEnergyChart(buckets,samples,t0,t1){
  const c=document.getElementById('fnb58-power-canvas');if(!c)return;
  const {ctx,w,h}=setupHiDpiCanvas(c);
  const pad={l:46,r:14,t:14,b:24};
  const cw=w-pad.l-pad.r,ch=h-pad.t-pad.b;
  ctx.clearRect(0,0,w,h);
  ctx.strokeStyle='rgba(148,163,184,0.16)';ctx.fillStyle='#8b9bb4';ctx.font='10px ui-monospace,monospace';

  if(_fnb58Tf==='day'){
    const pts=samples.filter(s=>s.ts>=t0&&s.ts<=t1);
    const maxW=Math.max(5,...pts.map(s=>Number(s.w||0)*1.25));
    for(let i=0;i<=4;i++){
      const y=pad.t+(ch*i/4);
      ctx.beginPath();ctx.moveTo(pad.l,y);ctx.lineTo(w-pad.r,y);ctx.stroke();
      ctx.fillText((maxW*(1-i/4)).toFixed(1)+'W',4,y+3);
    }
    [0.25,0.5,0.75].forEach((frac,i)=>{
      const x=pad.l+cw*frac;
      ctx.beginPath();ctx.moveTo(x,pad.t);ctx.lineTo(x,pad.t+ch);ctx.stroke();
      ctx.fillText(['6 AM','Noon','6 PM'][i],x-14,h-7);
    });
    if(pts.length>0){
      ctx.beginPath();
      pts.forEach((s,idx)=>{
        const x=pad.l+((s.ts-t0)/(t1-t0))*cw;
        const y=pad.t+ch-(Math.min(maxW,Number(s.w||0))/maxW)*ch;
        if(idx===0){ctx.moveTo(x,pad.t+ch);ctx.lineTo(x,y);}else ctx.lineTo(x,y);
      });
      const lastX=pad.l+((pts[pts.length-1].ts-t0)/(t1-t0))*cw;
      ctx.lineTo(lastX,pad.t+ch);ctx.closePath();
      ctx.fillStyle='rgba(52,211,153,0.32)';ctx.fill();
      ctx.beginPath();
      pts.forEach((s,idx)=>{
        const x=pad.l+((s.ts-t0)/(t1-t0))*cw;
        const y=pad.t+ch-(Math.min(maxW,Number(s.w||0))/maxW)*ch;
        if(idx===0)ctx.moveTo(x,y);else ctx.lineTo(x,y);
      });
      ctx.strokeStyle='#34d399';ctx.lineWidth=2;ctx.stroke();ctx.lineWidth=1;
      if(_fnb58HoverRatio!==null){
        const targetTs=t0+_fnb58HoverRatio*(t1-t0);
        let best=pts[0],bestDiff=Math.abs(pts[0].ts-targetTs);
        pts.forEach(s=>{const d=Math.abs(s.ts-targetTs);if(d<bestDiff){best=s;bestDiff=d;}});
        const hx=pad.l+((best.ts-t0)/(t1-t0))*cw;
        const hy=pad.t+ch-(Math.min(maxW,Number(best.w||0))/maxW)*ch;
        ctx.strokeStyle='rgba(255,255,255,0.45)';ctx.setLineDash([3,3]);
        ctx.beginPath();ctx.moveTo(hx,pad.t);ctx.lineTo(hx,pad.t+ch);ctx.stroke();ctx.setLineDash([]);
        ctx.fillStyle='#34d399';ctx.beginPath();ctx.arc(hx,hy,4,0,Math.PI*2);ctx.fill();
        ctx.strokeStyle='#06101c';ctx.lineWidth=1.5;ctx.stroke();ctx.lineWidth=1;
        const dtStr=new Date(best.ts*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});
        const lbl=`${dtStr} · ${Number(best.w||0).toFixed(2)} W · ${Number(best.wh||0).toFixed(2)} Wh`;
        ctx.font='600 11px ui-monospace,monospace';
        const tw=ctx.measureText(lbl).width+14;
        const bx=Math.min(w-pad.r-tw,Math.max(pad.l+4,hx-tw/2));
        ctx.fillStyle='rgba(11,17,26,0.92)';ctx.fillRect(bx,pad.t+2,tw,20);
        ctx.strokeStyle='#34d399';ctx.strokeRect(bx,pad.t+2,tw,20);
        ctx.fillStyle='#f1f5f9';ctx.fillText(lbl,bx+7,pad.t+15);
      }
    }else{
      ctx.fillText('Waiting for 15-min interval samples...',pad.l+16,pad.t+ch/2);
    }
    return;
  }

  const maxWh=Math.max(10,...buckets.map(b=>b.wh*1.18));
  for(let i=0;i<=4;i++){
    const y=pad.t+(ch*i/4);
    ctx.beginPath();ctx.moveTo(pad.l,y);ctx.lineTo(w-pad.r,y);ctx.stroke();
    ctx.fillText((maxWh*(1-i/4)).toFixed(0)+'Wh',4,y+3);
  }
  const colW=cw/Math.max(1,buckets.length);
  const stepLbl=buckets.length>15?3:1;
  buckets.forEach((b,idx)=>{
    const x0=pad.l+idx*colW;
    const bh=(b.wh/maxWh)*ch;
    const bw=Math.max(4,colW*0.52);
    const bx=x0+(colW-bw)/2;
    const by=pad.t+ch-bh;
    ctx.fillStyle='rgba(52,211,153,0.34)';
    ctx.fillRect(bx,by,bw,bh);
    ctx.strokeStyle='#34d399';
    ctx.strokeRect(bx,by,bw,bh);
    if(b.wh>0 && buckets.length<=12){
      ctx.fillStyle='#e2e8f0';
      ctx.fillText(b.wh.toFixed(1),bx,Math.max(pad.t+10,by-4));
    }
    if(idx%stepLbl===0){
      ctx.fillStyle='#8b9bb4';
      ctx.fillText(b.label,x0+colW*0.2,h-7);
    }
  });
  if(_fnb58HoverRatio!==null && buckets.length){
    const idx=Math.min(buckets.length-1,Math.max(0,Math.floor(_fnb58HoverRatio*buckets.length)));
    const b=buckets[idx];
    const hx=pad.l+(idx+0.5)*colW;
    ctx.strokeStyle='rgba(255,255,255,0.45)';ctx.setLineDash([3,3]);
    ctx.beginPath();ctx.moveTo(hx,pad.t);ctx.lineTo(hx,pad.t+ch);ctx.stroke();ctx.setLineDash([]);
    const lbl=`${b.label} · ${b.wh.toFixed(2)} Wh`+(b.pct!=null?` · ${Number(b.pct).toFixed(1)}%`:'');
    ctx.font='600 11px ui-monospace,monospace';
    const tw=ctx.measureText(lbl).width+14;
    const bx=Math.min(w-pad.r-tw,Math.max(pad.l+4,hx-tw/2));
    ctx.fillStyle='rgba(11,17,26,0.92)';ctx.fillRect(bx,pad.t+2,tw,20);
    ctx.strokeStyle='#38bdf8';ctx.strokeRect(bx,pad.t+2,tw,20);
    ctx.fillStyle='#f1f5f9';ctx.fillText(lbl,bx+7,pad.t+15);
  }
}

function drawSocTimelineChart(buckets,samples,t0,t1){
  const c=document.getElementById('fnb58-soc-canvas');if(!c)return;
  const {ctx,w,h}=setupHiDpiCanvas(c);
  const pad={l:46,r:14,t:12,b:22};
  const cw=w-pad.l-pad.r,ch=h-pad.t-pad.b;
  ctx.clearRect(0,0,w,h);
  ctx.strokeStyle='rgba(148,163,184,0.16)';ctx.fillStyle='#8b9bb4';ctx.font='10px ui-monospace,monospace';
  [100,75,50,25,0].forEach((pct,i)=>{
    const y=pad.t+(ch*i/4);
    ctx.beginPath();ctx.moveTo(pad.l,y);ctx.lineTo(w-pad.r,y);ctx.stroke();
    ctx.fillText(pct+'%',6,y+3);
  });
  const pts=samples.filter(s=>s.ts>=t0&&s.ts<=t1&&s.pct!=null);
  if(pts.length>1){
    ctx.beginPath();
    pts.forEach((s,idx)=>{
      const x=pad.l+((s.ts-t0)/(t1-t0))*cw;
      const y=pad.t+ch-(Math.max(0,Math.min(100,Number(s.pct)))/100)*ch;
      if(idx===0)ctx.moveTo(x,y);else ctx.lineTo(x,y);
    });
    ctx.strokeStyle='#38bdf8';ctx.lineWidth=2;ctx.stroke();ctx.lineWidth=1;
  }else{
    const colW=cw/Math.max(1,buckets.length);
    ctx.beginPath();let started=false;
    buckets.forEach((b,idx)=>{
      if(b.pct==null)return;
      const x=pad.l+(idx+0.5)*colW;
      const y=pad.t+ch-(Math.max(0,Math.min(100,Number(b.pct)))/100)*ch;
      if(!started){ctx.moveTo(x,y);started=true;}else ctx.lineTo(x,y);
    });
    ctx.strokeStyle='#38bdf8';ctx.lineWidth=2;ctx.stroke();ctx.lineWidth=1;
  }
}

function drawComparativeChart(allDays){
  const c=document.getElementById('fnb58-comp-canvas');if(!c)return;
  const {ctx,w,h}=setupHiDpiCanvas(c);
  const pad={l:46,r:14,t:16,b:24};
  const cw=w-pad.l-pad.r,ch=h-pad.t-pad.b;
  ctx.clearRect(0,0,w,h);
  ctx.strokeStyle='rgba(148,163,184,0.16)';ctx.fillStyle='#8b9bb4';ctx.font='10px ui-monospace,monospace';

  const curYr=new Date().getFullYear();
  const foundYrs=new Set([curYr]);
  Object.keys(allDays).forEach(k=>{
    const y=Number(k.slice(0,4));
    if(y>=2026 && Number(allDays[k]?.daily_wh||0)>0)foundYrs.add(y);
  });
  const years=[...foundYrs].sort((a,b)=>a-b);
  const palette=['#38bdf8','#34d399','#fbbf24','#a855f7'];
  let labels=[],series=[];

  if(_fnb58Comp==='month'){
    labels=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
    series=years.map((yr,yi)=>({
      name:String(yr),
      color:palette[yi],
      vals:labels.map((_,m)=>{
        const pfx=`${yr}-${String(m+1).padStart(2,'0')}-`;
        return Object.keys(allDays).reduce((s,k)=>k.startsWith(pfx)?s+Number(allDays[k].daily_wh||0):s,0);
      })
    }));
  }else if(_fnb58Comp==='quarter'){
    labels=['Q1','Q2','Q3','Q4'];
    series=years.map((yr,yi)=>({
      name:String(yr),
      color:palette[yi],
      vals:[0,1,2,3].map(q=>{
        let sum=0;
        for(let m=q*3+1;m<=q*3+3;m++){
          const pfx=`${yr}-${String(m).padStart(2,'0')}-`;
          sum+=Object.keys(allDays).reduce((s,k)=>k.startsWith(pfx)?s+Number(allDays[k].daily_wh||0):s,0);
        }
        return sum;
      })
    }));
  }else{
    labels=years.map(String);
    series=[{
      name:'Annual Wh',
      color:'#34d399',
      vals:years.map(yr=>Object.keys(allDays).reduce((s,k)=>k.startsWith(`${yr}-`)?s+Number(allDays[k].daily_wh||0):s,0))
    }];
  }

  const allVals=series.flatMap(s=>s.vals);
  const maxVal=Math.max(10,...allVals.map(v=>v*1.18));
  for(let i=0;i<=4;i++){
    const y=pad.t+(ch*i/4);
    ctx.beginPath();ctx.moveTo(pad.l,y);ctx.lineTo(w-pad.r,y);ctx.stroke();
    ctx.fillText((maxVal*(1-i/4)).toFixed(0)+'Wh',4,y+3);
  }
  const grpW=cw/Math.max(1,labels.length);
  const barW=Math.max(4,Math.min(18,(grpW*0.72)/Math.max(1,series.length)));
  labels.forEach((lbl,li)=>{
    const gx=pad.l+li*grpW+(grpW-barW*series.length)/2;
    series.forEach((s,si)=>{
      const val=s.vals[li]||0;
      const bh=(val/maxVal)*ch;
      const bx=gx+si*barW;
      const by=pad.t+ch-bh;
      ctx.fillStyle=s.color;
      ctx.fillRect(bx,by,Math.max(3,barW-1.5),bh);
    });
    ctx.fillStyle='#8b9bb4';
    ctx.fillText(lbl,pad.l+li*grpW+grpW*0.3,h-7);
  });
  const leg=document.getElementById('fnb58-comp-legend');
  if(leg)leg.innerHTML=series.map(s=>`<span style="color:${s.color};margin-right:10px">■ ${s.name}</span>`).join('');
}
let _fnb58HoverRatio=null;
function bindFnb58CanvasInspect(){
  const c=document.getElementById('fnb58-power-canvas');
  if(!c||c.dataset.inspectBound)return;
  c.dataset.inspectBound='1';
  c.style.cursor='crosshair';
  const pick=ev=>{
    const rect=c.getBoundingClientRect();
    const clientX=ev.touches?ev.touches[0].clientX:ev.clientX;
    const padL=46,padR=14;
    const cw=Math.max(1,rect.width-padL-padR);
    _fnb58HoverRatio=Math.max(0,Math.min(1,(clientX-rect.left-padL)/cw));
    renderFnb58All();
  };
  c.addEventListener('click',pick);
  c.addEventListener('mousemove',ev=>{if(ev.buttons===1||_fnb58HoverRatio!==null)pick(ev);});
  c.addEventListener('dblclick',()=>{_fnb58HoverRatio=null;renderFnb58All();});
}
function drawFnb58SocChart(days,samples){
const c=document.getElementById('fnb58-soc-canvas');if(!c)return;
const {ctx,w,h}=setupHiDpiCanvas(c);
const pad={l:46,r:14,t:12,b:24};
const cw=w-pad.l-pad.r,ch=h-pad.t-pad.b;
ctx.clearRect(0,0,w,h);
ctx.strokeStyle='rgba(148,163,184,0.16)';ctx.fillStyle='#8b9bb4';ctx.font='10px ui-monospace,monospace';
[100,75,50,25,0].forEach((pct,i)=>{
const y=pad.t+(ch*i/4);
ctx.beginPath();ctx.moveTo(pad.l,y);ctx.lineTo(w-pad.r,y);ctx.stroke();
ctx.fillText(pct+'%',6,y+3);
});
const colW=cw/Math.max(1,days.length);
days.forEach((d,idx)=>{
const x0=pad.l+idx*colW;
if(idx>0){ctx.beginPath();ctx.moveTo(x0,pad.t);ctx.lineTo(x0,pad.t+ch);ctx.stroke();}
ctx.fillText(d.date.slice(5),x0+colW*0.28,h-7);
});
if(days.length){
const startTs=new Date(days[0].date+'T00:00:00').getTime()/1000;
const endTs=startTs+days.length*86400;
const pts=samples.filter(s=>s.ts>=startTs&&s.ts<=endTs&&s.pct!=null);
if(pts.length>1){
ctx.beginPath();
pts.forEach((s,idx)=>{
const x=pad.l+((s.ts-startTs)/(endTs-startTs))*cw;
const y=pad.t+ch-(Math.max(0,Math.min(100,Number(s.pct)))/100)*ch;
if(idx===0)ctx.moveTo(x,y);else ctx.lineTo(x,y);
});
ctx.strokeStyle='#34d399';ctx.lineWidth=2;ctx.stroke();ctx.lineWidth=1;
}else{
ctx.beginPath();let started=false;
days.forEach((d,idx)=>{
if(d.end_pct==null)return;
const x=pad.l+(idx+0.5)*colW;
const y=pad.t+ch-(Math.max(0,Math.min(100,Number(d.end_pct)))/100)*ch;
if(!started){ctx.moveTo(x,y);started=true;}else ctx.lineTo(x,y);
});
ctx.strokeStyle='#34d399';ctx.lineWidth=2;ctx.stroke();ctx.lineWidth=1;
}
}
}
</script><link rel="icon" type="image/png" href="/dashboard-logo.png?v=2"><style id="mobile-native-fix">
@media (max-width: 920px) {
  :root {
    --mc-bg: #0b111a;
    --mc-surface: #131d2b;
    --mc-border: #1e2d42;
    --mc-blue: #2997ff;
    --mc-green: #22c55e;
    --mc-red: #ef4444;
    --mc-text: #f1f5f9;
    --mc-muted: #94a3b8;
  }
  html, body {
    margin: 0 !important; padding: 0 !important;
    width: 100vw !important; height: 100dvh !important;
    overflow: hidden !important; background: var(--mc-bg) !important;
    color: var(--mc-text) !important; position: fixed !important;
    inset: 0 !important; overscroll-behavior: none !important;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui, sans-serif !important;
  }
  .top-nav, .nav-tabs, .main-tabs, .tab-bar, [data-view-btn], #toast-stack, #mc-watch-toasts { display: none !important; }

  /* Pinned Top App Header */
  #mobile-app-header {
    position: fixed !important; top: 0; left: 0; right: 0;
    padding: calc(env(safe-area-inset-top) + 6px) 12px 8px 12px;
    background: #0d1520 !important;
    border-bottom: 1px solid #172233;
    display: flex !important; flex-direction: column; gap: 6px;
    z-index: 1000; box-sizing: border-box;
  }
  .mh-top-row {
    display: flex; align-items: center; justify-content: space-between; width: 100%;
  }
  .mh-left { display: flex; align-items: center; gap: 8px; min-width: 0; }
  #mobile-header-back {
    display: none; background: transparent; border: none;
    color: var(--mc-text); font-size: 24px; padding: 0 6px 0 0; cursor: pointer;
  }
  #mobile-app-header.is-subview #mobile-header-back { display: inline-flex; }
  #mobile-header-title { font-size: 18px; font-weight: 700; color: #fff; line-height: 1.1; }

  .mh-right { display: flex; align-items: center; gap: 8px; }
  #mht-conn-badge {
    display: inline-flex; align-items: center; gap: 5px;
    font-size: 11.5px; font-weight: 600;
    padding: 4px 9px; border-radius: 999px;
    background: rgba(34, 197, 94, 0.12); color: #4ade80;
    border: 1px solid rgba(34, 197, 94, 0.28);
  }
  #mht-conn-badge.is-disconnected {
    background: rgba(239, 68, 68, 0.14); color: #f87171;
    border-color: rgba(239, 68, 68, 0.3);
  }
  #mobile-overflow-btn {
    background: rgba(255,255,255,0.05); border: 1px solid #1e2d42; border-radius: 10px;
    color: var(--mc-text); font-size: 18px; width: 32px; height: 32px;
    display: flex; align-items: center; justify-content: center; cursor: pointer;
  }

  /* Portrait-Friendly Telemetry Grid (No Horizontal Clipping) */
  #mh-telemetry-bar {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 4px 8px;
    font-size: 11px; font-weight: 600; color: var(--mc-muted);
    background: #080d14; border: 1px solid #172233;
    border-radius: 9px; padding: 5px 9px;
    box-sizing: border-box; width: 100%;
  }
  .mht-pill { display: inline-flex; align-items: center; gap: 4px; color: #e2e8f0; white-space: nowrap; }

  /* Floating 3-Dot Device & Node Menu */
  #mobile-overflow-menu {
    position: fixed !important; top: calc(46px + env(safe-area-inset-top)); right: 12px;
    background: #142030; border: 1px solid #24364d; border-radius: 14px;
    padding: 6px; z-index: 1200; box-shadow: 0 14px 32px rgba(0,0,0,0.75); min-width: 205px;
  }
  #mobile-overflow-menu[hidden] { display: none !important; }
  #mobile-overflow-menu .menu-sec {
    font-size: 10px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.06em;
    color: #64748b; padding: 6px 12px 2px 12px;
  }
  #mobile-overflow-menu button {
    display: flex; align-items: center; gap: 10px; width: 100%; text-align: left;
    background: transparent; border: none; color: var(--mc-text); padding: 10px 12px;
    font-size: 13.5px; font-weight: 500; border-radius: 9px; cursor: pointer;
  }
  #mobile-overflow-menu hr { border: 0; border-top: 1px solid #24364d; margin: 4px 8px; }

  /* Long-Press Bottom Action Sheet */
  #node-context-backdrop {
    position: fixed; inset: 0; background: rgba(0,0,0,0.6); z-index: 1300;
    display: flex; align-items: flex-end; justify-content: center;
  }
  #node-context-backdrop[hidden] { display: none !important; }
  #node-context-sheet {
    width: 100%; max-width: 500px; background: #131d2b;
    border-top: 1px solid #24364d; border-radius: 20px 20px 0 0;
    padding: 12px 16px calc(18px + env(safe-area-inset-bottom)) 16px;
  }
  .ncs-handle { width: 36px; height: 4px; background: #334155; border-radius: 2px; margin: 0 auto 12px auto; }
  #ncs-title { font-size: 16px; font-weight: 700; color: #fff; margin-bottom: 10px; }
  #node-context-sheet button {
    display: flex; align-items: center; gap: 12px; width: 100%;
    background: #192638; border: 1px solid #24364d; color: #f1f5f9;
    padding: 12px 14px; border-radius: 12px; font-size: 14px; font-weight: 600;
    margin-bottom: 8px; cursor: pointer;
  }
  #node-context-sheet button.ncs-cancel {
    background: transparent; border-color: transparent; color: #94a3b8; justify-content: center;
  }

  /* Main Scrollable Content Area (Auto-adjusts below header) */
  #app-main-scroll {
    position: fixed !important;
    top: calc(114px + env(safe-area-inset-top)) !important;
    bottom: calc(66px + env(safe-area-inset-bottom)) !important;
    left: 0 !important; right: 0 !important;
    overflow-y: auto !important; overflow-x: hidden !important;
    -webkit-overflow-scrolling: touch;
    padding: 8px 12px 24px 12px !important;
    box-sizing: border-box !important;
  }

  /* Make inner Settings sub-tabs cleanly scrollable in portrait */
  [role="tablist"], .settings-tabs, .sub-tabs {
    display: flex !important;
    overflow-x: auto !important;
    white-space: nowrap !important;
    gap: 6px !important;
    padding-bottom: 6px !important;
    scrollbar-width: none !important;
  }
  [role="tablist"]::-webkit-scrollbar, .settings-tabs::-webkit-scrollbar { display: none !important; }
  [role="tablist"] button, .settings-tabs button, .sub-tabs button {
    flex: 0 0 auto !important;
    padding: 6px 10px !important;
    font-size: 11.5px !important;
  }

  /* Clean Contact & Channel Cards */
  .contact-item, .node-item, .channel-item, .dm-item,
  #nodes-list > div, #channels-list > div, .list-item {
    background: var(--mc-surface) !important; border: 1px solid var(--mc-border) !important;
    border-radius: 14px !important; padding: 11px 13px !important; margin-bottom: 9px !important;
    display: flex !important; align-items: center !important; gap: 10px !important;
    user-select: none; -webkit-user-select: none;
  }
  input[type="text"], input[type="search"], select {
    background: var(--mc-surface) !important; border: 1px solid var(--mc-border) !important;
    border-radius: 12px !important; color: var(--mc-text) !important;
    padding: 9px 12px !important; font-size: 14px !important; max-width: 100% !important;
  }
  img, video, canvas, iframe { max-width: 100% !important; height: auto !important; border-radius: 10px; }

  /* Pinned Static Bottom Navigation Bar */
  #mobile-bottom-nav {
    position: fixed !important; bottom: 0 !important; left: 0 !important; right: 0 !important; top: auto !important;
    height: calc(66px + env(safe-area-inset-bottom));
    padding: 6px 4px env(safe-area-inset-bottom) 4px;
    background: #0a1018 !important; border-top: 1px solid #172233 !important;
    display: grid !important; grid-template-columns: repeat(6, 1fr) !important;
    align-items: center; z-index: 1000; box-sizing: border-box;
  }
  #mobile-bottom-nav button {
    background: transparent !important; border: none !important; color: var(--mc-muted) !important;
    display: flex !important; flex-direction: column !important;
    align-items: center !important; justify-content: center !important;
    gap: 3px; padding: 2px 0 !important; margin: 0 !important; min-width: 0 !important; cursor: pointer;
  }
  #mobile-bottom-nav .mbn-pill {
    width: 44px; height: 26px; border-radius: 13px;
    display: flex; align-items: center; justify-content: center;
  }
  #mobile-bottom-nav .mbn-pill svg {
    width: 19px; height: 19px; stroke: currentColor; fill: none;
    stroke-width: 1.9; stroke-linecap: round; stroke-linejoin: round;
  }
  #mobile-bottom-nav button[aria-pressed="true"] .mbn-pill { background: var(--mc-blue) !important; color: #fff !important; }
  #mobile-bottom-nav .mbn-label { font-size: 10.5px; font-weight: 500; white-space: nowrap; }
  #mobile-bottom-nav button[aria-pressed="true"] .mbn-label { color: #fff !important; font-weight: 600; }
}
</style>

</head><body data-theme="__INITIAL_THEME__"><script>(function(){try{var t=localStorage.getItem('meshcore-active-theme')||document.body.dataset.theme;if(t==='tron'||t==='tron2'){document.body.dataset.theme='tron';document.body.dataset.tronVariant=t==='tron2'?'tron2':'';}else if(t){document.body.dataset.theme=t;document.body.dataset.tronVariant='';}}catch(e){}})();</script>
<header class="dashboard-header">
<div class="brand-lockup"><img class="dashboard-logo" src="/dashboard-logo.png" alt="Dashboard logo"><div class="brand-copy"><span class="header-label">MESHCORE + OLLAMA</span><h1>DASHBOARD</h1></div></div>
<section id="header-music" class="incoming-adverts" aria-label="Music stream" hidden><div class="incoming-adverts-heading"><h3>Psytrance</h3></div><button type="button" class="music-play-button" onclick="toggleMusic()">Play</button><input type="range" class="music-volume-slider" min="0" max="100" value="50" aria-label="Volume" oninput="setMusicVolume(this.value)"></section>
<section class="noise-floor" aria-label="Noise floor"><div class="noise-floor-heading"><h3>Noise Floor</h3><span id="noise-floor-value" class="noise-floor-value">-- dBm</span></div><canvas id="noise-floor-canvas" class="noise-floor-canvas" role="img" aria-label="Real-time noise floor in dBm"></canvas><div class="cpu-temp" title="CPU temperature"><h3>CPU</h3><span id="cpu-temp-value" class="noise-floor-value">--°F</span></div></section>
<nav class="top-nav" aria-label="Dashboard pages"><button type="button" class="nav-tab" data-view="nodes" aria-pressed="true" onclick="showView('nodes')">Nodes</button><button type="button" class="nav-tab" data-view="openwebrx" aria-pressed="false" onclick="showView('openwebrx')">OpenWebRX+</button><button type="button" class="nav-tab" data-view="livemap" aria-pressed="false" onclick="showView('livemap')">Live Map</button><button type="button" class="nav-tab" data-view="energy" aria-pressed="false" onclick="showView('energy')">Energy</button><button type="button" class="nav-tab" data-view="channels" aria-pressed="false" onclick="showView('channels')">Channels</button><button type="button" class="nav-tab" data-view="map" aria-pressed="false" onclick="showView('map')">Map <span class="nav-count" id="map-node-count" hidden>0</span></button><button type="button" class="nav-tab" data-view="analyzer" aria-pressed="false" onclick="showView('analyzer')">RX Log <span class="nav-count" id="analyzer-count" hidden>0</span></button><button type="button" class="nav-tab" data-view="settings" aria-pressed="false" onclick="showView('settings');if(typeof loadLedBannerSettings==='function')loadLedBannerSettings()">App Settings</button><button type="button" class="nav-tab" data-view="device-settings" aria-pressed="false" onclick="showView('device-settings')">Device Settings</button></nav>
<div class="header-meta">
<div id="banner-item-link" class="header-meta-item"><span id="status" class="header-status disconnected">DISCONNECTED</span></div>
<div id="banner-item-battery" class="header-meta-item"><div class="battery-readings"><span class="battery-reading"><span class="header-label">RADIO</span><span id="gateway_battery" class="header-metric">100%</span></span><span class="battery-reading" style="cursor:pointer" onclick="calibrateFnb58Bank()" title="30,800 mAh (5V) bank (click to set % after recharge)"><span class="header-label">SYSTEM</span><span id="system_battery" class="header-metric">19%</span></span><span class="battery-reading" title="Resets automatically every 24h at midnight"><span class="header-label">DAILY (24H)</span><span id="fnb58_daily" class="header-metric">0.00 Wh</span></span><span class="battery-reading" title="Total cumulative energy since tracking started"><span class="header-label">TOTAL</span><span id="fnb58_total" class="header-metric">0.00 Wh</span></span></div></div>
<div id="banner-item-weather" class="header-meta-item weather-widget" aria-live="polite"><span id="weather-location" class="header-label weather-place">Location not set</span><div class="weather-current"><span id="weather-icon" class="weather-icon" role="img" aria-label="Weather condition unavailable" title="Weather condition unavailable"></span><strong id="weather-temperature">--°F</strong><span id="weather-condition">Set location</span><span id="weather-extra" class="weather-extra"></span></div></div>
<div id="banner-item-time" class="header-meta-item"><span id="current-datetime" class="header-metric">--</span></div>
</div>
<div class="tron-quick-tabs" aria-label="TRON navigation"><button type="button" onclick="showView('nodes')">Dashboard</button><button type="button" onclick="showView('openwebrx')">OpenWebRX+</button><button type="button" class="nav-tab" data-view="livemap" aria-pressed="false" onclick="showView('livemap')">Live Map</button><button type="button" class="nav-tab" data-view="energy" aria-pressed="false" onclick="showView('energy')">Energy</button><button type="button" onclick="showView('settings');if(typeof loadLedBannerSettings==='function')loadLedBannerSettings()">App Settings</button><button type="button" onclick="showView('device-settings')">Device Settings</button></div>
</header>
<main id="nodes-view" class="view-panel page-view">
<div class="messages-layout">
<aside class="card conversation-rail"><div class="panel-heading"><div><span class="eyebrow">DIRECT MESSAGES</span><h2>Nodes</h2></div><span class="panel-index">02</span></div><div class="conversation-filters"><div class="node-search-label"><label for="node-search">Search</label><div class="search-input-row"><input type="search" id="node-search" autocomplete="off" data-lpignore="true" readonly onfocus="this.removeAttribute('readonly')" autocomplete="off" data-lpignore="true" readonly onfocus="this.removeAttribute('readonly')" placeholder="Filter by name or ID" oninput="renderConversationTargets('node')"><details class="search-filter-menu"><summary aria-label="Sort and type filters" title="Sort and type filters"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16l-6.5 7.5v5l-3 1.5v-6.5L4 5Z"/></svg></summary><div class="search-filter-panel"><label for="node-sort">Sort<select id="node-sort" onchange="saveFilterPrefs();renderConversationTargets('node')"><option value="az">A-Z</option><option value="heard">Heard recently</option><option value="messages">Latest messages</option></select></label><label for="node-type-filter">Type<select id="node-type-filter" onchange="saveFilterPrefs();renderConversationTargets('node')"><option value="all">All</option><option value="favorites">Favorites</option><option value="users">Users</option><option value="repeaters">Repeaters</option><option value="room-servers">Room servers</option><option value="sensors">Sensors</option></select></label><label for="node-chat-filter">Chats<select id="node-chat-filter" onchange="saveFilterPrefs();renderConversationTargets('node')"><option value="active">Active</option><option value="archived">Archived</option><option value="all">All</option></select></label></div></details></div></div></div><div class="conversation-target-list" id="node-target-list"><p class="map-empty">Waiting for nodes...</p></div></aside>
<section class="card chat-panel"><div class="chat-header"><div class="chat-header-main"><div class="chat-header-copy"><strong id="node-chat-title">Select a node</strong><span id="node-chat-detail">Choose a node to view its conversation.</span></div><details class="chat-actions" id="node-chat-options"><summary aria-label="Node chat options">Options</summary><div class="chat-action-menu"><button id="node-clear-action" type="button" disabled onclick="manageConversation('node','clear')">Clear chat</button><button id="node-archive-action" type="button" disabled onclick="manageConversation('node','archive')">Archive chat</button><button id="node-pin-action" type="button" disabled onclick="manageConversation('node','pin')">Pin chat</button><button id="node-delete-action" type="button" disabled onclick="deleteTarget('node')">Delete node</button></div></details></div></div><div id="node-chat-history"></div><div id="node-manage-panel" class="manage-panel" hidden></div><form onsubmit="sendMessage(event,'node','node-message','node-chat-history')"><button type="button" class="secondary mc-emoji-btn" onclick="toggleMeshEmojiPicker(this,'node-message')" title="MeshCore Emojis" aria-label="Insert emoji" style="width:auto;padding:0 10px;font-size:16px">😊</button><input id="node-message" maxlength="100" placeholder="Message selected node" required><button id="node-send" disabled>Send</button></form></section>
</div>
</main>
<main id="openwebrx-view" class="view-panel page-view" hidden><section class="card" style="padding:14px"><div class="panel-heading" style="margin-bottom:10px"><div><span class="eyebrow">ON-DEMAND USB RTL-SDR WATERFALL &amp; DECODERS</span><h2>OpenWebRX+</h2></div><div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center"><button type="button" id="owrx-start-btn" onclick="startOpenWebRx()">Start OpenWebRX+</button><button type="button" class="secondary" id="owrx-stop-btn" onclick="stopOpenWebRx()">Stop &amp; Resume NOAA Alerts</button><a id="owrx-ext-link" href="#" target="_blank" rel="noopener" onclick="this.href='http://'+location.hostname+':8073/'" style="margin-left:6px;font-size:0.88rem">Open Full Tab (:8073) ↗</a></div></div><p id="owrx-status" class="settings-description" style="margin:0 0 10px">Stopped (0% CPU). Click <strong>Start OpenWebRX+</strong> to pause background NOAA SAME alerts and launch the live USB SDR waterfall &amp; decoders (admin login: <code>admin</code> / <code>meshcore</code>).</p><iframe id="owrx-frame" title="OpenWebRX+" style="width:100%;height:78vh;min-height:580px;border:1px solid rgba(255,255,255,0.14);border-radius:10px;background:#090d12" hidden></iframe></section></main>
<main id="livemap-view" class="view-panel page-view" hidden><section class="card" style="padding:14px"><div class="panel-heading" style="margin-bottom:10px"><div><span class="eyebrow">REAL-TIME RF ROUTES · NODE WATCHER</span><h2>Live Map</h2></div><div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center"><div id="lm-subtabs" style="display:inline-flex;gap:4px;background:#0b1220;padding:4px;border-radius:8px;border:1px solid #1e293b"><button type="button" class="lm-tab active" data-lmtab="map" onclick="switchLiveMapTab('map')">🗺 Map</button><button type="button" class="lm-tab secondary" data-lmtab="chatter" onclick="switchLiveMapTab('chatter')">💬 Chatter</button><button type="button" class="lm-tab secondary" data-lmtab="mynodes" onclick="switchLiveMapTab('mynodes')">📡 My Nodes</button><button type="button" class="lm-tab secondary" data-lmtab="unfollowed" onclick="switchLiveMapTab('unfollowed')">📻 Unfollowed Channels <span id="lm-unfollowed-badge"></span></button><button type="button" class="lm-tab secondary" data-lmtab="neighbors" onclick="switchLiveMapTab('neighbors')">🔗 Neighbors &amp; Adverts <span id="lm-neighbors-badge"></span></button></div><label title="Start or pause background MQTT Live Map service" style="display:inline-flex;align-items:center;gap:6px;background:#0b1220;padding:4px 10px;border-radius:999px;border:1px solid #1e293b;cursor:pointer;font-size:11px;margin:0"><input type="checkbox" id="lm-service-toggle" onchange="toggleLiveMapService(this.checked)" style="width:32px;height:16px;accent-color:#00d8ff;cursor:pointer;margin:0"><span id="lm-service-label" style="color:#cbd5e1;white-space:nowrap">Service ON</span></label><button type="button" class="secondary" onclick="reloadLiveMap();refreshLiveMapFeeds()">Reload</button><a id="livemap-ext-link" href="#" target="_blank" rel="noopener" onclick="this.href='http://'+location.hostname+':47320/'" style="margin-left:4px;font-size:0.88rem">Open Full Tab (:47320) ↗</a></div></div><div id="lm-pane-map"><iframe id="livemap-frame" title="MeshCore Live Map" style="width:100%;height:78vh;min-height:580px;border:1px solid rgba(255,255,255,0.14);border-radius:10px;background:#090d12"></iframe></div><div id="lm-pane-chatter" hidden><div style="display:flex;gap:8px;align-items:center;margin-bottom:10px;flex-wrap:wrap"><input id="lm-chatter-filter" placeholder="Filter area channel messages or sender..." oninput="renderLmChatter()" style="max-width:320px"><small id="lm-chatter-meta" style="color:#8b9bb4">Area channel messages from MQTT & local radio</small></div><div id="lm-chatter-list" style="display:flex;flex-direction:column;gap:8px;max-height:72vh;overflow-y:auto"></div></div><div id="lm-pane-mynodes" hidden><div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px"><div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap"><input id="lm-mynodes-search" placeholder="Filter by name or key..." oninput="renderLmMyNodes()" style="max-width:240px;min-height:30px;padding:4px 10px;font-size:12px"><select id="lm-mynodes-filter" onchange="renderLmMyNodes()" style="width:auto;min-height:30px;padding:4px 10px;font-size:12px"><option value="all">All Nodes</option><option value="watched">Watched</option><option value="favorites">Favorites</option></select><small id="lm-mynodes-hint" style="color:#8b9bb4">Showing all discovered nodes · Click Watch to monitor packet health.</small></div><span id="lm-watch-summary" style="font-size:12px;color:#38bdf8"></span></div><div id="lm-mynodes-list" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));gap:10px;max-height:72vh;overflow-y:auto"></div></div><div id="lm-pane-unfollowed" hidden><div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;flex-wrap:wrap;gap:8px"><div style="display:inline-flex;gap:4px;background:#0b1220;padding:3px;border-radius:7px;border:1px solid #1e293b"><button type="button" id="uf-mode-named" onclick="setUnfollowedMode('named')" style="padding:4px 10px;font-size:11px;border-radius:5px;background:#2563eb;color:#fff;border:0">🏷️ Named Channels <span id="uf-named-count"></span></button><button type="button" id="uf-mode-hashes" onclick="setUnfollowedMode('hashes')" style="padding:4px 10px;font-size:11px;border-radius:5px;background:transparent;color:#94a3b8;border:0">#️⃣ Hash-Only <span id="uf-hash-count"></span></button></div><input id="lm-uf-search" placeholder="Filter channel name..." oninput="renderUnfollowedChannels()" style="max-width:220px;min-height:28px;padding:4px 9px;font-size:12px"></div><div id="lm-unfollowed-grid" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(215px,1fr));gap:8px;max-height:72vh;overflow-y:auto"></div></div><div id="lm-pane-neighbors" hidden><div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;flex-wrap:wrap;gap:8px"><div style="display:inline-flex;gap:4px;background:#0b1220;padding:3px;border-radius:7px;border:1px solid #1e293b"><button type="button" id="nb-mode-adverts" onclick="setNbAdvMode('adverts')" style="padding:4px 10px;font-size:11px;border-radius:5px;background:#2563eb;color:#fff;border:0">📣 Incoming Adverts</button><button type="button" id="nb-mode-links" onclick="setNbAdvMode('links')" style="padding:4px 10px;font-size:11px;border-radius:5px;background:transparent;color:#94a3b8;border:0">🔗 Two-Way Neighbors</button></div><input id="lm-nb-search" placeholder="Filter node name..." oninput="renderNeighborLinks()" style="max-width:220px;min-height:28px;padding:4px 9px;font-size:12px"></div><div style="max-height:70vh;overflow-y:auto;background:#090d12;border:1px solid #1e293b;border-radius:8px;padding:8px"><table style="width:100%;border-collapse:collapse;font:12px ui-monospace,monospace"><thead id="lm-neighbors-thead"></thead><tbody id="lm-neighbors-tbody"></tbody></table></div></div></section></main>
<main id="channels-view" class="view-panel page-view" hidden>
<div class="messages-layout">
<aside class="card conversation-rail"><div class="panel-heading"><div><span class="eyebrow">SHARED FREQUENCY</span><h2>Channels</h2></div><span class="panel-index">03</span></div><div class="conversation-filters"><div class="node-search-label"><label for="channel-search">Search</label><div class="search-input-row"><input type="search" id="channel-search" autocomplete="off" data-lpignore="true" readonly onfocus="this.removeAttribute('readonly')" autocomplete="off" data-lpignore="true" readonly onfocus="this.removeAttribute('readonly')" placeholder="Filter by name or ID" oninput="renderConversationTargets('channel')"><details class="search-filter-menu"><summary aria-label="Chat filters" title="Chat filters"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16l-6.5 7.5v5l-3 1.5v-6.5L4 5Z"/></svg></summary><div class="search-filter-panel"><label for="channel-chat-filter">Chats<select id="channel-chat-filter" onchange="saveFilterPrefs();renderConversationTargets('channel')"><option value="active">Active</option><option value="archived">Archived</option><option value="all">All</option></select></label></div></details></div></div></div><div class="conversation-target-list" id="channel-target-list"><p class="map-empty">Waiting for channels...</p></div></aside>
<section class="card chat-panel"><div class="chat-header"><div class="chat-header-main"><div class="chat-header-copy"><strong id="channel-chat-title">Select a channel</strong><span id="channel-chat-detail">Choose a channel to view its conversation.</span></div><details class="chat-actions" id="channel-chat-options"><summary aria-label="Channel chat options">Options</summary><div class="chat-action-menu"><button id="channel-clear-action" type="button" disabled onclick="manageConversation('channel','clear')">Clear chat</button><button id="channel-archive-action" type="button" disabled onclick="manageConversation('channel','archive')">Archive chat</button><button id="channel-pin-action" type="button" disabled onclick="manageConversation('channel','pin')">Pin chat</button><button id="channel-delete-action" type="button" disabled onclick="deleteTarget('channel')">Delete channel</button></div></details></div></div><div id="channel-chat-history"></div><form onsubmit="sendMessage(event,'channel','channel-message','channel-chat-history')"><button type="button" class="secondary mc-emoji-btn" onclick="toggleMeshEmojiPicker(this,'channel-message')" title="MeshCore Emojis" aria-label="Insert emoji" style="width:auto;padding:0 10px;font-size:16px">😊</button><input id="channel-message" maxlength="100" placeholder="Message selected channel" required><button id="channel-send" disabled>Send</button></form></section>
</div>
</main>
<main id="analyzer-view" class="view-panel page-view" hidden>
<section class="card" style="display:flex;flex-direction:column;width:100%;height:100%;min-height:0;padding:12px;margin:0;overflow:hidden">
<div class="panel-heading" style="margin-bottom:8px;flex-shrink:0"><div><span class="eyebrow">LIVE RF & MQTT PACKET STREAM</span><h2 style="margin:0;font-size:15px">RX Log</h2></div><div style="display:flex;gap:6px;align-items:center"><input id="lm-rx-filter" placeholder="Filter RX packets..." oninput="renderLmRxLog()" style="max-width:190px;min-height:26px;padding:3px 8px;font-size:11px"><small id="lm-rx-meta" style="color:#8b9bb4;font-size:11px"></small><button type="button" class="secondary" style="width:auto;padding:3px 8px;font-size:11px" onclick="refreshLiveMapFeeds()">Refresh</button></div></div>
<div id="lm-rx-list" style="flex:1;min-height:0;overflow-y:auto;font-family:monospace;font-size:11px;background:#090d12;border:1px solid #1e293b;border-radius:8px;padding:8px;display:flex;flex-direction:column;gap:5px"></div>
</section>
</main>
<main id="energy-view" class="view-panel page-view" hidden>
<div class="settings-layout">
<section class="card"><div class="panel-heading"><div><span class="eyebrow">FNB58 POWER MONITOR</span><h2>Energy &amp; Battery</h2></div><span class="panel-index">05</span></div>
<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;margin-bottom:10px">
  <div id="fnb58-tf-pills" style="display:inline-flex;gap:4px;background:rgba(9,13,18,0.8);padding:4px;border-radius:999px;border:1px solid var(--border)">
    <button type="button" data-tf="day" onclick="setFnb58Timeframe('day')" style="width:auto;padding:5px 14px;border-radius:999px;font-size:11px;font-weight:600">Day</button>
    <button type="button" data-tf="week" onclick="setFnb58Timeframe('week')" style="width:auto;padding:5px 14px;border-radius:999px;font-size:11px;font-weight:600">Week</button>
    <button type="button" data-tf="month" onclick="setFnb58Timeframe('month')" style="width:auto;padding:5px 14px;border-radius:999px;font-size:11px;font-weight:600">Month</button>
    <button type="button" data-tf="year" onclick="setFnb58Timeframe('year')" style="width:auto;padding:5px 14px;border-radius:999px;font-size:11px;font-weight:600">Year</button>
  </div>
  <div style="display:flex;align-items:center;gap:8px">
    <button type="button" class="secondary" style="width:auto;padding:4px 10px;font-size:12px" onclick="stepFnb58Offset(-1)" title="Previous period">&lt;</button>
    <span id="fnb58-chart-range" style="font:600 12px ui-monospace,monospace;min-width:130px;text-align:center">Today</span>
    <button type="button" class="secondary" style="width:auto;padding:4px 10px;font-size:12px" onclick="stepFnb58Offset(1)" title="Next period">&gt;</button>
    <button type="button" class="secondary" style="width:auto;padding:4px 9px;font-size:12px" onclick="resetFnb58Offset()" title="Jump to latest">&gt;|</button>
    <button type="button" class="secondary" style="width:auto;padding:4px 10px;font-size:11px" onclick="calibrateFnb58Bank().then(()=>setTimeout(loadFnb58EnergyChart,500))">Set Bank %</button>
  </div>
</div>

<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:8px;margin-bottom:12px">
  <div class="settings-item" style="padding:10px"><span id="fnb58-period-lbl" class="header-label">PERIOD CONSUMPTION</span><div id="fnb58-wk-total" style="font-size:20px;font-weight:700;color:#34d399;margin-top:2px">-- Wh</div><small id="fnb58-wk-avg" style="color:var(--muted)">Avg -- Wh/day</small></div>
  <div class="settings-item" style="padding:10px"><span class="header-label">TODAY (24H)</span><div id="fnb58-today-wh" style="font-size:20px;font-weight:700;color:#38bdf8;margin-top:2px">-- Wh</div><small id="fnb58-live-power" style="color:var(--muted)">Live: -- W</small></div>
  <div class="settings-item" style="padding:10px"><span class="header-label">STATE OF CHARGE</span><div id="fnb58-soc-now" style="font-size:20px;font-weight:700;color:#fbbf24;margin-top:2px">--%</div><small id="fnb58-ble-status" style="color:var(--muted)">BLE: --</small></div>
  <div class="settings-item" style="padding:10px"><span class="header-label">CUMULATIVE TOTAL</span><div id="fnb58-all-total" style="font-size:20px;font-weight:700;margin-top:2px">-- Wh</div><small style="color:var(--muted)">BLE measured only</small></div>
</div>

<div class="settings-item" style="padding:12px;margin-bottom:12px">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
    <strong id="fnb58-main-chart-title" style="font-size:12px">Power &amp; Consumption</strong>
    <span id="fnb58-main-chart-legend" style="font:11px ui-monospace,monospace;color:#34d399">● Consumption (W / Wh)</span>
  </div>
  <canvas id="fnb58-power-canvas" style="width:100%;height:185px;display:block;border-radius:6px;background:rgba(9,13,18,0.72)"></canvas>
</div>

<div class="settings-item" style="padding:12px;margin-bottom:12px">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
    <strong style="font-size:12px">State of Charge (%)</strong>
    <span style="font:11px ui-monospace,monospace;color:#38bdf8">● Power Bank Charge Curve</span>
  </div>
  <canvas id="fnb58-soc-canvas" style="width:100%;height:130px;display:block;border-radius:6px;background:rgba(9,13,18,0.72)"></canvas>
</div>

<div class="settings-item" style="padding:12px">
  <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:10px">
    <div>
      <strong style="font-size:14px">Comparative Consumption</strong>
      <div id="fnb58-comp-legend" style="font:11px ui-monospace,monospace;color:var(--muted);margin-top:2px">Year-over-year &amp; multi-period comparison</div>
    </div>
    <div id="fnb58-comp-pills" style="display:inline-flex;gap:2px;background:rgba(9,13,18,0.85);padding:3px;border-radius:8px;border:1px solid var(--border)">
      <button type="button" data-comp="month" onclick="setFnb58CompMode('month')" style="width:auto;padding:4px 14px;border-radius:6px;font-size:11px;font-weight:600">Month</button>
      <button type="button" data-comp="quarter" onclick="setFnb58CompMode('quarter')" style="width:auto;padding:4px 14px;border-radius:6px;font-size:11px;font-weight:600">Quarter</button>
      <button type="button" data-comp="year" onclick="setFnb58CompMode('year')" style="width:auto;padding:4px 14px;border-radius:6px;font-size:11px;font-weight:600">Year</button>
    </div>
  </div>
  <canvas id="fnb58-comp-canvas" style="width:100%;height:175px;display:block;border-radius:6px;background:rgba(9,13,18,0.72)"></canvas>
</div>
</section>
</div>
</main>
<main id="settings-view" class="view-panel page-view" hidden>
<div class="settings-layout">
<section class="card"><div class="panel-heading"><div><span class="eyebrow">APPLICATION</span><h2>Settings</h2></div><span class="panel-index">04</span></div>
<div class="settings-tabs" role="tablist" aria-label="Settings sections"><button type="button" class="settings-tab" role="tab" data-settings-tab="weather" aria-pressed="true" onclick="showSettingsTab('weather')">Weather</button><button type="button" class="settings-tab" role="tab" data-settings-tab="ollama" aria-pressed="false" onclick="showSettingsTab('ollama')">Ollama</button><button type="button" class="settings-tab" role="tab" data-settings-tab="bot" aria-pressed="false" onclick="showSettingsTab('bot')">Bot</button><button type="button" class="settings-tab" role="tab" data-settings-tab="config" aria-pressed="false" onclick="showSettingsTab('config')">Update</button><button type="button" class="settings-tab" role="tab" data-settings-tab="banner" aria-pressed="false" onclick="showSettingsTab('banner')">Banner</button><button type="button" class="settings-tab" role="tab" data-settings-tab="led" aria-pressed="false" onclick="showSettingsTab('led');loadLedBannerSettings()">LED Banner</button><button type="button" class="settings-tab" role="tab" data-settings-tab="logs" aria-pressed="false" onclick="showSettingsTab('logs')">Logs</button><button type="button" class="settings-tab" role="tab" data-settings-tab="security" aria-pressed="false" onclick="showSettingsTab('security')">Security</button><button type="button" class="settings-tab" role="tab" data-settings-tab="preferences" aria-pressed="false" onclick="showSettingsTab('preferences')">Themes</button></div>
<section id="settings-led-panel" class="settings-tab-panel" hidden>
<div class="settings-grid">
<div class="settings-item">
<span class="header-label">COOLLEDUX 96×16 BLE DISPLAY</span>
<h3 style="margin:4px 0 8px">LED Banner Output Mode</h3>
<label for="led-banner-mode">Display Mode
<select id="led-banner-mode">
<option value="off">Off (Disabled)</option>
<option value="adverts">Incoming Adverts Only</option>
<option value="notifications" selected>Notifications Only (DMs & Channels)</option>
<option value="both">Both (Incoming Adverts + Notifications)</option>
</select>
</label>
<div style="display:flex;gap:14px;margin-top:8px;flex-wrap:wrap">
<label><input type="checkbox" id="led-notify-dms" checked> Direct Messages (DMs)</label>
<label><input type="checkbox" id="led-notify-channels" checked> Channel Messages</label>
</div>
<div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px">
<label for="led-banner-color">Text Color
<select id="led-banner-color">
<option value="cyan">Cyan</option>
<option value="blue">Blue</option>
<option value="green">Green</option>
<option value="yellow">Yellow</option>
<option value="magenta">Magenta</option>
<option value="red">Red</option>
<option value="white">White</option>
</select>
</label>
<label for="led-banner-speed">Scroll Speed
<select id="led-banner-speed">
<option value="0.25">0.25x (Ultra Slow)</option>
<option value="0.4">0.4x (Slow)</option>
<option value="0.6" selected>0.6x (Smooth Read)</option>
<option value="0.9">0.9x (Normal)</option>
<option value="1.3">1.3x (Fast)</option>
</select>
</label>
</div>
<div style="display:flex;align-items:center;gap:12px;margin-top:12px">
<button type="button" style="width:auto;padding:0 16px" onclick="saveLedBannerSettings({manual_save:true})">Save Settings</button>
<p id="led-banner-status" class="status-message" role="status" aria-live="polite" style="margin:0"></p>
</div>
</div>
<div class="settings-item">
<span class="header-label">CUSTOM MESSAGE & TEST</span>
<h3 style="margin:4px 0 8px">Send Text to LED Sign</h3>
<div style="display:flex;gap:8px;margin-top:6px">
<input id="led-banner-custom" placeholder="Type text to scroll on LED sign..." maxlength="100" style="flex:1">
<button type="button" style="width:auto;padding:0 14px" onclick="sendCustomLedBanner()">Send</button>
</div>
<div style="margin-top:8px">
<label style="display:inline-flex;align-items:center;gap:6px"><input type="checkbox" id="led-custom-loop"> Loop message continuously</label>
</div>
<p class="settings-description" style="margin-top:8px">Custom messages automatically include a pixel-art MadHat icon and sweep smoothly across all 96 LEDs.</p>
</div>
</div>
</section>
<section id="settings-preferences-panel" class="settings-tab-panel" hidden>
<div class="settings-grid">
<div class="settings-item"><div class="theme-control-row"><label for="theme-mode-select">Theme</label><select id="theme-mode-select" onchange="selectThemeMode(this.value)"><option value="tron">TRON</option><option value="tron2">TRON 2</option><option value="classic">Classic</option></select></div><div id="classic-theme-control" class="theme-control-row"><label for="theme-select">Colors</label><select id="theme-select" onchange="selectClassicTheme(this.value)"><option value="midnight">Midnight</option><option value="light">Light</option><option value="ocean">Ocean</option><option value="amber">Amber</option><option value="linux">Linux Console</option><option value="macos">macOS</option><option value="cyberpunk">Hacker Cyberpunk</option></select></div><p class="settings-description">Select TRON mode or choose Classic with a color palette.</p></div>
</div>
<p id="preferences-status" class="preferences-status" aria-live="polite"></p>
</section>
<section id="settings-security-panel" class="settings-tab-panel" hidden>
<form class="settings-grid" onsubmit="changeDashboardPassword(event)">
<div class="settings-item settings-item-full"><label for="dashboard-current-password">Current password</label><input id="dashboard-current-password" type="password" autocomplete="current-password" required></div>
<div class="settings-item"><label for="dashboard-new-password">New password</label><input id="dashboard-new-password" type="password" autocomplete="new-password" minlength="4" maxlength="128" required><p class="settings-description">Use 4-128 characters.</p></div>
<div class="settings-item"><label for="dashboard-confirm-password">Confirm new password</label><input id="dashboard-confirm-password" type="password" autocomplete="new-password" minlength="4" maxlength="128" required></div>
<div class="settings-actions"><button type="submit">Change password</button><p id="dashboard-password-status" class="preferences-status" aria-live="polite"></p></div>
</form>
</section>
<section id="settings-ollama-panel" class="settings-tab-panel" hidden>
<div class="settings-grid">
<div class="settings-item"><label for="ollama-power-toggle">Ollama server</label><button type="button" id="ollama-power-toggle" onclick="toggleOllama()">Turn off</button><p class="settings-description" id="ollama-power-status">Checking status...</p></div>
<div class="settings-item settings-item-full">
<div class="model-manager-header"><label>Installed models</label><button type="button" class="secondary refresh-btn" onclick="loadOllamaModels()">Refresh</button></div>
<p class="settings-description">Manage installed models on disk. Deleting unused models frees up space on Live Kali or small drives.</p>
<div id="installed-models-list" class="installed-models-list"><p class="map-empty">Loading models...</p></div>
<p id="ollama-model-status" class="preferences-status" aria-live="polite"></p>
</div>
</div>
<form class="settings-grid" style="margin-top:16px" onsubmit="saveOllamaSettings(event)">
<div class="settings-item"><label><input type="checkbox" id="ollama-schedule-enabled"> Schedule on/off automatically</label><p class="settings-description">Turns Ollama on at the start time and off at the end time every day, to lower power use.</p></div>
<div class="settings-item"><label for="ollama-schedule-start">Turn on at</label><input type="time" id="ollama-schedule-start" value="07:00"></div>
<div class="settings-item"><label for="ollama-schedule-end">Turn off at</label><input type="time" id="ollama-schedule-end" value="17:00"></div>
<div class="settings-actions"><button type="submit">Save schedule</button><p id="ollama-settings-status" class="preferences-status" aria-live="polite"></p></div>
</form>
</section>
<section id="settings-bot-panel" class="settings-tab-panel" hidden>
<form class="settings-grid" onsubmit="saveBotSettings(event)">
<div class="settings-item"><label for="bot-name">Bot name</label><input id="bot-name" name="name" maxlength="40" required><p class="settings-description">Shown as the reply prefix in channel messages.</p></div>
<div class="settings-item"><label for="bot-personality">Personality</label><select id="bot-personality" name="personality"><option value="default">Helpful Relay Operator (Default)</option><option value="tars">Dry-Wit Tactical AI</option><option value="costanza">Neurotic Overthinker</option><option value="stewie">Posh Evil Mastermind</option></select><p class="settings-description">Character voice for AI chat and ping/test/path replies. You can also say "change personality" in chat or DM /settings personality default|dry-wit|overthinker|mastermind.</p></div>
<div class="settings-item"><label><input type="checkbox" id="bot-greet-new-users" onchange="saveGreetingSetting(this.checked)"> Greet new users</label><p class="settings-description">Send /greet on in the channel where you want greetings sent. Off by default.</p></div>
<div class="settings-item"><label for="bot-response-length">Response length</label><select id="bot-response-length" name="response_length"><option value="short">Short (up to 3 packets)</option><option value="medium">Medium (up to 6 packets)</option><option value="long">Long (up to 12 packets)</option></select><p class="settings-description">Caps how many mesh-radio packets a direct message or channel reply can use, so long answers don't flood the network.</p></div>
<div class="settings-item" style="grid-column:1 / -1"><label for="bot-reply-target-search">Bot Auto-Reply Targets (Channels, Room Servers &amp; Nodes)</label><p class="settings-description">Choose which channels, room servers, or nodes the bot responds to. Leave empty to allow all.</p><div id="bot-reply-selected-targets" style="display:flex;flex-wrap:wrap;gap:6px;margin:6px 0"></div><div style="position:relative"><input id="bot-reply-target-search" autocomplete="off" placeholder="Search channels, room servers, or nodes to allow..." oninput="renderBotReplyTargetSuggestions()" onfocus="renderBotReplyTargetSuggestions()"><div id="bot-reply-target-suggestions" hidden style="margin-top:4px;max-height:190px;overflow-y:auto;border:1px solid var(--border);border-radius:6px;background:var(--panel-bg);padding:4px;display:flex;flex-direction:column;gap:4px"></div></div></div>
<div class="settings-actions"><button type="submit">Save bot settings</button><p id="bot-settings-status" class="preferences-status" aria-live="polite"></p></div>
</form>
<hr style="margin:18px 0;opacity:0.2"><form class="weather-settings-layout" onsubmit="saveBotBroadcastSettings(event)"><h3 style="margin:0 0 8px">Bot Scheduled Broadcast</h3><label class="settings-item-full"><input type="checkbox" id="bot-bcast-enabled"> Enable scheduled bot broadcast</label><label for="bot-bcast-hms">Broadcast Every (HH:MM:SS)<input id="bot-bcast-hms" value="01:00:00" placeholder="01:00:00" pattern="\d{1,2}:\d{2}:\d{2}"></label><label class="settings-item-full" for="bot-bcast-msg">Broadcast Message or AI Prompt<input id="bot-bcast-msg" maxlength="500" placeholder="e.g. MeshCore AI Bot online! (or prefix with ai: for a fresh AI message each run)"></label><div class="settings-item-full"><label for="bot-target-search" style="font-weight:600">Broadcast Targets (Channels, Room Servers &amp; Nodes)</label><p class="settings-description" style="margin:2px 0 8px">Search channels, room servers, or nodes to build your bot broadcast target list.</p><div id="bot-selected-targets" style="display:flex;flex-direction:column;gap:6px;margin-bottom:8px"></div><div style="position:relative"><input id="bot-target-search" autocomplete="off" placeholder="Search channels, room servers, or nodes to add..." oninput="renderBotTargetSuggestions()" onfocus="renderBotTargetSuggestions()"><div id="bot-target-suggestions" hidden style="margin-top:4px;max-height:210px;overflow-y:auto;border:1px solid var(--border);border-radius:6px;background:var(--panel-bg);padding:4px;display:flex;flex-direction:column;gap:4px"></div></div></div><div class="settings-actions"><button type="submit">Save bot broadcast</button><button type="button" class="secondary" id="bot-bcast-test-btn" onclick="runBotBroadcastNow()">Broadcast Now</button><p id="bot-bcast-status" class="preferences-status" aria-live="polite"></p></div></form><hr style="margin:18px 0;opacity:0.2"><div class="bot-terminal" id="bot-terminal"><div class="bot-terminal-bar"><span>BOT TERMINAL</span><span class="bot-terminal-note">Local test chat &middot; not sent to the MeshCore device</span><button type="button" onclick="clearBotTerminal()">Clear</button></div><div class="bot-terminal-output" id="bot-terminal-output" role="log" aria-live="polite"></div><form class="bot-terminal-input" onsubmit="sendBotTerminal(event)"><span>&gt;</span><input id="bot-terminal-text" autocomplete="off" maxlength="2000" placeholder="Ask the model something..."><button type="submit" id="bot-terminal-send">Send</button></form></div>
</section>
<section id="settings-tightvnc-panel" class="settings-tab-panel" hidden>
<div class="settings-grid">
<div class="settings-item settings-item-full"><label>TightVNC / noVNC remote desktop</label><p class="settings-description">Manage the TightVNC server on localhost:5901 and the secure browser proxy on port 6080. Connect at <span class="live-host-url" data-port="6080" data-path="/vnc.html"></span> and accept the self-signed certificate warning.</p><div class="device-action-grid"><button type="button" data-tightvnc-action="on" onclick="setTightvnc('on')">Turn on</button><button type="button" class="secondary" data-tightvnc-action="off" onclick="setTightvnc('off')">Turn off</button><button type="button" class="secondary" data-tightvnc-action="restart" onclick="setTightvnc('restart')">Restart</button></div><p id="tightvnc-status" class="preferences-status" aria-live="polite">Checking status...</p></div>
</div>
</section>
<section id="settings-config-panel" class="settings-tab-panel" hidden>
<label for="config-json-editor">config.json contents</label><textarea id="config-json-editor" class="config-json-editor" rows="18" spellcheck="false" aria-label="Edit config.json"></textarea>
<label class="settings-item-full"><input type="checkbox" id="auto-update-enabled" checked onchange="saveAutoUpdateSetting()"> Automatically check the repository for updates every 24 hours and prompt to install</label>
<label class="settings-item-full"><input type="checkbox" id="autostart-enabled" onchange="saveAutostart()"> Start the dashboard automatically when the system boots <span id="autostart-status" aria-live="polite"></span></label>
<div class="config-actions"><button type="button" onclick="saveConfigFile()">Save config.json</button><button id="restart-dashboard-button" type="button" onclick="restartDashboard()">Restart Dashboard</button><button id="update-app-button" class="secondary" type="button" onclick="updateApp()">Update from repository</button><p id="config-status" class="config-status" aria-live="polite"></p></div>
</section>
<section id="settings-weather-panel" class="settings-tab-panel">
<form class="weather-settings-layout" onsubmit="saveWeatherLocation(event)">
<label for="weather-city">City<input id="weather-city" name="city" maxlength="80" value="" required></label>
<label for="weather-state">State (optional)<input id="weather-state" name="state" maxlength="80" value="" placeholder="Optional"></label>
<div class="settings-actions"><button type="submit">Save location</button><p id="weather-settings-status" class="preferences-status" aria-live="polite"></p></div>
</form>
<hr style="margin:18px 0;opacity:0.2"><form class="weather-settings-layout" onsubmit="saveNoaaSettings(event)"><h3 style="margin:0 0 8px">NOAA USB SDR Weather Radio (Scheduled Broadcast)</h3><label class="settings-item-full"><input type="checkbox" id="noaa-enabled"> Enable scheduled NOAA weather broadcast</label><label class="settings-item-full"><input type="checkbox" id="noaa-same-enabled"> Enable 24/7 SAME emergency alerts (rtl_fm + dsame3)</label><label for="noaa-freq">NOAA Frequency<select id="noaa-freq"><option value="162.400M">162.400 MHz (WX2)</option><option value="162.425M">162.425 MHz (WX4)</option><option value="162.450M">162.450 MHz (WX5)</option><option value="162.475M" selected>162.475 MHz (WX3 - Hartford/Burlington)</option><option value="162.500M">162.500 MHz (WX6)</option><option value="162.525M">162.525 MHz (WX7)</option><option value="162.550M">162.550 MHz (WX1)</option></select></label><label for="noaa-gain">SDR Gain (0-50)<input id="noaa-gain" type="number" min="0" max="50" value="40"></label><label for="noaa-same">SAME County FIPS Codes<input id="noaa-same" value="" placeholder="e.g. 009003"></label><label for="noaa-every-hms">Broadcast Every (HH:MM:SS)<input id="noaa-every-hms" value="24:00:00" placeholder="24:00:00" pattern="\d{1,2}:\d{2}:\d{2}"></label><label for="noaa-samp-rate">OpenWebRX+ Sample Rate<select id="noaa-samp-rate"><option value="1024000" selected>1.024 MS/s (Smoothest Audio)</option><option value="2048000">2.048 MS/s (Wider Waterfall)</option><option value="2400000">2.400 MS/s (Max Span)</option></select></label><label for="noaa-direct-sampling">Direct Sampling Mode<select id="noaa-direct-sampling"><option value="0" selected>Disabled (VHF/UHF — NOAA 162 MHz)</option><option value="1">I-branch (HF &lt; 24 MHz)</option><option value="2">Q-branch (HF &lt; 24 MHz)</option></select></label><label for="noaa-squelch">Live Stream Squelch (0 = open)<input id="noaa-squelch" type="number" min="0" max="200" value="0"></label><div class="settings-item-full"><label for="noaa-target-search" style="font-weight:600">Broadcast Targets (Channels, Room Servers &amp; Nodes)</label><p class="settings-description" style="margin:2px 0 8px">Search channels, room servers, or nodes to build your broadcast target list.</p><div id="noaa-selected-targets" style="display:flex;flex-direction:column;gap:6px;margin-bottom:8px"></div><div style="position:relative"><input id="noaa-target-search" autocomplete="off" placeholder="Search channels, room servers, or nodes to add..." oninput="renderNoaaTargetSuggestions()" onfocus="renderNoaaTargetSuggestions()"><div id="noaa-target-suggestions" hidden style="margin-top:4px;max-height:210px;overflow-y:auto;border:1px solid var(--border);border-radius:6px;background:var(--panel-bg);padding:4px;display:flex;flex-direction:column;gap:4px"></div></div></div><div class="settings-actions"><button type="submit">Save NOAA settings</button><button type="button" class="secondary" id="noaa-test-btn" onclick="runNoaaCaptureNow()">Run 90s Capture Now</button><p id="noaa-settings-status" class="preferences-status" aria-live="polite"></p></div></form><hr style="margin:18px 0;opacity:0.2"><div class="weather-settings-layout"><h3 style="margin:0 0 6px">Listen Live to NOAA Weather Radio (7 Channels)</h3><p class="settings-description" style="margin:0 0 10px">Click any NOAA frequency to stream live audio from your USB SDR (pauses SAME monitor while listening and resumes when stopped).</p><div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px"><button type="button" class="secondary" onclick="tuneNoaaLive('162.400M','162.400 MHz (WX2)')">162.400 MHz</button><button type="button" class="secondary" onclick="tuneNoaaLive('162.425M','162.425 MHz (WX4)')">162.425 MHz</button><button type="button" class="secondary" onclick="tuneNoaaLive('162.450M','162.450 MHz (WX5)')">162.450 MHz</button><button type="button" class="secondary" onclick="tuneNoaaLive('162.475M','162.475 MHz (WX3 Hartford)')">162.475 MHz</button><button type="button" class="secondary" onclick="tuneNoaaLive('162.500M','162.500 MHz (WX6)')">162.500 MHz</button><button type="button" class="secondary" onclick="tuneNoaaLive('162.525M','162.525 MHz (WX7)')">162.525 MHz</button><button type="button" class="secondary" onclick="tuneNoaaLive('162.550M','162.550 MHz (WX1)')">162.550 MHz</button><button type="button" onclick="stopSdrLive()">Stop Audio</button></div><audio id="noaa-live-audio" controls style="width:100%;max-width:460px;margin-bottom:6px"></audio><p id="noaa-live-status" class="preferences-status" aria-live="polite">Idle</p></div>
</section>
<section id="settings-logs-panel" class="settings-tab-panel" hidden>
<pre id="app-log-output" class="device-debug-output" style="max-height:60vh;margin:0 0 12px">Loading...</pre>
<div class="config-actions"><button type="button" onclick="loadAppLogs()">Refresh</button><button type="button" class="secondary" onclick="clearAppLogs()">Clear logs</button><p id="app-log-status" class="config-status" aria-live="polite"></p></div>
</section>
<section id="settings-banner-panel" class="settings-tab-panel" hidden>
<div class="settings-grid">
<label><input type="checkbox" id="banner-toggle-link" checked onchange="saveBannerVisibility()"> Link status</label>
<label><input type="checkbox" id="banner-toggle-battery" checked onchange="saveBannerVisibility()"> Battery</label>
<label><input type="checkbox" id="banner-toggle-weather" checked onchange="saveBannerVisibility()"> Weather</label>
<label><input type="checkbox" id="banner-toggle-time" checked onchange="saveBannerVisibility()"> Local time</label>
<div class="settings-item"><label><input type="checkbox" id="notification-toggle" checked onchange="saveNotificationSetting()"> Message notification sound and pop-up</label><p class="settings-description">Play a sound and show a brief pop-up when a new message arrives. Browsers may require a click on the page before audio can play.</p></div>
<div class="settings-item"><label><input type="checkbox" id="advert-notify-toggle" checked onchange="saveAdvertNotifySetting()"> Incoming advert notifications</label><p class="settings-description">Show a pop-up notification when a new radio advert arrives.</p></div>
<div class="settings-item"><label><input type="checkbox" id="music-toggle" onchange="saveMusicSetting()"> Music stream (Hirschmilch Psytrance)</label><p class="settings-description">Stream from psystreamz.com in this browser. Press play to start; browsers block autoplay.</p><div id="music-controls" class="theme-control-row" hidden><button type="button" class="music-play-button" onclick="toggleMusic()">Play</button><label for="music-volume">Volume</label><input type="range" id="music-volume" class="music-volume-slider" min="0" max="100" value="50" oninput="setMusicVolume(this.value)"></div></div>
</div>
<p class="settings-description">Choose which indicators appear in the top right of the banner.</p>
<p id="banner-settings-status" class="preferences-status" aria-live="polite"></p>
</section>
</section>
</div>
</main>
<main id="device-settings-view" class="view-panel page-view" hidden>
<div class="device-settings-layout reference-device-settings">
<section class="card connection-card">
<div class="panel-heading"><div><span class="eyebrow">RADIO LINK</span><h2>Connection</h2></div><span class="panel-index">01</span></div>
<label for="connection_type">Connection type</label><select id="connection_type" onchange="fields()"><option value="bluetooth">Bluetooth</option><option value="serial">Serial</option></select>
<div id="ble-field"><label for="ble_mac">Bluetooth device</label><div class="scan-control"><select id="ble_mac"><option value="">Scan for Bluetooth devices</option></select><button id="ble-scan" type="button" onclick="scanBluetooth()">Scan</button></div><p id="ble-scan-status" class="scan-status" aria-live="polite"></p></div>
<div id="serial-field" style="display:none"><label for="serial_port">Serial port</label><div class="scan-control"><select id="serial_port"><option value="">Scan for serial ports</option></select><button id="serial-scan" type="button" onclick="scanSerial()">Scan</button></div><p id="serial-scan-status" class="scan-status" aria-live="polite"></p></div>

<div class="connection-actions"><button id="connect-btn" onclick="connect()">Connect</button><button onclick="disconnect()">Disconnect</button><button type="button" onclick="clearDevice()" class="secondary" title="Clear stored device and stop auto-connect">Clear Device</button></div>
<div id="ble-pin-modal" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,0.5);z-index:1000;justify-content:center;align-items:center"><div style="background:white;padding:24px;border-radius:8px;box-shadow:0 4px 6px rgba(0,0,0,0.1);max-width:400px;width:90%"><h3 style="margin-top:0">Enter Bluetooth PIN</h3><p style="color:#666;margin-bottom:16px">Your device requires a PIN to complete pairing.</p><input id="ble-pin-input" type="text" inputmode="numeric" placeholder="Enter PIN" style="width:100%;padding:8px;border:1px solid #ccc;border-radius:4px;font-size:16px;box-sizing:border-box;margin-bottom:16px"><div style="display:flex;gap:8px;justify-content:flex-end"><button type="button" onclick="closeBLEPinModal()" class="secondary">Cancel</button><button type="button" onclick="submitBLEPin()">Connect</button></div></div></div>
<div id="known-devices-section" class="settings-item known-devices" hidden><h3>Known Devices (will auto-connect)</h3><div id="known-devices-list" class="known-devices-list"></div></div>
</section>
<section class="card device-settings-card"><div class="panel-heading"><div><span class="eyebrow">IDENTITY</span><h2 id="device-identity-name">Connected device</h2></div><span id="device-identity-status" class="header-status disconnected">DISCONNECTED</span></div><button id="identity-toggle" class="device-setting-row" type="button" onclick="toggleDeviceIdentity()" aria-expanded="false"><span><strong>Device information</strong><small>Identifier, battery, firmware, key, contacts and channels</small></span><span id="identity-expand-icon">+</span></button><dl id="device-identity-details" class="device-info-grid" hidden></dl></section>
<form id="device-settings-form" onsubmit="saveDeviceSettings(event)">
<section class="card device-settings-card"><div class="panel-heading"><div><span class="eyebrow">NODE</span><h2>Node settings</h2></div></div><div class="device-settings-grid"><label><span>Node name</span><input id="device-name" name="name" maxlength="32" required></label><label><span>Radio preset</span><select id="radio-preset" onchange="applyRadioPreset()"><option value="custom">Custom settings</option></select></label><label><span>Frequency (MHz)</span><input id="custom-radio-frequency" name="radio_freq" type="number" min="150" max="2500" step="0.001" required></label><label><span>Bandwidth</span><select id="custom-radio-bandwidth" name="radio_bw"><option value="7.8">7.8 kHz</option><option value="10.4">10.4 kHz</option><option value="15.6">15.6 kHz</option><option value="20.8">20.8 kHz</option><option value="31.25">31.25 kHz</option><option value="41.7">41.7 kHz</option><option value="62.5">62.5 kHz</option><option value="125">125 kHz</option><option value="250">250 kHz</option><option value="500">500 kHz</option></select></label><label><span>Spreading factor</span><select id="custom-radio-spreading-factor" name="radio_sf"><option>5</option><option>6</option><option>7</option><option>8</option><option>9</option><option>10</option><option>11</option><option>12</option></select></label><label><span>Coding rate</span><select id="custom-radio-coding-rate" name="radio_cr"><option value="5">4/5</option><option value="6">4/6</option><option value="7">4/7</option><option value="8">4/8</option></select></label><label><span>TX power (dBm)</span><input id="custom-tx-power" name="tx_power" type="number" min="-9" max="30" step="1" required></label><label class="device-toggle-row" id="client-repeat-row"><span><strong>Client repeat</strong><small>Allow this client to repeat packets</small></span><input id="client-repeat" name="repeat" type="checkbox"></label><label><span>Path hash mode</span><select id="path-hash-mode" name="path_hash_mode"><option value="0">1 byte per hop</option><option value="1">2 bytes per hop</option><option value="2">3 bytes per hop</option></select></label><label><span>RX delay</span><input id="rx-delay" name="rx_delay" type="number" min="0" max="4294967295" step="1"></label><label><span>Airtime factor</span><input id="airtime-factor" name="airtime_factor" type="number" min="0" max="4294967295" step="1"></label></div><p id="tx-power-limit" class="settings-description">Power range depends on connected hardware.</p></section>
<section class="card device-settings-card"><div class="panel-heading"><div><span class="eyebrow">REGIONS</span><h2>Region management</h2></div></div><div class="device-settings-grid"><label><span>Default region</span><select id="default-region" onchange="saveDefaultRegion()"><option value="">None</option></select></label><label><span>Add region</span><input id="new-region-name" maxlength="30" pattern="[a-z0-9-]{1,30}" placeholder="region-name"></label></div><div class="device-action-grid"><button type="button" class="secondary" onclick="addLocalRegion()">Add region</button><button type="button" class="secondary" disabled title="This companion library does not expose anonymous repeater region queries">Fetch from repeaters</button></div><div id="local-region-list" class="local-region-list"></div><p id="region-status" class="settings-status" aria-live="polite"></p><p class="settings-description">Regions are stored locally in this browser. Fetching region lists from repeaters requires a companion query API that is not exposed by the current Python client.</p></section>
<section class="card device-settings-card"><div class="panel-heading"><div><span class="eyebrow">LOCATION</span><h2>Location settings</h2></div><div style="display:flex;gap:8px;flex-wrap:wrap"><button type="button" class="secondary" onclick="dropLocationPinAtCenter()">Drop pin at center</button><button type="button" class="secondary" onclick="useBrowserLocationPin()">Use my location</button><button type="button" class="secondary" onclick="syncLocationPickerFromInputs(true)">Center on pin</button></div></div><div class="device-settings-grid"><label><span>Latitude</span><input id="advert-lat" name="adv_lat" type="number" min="-90" max="90" step="0.000001" oninput="syncLocationPickerFromInputs(false)"></label><label><span>Longitude</span><input id="advert-lon" name="adv_lon" type="number" min="-180" max="180" step="0.000001" oninput="syncLocationPickerFromInputs(false)"></label><label><span>GPS update interval (seconds)</span><input id="gps-interval" name="gps_interval" type="number" min="60" max="86399" step="1"></label><label class="device-toggle-row"><span><strong>GPS enabled</strong><small>Enable device GPS updates when supported</small></span><input id="gps-enabled" name="gps_enabled" type="checkbox"></label></div><div style="padding:0 16px 14px"><div id="location-picker-map" style="height:260px;width:100%;border-radius:12px;border:1px solid #2b3545;overflow:hidden;background:#0d131d"></div><p id="location-picker-hint" class="settings-description" style="margin-top:8px">Tap anywhere on the map or drag the pin to set your node coordinates, then click Save device settings.</p></div></section>
<section class="card device-settings-card"><div class="panel-heading"><div><span class="eyebrow">CONTACTS</span><h2>Contact settings</h2></div></div><div class="device-settings-grid"><label class="device-toggle-row"><span><strong>Auto-add users</strong><small>Accept new chat contacts automatically</small></span><input id="auto-add-users" type="checkbox"></label><label class="device-toggle-row"><span><strong>Auto-add repeaters</strong><small>Accept repeater contacts automatically</small></span><input id="auto-add-repeaters" type="checkbox"></label><label class="device-toggle-row"><span><strong>Auto-add room servers</strong><small>Accept room server contacts automatically</small></span><input id="auto-add-rooms" type="checkbox"></label><label class="device-toggle-row"><span><strong>Auto-add sensors</strong><small>Accept sensor contacts automatically</small></span><input id="auto-add-sensors" type="checkbox"></label><label class="device-toggle-row"><span><strong>Overwrite oldest when full</strong><small>Replace oldest non-favorite contact when contact storage is full</small></span><input id="auto-add-overwrite" type="checkbox"></label></div></section>
<section class="card device-settings-card"><div class="panel-heading"><div><span class="eyebrow">PRIVACY</span><h2>Telemetry and privacy</h2></div></div><div class="device-settings-grid"><label class="device-toggle-row"><span><strong>Advertise location</strong><small>Include device location in advertisements</small></span><input id="advert-location-policy" type="checkbox"></label><label class="device-toggle-row"><span><strong>Multi-ACK</strong><small>Send multiple acknowledgements for delivery reliability</small></span><input id="multi-acks" type="checkbox"></label><label><span>Base telemetry</span><select id="telemetry-mode-base"><option value="0">Deny all</option><option value="1">Allow by contact flags</option><option value="2">Allow all</option></select></label><label><span>Location telemetry</span><select id="telemetry-mode-loc"><option value="0">Deny all</option><option value="1">Allow by contact flags</option><option value="2">Allow all</option></select></label><label><span>Environment telemetry</span><select id="telemetry-mode-env"><option value="0">Deny all</option><option value="1">Allow by contact flags</option><option value="2">Allow all</option></select></label><label><span>Manual contact approval</span><input id="manual-add-contacts" type="checkbox"></label></div></section>
<div class="settings-actions"><button type="submit">Save device settings</button><button class="secondary" type="button" onclick="loadDeviceSettings()">Refresh from device</button><p id="device-settings-status" class="settings-status" aria-live="polite"></p></div>
</form>
<section class="card device-settings-card"><div class="panel-heading"><div><span class="eyebrow">ACTIONS</span><h2>Device actions</h2></div></div><div class="device-action-grid"><button type="button" class="secondary" onclick="runDeviceAction('sync_time')">Sync time</button><button type="button" class="secondary" onclick="runDeviceAction('refresh_contacts')">Refresh contacts</button><button type="button" class="secondary" onclick="runDeviceAction('advert_zero_hop')">Send advert (zero hop)</button><button type="button" class="secondary" onclick="runDeviceAction('advert_flood')">Send advert (flood routed)</button><button type="button" class="secondary" onclick="runDeviceAction('reboot')">Reboot device</button><button type="button" class="secondary danger-action" onclick="runDeviceAction('delete_paths')">Delete all paths</button></div><p id="device-action-status" class="settings-status" aria-live="polite"></p></section>
<section class="card device-settings-card"><div class="panel-heading"><div><span class="eyebrow">EXPORT</span><h2>GPX export</h2></div></div><div class="device-action-grid"><button type="button" class="secondary" onclick="exportDeviceGpx('repeaters')">Export repeaters</button><button type="button" class="secondary" onclick="exportDeviceGpx('contacts')">Export contacts</button><button type="button" class="secondary" onclick="exportDeviceGpx('all')">Export all</button></div><p id="gpx-export-status" class="settings-status" aria-live="polite"></p></section>
<section class="card device-settings-card"><div class="panel-heading"><div><span class="eyebrow">DIAGNOSTICS</span><h2>Debug and statistics</h2></div></div><div class="device-action-grid"><button type="button" class="secondary" onclick="showDeviceLogs()">App debug log</button><button type="button" class="secondary" disabled title="BLE transport debug logs are not exposed by the Python client">Companion debug log</button><button type="button" class="secondary" onclick="runDeviceAction('stats',{stats_type:'radio'})">Radio statistics</button><button type="button" class="secondary" onclick="runDeviceAction('stats',{stats_type:'core'})">Core statistics</button><button type="button" class="secondary" onclick="runDeviceAction('stats',{stats_type:'packets'})">Packet statistics</button><button type="button" class="secondary" onclick="runDeviceAction('telemetry')">Self telemetry</button></div><div class="mc-cli-wrap" style="margin:10px 16px 8px;border:1px solid #2b3545;border-radius:8px;overflow:hidden;background:#000000"><div style="display:flex;align-items:center;justify-content:space-between;padding:6px 10px;background:#1e293b;border-bottom:1px solid #2b3545"><span style="font-size:11px;font-weight:600;color:#f8fafc;letter-spacing:.03em">Command Line</span><button type="button" class="secondary" style="width:auto;padding:2px 8px;font-size:10px;border-color:#334155;color:#cbd5e1" onclick="document.getElementById('device-cli-out').textContent=''">Clear</button></div><pre id="device-cli-out" class="mc-cli-out" style="height:110px;max-height:110px;min-height:110px;margin:0;padding:8px 10px;overflow:auto;background:#000000;color:#e2e8f0;font:12px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace;border:0;border-radius:0"></pre><div class="mc-cli-bar" style="position:relative;display:flex;align-items:center;gap:6px;padding:6px 8px;background:#0b1120;border-top:1px solid #1e293b"><div id="device-cli-suggest" class="cli-suggest" hidden style="bottom:100%;top:auto;left:8px;right:8px;margin-bottom:4px"></div><div class="cli-ghost-wrap" style="flex:1;min-width:0"><div id="device-cli-ghost" class="cli-ghost" style="font-size:12px"></div><input id="device-cli-cmd" type="text" placeholder="Send a command..." autocomplete="off" spellcheck="false" style="width:100%;background:transparent;border:1px solid #334155;border-radius:6px;padding:6px 10px;color:#f8fafc;font-size:12px"></div><button type="button" id="device-cli-send" title="Send command" aria-label="Send command" style="width:auto;min-width:34px;height:32px;padding:0 10px;border-radius:6px;display:inline-flex;align-items:center;justify-content:center;font-size:14px" onclick="runDeviceCli()">&#10148;</button></div></div><pre id="device-debug-output" class="device-debug-output" hidden></pre></section>
<section class="card device-settings-card" id="mqtt-bridge-card"><div class="panel-heading"><div><span class="eyebrow">MQTT BRIDGE</span><h2>MeshCore MQTT Bridge</h2></div><button type="button" class="secondary" onclick="testMqttBridge()">Publish Status</button></div><p class="settings-description">Forward live radio RF packets and node status to your local Live Map broker (<code>127.0.0.1:1883</code>) or an external MeshCore MQTT broker.</p><div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;padding:0 16px 12px"><label style="display:flex;align-items:center;gap:8px;grid-column:1/-1"><input type="checkbox" id="mqtt-bridge-enabled" checked> Enable MeshCore MQTT Bridge</label><div><label for="mqtt-bridge-host">Broker host</label><input type="text" id="mqtt-bridge-host" value="127.0.0.1" placeholder="127.0.0.1"></div><div><label for="mqtt-bridge-port">Port</label><input type="number" id="mqtt-bridge-port" value="1883" placeholder="1883"></div><div><label for="mqtt-bridge-region">Region (USA / Canada IATA)</label><select id="mqtt-bridge-region" onchange="onMqttRegionChange()"><optgroup label="Connecticut &amp; New England"><option value="meshcore/BDL">CT — Hartford / Bradley (BDL)</option><option value="meshcore/HVN">CT — New Haven (HVN)</option><option value="meshcore/BOS">MA — Boston (BOS)</option><option value="meshcore/ORH">MA — Worcester (ORH)</option><option value="meshcore/PVD">RI — Providence (PVD)</option><option value="meshcore/MHT">NH — Manchester (MHT)</option><option value="meshcore/PWM">ME — Portland (PWM)</option><option value="meshcore/BTV">VT — Burlington (BTV)</option></optgroup><optgroup label="United States (All States)"><option value="meshcore/BHM">AL — Birmingham (BHM)</option><option value="meshcore/ANC">AK — Anchorage (ANC)</option><option value="meshcore/PHX">AZ — Phoenix (PHX)</option><option value="meshcore/LIT">AR — Little Rock (LIT)</option><option value="meshcore/LAX">CA — Los Angeles (LAX)</option><option value="meshcore/SFO">CA — San Francisco Bay (SFO)</option><option value="meshcore/SAN">CA — San Diego (SAN)</option><option value="meshcore/DEN">CO — Denver (DEN)</option><option value="meshcore/ILG">DE — Wilmington (ILG)</option><option value="meshcore/MCO">FL — Orlando (MCO)</option><option value="meshcore/MIA">FL — Miami (MIA)</option><option value="meshcore/TPA">FL — Tampa (TPA)</option><option value="meshcore/ATL">GA — Atlanta (ATL)</option><option value="meshcore/HNL">HI — Honolulu (HNL)</option><option value="meshcore/BOI">ID — Boise (BOI)</option><option value="meshcore/ORD">IL — Chicago (ORD)</option><option value="meshcore/IND">IN — Indianapolis (IND)</option><option value="meshcore/DSM">IA — Des Moines (DSM)</option><option value="meshcore/ICT">KS — Wichita (ICT)</option><option value="meshcore/SDF">KY — Louisville (SDF)</option><option value="meshcore/MSY">LA — New Orleans (MSY)</option><option value="meshcore/BWI">MD — Baltimore (BWI)</option><option value="meshcore/DTW">MI — Detroit (DTW)</option><option value="meshcore/MSP">MN — Minneapolis / St. Paul (MSP)</option><option value="meshcore/JAN">MS — Jackson (JAN)</option><option value="meshcore/STL">MO — St. Louis (STL)</option><option value="meshcore/MCI">MO — Kansas City (MCI)</option><option value="meshcore/BIL">MT — Billings (BIL)</option><option value="meshcore/OMA">NE — Omaha (OMA)</option><option value="meshcore/LAS">NV — Las Vegas (LAS)</option><option value="meshcore/RNO">NV — Reno (RNO)</option><option value="meshcore/EWR">NJ — Newark / North NJ (EWR)</option><option value="meshcore/ABQ">NM — Albuquerque (ABQ)</option><option value="meshcore/JFK">NY — New York City (JFK)</option><option value="meshcore/ALB">NY — Albany / Hudson Valley (ALB)</option><option value="meshcore/BUF">NY — Buffalo / Western NY (BUF)</option><option value="meshcore/CLT">NC — Charlotte (CLT)</option><option value="meshcore/RDU">NC — Raleigh-Durham (RDU)</option><option value="meshcore/FAR">ND — Fargo (FAR)</option><option value="meshcore/CMH">OH — Columbus (CMH)</option><option value="meshcore/CLE">OH — Cleveland (CLE)</option><option value="meshcore/OKC">OK — Oklahoma City (OKC)</option><option value="meshcore/PDX">OR — Portland (PDX)</option><option value="meshcore/PHL">PA — Philadelphia (PHL)</option><option value="meshcore/PIT">PA — Pittsburgh (PIT)</option><option value="meshcore/CHS">SC — Charleston (CHS)</option><option value="meshcore/FSD">SD — Sioux Falls (FSD)</option><option value="meshcore/BNA">TN — Nashville (BNA)</option><option value="meshcore/DFW">TX — Dallas / Fort Worth (DFW)</option><option value="meshcore/IAH">TX — Houston (IAH)</option><option value="meshcore/AUS">TX — Austin (AUS)</option><option value="meshcore/SLC">UT — Salt Lake City (SLC)</option><option value="meshcore/IAD">VA — Northern VA / DC (IAD)</option><option value="meshcore/RIC">VA — Richmond (RIC)</option><option value="meshcore/SEA">WA — Seattle (SEA)</option><option value="meshcore/CRW">WV — Charleston (CRW)</option><option value="meshcore/MKE">WI — Milwaukee (MKE)</option><option value="meshcore/CYS">WY — Cheyenne (CYS)</option></optgroup><optgroup label="Canada (All Provinces &amp; Territories)"><option value="meshcore/YYC">AB — Calgary (YYC)</option><option value="meshcore/YEG">AB — Edmonton (YEG)</option><option value="meshcore/YVR">BC — Vancouver (YVR)</option><option value="meshcore/YYJ">BC — Victoria (YYJ)</option><option value="meshcore/YWG">MB — Winnipeg (YWG)</option><option value="meshcore/YQM">NB — Moncton (YQM)</option><option value="meshcore/YYT">NL — St. John's (YYT)</option><option value="meshcore/YHZ">NS — Halifax (YHZ)</option><option value="meshcore/YZF">NT — Yellowknife (YZF)</option><option value="meshcore/YFB">NU — Iqaluit (YFB)</option><option value="meshcore/YYZ">ON — Toronto (YYZ)</option><option value="meshcore/YOW">ON — Ottawa (YOW)</option><option value="meshcore/YYG">PE — Charlottetown (YYG)</option><option value="meshcore/YUL">QC — Montreal (YUL)</option><option value="meshcore/YQB">QC — Quebec City (YQB)</option><option value="meshcore/YQR">SK — Regina (YQR)</option><option value="meshcore/YXE">SK — Saskatoon (YXE)</option><option value="meshcore/YXY">YT — Whitehorse (YXY)</option></optgroup><option value="custom">Custom IATA / Topic Prefix...</option></select></div><div><label for="mqtt-bridge-topic">Topic prefix</label><input type="text" id="mqtt-bridge-topic" value="meshcore/BDL" placeholder="meshcore/BDL" oninput="syncMqttRegionSelect()"></div><div><label for="mqtt-bridge-user">Username (optional)</label><input type="text" id="mqtt-bridge-user"></div><div><label for="mqtt-bridge-pass">Password (optional)</label><input type="password" id="mqtt-bridge-pass"></div></div><div class="device-action-grid"><button type="button" onclick="saveMqttBridge()">Save MQTT bridge</button><button type="button" class="secondary" onclick="loadMqttBridge()">Refresh status</button></div><p id="mqtt-bridge-status" class="settings-status" aria-live="polite"></p></section>
<section class="card device-settings-card" id="discovered-nodes-card"><div class="panel-heading"><div><span class="eyebrow">DISCOVERY</span><h2>Discovered nodes</h2></div><button type="button" class="secondary" onclick="refreshDiscoveredNodes()">Refresh</button></div><p class="settings-description">Nodes heard via MeshCore advertisements. Click a node to inspect or add it as a contact.</p><div style="display:flex;align-items:center;gap:6px;padding:0 16px 8px"><input id="discovered-nodes-search" type="search" placeholder="Search discovered nodes by name or key..." oninput="renderDiscoveredNodes()" style="flex:1;min-width:0;min-height:30px;padding:4px 10px;font-size:12px"><small id="discovered-nodes-count" style="color:var(--muted);font-size:11px;white-space:nowrap"></small></div><div id="discovered-nodes-list" class="known-devices-list" style="padding:0 16px 12px"></div><div id="discovered-node-detail" style="display:none;margin:0 16px 14px;padding:12px;border:1px solid var(--border);background:var(--panel-raised)"></div><p id="discovered-nodes-status" class="settings-status" aria-live="polite"></p></section>
<section class="card device-settings-card"><div class="panel-heading"><div><span class="eyebrow">ABOUT</span><h2>MeshCore Dashboard</h2></div></div><p class="settings-description">MeshCore device control with the Ollama-powered local assistant.</p><button class="secondary" type="button" onclick="showDeviceAbout()">About this dashboard</button> <button class="secondary" type="button" onclick="resetDeviceCardOrder()">Reset card layout</button></section>
</div>
</main>
<main id="map-view" class="map-workspace view-panel page-view" hidden>
<div class="map-layout">

<section class="card map-surface" aria-label="Mesh node map"><div class="map-search-overlay" id="map-search-overlay"><div class="map-peer-filters"><div class="node-search-label"><label for="map-node-search">Search</label><div class="search-input-row"><input type="search" id="map-node-search" placeholder="Search contacts" oninput="updateMapPeerFilters()"><button type="button" class="add-btn" data-kind="node" onclick="openAddDialog('node')">+ Add</button><details class="search-filter-menu"><summary aria-label="Sort and type filters" title="Sort and type filters"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16l-6.5 7.5v5l-3 1.5v-6.5L4 5Z"/></svg></summary><div class="search-filter-panel"><label for="map-node-sort">Sort<select id="map-node-sort" onchange="updateMapPeerFilters()"><option value="az">A-Z</option><option value="heard">Heard recently</option><option value="messages">Latest messages</option></select></label><label for="map-style-select">Map style<select id="map-style-select" onchange="applyMapStyle()"><option value="standard">Standard</option><option value="dark">Dark mode</option><option value="terrain">Terrain</option></select></label><label for="map-node-type-filter">Type<select id="map-node-type-filter" onchange="updateMapPeerFilters()"><option value="all">All</option><option value="favorites">Favorites</option><option value="users">Users</option><option value="repeaters">Repeaters</option><option value="room-servers">Room servers</option><option value="sensors">Sensors</option></select></label></div></details></div></div></div><div id="map-node-list" class="conversation-target-list"></div></div><div id="map-canvas"></div><div class="map-message" id="map-message">Waiting for map data...</div></section>
</div>
</main>
<footer id="console-dock" hidden class="console-dock collapsed"><section class="card console-card"><div class="panel-heading" onpointerdown="startConsoleDrag(event)"><div><span class="eyebrow">SYSTEM ACTIVITY</span><h2>Console</h2></div><span class="live-tag">LIVE</span></div><pre id="console"></pre></section></footer>
<script>
const referenceRadioPresets=[
['Australia',915.8,250,10,5,20],['Australia (Narrow)',916.575,62.5,7,5,20],['Australia (Mid)',915.075,125,9,5,20],['Australia SA, WA, QLD',923.125,62.5,8,5,20],['Czech Republic',869.432,62.5,7,5,14],['EU 433MHz',433.65,250,11,5,20],['EU/UK (Long Range)',869.525,250,11,5,14],['EU/UK (Medium Range)',869.525,250,10,5,14],['EU/UK (Narrow)',869.618,62.5,8,5,14],['New Zealand',917.375,250,11,5,20],['New Zealand (Narrow)',917.375,62.5,7,5,20],['Portugal 433',433.375,62.5,9,5,20],['Portugal 869',869.618,62.5,7,5,14],['Russia Artyom (VVO)',864.281,62.5,8,6,20],['Russia Biysk (BSK)',869,62.5,8,5,20],['Russia Chelyabinsk (CEK)',868.731,62.5,8,6,20],['Russia Cherepovets (CEE)',868.57,62.5,7,8,20],['Russia Irkutsk (IKT)',868.731,62.5,7,7,20],['Russia Ivanovo (IWA)',868.731,62.5,8,8,20],['Russia Izhevsk (IJK)',868.732,62.5,8,8,20],['Russia Kaluga (KLF)',868.731,62.5,7,7,20],['Russia Kazan (KZN)',868.731,62.5,8,6,20],['Russia Khabarovsk (KHV)',864.281,62.5,8,6,20],['Russia Kirov (KVX)',868.731,62.5,8,8,20],['Russia Lipetsk (LPK)',868.95,62.5,9,7,20],['Russia Moscow (MOW)',868.731,62.5,7,7,20],['Russia Nizhny Novgorod (GOJ)',868.731,62.5,8,6,20],['Russia Novosibirsk (OVB)',869,62.5,9,8,20],['Russia Rostov-on-Don (ROV)',868.731,62.5,9,7,20],['Russia Ryazan (RZN)',868.88,62.5,9,5,20],['Russia Samara (KUF)',864.281,62.5,8,7,20],['Russia Saratov (GSV)',864.281,62.5,8,7,20],['Russia St. Petersburg (LED)',868.856,62.5,7,7,20],['Russia Tambov (TBW)',868.95,62.5,10,5,20],['Russia Tula (TYA)',868.731,62.5,8,7,20],['Russia Tver (KLD)',869.169,62.5,8,8,20],['Russia Ufa (UFA)',868.732,62.5,8,8,20],['Russia Volgograd (VOG)',869.525,62.5,7,7,20],['Russia Voronezh (VOZ)',868.731,62.5,8,6,20],['Russia Yekaterinburg (SVX)',869.046,62.5,7,7,20],['Switzerland',869.618,62.5,8,5,14],['USA Arizona',908.205,62.5,9,8,22],['USA Philly',902.25,500,11,5,22],['USA/Canada',910.525,62.5,7,5,22],['Vietnam',920.25,250,11,5,20],['Off-Grid 433',433,250,11,8,20],['Off-Grid 869',869.495,250,11,8,14],['Off-Grid 918',918,250,11,8,20]
];
function initializeRadioPresets(){let select=document.getElementById('radio-preset');if(!select)return;select.replaceChildren(new Option('Custom settings','custom'));referenceRadioPresets.forEach((preset,index)=>select.add(new Option(preset[0],String(index))))}
function applyRadioPreset(){let select=document.getElementById('radio-preset'),preset=referenceRadioPresets[Number(select.value)];if(!preset)return;document.getElementById('custom-radio-frequency').value=preset[1];document.getElementById('custom-radio-bandwidth').value=String(preset[2]);document.getElementById('custom-radio-spreading-factor').value=String(preset[3]);document.getElementById('custom-radio-coding-rate').value=String(preset[4]);document.getElementById('custom-tx-power').value=preset[5];let repeat=document.getElementById('client-repeat');if(preset[0].startsWith('Off-Grid')&&!repeat.disabled)repeat.checked=true}
function setIdentityRows(data){let list=document.getElementById('device-identity-details'),info=data.device_info||{},battery=data.battery_info||{};list.replaceChildren();let rows=[['Device ID',info.device_id||info.deviceId||data.public_key||'Unavailable'],['Battery',battery.level!=null?String(battery.level)+' mV':'Unavailable'],['Hardware',info.model||info.hw_model||info.board||info.manufacturer||'Unavailable'],['Firmware',info.ver||info.fw_ver||info.firmware||info.fw_build||'Unavailable'],['Public key',data.public_key||'Unavailable'],['Contacts',String(mapNodes.length)],['Channels',String(meshChannels.length)]];for(let [label,value] of rows){let term=document.createElement('dt'),detail=document.createElement('dd');term.textContent=label;detail.textContent=String(value);if(label==='Public key'&&value!=='Unavailable'){detail.title='Click to copy';detail.tabIndex=0;detail.onclick=()=>navigator.clipboard?.writeText(String(value));detail.onkeydown=event=>{if(event.key==='Enter')detail.click()}}list.append(term,detail)}}
function toggleDeviceIdentity(){let details=document.getElementById('device-identity-details'),button=document.getElementById('identity-toggle');details.hidden=!details.hidden;if(button){button.setAttribute('aria-expanded',String(!details.hidden));document.getElementById('identity-expand-icon').textContent=details.hidden?'+':'−'}}
async function loadDeviceSettings(){deviceSettingsLoaded=false;loadedDeviceSettings=null;let message=document.getElementById('device-settings-status');message.dataset.state='';message.textContent='Loading settings from device...';try{let response=await fetch('/api/device-settings'),data=await response.json();if(!response.ok)throw new Error(data.error||'Device settings could not be loaded');loadedDeviceSettings=data;document.getElementById('device-identity-name').textContent=data.name||'Unnamed device';document.getElementById('device-identity-status').textContent='CONNECTED';document.getElementById('device-identity-status').className='header-status connected';setIdentityRows(data);document.getElementById('device-name').value=data.name||'';document.getElementById('custom-radio-frequency').value=data.radio_freq??'';document.getElementById('custom-radio-bandwidth').value=String(data.radio_bw??125);document.getElementById('custom-radio-spreading-factor').value=String(data.radio_sf??7);document.getElementById('custom-radio-coding-rate').value=String(data.radio_cr??5);document.getElementById('custom-tx-power').value=data.tx_power??20;document.getElementById('rx-delay').value=data.rx_delay??0;document.getElementById('airtime-factor').value=data.airtime_factor??0;document.getElementById('advert-lat').value=data.adv_lat??'';document.getElementById('advert-lon').value=data.adv_lon??'';document.getElementById('gps-interval').value=data.custom_vars?.gps_interval??'';document.getElementById('gps-enabled').checked=data.custom_vars?.gps==='1';document.getElementById('path-hash-mode').value=String(Math.max(0,Number(data.path_hash_mode??0)));document.getElementById('manual-add-contacts').checked=Boolean(data.manual_add_contacts);document.getElementById('multi-acks').checked=Number(data.multi_acks)===1;document.getElementById('advert-location-policy').checked=Number(data.adv_loc_policy)!==0;document.getElementById('telemetry-mode-base').value=String(data.telemetry_mode_base??0);document.getElementById('telemetry-mode-loc').value=String(data.telemetry_mode_loc??0);document.getElementById('telemetry-mode-env').value=String(data.telemetry_mode_env??0);let flags=Number(data.auto_add_config?.config??0);document.getElementById('auto-add-overwrite').checked=Boolean(flags&1);document.getElementById('auto-add-users').checked=Boolean(flags&2);document.getElementById('auto-add-repeaters').checked=Boolean(flags&4);document.getElementById('auto-add-rooms').checked=Boolean(flags&8);document.getElementById('auto-add-sensors').checked=Boolean(flags&16);let repeat=document.getElementById('client-repeat'),repeatValue=data.device_info?.repeat;repeat.disabled=repeatValue===undefined||repeatValue===null;repeat.checked=Boolean(repeatValue);document.getElementById('client-repeat-row').hidden=repeat.disabled;document.getElementById('tx-power-limit').textContent='Device maximum: '+String(data.max_tx_power??30)+' dBm. Check your local radio regulations before applying a preset.';if(typeof initializeRadioPresets==='function')initializeRadioPresets();let presetIndex=referenceRadioPresets.findIndex(p=>Number(p[1])===Number(data.radio_freq)&&Number(p[2])===Number(data.radio_bw)&&Number(p[3])===Number(data.radio_sf)&&Number(p[4])===Number(data.radio_cr));document.getElementById('radio-preset').value=presetIndex<0?'custom':String(presetIndex);deviceSettingsLoaded=true;if(typeof syncLocationPickerFromInputs==='function')syncLocationPickerFromInputs(true);if(typeof refreshDiscoveredNodes==='function')refreshDiscoveredNodes();if(typeof initMovableDeviceCards==='function')initMovableDeviceCards();if(typeof initLocationPickerMap==='function')setTimeout(initLocationPickerMap,150);message.textContent='Device settings loaded.';message.dataset.state='success'}catch(error){message.textContent=error.message;message.dataset.state='error'}}
async function saveDeviceSettings(event){event.preventDefault();let message=document.getElementById('device-settings-status');if(!loadedDeviceSettings){message.textContent='Load settings from the connected device first.';message.dataset.state='error';return}let form=new FormData(document.getElementById('device-settings-form')),autoFlags=(document.getElementById('auto-add-overwrite').checked?1:0)|(document.getElementById('auto-add-users').checked?2:0)|(document.getElementById('auto-add-repeaters').checked?4:0)|(document.getElementById('auto-add-rooms').checked?8:0)|(document.getElementById('auto-add-sensors').checked?16:0),values={name:String(form.get('name')||'').trim(),radio_freq:Number(form.get('radio_freq')),radio_bw:Number(form.get('radio_bw')),radio_sf:Number(form.get('radio_sf')),radio_cr:Number(form.get('radio_cr')),tx_power:Number(form.get('tx_power')),rx_delay:Number(form.get('rx_delay')||0),airtime_factor:Number(form.get('airtime_factor')||0),adv_lat:Number(form.get('adv_lat')||loadedDeviceSettings.adv_lat||0),adv_lon:Number(form.get('adv_lon')||loadedDeviceSettings.adv_lon||0),telemetry_mode_base:Number(form.get('telemetry_mode_base')),telemetry_mode_loc:Number(form.get('telemetry_mode_loc')),telemetry_mode_env:Number(form.get('telemetry_mode_env')),adv_loc_policy:document.getElementById('advert-location-policy').checked?1:0,manual_add_contacts:document.getElementById('manual-add-contacts').checked,multi_acks:document.getElementById('multi-acks').checked,repeat:document.getElementById('client-repeat').checked,path_hash_mode:Number(form.get('path_hash_mode')),gps_enabled:document.getElementById('gps-enabled').checked,auto_add_flags:autoFlags};let interval=document.getElementById('gps-interval').value.trim();if(interval)values.gps_interval=Number(interval);message.dataset.state='';message.textContent='Saving settings to device...';try{let response=await fetch('/api/device-settings',{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({values})}),data=await response.json();if(!response.ok)throw new Error(data.error||'Device settings could not be saved');await loadDeviceSettings();message.textContent='Device settings saved.';message.dataset.state='success'}catch(error){message.textContent=error.message;message.dataset.state='error'}}
async function runDeviceAction(action,options={}){if(action==='reboot'&&!window.confirm('Reboot the connected MeshCore device?'))return;if(action==='delete_paths'&&!window.confirm('Reset known routing paths for all contacts?'))return;let status=document.getElementById('device-action-status'),output=document.getElementById('device-debug-output');status.dataset.state='';status.textContent='Running device action...';try{let response=await fetch('/api/device-settings/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action,...options})}),data=await response.json();if(!response.ok)throw new Error(data.error||'Device action failed');status.textContent=data.message||'Action completed.';if(data.result!==undefined){output.hidden=false;output.textContent=JSON.stringify(data.result,null,2)}}catch(error){status.textContent=error.message;status.dataset.state='error'}}
async function exportDeviceGpx(type){let status=document.getElementById('gpx-export-status');status.textContent='Preparing GPX export...';try{let response=await fetch('/api/device-settings/export?type='+encodeURIComponent(type));if(!response.ok){let error=await response.json();throw new Error(error.error||'GPX export failed')}let blob=await response.blob(),url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download='meshcore_'+type+'.gpx';link.click();URL.revokeObjectURL(url);status.textContent='GPX export downloaded.'}catch(error){status.textContent=error.message;status.dataset.state='error'}}
async function showDeviceLogs(){let output=document.getElementById('device-debug-output');try{let response=await fetch('/api/status'),data=await response.json();output.hidden=false;output.textContent=(data.logs||[]).join('\n')||'No app log entries.'}catch(error){output.textContent=error.message;output.hidden=false}}
const DEVICE_CLI_CMDS=[['get radio.fem.rxgain','Heltec V4 LNA RX gain'],['set radio.fem.rxgain on','Enable LNA RX gain'],['set radio.fem.rxgain off','Disable LNA RX gain'],['get tz.offset','Timezone offset hrs'],['set tz.offset -5','Set EST timezone (-5)'],
  ['ver','Firmware version'],['board','Hardware model'],['clock','Device clock'],['clock sync','Sync device clock'],
  ['get name','Node name'],['set name ','Set node name'],['get radio','Radio params'],['set radio ','Set freq,bw,sf,cr'],
  ['get freq','Frequency MHz'],['set freq ','Set frequency MHz'],['get tx','TX power dBm'],['set tx ','Set TX dBm'],
  ['get repeat','Client repeat state'],['set repeat on','Enable repeat'],['set repeat off','Disable repeat'],
  ['get advert.interval','Zero-hop advert min'],['set advert.interval ','Set zero-hop min'],
  ['get flood.advert.interval','Flood advert hrs'],['set flood.advert.interval ','Set flood hrs'],
  ['advert','Send flood advert'],['advert.zerohop','Send zero-hop advert'],['neighbors','Heard neighbors'],['reboot','Reboot radio']
];
function initDeviceCli(){
  let cmd=document.getElementById('device-cli-cmd'),ghost=document.getElementById('device-cli-ghost'),sug=document.getElementById('device-cli-suggest'),send=document.getElementById('device-cli-send');
  if(!cmd||cmd.dataset.bound)return;
  cmd.dataset.bound='1';
  let sIdx=-1;
  const updGhost=()=>{let v=cmd.value;if(!v){ghost.textContent='';return;}let m=DEVICE_CLI_CMDS.find(([c])=>c.toLowerCase().startsWith(v.toLowerCase())&&c.length>v.length);ghost.textContent=m?v+m.slice(v.length):'';};
  const renderSug=()=>{
    updGhost();
    let q=cmd.value.trim().toLowerCase();
    let ms=DEVICE_CLI_CMDS.filter(([c,d])=>!q||c.toLowerCase().includes(q)||d.toLowerCase().includes(q));
    sug.replaceChildren();sIdx=-1;
    if(!ms.length||!q){sug.hidden=true;return;}
    ms.slice(0,8).forEach(([c,d])=>{
      let b=document.createElement('button');b.type='button';
      let sp=document.createElement('span');sp.textContent=c;
      let sm=document.createElement('small');sm.textContent=d;
      b.append(sp,sm);
      b.onmousedown=e=>{e.preventDefault();cmd.value=c;updGhost();sug.hidden=true;cmd.focus();if(!c.endsWith(' '))send.click();};
      sug.appendChild(b);
    });
    sug.hidden=false;
  };
  cmd.oninput=renderSug;
  cmd.onfocus=renderSug;
  cmd.onblur=()=>setTimeout(()=>{sug.hidden=true;},150);
  cmd.onkeydown=e=>{
    let items=[...sug.querySelectorAll('button')];
    if((e.key==='Tab'||(e.key==='ArrowRight'&&cmd.selectionStart===cmd.value.length))&&ghost.textContent&&ghost.textContent!==cmd.value){
      e.preventDefault();cmd.value=ghost.textContent;renderSug();return;
    }
    if(!sug.hidden&&items.length&&(e.key==='ArrowDown'||e.key==='ArrowUp')){
      e.preventDefault();
      sIdx=e.key==='ArrowDown'?(sIdx+1)%items.length:(sIdx-1+items.length)%items.length;
      items.forEach((el,i)=>el.classList.toggle('active',i===sIdx));
      return;
    }
    if(e.key==='Enter'){
      e.preventDefault();
      if(!sug.hidden&&sIdx>=0&&items[sIdx]){items[sIdx].dispatchEvent(new MouseEvent('mousedown'));return;}
      sug.hidden=true;send.click();
    }else if(e.key==='Escape'){sug.hidden=true;}
  };
}
async function runDeviceCli(presetCmd){
  initDeviceCli();
  let inp=document.getElementById('device-cli-cmd'),out=document.getElementById('device-cli-out'),ghost=document.getElementById('device-cli-ghost'),sug=document.getElementById('device-cli-suggest'),send=document.getElementById('device-cli-send'),status=document.getElementById('device-action-status');
  let cmd=(presetCmd!==undefined?String(presetCmd):(inp?inp.value:'')).trim();
  if(!cmd)return;
  if(inp&&presetCmd===undefined)inp.value='';
  if(ghost)ghost.textContent='';
  if(sug)sug.hidden=true;
  if(out){out.textContent+=(out.textContent&&!out.textContent.endsWith('\n')?'\n':'')+'> '+cmd+'\n';out.scrollTop=out.scrollHeight;}
  if(send)send.disabled=true;
  if(status){status.dataset.state='';status.textContent='Running: '+cmd+'...';}
  try{
    let r=await fetch('/api/device-settings/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'cli',command:cmd})});
    let d=await r.json();
    if(!r.ok)throw new Error(d.error||'CLI command failed');
    let rep=d.output||(d.result!==undefined?JSON.stringify(d.result,null,2):'OK');
    if(out){out.textContent+=rep+'\n';out.scrollTop=out.scrollHeight;}
    if(status){status.dataset.state='success';status.textContent=d.message||('Executed: '+cmd);}
  }catch(err){
    if(out){out.textContent+='Error: '+err.message+'\n';out.scrollTop=out.scrollHeight;}
    if(status){status.dataset.state='error';status.textContent=err.message;}
  }finally{if(send)send.disabled=false;if(inp)inp.focus();}
}
document.addEventListener('DOMContentLoaded',initDeviceCli);if(document.readyState!=='loading')initDeviceCli();
function showDeviceAbout(){window.alert('MeshCore Dashboard\nMeshCore radio controls and local Ollama assistant.\nDevice controls depend on connected firmware capabilities.')}
const localRegionStorageKey='meshcore-dashboard-regions';
function readLocalRegions(){try{let parsed=JSON.parse(localStorage.getItem(localRegionStorageKey)||'{}');return {regions:Array.isArray(parsed.regions)?parsed.regions:[],defaultRegion:parsed.defaultRegion||''}}catch(error){return {regions:[],defaultRegion:''}}}
function writeLocalRegions(settings){try{localStorage.setItem(localRegionStorageKey,JSON.stringify(settings))}catch(error){let status=document.getElementById('region-status');if(status)status.textContent='Browser storage is unavailable; region changes will not persist.'}}
function renderLocalRegions(){let settings=readLocalRegions(),select=document.getElementById('default-region'),list=document.getElementById('local-region-list');if(!select||!list)return;select.replaceChildren(new Option('None',''));settings.regions.forEach(region=>select.add(new Option(region,region)));select.value=settings.defaultRegion;list.replaceChildren();if(!settings.regions.length){let empty=document.createElement('p');empty.className='settings-description';empty.textContent='No local regions added.';list.appendChild(empty);return}for(let region of settings.regions){let row=document.createElement('div');row.className='local-region-item';let name=document.createElement('span');name.textContent=region;let remove=document.createElement('button');remove.type='button';remove.className='secondary';remove.textContent='Remove';remove.onclick=()=>removeLocalRegion(region);row.append(name,remove);list.appendChild(row)}}
function saveDefaultRegion(){let settings=readLocalRegions();settings.defaultRegion=document.getElementById('default-region').value;writeLocalRegions(settings)}
function addLocalRegion(){let input=document.getElementById('new-region-name'),region=input.value.trim().toLowerCase(),status=document.getElementById('region-status');if(!/^[a-z0-9-]{1,30}$/.test(region)){status.textContent='Use 1-30 lowercase letters, numbers, or hyphens.';status.dataset.state='error';return}let settings=readLocalRegions();if(settings.regions.includes(region)){status.textContent='That region is already in the list.';status.dataset.state='error';return}settings.regions.push(region);settings.regions.sort();writeLocalRegions(settings);input.value='';status.textContent='Region added to this browser.';status.dataset.state='success';renderLocalRegions()}
function removeLocalRegion(region){let settings=readLocalRegions();settings.regions=settings.regions.filter(item=>item!==region);if(settings.defaultRegion===region)settings.defaultRegion='';writeLocalRegions(settings);renderLocalRegions()}
const syncConfigControlsWithGreeting=syncConfigControls;
syncConfigControls=function(){syncConfigControlsWithGreeting();let greetingToggle=document.getElementById('bot-greet-new-users');if(greetingToggle)greetingToggle.checked=Boolean(appConfig.bot.greet_new_users)}
const loadDeviceSettingsWithLimits=loadDeviceSettings;
loadDeviceSettings=async function(){await loadDeviceSettingsWithLimits();if(!loadedDeviceSettings)return;let maxPower=String(loadedDeviceSettings.max_tx_power??30),txPower=document.getElementById('custom-tx-power');txPower.max=maxPower;let pathHash=document.getElementById('path-hash-mode'),pathHashSupported=loadedDeviceSettings.device_info?.path_hash_mode!==undefined&&loadedDeviceSettings.device_info?.path_hash_mode!==null;pathHash.disabled=!pathHashSupported;pathHash.title=pathHashSupported?'':'Requires companion firmware v1.14 or newer'}
const saveDeviceSettingsWithLimits=saveDeviceSettings;
saveDeviceSettings=async function(event){let pathHash=document.getElementById('path-hash-mode'),wasDisabled=pathHash.disabled;pathHash.disabled=false;try{return await saveDeviceSettingsWithLimits(event)}finally{pathHash.disabled=wasDisabled}}
window.addEventListener('DOMContentLoaded',()=>{if(typeof initializeRadioPresets==='function')initializeRadioPresets();renderLocalRegions()});
</script>
<dialog id="add-dialog"><form id="add-form" method="dialog"><h3 id="add-title"></h3><p class="add-note" id="add-capacity"></p><div id="add-fields"></div><div class="add-status" id="add-status" role="status"></div><div class="add-actions"><button type="button" id="add-cancel">Close</button><button type="submit" id="add-submit">Add</button></div></form></dialog>
<script>
(function(){
let mode='node';
const dlg=document.getElementById('add-dialog'),form=document.getElementById('add-form'),fields=document.getElementById('add-fields'),statusBox=document.getElementById('add-status');
const field=(id,label,type,extra)=>'<label for="'+id+'">'+label+'</label><input id="'+id+'" type="'+(type||'text')+'" autocomplete="off" '+(extra||'')+'>';
function capacityText(kind){
  let used=kind==='node'?mapNodes.length:meshChannels.length,max=kind==='node'?peerLimits.max_contacts:peerLimits.max_channels;
  return {text:(kind==='node'?'Contacts ':'Channels ')+used+(max?' / '+max:''),full:Boolean(max)&&used>=max};
}
window.updateAddCapacity=function(){
  for(let el of document.querySelectorAll('.rail-capacity')){let c=capacityText(el.dataset.kind);el.textContent=c.text;el.dataset.full=String(c.full)}
  for(let btn of document.querySelectorAll('.add-btn')){let c=capacityText(btn.dataset.kind);btn.disabled=c.full;btn.title=c.full?'Limit reached on this device':'Add'}
};
function renderFields(){
  if(mode==='channel'){
    fields.innerHTML='<label for="add-kind">Channel type</label><select id="add-kind"><option value="public">Public channel</option><option value="private">Private channel</option><option value="hashtag">Hashtag channel</option></select><div id="add-channel-extra"></div>';
    const kind=document.getElementById('add-kind'),extra=document.getElementById('add-channel-extra');
    const draw=()=>{
      if(kind.value==='public')extra.innerHTML='<p class="add-note">Joins the standard MeshCore Public channel.</p>';
      else if(kind.value==='private')extra.innerHTML=field('add-name','Channel name','text','maxlength="32"')+field('add-secret','Secret key (optional, 32 hex)','text','maxlength="32" spellcheck="false"')+'<p class="add-note">Leave the key blank to generate a new random one. Share the key with people you want in the channel.</p>';
      else extra.innerHTML=field('add-name','Hashtag name','text','maxlength="31" placeholder="#example"')+'<p class="add-note">Anyone who joins the same hashtag name can talk in it. Letters, numbers and dashes only.</p>';
    };
    kind.onchange=draw;draw();
  }else{
    fields.innerHTML='<label for="add-method">Add using</label><select id="add-method"><option value="manual">Public key</option><option value="card">Contact link</option></select><div id="add-node-extra"></div>';
    const method=document.getElementById('add-method'),extra=document.getElementById('add-node-extra');
    const draw=()=>{
      if(method.value==='card')extra.innerHTML='<label for="add-card">meshcore:// contact link</label><textarea id="add-card" spellcheck="false" placeholder="meshcore://..."></textarea>';
      else extra.innerHTML='<label for="add-node-type">Type</label><select id="add-node-type"><option value="repeater">Repeater</option><option value="companion">Companion / chat node</option><option value="room">Room server</option><option value="sensor">Sensor</option></select>'+field('add-name','Name','text','maxlength="31"')+field('add-key','Public key (64 hex)','text','maxlength="64" spellcheck="false"')+field('add-lat','Latitude (optional)','number','step="any" min="-90" max="90"')+field('add-lon','Longitude (optional)','number','step="any" min="-180" max="180"');
    };
    method.onchange=draw;draw();
  }
}
window.openAddDialog=function(kind){
  mode=kind;
  document.getElementById('add-title').textContent=kind==='channel'?'Add channel':'Add node / repeater';
  let c=capacityText(kind);document.getElementById('add-capacity').textContent=c.text+(c.full?' - limit reached':'');
  statusBox.textContent='';statusBox.dataset.state='';
  renderFields();
  dlg.showModal();
};
document.getElementById('add-cancel').onclick=()=>dlg.close();
const value=id=>{let el=document.getElementById(id);return el?el.value.trim():''};
form.onsubmit=async event=>{
  event.preventDefault();
  let url,body;
  if(mode==='channel'){url='/api/channels/add';body={type:value('add-kind'),name:value('add-name'),secret:value('add-secret')}}
  else if(value('add-method')==='card'){url='/api/contacts/add';body={card:value('add-card')}}
  else{url='/api/contacts/add';body={node_type:value('add-node-type'),name:value('add-name'),public_key:value('add-key'),latitude:value('add-lat'),longitude:value('add-lon')}}
  let submit=document.getElementById('add-submit');submit.disabled=true;statusBox.dataset.state='';statusBox.textContent='Sending to device...';
  try{
    let response=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}),data=await response.json().catch(()=>({}));
    if(!response.ok)throw new Error(data.error||'Request failed');
    statusBox.dataset.state='success';
    statusBox.textContent=data.secret?'Added '+data.name+'. Secret key: '+data.secret:'Added.';
    if(typeof peers==='function')await peers();
    if(!data.secret)setTimeout(()=>{if(dlg.open)dlg.close()},900);
  }catch(error){statusBox.dataset.state='error';statusBox.textContent=error.message}
  finally{submit.disabled=false}
};
function installButtons(){
  const spots=[['#nodes-view .conversation-rail','node'],['#channels-view .conversation-rail','channel'],['#map-view .map-rail','node']];
  for(let [selector,kind] of spots){
    let heading=document.querySelector(selector+' .panel-heading');
    if(!heading||heading.querySelector('.add-btn'))continue;
    let tools=document.createElement('div'),btn=document.createElement('button'),cap=document.createElement('span');
    tools.className='heading-tools';btn.type='button';btn.className='add-btn';btn.dataset.kind=kind;btn.textContent='+ Add';btn.onclick=()=>openAddDialog(kind);
    cap.className='rail-capacity';cap.dataset.kind=kind;
    heading.firstElementChild.append(cap);
    while(heading.children.length>1)tools.append(heading.children[1]);
    tools.prepend(btn);heading.append(tools);
  }
  updateAddCapacity();
}
installButtons();
})();
</script>
<div id="msg-actions" role="dialog" aria-modal="true" aria-label="Message Actions"><div class="sheet" id="msg-sheet"></div></div>
<script>
(function(){
const overlay=document.getElementById('msg-actions'),sheet=document.getElementById('msg-sheet');
const ICONS={copy:'<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/>',reply:'<path d="M9 14 4 9l5-5"/><path d="M4 9h10a6 6 0 0 1 6 6v3"/>',path:'<circle cx="6" cy="18" r="2"/><circle cx="18" cy="6" r="2"/><circle cx="18" cy="18" r="2"/><path d="M6 16V8a2 2 0 0 1 2-2h8M18 8v8"/>',user:'<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>',signal:'<path d="M3 12h4l3-8 4 16 3-8h4"/>',block:'<circle cx="12" cy="12" r="9"/><path d="m5.6 5.6 12.8 12.8"/>',map:'<path d="M12 21s-7-6.2-7-11a7 7 0 0 1 14 0c0 4.8-7 11-7 11z"/><circle cx="12" cy="10" r="2.5"/>',trash:'<path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/>'};
let messageHold=null;
function cancelMessageHold(){if(messageHold){clearTimeout(messageHold.timer);messageHold=null}}
document.addEventListener('pointerdown',event=>{
    if(!event.isPrimary||event.button!==0)return;
    let item=event.target.closest('.chat-message');
    if(!item)return;
    cancelMessageHold();
    let hold={pointerId:event.pointerId,x:event.clientX,y:event.clientY};
    hold.timer=setTimeout(()=>{if(item.isConnected)item.dispatchEvent(new MouseEvent('contextmenu',{bubbles:true,cancelable:true,clientX:hold.x,clientY:hold.y}));messageHold=null},500);
    messageHold=hold;
});
document.addEventListener('pointermove',event=>{if(messageHold&&event.pointerId===messageHold.pointerId&&Math.hypot(event.clientX-messageHold.x,event.clientY-messageHold.y)>10)cancelMessageHold()});
document.addEventListener('pointerup',event=>{if(messageHold&&event.pointerId===messageHold.pointerId)cancelMessageHold()});
document.addEventListener('pointercancel',event=>{if(messageHold&&event.pointerId===messageHold.pointerId)cancelMessageHold()});
function close(){overlay.classList.remove('open')}
overlay.addEventListener('click',event=>{if(event.target===overlay)close()});
document.addEventListener('keydown',event=>{if(event.key==='Escape')close()});
function bodyText(type,text){if(type!=='channel')return text;return text.replace(/^\s*(?:\[[^\]]{1,40}\]|[^:\r\n\[]{1,40}:)\s+/,'')}
async function copyText(text){
  try{if(navigator.clipboard&&window.isSecureContext){await navigator.clipboard.writeText(text);return true}}catch(e){}
  let area=document.createElement('textarea');area.value=text;area.style.cssText='position:fixed;opacity:0;top:0;left:0';document.body.append(area);area.focus();area.select();
  let ok=false;try{ok=document.execCommand('copy')}catch(e){}area.remove();return ok;
}
function action(label,icon,handler,danger){
  let button=document.createElement('button');button.type='button';button.className='sheet-action'+(danger?' danger':'');
  button.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true">'+ICONS[icon]+'</svg><span></span>';button.querySelector('span').textContent=label;
  button.onclick=handler;return button;
}
function formatRepeater2Byte(repeater){
  let raw=String(repeater?.hash||'').trim();
  if(raw.toLowerCase()==='direct')return {name:repeater?.name||'Direct',hash2:'DIRECT',label:(repeater?.name||'Direct')+' [DIRECT]'};
  let hex=String(repeater?.public_key||repeater?.id||raw).replace(/[^0-9a-fA-F]/g,'').toUpperCase();
  let hash2=hex.slice(0,4)||raw.toUpperCase();
  let peer=(typeof mapNodes!=='undefined'?mapNodes:[]).find(n=>{
    let npk=String(n.public_key||n.id||'').replace(/[^0-9a-fA-F]/g,'').toUpperCase();
    return npk&&hash2&&npk.startsWith(hash2);
  });
  let name=repeater?.name||peer?.name||'Unknown repeater';
  return {name,hash2,label:hash2?`${name} [${hash2}]`:name};
}
function showPaths(message,sender){
  document.getElementById('mc-path-overlay')?.remove();
  if(typeof close==='function')close();
  let outgoing=message.direction==='outgoing';
  let heardList=Array.isArray(message.heard_repeaters)?message.heard_repeaters:[];
  let nodes=Array.isArray(message.path_nodes)?message.path_nodes:[];
  let all=(typeof mapNodes!=='undefined'?mapNodes:[]);
  let peerObj=all.find(x=>String(x.name||'').trim().toLowerCase()===String(sender||'').trim().toLowerCase()||String(x.id)===String(sender||''));
  let hopCount=outgoing?heardList.length:(Number.isInteger(message.path_len)?message.path_len:nodes.length);
  let mk=(tag,txt,cls)=>{let e=document.createElement(tag);if(txt)e.textContent=txt;if(cls)e.className=cls;return e;};
  let ov=mk('div','','mc-overlay');ov.id='mc-path-overlay';
  ov.style.cssText='position:fixed;inset:0;z-index:9999;display:flex;align-items:center;justify-content:center;background:rgba(6,10,16,.76);backdrop-filter:blur(3px);padding:14px';
  ov.onclick=e=>{if(e.target===ov)ov.remove();};
  let card=mk('div');card.style.cssText='width:min(760px,96vw);height:min(640px,90vh);background:#0f172a;border:1px solid #2b3545;border-radius:14px;box-shadow:0 24px 60px rgba(0,0,0,.7);display:flex;flex-direction:column;overflow:hidden;color:#e2e8f0';
  let top=mk('div');top.style.cssText='display:flex;align-items:center;justify-content:space-between;padding:12px 16px;background:#111827;border-bottom:1px solid #1e293b;flex-shrink:0';
  let left=mk('div');left.style.cssText='display:flex;align-items:center;gap:12px';
  let back=mk('button','←','secondary');back.type='button';back.style.cssText='width:auto;padding:6px 12px';back.onclick=()=>ov.remove();
  let tbox=mk('div');
  let subStr=outgoing?(heardList.length+' repeater'+(heardList.length===1?'':'s')+' heard'):((hopCount===0?'Direct (0 hops)':hopCount+' hop'+(hopCount===1?'':'s'))+(typeof message.snr==='number'?' · SNR '+message.snr.toFixed(2)+' dB':''));
  tbox.append(mk('h3','View Path'),mk('small',subStr));
  tbox.firstChild.style.margin='0';tbox.lastChild.style.color='#8b9bb4';
  left.append(back,tbox);top.append(left);
  let listPane=mk('div');listPane.style.cssText='flex:1;overflow-y:auto;padding:12px 16px;display:flex;flex-direction:column;gap:8px';
  const addHopRow=(badgeTxt,badgeBg,titleTxt,subTxt,rightTxt='')=>{
    let r=mk('div');r.style.cssText='display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 12px;background:#111827;border:1px solid #1e293b;border-radius:10px';
    let L=mk('div');L.style.cssText='display:flex;align-items:center;gap:12px;min-width:0';
    let b=mk('div',badgeTxt);b.style.cssText=`width:34px;height:34px;border-radius:50%;background:${badgeBg};color:#fff;font-weight:700;font-size:12px;display:flex;align-items:center;justify-content:center;flex-shrink:0`;
    let info=mk('div');info.style.minWidth='0';
    let tt=mk('div',titleTxt);tt.style.cssText='font-weight:600;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis';
    let st=mk('div',subTxt);st.style.cssText='font-size:12px;color:#8b9bb4';
    info.append(tt,st);L.append(b,info);r.append(L);
    if(rightTxt){let rt=mk('small',rightTxt);rt.style.cssText='color:#4ade80;font-weight:600;flex-shrink:0';r.append(rt);}
    listPane.append(r);
  };
  let selfName=document.getElementById('device-name')?.value?.trim()||'You';
  if(outgoing){
    addHopRow(selfName.slice(0,1).toUpperCase(),'#a855f7',selfName,'Sent the message · '+(fmtTime(message.timestamp)||''),message.status||'Sent');
    heardList.forEach((rep,idx)=>{
      let info=formatRepeater2Byte(rep);
      addHopRow((info.hash2||String(idx+1)).slice(0,2).toUpperCase(),'#0284c7',info.name,`${info.hash2?'['+info.hash2+'] · ':''}Heard outgoing transmission`);
    });
    if(!heardList.length)addHopRow('!','#334155','No repeaters heard yet',message.status==='failed'?'No repeater or acknowledgement was heard.':'Check again in a few seconds.');
  }else{
    let sName=sender||'Unknown Sender';
    addHopRow(sName.slice(0,1).toUpperCase(),'#a855f7',sName,'Sent the message · '+(fmtTime(message.timestamp)||''));
    nodes.forEach((n,idx)=>{
      let h=String(n.hash||'').toUpperCase();
      let rName=n.name||`<Unknown Repeater ${h.toLowerCase()}>`;
      addHopRow(h.slice(0,2)||String(idx+1),'#0284c7',rName,`Hop ${idx+1} · Repeated the message${h?' ['+h+']':''}`);
    });
    addHopRow(selfName.slice(0,1).toUpperCase(),'#16a34a',selfName,'You received the message',typeof message.snr==='number'?message.snr.toFixed(2)+' dB':'');
  }
  let mapPane=mk('div');mapPane.hidden=true;mapPane.style.cssText='flex:1;position:relative;min-height:320px;background:#0e131b';
  let mapBox=mk('div');mapBox.style.cssText='position:absolute;inset:0;width:100%;height:100%';
  let warnBox=mk('div');warnBox.style.cssText='position:absolute;top:10px;left:10px;z-index:1000;display:flex;flex-direction:column;gap:4px;pointer-events:none';
  mapPane.append(mapBox,warnBox);
  let tabs=mk('div');tabs.style.cssText='display:grid;grid-template-columns:1fr 1fr;background:#111827;border-top:1px solid #1e293b;flex-shrink:0';
  let btnList=mk('button','☰ List View');btnList.type='button';btnList.style.cssText='border:0;border-radius:0;padding:12px;font-weight:600;background:#1e293b;color:#38bdf8';
  let btnMap=mk('button','🗺 Map View');btnMap.type='button';btnMap.style.cssText='border:0;border-radius:0;padding:12px;font-weight:600;background:transparent;color:#94a3b8';
  const _haversineMiles=(la1,lo1,la2,lo2)=>{
    const R=3958.7613,toR=d=>d*Math.PI/180;
    const dLat=toR(la2-la1),dLon=toR(lo2-lo1);
    const a=Math.sin(dLat/2)**2+Math.cos(toR(la1))*Math.cos(toR(la2))*Math.sin(dLon/2)**2;
    return R*2*Math.atan2(Math.sqrt(a),Math.sqrt(1-a));
  };
  let pMap=null;
  const renderPathMap=()=>{
    if(!window.L)return;
    let selfLat=Number(gatewayTelemetry?.latitude ?? document.getElementById('advert-lat')?.value ?? 0);
    let selfLon=Number(gatewayTelemetry?.longitude ?? document.getElementById('advert-lon')?.value ?? 0);
    let hasSelf=Number.isFinite(selfLat)&&Number.isFinite(selfLon)&&(selfLat!==0||selfLon!==0);
    const getCoords=m=>{
      if(!m)return null;
      let la=Number(m.latitude??m.lat),lo=Number(m.longitude??m.lon);
      return (Number.isFinite(la)&&Number.isFinite(lo)&&(la!==0||lo!==0))?[la,lo]:null;
    };
    let pts=[],missingCount=0,senderMissing=false;
    if(outgoing){
      if(hasSelf)pts.push({lat:selfLat,lon:selfLon,label:selfName,color:'#a855f7'});else senderMissing=true;
      for(let r of heardList){
        let info=formatRepeater2Byte(r);
        let m=all.find(x=>String(x.name||'').trim().toLowerCase()===info.name.trim().toLowerCase()||String(x.public_key||x.id||'').toLowerCase().startsWith(String(info.hash2||'').toLowerCase()));
        let c=getCoords(m);
        if(c)pts.push({lat:c[0],lon:c[1],label:info.name,color:'#38bdf8'});else missingCount++;
      }
      let rc=getCoords(peerObj);if(rc)pts.push({lat:rc[0],lon:rc[1],label:peerObj.name||'Recipient',color:'#22c55e'});
    }else{
      let sc=getCoords(peerObj);
      if(sc)pts.push({lat:sc[0],lon:sc[1],label:sender||'Sender',color:'#a855f7'});else senderMissing=true;
      for(let n of nodes){
        let h=String(n.hash||'').toLowerCase();
        let m=all.find(x=>(n.name&&String(x.name||'').trim().toLowerCase()===String(n.name).trim().toLowerCase())||(h&&String(x.public_key||x.id||'').toLowerCase().startsWith(h)));
        let c=getCoords(m);
        if(c)pts.push({lat:c[0],lon:c[1],label:n.name||h,color:'#38bdf8'});else missingCount++;
      }
      if(hasSelf)pts.push({lat:selfLat,lon:selfLon,label:selfName,color:'#22c55e'});
    }
    if(!pMap){
      warnBox.replaceChildren();
      const addWarn=txt=>{let w=mk('div','ⓘ '+txt);w.style.cssText='background:rgba(15,23,42,.9);color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:3px 8px;font-size:11px';warnBox.append(w);};
      if(senderMissing)addWarn('Sender position is unknown');
      if(missingCount>0)addWarn('Some nodes are missing position');
      pMap=L.map(mapBox,{zoomControl:true}).setView(pts.length?[pts[0].lat,pts[0].lon]:[41.73,-72.91],pts.length?12:5);
      L.tileLayer('/tiles/osm/{z}/{x}/{y}.png',{maxZoom:19,attribution:'© OpenStreetMap contributors'}).addTo(pMap);
      if(pts.length){
        let latlngs=pts.map(pt=>[pt.lat,pt.lon]);
        pts.forEach(pt=>{
          let nm=String(pt.label).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
          let ic=L.divIcon({className:'',html:`<div style="display:flex;flex-direction:column;align-items:center;transform:translate(-50%,-100%)"><div style="width:22px;height:22px;border-radius:50%;background:${pt.color};border:2px solid #0f172a;box-shadow:0 2px 6px rgba(0,0,0,.6)"></div><span style="background:rgba(15,23,42,.92);color:#f1f5f9;border:1px solid #334155;border-radius:5px;padding:1px 6px;font-size:11px;font-weight:600;white-space:nowrap;margin-top:3px">${nm}</span></div>`,iconSize:[0,0],iconAnchor:[0,0]});
          L.marker([pt.lat,pt.lon],{icon:ic}).addTo(pMap);
        });
        if(latlngs.length>1){
          L.polyline(latlngs,{color:'#38bdf8',weight:3,dashArray:'6,6'}).addTo(pMap);
          let totalMi=0;
          for(let i=0;i<pts.length-1;i++){
            const segMi=_haversineMiles(pts[i].lat,pts[i].lon,pts[i+1].lat,pts[i+1].lon);
            totalMi+=segMi;
            const midLat=(pts[i].lat+pts[i+1].lat)/2,midLon=(pts[i].lon+pts[i+1].lon)/2;
            const segIc=L.divIcon({className:'',html:`<span style="display:inline-block;transform:translate(-50%,-50%);background:rgba(6,16,28,.92);color:#38bdf8;border:1px solid #0284c7;border-radius:999px;padding:1px 7px;font:600 10px ui-monospace,monospace;white-space:nowrap;box-shadow:0 2px 6px rgba(0,0,0,.65)">${segMi.toFixed(1)} mi</span>`,iconSize:[0,0],iconAnchor:[0,0]});
            L.marker([midLat,midLon],{icon:segIc,interactive:false}).addTo(pMap);
          }
          const directMi=_haversineMiles(pts[0].lat,pts[0].lon,pts[pts.length-1].lat,pts[pts.length-1].lon);
          const distSummary=pts.length>2?`Path: ${totalMi.toFixed(1)} mi · Direct: ${directMi.toFixed(1)} mi`:`End-to-End: ${totalMi.toFixed(1)} mi`;
          const dBadge=mk('div','📏 '+distSummary);
          dBadge.style.cssText='background:rgba(6,16,28,.94);color:#34d399;border:1px solid #10b981;border-radius:6px;padding:4px 9px;font:600 11px ui-monospace,monospace;box-shadow:0 2px 8px rgba(0,0,0,.55)';
          warnBox.prepend(dBadge);
        }
        pMap.fitBounds(L.latLngBounds(latlngs).pad(0.35),{maxZoom:13});
      }
    }
    setTimeout(()=>{if(pMap)pMap.invalidateSize();},120);
  };
  btnList.onclick=()=>{listPane.hidden=false;mapPane.hidden=true;btnList.style.background='#1e293b';btnList.style.color='#38bdf8';btnMap.style.background='transparent';btnMap.style.color='#94a3b8';};
  btnMap.onclick=()=>{listPane.hidden=true;mapPane.hidden=false;btnMap.style.background='#1e293b';btnMap.style.color='#38bdf8';btnList.style.background='transparent';btnList.style.color='#94a3b8';renderPathMap();};
  tabs.append(btnList,btnMap);card.append(top,listPane,mapPane,tabs);ov.append(card);document.body.append(ov);
}
window.openNodeActions=function(peer){
  window.openMessageActions('node',String(peer.id),{text:String(peer.name||peer.id)+' \u00b7 '+peerTypeLabel(peer.type),direction:'incoming'},'',[],peer);
};
window.openMessageActions=function(type,id,message,sender,blocked,nodePeer){
  let nodeMode=!!nodePeer;
  sheet.replaceChildren();
  let _mmP=String(message.text||'').trim().match(/^(VI1|VE3|VM1):([0-9a-z]+(?::[0-9a-z]+){2,})(?:\s+(.*))?$/i);
  let head=document.createElement('div'),closeButton=document.createElement('button'),title=document.createElement('span');
  head.className='sheet-head';closeButton.type='button';closeButton.textContent='\u00d7';closeButton.setAttribute('aria-label','Close');closeButton.onclick=close;
  title.textContent=nodeMode?'Node Actions':(_mmP?(_mmP[1].toUpperCase()==='VI1'?'📷 Photo':'🎙 Voice message'):'Message Actions');
  head.append(closeButton,title);
  sheet.append(head);
  if(!_mmP){
    let preview=document.createElement('div');preview.className='sheet-preview';preview.textContent=message.text;
    sheet.append(preview);
  }
  let text=bodyText(type,message.text),incoming=message.direction!=='outgoing',channelSender=type==='channel'&&incoming?sender:'';
  if(nodeMode)nodePeer=mapNodes.find(item=>String(item.id)===String(id))||nodePeer;
  let peerId=type==='node'?String(id):'',peerName=type==='channel'&&message.direction!=='outgoing'?String(sender||''):'';
  let knownPeer=type==='node'?mapNodes.find(item=>String(item.id)===peerId):(peerName?mapNodes.find(item=>String(item.name||'').trim().toLowerCase()===peerName.trim().toLowerCase()):null);
  let isRepeater=!nodeMode&&Number(knownPeer?.type)===2;
  if(!nodeMode){
    let sendReact=em=>{
      let inp=document.getElementById(type+'-message');
      if(inp&&inp.form&&!inp.disabled){inp.value=em;inp.form.requestSubmit();}
      close();
    };
    let reactDrawer=document.createElement('div');
    reactDrawer.style.cssText='display:none;padding:6px 0 8px';
    let rBar=document.createElement('div');rBar.style.cssText='display:inline-flex;align-items:center;gap:6px;padding:6px 10px;border-radius:999px;background:#162033;border:1px solid #2b3a55';
    ['👍','❤️','😂','🎉','👏','🔥'].forEach(em=>{
      let b=document.createElement('button');b.type='button';b.textContent=em;
      b.style.cssText='width:34px;height:34px;min-width:34px;padding:0;border:0;border-radius:50%;background:transparent;font-size:20px;line-height:1;display:inline-flex;align-items:center;justify-content:center;cursor:pointer';
      b.onmouseenter=()=>b.style.background='rgba(255,255,255,0.1)';
      b.onmouseleave=()=>b.style.background='transparent';
      b.onclick=()=>sendReact(em);
      rBar.append(b);
    });
    let moreBtn=document.createElement('button');moreBtn.type='button';moreBtn.textContent='+';
    moreBtn.title='All emojis';moreBtn.style.cssText='width:32px;height:32px;min-width:32px;padding:0;border:1px solid #334155;border-radius:50%;background:#1e293b;color:#e2e8f0;font-size:17px;font-weight:700;display:inline-flex;align-items:center;justify-content:center;cursor:pointer';
    let fullGrid=document.createElement('div');
    fullGrid.style.cssText='margin-top:8px;padding:8px;border-radius:12px;background:#0f172a;border:1px solid #2b3a55;display:none;grid-template-columns:repeat(8,1fr);gap:4px;max-height:200px;overflow-y:auto';
    (typeof MESHCORE_EMOJIS!=='undefined'?MESHCORE_EMOJIS:[]).forEach(em=>{
      let eb=document.createElement('button');eb.type='button';eb.textContent=em;
      eb.style.cssText='width:100%;height:34px;padding:0;border:0;border-radius:8px;background:transparent;font-size:18px;cursor:pointer';
      eb.onmouseenter=()=>eb.style.background='#1e293b';
      eb.onmouseleave=()=>eb.style.background='transparent';
      eb.onclick=()=>sendReact(em);
      fullGrid.append(eb);
    });
    moreBtn.onclick=()=>{let show=fullGrid.style.display==='none';fullGrid.style.display=show?'grid':'none';moreBtn.textContent=show?'−':'+';};
    rBar.append(moreBtn);
    reactDrawer.append(rBar,fullGrid);
    let addReactBtn=action('Add Reaction','smile',()=>{
      reactDrawer.style.display=reactDrawer.style.display==='none'?'block':'none';
    });
    sheet.append(addReactBtn,reactDrawer);
  }
  if(!nodeMode)sheet.append(action('Copy Text','copy',async()=>{let ok=await copyText(text);close();showToast(ok?'Copied':'Copy failed',ok?'Message text copied.':'Your browser blocked copying.')}));
  if(!nodeMode && _mmP){
    let mid=_mmP[2], isPhoto=_mmP[1].toUpperCase()==='VI1';
    sheet.append(action(isPhoto?'Save Photo':'Save Voice','download',async()=>{
      close();
      try{
        let dataUrl='';
        document.querySelectorAll('.chat-message-body').forEach(el=>{
          if(dataUrl)return;
          let media=el.querySelector(isPhoto?'img':'audio');
          if(media&&media.src&&(el.dataset.mmId===mid||String(message.text||'').includes(mid)))dataUrl=media.src;
        });
        if(!dataUrl){
          let imgs=[...document.querySelectorAll('#node-chat-history .chat-message-body '+(isPhoto?'img':'audio')+', #channel-chat-history .chat-message-body '+(isPhoto?'img':'audio'))];
          if(imgs.length)dataUrl=imgs[imgs.length-1].src;
        }
        if(!dataUrl){
          let r=await fetch('/api/mediamesh/media/'+mid);
          let d=await r.json();
          dataUrl=d.data_url||'';
        }
        if(!dataUrl){showToast('Save failed',(isPhoto?'Photo':'Voice clip')+' not loaded yet.');return;}
        let ext=isPhoto?(dataUrl.includes('image/webp')?'webp':(dataUrl.includes('image/png')?'png':'jpg')):(dataUrl.includes('audio/ogg')?'ogg':(dataUrl.includes('audio/wav')?'wav':'webm'));
        let fname='meshcore-'+mid+'.'+ext;
        let a=document.createElement('a');a.href=dataUrl;a.download=fname;
        document.body.appendChild(a);a.click();a.remove();
        showToast('Saved',(isPhoto?'Photo':'Voice message')+' saved as '+fname);
      }catch(e){showToast('Save failed',String(e));}
    }));
  }
  if(type==='channel'&&!isRepeater){
    if(channelSender)sheet.append(action('Reply','reply',()=>{close();let input=document.getElementById('channel-message');input.value='@['+channelSender+'] ';input.focus()}));
    if(incoming)sheet.append(action('View Message Paths','path',()=>showPaths(message,channelSender)));
    if(channelSender){let isBlocked=blocked.includes(channelSender.toLowerCase());sheet.append(action(isBlocked?'Unblock Sender':'Block Sender','block',async()=>{
      if(!isBlocked&&!confirm('Block '+channelSender+'? Their messages will be hidden and ignored.'))return;
      let response=await fetch('/api/block-sender',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:channelSender,blocked:!isBlocked})});
      close();if(!response.ok){showToast('Error','Could not update block list.');return}
      showToast(isBlocked?'Unblocked':'Blocked',channelSender);history('channel',id,'channel-chat-history')}))}
  }
  if(!isRepeater){
    if(!nodeMode&&!incoming)sheet.append(action('Heard Repeaters','path',()=>showPaths(message,'')));
    sheet.append(action('Details','signal',()=>{if(!knownPeer){showToast('Details','Add this sender as a contact first.');return}
      sheet.querySelector('.sheet-paths')?.remove();let box=document.createElement('div');box.className='sheet-paths';let list=document.createElement('dl');list.className='peer-inline-detail';box.append(list);sheet.append(box);renderPeerDetails(String(knownPeer.id),list)}));
  if(knownPeer){
    sheet.append(action('View on Map','map',()=>{let lat=Number(knownPeer.latitude),lon=Number(knownPeer.longitude);if(!Number.isFinite(lat)||!Number.isFinite(lon)||(lat===0&&lon===0)){showToast('No location',(knownPeer.name||'This node')+' has not reported a location.');return}close();focusMapPoint(lat,lon);setTimeout(()=>{if(dashboardMap)dashboardMap.invalidateSize();focusMapPoint(lat,lon)},250)}));
    let post=async(url,body)=>{let r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});let d=await r.json().catch(()=>({}));d._status=r.status;return d};
    sheet.append(action('Set Path','path',()=>{
      sheet.querySelector('.sheet-setpath')?.remove();let box=document.createElement('div');box.className='sheet-paths sheet-setpath';
      let modeEl=document.getElementById('path-hash-mode');
      let hashBytes=(modeEl&&['0','1','2'].includes(modeEl.value))?(Number(modeEl.value)+1):1;let hexLen=hashBytes*2;
      let sizeRow=document.createElement('div');sizeRow.style.cssText='display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px';
      let sizeLbl=document.createElement('label');sizeLbl.textContent='Hash size';sizeLbl.style.cssText='font-size:13px;font-weight:600';
      let sizeSel=document.createElement('select');sizeSel.style.cssText='width:auto;padding:4px 8px;font-size:13px';
      [['1','1-byte (2 hex)'],['2','2-byte (4 hex)'],['3','3-byte (6 hex)']].forEach(([v,t])=>{let o=document.createElement('option');o.value=v;o.textContent=t;if(Number(v)===hashBytes)o.selected=true;sizeSel.append(o)});
      sizeRow.append(sizeLbl,sizeSel);
      let hops=[];let chips=document.createElement('div');chips.style.cssText='display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px;align-items:center';
      let inp=document.createElement('input');inp.placeholder='Repeater hashes in order (or pick below)';
      let syncChips=()=>{chips.replaceChildren();if(!hops.length){let empty=document.createElement('small');empty.style.opacity='0.7';empty.textContent='No hops added yet ('+hashBytes+'-byte mode)';chips.append(empty);return}hops.forEach((h,i)=>{let tag=document.createElement('span');tag.style.cssText='display:inline-flex;align-items:center;gap:4px;padding:3px 8px;border-radius:999px;background:rgba(54,209,220,0.16);border:1px solid rgba(54,209,220,0.4);font-size:12px';tag.textContent=(i+1)+'. '+h.label;let del=document.createElement('button');del.type='button';del.textContent='×';del.style.cssText='background:none;border:none;color:inherit;cursor:pointer;padding:0 2px;font-weight:700';del.onclick=()=>{hops.splice(i,1);inp.value=hops.map(x=>x.hash).join(',');syncChips()};tag.append(del);chips.append(tag)})};
      let search=document.createElement('input');search.placeholder='Search known repeaters by name or public key...';search.style.marginTop='6px';
      let results=document.createElement('div');results.style.cssText='display:flex;flex-direction:column;gap:4px;max-height:150px;overflow-y:auto;margin:6px 0';
      let renderRepeaters=()=>{results.replaceChildren();let q=search.value.trim().toLowerCase();let reps=(typeof mapNodes!=='undefined'?mapNodes:[]).filter(n=>Number(n.type)===2&&String(n.id)!==String(knownPeer.id));let matched=reps.filter(r=>!q||String(r.name||'').toLowerCase().includes(q)||String(r.id||'').toLowerCase().includes(q)||String(r.public_key||'').toLowerCase().includes(q)).slice(0,8);if(!matched.length){let none=document.createElement('small');none.style.opacity='0.7';none.textContent=reps.length?'No matching repeaters':'No known repeaters discovered yet';results.append(none);return}matched.forEach(r=>{let pub=String(r.public_key||r.id||'').replace(/[^0-9a-fA-F]/g,'').toLowerCase();let h=pub.slice(0,hexLen);let row=document.createElement('button');row.type='button';row.style.cssText='display:flex;justify-content:space-between;align-items:center;text-align:left;padding:6px 10px;border-radius:8px;border:1px solid rgba(255,255,255,0.12);background:rgba(255,255,255,0.04);cursor:pointer;font-size:13px';let left=document.createElement('span');left.textContent=(r.name||'Repeater')+' ('+h.toUpperCase()+')';let add=document.createElement('strong');add.textContent='+ Add';add.style.color='var(--accent,#36d1dc)';row.append(left,add);row.onclick=()=>{if(h){hops.push({hash:h,pub:pub,name:r.name||'',label:(r.name||h.toUpperCase())+' ['+h.toUpperCase()+']'});inp.value=hops.map(x=>x.hash).join(',');syncChips()}};results.append(row)})};
      sizeSel.onchange=()=>{hashBytes=Number(sizeSel.value)||1;hexLen=hashBytes*2;hops=hops.map(item=>{let newH=item.pub?item.pub.slice(0,hexLen):item.hash.slice(0,hexLen);return {...item,hash:newH,label:(item.name?item.name+' ['+newH.toUpperCase()+']':newH.toUpperCase())}});inp.value=hops.map(x=>x.hash).join(',');syncChips();renderRepeaters()};
      search.oninput=renderRepeaters;inp.oninput=()=>{let parts=inp.value.split(',').map(s=>s.trim().toLowerCase()).filter(Boolean);hops=parts.map(p=>({hash:p,pub:'',name:'',label:p.toUpperCase()}));syncChips()};
      let save=document.createElement('button');save.type='button';save.textContent='Save path';
      save.onclick=async()=>{let d=await post('/api/contacts/path',{target:String(knownPeer.id),action:'set',path:inp.value});if(d._status===200){close();showToast('Path set',(knownPeer.name||knownPeer.id)+': route saved');if(typeof peers==='function')peers()}else showToast('Error',d.error||'Could not set path')};
      syncChips();renderRepeaters();box.append(sizeRow,chips,search,results,inp,save);sheet.append(box);search.focus()}));
    sheet.append(action('Reset Path','path',async()=>{if(!confirm('Reset the route to '+(knownPeer.name||knownPeer.id)+'? The next message will use flood routing.'))return;let d=await post('/api/contacts/path',{target:String(knownPeer.id),action:'reset'});close();if(d._status===200){showToast('Path reset',(knownPeer.name||knownPeer.id)+' will be re-discovered');if(typeof peers==='function')peers()}else showToast('Error',d.error||'Could not reset path')}));
    if(Number(knownPeer.type)===2)sheet.append(action('Ping','signal',async()=>{showToast('Ping','Pinging '+(knownPeer.name||knownPeer.id)+'...');let d=await post('/api/contacts/ping',{target:String(knownPeer.id)});close();if(d.ok)showToast('Ping reply',(knownPeer.name||knownPeer.id)+': '+d.rtt_ms+' ms'+(Number.isInteger(d.hops)&&d.hops>=0?', '+d.hops+' hop'+(d.hops===1?'':'s'):''));else showToast('Ping failed',d.error||'No reply')}));
    if(Number(knownPeer.type)===2)sheet.append(action('Trace Path','path',async()=>{showToast('Trace Path','Tracing RF path to '+(knownPeer.name||knownPeer.id)+'...');let d=await post('/api/contacts/trace',{target:String(knownPeer.id)});close();if(d.ok)showToast('Trace result',d.summary||('Trace complete ('+d.rtt_ms+' ms)'));else showToast('Trace failed',d.error||'No trace reply')}));
    if([2,3].includes(Number(knownPeer.type)))sheet.append(action('Manage','user',()=>{
      if([2,3].includes(Number(knownPeer.type))){close();openRepeaterManage(knownPeer);return}
      sheet.querySelector('.sheet-manage')?.remove();let box=document.createElement('div');box.className='sheet-paths sheet-manage';
      let pw=document.createElement('input');pw.type='password';pw.placeholder='Admin password';pw.autocomplete='off';
      let login=document.createElement('button');login.type='button';login.textContent='Log in';
      let out=document.createElement('pre');out.style.cssText='white-space:pre-wrap;margin:6px 0;max-height:160px;overflow:auto';
      let cmd=document.createElement('input');cmd.placeholder='Command (e.g. ver, get name, advert)';cmd.disabled=true;
      let send=document.createElement('button');send.type='button';send.textContent='Send';send.disabled=true;
      let quick=document.createElement('div');quick.style.cssText='display:flex;flex-wrap:wrap;gap:4px;margin:6px 0';
      let run=async text=>{if(!text)return;out.textContent+='> '+text+'\\n';send.disabled=true;let d=await post('/api/contacts/manage',{target:String(knownPeer.id),action:'command',command:text});send.disabled=false;out.textContent+=(d.reply||d.error||'No reply')+'\\n';out.scrollTop=out.scrollHeight};
      for(let c of ['ver','clock','get name','get radio','neighbors','advert','reboot']){let b=document.createElement('button');b.type='button';b.textContent=c;b.disabled=true;b.onclick=()=>{if(c==='reboot'&&!confirm('Reboot '+(knownPeer.name||knownPeer.id)+'?'))return;run(c)};quick.append(b)}
      let unlock=()=>{cmd.disabled=false;send.disabled=false;quick.querySelectorAll('button').forEach(b=>b.disabled=false)};
      login.onclick=async()=>{login.disabled=true;out.textContent='Logging in...\\n';let d=await post('/api/contacts/manage',{target:String(knownPeer.id),action:'login',password:pw.value});pw.value='';login.disabled=false;if(d.ok){out.textContent='Logged in.\\n';unlock()}else out.textContent=(d.error||'Login failed')+'\\n'};
      send.onclick=()=>{let t=cmd.value.trim();cmd.value='';run(t)};cmd.onkeydown=e=>{if(e.key==='Enter')send.click()};
      box.append(pw,login,quick,cmd,send,out);sheet.append(box);pw.focus()}));
  }
  }
  if((type==='node'||peerName)&&!isRepeater){
    if(knownPeer)sheet.append(action('Remove Contact','trash',async()=>{
      if(!confirm('Remove '+(knownPeer.name||knownPeer.id)+' from your contacts?'))return;
      let response=await fetch('/api/contacts/remove',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:String(knownPeer.id)})}),data=await response.json().catch(()=>({}));
      close();if(!response.ok){showToast('Error',data.error||'Could not remove contact');return}
      showToast('Removed',knownPeer.name||String(knownPeer.id));if(typeof peers==='function')peers()},true));
    else sheet.append(action('Add Contact','user',async()=>{
      let response=await fetch('/api/contacts/add-heard',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:peerId,name:peerName})}),data=await response.json().catch(()=>({}));
      close();if(response.status===404&&typeof window.openAddDialog==='function'){showToast('Not heard yet','Add this contact with its link or public key.');window.openAddDialog('node');return}if(!response.ok){showToast('Error',data.error||'Could not add contact');return}
      showToast('Added',data.name||peerName||peerId);if(typeof peers==='function')peers()}));
  }
  if(nodeMode){
    sheet.append(action(nodePeer.archived?'Unarchive Chat':'Archive Chat','path',async()=>{
      let response=await fetch('/api/chat-management',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target_type:'node',target:id,action:'archive'})});
      let data=await response.json();
      close();if(!response.ok){showToast('Error',data.error||'Chat could not be updated');return}
      await peers();if(selectedNodeId===id)await history('node',id,'node-chat-history');
    }));
    overlay.classList.add('open');return;
  }
  sheet.append(action('Delete','trash',async()=>{
    if(!confirm('Delete this message from the dashboard?'))return;
    let response=await fetch('/api/delete-message',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target_type:type,target:id,id:message.id})});
    close();if(!response.ok){let data=await response.json().catch(()=>({}));showToast('Error',data.error||'Delete failed');return}
    history(type,id,type==='channel'?'channel-chat-history':'node-chat-history')},true));
  overlay.classList.add('open');
};
})();
</script>
<script>
(function(){const box=document.getElementById('map-search-overlay'),input=document.getElementById('map-node-search');if(!box||!input)return;
input.addEventListener('focus',()=>box.classList.add('open'));
document.addEventListener('pointerdown',e=>{if(!box.contains(e.target))box.classList.remove('open')});
document.addEventListener('keydown',e=>{if(e.key==='Escape')box.classList.remove('open')});
})();

async function calibrateFnb58Bank(){
  let cur=document.getElementById('system_battery')?.textContent||'94%';
  let val=window.prompt('Enter current 30,800 mAh (5V) battery bank percentage (0–100):',parseFloat(cur)||94);
  if(val===null)return;
  let pct=Number(val);
  if(!Number.isFinite(pct)||pct<0||pct>100)return;
  let res=await fetch('/api/fnb58/calibrate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pct})});
  if(!res.ok){
    let err=await res.json().catch(()=>({}));
    if(typeof showToast==='function')showToast('Calibration failed',err.error||'Request failed');
    return;
  }
  if(typeof showToast==='function')showToast('Battery Calibrated',`Bank set to ${pct}%`);
  pollFnb58Power();if(typeof loadLedBannerSettings==='function')loadLedBannerSettings();
}
async function pollFnb58Power(){
  try{
    let r=await fetch('/api/fnb58');
    if(!r.ok)return;
    let d=await r.json();
    let sysEl=document.getElementById('system_battery');
    let dayEl=document.getElementById('fnb58_daily');
    let totEl=document.getElementById('fnb58_total');
    let pctStr=`${Math.round(Number(d.bank_pct??94))}%`;
    if(sysEl){
      if(d.connected&&d.voltage_v!=null){window._fnb58HasData=true;
        let w=Number(d.power_w||0);
        let eta=w>0.1?` · ~${(Number(d.bank_remaining_wh||0)/w).toFixed(1)}h left`:'';
        sysEl.textContent=pctStr;
        sysEl.title=`30,800 mAh (5V) Bank: ${d.bank_pct}% (${Number(d.bank_remaining_wh||0).toFixed(1)}/${Number(d.bank_wh||154.0).toFixed(1)} Wh${eta}) + Heltec V4.2 3,000 mAh · Click to calibrate %`;
      }else{
        sysEl.textContent=pctStr;
      }
    }
    if(dayEl){
      let dwh=Number(d.daily_wh||0);
      dayEl.textContent=dwh>=1000?`${(dwh/1000).toFixed(2)} kWh`:`${dwh.toFixed(2)} Wh`;
      dayEl.title=`Daily (${d.day_key}): ${dwh.toFixed(3)} Wh / ${Math.round(d.daily_mah||0)} mAh (resets every 24h at midnight)`;
    }
    if(totEl){
      let twh=Number(d.total_wh||0);
      totEl.textContent=twh>=1000?`${(twh/1000).toFixed(2)} kWh`:`${twh.toFixed(2)} Wh`;
      totEl.title=`Total cumulative: ${twh.toFixed(3)} Wh / ${Math.round(d.total_mah||0)} mAh`;
    }
  }catch(e){}
}
setInterval(pollFnb58Power,1500);
if(document.readyState!=='loading')pollFnb58Power();
else document.addEventListener('DOMContentLoaded',pollFnb58Power);

</script>
<script src="/tak-mediamesh.js"></script>
<script>
(function(){
  function detectMobileBrowser(){
    var ua = navigator.userAgent || "";
    var isMobile = /Android|webOS|iPhone|iPad|iPod|BlackBerry|IEMobile|Opera Mini/i.test(ua) || window.innerWidth <= 820;
    var isChrome = (/Chrome/i.test(ua) || /CriOS/i.test(ua)) && !/Edg|OPR/i.test(ua);
    document.body.classList.toggle("is-mobile", isMobile);
    document.body.classList.toggle("is-mobile-chrome", isMobile && isChrome);
  }
  window.addEventListener("DOMContentLoaded", detectMobileBrowser);
  window.addEventListener("resize", detectMobileBrowser);
})();
</script>
<script id="mobile-native-js">
(function(){
  var ICONS = {
    dms: '<svg viewBox="0 0 24 24"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
    channels: '<svg viewBox="0 0 24 24"><line x1="4" y1="9" x2="20" y2="9"/><line x1="4" y1="15" x2="20" y2="15"/><line x1="10" y1="3" x2="8" y2="21"/><line x1="16" y1="3" x2="14" y2="21"/></svg>',
    map: '<svg viewBox="0 0 24 24"><polygon points="1 6 1 22 8 18 16 22 23 18 23 2 16 6 8 2 1 6"/><line x1="8" y1="2" x2="8" y2="18"/><line x1="16" y1="6" x2="16" y2="22"/></svg>',
    energy: '<svg viewBox="0 0 24 24"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>',
    sdr: '<svg viewBox="0 0 24 24"><path d="M4.9 19.1C1 15.2 1 8.8 4.9 4.9"/><path d="M7.8 16.2c-2.3-2.3-2.3-6.1 0-8.5"/><circle cx="12" cy="12" r="2"/><path d="M16.2 7.8c2.3 2.3 2.3 6.1 0 8.5"/><path d="M19.1 4.9C23 8.8 23 15.1 19.1 19"/></svg>',
    settings: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>'
  };

  function wrapMainContent(){
    if(document.getElementById('app-main-scroll')) return;
    var wrap = document.createElement('div');
    wrap.id = 'app-main-scroll';
    var skip = {'mobile-app-header':1,'mobile-bottom-nav':1,'mobile-overflow-menu':1,'node-context-backdrop':1};
    Array.from(document.body.children).forEach(function(el){
      if(!skip[el.id] && el.tagName !== 'SCRIPT' && el.tagName !== 'STYLE') wrap.appendChild(el);
    });
    document.body.appendChild(wrap);
  }

  function initMobileUI(){
    if(document.getElementById('mobile-bottom-nav')) return;
    wrapMainContent();

    var hdr = document.createElement('header');
    hdr.id = 'mobile-app-header';
    hdr.innerHTML =
      '<div class="mh-top-row">' +
        '<div class="mh-left"><button type="button" id="mobile-header-back">&#8249;</button><div id="mobile-header-title">DMs &amp; Contacts</div></div>' +
        '<div class="mh-right"><span id="mht-conn-badge">&#128994; Connected</span><button type="button" id="mobile-overflow-btn">&#8942;</button></div>' +
      '</div>' +
      '<div id="mh-telemetry-bar">' +
        '<span class="mht-pill">&#128267; Radio: <span id="mht-rbatt">100%</span></span>' +
        '<span class="mht-pill">&#9889; Sys: <span id="mht-sbatt">--</span></span>' +
        '<span class="mht-pill">&#128200; Day/Tot: <span id="mht-cons">--</span></span>' +
        '<span class="mht-pill" id="mht-weather">&#9729; --</span>' +
        '<span class="mht-pill" id="mht-clock">--:--</span>' +
      '</div>';
    document.body.prepend(hdr);
    var menu = document.createElement('div'); menu.id = 'mobile-overflow-menu'; menu.style.display = 'none';
    menu.innerHTML =
      '<div class="menu-sec">Device &amp; Radio</div>' +
      '<button type="button" data-mview="device-settings">&#128268; Device Settings</button>' +
      '<button type="button" data-mact="zero">&#128225; Zero Hop Advert</button>' +
      '<button type="button" data-mact="flood">&#128246; Flood Advert</button><hr>' +
      '<div class="menu-sec">Node &amp; Diagnostics</div>' +
      '<button type="button" data-mview="analyzer">&#128202; RX Packet Log</button>' +
      '<button type="button" data-mview="map">&#128506; Classic Map</button>';
    document.body.appendChild(menu);

    var sheetWrap = document.createElement('div');
    sheetWrap.id = 'node-context-backdrop';
    sheetWrap.hidden = true;
    sheetWrap.innerHTML =
      '<div id="node-context-sheet"><div class="ncs-handle"></div><div id="ncs-title">Node Actions</div>' +
      '<button type="button" data-nact="dm">&#128172; Send Direct Message</button>' +
      '<button type="button" data-nact="ping">&#128225; Ping / Trace Route</button>' +
      '<button type="button" data-nact="telem">&#9889; Request Telemetry</button>' +
      '<button type="button" data-nact="copy">&#128203; Copy Node Name / ID</button>' +
      '<button type="button" class="ncs-cancel" data-nact="close">Cancel</button></div>';
    document.body.appendChild(sheetWrap);

    var activeTarget = null, pressTimer = null;
    sheetWrap.onclick = function(e){ if(e.target === sheetWrap) sheetWrap.hidden = true; };
    sheetWrap.querySelectorAll('[data-nact]').forEach(function(btn){
      btn.onclick = function(){
        var act = btn.dataset.nact; sheetWrap.hidden = true;
        if(!activeTarget || act === 'close') return;
        if(act === 'dm') activeTarget.el.click();
        else if(act === 'copy' && navigator.clipboard) navigator.clipboard.writeText(activeTarget.name);
        else fetch('/api/node_action', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:act,target:activeTarget.name})}).catch(function(){});
      };
    });
    document.addEventListener('touchstart', function(e){
      var card = e.target.closest('.contact-item, .node-item, #nodes-list > div');
      if(!card) return;
      pressTimer = setTimeout(function(){
        var name = (card.innerText || 'Node').split('\n')[0].trim();
        activeTarget = {el: card, name: name};
        document.getElementById('ncs-title').textContent = name;
        sheetWrap.hidden = false;
      }, 450);
    }, {passive: true});
    ['touchend','touchmove','touchcancel'].forEach(function(ev){ document.addEventListener(ev, function(){ clearTimeout(pressTimer); }, {passive: true}); });
    document.getElementById('mobile-header-back').onclick = function(){ if(typeof showView==='function') showView('nodes'); syncMobileUI('nodes'); };
    var ob = document.getElementById('mobile-overflow-btn'); ob.addEventListener('click', function(e){ e.preventDefault(); e.stopPropagation(); menu.style.display = (menu.style.display === 'none' ? 'block' : 'none'); });
    document.addEventListener('click', function(){ menu.style.display = 'none'; });
    menu.querySelectorAll('[data-mview]').forEach(function(b){ b.onclick = function(){ menu.style.display = 'none'; var v=b.dataset.mview; if(typeof showView==='function') showView(v); syncMobileUI(v); }; });
    menu.querySelectorAll('[data-mact]').forEach(function(b){ b.onclick = function(){ menu.style.display = 'none'; fetch('/api/advert',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({flood:b.dataset.mact==='flood'})}).catch(function(){}); }; });

    var nav = document.createElement('nav');
    nav.id = 'mobile-bottom-nav';
    var tabs = [
      {view:'nodes',label:'DMs',icon:ICONS.dms},{view:'channels',label:'Channels',icon:ICONS.channels},
      {view:'livemap',label:'Map',icon:ICONS.map},{view:'energy',label:'Energy',icon:ICONS.energy},
      {view:'openwebrx',label:'SDR',icon:ICONS.sdr},{view:'settings',label:'Settings',icon:ICONS.settings}
    ];
    nav.innerHTML = tabs.map(function(t,i){ return '<button type="button" data-mtab="'+t.view+'" aria-pressed="'+(i===0?'true':'false')+'"><span class="mbn-pill">'+t.icon+'</span><span class="mbn-label">'+t.label+'</span></button>'; }).join('');
    document.body.appendChild(nav);
    nav.querySelectorAll('[data-mtab]').forEach(function(b){ b.onclick = function(){ var v=b.dataset.mtab; if(v==='settings'&&typeof loadLedBannerSettings==='function') loadLedBannerSettings(); if(typeof showView==='function') showView(v); syncMobileUI(v); }; });
    syncMobileUI('nodes');
  }

  function syncMobileUI(view){
    var titles = {nodes:'DMs & Contacts',channels:'Channels',livemap:'Map',energy:'Energy',openwebrx:'SDR',settings:'App Settings','device-settings':'Device Settings',analyzer:'RX Log',map:'Classic Map'};
    var hdr = document.getElementById('mobile-app-header'), tEl = document.getElementById('mobile-header-title');
    if(tEl && titles[view]) tEl.textContent = titles[view];
    if(hdr) hdr.classList.toggle('is-subview', view==='device-settings'||view==='analyzer');
    document.querySelectorAll('#mobile-bottom-nav [data-mtab]').forEach(function(b){ b.setAttribute('aria-pressed', String(b.dataset.mtab===view)); });
  }

  function updateTelemetry(){
    var clk = document.getElementById('mht-clock');
    if(clk) clk.textContent = new Date().toLocaleTimeString([], {hour:'2-digit', minute:'2-digit'});

    var rStat = document.getElementById('status');
    var badge = document.getElementById('mht-conn-badge');
    if(badge){
      var txt = (rStat && rStat.textContent ? rStat.textContent : 'connected').toLowerCase();
      var off = txt.indexOf('disconn')!==-1 || txt.indexOf('offline')!==-1 || txt.indexOf('error')!==-1;
      badge.classList.toggle('is-disconnected', off);
      badge.innerHTML = off ? '&#128308; Disconnected' : '&#128994; Connected';
    }

    var rb = document.getElementById('gateway_battery');
    var mrb = document.getElementById('mht-rbatt');
    if(rb && mrb && rb.textContent.trim()) mrb.textContent = rb.textContent.trim();

    var sb = document.getElementById('system_battery');
    var msb = document.getElementById('mht-sbatt');
    if(sb && msb && sb.textContent.trim()) msb.textContent = sb.textContent.trim();

    if(typeof loadFnb58EnergyChart === 'function' && (!window._fnbLastPoll || Date.now() - window._fnbLastPoll > 15000)){
      window._fnbLastPoll = Date.now();
      loadFnb58EnergyChart();
    }

    var consDst = document.getElementById('mht-cons');
    if(consDst){
      if(typeof _fnb58Cache !== 'undefined' && _fnb58Cache && _fnb58Cache.live){
        var lv = _fnb58Cache.live;
        consDst.textContent = Number(lv.daily_wh||0).toFixed(2) + 'Wh / ' + Number(lv.total_wh||0).toFixed(2) + 'Wh';
      } else {
        var dayEl = document.getElementById('fnb58-today-wh');
        var totEl = document.getElementById('fnb58-all-total');
        if(dayEl && dayEl.textContent.trim()) consDst.textContent = dayEl.textContent.trim() + ' / ' + (totEl ? totEl.textContent.trim() : '--');
      }
    }

    var wTemp = document.getElementById('weather-temperature');
    var wCond = document.getElementById('weather-condition');
    var wDst = document.getElementById('mht-weather');
    if(wDst && (wTemp || wCond)){
      var tempTxt = wTemp && wTemp.textContent.trim() ? wTemp.textContent.trim() : '';
      var condTxt = wCond && wCond.textContent.trim() ? wCond.textContent.trim() : '';
      var cLow = condTxt.toLowerCase(), hr = new Date().getHours(), isNight = (hr >= 19 || hr < 6);
      var wEmo = isNight ? '&#127769;' : '&#9728;&#65039;';
      if(cLow.indexOf('thunder')!==-1 || cLow.indexOf('storm')!==-1) wEmo = '&#9928;&#65039;';
      else if(cLow.indexOf('snow')!==-1 || cLow.indexOf('sleet')!==-1 || cLow.indexOf('flurr')!==-1) wEmo = '&#10052;&#65039;';
      else if(cLow.indexOf('rain')!==-1 || cLow.indexOf('drizzle')!==-1 || cLow.indexOf('shower')!==-1) wEmo = '&#127783;&#65039;';
      else if(cLow.indexOf('fog')!==-1 || cLow.indexOf('mist')!==-1 || cLow.indexOf('haze')!==-1) wEmo = '&#127787;&#65039;';
      else if(cLow.indexOf('partly')!==-1 || cLow.indexOf('few')!==-1) wEmo = isNight ? '&#9729;&#65039;' : '&#9925;';
      else if(cLow.indexOf('cloud')!==-1 || cLow.indexOf('overcast')!==-1) wEmo = '&#9729;&#65039;';
      if(tempTxt || condTxt) wDst.innerHTML = wEmo + ' ' + (tempTxt + ' ' + condTxt).trim();
    }
  }

  window.addEventListener('DOMContentLoaded', function(){ initMobileUI(); updateTelemetry(); setInterval(updateTelemetry, 2000); });
})();
</script>

</body></html>'''


async def index_handler(request):
    initial_theme = app_config.get("theme")
    if initial_theme not in AVAILABLE_THEMES:
        initial_theme = "tron"
    return web.Response(
        text=PAGE.replace("__INITIAL_THEME__", initial_theme, 1),
        content_type="text/html",
    )


TILE_SOURCES = {
    "osm": ("https://tile.openstreetmap.org/{z}/{x}/{y}.png", 19),
    "topo": ("https://tile.opentopomap.org/{z}/{x}/{y}.png", 17),
}
TILE_CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "meshcore-madhat" / "tiles"
TILE_USER_AGENT = "Meshcore-Madhat/1.0 (local dashboard tile cache)"
# 1x1 transparent PNG, served when a tile is neither cached nor reachable.
def _blank_png():
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    row = b"\x00" + b"\x00\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(row)) + chunk(b"IEND", b"")


BLANK_TILE = _blank_png()
TILE_OFFLINE_RETRY_SECONDS = 60
tile_offline_until = 0.0


async def tile_handler(request):
    global tile_offline_until
    source = TILE_SOURCES.get(request.match_info["source"])
    try:
        z, x, y = (int(request.match_info[k]) for k in ("z", "x", "y"))
    except ValueError:
        raise web.HTTPBadRequest()
    if source is None or not 0 <= z <= source[1] or not (0 <= x < 2 ** z and 0 <= y < 2 ** z):
        raise web.HTTPNotFound()
    name = request.match_info["source"]
    path = TILE_CACHE_DIR / name / str(z) / str(x) / f"{y}.png"
    headers = {"Cache-Control": "public, max-age=86400"}
    try:
        if path.is_file():
            return web.Response(body=await asyncio.to_thread(path.read_bytes), content_type="image/png", headers=headers)
    except OSError:
        pass
    if time.monotonic() >= tile_offline_until:
        try:
            async with ClientSession(timeout=ClientTimeout(total=8), headers={"User-Agent": TILE_USER_AGENT}) as session:
                async with session.get(source[0].format(z=z, x=x, y=y)) as response:
                    if response.status == 200:
                        data = await response.read()
                        if data[:4] == b"\x89PNG":
                            def store():
                                path.parent.mkdir(parents=True, exist_ok=True)
                                tmp = path.with_suffix(".tmp")
                                tmp.write_bytes(data)
                                tmp.replace(path)
                            try:
                                await asyncio.to_thread(store)
                            except OSError:
                                pass
                            return web.Response(body=data, content_type="image/png", headers=headers)
        except Exception as error:
            tile_offline_until = time.monotonic() + TILE_OFFLINE_RETRY_SECONDS
            log_to_dash(f"Map tiles unavailable, using cache only: {type(error).__name__}")
    return web.Response(body=BLANK_TILE, content_type="image/png", headers={"Cache-Control": "no-store"})


async def dashboard_logo_handler(request):
    logo_path = Path(__file__).resolve().with_name("dashboard-logo.png")
    if not logo_path.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(logo_path, headers={"Cache-Control": "no-cache"})


async def status_handler(request):
    return web.json_response({
        "current_datetime": datetime.now().astimezone().strftime("%x %I:%M:%S %p"),
        "is_connected": app_state["is_connected"],
        "known_devices": app_state["known_devices"],
        "known_device_names": app_config["known_device_names"],
        "logs": app_state["logs"],
        "trace_events": app_state["trace_events"],
        "ollama_running": app_state["ollama_running"],
        "incoming_message_count": app_state["incoming_message_count"],
        "latest_incoming_message": app_state["latest_incoming_message"],
    })


bot_console_history = []
bot_console_lock = asyncio.Lock()


async def bot_console_handler(request):
    # Isolated from the radio: never touches the MeshCore device or chat logs.
    try:
        data = await request.json()
    except Exception:
        data = {}
    if data.get("reset"):
        bot_console_history.clear()
        return web.json_response({"ok": True})
    message = str(data.get("message", "")).strip()[:2000]
    if not message:
        return web.json_response({"error": "Enter a message"}, status=400)
    if not app_state["ollama_running"]:
        return web.json_response({"error": "Ollama is not running"}, status=503)
    system = (
        f"You are {bot_settings['name']}, an AI assistant. "
        "Use this communication style only for tone and phrasing: "
        f"{active_personality_profile()['system']}. "
        f"The current date and time is {datetime.now():%A, %B %d, %Y at %I:%M %p}. "
        "You have no internet access; never invent facts."
    )
    async with bot_console_lock:
        bot_console_history.append({"role": "user", "content": message})
        del bot_console_history[:-MAX_HISTORY_MESSAGES]
        try:
            reply = await asyncio.to_thread(
                sync_generate,
                [{"role": "system", "content": system}, *bot_console_history],
                app_state["selected_model"],
            )
        except Exception as error:
            bot_console_history.pop()
            log_to_dash(f"Bot console error: {error}")
            return web.json_response({"error": "The model could not respond"}, status=502)
        reply = reply.strip()
        bot_console_history.append({"role": "assistant", "content": reply})
    return web.json_response({"reply": reply, "model": app_state["selected_model"]})


async def ollama_toggle_handler(request):
    try:
        data = await request.json()
    except Exception:
        data = {}

    enabled = bool(data.get("enabled", not app_state["ollama_running"]))
    if enabled:
        await update_available_models()
    else:
        await stop_ollama_server()
    return web.json_response({"ollama_running": app_state["ollama_running"]})


async def ollama_models_handler(request):
    if app_state["ollama_running"]:
        try:
            await fetch_available_models()
        except Exception as error:
            log_to_dash(f"Failed to refresh Ollama models: {error}")

    return web.json_response({
        "models": app_state.get("models_info", []),
        "available_models": list(app_state.get("available_models", [])),
        "selected_model": app_config.get("model", DEFAULT_MODEL),
        "ollama_running": app_state["ollama_running"],
        "busy": app_state.get("model_action_busy", False),
    })


async def ollama_model_progress_handler(request):
    return web.json_response({
        "progress": app_state.get("model_progress"),
        "busy": app_state.get("model_action_busy", False),
    })


async def ollama_pull_model_handler(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    model_name = str(data.get("model", "")).strip()
    if not model_name:
        return web.json_response({"error": "Model name is required"}, status=400)

    if not re.match(r"^[a-zA-Z0-9_\-./:]+$", model_name):
        return web.json_response({"error": "Invalid characters in model name"}, status=400)

    if app_state.get("model_action_busy"):
        return web.json_response(
            {"error": "Another model operation is already in progress. Please wait."},
            status=409,
        )

    if not app_state["ollama_running"]:
        await update_available_models()
        if not app_state["ollama_running"]:
            return web.json_response(
                {"error": "Ollama server is not running and could not be started."},
                status=400,
            )

    app_state["model_action_busy"] = True
    app_state["model_progress"] = {
        "model": model_name,
        "phase": "downloading",
        "status": "Starting download",
        "completed": 0,
        "total": 0,
    }
    log_to_dash(f"Starting download of Ollama model '{model_name}'...")

    try:
        def pull_with_progress():
            for response in ollama.pull(model_name, stream=True):
                if isinstance(response, dict):
                    status = str(response.get("status", ""))
                    completed = response.get("completed", 0)
                    total = response.get("total", 0)
                else:
                    status = str(getattr(response, "status", ""))
                    completed = getattr(response, "completed", 0)
                    total = getattr(response, "total", 0)
                status_lower = status.lower()
                phase = (
                    "installing"
                    if status_lower in {
                        "verifying sha256 digest",
                        "writing manifest",
                        "removing any unused layers",
                        "success",
                    }
                    else "downloading"
                )
                app_state["model_progress"] = {
                    "model": model_name,
                    "phase": phase,
                    "status": status or ("Installing model" if phase == "installing" else "Downloading model"),
                    "completed": completed if isinstance(completed, (int, float)) else 0,
                    "total": total if isinstance(total, (int, float)) else 0,
                }

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, pull_with_progress)
        app_state["model_progress"] = {
            "model": model_name,
            "phase": "installing",
            "status": "Installation complete",
            "completed": 1,
            "total": 1,
        }
        log_to_dash(f"Model '{model_name}' downloaded successfully.")
        await fetch_available_models()
        return web.json_response({
            "success": True,
            "message": f"Model '{model_name}' downloaded successfully.",
            "models": app_state.get("models_info", []),
            "available_models": list(app_state.get("available_models", [])),
            "selected_model": app_config.get("model", DEFAULT_MODEL),
        })
    except Exception as error:
        app_state["model_progress"] = {
            "model": model_name,
            "phase": "error",
            "status": str(error),
            "completed": 0,
            "total": 0,
        }
        log_to_dash(f"Failed to download model '{model_name}': {error}")
        return web.json_response(
            {"error": f"Failed to download '{model_name}': {error}"},
            status=500,
        )
    finally:
        app_state["model_action_busy"] = False


async def ollama_delete_model_handler(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    model_name = str(data.get("model", "")).strip()
    if not model_name:
        return web.json_response({"error": "Model name is required"}, status=400)

    if app_state.get("model_action_busy"):
        return web.json_response(
            {"error": "Another model operation is already in progress. Please wait."},
            status=409,
        )

    if not app_state["ollama_running"]:
        return web.json_response(
            {"error": "Ollama server is not running."},
            status=400,
        )

    app_state["model_action_busy"] = True
    log_to_dash(f"Deleting Ollama model '{model_name}'...")

    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: ollama.delete(model_name))
        log_to_dash(f"Model '{model_name}' deleted successfully.")
        await fetch_available_models()

        if app_config.get("model") == model_name:
            remaining = [m for m in app_state.get("available_models", []) if m != model_name]
            fallback = remaining[0] if remaining else DEFAULT_MODEL
            app_config["model"] = fallback
            app_state["selected_model"] = fallback
            try:
                write_app_config(app_config)
                log_to_dash(f"Active model switched to '{fallback}'.")
            except Exception as write_err:
                log_to_dash(f"Could not update config.json after deleting model: {write_err}")

        return web.json_response({
            "success": True,
            "message": f"Model '{model_name}' deleted successfully.",
            "models": app_state.get("models_info", []),
            "available_models": list(app_state.get("available_models", [])),
            "selected_model": app_config.get("model", DEFAULT_MODEL),
        })
    except Exception as error:
        log_to_dash(f"Failed to delete model '{model_name}': {error}")
        return web.json_response(
            {"error": f"Failed to delete '{model_name}': {error}"},
            status=500,
        )
    finally:
        app_state["model_action_busy"] = False


async def config_handler(request):
    return web.json_response(app_config)


async def update_config_handler(request):
    global app_config, bot_settings

    try:
        payload = await request.json()
        config = validate_app_config(payload)
    except (ValueError, json.JSONDecodeError) as error:
        return web.json_response({"error": str(error)}, status=400)
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    try:
        write_app_config(config)
    except OSError as error:
        log_to_dash(f"Failed to save config.json: {error}")
        return web.json_response({"error": "Could not write config.json"}, status=500)

    app_config = config
    bot_settings = app_config["bot"]
    app_state["selected_model"] = app_config["model"]
    return web.json_response(app_config)


async def local_weather_handler(request):
    city = app_config["weather"]["city"]
    state = app_config["weather"]["state"]
    if not city:
        return web.json_response({"error": "Enter a city in Weather settings"}, status=400)

    try:
        US_STATES = {
            "al": "alabama", "ak": "alaska", "az": "arizona", "ar": "arkansas", "ca": "california",
            "co": "colorado", "ct": "connecticut", "de": "delaware", "fl": "florida", "ga": "georgia",
            "hi": "hawaii", "id": "idaho", "il": "illinois", "in": "indiana", "ia": "iowa",
            "ks": "kansas", "ky": "kentucky", "la": "louisiana", "me": "maine", "md": "maryland",
            "ma": "massachusetts", "mi": "michigan", "mn": "minnesota", "ms": "mississippi",
            "mo": "missouri", "mt": "montana", "ne": "nebraska", "nv": "nevada", "nh": "new hampshire",
            "nj": "new jersey", "nm": "new mexico", "ny": "new york", "nc": "north carolina",
            "nd": "north dakota", "oh": "ohio", "ok": "oklahoma", "or": "oregon", "pa": "pennsylvania",
            "ri": "rhode island", "sc": "south carolina", "sd": "south dakota", "tn": "tennessee",
            "tx": "texas", "ut": "utah", "vt": "vermont", "va": "virginia", "wa": "washington",
            "wv": "west virginia", "wi": "wisconsin", "wy": "wyoming", "dc": "district of columbia",
        }
        location_query = f"{city}, {state}" if state else city
        async with ClientSession(timeout=ClientTimeout(total=10)) as session:
            async with session.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": city, "count": 15, "language": "en", "format": "json"},
            ) as response:
                response.raise_for_status()
                places = (await response.json()).get("results", [])
            if not places:
                return web.json_response({"error": f"Could not find {location_query}"}, status=404)

            requested_state = state.strip().casefold()
            full_state = US_STATES.get(requested_state, requested_state)
            if state:
                matched = [
                    item for item in places
                    if str(item.get("admin1", "")).casefold() in {requested_state, full_state}
                ]
                if not matched:
                    return web.json_response({"error": f"Could not find {location_query}"}, status=404)
                place = matched[0]
            else:
                place = places[0]
            async with session.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": place["latitude"],
                    "longitude": place["longitude"],
                    "current": "temperature_2m,weather_code,relative_humidity_2m,wind_speed_10m",
                    "temperature_unit": "fahrenheit",
                    "wind_speed_unit": "mph",
                    "timezone": "auto",
                },
            ) as response:
                response.raise_for_status()
                current = (await response.json())["current"]

        return web.json_response({
            "location": ", ".join(
                str(place[key]) for key in ("name", "admin1", "country") if place.get(key)
            ),
            "short_location": f"{place.get('name') or city}, {state}" if state else str(place.get("name") or city),
            "temperature_f": current["temperature_2m"],
            "humidity": current.get("relative_humidity_2m"),
            "wind_mph": current.get("wind_speed_10m"),
            "weather_code": int(current["weather_code"]),
            "condition": WEATHER_CODES.get(int(current["weather_code"]), "conditions unavailable"),
            "updated": current.get("time"),
            "source": "Open-Meteo",
        })
    except asyncio.TimeoutError:
        return web.json_response({"error": "Weather lookup timed out"}, status=504)
    except Exception as error:
        log_to_dash(f"Local weather lookup failed: {error}")
        return web.json_response({"error": "Could not load local weather"}, status=502)


def schedule_restart(delay=0.3):
    async def restart_dashboard():
        await asyncio.sleep(delay)
        await disconnect_hardware()
        os.environ["MESHC_OPS_RESTARTING"] = "1"
        os.execv(sys.executable, [sys.executable, *sys.argv])

    return asyncio.create_task(restart_dashboard())


async def restart_dashboard_handler(request):
    schedule_restart()
    return web.json_response({"restarting": True}, status=202)


async def update_app_handler(request):
    repo_dir = Path(__file__).resolve().parent
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if status.returncode != 0:
        return web.json_response(
            {"error": status.stderr.strip() or "Could not inspect repository"},
            status=500,
        )
    # config.json is rewritten at runtime whenever settings are saved, so a
    # dirty config.json alone shouldn't block updates; stash it around the
    # pull instead of discarding the operator's saved settings.
    changed_paths = [line[3:].strip() for line in status.stdout.splitlines()]
    config_name = CONFIG_FILE_PATH.name
    if any(path != config_name for path in changed_paths):
        return web.json_response(
            {
                "error": (
                    "Update blocked: commit or discard local changes before "
                    "updating."
                )
            },
            status=409,
        )

    config_dirty = config_name in changed_paths
    if config_dirty:
        stash = subprocess.run(
            ["git", "stash", "push", "--quiet", "--", config_name],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if stash.returncode != 0:
            return web.json_response(
                {"error": stash.stderr.strip() or "Could not preserve local config.json changes"},
                status=500,
            )

    branch_result = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    branch = branch_result.stdout.strip() or "main"
    before = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    pull = subprocess.run(
        ["git", "pull", "--ff-only", "origin", branch],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if pull.returncode != 0:
        if config_dirty:
            subprocess.run(
                ["git", "stash", "pop", "--quiet"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                check=False,
            )
        return web.json_response(
            {"error": pull.stderr.strip() or pull.stdout.strip() or "Update failed"},
            status=502,
        )

    if config_dirty:
        pop = subprocess.run(
            ["git", "stash", "pop", "--quiet"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if pop.returncode != 0:
            log_to_dash(
                f"Could not restore local config.json after update: {pop.stderr.strip()}"
            )

    after = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    if before == after:
        return web.json_response(
            {"updated": False, "message": "The app is already up to date."}
        )

    schedule_restart(delay=getattr(request, "restart_delay", 0.3))
    return web.json_response({"updated": True, "message": "Update installed. Restarting dashboard."}, status=202)


async def check_for_update_handler(request):
    repo_dir = Path(__file__).resolve().parent
    branch_result = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    branch = branch_result.stdout.strip() or "main"
    fetch = subprocess.run(
        ["git", "fetch", "--quiet", "origin", branch],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if fetch.returncode != 0:
        return web.json_response(
            {"error": fetch.stderr.strip() or "Could not check the repository for updates"},
            status=502,
        )

    local = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    remote = subprocess.run(
        ["git", "rev-parse", f"origin/{branch}"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()

    return web.json_response({
        "update_available": bool(local) and bool(remote) and local != remote,
        "branch": branch,
    })


def _persist_peers_cache():
    if not app_state.get("is_connected"):
        return
    try:
        if app_state.get("contacts") or app_state.get("channels"):
            Path("/root/Meshcore-Ollama-bot/peers_cache.json").write_text(
                json.dumps({"contacts": app_state.get("contacts", {}), "channels": app_state.get("channels", [])}),
                encoding="utf-8",
            )
    except Exception:
        pass

async def peers_handler(request):
    _persist_peers_cache()
    # The dashboard polls this endpoint every 10s; forcing a fresh device
    # fetch each time competes with telemetry_loop's own refresh and floods
    # the radio with get_contacts calls, which was tripping ERR_CODE_BAD_STATE.
    # Serve the cached snapshot instead and let telemetry_loop keep it warm.
    nodes = []
    contact_items = app_state["contacts"].items() if app_state.get("is_connected") else []
    for node_id, entry in contact_items:
        coordinates = coordinates_from_entry(entry)
        contact = entry.get("contact", entry) if isinstance(entry, dict) else {}
        if not isinstance(contact, dict):
            contact = {}
        messages = chat_history.get(chat_key("node", str(node_id)), [])
        latest_message = messages[-1] if messages else {}
        nodes.append({
            "id": str(node_id),
            "name": display_name(node_id, entry),
            **get_chat_metadata("node", str(node_id)),
            "public_key": contact.get("public_key", str(node_id)),
            "type": contact.get("type", entry.get("type") if isinstance(entry, dict) else None),
            "last_heard": max(int(contact.get("last_advert") or contact.get("last_heard") or 0), advert_seen_at.get(str(contact.get("public_key", node_id)), 0)),
            "hops": contact.get("out_path_len"),
            "last_message_at": latest_message.get("sort_timestamp", 0),
            "latitude": coordinates[0] if coordinates else None,
            "longitude": coordinates[1] if coordinates else None,
        })
    return web.json_response({
        "nodes": nodes,
        "incoming_adverts": (lambda _m: [ _m.setdefault(str(x.get("public_key") or x.get("id") or "").lower(), x) for x in list(reversed(incoming_advert_events)) + sorted(discovered_nodes_by_key.values(), key=lambda d: int(d.get("last_heard") or 0), reverse=True) if str(x.get("public_key") or x.get("id") or "").lower() not in _m ] and sorted(_m.values(), key=lambda d: int(d.get("last_heard") or 0), reverse=True)[:250])({}),
        "discovered_nodes": sorted(discovered_nodes_by_key.values(), key=lambda x: int(x.get("last_heard") or 0), reverse=True),
        "channels": [
            {
                "id": str(i),
                "name": display_name(i, value),
                **get_chat_metadata("channel", str(i)),
            }
            for i, value in app_state["channels"].items()
        ],
        "limits": {
            "max_contacts": app_state["limits"]["max_contacts"],
            "max_channels": app_state["limits"]["max_channels"],
        },
        "gateway_telemetry": app_state["gateway_telemetry"],
        "system_battery": system_battery_percentage(),
    })


async def peer_telemetry_handler(request):
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)

    node_id = request.query.get("node_id", "").strip()
    if not node_id:
        return web.json_response({"error": "A node ID is required"}, status=400)

    entry = app_state["contacts"].get(resolve_contact_id(node_id))
    if entry is None:
        await refresh_contacts()
        entry = app_state["contacts"].get(resolve_contact_id(node_id))
    contact = entry.get("contact", entry) if isinstance(entry, dict) else None
    if not isinstance(contact, dict) or not contact.get("public_key"):
        return web.json_response({"error": "Peer is not in the contact list"}, status=404)

    request_telemetry = getattr(meshcore_instance.commands, "req_telemetry_sync", None)
    if request_telemetry is None:
        return web.json_response({"error": "This MeshCore version cannot request peer telemetry"}, status=501)

    try:
        async with paced_hardware_lock():
            telemetry = await asyncio.wait_for(
                request_telemetry(contact, min_timeout=8),
                timeout=20,
            )
    except asyncio.TimeoutError:
        return web.json_response({"error": "Peer telemetry request timed out"}, status=504)
    except Exception as error:
        log_to_dash(f"Peer telemetry request failed for {node_id}: {error}")
        return web.json_response({"error": "Could not request telemetry from this peer"}, status=502)

    coordinates = coordinates_from_entry(contact)
    return web.json_response({
        "node": {
            "id": node_id,
            "name": display_name(node_id, entry),
            "public_key": contact.get("public_key", node_id),
            "type": contact.get("type"),
            "last_heard": contact.get("last_advert", contact.get("last_heard")),
            "hops": contact.get("out_path_len"),
            "latitude": coordinates[0] if coordinates else None,
            "longitude": coordinates[1] if coordinates else None,
        },
        "telemetry": telemetry or [],
    })


async def chat_history_handler(request):
    target_type = request.query.get("target_type", "node")
    target = request.query.get("target", "")
    if target_type not in {"node", "channel"} or not target:
        return web.json_response({"error": "A valid conversation target is required"}, status=400)
    key = chat_key(target_type, target)
    messages = chat_history.get(key, [])
    if request.query.get("mark_read") == "1":
        latest_ts = max([time.time()] + [float(m.get("sort_timestamp") or 0) for m in messages])
        meta = chat_metadata.setdefault(key, {})
        if latest_ts > float(meta.get("last_read_ts") or 0):
            meta["last_read_ts"] = latest_ts
            save_chat_store()
    if target_type == "channel":
        messages = [
            message for message in messages
            if message.get("direction") == "outgoing"
            or parse_channel_sender(message.get("text", "")).casefold() not in blocked_senders
        ]
    return web.json_response({
        "messages": messages,
        "metadata": get_chat_metadata(target_type, target),
        "blocked": sorted(blocked_senders),
    })


async def delete_message_handler(request):
    data = await read_json_object(request)
    if data is None:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    target_type = data.get("target_type")
    target = str(data.get("target", "")).strip()
    message_id = data.get("id")
    if target_type not in {"node", "channel"} or not target or not isinstance(message_id, str):
        return web.json_response({"error": "A valid message is required"}, status=400)
    key = chat_key(target_type, target)
    remaining = [message for message in chat_history.get(key, []) if message.get("id") != message_id]
    if len(remaining) == len(chat_history.get(key, [])):
        return web.json_response({"error": "Message not found"}, status=404)
    chat_history[key] = remaining
    if not save_chat_store():
        return web.json_response({"error": "Chat changes could not be saved"}, status=500)
    return web.json_response({"ok": True})


async def block_sender_handler(request):
    data = await read_json_object(request)
    if data is None:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    name = str(data.get("name", "")).strip()
    if not name or len(name) > 40:
        return web.json_response({"error": "A sender name is required"}, status=400)
    if data.get("blocked", True) is False:
        blocked_senders.discard(name.casefold())
    else:
        blocked_senders.add(name.casefold())
    if not save_chat_store():
        return web.json_response({"error": "Block list could not be saved"}, status=500)
    return web.json_response({"ok": True, "blocked": sorted(blocked_senders)})


async def manage_chat_handler(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"error": "Invalid JSON object"}, status=400)

    target_type = data.get("target_type")
    target = str(data.get("target", "")).strip()
    action = data.get("action")
    if not isinstance(target_type, str) or target_type not in {"node", "channel"} or not target:
        return web.json_response({"error": "A valid conversation target is required"}, status=400)
    if not isinstance(action, str) or action not in {"clear", "archive", "pin"}:
        return web.json_response({"error": "Choose clear, archive, or pin"}, status=400)

    key = chat_key(target_type, target)
    metadata = chat_metadata.setdefault(key, {"archived": False, "pinned": False})
    if action == "clear":
        chat_history[key] = []
    else:
        flag = "archived" if action == "archive" else "pinned"
        metadata[flag] = not metadata.get(flag, False)

    if not save_chat_store():
        return web.json_response({"error": "Chat changes could not be saved"}, status=500)
    return web.json_response({
        "messages": chat_history.get(key, []),
        "metadata": get_chat_metadata(target_type, target),
    })


PUBLIC_CHANNEL_SECRET = bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72")
CONTACT_ADD_TYPES = {"companion": 1, "repeater": 2, "room": 3, "sensor": 4}
HEX_KEY_PATTERN = re.compile(r"[0-9a-fA-F]{64}")


async def read_json_object(request):
    try:
        data = await request.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


async def add_channel_handler(request):
    data = await read_json_object(request)
    if data is None:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)

    kind = str(data.get("type", "")).strip().lower()
    name = str(data.get("name", "")).strip()
    if not kind and name.startswith("#"):
        kind = "hashtag"
    max_channels = app_state["limits"]["max_channels"]
    if len(app_state["channels"]) >= max_channels:
        return web.json_response(
            {"error": f"Channel limit reached ({len(app_state['channels'])}/{max_channels})."}, status=409
        )

    if kind == "public":
        name, secret = "Public", PUBLIC_CHANNEL_SECRET
    elif kind == "hashtag":
        name = "#" + name.lstrip("#").strip().lower()
        if not re.fullmatch(r"#[a-z0-9-]{1,31}", name):
            return web.json_response(
                {"error": "Hashtag channels use letters, numbers and dashes only (max 31)."}, status=400
            )
        secret = hashlib.sha256(name.encode("utf-8")).digest()[:16]
    elif kind == "private":
        if not name or len(name.encode("utf-8")) > 32 or name.startswith("#"):
            return web.json_response(
                {"error": "Enter a channel name up to 32 bytes that does not start with #."}, status=400
            )
        raw_secret = str(data.get("secret", "")).strip().lower()
        if raw_secret:
            if not re.fullmatch(r"[0-9a-f]{32}", raw_secret):
                return web.json_response({"error": "Secret key must be 32 hex characters."}, status=400)
            secret = bytes.fromhex(raw_secret)
        else:
            secret = secrets.token_bytes(16)
    else:
        return web.json_response({"error": "Channel type must be public, private or hashtag."}, status=400)

    if any(
        str(entry.get("name", "")).casefold() == name.casefold()
        for entry in app_state["channels"].values()
    ):
        return web.json_response({"error": f"A channel named {name} already exists."}, status=409)

    try:
        used = {int(entry["channel_idx"]) for entry in app_state["channels"].values()}
        commands = meshcore_instance.commands
        index = None
        for candidate in range(max_channels):
            if candidate in used:
                continue
            # The scan hides duplicate entries, so confirm the slot is really empty.
            async with paced_hardware_lock():
                try:
                    existing = await asyncio.wait_for(commands.get_channel(candidate), timeout=3.0)
                except asyncio.TimeoutError:
                    existing = None
            payload = existing.payload if existing is not None and existing.type != EventType.ERROR else None
            if not payload or not str(payload.get("channel_name", "")).strip("\x00 "):
                index = candidate
                break
        if index is None:
            return web.json_response({"error": "No free channel slot on the device."}, status=409)
        async with paced_hardware_lock():
            result = await commands.set_channel(index, name, secret)
        if result.type == EventType.ERROR:
            return web.json_response({"error": f"Device rejected channel: {result.payload}"}, status=502)
    except Exception as error:
        return web.json_response({"error": f"Could not add channel: {error}"}, status=500)

    app_state["channels"][str(index)] = {
        "name": name,
        "channel_idx": index,
        "is_private": is_private_mesh_channel(name, secret),
    }
    log_to_dash(f"Added {kind} channel {name} at slot {index}")
    response = {"ok": True, "name": name, "index": index}
    if kind == "private":
        response["secret"] = secret.hex()
    return web.json_response(response)


async def add_contact_handler(request):
    data = await read_json_object(request)
    if data is None:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)

    max_contacts = app_state["limits"]["max_contacts"]
    count = len(app_state["contacts"])
    if max_contacts and count >= max_contacts:
        return web.json_response({"error": f"Contact limit reached ({count}/{max_contacts})."}, status=409)

    commands = meshcore_instance.commands
    card = str(data.get("card", "")).strip()
    try:
        if card:
            card_hex = re.sub(r"^meshcore://", "", card, flags=re.IGNORECASE).strip()
            if not re.fullmatch(r"(?:[0-9a-fA-F]{2})+", card_hex):
                return web.json_response({"error": "Paste a meshcore:// contact link or its hex data."}, status=400)
            async with paced_hardware_lock():
                result = await commands.import_contact(bytes.fromhex(card_hex))
        else:
            public_key = str(data.get("public_key", "")).strip().lower()
            name = str(data.get("name", "")).strip()
            _nt_raw = str(data.get("node_type", "repeater")).strip().lower()
            node_type = CONTACT_ADD_TYPES.get(_nt_raw) or {"user": 1, "1": 1, "2": 2, "3": 3, "4": 4}.get(_nt_raw)
            if not HEX_KEY_PATTERN.fullmatch(public_key):
                return web.json_response({"error": "Public key must be 64 hex characters."}, status=400)
            if not name or len(name.encode("utf-8")) > 31:
                return web.json_response({"error": "Enter a name up to 31 bytes."}, status=400)
            if node_type is None:
                return web.json_response({"error": "Unknown node type."}, status=400)
            if any(
                str((entry.get("contact", entry) if isinstance(entry, dict) else {}).get("public_key", key)).lower()
                == public_key
                for key, entry in app_state["contacts"].items()
            ):
                return web.json_response({"error": "That node is already in your contacts."}, status=409)
            try:
                latitude = float(data.get("latitude") or 0)
                longitude = float(data.get("longitude") or 0)
            except (TypeError, ValueError):
                return web.json_response({"error": "Latitude and longitude must be numbers."}, status=400)
            if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                return web.json_response({"error": "Latitude or longitude is out of range."}, status=400)
            contact = {
                "public_key": public_key,
                "type": node_type,
                "flags": 0,
                "out_path_len": -1,
                "out_path": "",
                "out_path_hash_mode": 0,
                "adv_name": name,
                "last_advert": int(time.time()),
                "adv_lat": latitude,
                "adv_lon": longitude,
            }
            async with paced_hardware_lock():
                result = await commands.add_contact(contact)
        if result.type == EventType.ERROR:
            return web.json_response({"error": f"Device rejected contact: {result.payload}"}, status=502)
    except Exception as error:
        return web.json_response({"error": f"Could not add contact: {error}"}, status=500)

    log_to_dash("Contact added from dashboard")
    await refresh_contacts()
    return web.json_response({"ok": True})


def contact_public_key(entry, fallback=""):
    contact = entry.get("contact", entry) if isinstance(entry, dict) else {}
    return str(contact.get("public_key") or fallback)


cli_reply_waiters = {}


def find_contact_entry(target):
    target = str(target).strip()
    entry = app_state["contacts"].get(target)
    if entry is None:
        entry = next(
            (
                value for value in app_state["contacts"].values()
                if contact_public_key(value).lower().startswith(target.lower())
            ),
            None,
        ) if target else None
    if entry is None:
        return None, None
    contact = entry.get("contact", entry) if isinstance(entry, dict) else None
    if not isinstance(contact, dict) or not contact.get("public_key"):
        return None, None
    return entry, contact


async def ping_contact_handler(request):
    data = await read_json_object(request)
    if data is None:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)
    entry, contact = find_contact_entry(data.get("target", ""))
    if contact is None:
        return web.json_response({"error": "Peer is not in the contact list"}, status=404)
    if int(contact.get("type") or 0) != 2:
        return web.json_response({"error": "Ping is only available for repeaters"}, status=400)
    request_status = getattr(meshcore_instance.commands, "req_status_sync", None)
    if request_status is None:
        return web.json_response({"error": "This MeshCore version cannot ping repeaters"}, status=501)
    started = time.monotonic()
    try:
        async with paced_hardware_lock():
            status = await asyncio.wait_for(request_status(contact, min_timeout=8), timeout=25)
    except asyncio.TimeoutError:
        status = None
    except Exception as error:
        log_to_dash(f"Ping failed for {display_name(data.get('target'), entry)}: {error}")
        return web.json_response({"error": "Ping failed"}, status=502)
    if not status:
        return web.json_response({"ok": False, "error": "No reply from repeater (timed out)"})
    rtt_ms = int((time.monotonic() - started) * 1000)
    log_to_dash(f"Ping to {display_name(data.get('target'), entry)}: {rtt_ms} ms")
    return web.json_response({
        "ok": True,
        "rtt_ms": rtt_ms,
        "hops": contact.get("out_path_len"),
        "uptime": status.get("uptime") if isinstance(status, dict) else None,
        "battery_mv": status.get("bat") if isinstance(status, dict) else None,
    })


async def trace_contact_handler(request):
    import random
    data = await read_json_object(request)
    if data is None:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)
    entry, contact = find_contact_entry(data.get("target", ""))
    if contact is None:
        return web.json_response({"error": "Peer is not in the contact list"}, status=404)
    if int(contact.get("type") or 0) != 2:
        return web.json_response({"error": "Trace Path is only available for repeaters"}, status=400)

    send_trace = getattr(meshcore_instance.commands, "send_trace", None)
    if send_trace is None:
        return web.json_response({"error": "This MeshCore version does not support Trace Path"}, status=501)

    target_pk = str(contact.get("public_key") or data.get("target") or "").replace(" ", "").lower()
    target_hash = target_pk[:2]
    out_path = str(contact.get("out_path") or "").strip().lower()
    out_len = int(contact.get("out_path_len") or 0)

    hops = []
    if out_len > 0 and out_path:
        raw_hex = out_path.replace(",", "").replace(" ", "")
        step = max(2, len(raw_hex) // out_len) if len(raw_hex) >= out_len * 2 else 2
        hops = [raw_hex[i:i+step] for i in range(0, min(len(raw_hex), out_len * step), step)]
    if target_hash and (not hops or hops[-1][:2] != target_hash):
        hops.append(target_hash)
    trace_path = ",".join(hops) if hops else target_hash

    tag = random.randint(1, 0x7FFFFFFF)
    started = time.monotonic()
    trace_ev = None
    try:
        async with paced_hardware_lock():
            wait_task = asyncio.create_task(
                meshcore_instance.wait_for_event(EventType.TRACE_DATA, attribute_filters={"tag": tag}, timeout=16)
            )
            await asyncio.sleep(0.05)
            res = await asyncio.wait_for(send_trace(tag=tag, path=trace_path), timeout=10)
            if getattr(res, "type", None) == EventType.ERROR:
                wait_task.cancel()
                return web.json_response({"ok": False, "error": f"Radio rejected trace: {getattr(res, 'payload', res)}"})
            trace_ev = await wait_task
    except asyncio.TimeoutError:
        trace_ev = None
    except Exception as error:
        log_to_dash(f"Trace failed for {display_name(data.get('target'), entry)}: {error}")
        return web.json_response({"ok": False, "error": f"Trace failed: {error}"})

    if not trace_ev:
        return web.json_response({"ok": False, "error": f"No trace reply from {display_name(data.get('target'), entry)} (timed out)"})

    rtt_ms = int((time.monotonic() - started) * 1000)
    payload = getattr(trace_ev, "payload", None) or {}
    path_items = payload.get("path") or []
    parts = []
    for item in path_items:
        if isinstance(item, dict):
            h = str(item.get("hash") or "").upper()
            snr = item.get("snr")
            matched_name = h
            for c_entry in app_state.get("contacts", {}).values():
                c_obj = c_entry.get("contact", c_entry) if isinstance(c_entry, dict) else {}
                c_pk = str(c_obj.get("public_key") or "").upper()
                if h and c_pk.startswith(h):
                    matched_name = f"{c_obj.get('name') or h} ({h})"
                    break
            if snr is not None:
                parts.append(f"{matched_name} [{snr:+.1f} dB]")
            else:
                parts.append(matched_name)
    route_str = " -> ".join(parts) if parts else trace_path.upper()
    summary = f"{route_str} ({rtt_ms} ms)"
    log_to_dash(f"Trace Path to {display_name(data.get('target'), entry)}: {summary}")
    return web.json_response({"ok": True, "rtt_ms": rtt_ms, "summary": summary, "path": path_items})



FNB58_MAC = os.environ.get("FNB58_MAC", "98:DA:10:02:CC:0A").strip()
FNB58_BANK_WH = 154.0
FNB58_STATE_FILE = Path(__file__).resolve().parent / "fnb58_energy.json"
fnb58_state = {
    "connected": False, "voltage_v": None, "current_a": None, "power_w": None, "temp_c": None,
    "bank_pct": 21.0, "bank_remaining_wh": round(FNB58_BANK_WH * 0.21, 4), "bank_wh": FNB58_BANK_WH,
    "daily_wh": 0.0, "daily_mah": 0.0, "total_wh": 0.0, "total_mah": 0.0,
    "day_key": time.strftime("%Y-%m-%d"), "last_ts": 0.0, "error": "",
}

def _load_fnb58_energy():
    try:
        if FNB58_STATE_FILE.exists():
            saved = json.loads(FNB58_STATE_FILE.read_text(encoding="utf-8"))
            today = time.strftime("%Y-%m-%d")
            fnb58_state["total_wh"] = float(saved.get("total_wh") or 0.0)
            fnb58_state["total_mah"] = float(saved.get("total_mah") or 0.0)
            if "bank_remaining_wh" in saved:
                rem = max(0.0, min(FNB58_BANK_WH, float(saved["bank_remaining_wh"])))
                fnb58_state["bank_remaining_wh"] = rem
                fnb58_state["bank_pct"] = round((rem / FNB58_BANK_WH) * 100.0, 1)
            if saved.get("day_key") == today:
                fnb58_state["daily_wh"] = float(saved.get("daily_wh") or 0.0)
                fnb58_state["daily_mah"] = float(saved.get("daily_mah") or 0.0)
            fnb58_state["day_key"] = today
            fnb58_state["bank_wh"] = FNB58_BANK_WH
    except Exception:
        pass

def _save_fnb58_energy():
    try:
        FNB58_STATE_FILE.write_text(json.dumps({
            "day_key": fnb58_state["day_key"],
            "bank_remaining_wh": round(fnb58_state["bank_remaining_wh"], 5),
            "bank_pct": round(fnb58_state["bank_pct"], 2),
            "daily_wh": round(fnb58_state["daily_wh"], 5),
            "daily_mah": round(fnb58_state["daily_mah"], 3),
            "total_wh": round(fnb58_state["total_wh"], 5),
            "total_mah": round(fnb58_state["total_mah"], 3),
        }), encoding="utf-8")
    except Exception:
        pass

FNB58_HISTORY_FILE = Path(__file__).resolve().parent / "fnb58_history.json"
_fnb58_last_sample_bucket = -1

def _load_fnb58_history():
    try:
        if FNB58_HISTORY_FILE.exists():
            raw = json.loads(FNB58_HISTORY_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("days", {})
                raw.setdefault("samples", [])
                return raw
    except Exception:
        pass
    return {"days": {}, "samples": []}

def _save_fnb58_history(hist):
    try:
        FNB58_HISTORY_FILE.write_text(json.dumps(hist), encoding="utf-8")
    except Exception:
        pass

def _record_fnb58_sample(now_ts, power_w, daily_wh, bank_pct, force_day=None):
    global _fnb58_last_sample_bucket
    bucket = int(now_ts // 900)
    day_str = force_day or time.strftime("%Y-%m-%d", time.localtime(now_ts))
    hist = _load_fnb58_history()
    days = hist["days"]
    days[day_str] = {
        "date": day_str,
        "daily_wh": round(float(daily_wh), 4),
        "daily_mah": round(float(fnb58_state.get("daily_mah") or 0.0), 2),
        "end_pct": round(float(bank_pct), 1),
    }
    for old_k in sorted(days.keys())[:-400]:
        days.pop(old_k, None)
    if bucket != _fnb58_last_sample_bucket:
        _fnb58_last_sample_bucket = bucket
        hist["samples"].append({
            "ts": int(now_ts),
            "day": day_str,
            "w": round(float(power_w), 3),
            "wh": round(float(daily_wh), 4),
            "pct": round(float(bank_pct), 1),
        })
        cutoff = int(now_ts) - (14 * 86400)
        hist["samples"] = [s for s in hist["samples"] if s.get("ts", 0) >= cutoff]
    _save_fnb58_history(hist)


_load_fnb58_energy()

def _parse_fnb58_data(raw: bytes):
    idx = 0
    res = {}
    while idx + 4 <= len(raw):
        if raw[idx] != 0xAA:
            idx += 1
            continue
        ptype = raw[idx + 1]
        plen = raw[idx + 2]
        end = idx + 3 + plen + 1
        if end > len(raw):
            break
        payload = raw[idx + 3 : idx + 3 + plen]
        if ptype == 0x04 and plen >= 12:
            v = int.from_bytes(payload[0:4], "little") / 10000.0
            a = int.from_bytes(payload[4:8], "little") / 10000.0
            w = int.from_bytes(payload[8:12], "little") / 10000.0
            if 0.0 <= v <= 35.0 and 0.0 <= a <= 15.0:
                if w <= 0.0:
                    w = v * a
                res["v"] = v
                res["a"] = a
                res["w"] = w
        elif ptype == 0x05 and plen >= 7:
            tc = int.from_bytes(payload[5:7], "little", signed=True) / 10.0
            if -20.0 <= tc <= 120.0:
                res["temp_c"] = tc
        idx = end
    return res

async def fnb58_ble_worker():
    try:
        from bleak import BleakScanner, BleakClient
    except Exception as imp_err:
        fnb58_state["error"] = f"bleak unavailable: {imp_err}"
        return
    WRITE_UUID = "0000ffe9-0000-1000-8000-00805f9b34fb"
    NOTIFY_UUID = "0000ffe4-0000-1000-8000-00805f9b34fb"
    last_save = time.time()

    def on_notify(_sender, data: bytearray):
        nonlocal last_save
        readings = _parse_fnb58_data(bytes(data))
        if "temp_c" in readings:
            fnb58_state["temp_c"] = round(readings["temp_c"], 1)
        if "v" in readings and "a" in readings and "w" in readings:
            v = readings["v"]
            a = readings["a"]
            w = readings["w"]
            now = time.time()
            today = time.strftime("%Y-%m-%d")
            if fnb58_state["day_key"] != today:
                _record_fnb58_sample(
                    now - 1,
                    fnb58_state.get("power_w") or w,
                    fnb58_state["daily_wh"],
                    fnb58_state["bank_pct"],
                    force_day=fnb58_state["day_key"],
                )
                fnb58_state["day_key"] = today
                fnb58_state["daily_wh"] = 0.0
                fnb58_state["daily_mah"] = 0.0
            prev_ts = fnb58_state["last_ts"]
            if prev_ts > 0 and 0 < (now - prev_ts) < 10.0:
                dt_h = (now - prev_ts) / 3600.0
                d_wh = w * dt_h
                fnb58_state["daily_wh"] += d_wh
                fnb58_state["total_wh"] += d_wh
                fnb58_state["daily_mah"] += (a * 1000.0) * dt_h
                fnb58_state["total_mah"] += (a * 1000.0) * dt_h
                rem = max(0.0, fnb58_state["bank_remaining_wh"] - d_wh)
                fnb58_state["bank_remaining_wh"] = rem
                fnb58_state["bank_pct"] = round((rem / FNB58_BANK_WH) * 100.0, 2)
            fnb58_state["last_ts"] = now
            fnb58_state["voltage_v"] = round(v, 3)
            fnb58_state["current_a"] = round(a, 3)
            fnb58_state["power_w"] = round(w, 2)
            if now - last_save >= 10.0:
                _save_fnb58_energy()
                _record_fnb58_sample(now, w, fnb58_state["daily_wh"], fnb58_state["bank_pct"])
                last_save = now

    while True:
        try:
            dev = None
            try:
                dev = await asyncio.wait_for(
                    BleakScanner.find_device_by_address(FNB58_MAC, timeout=6.0),
                    timeout=8.0,
                )
            except Exception:
                dev = None
            target = dev if dev is not None else FNB58_MAC
            async with BleakClient(target, timeout=12.0) as client:
                fnb58_state["connected"] = True
                fnb58_state["error"] = ""
                fnb58_state["last_ts"] = time.time()
                await client.start_notify(NOTIFY_UUID, on_notify)
                await client.write_gatt_char(WRITE_UUID, bytes([0xAA, 0x81, 0x00, 0xF4]), response=False)
                await asyncio.sleep(0.15)
                await client.write_gatt_char(WRITE_UUID, bytes([0xAA, 0x82, 0x00, 0xA7]), response=False)
                while client.is_connected:
                    await asyncio.sleep(1.0)
                    if time.time() - float(fnb58_state.get("last_ts") or 0) > 15.0:
                        raise TimeoutError("FNB58 notification stream stalled")
                    await client.write_gatt_char(WRITE_UUID, bytes([0xAA, 0x83, 0x00, 0x9E]), response=False)
        except Exception as err:
            fnb58_state["connected"] = False
            fnb58_state["error"] = str(err)
            fnb58_state["last_ts"] = 0.0
            _save_fnb58_energy()
            try:
                subprocess.run(["bluetoothctl", "disconnect", FNB58_MAC], capture_output=True, timeout=4)
            except Exception:
                pass
            await asyncio.sleep(30.0)

async def fnb58_history_handler(request):
    today = time.strftime("%Y-%m-%d")
    hist = _load_fnb58_history()
    days_map = dict(hist.get("days") or {})
    if fnb58_state.get("day_key") == today:
        days_map[today] = {
            "date": today,
            "daily_wh": round(float(fnb58_state.get("daily_wh") or 0.0), 4),
            "daily_mah": round(float(fnb58_state.get("daily_mah") or 0.0), 2),
            "end_pct": round(float(fnb58_state.get("bank_pct") or 0.0), 1),
        }
    day_list = []
    now_sec = time.time()
    for offset in range(6, -1, -1):
        d_str = time.strftime("%Y-%m-%d", time.localtime(now_sec - offset * 86400))
        entry = days_map.get(d_str) or {"date": d_str, "daily_wh": 0.0, "daily_mah": 0.0, "end_pct": None}
        day_list.append(entry)
    cutoff_14d = int(now_sec) - (14 * 86400)
    samples = [s for s in (hist.get("samples") or []) if s.get("ts", 0) >= cutoff_14d]
    return web.json_response({
        "days": day_list,
        "all_days": days_map,
        "samples": samples,
        "live": {
            "connected": bool(fnb58_state.get("connected")),
            "power_w": fnb58_state.get("power_w", 0.0),
            "voltage_v": fnb58_state.get("voltage_v", 0.0),
            "current_a": fnb58_state.get("current_a", 0.0),
            "daily_wh": round(float(fnb58_state.get("daily_wh") or 0.0), 3),
            "total_wh": round(float(fnb58_state.get("total_wh") or 0.0), 3),
            "bank_pct": round(float(fnb58_state.get("bank_pct") or 0.0), 1),
            "bank_wh": FNB58_BANK_WH,
        },
    })

async def fnb58_handler(request):
    today = time.strftime("%Y-%m-%d")
    if fnb58_state["day_key"] != today:
        fnb58_state["day_key"] = today
        fnb58_state["daily_wh"] = 0.0
        fnb58_state["daily_mah"] = 0.0
        _save_fnb58_energy()
    return web.json_response(fnb58_state)

async def fnb58_calibrate_handler(request):
    data = await read_json_object(request) or {}
    pct = max(0.0, min(100.0, float(data.get("pct", 100.0))))
    fnb58_state["bank_pct"] = round(pct, 1)
    fnb58_state["bank_remaining_wh"] = round(FNB58_BANK_WH * (pct / 100.0), 4)
    fnb58_state["bank_wh"] = FNB58_BANK_WH
    _save_fnb58_energy()
    return web.json_response(fnb58_state)


# --- CoolLEDUX 96x16 BLE LED Banner Integration (01:00:00:EB:CB:78) ---
LED_BANNER_FILE = Path(__file__).resolve().parent / "led_banner.json"
COOLLEDUX_UPLOADER = str(Path(__file__).resolve().parent / "tools" / "coolledux-upload.py") if (Path(__file__).resolve().parent / "tools" / "coolledux-upload.py").exists() else "/opt/coolledux-uploader/coolledux-upload.py"
led_banner_cfg = {
    "address": os.environ.get("COOLLEDUX_MAC", "01:00:00:EB:CB:78").strip(),
    "mode": "notifications", # off | adverts | notifications | both
    "notify_dms": True,
    "notify_channels": True,
    "color": "cyan",         # cyan | green | yellow | magenta | red | white
    "speed": 0.45,
    "last_sent": "",
    "last_status": "",
}
_led_queue: list[tuple[str, str, str]] = []
_led_lock = threading.Lock()

def _load_led_cfg():
    try:
        if LED_BANNER_FILE.exists():
            saved = json.loads(LED_BANNER_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                led_banner_cfg.update({k: v for k, v in saved.items() if k in led_banner_cfg})
    except Exception:
        pass

def _save_led_cfg():
    try:
        LED_BANNER_FILE.write_text(json.dumps({
            k: led_banner_cfg[k] for k in ("address", "mode", "notify_dms", "notify_channels", "color", "speed")
        }), encoding="utf-8")
    except Exception:
        pass

_load_led_cfg()
if not LED_BANNER_FILE.exists():
    _save_led_cfg()

def queue_led_banner(text: str, kind: str = "custom", color_override: str | None = None, loop_forever: bool = False):
    _load_led_cfg()
    raw = str(text or "")
    if raw == "__BLANK__":
        with _led_lock:
            _led_queue.clear()
            _led_queue.append(("__BLANK__", "blank", "cyan", False))
        return
    clean = " ".join(raw.split()).strip()
    if not clean:
        return
    mode = str(led_banner_cfg.get("mode") or "off").lower()
    if kind != "custom":
        if mode == "off":
            return
        if kind == "advert" and mode not in ("adverts", "both"):
            return
        if kind == "dm" and (mode not in ("notifications", "both") or not led_banner_cfg.get("notify_dms", True)):
            return
        if kind == "channel" and (mode not in ("notifications", "both") or not led_banner_cfg.get("notify_channels", True)):
            return
    if color_override:
        color = color_override
    elif kind == "channel":
        color = "blue"
    else:
        color = str(led_banner_cfg.get("color") or "cyan")
    with _led_lock:
        if len(_led_queue) >= 6:
            _led_queue.pop(0)
        _led_queue.append((clean[:120], kind, color, bool(loop_forever)))

def _tokenize_led_text(text: str, default_color: tuple[int, int, int] = (248, 250, 252)):
    s = text.strip()
    tokens = []
    # 1. Channel prefix: [#channel] or [#0] -> Blue (59, 130, 246)
    ch_match = re.match(r"^(\[[^\]]+\])\s*", s)
    if ch_match:
        tokens.append((ch_match.group(1), (59, 130, 246)))
        s = s[ch_match.end():]

    # 2. Sender name: [Sender]: or Sender: -> Red (248, 113, 113)
    sender_match = re.match(r"^(?:(\[[^\]]+\]:?)|([^:\r\n]{1,35}:))\s*", s)
    if sender_match:
        tokens.append((sender_match.group(0).strip(), (248, 113, 113)))
        s = s[sender_match.end():]

    # 3. Message body: @mentions -> Purple (192, 132, 252), other words -> default_color (White)
    mention_re = re.compile(r"(@\[[^\]]+\]|@[A-Za-z0-9_-]+)")
    parts = mention_re.split(s)
    for part in parts:
        if not part:
            continue
        if mention_re.fullmatch(part):
            tokens.append((part, (192, 132, 252)))
        else:
            for w in part.split():
                tokens.append((w, default_color))
    return tokens

_LED_5X7_GLYPHS = {
    " ": ("000", "000", "000", "000", "000", "000", "000"),
    "!": ("1", "1", "1", "1", "1", "0", "1"),
    '"': ("101", "101", "000", "000", "000", "000", "000"),
    "#": ("01010", "11111", "01010", "01010", "11111", "01010", "00000"),
    "$": ("01110", "10100", "01110", "00101", "01110", "00100", "00000"),
    "%": ("11001", "11010", "00100", "01011", "10011", "00000", "00000"),
    "&": ("01100", "10010", "01100", "10101", "10010", "01101", "00000"),
    "'": ("1", "1", "0", "0", "0", "0", "0"),
    "(": ("01", "10", "10", "10", "10", "01", "00"),
    ")": ("10", "01", "01", "01", "01", "10", "00"),
    "*": ("00000", "10101", "01110", "10101", "00000", "00000", "00000"),
    "+": ("00000", "00100", "01110", "00100", "00000", "00000", "00000"),
    ",": ("00", "00", "00", "00", "01", "01", "10"),
    "-": ("0000", "0000", "1111", "0000", "0000", "0000", "0000"),
    ".": ("0", "0", "0", "0", "0", "1", "0"),
    "/": ("0001", "0010", "0010", "0100", "0100", "1000", "0000"),
    "0": ("01110", "10001", "10011", "10101", "11001", "01110", "00000"),
    "1": ("010", "110", "010", "010", "010", "111", "000"),
    "2": ("01110", "10001", "00010", "00100", "01000", "11111", "00000"),
    "3": ("11110", "00001", "01110", "00001", "00001", "11110", "00000"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00000"),
    "5": ("11111", "10000", "11110", "00001", "00001", "11110", "00000"),
    "6": ("01110", "10000", "11110", "10001", "10001", "01110", "00000"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "00000"),
    "8": ("01110", "10001", "01110", "10001", "10001", "01110", "00000"),
    "9": ("01110", "10001", "01111", "00001", "00001", "01110", "00000"),
    ":": ("0", "1", "0", "0", "1", "0", "0"),
    ";": ("00", "01", "00", "00", "01", "01", "10"),
    "<": ("001", "010", "100", "010", "001", "000", "000"),
    "=": ("0000", "0000", "1111", "0000", "1111", "0000", "0000"),
    ">": ("100", "010", "001", "010", "100", "000", "000"),
    "?": ("01110", "10001", "00010", "00100", "00000", "00100", "00000"),
    "@": ("01110", "10001", "10111", "10101", "10110", "01100", "00000"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "00000"),
    "B": ("11110", "10001", "11110", "10001", "10001", "11110", "00000"),
    "C": ("01110", "10001", "10000", "10000", "10001", "01110", "00000"),
    "D": ("11100", "10010", "10001", "10001", "10010", "11100", "00000"),
    "E": ("11111", "10000", "11110", "10000", "10000", "11111", "00000"),
    "F": ("11111", "10000", "11110", "10000", "10000", "10000", "00000"),
    "G": ("01110", "10000", "10111", "10001", "10001", "01111", "00000"),
    "H": ("10001", "10001", "11111", "10001", "10001", "10001", "00000"),
    "I": ("111", "010", "010", "010", "010", "111", "000"),
    "J": ("00111", "00010", "00010", "00010", "10010", "01100", "00000"),
    "K": ("10001", "10010", "11100", "10010", "10001", "10001", "00000"),
    "L": ("10000", "10000", "10000", "10000", "10000", "11111", "00000"),
    "M": ("10001", "11011", "10101", "10001", "10001", "10001", "00000"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "00000"),
    "O": ("01110", "10001", "10001", "10001", "10001", "01110", "00000"),
    "P": ("11110", "10001", "11110", "10000", "10000", "10000", "00000"),
    "Q": ("01110", "10001", "10001", "10101", "10010", "01101", "00000"),
    "R": ("11110", "10001", "11110", "10100", "10010", "10001", "00000"),
    "S": ("01111", "10000", "01110", "00001", "00001", "11110", "00000"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00000"),
    "U": ("10001", "10001", "10001", "10001", "10001", "01110", "00000"),
    "V": ("10001", "10001", "10001", "10001", "01010", "00100", "00000"),
    "W": ("10001", "10001", "10001", "10101", "11011", "10001", "00000"),
    "X": ("10001", "01010", "00100", "00100", "01010", "10001", "00000"),
    "Y": ("10001", "01010", "00100", "00100", "00100", "00100", "00000"),
    "Z": ("11111", "00010", "00100", "01000", "10000", "11111", "00000"),
    "[": ("11", "10", "10", "10", "10", "11", "00"),
    "\\": ("1000", "0100", "0100", "0010", "0010", "0001", "0000"),
    "]": ("11", "01", "01", "01", "01", "11", "00"),
    "^": ("00100", "01010", "10001", "00000", "00000", "00000", "00000"),
    "_": ("00000", "00000", "00000", "00000", "00000", "00000", "11111"),
    "`": ("10", "01", "00", "00", "00", "00", "00"),
    "a": ("00000", "01110", "00001", "01111", "10001", "01111", "00000"),
    "b": ("10000", "10000", "11110", "10001", "10001", "11110", "00000"),
    "c": ("0000", "0111", "1000", "1000", "1000", "0111", "0000"),
    "d": ("00001", "00001", "01111", "10001", "10001", "01111", "00000"),
    "e": ("00000", "01110", "10001", "11111", "10000", "01110", "00000"),
    "f": ("0011", "0100", "1110", "0100", "0100", "0100", "0000"),
    "g": ("00000", "01111", "10001", "10001", "01111", "00001", "01110"),
    "h": ("10000", "10000", "11110", "10001", "10001", "10001", "00000"),
    "i": ("1", "0", "1", "1", "1", "1", "0"),
    "j": ("001", "000", "001", "001", "001", "101", "010"),
    "k": ("1000", "1001", "1010", "1100", "1010", "1001", "0000"),
    "l": ("10", "10", "10", "10", "10", "01", "00"),
    "m": ("00000", "11010", "10101", "10101", "10001", "10001", "00000"),
    "n": ("0000", "1110", "1001", "1001", "1001", "1001", "0000"),
    "o": ("0000", "0110", "1001", "1001", "1001", "0110", "0000"),
    "p": ("00000", "11110", "10001", "10001", "11110", "10000", "10000"),
    "q": ("00000", "01111", "10001", "10001", "01111", "00001", "00001"),
    "r": ("0000", "1011", "1100", "1000", "1000", "1000", "0000"),
    "s": ("0000", "0111", "1000", "0110", "0001", "1110", "0000"),
    "t": ("010", "111", "010", "010", "010", "001", "000"),
    "u": ("0000", "1001", "1001", "1001", "1001", "0111", "0000"),
    "v": ("00000", "10001", "10001", "10001", "01010", "00100", "00000"),
    "w": ("00000", "10001", "10001", "10101", "10101", "01010", "00000"),
    "x": ("0000", "1001", "0110", "0110", "1001", "1001", "0000"),
    "y": ("00000", "10001", "10001", "10001", "01111", "00001", "01110"),
    "z": ("0000", "1111", "0010", "0100", "1000", "1111", "0000"),
    "{": ("001", "010", "110", "010", "010", "001", "000"),
    "|": ("1", "1", "1", "1", "1", "1", "0"),
    "}": ("100", "010", "011", "010", "010", "100", "000"),
    "~": ("00000", "01001", "10110", "00000", "00000", "00000", "00000"),
    "°": ("010", "101", "010", "000", "000", "000", "000"),
    "→": ("00000", "00100", "00010", "11111", "00010", "00100", "00000"),
    "←": ("00000", "00100", "01000", "11111", "01000", "00100", "00000"),
    "↑": ("00100", "01110", "10101", "00100", "00100", "00100", "00000"),
    "↓": ("00100", "00100", "00100", "10101", "01110", "00100", "00000"),
    "↔": ("00000", "01010", "10001", "11111", "10001", "01010", "00000"),
    "⇒": ("00000", "00100", "11110", "00001", "11110", "00100", "00000"),
    "·": ("000", "000", "000", "010", "000", "000", "000"),
    "±": ("00100", "01110", "00100", "00000", "01110", "00000", "00000"),
}

_LED_EMOJI_PALETTE = {
    "Y": (255, 220, 0),
    "R": (255, 0, 0),
    "B": (0, 64, 255),
    "G": (0, 255, 0),
    "C": (0, 255, 255),
    "W": (255, 255, 255),
    "O": (255, 80, 0),
    "P": (220, 0, 255),
}

_LED_COLOR_SPRITES = {
    "🤖": ("..C....", ".CCCCC.", "CWCCCWC", "CCCCCCC", "CWWWWWC", ".CCCCC.", "..C.C.."),
    "🛸": ("...C...", "..CCC..", ".WWWWW.", "CCCCCCC", ".P.P.P.", ".......", "......."),
    "📡": ("....CC.", "...C..C", "..C.CC.", ".C.....", "CCC....", "CCC....", "......."),
    "📻": (".....C.", "....C..", ".WWWWW.", "WCCWWGW", "WCCWWGW", "WWWWWWW", "......."),
    "📶": ("......G", ".....GG", "....GGG", "...GGGG", "..GGGGG", ".GGGGGG", "......."),
    "🔋": (".GGGGG.", "GGGGGGG", "GYYYYYG", "GGGGGGG", "GGGGGGG", "GGGGGGG", "......."),
    "🪫": (".RRRRR.", "R.....R", "R.....R", "R.....R", "RRRRRRR", "RRRRRRR", "......."),
    "🔌": (".W...W.", ".W...W.", "CCCCCCC", ".CCCCC.", "..CCC..", "...C...", "...C..."),
    "💻": (".CCCCC.", ".CWWWC.", ".CWWWC.", ".CCCCC.", "WWWWWWW", ".......", "......."),
    "🖥": (".CCCCC.", ".CBBBC.", ".CBBBC.", ".CCCCC.", "...W...", "..WWW..", "......."),
    "📱": ("..WWW..", "..WCCW.", "..WCCW.", "..WCCW.", "..WCCW.", "..WWW..", "......."),
    "🛰": ("W.....W", ".W.C.W.", "..CCC..", ".W.C.W.", "W.....W", ".......", "......."),
    "🧭": (".YYYYY.", "Y..R..Y", "Y.WRW.Y", "Y..B..Y", ".YYYYY.", ".......", "......."),
    "🗺": (".G.B.G.", "GGBBBGG", "GGBBBGG", "GGBBBGG", ".G.B.G.", ".......", "......."),
    "📍": ("..RRR..", ".RRRRR.", ".RRWRR.", ".RRRRR.", "..RRR..", "...R...", "...R..."),
    "📌": ("..RRR..", ".RRRRR.", "..RRR..", "...W...", "...W...", "...W...", "......."),
    "🏠": ("...R...", "..RRR..", ".RRRRR.", "RRRRRRR", ".WWCWW.", ".WWCWW.", ".WWWWW."),
    "🏡": ("...R...", "..RRR..", ".RRRRR.", "RRRRRRR", "GWWCWW.", "GWWCWW.", "GWWWWW."),
    "🏢": (".CCCCC.", ".CWCWC.", ".CCCCC.", ".CWCWC.", ".CCCCC.", ".CCWCC.", ".CCWCC."),
    "🏔": ("...W...", "..WWW..", ".WWCWW.", "WCCCCWC", "CCCCCCC", ".......", "......."),
    "⛰": ("...G...", "..GGG..", ".GGGGG.", "GGGGGGG", "GGGGGGG", ".......", "......."),
    "🌲": ("...G...", "..GGG..", ".GGGGG.", "..GGG..", ".GGGGG.", "...O...", "...O..."),
    "🚗": ("..RRR..", ".RRRRR.", "RRRRRRR", "RWRRRWR", ".W...W.", ".......", "......."),
    "🚙": ("..BBB..", ".BBBBB.", "BBBBBBB", "BWBBBWB", ".W...W.", ".......", "......."),
    "🚚": ("WWWW...", "WWWW.RR", "WWWWWRR", "WWWWWRR", ".W..W..", ".......", "......."),
    "🚲": ("....CC.", "...C...", ".WW.WW.", "W.WCW.W", ".WW.WW.", ".......", "......."),
    "✈": ("...W...", "...W...", "WWWWWWW", "...W...", "..WWW..", ".......", "......."),
    "🚁": ("..CCCCC", "...C...", ".RRRRR.", "RRRRRRR", "..W.W..", ".......", "......."),
    "⛵": ("...W...", "...WW..", "...WWW.", "...WWWW", "RRRRRRR", ".RRRRR.", "......."),
    "🚀": ("...W...", "..WRW..", "..WWW..", ".WCCCW.", ".WWWWW.", "R.O.O.R", "..Y.Y.."),
    "☀": ("Y..Y..Y", ".YYYYY.", "YYYYYYY", ".YYYYY.", "Y..Y..Y", ".......", "......."),
    "🌤": ("Y.Y....", ".YYY...", "YYWWWW.", ".WWWWWW", "WWWWWWW", ".......", "......."),
    "⛅": ("..YYY..", ".YYYYY.", "YYWWWW.", ".WWWWWW", "WWWWWWW", ".......", "......."),
    "🌥": ("Y.Y....", ".YYY...", "WWWWWW.", "WWWWWWW", "WWWWWWW", ".......", "......."),
    "🌦": ("Y.Y....", ".YYY...", "YYWWWW.", ".WWWWWW", ".C.C.C.", "C.C.C..", "......."),
    "☁": (".......", "..WWW..", ".WWWWW.", "WWWWWWW", "WWWWWWW", ".......", "......."),
    "🌧": ("..WWW..", ".WWWWW.", "WWWWWWW", ".C.C.C.", "C.C.C..", ".......", "......."),
    "⛈": ("..WWW..", ".WWWWW.", "WWWWWWW", "..YY...", ".YYY...", "..Y.C..", ".Y....."),
    "🌩": ("..WWW..", ".WWWWW.", "WWWWWWW", "..YY...", ".YYY...", "..YY...", ".Y....."),
    "🌨": ("..WWW..", ".WWWWW.", "WWWWWWW", ".W.W.W.", "W.W.W..", ".......", "......."),
    "❄": ("C..C..C", ".C.C.C.", "..CCC..", "CCCCCCC", "..CCC..", ".C.C.C.", "C..C..C"),
    "☃": ("..WWW..", ".W.W.W.", "..WWW..", ".WWWWW.", "WWWWWWW", ".WWWWW.", "......."),
    "🌫": (".......", ".CCCCC.", ".......", "CCCCC..", ".......", ".CCCCC.", "......."),
    "🌪": ("CCCCCCC", ".CCCCC.", "..CCC..", "...C...", "..CC...", "...C...", "......."),
    "🌈": (".RRRRR.", "ROOOOOR", "ROYGYOR", "ROYBYOR", ".......", ".......", "......."),
    "🌙": ("..YYY..", ".YYYY..", "YYYY...", "YYYY...", "YYYY...", ".YYYY..", "..YYY.."),
    "⭐": ("...Y...", "...Y...", "YYYYYYY", ".YYYYY.", ".YY.YY.", "Y.....Y", "......."),
    "🌟": ("...Y...", "Y..Y..Y", ".YYYYY.", "YYYYYYY", ".YYYYY.", "Y.Y.Y.Y", "......."),
    "💨": ("..CCC..", ".....C.", ".CCCCC.", "......C", "...CCC.", ".......", "......."),
    "💧": ("...C...", "..CCC..", ".CCCCC.", "CCCCCCC", "CCCCCCC", ".CCCCC.", "..CCC.."),
    "💦": ("..C..C.", ".CC.CC.", "CCC.CC.", ".C.....", ".......", ".......", "......."),
    "🌡": ("..WWW..", "..WRW..", "..WRW..", "..WRW..", ".WRRRW.", ".RRRRR.", "..RRR.."),
    "📊": (".....G.", "...R.G.", ".B.R.G.", ".B.R.G.", ".B.R.G.", "WWWWWWW", "......."),
    "📈": ("......G", ".....GG", "...G.G.", "..G.G..", ".G.....", "WWWWWWW", "......."),
    "📉": (".R.....", "..R.R..", "...R.R.", ".....RR", "......R", "WWWWWWW", "......."),
    "👁": (".......", "..WWW..", ".WBBBW.", "WBBWBBW", ".WBBBW.", "..WWW..", "......."),
    "🕒": (".WWWWW.", "W..C..W", "W..C..W", "W..CC.W", "W.....W", ".WWWWW.", "......."),
    "✅": ("......G", ".....GG", "G...GG.", "GG.GG..", ".GGG...", "..G....", "......."),
    "✔": ("......G", ".....GG", "G...GG.", "GG.GG..", ".GGG...", "..G....", "......."),
    "❌": ("R.....R", ".R...R.", "..R.R..", "...R...", "..R.R..", ".R...R.", "R.....R"),
    "✖": ("R.....R", ".R...R.", "..R.R..", "...R...", "..R.R..", ".R...R.", "R.....R"),
    "⚠": ("...Y...", "..YYY..", "..Y.Y..", ".YYYYY.", ".YY.YY.", "YYYYYYY", "......."),
    "🚨": ("...R...", "..RRR..", ".RRRRR.", "RRRRRRR", "WWWWWWW", ".......", "......."),
    "🛑": (".RRRRR.", "RRRRRRR", "RWWWWWR", "RRRRRRR", ".RRRRR.", ".......", "......."),
    "🔒": ("..YYY..", ".Y...Y.", ".YYYYY.", ".YYWYY.", ".YYYYY.", ".YYYYY.", "......."),
    "🔓": ("..YYY..", ".Y...Y.", ".....Y.", ".YYYYY.", ".YYWYY.", ".YYYYY.", "......."),
    "🔑": (".YY....", "Y..Y...", ".YY....", "..Y....", "..YY...", "..Y....", "..YY..."),
    "🔧": ("....WW.", "...WWW.", "..WW...", ".WW....", "WW.....", "W......", "......."),
    "⚙": ("..W.W..", ".WWWWW.", "WW.C.WW", ".WWWWW.", "..W.W..", ".......", "......."),
    "💡": ("..YYY..", ".YYYYY.", ".YYYYY.", "..YYY..", "..WWW..", "...W...", "......."),
    "🔔": ("...Y...", "..YYY..", "..YYY..", ".YYYYY.", "YYYYYYY", "...Y...", "......."),
    "📣": (".....RR", "...RRRR", ".RRRRRR", "WRRRRRR", ".RRRRRR", "...R...", "..R...."),
    "💬": (".WWWWW.", "WWWWWWW", "W.W.W.W", "WWWWWWW", ".WWWWW.", "..WW...", ".W....."),
    "🔥": ("...R...", "..ROR..", ".ROOOR.", "ROOYYOR", "ROYYYOR", ".ROOOR.", "..RRR.."),
    "⚡": ("...YY..", "..YY...", ".YYYY..", "...YY..", "..YY...", ".Y.....", "......."),
    "💥": ("Y..R..Y", ".YOROY.", "RORWROR", ".YOROY.", "Y..R..Y", ".......", "......."),
    "❤": (".RR.RR.", "RRRRRRR", "RRRRRRR", ".RRRRR.", "..RRR..", "...R...", "......."),
    "🧡": (".OO.OO.", "OOOOOOO", "OOOOOOO", ".OOOOO.", "..OOO..", "...O...", "......."),
    "💛": (".YY.YY.", "YYYYYYY", "YYYYYYY", ".YYYYY.", "..YYY..", "...Y...", "......."),
    "💚": (".GG.GG.", "GGGGGGG", "GGGGGGG", ".GGGGG.", "..GGG..", "...G...", "......."),
    "💙": (".BB.BB.", "BBBBBBB", "BBBBBBB", ".BBBBB.", "..BBB..", "...B...", "......."),
    "💜": (".PP.PP.", "PPPPPPP", "PPPPPPP", ".PPPPP.", "..PPP..", "...P...", "......."),
    "👍": ("...C...", "...CC..", ".CCCCC.", "WCCCCC.", "WCCCCC.", "WCCCCC.", ".CCCCC."),
    "👎": (".CCCCC.", "WCCCCC.", "WCCCCC.", "WCCCCC.", ".CCCCC.", "...CC..", "...C..."),
    "👋": ("..Y.Y..", ".YYYYY.", "YYYYYYY", "YYYYYYY", ".YYYYY.", "..YYY..", "......."),
    "🙌": ("Y.....Y", "YY...YY", ".Y...Y.", ".YYYYY.", ".YYYYY.", ".......", "......."),
    "👏": ("..Y.Y..", ".YYYYY.", "YYYYYYY", ".YYYYY.", "..YYY..", ".......", "......."),
    "🎉": ("Y....R.", ".Y..C..", "..OO...", ".OOOO..", "OOOOO..", "OOOO...", "......."),
    "🎯": (".RRRRR.", "RWWWWWR", "RWRRRWR", "RWWWWWR", ".RRRRR.", ".......", "......."),
    "😀": (".YYYYY.", "YYYYYYY", "YY.Y.YY", "YYYYYYY", "Y.YYY.Y", "YY...YY", ".YYYYY."),
    "😄": (".YYYYY.", "YYYYYYY", "YY.Y.YY", "YYYYYYY", "YWWWWWY", "YYWWWYY", ".YYYYY."),
    "😂": (".YYYYY.", "YYYYYYY", "C.Y.Y.C", "YYYYYYY", "YWWWWWY", "YYWWWYY", ".YYYYY."),
    "😎": (".YYYYY.", "YYYYYYY", ".......", "Y..Y..Y", "YYYYYYY", "YY...YY", ".YYYYY."),
    "🤔": (".YYYYY.", "YYYYYYY", "YY.Y.YY", "YYYYYYY", "YY.YY.Y", "..YYY..", "..YY..."),
    "🥳": ("...P...", "..CPC..", ".YYYYY.", "YY.Y.YY", "YYYYYYY", "YY...YY", ".YYYYY."),
    "👀": (".WW.WW.", "WBBWBBW", "WBBWBBW", ".WW.WW.", ".......", ".......", "......."),
    "💀": (".WWWWW.", "WWWWWWW", "W.WWW.W", "WWWWWWW", ".WWWWW.", "..W.W..", "......."),
    "👽": ("..GGG..", ".GGGGG.", "G.GGG.G", "GGGGGGG", ".GGGGG.", "..GGG..", "......."),
    "🐱": ("Y.....Y", "YY...YY", "YYYYYYY", "YGYYGYG", "YYYYYYY", ".YYYYY.", "......."),
    "🐶": ("O.....O", "OO...OO", "OOOOOOO", "O.OOO.O", "OOOWOOO", ".OOOOO.", "......."),
    "☕": ("..W.W..", ".......", "CCCCCC.", "CCCCCCW", "CCCCCC.", ".CCCC..", "......."),
    "🍺": (".WWWWW.", ".YYYYYC", ".YYYYYC", ".YYYYYC", ".YYYYY.", ".......", "......."),
    "🍕": ("...Y...", "..YYY..", ".YRYRY.", "YYYYYYY", "OOOOOOO", ".......", "......."),
    "😊": (".YYYYY.", "YYYYYYY", "YY.Y.YY", "YYYYYYY", "RYYYYYR", ".YYYYY.", "......."),
    "🤣": (".YYYYY.", "CYYYYYC", "YY.Y.YY", "YYYYYYY", "YWWWWWY", ".YYYYY.", "......."),
    "😉": (".YYYYY.", "YYYYYYY", "YY.YYYY", "YYYYYYY", "YY...YY", ".YYYYY.", "......."),
    "🫡": (".YYYYY.", "YYYYYYY", "YY.Y.YY", "YYYYYYY", "YYYYYYY", ".YYYYY.", "......."),
    "😮": (".YYYYY.", "YYYYYYY", "YY.Y.YY", "YYYYYYY", "YY...YY", "YY...YY", ".YYYYY."),
    "😅": (".YYYYYC", "YYYYYYC", "YY.Y.YY", "YYYYYYY", "YWWWWWY", ".YYYYY.", "......."),
    "😴": (".YYYYY.", "YYYYYYY", "YYYYYYY", "YYY.YYY", ".YYYYY.", "....CC.", ".....CC"),
    "🤯": (".ROROR.", ".YYYYY.", "YY.Y.YY", "YYYYYYY", "YY...YY", ".YYYYY.", "......."),
    "🤝": (".......", ".YY.OO.", "YYYYOOO", "YYYYOOO", ".YY.OO.", ".......", "......."),
    "🙏": ("...Y...", "..YYY..", "..YYY..", ".YYYYY.", ".B...B.", ".......", "......."),
    "✌": ("..Y.Y..", "..Y.Y..", ".YYYYY.", ".YYYYY.", "..YYY..", ".......", "......."),
    "🤙": ("Y.....Y", "YY...YY", ".YYYYY.", ".YYYYY.", "..YYY..", ".......", "......."),
    "💪": ("..YYY..", ".YYYYY.", "YYYY...", "YYYY...", ".YYYYY.", "..YYY..", "......."),
    "🧠": (".PP.PP.", "PPPPPPP", "PPPPPPP", "PPPPPPP", ".PP.PP.", ".......", "......."),
    "⚡": ("...YY..", "..YY...", ".YYYYY.", "...YY..", "..YY...", ".Y.....", "......."),
    "💡": ("..YYY..", ".YYYYY.", ".YYYYY.", "..YYY..", "..WWW..", "..WWW..", "......."),
    "🔦": ("....WW.", "...CCC.", "..CCC..", ".CCC...", "CCC....", "CC.....", "......."),
    "📍": ("..RRR..", ".RRRRR.", ".RWRRR.", "..RRR..", "...W...", "...W...", "......."),
    "🏔": ("...W...", "..WWW..", ".WGGGW.", "GGGGGGG", "GGGGGGG", ".......", "......."),
    "🏕": ("...O...", "..OOO..", ".O...O.", "OO...OO", "GGGGGGG", ".......", "......."),
    "🌲": ("...G...", "..GGG..", ".GGGGG.", "GGGGGGG", "...O...", "...O...", "......."),
    "☀": ("Y..Y..Y", ".YYYYY.", "YYYYYYY", ".YYYYY.", "Y..Y..Y", ".......", "......."),
    "⛅": ("Y.Y....", ".YYY...", "WWWWWW.", "WWWWWWW", ".......", ".......", "......."),
    "🌦": ("Y.Y....", ".YYY...", "WWWWWW.", "WWWWWWW", ".C.C.C.", "C.C.C..", "......."),
    "🌧": (".WWWWW.", "WWWWWWW", "WWWWWWW", ".C.C.C.", "C.C.C..", ".C.C.C.", "......."),
    "⛈": (".WWWWW.", "WWWWWWW", "...YY..", "..YY...", ".YYYY..", "..Y....", "......."),
    "❄": ("C..C..C", ".C.C.C.", "..CCC..", "CCCCCCC", "..CCC..", ".C.C.C.", "C..C..C"),
    "🌬": (".CCCCC.", "......C", "CCCCCC.", "......C", ".CCCCC.", ".......", "......."),
    "🌊": (".......", ".CC.CC.", "CCCCCC.", "WWWWWWW", "BBBBBBB", ".......", "......."),
    "🔥": ("...R...", "..RRR..", ".RYYYR.", "RYYYYYR", "RYYYYYR", ".RRRRR.", "......."),
    "🚨": ("...R...", "..RRR..", ".RRRRR.", ".RRRRR.", "WWWWWWW", ".......", "......."),
    "⚠": ("...Y...", "..YYY..", "..Y.Y..", ".YYYYY.", ".YY.YY.", "YYYYYYY", "......."),
    "🛑": (".RRRRR.", "RRRRRRR", "RWWWWWR", "RRRRRRR", ".RRRRR.", ".......", "......."),
    "✅": ("......G", ".....GG", "G...GG.", "GG.GG..", ".GGG...", "..G....", "......."),
    "❌": ("R.....R", ".R...R.", "..R.R..", "...R...", "..R.R..", ".R...R.", "R.....R"),
    "❓": ("..RRR..", ".R...R.", "....R..", "...R...", "...R...", ".......", "...R..."),
    "❗": ("...R...", "...R...", "...R...", "...R...", "...R...", ".......", "...R..."),
    "🛠": ("W..C...", "WW.CC..", ".W.CC..", "..W.CC.", "...W.CC", "....W.C", "......."),
    "🔧": ("....WW.", "...WWWW", "...WW..", "..WW...", ".WW....", "WW.....", "......."),
    "⚙": ("..W.W..", ".WWWWW.", "WW.W.WW", ".WWWWW.", "..W.W..", ".......", "......."),
    "🚗": ("..RRR..", ".RRRRR.", "RRRRRRR", "W.RRR.W", ".......", ".......", "......."),
    "🚙": (".BBBB..", "BBBBBBB", "BBBBBBB", "W.BBB.W", ".......", ".......", "......."),
    "🏠": ("...R...", "..RRR..", ".RRRRR.", "WWWWWWW", "WWBBWWW", "WWBBWWW", "......."),
    "☘": ("..GGG..", ".GGGGG.", "GG.G.GG", ".GGGGG.", "...G...", "..G....", "......."),
    "🍀": (".GG.GG.", "GGGGGGG", ".GGGGG.", "GGGGGGG", ".GG.GG.", "...G...", "..G...."),
    "⭐": ("...Y...", "..YYY..", "YYYYYYY", ".YYYYY.", ".YY.YY.", "Y.....Y", "......."),
    "🌟": ("Y..Y..Y", "..YYY..", "YYYYYYY", ".YYYYY.", ".YY.YY.", "Y..Y..Y", "......."),
    "🚀": ("...W...", "..WRW..", "..WWW..", ".BWWWB.", ".BWWWB.", "R.O.O.R", "..Y.Y.."),
    "🎄": ("...Y...", "...G...", "..GGG..", ".GGGGG.", "GGGGGGG", "...O...", "......."),
    "🧲": ("..RRR..", ".RRRRR.", ".RR.RR.", ".RR.RR.", ".RR.RR.", ".WW.WW.", "......."),
    "🔨": ("..WWW..", ".WWWWW.", "...O...", "...O...", "...O...", "...O...", "......."),
    "🪓": ("...WW..", "...WW..", "...O...", "...O...", "...O...", "...O...", "......."),
    "🪛": ("...W...", "...W...", "...Y...", "...Y...", "...Y...", ".......", "......."),
    "🔩": ("..WWW..", ".W.W.W.", "..WWW..", "...W...", "..WWW..", "...W...", "......."),
    "🔗": ("..CCC..", ".C...C.", ".CCCCC.", ".C...C.", "..CCC..", ".......", "......."),
    "🧪": ("..WWW..", "...W...", "..WCW..", "..WCW..", "..WCW..", "...W...", "......."),
    "💊": (".RRRRR.", "RRRRRRR", "WWWWWWW", ".WWWWW.", ".......", ".......", "......."),
    "🏆": (".YYYYY.", "YYYYYYY", ".YYYYY.", "...Y...", "..YYY..", ".......", "......."),
    "🥇": ("..B.B..", "...B...", ".YYYYY.", "YYYYYYY", ".YYYYY.", ".......", "......."),
    "🔔": ("...Y...", "..YYY..", ".YYYYY.", "YYYYYYY", "...Y...", ".......", "......."),
    "📣": ("....RR.", "..RRRR.", "RRRRRR.", "..RRRR.", "...O...", ".......", "......."),
    "📢": ("....RR.", "..RRRR.", "RRRRRR.", "..RRRR.", "...O...", ".......", "......."),
    "🔒": ("..WWW..", ".W...W.", ".YYYYY.", "YYYYYYY", "YYYYYYY", ".......", "......."),
    "🔓": ("..WWW..", ".W.....", ".YYYYY.", "YYYYYYY", "YYYYYYY", ".......", "......."),
    "🔑": ("..YYY..", ".Y.Y.Y.", "..YYY..", "...Y...", "...YY..", "...YY..", "......."),
    "📌": ("..RRR..", ".RRRRR.", "..RRR..", "...W...", "...W...", ".......", "......."),
    "🎵": ("...CC..", "...C.C.", "...C...", ".CCC...", "CCC....", ".......", "......."),
    "🎶": (".CC.CC.", ".C.C.C.", ".C..C..", "CC.CC..", ".......", ".......", "......."),
    "🐷": ("P.....P", "PP...PP", ".PPPPP.", "PP.P.PP", "PPRRRPP", ".PPRPP.", "......."),
    "🐖": ("P......", ".PPPPP.", "PPPPPPP", "PPPPPP.", ".P...P.", ".P...P.", "......."),
    "🐮": ("Y.....Y", "WW...WW", "WWWWWWW", "WW.W.WW", ".PPPPP.", "..PPP..", "......."),
    "🐄": ("Y.....Y", "WW...WW", "WWWWWWW", "W.WWW.W", ".PPPPP.", "..PPP..", "......."),
    "🐸": (".GG.GG.", ".GWGWG.", "GGGGGGG", "G.GGG.G", ".GGGGG.", ".......", "......."),
}

def _led_auto_emoji_sprite(ch: str, name: str) -> tuple[str, ...]:
    import hashlib
    nl = (name or "").lower()
    cp = ord(ch)
    # 1. Smiley / Face / Person / Hand range -> classic yellow face or hand silhouette
    if (0x1F600 <= cp <= 0x1F64F) or (0x1F910 <= cp <= 0x1F92F) or (0x1F970 <= cp <= 0x1F97A) or "face" in nl or "smil" in nl:
        if "heart" in nl or "love" in nl or "kiss" in nl:
            return (".YYYYY.", "YRYYRY.", "YYYYYYY", "YYYYYYY", "YY...YY", ".YYYYY.", ".......")
        if "angry" in nl or "rage" in nl or "devil" in nl:
            return (".RRRRR.", "RRRRRRR", "R.RRR.R", "RRRRRRR", "RR...RR", ".RRRRR.", ".......")
        if "cry" in nl or "tear" in nl or "sad" in nl or "sob" in nl:
            return (".YYYYY.", "YYYYYYY", "CYYYYYC", "CYYYYYC", "YY...YY", ".YYYYY.", ".......")
        return (".YYYYY.", "YYYYYYY", "YY.Y.YY", "YYYYYYY", "YY...YY", ".YYYYY.", ".......")
    if (0x1F446 <= cp <= 0x1F450) or (0x1F90C <= cp <= 0x1F91F) or "hand" in nl or "finger" in nl or "thumb" in nl:
        return ("..Y.Y..", ".YYYYY.", "YYYYYYY", "YYYYYYY", ".YYYYY.", "..YYY..", ".......")
    # 2. Hearts
    if "heart" in nl:
        col = "B" if "blue" in nl else ("G" if "green" in nl else ("Y" if "yellow" in nl else ("P" if "purple" in nl else ("O" if "orange" in nl else "R"))))
        return (f".{col}{col}.{col}{col}.", col*7, col*7, f".{col*5}.", f"..{col*3}..", f"...{col}...", ".......")
    # 3. Plants / Leaves / Flowers / Shamrocks / Trees
    if any(w in nl for w in ("shamrock", "clover", "leaf", "leaves", "herb", "plant", "tree", "cactus", "seedling", "evergreen", "palm")):
        return ("..GGG..", ".GGGGG.", "GG.G.GG", ".GGGGG.", "...G...", "..G....", ".......")
    if any(w in nl for w in ("flower", "blossom", "rose", "tulip", "sunflower", "hibiscus")):
        c = "Y" if "sun" in nl else ("P" if "cherry" in nl or "hibiscus" in nl else "R")
        return (f"..{c}.{c}..", f".{c}{c}Y{c}{c}.", f"..{c}.{c}..", "...G...", "..GGG..", "...G...", ".......")
    # 4. Fire / Explosion / Sun / Stars
    if any(w in nl for w in ("fire", "flame", "hot", "chili", "pepper")):
        return ("...R...", "..RRR..", ".RYYYR.", "RYYYYYR", "RYYYYYR", ".RRRRR.", ".......")
    if any(w in nl for w in ("star", "sparkle", "glow", "sun", "lightning", "zap", "bolt")):
        return ("...Y...", "..YYY..", "YYYYYYY", ".YYYYY.", ".YY.YY.", "Y.....Y", ".......")
    # 5. Water / Ice / Weather / Sky
    if any(w in nl for w in ("water", "wave", "drop", "rain", "ocean", "snow", "ice", "cold", "cloud", "wind")):
        return ("...C...", "..CCC..", ".CCCCC.", "CCCCCCC", ".CCCCC.", "..CCC..", ".......")
    # 6. Vehicles / Aviation / Space
    if any(w in nl for w in ("car", "truck", "bus", "van", "train", "plane", "airplane", "helicopter", "rocket", "ship", "boat", "bike")):
        return ("...W...", "..CCC..", ".CCCCC.", "CCCCCCC", "W.CCC.W", ".......", ".......")
    # 7. Deterministic symmetric 7x7 colorful icon for all other emojis (animals, food, sports, objects)
    h = hashlib.sha256(ch.encode("utf-8")).digest()
    pal = ("R", "G", "B", "Y", "C", "O", "P", "W")
    c1 = pal[h[0] % len(pal)]
    c2 = pal[(h[0] + 1 + (h[1] % (len(pal) - 1))) % len(pal)]
    rows = []
    for r in range(6):
        b = h[2 + r]
        left = [c1 if (b & (1 << bit)) else ("." if r in (0, 5) else c2 if (b & (1 << (bit + 4))) else ".") for bit in range(3)]
        mid = c2 if (b & 0x08) else c1
        row_str = "".join(left) + mid + "".join(reversed(left))
        rows.append(row_str)
    rows.append(".......")
    return tuple(rows)

def _led_normalize_units(s: str) -> list[str]:
    import unicodedata
    units = []
    i = 0
    while i < len(s):
        ch = s[i]
        cp = ord(ch)
        if cp in (0x200D, 0x200C, 0x20E3) or 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF or 0x1F3FB <= cp <= 0x1F3FF:
            i += 1
            continue
        # Convert regional indicator flag pairs back to plain 2-letter text (e.g. 🇺🇸 -> US) so words like "us" never render as flags
        if 0x1F1E6 <= ord(ch) <= 0x1F1FF and i + 1 < len(s) and 0x1F1E6 <= ord(s[i + 1]) <= 0x1F1FF:
            c1 = chr(ord("A") + (ord(ch) - 0x1F1E6))
            c2 = chr(ord("A") + (ord(s[i + 1]) - 0x1F1E6))
            units.extend([c1, c2])
            i += 2
            continue
        if ch in _LED_5X7_GLYPHS or ch in _LED_COLOR_SPRITES:
            units.append(ch)
            i += 1
            continue
        if ord(ch) > 127:
            name = unicodedata.name(ch, "").lower()
            if any(w in name for w in ("selector", "modifier", "joiner", "tag ")):
                i += 1
                continue
            if ch not in _LED_COLOR_SPRITES:
                _LED_COLOR_SPRITES[ch] = _led_auto_emoji_sprite(ch, name)
            units.append(ch)
            i += 1
            continue
        units.append(ch)
        i += 1
    return units

def _led_pixel_text_width(s: str, fallback_font) -> int:
    if not s:
        return 0
    units = _led_normalize_units(s)
    w = 0
    for idx, u in enumerate(units):
        if u in _LED_COLOR_SPRITES:
            w += len(_LED_COLOR_SPRITES[u][0])
        elif len(u) == 1 and u in _LED_5X7_GLYPHS:
            w += len(_LED_5X7_GLYPHS[u][0])
        else:
            for c_i, ch in enumerate(u):
                g = _LED_5X7_GLYPHS.get(ch)
                w += len(g[0]) if g is not None else 4
                if c_i < len(u) - 1:
                    w += 1
        if idx < len(units) - 1:
            w += 1
    return w

def _led_draw_pixel_text(draw, xy, s: str, fill, fallback_font) -> int:
    x, y = xy
    start_x = x
    units = _led_normalize_units(s)
    for idx, u in enumerate(units):
        if u in _LED_COLOR_SPRITES:
            spr = _LED_COLOR_SPRITES[u]
            for ry, row in enumerate(spr):
                for rx, code in enumerate(row):
                    col = _LED_EMOJI_PALETTE.get(code)
                    if col is not None:
                        draw.point((x + rx, y + ry), fill=col)
            x += len(spr[0])
        elif len(u) == 1 and u in _LED_5X7_GLYPHS:
            g = _LED_5X7_GLYPHS[u]
            for ry, row in enumerate(g):
                for rx, bit in enumerate(row):
                    if bit == "1":
                        draw.point((x + rx, y + ry), fill=fill)
            x += len(g[0])
        else:
            for c_i, ch in enumerate(u):
                g = _LED_5X7_GLYPHS.get(ch)
                if g is not None:
                    for ry, row in enumerate(g):
                        for rx, bit in enumerate(row):
                            if bit == "1":
                                draw.point((x + rx, y + ry), fill=fill)
                    x += len(g[0])
                else:
                    draw.rectangle([x, y + 1, x + 2, y + 5], outline=fill)
                    x += 3
                if c_i < len(u) - 1:
                    x += 1
        if idx < len(units) - 1:
            x += 1
    return x - start_x

def _render_and_upload_led(text: str, kind: str, color_name: str, loop_forever: bool = False):
    import math
    from PIL import Image, ImageDraw, ImageFont
    W, H = 96, 16
    addr = str(led_banner_cfg.get("address") or "01:00:00:EB:CB:78").strip()
    if text == "__BLANK__" or kind == "blank":
        gif_path = "/tmp/madhat_led_live.gif"
        blk = Image.new("RGB", (W, H), (0, 0, 0))
        blk.save(gif_path, save_all=True, append_images=[blk.copy()], duration=500, loop=0)
        res = None
        for _attempt in range(3):
            subprocess.run(["bluetoothctl", "disconnect", addr], capture_output=True, timeout=4)
            res = subprocess.run(
                [sys.executable, COOLLEDUX_UPLOADER, gif_path, "--address", addr, "--width", str(W), "--height", str(H), "--max-frames", "2", "--speed", "1.0", "--quiet", "--force"],
                capture_output=True, text=True, timeout=35
            )
            if res.returncode == 0:
                break
            time.sleep(2.0)
        led_banner_cfg["last_status"] = "Display cleared (Off)" if res.returncode == 0 else f"Clear err: {(res.stderr or res.stdout or '').strip()[:60]}"
        return

    palette = {
        "cyan": (56, 189, 248),
        "blue": (59, 130, 246),
        "purple": (192, 132, 252),
        "green": (74, 222, 128),
        "yellow": (250, 204, 21),
        "magenta": (217, 70, 239),
        "red": (248, 113, 113),
        "white": (248, 250, 252),
    }
    body_color = (248, 250, 252) if kind in ("channel", "dm") else palette.get(color_name, (248, 250, 252))
    tokens = _tokenize_led_text(text, default_color=body_color)
    spd_val = max(0.2, min(2.0, float(led_banner_cfg.get("speed") or 0.8)))

    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    font = ImageFont.truetype(font_path, 8) if os.path.exists(font_path) else ImageFont.load_default()
    sp = 3
    cursor_w = 4  # Leave 4px room at the end of every line for the blinking cursor

    max_line_w = W - 2 - cursor_w
    lines = []
    cur_line = []
    cur_w = 0
    for w, col in tokens:
        ww = _led_pixel_text_width(w, font)
        if ww > max_line_w:
            while w:
                cut = len(w)
                while cut > 1 and _led_pixel_text_width(w[:cut], font) > max_line_w:
                    cut -= 1
                if cur_line:
                    lines.append(cur_line)
                    cur_line, cur_w = [], 0
                lines.append([(w[:cut], col)])
                w = w[cut:]
            continue
        add_w = ww if not cur_line else (sp + ww)
        if cur_w + add_w <= max_line_w:
            cur_line.append((w, col))
            cur_w += add_w
        else:
            lines.append(cur_line)
            cur_line = [(w, col)]
            cur_w = ww
    if cur_line:
        lines.append(cur_line)
    if not lines:
        lines = [[(text[:17], body_color)]]

    pages = [lines[i:i + 2] for i in range(0, min(len(lines), 12), 2)]
    frames = []
    durations = []
    # Smooth 1-char-at-a-time cadence (~95ms/char at 1.0x) + long reading hold per page
    char_ms = max(65, min(220, int(round(95 / spd_val))))
    hold_ms = max(7800, min(12000, int(round(4500 / spd_val)) + 4000))

    # Normal ~500ms cursor blink speed across the final page's reading hold
    half_blink_ms = 500
    blink_cycles_per_page = max(2, min(6, int(round(hold_ms / (half_blink_ms * 2)))))
    blink_frames_reserved = blink_cycles_per_page * 2
    total_chars_all = sum(sum(len(w) for row in pg for w, _ in row) for pg in pages)
    typing_budget = max(20, 48 - blink_frames_reserved)
    char_step = max(1, math.ceil(total_chars_all / typing_budget))

    def _render_page_state(pg, shown_chars, show_cursor=True):
        im = Image.new("RGB", (W, H), (0, 0, 0))
        d = ImageDraw.Draw(im)
        d.fontmode = "1"
        rem = shown_chars
        last_x, last_y, last_col = 1, (4 if len(pg) == 1 else 0), body_color
        line_ends = []

        for row_idx, row in enumerate(pg):
            if rem <= 0:
                break
            y = 4 if len(pg) == 1 else (row_idx * 8)
            x = 1
            row_col = body_color
            for w_idx, (w, col) in enumerate(row):
                if rem <= 0:
                    break
                take = min(len(w), rem)
                frag = w[:take]
                x += _led_draw_pixel_text(d, (x, y), frag, col, font)
                last_x, last_y, last_col, row_col = x, y, col, col
                rem -= take
                if take == len(w) and rem > 0 and w_idx < len(row) - 1:
                    x += sp
                    last_x = x
            line_ends.append((x, y, row_col))

        if show_cursor:
            # Draw cursor only at the active typing position / end of the message
            cx = min(W - 4, last_x + 1)
            d.rectangle([cx, last_y + 1, cx + 2, last_y + 6], fill=last_col)
        return im

    for pg_idx, pg in enumerate(pages):
        is_last_page = (pg_idx == len(pages) - 1)
        pg_chars = sum(len(w) for row in pg for w, _ in row)
        steps = list(range(1, pg_chars + 1, char_step))
        if not steps or steps[-1] != pg_chars:
            steps.append(pg_chars)

        # Typing frames (all but final completed character count)
        for shown_chars in steps[:-1]:
            frames.append(_render_page_state(pg, shown_chars, show_cursor=True))
            durations.append(char_ms)

        # Only blink the cursor at the end of the final page; intermediate pages hold cleanly
        if is_last_page:
            half_blink_ms = 500
            im_cursor_on = _render_page_state(pg, pg_chars, show_cursor=True)
            im_cursor_off = _render_page_state(pg, pg_chars, show_cursor=False)
            for _ in range(blink_cycles_per_page):
                frames.append(im_cursor_on.copy())
                durations.append(half_blink_ms)
                frames.append(im_cursor_off.copy())
                durations.append(half_blink_ms)
        else:
            frames.append(_render_page_state(pg, pg_chars, show_cursor=False))
            durations.append(hold_ms)

    if not loop_forever:
        blk_end = Image.new("RGB", (W, H), (0, 0, 0))
        frames.extend([blk_end.copy() for _ in range(3)])
        durations.extend([60000] * 3)
    elif len(frames) == 1:
        frames.append(frames[0].copy())
        durations.append(hold_ms)

    gif_path = "/tmp/madhat_led_live.gif"
    frames[0].save(gif_path, save_all=True, append_images=frames[1:], duration=durations, loop=0)
    res = None
    for _attempt in range(3):
        subprocess.run(["bluetoothctl", "disconnect", addr], capture_output=True, timeout=4)
        res = subprocess.run(
            [
                sys.executable, COOLLEDUX_UPLOADER,
                gif_path,
                "--address", addr,
                "--width", str(W),
                "--height", str(H),
                "--max-frames", str(len(frames)),
                "--speed", "1.0",
                "--quiet", "--force"
            ],
            capture_output=True, text=True, timeout=45
        )
        if res.returncode == 0:
            break
        time.sleep(2.0)
    if res.returncode == 0:
        led_banner_cfg["last_sent"] = text
        led_banner_cfg["last_status"] = f"Displayed at {time.strftime('%I:%M:%S %p')}"
    else:
        led_banner_cfg["last_status"] = f"Upload err: {(res.stderr or res.stdout or '').strip()[:80]}"

def _led_banner_worker():
    time.sleep(3.0)
    queue_led_banner("__BLANK__", kind="blank")
    while True:
        item = None
        with _led_lock:
            if _led_queue:
                item = _led_queue.pop(0)
        if item:
            try:
                _render_and_upload_led(*item)
            except Exception as exc:
                led_banner_cfg["last_status"] = f"Error: {str(exc)[:80]}"
            time.sleep(1.5)
        else:
            time.sleep(0.5)

async def led_banner_get_handler(request):
    return web.json_response(led_banner_cfg)

async def led_banner_post_handler(request):
    data = await read_json_object(request) or {}
    if "mode" in data and str(data["mode"]) in ("off", "adverts", "notifications", "both"):
        led_banner_cfg["mode"] = str(data["mode"])
    if "notify_dms" in data:
        led_banner_cfg["notify_dms"] = bool(data["notify_dms"])
    if "notify_channels" in data:
        led_banner_cfg["notify_channels"] = bool(data["notify_channels"])
    if "color" in data and str(data["color"]) in ("cyan", "blue", "green", "yellow", "magenta", "red", "white"):
        led_banner_cfg["color"] = str(data["color"])
    if "speed" in data:
        led_banner_cfg["speed"] = max(0.2, min(2.0, float(data["speed"])))
    if "address" in data and str(data["address"]).strip():
        led_banner_cfg["address"] = str(data["address"]).strip()
    _save_led_cfg()
    with _led_lock:
        _led_queue.clear()
    if data.get("test_text"):
        _k = str(data.get("kind") or "custom")
        _col = data.get("color") if "color" in data else (None if _k == "channel" else led_banner_cfg["color"])
        queue_led_banner(str(data["test_text"]), kind=_k, color_override=_col, loop_forever=bool(data.get("loop_custom")))
    elif led_banner_cfg["mode"] == "off" or data.get("turn_off_panel"):
        queue_led_banner("__BLANK__", kind="blank")
    return web.json_response(led_banner_cfg)

async def livemap_feed_handler(request):
    import urllib.request
    def _fetch_json(path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:47320{path}", timeout=2.5) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            return {}
    snap, nodes_res, dbg_res = await asyncio.gather(
        asyncio.to_thread(_fetch_json, "/snapshot"),
        asyncio.to_thread(_fetch_json, "/api/nodes"),
        asyncio.to_thread(_fetch_json, "/debug/last"),
    )
    saved_nodes = []
    for cid, entry in list(app_state.get("contacts", {}).items()):
        c = entry.get("contact", entry) if isinstance(entry, dict) else {}
        pk = str(c.get("public_key") or cid).lower()
        saved_nodes.append({
            "id": str(cid),
            "public_key": pk,
            "name": display_name(cid, entry),
            "type": int(c.get("type") or 0),
            "last_advert": float(entry.get("last_advert") or c.get("last_advert") or 0) if isinstance(entry, dict) else 0,
            "lat": c.get("adv_lat") or c.get("latitude"),
            "lon": c.get("adv_lon") or c.get("longitude"),
        })
    ch_msgs = []
    rx_items = list(dbg_res.get("items") or [])
    for k, msgs in list(chat_history.items()):
        is_ch = str(k).startswith("channel:")
        target_id = str(k).split(":", 1)[1] if ":" in str(k) else str(k)
        label = display_name(target_id, app_state["channels"].get(target_id)) if is_ch else display_name(target_id, app_state["contacts"].get(target_id))
        for m in msgs[-30:]:
            if is_ch:
                ch_msgs.append({
                    "channel": label,
                    "text": m.get("text", ""),
                    "timestamp": m.get("timestamp", ""),
                    "sort_timestamp": m.get("sort_timestamp", 0),
                    "hops": m.get("path_len"),
                    "snr": m.get("snr"),
                    "source": "Local Radio",
                })
            if m.get("direction") == "incoming":
                rx_items.append({
                    "timestamp": m.get("timestamp", ""),
                    "sort_timestamp": m.get("sort_timestamp", 0),
                    "packet_type": f"CHANNEL #{label}" if is_ch else f"DM/ROOM {label}",
                    "observer": "Nerd Room (Local)",
                    "summary": f"{m.get('sender_name') or label}: {m.get('text', '')} (hops={m.get('path_len', '?')}, SNR={m.get('snr', '?')})",
                })
    for ev in list(app_state.get("trace_events") or [])[-60:]:
        rx_items.append({
            "timestamp": ev.get("timestamp", ""),
            "sort_timestamp": ev.get("sort_timestamp", 0),
            "packet_type": str(ev.get("kind") or "RF").upper(),
            "observer": ev.get("direction", "inbound"),
            "summary": f"{ev.get('peer') or ev.get('target') or 'Packet'} · {ev.get('detail') or ev.get('route') or ''}",
        })
    for rt in (snap.get("routes") or [])[:40]:
        rx_items.append({
            "timestamp": "",
            "packet_type": "MQTT ROUTE",
            "observer": rt.get("observer_name") or rt.get("observer") or "MQTT",
            "summary": f"{rt.get('from_name') or rt.get('from') or '?'} -> {rt.get('to_name') or rt.get('to') or '?'}",
        })
    import hashlib, math
    followed_names = {display_name(str(cid), ch).strip().lower().lstrip("#") for cid, ch in (app_state.get("channels") or {}).items()}
    known_tags = [
        "public", "test", "testing", "ct", "ctmesh", "ct-mesh", "ct-test", "ct-chat", "ct-north", "ct-south",
        "connecticut", "newengland", "new-england", "ne", "nemesh", "ne-mesh", "mass", "ma", "ri", "ny", "hudson",
        "fairfield", "fairfield-county", "hartford", "hartford-county", "newhaven", "new-haven", "litchfield",
        "litchfield-county", "middlesex", "tolland", "windham", "newlondon", "new-london",
        "burlington", "canton", "collinsville", "unionville", "bristol", "granby", "east-granby", "avon",
        "simsbury", "farmington", "west-hartford", "westhartford", "east-hartford", "newbritain", "new-britain",
        "newington", "wethersfield", "glastonbury", "manchester", "south-windsor", "windsor", "windsor-locks",
        "suffield", "enfield", "vernon", "rockville", "ellington", "storrs", "mansfield", "willimantic",
        "plainville", "southington", "cheshire", "wallingford", "meriden", "middletown", "cromwell", "portland",
        "waterbury", "naugatuck", "wolcott", "thomaston", "plymouth", "terryville", "harwinton", "torrington",
        "winsted", "new-milford", "danbury", "bethel", "ridgefield", "newtown", "brookfield", "southbury",
        "woodbury", "shelton", "monroe", "trumbull", "stratford", "bridgeport", "milford", "west-haven",
        "hamden", "north-haven", "east-haven", "branford", "guilford", "madison", "clinton", "old-saybrook",
        "norwalk", "stamford", "greenwich", "darien", "new-canaan", "westport", "wilton",
        "norwich", "groton", "mystic", "stonington", "waterford", "montville", "colchester", "hebron",
        "meshcore", "meshtastic", "mesh", "general", "chat", "local", "lobby", "random", "offgrid", "lora",
        "preppers", "prep", "cert", "ares", "races", "skywarn", "emergency", "emcomm", "weather", "wx",
        "repeater", "repeaters", "repeater-testing", "nodes", "node", "bot", "bots", "ping", "pong", "path",
        "trace", "echo", "hello", "gm", "gn", "cq", "radio", "ham", "hamradio", "gmrs", "frs", "sdr",
        "3dprinting", "solar", "battery", "linux", "ai", "ollama", "sports", "news", "alerts", "alert"
    ]
    hash_to_tag = {hashlib.sha256(f"#{t}".encode("utf-8")).hexdigest()[:2].upper(): f"#{t}" for t in known_tags}
    followed_hashes = {hashlib.sha256(f"#{nm}".encode("utf-8")).hexdigest()[:2].upper() for nm in followed_names if nm}
    unfollowed_map = {}
    for hk, rec in list(_UNFOLLOWED_CHANNELS.items()):
        if hk in followed_hashes:
            continue
        disp = hash_to_tag.get(hk[:2]) or f"Channel #{hk}"
        unfollowed_map[hk] = {**rec, "name": disp}
    for item in list(dbg_res.get("items") or []):
        prev = item.get("payload_preview")
        if isinstance(prev, str) and "raw" in prev:
            try:
                pobj = json.loads(prev)
                if isinstance(pobj, dict) and pobj.get("raw"):
                    _record_unfollowed_rf_packet({"raw": pobj["raw"]}, str(item.get("observer") or "MQTT"))
            except Exception:
                pass
        pt = str(item.get("packet_type") or "")
        raw_ch = ""
        if pt.startswith("CHAN #"):
            raw_ch = pt[6:].strip()
        elif "chan" in pt.lower() and item.get("channel"):
            raw_ch = str(item.get("channel")).strip()
        if not raw_ch:
            continue
        norm_ch = raw_ch.lstrip("#").strip()
        if norm_ch.lower() in followed_names:
            continue
        hex_key = norm_ch.upper()
        guess = hash_to_tag.get(hex_key[:2]) if len(hex_key) <= 4 else (f"#{norm_ch}" if not raw_ch.startswith("#") else raw_ch)
        disp = guess or f"Channel #{hex_key}"
        rec = unfollowed_map.setdefault(hex_key, {"hash": hex_key, "name": disp, "count": 0, "last_seen": "", "last_ts": 0.0, "observer": ""})
        rec["count"] += 1
        ts_val = float(item.get("sort_timestamp") or item.get("ts") or 0)
        if ts_val >= rec["last_ts"]:
            rec["last_ts"] = ts_val
            rec["last_seen"] = str(item.get("timestamp") or item.get("time") or "Recently")
            rec["observer"] = str(item.get("observer") or item.get("gateway") or "Local RF")
    unfollowed_list = sorted(unfollowed_map.values(), key=lambda x: (-x["count"], -x["last_ts"]))

    self_oid, self_name, self_lat, self_lon = _resolve_gateway_meta()
    self_pk = str(self_oid or app_state.get("self_public_key") or "").lower()
    self_tokens = {t for t in (self_name.lower().strip(), self_pk[:8], self_pk[:4]) if t and len(t) >= 2}

    def _dist_mi(la, lo):
        try:
            la, lo = float(la), float(lo)
            if not (self_lat and self_lon and la and lo):
                return None
            r = 3958.7613
            p1, p2 = math.radians(self_lat), math.radians(la)
            dp, dl = math.radians(la - self_lat), math.radians(lo - self_lon)
            a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
            return round(r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 1)
        except Exception:
            return None

    nb_map = {}
    for sn in saved_nodes:
        pk = sn["public_key"]
        if self_pk and pk == self_pk:
            continue
        nb_map[pk] = {
            "id": sn["id"],
            "public_key": pk,
            "name": sn["name"],
            "type": sn["type"],
            "we_hear": 0,
            "they_hear_us": 0,
            "distance_mi": _dist_mi(sn.get("lat"), sn.get("lon")),
        }

    def _match_nb(name_or_pk):
        q = str(name_or_pk or "").strip().lower()
        if not q or len(q) < 2:
            return None
        for pk, obj in nb_map.items():
            if pk.startswith(q) or q.startswith(pk[:8]) or obj["name"].lower() == q:
                return obj
        return None

    for ed in (snap.get("routes") or []) + (snap.get("history_edges") or []):
        fn = str(ed.get("from_name") or ed.get("from") or "").lower()
        tn = str(ed.get("to_name") or ed.get("to") or "").lower()
        cnt = int(ed.get("count") or 1)
        if any(tok in tn for tok in self_tokens):
            nb = _match_nb(fn)
            if nb:
                nb["we_hear"] += cnt
        if any(tok in fn for tok in self_tokens):
            nb = _match_nb(tn)
            if nb:
                nb["they_hear_us"] += cnt

    for k, msgs in list(chat_history.items()):
        for m in msgs:
            if m.get("direction") == "incoming":
                pnodes = m.get("path_nodes") or []
                first_h = (pnodes[0].get("hash") if isinstance(pnodes[0], dict) else str(pnodes[0])) if pnodes else ""
                nb = _match_nb(first_h) or _match_nb(m.get("sender_name"))
                if nb:
                    nb["we_hear"] += 1
            elif m.get("direction") == "outgoing":
                for hb in (m.get("heard_repeaters") or m.get("heard_by") or []):
                    h_str = (hb.get("hash") or hb.get("name")) if isinstance(hb, dict) else str(hb)
                    nb = _match_nb(h_str) or (_match_nb(hb.get("name")) if isinstance(hb, dict) else None)
                    if nb:
                        nb["they_hear_us"] += 1

    neighbor_links = []
    for nb in nb_map.values():
        if nb["we_hear"] > 0 or nb["they_hear_us"] > 0:
            nb["bottleneck"] = min(nb["we_hear"], nb["they_hear_us"])
            neighbor_links.append(nb)
    neighbor_links.sort(key=lambda x: (-x["bottleneck"], -(x["we_hear"] + x["they_hear_us"]), x["name"]))

    ch_msgs.sort(key=lambda x: float(x.get("sort_timestamp") or 0), reverse=True)
    rx_items.sort(key=lambda x: float(x.get("sort_timestamp") or 0), reverse=True)
    return web.json_response({
        "saved_nodes": saved_nodes,
        "devices": snap.get("devices") or [],
        "routes": snap.get("routes") or [],
        "history_edges": snap.get("history_edges") or [],
        "nodes": nodes_res.get("nodes") or [],
        "rx_items": rx_items[:120],
        "local_chatter": ch_msgs[:80],
        "unfollowed_channels": unfollowed_list,
        "neighbor_links": neighbor_links,
        "server_time": time.time(),
    })

async def manage_contact_handler(request):
    data = await read_json_object(request)
    if data is None:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)
    entry, contact = find_contact_entry(data.get("target", ""))
    if contact is None:
        return web.json_response({"error": "Peer is not in the contact list"}, status=404)
    if int(contact.get("type") or 0) not in {2, 3}:
        return web.json_response({"error": "Remote management is only available for repeaters and room servers"}, status=400)
    action = str(data.get("action", "")).strip()
    commands = meshcore_instance.commands
    name = display_name(data.get("target"), entry)
    try:
        if action == "login":
            password = str(data.get("password", ""))
            peer_type = int(contact.get("type") or 2)
            login_ok_type = getattr(EventType, "LOGIN_SUCCESS", None)
            login_fail_type = getattr(EventType, "LOGIN_FAILED", None)

            pk_saved_lookup = str(contact.get("public_key") or data.get("target") or "").strip().lower()
            if not password and peer_type == 3:
                password = str((app_config.get("room_passwords") or {}).get(pk_saved_lookup) or "").strip()
            pk_saved_lookup = str(contact.get("public_key") or data.get("target") or "").strip().lower()
            if not password and peer_type == 3:
                password = str((app_config.get("room_passwords") or {}).get(pk_saved_lookup) or "").strip()
            if not password:
                return web.json_response({"error": "Enter the admin password (or click View Status as Guest)."}, status=400)
            pk_check = str(contact.get("public_key") or data.get("target") or "").strip().lower()
            saved_room_pw = (app_config.get("room_passwords") or {}).get(pk_check)
            if peer_type == 3 and pk_check in (app_state.get("synced_rooms") or set()) and saved_room_pw == password:
                alive = False
                try:
                    async with paced_hardware_lock():
                        ev_chk = await asyncio.wait_for(commands.req_status_sync(contact, min_timeout=4), timeout=12)
                    alive = ev_chk is not None and ev_chk.type != EventType.ERROR
                except Exception:
                    alive = False
                if alive:
                    return web.json_response({"ok": True, "target": data.get("target"), "name": name, "type": peer_type, "cached": True})
                app_state["synced_rooms"].discard(pk_check)

            async def _do_login(pw_val, wait_sec=10):
                return await asyncio.wait_for(
                    commands.send_login_sync(contact, pw_val, timeout=wait_sec, min_timeout=wait_sec),
                    timeout=wait_sec + 6,
                )

            def _is_login_ok(ev):
                if ev is None or ev.type in {EventType.ERROR, login_fail_type}:
                    return False
                return login_ok_type is None or ev.type == login_ok_type

            event = None
            for attempt in range(3):
                async with paced_hardware_lock():
                    if attempt >= 1 or (peer_type == 3 and int(contact.get("out_path_len") or -1) > 0):
                        if hasattr(commands, "reset_path") and contact.get("public_key"):
                            try:
                                await asyncio.wait_for(commands.reset_path(contact["public_key"]), timeout=3.0)
                                contact["out_path"] = ""
                                contact["out_path_len"] = -1
                                await asyncio.sleep(0.5)
                            except Exception:
                                pass
                        pass
                    if attempt == 2 and hasattr(commands, "send_login_sync"):
                        try:
                            event = await _do_login(password, wait_sec=16)
                        except Exception:
                            event = None
                    else:
                        raw_sig = inspect.signature(commands._send_login_raw)
                        if "dst_type" in raw_sig.parameters:
                            result = await asyncio.wait_for(commands._send_login_raw(contact, password, dst_type=peer_type), timeout=10.0)
                        else:
                            result = await asyncio.wait_for(commands._send_login_raw(contact, password), timeout=10.0)
                        if result is None or result.type == EventType.ERROR:
                            event = result
                        else:
                            wait_sec = max(12.0, min(22.0, (result.payload.get("suggested_timeout", 0) / 600.0) if isinstance(result.payload, dict) else 12.0))
                            t_ok = asyncio.create_task(meshcore_instance.dispatcher.wait_for_event(EventType.LOGIN_SUCCESS, timeout=wait_sec))
                            t_fail = asyncio.create_task(meshcore_instance.dispatcher.wait_for_event(EventType.LOGIN_FAILED, timeout=wait_sec))
                            done, pending = await asyncio.wait({t_ok, t_fail}, return_when=asyncio.FIRST_COMPLETED)
                            for pending_task in pending:
                                pending_task.cancel()
                            event = next(iter(done)).result() if done else None
                if _is_login_ok(event) or (event is not None and event.type == login_fail_type):
                    break
                await asyncio.sleep(1.2)

            if not _is_login_ok(event):
                log_to_dash(f"Login debug ({name}, type={peer_type}, pw_len={len(password)}): event={getattr(event, 'type', None)} payload={getattr(event, 'payload', None)}")
                if event is not None and event.type == login_fail_type:
                    err_msg = "Incorrect admin password rejected by node."
                else:
                    err_msg = "No reply from node (timed out or wrong password)."
                return web.json_response({"error": err_msg}, status=401)

            payload = event.payload if isinstance(event.payload, dict) else {}
            if peer_type == 3:
                pk_full = str(contact.get("public_key") or data.get("target") or "").strip().lower()
                if pk_full:
                    app_state.setdefault("synced_rooms", set()).add(pk_full)
                    r_pws = app_config.setdefault("room_passwords", {})
                    if r_pws.get(pk_full) != password:
                        r_pws[pk_full] = password
                        try:
                            write_app_config(app_config)
                        except Exception:
                            pass
                log_to_dash(f"Room Server login to {name} (admin={payload.get('is_admin')})")
                return web.json_response({"ok": True, "is_admin": bool(payload.get("is_admin"))})
            if payload.get("is_admin") is False:
                return web.json_response({"error": "Authenticated as Guest only (not Admin). Enter the Admin password."}, status=403)
            if False:
                pk_full = str(contact.get("public_key") or data.get("target") or "").strip().lower()
                if pk_full:
                    app_state.setdefault("synced_rooms", set()).add(pk_full)
                if pk_full:
                    r_pws = app_config.setdefault("room_passwords", {})
                    if r_pws.get(pk_full) != password:
                        r_pws[pk_full] = password
                        try:
                            write_app_config(app_config)
                        except Exception:
                            pass
            log_to_dash(f"Remote management login to {name}")
            return web.json_response({"ok": True})
        if action == "status":
            async with paced_hardware_lock():
                if hasattr(commands, "req_status_sync"):
                    ev = None
                    for _try in range(2):
                        ev = await asyncio.wait_for(commands.req_status_sync(contact, min_timeout=12), timeout=30)
                        if ev is not None:
                            break
                    st = ev if isinstance(ev, dict) else getattr(ev, "payload", None)
                    if isinstance(st, dict):
                        return web.json_response({"ok": True, "status": st})
            return web.json_response({"ok": False, "error": "Status telemetry unavailable from peer"})
        if action == "logout":
            async with paced_hardware_lock():
                await commands.send_logout(contact)
            return web.json_response({"ok": True})
        if action == "command":
            command = str(data.get("command", "")).strip()
            if not command or len(command) > 150:
                return web.json_response({"error": "Enter a command (150 characters max)"}, status=400)
            cmd_lc = command.lower()
            if cmd_lc == "repeater on":
                command = "set repeat on"
            elif cmd_lc == "repeater off":
                command = "set repeat off"
            elif cmd_lc in {"repeater", "get repeater"}:
                command = "get repeat"
            prefix = str(contact["public_key"]).lower()[:12]
            queue = asyncio.Queue()
            cli_reply_waiters[prefix] = queue
            try:
                async with paced_hardware_lock():
                    sig = inspect.signature(commands.send_cmd)
                    if "dst_type" in sig.parameters and int(contact.get("type") or 0) == 2:
                        result = await commands.send_cmd(contact, command, dst_type=2)
                    else:
                        result = await commands.send_cmd(contact, command)
                if result.type == EventType.ERROR:
                    return web.json_response({"error": f"Device rejected command: {result.payload}"}, status=502)
                try:
                    reply = await asyncio.wait_for(queue.get(), timeout=30)
                except asyncio.TimeoutError:
                    return web.json_response({"ok": False, "error": "No reply (timed out). You may need to log in first."})
            finally:
                cli_reply_waiters.pop(prefix, None)
            log_to_dash(f"Remote command sent to {name}: {command.split()[0]}")
            return web.json_response({"ok": True, "reply": reply})
    except Exception as error:
        log_to_dash(f"Remote management failed for {name}: {error}")
        return web.json_response({"error": "Remote management request failed"}, status=502)
    return web.json_response({"error": "action must be login, logout, or command"}, status=400)


async def add_heard_contact_handler(request):
    data = await read_json_object(request)
    if data is None:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)
    target = str(data.get("target", "")).strip().lower()
    name = str(data.get("name", "")).strip().lower()
    if not target and not name:
        return web.json_response({"error": "A node ID or name is required"}, status=400)

    max_contacts = app_state["limits"]["max_contacts"]
    if max_contacts and len(app_state["contacts"]) >= max_contacts:
        return web.json_response({"error": "Contact limit reached."}, status=409)

    pending = getattr(meshcore_instance, "pending_contacts", {}) or {}
    match = next(
        (
            contact for key, contact in pending.items()
            if (target and str(key).lower().startswith(target))
            or (name and str(contact.get("adv_name", "")).strip().lower() == name)
        ),
        None,
    )
    if match is None:
        return web.json_response(
            {"error": "No advert has been heard from this node yet. Use + Add with its link or public key."},
            status=404,
        )
    try:
        async with paced_hardware_lock():
            result = await meshcore_instance.commands.add_contact(match)
        if result.type == EventType.ERROR:
            return web.json_response({"error": f"Device rejected contact: {result.payload}"}, status=502)
    except Exception as error:
        return web.json_response({"error": f"Could not add contact: {error}"}, status=500)
    meshcore_instance.pop_pending_contact(match["public_key"])
    log_to_dash(f"Contact {match.get('adv_name', '')} added from message actions")
    await refresh_contacts()
    return web.json_response({"ok": True, "name": match.get("adv_name", "")})


async def remove_contact_handler(request):
    data = await read_json_object(request)
    if data is None:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)
    raw_target = str(data.get("target", "")).strip()
    target = resolve_contact_id(raw_target)
    entry = app_state["contacts"].get(target)
    if entry is None:
        return web.json_response({"error": "Contact not found"}, status=404)
    contact = entry.get("contact", entry) if isinstance(entry, dict) else {}
    pubkey = str(contact.get("public_key") or target).strip()
    try:
        async with paced_hardware_lock():
            result = await meshcore_instance.commands.remove_contact(contact if isinstance(contact, dict) and contact.get("public_key") else pubkey)
        if result.type == EventType.ERROR:
            return web.json_response({"error": f"Device rejected removal: {result.payload}"}, status=502)
    except Exception as error:
        return web.json_response({"error": f"Could not remove contact: {error}"}, status=500)
    for k in list(app_state["contacts"].keys()):
        if k == target or k == raw_target or contact_public_key(app_state["contacts"][k], k).lower() == pubkey.lower():
            app_state["contacts"].pop(k, None)
    if hasattr(meshcore_instance, "contacts") and isinstance(meshcore_instance.contacts, dict):
        for k in list(meshcore_instance.contacts.keys()):
            if str(k).lower().startswith(pubkey.lower()[:12]):
                meshcore_instance.contacts.pop(k, None)
    log_to_dash("Contact removed")
    await refresh_contacts()
    return web.json_response({"ok": True})


async def contact_path_handler(request):
    data = await read_json_object(request)
    if data is None:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)
    entry, contact = find_contact_entry(data.get("target", ""))
    if contact is None:
        return web.json_response({"error": "Peer is not in the contact list"}, status=404)
    action = str(data.get("action", "")).strip()
    commands = meshcore_instance.commands
    name = display_name(data.get("target"), entry)
    try:
        if action == "reset":
            async with paced_hardware_lock():
                result = await commands.reset_path(contact["public_key"])
            if result.type == EventType.ERROR:
                return web.json_response({"error": f"Device rejected reset: {result.payload}"}, status=502)
            contact["out_path"] = ""
            contact["out_path_len"] = -1
            cfg = globals().get("app_config")
            if isinstance(cfg, dict) and isinstance(cfg.get("custom_paths"), dict):
                cfg["custom_paths"].pop(str(contact.get("public_key", "")), None)
                with open("/root/Meshcore-Ollama-bot/config.json", "w", encoding="utf-8") as _cf: json.dump(cfg, _cf, indent=2)
            log_to_dash(f"Path reset for {name}")
        elif action == "set":
            tokens = [t for t in re.split(r"[\s,>:-]+", str(data.get("path", "")).strip().lower()) if t]
            if not tokens or len(tokens) > 63:
                return web.json_response({"error": "Enter 1-63 repeater hashes, e.g. a1,b2,c3"}, status=400)
            size = len(tokens[0])
            if size not in (2, 4, 6) or any(len(t) != size or not re.fullmatch(r"[0-9a-f]+", t) for t in tokens):
                return web.json_response({"error": "Each hash must be 2, 4 or 6 hex characters, all the same length"}, status=400)
            hex_str = "".join(tokens)
            safe_name = str(contact.get("adv_name") or contact.get("name") or name or "Node").encode("utf-8")[:32].decode("utf-8", "ignore")
            contact_payload = {
                **contact,
                "public_key": str(contact.get("public_key", "")),
                "type": int(contact.get("type") or 1),
                "flags": int(contact.get("flags") or 0),
                "adv_name": safe_name,
                "last_advert": int(contact.get("last_advert") or 0),
                "adv_lat": float(contact.get("adv_lat") if contact.get("adv_lat") is not None else (contact.get("latitude") or 0.0)),
                "adv_lon": float(contact.get("adv_lon") if contact.get("adv_lon") is not None else (contact.get("longitude") or 0.0)),
            }
            async with paced_hardware_lock():
                try:
                    result = await commands.change_contact_path(contact_payload, hex_str, path_hash_mode=size // 2 - 1)
                except TypeError:
                    result = await commands.change_contact_path(contact_payload, hex_str)
            if result.type == EventType.ERROR:
                return web.json_response({"error": f"Device rejected path: {result.payload}"}, status=502)
            contact["out_path"] = hex_str
            contact["out_path_len"] = len(tokens)
            contact["out_path_hash_bytes"] = size // 2
            cfg = globals().get("app_config")
            if isinstance(cfg, dict):
                cfg.setdefault("custom_paths", {})[str(contact.get("public_key", ""))] = {
                    "out_path": hex_str,
                    "out_path_len": len(tokens),
                    "out_path_hash_bytes": size // 2,
                }
                with open("/root/Meshcore-Ollama-bot/config.json", "w", encoding="utf-8") as _cf: json.dump(cfg, _cf, indent=2)
            log_to_dash(f"Path set for {name}: {len(tokens)} hop(s) ({size // 2}-byte)")
        else:
            return web.json_response({"error": "action must be set or reset"}, status=400)
    except Exception as error:
        log_to_dash(f"Path update failed for {name}: {error}")
        return web.json_response({"error": f"Path update failed: {error}"}, status=502)
    await refresh_contacts()
    return web.json_response({"ok": True})


async def delete_target_handler(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"error": "Invalid JSON object"}, status=400)
    target_type = data.get("target_type")
    target = str(data.get("target", "")).strip()
    if target_type not in {"node", "channel"} or not target:
        return web.json_response({"error": "A valid target is required"}, status=400)
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)

    try:
        commands = meshcore_instance.commands
        if target_type == "node":
            target = resolve_contact_id(target)
            entry = app_state["contacts"].get(target)
            if entry is None:
                return web.json_response({"error": "Node not found"}, status=404)
            contact = entry.get("contact", entry) if isinstance(entry, dict) else {}
            public_key = str(contact.get("public_key") or target).strip()
            async with paced_hardware_lock():
                result = await commands.remove_contact(contact if isinstance(contact, dict) and contact.get("public_key") else public_key)
            if result.type != EventType.ERROR:
                for k in list(app_state["contacts"].keys()):
                    if k == target or contact_public_key(app_state["contacts"][k], k).lower() == public_key.lower():
                        app_state["contacts"].pop(k, None)
                if hasattr(meshcore_instance, "contacts") and isinstance(meshcore_instance.contacts, dict):
                    for k in list(meshcore_instance.contacts.keys()):
                        if str(k).lower().startswith(public_key.lower()[:12]):
                            meshcore_instance.contacts.pop(k, None)
        else:
            entry = app_state["channels"].get(target)
            if entry is None:
                return web.json_response({"error": "Channel not found"}, status=404)
            # An empty name with an all-zero secret clears the channel slot.
            async with paced_hardware_lock():
                result = await commands.set_channel(int(entry["channel_idx"]), "", bytes(16))
        if result.type == EventType.ERROR:
            return web.json_response({"error": f"Device rejected delete: {result.payload}"}, status=502)
    except Exception as error:
        return web.json_response({"error": f"Delete failed: {error}"}, status=500)

    key = chat_key(target_type, target)
    chat_history.pop(key, None)
    chat_metadata.pop(key, None)
    save_chat_store()
    if target_type == "node":
        await refresh_contacts()
    else:
        app_state["channels"].pop(target, None)
    return web.json_response({"ok": True})


def validate_device_settings(current, values):
    if not isinstance(values, dict) or not values:
        raise ValueError("Provide at least one device setting to update")

    allowed = {
        "name", "adv_lat", "adv_lon", "radio_freq", "radio_bw", "radio_sf",
        "radio_cr", "tx_power", "rx_delay", "airtime_factor",
        "telemetry_mode_base", "telemetry_mode_loc", "telemetry_mode_env",
        "adv_loc_policy", "manual_add_contacts", "multi_acks", "device_pin",
        "repeat", "path_hash_mode", "gps_enabled", "gps_interval",
        "auto_add_flags",
    }
    unsupported = set(values) - allowed
    if unsupported:
        raise ValueError(f"Unsupported device settings: {', '.join(sorted(unsupported))}")

    updated = {key: current.get(key) for key in allowed}
    updated.update(values)

    name = updated.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip().encode("utf-8")) > 31:
        raise ValueError("Device name must contain 1 to 31 UTF-8 bytes")
    updated["name"] = name.strip()

    for key, minimum, maximum in (("adv_lat", -90, 90), ("adv_lon", -180, 180)):
        try:
            value = float(updated[key])
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number") from None
        if not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError(f"{key} must be between {minimum} and {maximum}")
        updated[key] = value

    for key, minimum, maximum in (
        ("radio_freq", 100, 3000),
        ("radio_bw", 7.8, 1000),
    ):
        try:
            value = float(updated[key])
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number") from None
        if not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError(f"{key} must be between {minimum} and {maximum}")
        updated[key] = value

    for key, minimum, maximum in (
        ("radio_sf", 5, 12),
        ("radio_cr", 5, 8),
        ("tx_power", -9, int(current.get("max_tx_power", 30))),
        ("rx_delay", 0, 2**32 - 1),
        ("airtime_factor", 0, 2**32 - 1),
        ("telemetry_mode_base", 0, 2),
        ("telemetry_mode_loc", 0, 2),
        ("telemetry_mode_env", 0, 2),
        ("adv_loc_policy", 0, 1),
        ("path_hash_mode", 0, 2),
        ("auto_add_flags", 0, 31),
    ):
        value = updated[key]
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise ValueError(f"{key} must be an integer between {minimum} and {maximum}")
    for key in ("manual_add_contacts", "multi_acks", "gps_enabled", "repeat"):
        if not isinstance(updated[key], bool):
            raise ValueError(f"{key} must be true or false")
        updated[key] = int(updated[key])
    gps_interval = updated.get("gps_interval")
    if gps_interval not in (None, ""):
        if isinstance(gps_interval, bool) or not isinstance(gps_interval, int):
            raise ValueError("gps_interval must be an integer")
        if not 60 <= gps_interval < 86400:
            raise ValueError("gps_interval must be between 60 and 86399 seconds")
    device_pin = updated.get("device_pin")
    if device_pin not in (None, ""):
        if not isinstance(device_pin, str) or not device_pin.isdigit():
            raise ValueError("device_pin must be an unsigned integer")
        if not 0 <= int(device_pin) <= 2**32 - 1:
            raise ValueError("device_pin must be between 0 and 4294967295")
    return updated


async def device_settings_handler(request):
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)

    instance = meshcore_instance
    try:
        async with paced_hardware_lock():
            result = await instance.commands.send_appstart()
        if result.type == EventType.ERROR:
            return web.json_response({"error": str(result.payload)}, status=502)
        settings = dict(result.payload or {})
        if instance is meshcore_instance and app_state["is_connected"] and app_state["connection_type"] == "bluetooth":
            remember_known_device_name(app_state["ble_mac"], settings.get("name"))
        get_tuning = getattr(meshcore_instance.commands, "get_tuning", None)
        if get_tuning:
            try:
                async with paced_hardware_lock():
                    tuning = await get_tuning()
                if tuning.type != EventType.ERROR:
                    settings.update(tuning.payload or {})
            except Exception as error:
                log_to_dash(f"Optional tuning read failed: {error}")
        commands = meshcore_instance.commands
        for method_name, key in (
            ("send_device_query", "device_info"),
            ("get_bat", "battery_info"),
            ("get_custom_vars", "custom_vars"),
            ("get_autoadd_config", "auto_add_config"),
        ):
            method = getattr(commands, method_name, None)
            if method is None:
                continue
            try:
                async with paced_hardware_lock():
                    extra = await method()
                if extra.type != EventType.ERROR:
                    settings[key] = extra.payload or {}
            except Exception as error:
                log_to_dash(f"Optional {key} read failed: {error}")
        get_path_hash = getattr(commands, "get_path_hash_mode", None)
        if get_path_hash:
            try:
                async with paced_hardware_lock():
                    settings["path_hash_mode"] = await get_path_hash()
            except Exception as error:
                log_to_dash(f"Optional path hash read failed: {error}")
        return web.json_response(settings)
    except Exception as error:
        log_to_dash(f"Device settings read error: {error}")
        return web.json_response({"error": str(error)}, status=502)


async def update_device_settings_handler(request):
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)
    try:
        payload = await request.json()
        values = payload.get("values", payload)
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    try:
        async with paced_hardware_lock():
            commands = meshcore_instance.commands
            current_result = await commands.send_appstart()
            if current_result.type == EventType.ERROR:
                return web.json_response({"error": str(current_result.payload)}, status=502)
            current = current_result.payload
            device_query = getattr(commands, "send_device_query", None)
            if device_query:
                device_info = await device_query()
                if device_info.type != EventType.ERROR:
                    current["repeat"] = (device_info.payload or {}).get("repeat")
            tuning = getattr(commands, "get_tuning", None)
            if tuning:
                tuning_result = await tuning()
                if tuning_result.type != EventType.ERROR:
                    current.update(tuning_result.payload or {})
            get_auto_add = getattr(commands, "get_autoadd_config", None)
            if get_auto_add:
                auto_add_result = await get_auto_add()
                if auto_add_result.type != EventType.ERROR:
                    current["auto_add_flags"] = (auto_add_result.payload or {}).get("config", 0)
            get_path_hash = getattr(commands, "get_path_hash_mode", None)
            if get_path_hash:
                current["path_hash_mode"] = await get_path_hash()
            get_custom_vars = getattr(commands, "get_custom_vars", None)
            if get_custom_vars:
                custom_result = await get_custom_vars()
                if custom_result.type != EventType.ERROR:
                    custom_vars = custom_result.payload or {}
                    current["gps_enabled"] = custom_vars.get("gps") == "1"
                    try:
                        current["gps_interval"] = int(custom_vars.get("gps_interval", 0)) or None
                    except (TypeError, ValueError):
                        current["gps_interval"] = None
            updated = validate_device_settings(current, values)

            if updated["name"] != current.get("name"):
                result = await commands.set_name(updated["name"])
                if result.type == EventType.ERROR:
                    raise RuntimeError(f"STEP_ERR L6498: {result.payload}")

            radio_keys = ("radio_freq", "radio_bw", "radio_sf", "radio_cr", "repeat")
            if any(updated[key] != current.get(key) for key in radio_keys):
                result = await commands.set_radio(
                    updated["radio_freq"],
                    updated["radio_bw"],
                    updated["radio_sf"],
                    updated["radio_cr"],
                    repeat=updated["repeat"] if current.get("repeat") is not None else None,
                )
                if result.type == EventType.ERROR:
                    raise RuntimeError(f"STEP_ERR L6510: {result.payload}")

            if updated["tx_power"] != current.get("tx_power"):
                result = await commands.set_tx_power(updated["tx_power"])
                if result.type == EventType.ERROR:
                    raise RuntimeError(f"STEP_ERR L6515: {result.payload}")

            if any(
                updated[key] != current.get(key)
                for key in ("adv_lat", "adv_lon")
            ):
                result = await commands.set_coords(updated["adv_lat"], updated["adv_lon"])
                if result.type == EventType.ERROR:
                    raise RuntimeError(f"STEP_ERR L6523: {result.payload}")

            if current.get("rx_delay") is not None and current.get("airtime_factor") is not None and any(
                updated[key] != current.get(key)
                for key in ("rx_delay", "airtime_factor")
            ):
                result = await commands.set_tuning(
                    updated["rx_delay"], updated["airtime_factor"]
                )
                if result.type == EventType.ERROR:
                    raise RuntimeError(f"STEP_ERR L6533: {result.payload}")

            if updated.get("manual_add_contacts") != current.get("manual_add_contacts"):
                result = await commands.set_other_params(
                    bool(updated["manual_add_contacts"]),
                    int(updated.get("telemetry_mode_base") or 0),
                    int(updated.get("telemetry_mode_loc") or 0),
                    int(updated.get("telemetry_mode_env") or 0),
                    int(updated.get("adv_loc_policy") or 0),
                )
                if result.type == EventType.ERROR:
                    raise RuntimeError(f"STEP_ERR L6544: {result.payload}")

            other_keys = (
                "telemetry_mode_base", "telemetry_mode_loc",
                "telemetry_mode_env", "adv_loc_policy", "multi_acks",
            )
            if any(updated[key] != current.get(key) for key in other_keys):
                safe_other = dict(updated)
                for k in ("telemetry_mode_base", "telemetry_mode_loc", "telemetry_mode_env", "adv_loc_policy"):
                    safe_other[k] = int(safe_other.get(k) or 0)
                set_other = getattr(commands, "set_other_params_from_infos", None)
                if set_other is None:
                    result = await commands.set_other_params(
                        bool(safe_other["manual_add_contacts"]),
                        safe_other["telemetry_mode_base"],
                        safe_other["telemetry_mode_loc"],
                        safe_other["telemetry_mode_env"],
                        safe_other["adv_loc_policy"],
                    )
                else:
                    result = await set_other(safe_other)
                    if result.type == EventType.ERROR and safe_other.get("multi_acks") == current.get("multi_acks"):
                        result = await commands.set_other_params(
                            bool(safe_other["manual_add_contacts"]),
                            safe_other["telemetry_mode_base"],
                            safe_other["telemetry_mode_loc"],
                            safe_other["telemetry_mode_env"],
                            safe_other["adv_loc_policy"],
                        )
                if result.type == EventType.ERROR:
                    raise RuntimeError(f"STEP_ERR L6574: {result.payload}")

            if updated.get("device_pin") not in (None, ""):
                result = await commands.set_devicepin(int(updated["device_pin"]))
                if result.type == EventType.ERROR:
                    raise RuntimeError(f"STEP_ERR L6579: {result.payload}")

            if "gps_enabled" in values and updated.get("gps_enabled") != current.get("gps_enabled"):
                result = await commands.set_custom_var(
                    "gps", "1" if updated["gps_enabled"] else "0"
                )
                if result.type == EventType.ERROR:
                    raise RuntimeError(f"STEP_ERR L6586: {result.payload}")
            if updated.get("gps_interval") not in (None, ""):
                result = await commands.set_custom_var(
                    "gps_interval", str(updated["gps_interval"])
                )
                if result.type == EventType.ERROR:
                    raise RuntimeError(f"STEP_ERR L6592: {result.payload}")
            if "auto_add_flags" in values and updated.get("auto_add_flags") != current.get("auto_add_flags"):
                set_auto_add = getattr(commands, "set_autoadd_config", None)
                if set_auto_add is None:
                    raise RuntimeError("This MeshCore version cannot edit auto-add settings")
                result = await set_auto_add(updated["auto_add_flags"])
                if result.type == EventType.ERROR and "ILLEGAL_ARG" in str(result.payload):
                    result = await commands.set_other_params(not bool(updated["auto_add_flags"] & 2), int(updated.get("telemetry_mode_base") or 0), int(updated.get("telemetry_mode_loc") or 0), int(updated.get("telemetry_mode_env") or 0), int(updated.get("adv_loc_policy") or 0))
                if result.type == EventType.ERROR:
                    raise RuntimeError(f"STEP_ERR L6601: {result.payload}")
            if "path_hash_mode" in values and updated.get("path_hash_mode") != current.get("path_hash_mode"):
                set_path_hash = getattr(commands, "set_path_hash_mode", None)
                if set_path_hash is None:
                    raise RuntimeError("This MeshCore version cannot edit path hash mode")
                result = await set_path_hash(updated["path_hash_mode"])
                if result.type == EventType.ERROR:
                    raise RuntimeError(f"STEP_ERR L6608: {result.payload}")

            refreshed = await commands.send_appstart()
            if refreshed.type == EventType.ERROR:
                raise RuntimeError(str(refreshed.payload))
            return web.json_response(refreshed.payload)
    except ValueError as error:
        return web.json_response({"error": str(error)}, status=400)
    except Exception as error:
        log_to_dash(f"Device settings update error: {error}")
        return web.json_response({"error": str(error)}, status=409)


async def device_action_handler(request):
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)
    try:
        payload = await request.json()
        action = payload.get("action")
        commands = meshcore_instance.commands
        async with paced_hardware_lock():
            if action == "sync_time":
                result = await commands.set_time(int(datetime.now().timestamp()))
            elif action == "reboot":
                result = await commands.reboot()
            elif action in ("advert_zero_hop", "advert_flood"):
                result = await commands.send_advert(flood=action == "advert_flood")
            elif action == "stats":
                stats_type = payload.get("stats_type", "radio")
                methods = {
                    "core": "get_stats_core",
                    "radio": "get_stats_radio",
                    "packets": "get_stats_packets",
                }
                method = getattr(commands, methods.get(stats_type, ""), None)
                if method is None:
                    return web.json_response({"error": "This firmware does not support these statistics"}, status=501)
                result = await method()
            elif action == "telemetry":
                method = getattr(commands, "get_self_telemetry", None)
                if method is None:
                    return web.json_response({"error": "This firmware does not support telemetry"}, status=501)
                result = await method()
            elif action == "delete_paths":
                reset_path = getattr(commands, "reset_path", None)
                if reset_path is None:
                    return web.json_response({"error": "This MeshCore version cannot reset paths"}, status=501)
                count = 0
                for entry in app_state["contacts"].values():
                    contact = entry.get("contact", entry) if isinstance(entry, dict) else {}
                    public_key = contact.get("public_key") if isinstance(contact, dict) else None
                    if not public_key:
                        continue
                    result = await reset_path(public_key)
                    if result.type == EventType.ERROR:
                        raise RuntimeError(f"STEP_ERR line: {result.payload}")
                    count += 1
                return web.json_response({"message": f"Reset paths for {count} contacts."})
            elif action == "cli":
                cmd_text = str(payload.get("command") or "").strip()
                if not cmd_text:
                    return web.json_response({"error": "Enter a CLI command"}, status=400)
                run_cli = getattr(commands, "run_cli_command", None)
                if run_cli is None:
                    return web.json_response({"error": "This MeshCore version does not support CLI commands"}, status=501)
                res = await asyncio.wait_for(run_cli(cmd_text), timeout=10)
                if getattr(res, "type", None) == EventType.ERROR:
                    err_pl = getattr(res, "payload", None)
                    err_msg = err_pl.get("reason") if isinstance(err_pl, dict) and err_pl.get("reason") else str(err_pl or "unsupported")
                    return web.json_response({"error": f"Error: {err_msg}"}, status=400)
                pl = getattr(res, "payload", None)
                if isinstance(pl, dict):
                    out_str = str(pl.get("text") or pl.get("response") or pl.get("msg") or json.dumps(pl, default=str)).strip()
                elif isinstance(pl, str):
                    out_str = pl.strip()
                else:
                    out_str = "OK"
                log_to_dash(f"Device CLI [{cmd_text}] -> {out_str}")
                return web.json_response({"message": f"Executed: {cmd_text}", "output": out_str})
            elif action == "refresh_contacts":
                app_state["contacts"] = await get_contacts_snapshot(meshcore_instance)
                return web.json_response({"message": f"Loaded {len(app_state['contacts'])} contacts."})
            else:
                return web.json_response({"error": "Unknown device action"}, status=400)
        if result.type == EventType.ERROR:
            return web.json_response({"error": str(result.payload)}, status=502)
        return web.json_response({"message": "Device action completed.", "result": result.payload})
    except Exception as error:
        log_to_dash(f"Device action failed: {error}")
        return web.json_response({"error": str(error)}, status=502)


async def _set_livemap_service(action: str) -> tuple[bool, str]:
    if action == "status":
        p_chk = await asyncio.create_subprocess_exec(
            "systemctl", "is-active", "meshcore-live-map.service",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, _ = await p_chk.communicate()
        running = out.decode("utf-8", "ignore").strip() == "active"
        return running, ("running" if running else "paused")
    proc = await asyncio.create_subprocess_exec(
        "systemctl", action, "meshcore-live-map.service",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(err.decode("utf-8", "ignore").strip() or f"Failed to {action} live map")
    if action == "start":
        for _ in range(25):
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", 47320), timeout=0.3)
                w.close()
                await w.wait_closed()
                break
            except Exception:
                await asyncio.sleep(0.25)
        return True, "running"
    return False, "paused"

async def livemap_service_handler(request):
    data = await read_json_object(request) or {}
    action = str(data.get("action") or "status").strip().lower()
    if action not in {"start", "stop", "status"}:
        return web.json_response({"error": "action must be start, stop, or status"}, status=400)
    try:
        running, st = await _set_livemap_service(action)
        return web.json_response({"ok": True, "running": running, "status": st})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


async def cpu_temp_handler(request):
    value = await asyncio.to_thread(cpu_temperature_f)
    return web.json_response({"temperature_f": value})


async def noise_floor_handler(request):
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"connected": False}, status=503)
    cached = app_state.get("noise_floor")
    if isinstance(cached, dict) and (time.time() - float(cached.get("time") or 0)) < 1.5:
        return web.json_response({"connected": True, **cached})
    method = getattr(meshcore_instance.commands, "get_stats_radio", None)
    if method is None:
        return web.json_response({"error": "This firmware does not support radio statistics"}, status=501)
    try:
        async def _read_nf():
            async with paced_hardware_lock():
                return await asyncio.wait_for(method(), timeout=6.0)
        result = await asyncio.wait_for(_read_nf(), timeout=8.0)
        if result is not None and result.type != EventType.ERROR and isinstance(result.payload, dict):
            pl = result.payload.get("stats") if isinstance(result.payload.get("stats"), dict) else result.payload
            noise = pl.get("noise_floor")
            if not isinstance(noise, (int, float)) or noise == 0:
                for alt_k in ("last_rssi", "rssi", "nf"):
                    v = pl.get(alt_k)
                    if isinstance(v, (int, float)) and v != 0:
                        noise = v
                        break
            if isinstance(noise, (int, float)) and noise != 0:
                app_state["noise_floor"] = {
                    "noise_floor": noise,
                    "last_rssi": pl.get("last_rssi"),
                    "last_snr": pl.get("last_snr"),
                    "time": time.time(),
                }
    except Exception as error:
        pass
    return web.json_response({"connected": True, **(app_state.get("noise_floor") or {})})


async def device_gpx_export_handler(request):
    export_type = request.query.get("type", "all")
    if export_type not in {"repeaters", "contacts", "all"}:
        return web.json_response({"error": "Unknown GPX export type"}, status=400)

    root = ET.Element("gpx", {"version": "1.1", "creator": "MeshCore Dashboard", "xmlns": "http://www.topografix.com/GPX/1/1"})
    count = 0
    for node_id, entry in app_state["contacts"].items():
        contact = entry.get("contact", entry) if isinstance(entry, dict) else {}
        if not isinstance(contact, dict):
            contact = {}
        node_type = contact.get("type", entry.get("type") if isinstance(entry, dict) else None)
        if export_type == "repeaters" and str(node_type) != "2":
            continue
        if export_type == "contacts" and str(node_type) == "2":
            continue
        coordinates = coordinates_from_entry(entry)
        if not coordinates:
            continue
        waypoint = ET.SubElement(root, "wpt", {"lat": f"{coordinates[0]:.7f}", "lon": f"{coordinates[1]:.7f}"})
        ET.SubElement(waypoint, "name").text = display_name(node_id, entry)
        ET.SubElement(waypoint, "type").text = {"1": "User", "2": "Repeater", "3": "Room server", "4": "Sensor"}.get(str(node_type), "MeshCore peer")
        count += 1
    if not count:
        return web.json_response({"error": "No contacts with coordinates are available to export"}, status=404)
    content = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    filename = f"meshcore_{export_type}.gpx"
    return web.Response(
        body=content,
        content_type="application/gpx+xml",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


async def connect_handler(request):
    try:
        data = await request.json()
    except Exception:
        data = {}

    connection_type = data.get("connection_type", "bluetooth")
    ble_mac = str(data.get("ble_mac", "")).strip()
    ble_pin = str(data.get("ble_pin", "")).strip()
    serial_port = str(data.get("serial_port", "")).strip()

    if connection_type not in {"bluetooth", "serial"}:
        return web.json_response({"error": "Invalid connection type"}, status=400)
    if connection_type == "bluetooth" and not ble_mac:
        return web.json_response({"error": "Scan and select a Bluetooth device"}, status=400)
    if connection_type == "serial" and not serial_port:
        return web.json_response({"error": "Scan and select a serial port"}, status=400)

    app_state["connection_type"] = connection_type
    app_state["ble_mac"] = ble_mac
    app_state["ble_pin"] = ble_pin
    app_state["serial_port"] = serial_port
    app_config["connection"] = {
        "type": connection_type,
        "ble_mac": ble_mac,
        "ble_pin": ble_pin,
        "serial_port": serial_port,
    }
    if data.get("model"):
        selected_model = str(data["model"]).strip()
        if selected_model:
            app_state["selected_model"] = selected_model
            app_config["model"] = selected_model
    try:
        write_app_config(app_config)
    except OSError as error:
        log_to_dash(f"Failed to save connection settings to config.json: {error}")

    app_state["auto_reconnect"] = True
    await connect_hardware()
    return web.json_response({"is_connected": app_state["is_connected"]})


async def disconnect_handler(request):
    app_state["auto_reconnect"] = False
    await disconnect_hardware()
    return web.json_response({"is_connected": False})


async def clear_device_handler(request):
    """Clear the stored Bluetooth device to prevent auto-connect attempts."""
    app_state["ble_mac"] = ""
    app_state["ble_pin"] = ""
    app_config["connection"]["ble_mac"] = ""
    app_config["connection"]["ble_pin"] = ""
    try:
        write_app_config(app_config)
        log_to_dash("Cleared stored Bluetooth device")
        return web.json_response({"success": True, "message": "Bluetooth device cleared"})
    except OSError as error:
        log_to_dash(f"Failed to clear device settings: {error}")
        return web.json_response({"error": str(error)}, status=500)


async def forget_device_handler(request):
    """Remove a device from the known_devices list."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    
    device_mac = str(data.get("device_mac", "")).strip()
    if not device_mac:
        return web.json_response({"error": "Device MAC address required"}, status=400)
    
    known_devices = list(app_state.get("known_devices", []))
    is_known = device_mac in known_devices
    is_configured = device_mac == app_state["ble_mac"]
    if is_known or is_configured:
        if is_known:
            known_devices.remove(device_mac)
        names = dict(app_config["known_device_names"])
        names.pop(device_mac, None)
        updated_config = {**app_config, "known_devices": known_devices, "known_device_names": names}
        if is_configured:
            updated_config["connection"] = {
                **app_config["connection"],
                "ble_mac": "",
                "ble_pin": "",
            }
        try:
            write_app_config(updated_config)
            app_config.update(updated_config)
            app_state["known_devices"] = known_devices
            if is_configured:
                app_state["ble_mac"] = ""
                app_state["ble_pin"] = ""
            log_to_dash(f"Removed {device_mac} from known devices")
            return web.json_response({"success": True, "known_devices": known_devices})
        except OSError as error:
            log_to_dash(f"Failed to save known devices: {error}")
            return web.json_response({"error": str(error)}, status=500)
    
    return web.json_response({"success": True, "known_devices": known_devices})


async def transmit_handler(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    target = str(data.get("target", "")).strip()
    target_type = str(data.get("target_type", "node")).strip()
    message = str(data.get("text", "")).strip()

    if target_type not in {"node", "channel"} or not target or not message:
        return web.json_response({"error": "Target and message are required"}, status=400)
    if target_type == "node":
        entry = app_state["contacts"].get(target)
        contact = entry.get("contact", entry) if isinstance(entry, dict) else {}
        if isinstance(contact, dict) and str(contact.get("type", "")) == "2":
            return web.json_response(
                {"error": "Direct messages to repeater nodes are not supported"},
                status=400,
            )
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected"}, status=503)

    try:
        async with paced_hardware_lock():
            result, pending_delivery, hops = await send_to_target_with_pending_confirmation(
                target, target_type, message
            )
        if result.type == EventType.ERROR:
            return web.json_response({"error": str(result.payload)}, status=500)
        sent_message = add_chat_message(target_type, target, "outgoing", message)
        update_chat_message_status(sent_message, "sent")
        schedule_delivery_status_update(sent_message, pending_delivery, hops)
        record_trace_event(
            "direct" if target_type == "node" else "channel",
            "outbound",
            target,
        )
        log_to_dash(f"{target_type.title()} message sent to {target}")
        return web.json_response({"success": True})
    except Exception as error:
        log_to_dash(f"Transmit error: {error}")
        return web.json_response({"error": str(error)}, status=500)


def _restart_bluetooth_stack():
    for cmd in (
        ["rfkill", "unblock", "bluetooth"],
        ["systemctl", "restart", "bluetooth"],
        ["bluetoothctl", "power", "on"],
    ):
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
        except Exception:
            pass


async def auto_connect_hardware():
    # Keeps retrying so the bot recovers when the radio is unplugged or reboots.
    ble_fail_streak = 0
    while True:
        try:
            # A dropped serial/BLE link leaves is_connected stuck on True otherwise.
            if app_state["is_connected"] and meshcore_instance is not None:
                if getattr(meshcore_instance, "is_connected", True) is False:
                    log_to_dash("Device link lost; reconnecting...")
                    app_state["is_connected"] = False
                    _NOAA_LOGGED_IN_ROOMS.clear()
            if app_state["auto_reconnect"] and not app_state["is_connected"] and not connection_lock.locked():
                if app_state["connection_type"] == "bluetooth":
                    target = (app_state["ble_mac"] or "").strip()
                    if target:
                        log_to_dash(f"Auto-connecting to configured Bluetooth device {target}...")
                        await connect_hardware()
                        if app_state["is_connected"]:
                            ble_fail_streak = 0
                            _NOAA_LOGGED_IN_ROOMS.clear()
                        else:
                            ble_fail_streak += 1
                            if ble_fail_streak >= 2:
                                log_to_dash("Bluetooth reconnect failed twice; restarting bluetooth service...")
                                await asyncio.to_thread(_restart_bluetooth_stack)
                                ble_fail_streak = 0
                else:
                    target = app_state["serial_port"]
                    if target == DEFAULT_SERIAL_PORT and not os.path.exists(target):
                        target = ""
                    if target:
                        log_to_dash(f"Auto-connecting to serial port {target}...")
                        await connect_hardware()
            await asyncio.sleep(AUTO_RECONNECT_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log_to_dash(f"Auto-connect error: {error}")
            await asyncio.sleep(AUTO_RECONNECT_INTERVAL_SECONDS)


async def on_startup(app):
    if "_mqtt_bridge_heartbeat_loop" in globals():
        asyncio.create_task(_mqtt_bridge_heartbeat_loop())
    try:
        cache_p = Path("/root/Meshcore-Ollama-bot/peers_cache.json")
        if cache_p.exists():
            cached = json.loads(cache_p.read_text(encoding="utf-8"))
            if isinstance(cached.get("contacts"), dict) and not app_state.get("contacts"):
                app_state["contacts"] = cached["contacts"]
            if isinstance(cached.get("channels"), list) and not app_state.get("channels"):
                app_state["channels"] = cached["channels"]
    except Exception:
        pass
    app["telemetry_task"] = asyncio.create_task(telemetry_loop())
    app["ollama_task"] = asyncio.create_task(update_available_models())
    app["ollama_schedule_task"] = asyncio.create_task(ollama_schedule_loop())
    app["connection_task"] = asyncio.create_task(auto_connect_hardware())
    app["bot_bcast_task"] = asyncio.create_task(_bot_exact_hms_loop(lambda: globals().get("app_config", {})))
    app["noaa_task"] = asyncio.create_task(_noaa_exact_hms_loop(lambda: globals().get("app_config", {}), send_noaa_channel_message))


async def on_cleanup(app):
    mac = (app_state.get("ble_mac") or "").strip()
    try:
        await asyncio.wait_for(disconnect_hardware(), timeout=3.0)
    except Exception:
        pass
    if mac:
        try:
            subprocess.run(["bluetoothctl", "disconnect", mac], capture_output=True, timeout=3)
        except Exception:
            pass
    for task in (
        app["connection_task"], app["telemetry_task"], app["ollama_task"],
        app["ollama_schedule_task"], app["noaa_task"],
    ):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    await disconnect_hardware()
    executor.shutdown(wait=False)


AUTH_PATH = CONFIG_DIR / "meshcore-ollama-bot" / "dashboard_auth.json"
DEFAULT_DASHBOARD_PASSWORD = "orangepi"
AUTH_COOKIE = "madhat_session"
AUTH_SESSION_SECONDS = 30 * 24 * 3600
AUTH_PUBLIC_PATHS = {"/login", "/api/login", "/api/forgot", "/api/reset"}
PASSWORD_MIN_LENGTH = 4
PASSWORD_MAX_LENGTH = 128
RESET_CODE_SECONDS = 600
RESET_CODE_ATTEMPTS = 5
auth_failures = defaultdict(list)
reset_state = {"code": None, "expires": 0.0, "attempts": 0, "requested": 0.0}


def hash_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 200_000).hex()


def save_auth(password):
    salt = secrets.token_hex(16)
    auth = {"salt": salt, "hash": hash_password(password, salt), "secret": secrets.token_hex(32)}
    AUTH_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = AUTH_PATH.with_suffix(".tmp")
    fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(auth, handle)
    os.replace(temp_path, AUTH_PATH)
    return auth


def load_auth():
    try:
        auth = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
        if all(isinstance(auth.get(key), str) for key in ("salt", "hash", "secret")):
            return auth
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    return save_auth(DEFAULT_DASHBOARD_PASSWORD)


def check_password(password):
    auth = load_auth()
    return hmac.compare_digest(hash_password(password, auth["salt"]), auth["hash"])


def make_session_token():
    expires = str(int(time.time()) + AUTH_SESSION_SECONDS)
    signature = hmac.new(load_auth()["secret"].encode(), expires.encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{signature}"


def valid_session_token(token):
    expires, _, signature = (token or "").partition(".")
    if not expires.isdigit() or int(expires) < time.time():
        return False
    expected = hmac.new(load_auth()["secret"].encode(), expires.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)


def auth_rate_limited(request, record=False):
    now = time.time()
    attempts = [stamp for stamp in auth_failures[request.remote] if now - stamp < 300]
    auth_failures[request.remote] = attempts
    if record:
        attempts.append(now)
    return len(attempts) >= 5


def login_response(token):
    response = web.json_response({"ok": True})
    response.set_cookie(
        AUTH_COOKIE, token, max_age=AUTH_SESSION_SECONDS, httponly=True, samesite="Strict", path="/"
    )
    return response


@web.middleware
async def auth_middleware(request, handler):
    if (request.path == "/api/noaa-alert" or request.path.startswith("/api/mediamesh/")) and request.remote in ("127.0.0.1", "::1"):
        return await handler(request)
    if request.path in AUTH_PUBLIC_PATHS or valid_session_token(request.cookies.get(AUTH_COOKIE)):
        return await handler(request)
    if request.path.startswith("/api/"):
        return web.json_response({"error": "Login required"}, status=401)
    raise web.HTTPFound("/login")


async def read_auth_json(request):
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


async def login_page_handler(request):
    return web.Response(text=LOGIN_PAGE, content_type="text/html")


async def login_handler(request):
    if auth_rate_limited(request):
        return web.json_response({"error": "Too many attempts. Try again in a few minutes."}, status=429)
    data = await read_auth_json(request)
    password = data.get("password")
    if not isinstance(password, str) or not check_password(password):
        auth_rate_limited(request, record=True)
        return web.json_response({"error": "Wrong password"}, status=401)
    auth_failures.pop(request.remote, None)
    return login_response(make_session_token())


async def change_password_handler(request):
    if auth_rate_limited(request):
        return web.json_response({"error": "Too many attempts. Try again in a few minutes."}, status=429)
    data = await read_auth_json(request)
    current_password = data.get("current_password")
    password = data.get("new_password")
    confirmation = data.get("confirm_password")
    if not all(isinstance(value, str) for value in (current_password, password, confirmation)):
        return web.json_response(
            {"error": "Current password, new password, and confirmation are required"}, status=400
        )
    if not check_password(current_password):
        auth_rate_limited(request, record=True)
        return web.json_response({"error": "Current password is incorrect"}, status=401)
    auth_failures.pop(request.remote, None)
    if len(password) < PASSWORD_MIN_LENGTH or len(password) > PASSWORD_MAX_LENGTH:
        return web.json_response(
            {"error": f"Password must be {PASSWORD_MIN_LENGTH}-{PASSWORD_MAX_LENGTH} characters"},
            status=400,
        )
    if password != confirmation:
        return web.json_response({"error": "New passwords do not match"}, status=400)
    save_auth(password)
    log_to_dash("Dashboard password was changed")
    return login_response(make_session_token())


async def logout_handler(request):
    response = web.HTTPFound("/login")
    response.del_cookie(AUTH_COOKIE, path="/")
    raise response


async def forgot_password_handler(request):
    now = time.time()
    if now - reset_state["requested"] < 60:
        return web.json_response({"error": "Wait a minute before requesting another code."}, status=429)
    if not meshcore_instance or not app_state["is_connected"]:
        return web.json_response({"error": "MeshCore is not connected, so the code cannot be sent."}, status=503)
    admins = app_config["bot"].get("admins", [])
    if not admins:
        return web.json_response({"error": "No bot.admins configured to receive the code."}, status=400)
    reset_state["requested"] = now
    code = f"{secrets.randbelow(1_000_000):06d}"
    message = f"Dashboard password reset code: {code} (valid 10 min). Enter it on the login page with a new password."
    sent = 0
    for admin in admins:
        target = resolve_contact_id(admin)
        try:
            async with paced_hardware_lock():
                result = await send_to_target(target, "node", message)
            if result.type != EventType.ERROR:
                sent += 1
        except Exception as error:
            log_to_dash(f"Password reset DM to {admin} failed: {error}")
    if not sent:
        return web.json_response({"error": "Could not send the code to any admin."}, status=502)
    reset_state.update(code=code, expires=now + RESET_CODE_SECONDS, attempts=0)
    log_to_dash("Dashboard password reset code sent to admins")
    return web.json_response({"ok": True})


async def reset_password_handler(request):
    data = await read_auth_json(request)
    code = data.get("code")
    password = data.get("password")
    if not isinstance(code, str) or not isinstance(password, str):
        return web.json_response({"error": "Code and new password are required"}, status=400)
    if len(password) < PASSWORD_MIN_LENGTH or len(password) > PASSWORD_MAX_LENGTH:
        return web.json_response(
            {"error": f"Password must be {PASSWORD_MIN_LENGTH}-{PASSWORD_MAX_LENGTH} characters"},
            status=400,
        )
    if not reset_state["code"] or time.time() > reset_state["expires"]:
        return web.json_response({"error": "No valid reset code. Request a new one."}, status=400)
    reset_state["attempts"] += 1
    if not hmac.compare_digest(code.strip(), reset_state["code"]):
        if reset_state["attempts"] >= RESET_CODE_ATTEMPTS:
            reset_state["code"] = None
        return web.json_response({"error": "Wrong code"}, status=401)
    reset_state["code"] = None
    save_auth(password)
    log_to_dash("Dashboard password was reset")
    return login_response(make_session_token())


LOGIN_PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>MadHat Login</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b1020;color:#e6e9f2;font:16px system-ui,sans-serif}
form[hidden]{display:none}
.pwrap{position:relative;display:grid}.pwrap input{padding-right:44px}.eye{position:absolute;right:2px;top:2px;bottom:2px;width:40px;padding:0;background:none;border:0;color:#8fb0ff;font-size:18px;cursor:pointer}.eye.on{opacity:.6;text-decoration:line-through}
form{width:min(340px,90vw);padding:24px;border:1px solid #2b3556;border-radius:12px;background:#121a33;display:grid;gap:12px}
input,button{padding:10px;border-radius:8px;border:1px solid #2b3556;background:#0b1020;color:inherit;font:inherit}
button{background:#3b6cf6;border:0;cursor:pointer}a{color:#8fb0ff;cursor:pointer;font-size:14px}#msg{min-height:1.2em;font-size:14px;color:#ffb4b4}</style></head><body>
<form id="login"><h2 style="margin:0">MadHat Dashboard</h2>
<div class="pwrap"><input id="pw" type="password" placeholder="Password" autocomplete="current-password" autofocus><button type="button" class="eye" aria-label="Show password" aria-pressed="false">&#128065;</button></div>
<button>Log in</button><a id="forgot">Forgot password?</a><div id="msg"></div></form>
<form id="reset" hidden><h2 style="margin:0">Reset password</h2>
<div style="font-size:14px">A code was sent to the admin over the mesh. Enter it with a new password.</div>
<input id="code" placeholder="Reset code" inputmode="numeric" autocomplete="one-time-code">
<div class="pwrap"><input id="npw" type="password" placeholder="New password" autocomplete="new-password"><button type="button" class="eye" aria-label="Show password" aria-pressed="false">&#128065;</button></div>
<button>Set password</button><a id="back">Back to login</a><div id="msg2"></div></form>
<script>
const post=(u,b)=>fetch(u,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(b)}).then(async r=>({ok:r.ok,d:await r.json().catch(()=>({}))}));
const $=i=>document.getElementById(i);
document.querySelectorAll(".eye").forEach(b=>b.onclick=()=>{const i=b.previousElementSibling,show=i.type==="password";i.type=show?"text":"password";b.classList.toggle("on",show);b.setAttribute("aria-pressed",show);b.setAttribute("aria-label",show?"Hide password":"Show password")});
$("login").onsubmit=async e=>{e.preventDefault();const r=await post("/api/login",{password:$("pw").value});if(r.ok)location="/";else $("msg").textContent=r.d.error||"Login failed"};
$("forgot").onclick=async()=>{$("msg").textContent="Sending code...";const r=await post("/api/forgot",{});if(r.ok){$("login").hidden=true;$("reset").hidden=false}else $("msg").textContent=r.d.error||"Failed"};
$("back").onclick=()=>{$("reset").hidden=true;$("login").hidden=false};
$("reset").onsubmit=async e=>{e.preventDefault();const r=await post("/api/reset",{code:$("code").value,password:$("npw").value});if(r.ok)location="/";else $("msg2").textContent=r.d.error||"Reset failed"};

document.addEventListener('click',e=>{document.querySelectorAll('details[open]').forEach(d=>{if(!d.contains(e.target)||e.target.closest('button,a,[role="menuitem"]'))d.open=false;});});

</script></body></html>"""



_NOAA_LOGGED_IN_ROOMS = set()


async def _send_noaa_room_messages(msg):
    if not meshcore_instance or not app_state.get("is_connected"):
        return
    rooms = (globals().get("app_config", {}).get("noaa") or {}).get("target_room_servers") or []
    if not isinstance(rooms, list) or not rooms:
        return

    commands = meshcore_instance.commands
    for room in rooms:
        if isinstance(room, str):
            target_id, password = room.strip(), ""
        elif isinstance(room, dict):
            target_id = str(room.get("target") or room.get("public_key") or room.get("name") or "").strip()
            password = str(room.get("password") or "")
        else:
            continue

        if not target_id or target_id == "YOUR_ROOM_SERVER_PUBKEY_OR_NAME":
            continue

        entry, contact = find_contact_entry(target_id)
        if contact is None:
            for cid, item in app_state.get("contacts", {}).items():
                c = item.get("contact", item) if isinstance(item, dict) else {}
                if isinstance(c, dict) and (
                    str(c.get("public_key", "")).lower().startswith(target_id.lower())
                    or display_name(cid, item).lower() == target_id.lower()
                ):
                    entry, contact = item, c
                    break

        if contact is None:
            log_to_dash(f"NOAA room server '{target_id}' not found in contacts")
            continue

        pubkey = str(contact.get("public_key") or target_id)
        room_label = display_name(pubkey, entry)
        try:
            async with paced_hardware_lock():
                if password and pubkey not in _NOAA_LOGGED_IN_ROOMS:
                    ev = await asyncio.wait_for(
                        commands.send_login_sync(contact, password, min_timeout=8),
                        timeout=25,
                    )
                    if ev is None or ev.type == EventType.ERROR:
                        log_to_dash(f"NOAA room server login failed for {room_label}")
                        continue
                    _NOAA_LOGGED_IN_ROOMS.add(pubkey)

                result, pending_delivery, hops = await send_to_target_with_pending_confirmation(
                    contact, "node", msg
                )
            if result.type == EventType.ERROR:
                _NOAA_LOGGED_IN_ROOMS.discard(pubkey)
                log_to_dash(f"NOAA transmit error to room server {room_label}: {result.payload}")
                continue
            sent_message = add_chat_message("node", pubkey, "outgoing", msg)
            update_chat_message_status(sent_message, "sent")
            schedule_delivery_status_update(sent_message, pending_delivery, hops)
            record_trace_event("node", "outbound", pubkey)
            log_to_dash(f"Broadcast NOAA packet to room server {room_label}")
        except Exception as err:
            _NOAA_LOGGED_IN_ROOMS.discard(pubkey)
            log_to_dash(f"NOAA room server error ({room_label}): {err}")


async def _send_noaa_node_messages(msg):
    nodes = (globals().get("app_config", {}).get("noaa") or {}).get("target_nodes") or []
    if not isinstance(nodes, list) or not nodes:
        return
    for item in nodes:
        tid = item.strip() if isinstance(item, str) else str(item.get("target") or "").strip()
        if not tid:
            continue
        entry, contact = find_contact_entry(tid)
        if contact is None:
            for cid, citem in app_state.get("contacts", {}).items():
                c = citem.get("contact", citem) if isinstance(citem, dict) else {}
                if isinstance(c, dict) and (
                    str(c.get("public_key", "")).lower().startswith(tid.lower())
                    or display_name(cid, citem).lower() == tid.lower()
                ):
                    entry, contact = citem, c
                    break
        if contact is None:
            log_to_dash(f"NOAA target node '{tid}' not in contacts")
            continue
        pk = str(contact.get("public_key") or tid)
        lbl = display_name(pk, entry)
        try:
            async with paced_hardware_lock():
                res, pend, hops = await send_to_target_with_pending_confirmation(contact, "node", msg)
            if res.type == EventType.ERROR:
                log_to_dash(f"NOAA node send error ({lbl}): {res.payload}")
                continue
            sm = add_chat_message("node", pk, "outgoing", msg)
            update_chat_message_status(sm, "sent")
            schedule_delivery_status_update(sm, pend, hops)
            record_trace_event("node", "outbound", pk)
            log_to_dash(f"Broadcast NOAA packet to node {lbl}")
        except Exception as err:
            log_to_dash(f"NOAA node error ({lbl}): {err}")


async def send_noaa_channel_message(ch, message):
    if not meshcore_instance or not app_state.get("is_connected"):
        return
    msg = str(message)[:155]
    ch_int = int(ch)
    if ch_int >= 0:
        target = str(ch_int)
        async with paced_hardware_lock():
            result, pending_delivery, hops = await send_to_target_with_pending_confirmation(
                target, "channel", msg
            )
        if result.type == EventType.ERROR:
            log_to_dash(f"NOAA transmit error on channel {target}: {result.payload}")
        else:
            sent_message = add_chat_message("channel", target, "outgoing", msg)
            update_chat_message_status(sent_message, "sent")
            schedule_delivery_status_update(sent_message, pending_delivery, hops)
            record_trace_event("channel", "outbound", target)
            log_to_dash(f"NOAA message sent to channel {target}")

    chs = (globals().get("app_config", {}).get("noaa") or {}).get("target_channels") or []
    if ch_int < 0 or not chs or ch_int == int(chs[0]):
        await _send_noaa_room_messages(msg)
        await _send_noaa_node_messages(msg)


async def noaa_alert_handler(request):
    if request.remote not in ("127.0.0.1", "::1"):
        return web.json_response({"error": "Localhost only"}, status=403)
    alert_text = (await request.text()).strip()
    if alert_text and meshcore_instance and app_state.get("is_connected"):
        cfg = globals().get("app_config", {})
        noaa_cfg = cfg.get("noaa", {})
        chs = noaa_cfg.get("target_channels")
        if isinstance(chs, list):
            channels = chs if chs else ([-1] if (noaa_cfg.get("target_room_servers") or noaa_cfg.get("target_nodes")) else [])
        else:
            channels = [5]
        packets = split_into_packets(f"NOAA: {alert_text}", max_len=145, max_packets=6)
        for ch in channels:
            for idx, pkt in enumerate(packets, start=1):
                prefix = f"[{idx}/{len(packets)}] " if len(packets) > 1 else ""
                await send_noaa_channel_message(int(ch), f"{prefix}{pkt}")
                if idx < len(packets):
                    await asyncio.sleep(30.0)
    return web.json_response({"ok": True})


async def noaa_test_handler(request):
    cfg = globals().get("app_config", {})
    try:
        summary = await trigger_noaa_now(cfg, send_noaa_channel_message)
        if summary:
            return web.json_response({"ok": True, "summary": summary})
        return web.json_response({"ok": True, "summary": "Capture finished (no speech decoded)"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


import struct as _sdr_struct

_SDR_ACTIVE_PROC = None
_SDR_ACTIVE_FREQ = ""

def _wav_stream_header(sample_rate=22050):
    byte_rate = sample_rate * 2
    data_size = 0x7FFFF000
    return _sdr_struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", data_size + 36, b"WAVE",
        b"fmt ", 16, 1, 1, sample_rate, byte_rate, 2, 16,
        b"data", data_size
    )

async def _stop_sdr_stream_proc():
    global _SDR_ACTIVE_PROC, _SDR_ACTIVE_FREQ
    proc = _SDR_ACTIVE_PROC
    _SDR_ACTIVE_PROC = None
    _SDR_ACTIVE_FREQ = ""
    if proc is not None:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
    try:
        subprocess.run(["sudo", "-n", "pkill", "-9", "-x", "rtl_fm"], capture_output=True)
    except Exception:
        pass
    if (app_config.get("noaa") or {}).get("enabled", True):
        try:
            subprocess.run(["sudo", "-n", "systemctl", "start", "noaa-same.service"], capture_output=True)
        except Exception:
            pass

async def sdr_stream_handler(request):
    global _SDR_ACTIVE_PROC, _SDR_ACTIVE_FREQ
    freq = str(request.query.get("freq", "162.475M")).strip()
    mod = str(request.query.get("mod", "fm")).strip().lower()
    if mod not in ("fm", "wbfm", "am"):
        mod = "fm"
    try:
        gain = max(0, min(50, int(float(request.query.get("gain", 40)))))
    except Exception:
        gain = 40
    try:
        squelch = max(0, min(200, int(float(request.query.get("squelch", 0)))))
    except Exception:
        squelch = 0
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?[kKmMgG]?", freq):
        return web.json_response({"error": "Invalid frequency"}, status=400)

    await _stop_sdr_stream_proc()
    try:
        subprocess.run(["systemctl", "is-active", "--quiet", "noaa-same.service"]).returncode == 0 and subprocess.run(["sudo", "-n", "systemctl", "stop", "noaa-same.service"], capture_output=True)
        subprocess.run(["sudo", "-n", "pkill", "-9", "-x", "rtl_fm"], capture_output=True)
        await asyncio.sleep(0.4)
    except Exception:
        pass

    sample_rate = 32000 if mod == "wbfm" else 22050
    sq_arg = f"-l {squelch}" if squelch > 0 else ""
    shell_cmd = (
        f"rtl_fm -f {freq} -M {mod} -s {sample_rate} -g {gain} {sq_arg} - | "
        f"ffmpeg -hide_banner -loglevel error -f s16le -ar {sample_rate} -ac 1 -i pipe:0 -af 'highpass=f=200,lowpass=f=3500,volume=4.0' -ar 44100 -ac 1 -f mp3 -b:a 64k -flush_packets 1 pipe:1"
    )

    try:
        proc = await asyncio.create_subprocess_shell(
            shell_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except Exception as err:
        await _stop_sdr_stream_proc()
        return web.json_response({"error": f"Failed to start SDR stream: {err}"}, status=500)

    _SDR_ACTIVE_PROC = proc
    _SDR_ACTIVE_FREQ = f"{freq} ({mod.upper()})"
    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "audio/mpeg",
            "Cache-Control": "no-store, no-cache",
            "X-Accel-Buffering": "no",
        },
    )
    await resp.prepare(request)
    try:
        while True:
            chunk = await proc.stdout.read(2048)
            if not chunk:
                break
            await resp.write(chunk)
    except (asyncio.CancelledError, ConnectionResetError, Exception):
        pass
    finally:
        if _SDR_ACTIVE_PROC is proc:
            await _stop_sdr_stream_proc()
    return resp

async def sdr_stop_handler(request):
    await _stop_sdr_stream_proc()
    return web.json_response({"ok": True})

async def sdr_scan_handler(request):
    data = await read_json_object(request) or {}
    span = str(data.get("span", "162.35M:162.60M:5k")).strip()
    if not re.fullmatch(r"[0-9.]+[kKmMgG]?:[0-9.]+[kKmMgG]?:[0-9.]+[kKmMgG]?", span):
        return web.json_response({"error": "Use format start:stop:step, e.g. 162.35M:162.60M:5k"}, status=400)
    try:
        gain = max(0, min(50, int(float(data.get("gain", 40)))))
    except Exception:
        gain = 40

    await _stop_sdr_stream_proc()
    try:
        subprocess.run(["systemctl", "is-active", "--quiet", "noaa-same.service"]).returncode == 0 and subprocess.run(["sudo", "-n", "systemctl", "stop", "noaa-same.service"], capture_output=True)
        await asyncio.sleep(0.3)
        proc = await asyncio.create_subprocess_exec(
            "rtl_power", "-f", span, "-g", str(gain), "-i", "1", "-1", "-",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        bins = []
        for line in out.decode("utf-8", errors="ignore").splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 7:
                f_low = float(parts[2])
                f_step = float(parts[4])
                for idx, val in enumerate(parts[6:]):
                    try:
                        bins.append({"mhz": round((f_low + idx * f_step) / 1e6, 4), "db": round(float(val), 2)})
                    except ValueError:
                        pass
        return web.json_response({"ok": True, "bins": bins, "span": span})
    except Exception as err:
        return web.json_response({"error": f"Spectrum sweep failed: {err}"}, status=500)
    finally:
        if (app_config.get("noaa") or {}).get("enabled", True):
            subprocess.run(["sudo", "-n", "systemctl", "start", "noaa-same.service"], capture_output=True)


async def openwebrx_start_handler(request):
    await _stop_sdr_stream_proc()
    subprocess.run(["systemctl", "is-active", "--quiet", "noaa-same.service"]).returncode == 0 and subprocess.run(["sudo", "-n", "systemctl", "stop", "noaa-same.service"], capture_output=True)
    subprocess.run(["sudo", "-n", "pkill", "-9", "-x", "rtl_fm"], capture_output=True)
    await asyncio.sleep(0.4)
    res = subprocess.run(["sudo", "-n", "systemctl", "start", "openwebrx"], capture_output=True, text=True)
    if res.returncode != 0:
        return web.json_response({"error": res.stderr.strip() or "systemctl start openwebrx failed"}, status=500)
    for _ in range(16):
        await asyncio.sleep(0.35)
        try:
            with urllib.request.urlopen("http://" + "127.0.0.1" + ":8073/", timeout=1.0) as r:
                if r.status < 500:
                    return web.json_response({"ok": True})
        except Exception:
            pass
    return web.json_response({"ok": True})

async def openwebrx_stop_handler(request):
    subprocess.run(["sudo", "-n", "systemctl", "stop", "openwebrx"], capture_output=True)
    subprocess.run(["sudo", "-n", "pkill", "-9", "-f", "rtl_connector"], capture_output=True)
    await asyncio.sleep(0.4)
    if (app_config.get("noaa") or {}).get("enabled", True):
        subprocess.run(["sudo", "-n", "systemctl", "start", "noaa-same.service"], capture_output=True)
    return web.json_response({"ok": True})


async def _mqtt_bridge_heartbeat_loop():
    while True:
        try:
            if _get_mqtt_bridge_cfg().get("enabled") and (app_state.get("is_connected") or app_state.get("connected")):
                _publish_mqtt_bridge_status()
        except Exception:
            pass
        await asyncio.sleep(60)

async def mqtt_bridge_get_handler(request):
    return web.json_response({**_get_mqtt_bridge_cfg(), **MQTT_BRIDGE_STATS})

async def mqtt_bridge_post_handler(request):
    try:
        body = await request.json()
        cfg = app_config if "app_config" in globals() and isinstance(app_config, dict) else {}
        cfg["mqtt_bridge"] = {
            "enabled": bool(body.get("enabled", True)),
            "host": str(body.get("host") or "127.0.0.1").strip(),
            "port": int(body.get("port") or 1883),
            "topic_prefix": str(body.get("topic_prefix") or "meshcore/BDL").strip().strip("/"),
            "username": str(body.get("username") or "").strip(),
            "password": str(body.get("password") or ""),
        }
        if "write_app_config" in globals() and callable(write_app_config):
            write_app_config(cfg)
        else:
            target_cfg = CONFIG_FILE_PATH if "CONFIG_FILE_PATH" in globals() else Path("/root/Meshcore-Ollama-bot/config.json")
            target_cfg.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        _publish_mqtt_bridge_status()
        return web.json_response({"ok": True, **_get_mqtt_bridge_cfg(), **MQTT_BRIDGE_STATS})
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)

async def mqtt_bridge_test_handler(request):
    if not _publish_mqtt_bridge_status():
        return web.json_response({"error": MQTT_BRIDGE_STATS.get("last_error") or "Bridge disabled or unreachable"}, status=400)
    return web.json_response({"ok": True, **MQTT_BRIDGE_STATS})

def create_app():
    app = web.Application(middlewares=[auth_middleware])
    app.router.add_get("/login", login_page_handler)
    app.router.add_post("/api/login", login_handler)
    app.router.add_post("/api/forgot", forgot_password_handler)
    app.router.add_post("/api/reset", reset_password_handler)
    app.router.add_post("/api/password", change_password_handler)
    app.router.add_get("/logout", logout_handler)
    app.router.add_get("/", index_handler)
    app.router.add_get("/dashboard-logo.png", dashboard_logo_handler)
    app.router.add_get("/tiles/{source}/{z}/{x}/{y}.png", tile_handler)
    app.router.add_static("/assets/leaflet/", Path(__file__).resolve().parent / "assets" / "leaflet")
    app.router.add_static("/assets/sounds/", Path(__file__).resolve().parent / "assets" / "sounds")
    app.router.add_get("/api/status", status_handler)
    app.router.add_get("/api/config", config_handler)
    app.router.add_patch("/api/config", update_config_handler)
    app.router.add_get("/api/local-weather", local_weather_handler)
    app.router.add_post("/api/noaa-alert", noaa_alert_handler)
    app.router.add_post("/api/noaa-test", noaa_test_handler)
    app.router.add_post("/api/restart", restart_dashboard_handler)
    app.router.add_post("/api/update", update_app_handler)
    app.router.add_get("/api/update/check", check_for_update_handler)
    app.router.add_post("/api/bot-console", bot_console_handler)
    app.router.add_post("/api/bot-broadcast-test", bot_broadcast_test_handler)
    app.router.add_post("/api/ollama/toggle", ollama_toggle_handler)
    app.router.add_get("/api/ollama/models", ollama_models_handler)
    app.router.add_get("/api/ollama/models/progress", ollama_model_progress_handler)
    app.router.add_post("/api/ollama/models/pull", ollama_pull_model_handler)
    app.router.add_post("/api/ollama/models/delete", ollama_delete_model_handler)
    app.router.add_get("/api/peers", peers_handler)
    app.router.add_get("/api/peer-telemetry", peer_telemetry_handler)
    app.router.add_get("/api/autostart", autostart_handler)
    app.router.add_post("/api/autostart", update_autostart_handler)
    app.router.add_get("/api/tightvnc", tightvnc_handler)
    app.router.add_post("/api/tightvnc", update_tightvnc_handler)
    app.router.add_get("/api/logs", logs_handler)
    app.router.add_get("/api/sdr/stream", sdr_stream_handler)
    app.router.add_post("/api/openwebrx/start", openwebrx_start_handler)
    app.router.add_post("/api/openwebrx/stop", openwebrx_stop_handler)
    app.router.add_post("/api/sdr/stop", sdr_stop_handler)
    app.router.add_post("/api/sdr/scan", sdr_scan_handler)
    app.router.add_delete("/api/logs", clear_logs_handler)
    app.router.add_get("/api/scan/bluetooth", bluetooth_scan_handler)
    app.router.add_get("/api/scan/serial", serial_scan_handler)
    app.router.add_get("/api/chat-history", chat_history_handler)
    app.router.add_get("/api/noise-floor", noise_floor_handler)
    app.router.add_get("/api/cpu-temp", cpu_temp_handler)
    app.router.add_post("/api/livemap/service", livemap_service_handler)
    app.router.add_post("/api/chat-management", manage_chat_handler)
    app.router.add_post("/api/delete-target", delete_target_handler)
    app.router.add_post("/api/delete-message", delete_message_handler)
    app.router.add_post("/api/block-sender", block_sender_handler)
    app.router.add_post("/api/channels/add", add_channel_handler)
    app.router.add_post("/api/contacts/add", add_contact_handler)
    app.router.add_post("/api/contacts/add-heard", add_heard_contact_handler)
    app.router.add_post("/api/contacts/remove", remove_contact_handler)
    app.router.add_post("/api/contacts/ping", ping_contact_handler)
    app.router.add_post("/api/contacts/trace", trace_contact_handler)
    app.router.add_post("/api/contacts/path", contact_path_handler)
    app.router.add_post("/api/contacts/manage", manage_contact_handler)
    app.router.add_get("/api/livemap-feed", livemap_feed_handler)
    app.router.add_get("/api/fnb58", fnb58_handler)
    app.router.add_get("/api/fnb58/history", fnb58_history_handler)
    app.router.add_get("/api/led-banner", led_banner_get_handler)
    app.router.add_post("/api/led-banner", led_banner_post_handler)
    threading.Thread(target=_led_banner_worker, daemon=True).start()
    app.router.add_post("/api/fnb58/calibrate", fnb58_calibrate_handler)
    threading.Thread(target=lambda: asyncio.run(fnb58_ble_worker()), daemon=True).start()
    app.router.add_get("/api/device-settings", device_settings_handler)
    app.router.add_post("/api/device-settings/action", device_action_handler)
    app.router.add_get("/api/device-settings/export", device_gpx_export_handler)
    app.router.add_post("/api/connect", connect_handler)
    app.router.add_post("/api/disconnect", disconnect_handler)
    app.router.add_post("/api/clear-device", clear_device_handler)
    app.router.add_post("/api/forget-device", forget_device_handler)
    app.router.add_post("/api/transmit", transmit_handler)
    app.router.add_get("/api/mqtt-bridge", mqtt_bridge_get_handler)
    app.router.add_post("/api/mqtt-bridge", mqtt_bridge_post_handler)
    app.router.add_post("/api/mqtt-bridge/test", mqtt_bridge_test_handler)
    app.router.add_patch("/api/device-settings", update_device_settings_handler)
    from tak_mediamesh import register_tak_mediamesh_routes
    register_tak_mediamesh_routes(app, app_state)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--set-autostart" and sys.argv[2] in {"on", "off"}:
        set_autostart(sys.argv[2] == "on")
        sys.exit(0)
    if (
        not os.environ.pop("MESHC_OPS_RESTARTING", None)
        and should_auto_open_browser()
        and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    ):
        threading.Timer(
            1.0,
            lambda: webbrowser.open(
                f"http://127.0.0.1:{WEB_PORT}"
            ),
        ).start()
    web.run_app(create_app(), host=WEB_HOST, port=WEB_PORT)
