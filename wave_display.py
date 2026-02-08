import os
import time
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import requests
import ssl
import yaml
import bosesoundtouchapi


CONFIG_PATH = "config.yaml"


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data

config = load_config(CONFIG_PATH)

WAVE_IP = ""
HOST = config["HOST"]
STREAM_PORT = int(config["STREAM_PORT"])
STATUS_PORT = int(config["STATUS_PORT"])
MP3_PATH = config["MP3_PATH"]
USE_HTTPS = bool(config["USE_HTTPS"])
CERT_PATH = config["CERT_PATH"]
KEY_PATH = config["KEY_PATH"]
SCHEME = "https" if USE_HTTPS else "http"
STREAM_SCHEME = "http"
SILENT_VOLUME = int(config["SILENT_VOLUME"])
WEATHER_REFRESH_SECONDS = int(config["WEATHER_REFRESH_SECONDS"])
VOLUME_ENFORCE_SECONDS = int(config["VOLUME_ENFORCE_SECONDS"])
METAINT = int(config["METAINT"])
OPEN_METEO_URL = config["OPEN_METEO_URL"]
MAX_TITLE_LEN = int(config["MAX_TITLE_LEN"])
FALLBACK_TITLE = config["FALLBACK_TITLE"]


WEATHER_CODE_MAP = {
    0: "CLEAR",
    1: "MAINLY CLR",
    2: "PT CLDY",
    3: "OVERCAST",
    45: "FOG",
    48: "FREEZING FOG",
    51: "LIGHT DRIZZLE",
    53: "MODERATE DRIZZLE",
    55: "DENSE DRIZZLE",
    61: "LIGHT RAIN",
    63: "MODERATE RAIN",
    65: "HVY RAIN",
    66: "LIGHT FRZ RAIN",
    67: "HVY FRZ RAIN",
    71: "LIGHT SNOW",
    73: "MODERATE SNOW",
    75: "HVY SNOW",
    80: "LIGHT SHOWERS",
    81: "MODERATESHOWERS",
    82: "HVY SHWR",
    95: "T-STORM",
}

message_lock = threading.Lock()
current_title = "STARTING WEATHER..."

def device_discovery() -> str:
   discovery = bosesoundtouchapi.SoundTouchDiscovery()
   devices = discovery.DiscoverDevices()
   if not devices:
        print("No SoundTouch devices were discovered.")
        return

   print("Select a SoundTouch device:")
   indexed_devices = list(devices.items())
   for index, (device_key, device_value) in enumerate(indexed_devices, start=1):
       print(f"{index}. {device_key}: {device_value}")

   while True:
       raw_selection = input(f"Enter device number (1-{len(indexed_devices)}): ").strip()
       if not raw_selection.isdigit():
           print("Invalid selection. Enter a number.")
           continue

       selected_index = int(raw_selection)
       if not 1 <= selected_index <= len(indexed_devices):
           print("Selection out of range. Try again.")
           continue
       break

   selected_value = indexed_devices[selected_index - 1]
   selected_ip = selected_value[0][:-5]
   return selected_ip

# Determine a LAN-reachable IP for the SoundTouch to connect to.
def get_lan_ip() -> str:
    """
    Best-effort way to get your LAN IP so we can build the URL the Wave can reach.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()

# Convert Open-Meteo payload into a short display string.
def parse_open_meteo(data: dict) -> str:
    cur = data.get("current", {}) or {}
    daily = data.get("daily", {}) or {}

    temp_f = cur.get("temperature_2m")
    code = cur.get("weather_code")
    cond = WEATHER_CODE_MAP.get(code, "WEATHER")

    try:
        tmax = (daily.get("temperature_2m_max") or [None])[0]
        tmin = (daily.get("temperature_2m_min") or [None])[0]
    except Exception:
        tmax, tmin = None, None

    parts = []
    if temp_f is not None:
        parts.append(f"{round(float(temp_f))}F")
    parts.append(cond)

    if tmax is not None and tmin is not None:
        parts.append(f"H{round(float(tmax))}")
        parts.append(f"L{round(float(tmin))}")

    return " ".join(parts) if parts else FALLBACK_TITLE


# Normalize, uppercase, and length-limit the displayed title.
def clamp_title(s: str, max_len: int = MAX_TITLE_LEN) -> str:
    s = " ".join(s.strip().split())
    # Wave display tends to behave best with ASCII + uppercase
    s = s.upper().encode("ascii", errors="ignore").decode("ascii", errors="ignore")
    if not s:
        return FALLBACK_TITLE
    if len(s) > max_len:
        if max_len <= 3:
            return s[:max_len]
        s = s[: max_len - 3] + "..."
    return s

# Periodically refresh the current weather title.
def weather_updater_loop():
    global current_title

    while True:
        title = FALLBACK_TITLE
        try:
            r = requests.get(OPEN_METEO_URL, timeout=8)
            r.raise_for_status()
            title = parse_open_meteo(r.json())
        except Exception:
            title = FALLBACK_TITLE

        title = clamp_title(title)

        with message_lock:
            current_title = title

        time.sleep(WEATHER_REFRESH_SECONDS)


def main():
    print("Scanning for SoundTouch devices on the network...")
    WAVE_IP = device_discovery()
    print(f"Selected Wave device IP: {WAVE_IP}")
    LAN_IP = get_lan_ip()
    print(f"Local device IP: {LAN_IP}")
    
if __name__ == "__main__":
    main()
