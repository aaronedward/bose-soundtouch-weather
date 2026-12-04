import concurrent.futures
import html
import ipaddress
import os
import signal
import sys
import time
import json
import socket
import threading
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import requests
import ssl
import yaml
import bosesoundtouchapi


CONFIG_PATH = "config.yaml"


def load_config(path: str) -> dict:
    if not os.path.isfile(path):
        print(
            f"Startup error: missing '{path}'. Copy 'config.example.yaml' to '{path}' and edit as needed.",
            file=sys.stderr,
        )
        sys.exit(1)
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data


config = load_config(CONFIG_PATH)

WAVE_IP = str(config.get("WAVE_IP", "") or "").strip()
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
DISPLAY_WIDTH = max(1, int(config.get("DISPLAY_WIDTH", 14)))
FALLBACK_TITLE = config["FALLBACK_TITLE"]
DISABLE_POWER_SAVING = bool(config.get("DISABLE_POWER_SAVING", True))
RESTORE_POWER_SAVING_ON_EXIT = bool(config.get("RESTORE_POWER_SAVING_ON_EXIT", False))
AUTO_RESUME_FROM_STANDBY = bool(config.get("AUTO_RESUME_FROM_STANDBY", True))

UPNP_SOURCES = {"UPNP", "STORED_MUSIC_MEDIA_RENDERER"}


WEATHER_CODE_MAP = {
    0: ("CLEAR", "CLR"),
    1: ("CLEAR", "CLR"),
    2: ("PT CLDY", "CLDY", "CLD", "CL"),
    3: ("OVERCAST", "OVRC", "OVC", "OV"),
    45: ("FOG", "FG"),
    48: ("FRZ FOG", "FZFG", "FZG", "FG"),
    51: ("LT DRZL", "DRZL", "DRZ", "DR"),
    53: ("DRIZZLE", "DRZL", "DRZ", "DR"),
    55: ("HVY DRZL", "DRZL", "DRZ", "DR"),
    56: ("FRZ DRZL", "FZDR", "FZD", "DR"),
    57: ("FRZ DRZL", "FZDR", "FZD", "DR"),
    61: ("LT RAIN", "LTRN", "RAIN", "RN"),
    63: ("RAIN", "RN"),
    65: ("HVY RAIN", "HVYR", "HRN", "RN"),
    66: ("FRZ RAIN", "FZRN", "FZR", "RN"),
    67: ("FRZ RAIN", "FZRN", "FZR", "RN"),
    71: ("LT SNOW", "LTSN", "SNOW", "SN"),
    73: ("SNOW", "SN"),
    75: ("HVY SNOW", "HVYS", "HSN", "SN"),
    77: ("SNOW GRN", "SNWG", "SNOW", "SN"),
    80: ("LT SHWR", "SHWR", "SHW", "SH"),
    81: ("SHOWERS", "SHWR", "SHW", "SH"),
    82: ("HVY SHWR", "HVSH", "SHWR", "SHW", "SH"),
    85: ("SNW SHWR", "SNSH", "SNOW", "SN"),
    86: ("SNW SHWR", "SNSH", "SNOW", "SN"),
    95: ("T-STORM", "TSTM", "STM", "TS"),
    96: ("T-STORM", "TSTM", "STM", "TS"),
    99: ("T-STORM", "TSTM", "STM", "TS"),
}

message_lock = threading.Lock()
current_title = "STARTING WEATHER..."
manual_override = False
stop_event = threading.Event()


def strip_id3v2_header(data: bytes) -> bytes:
    """Strip a leading ID3v2 tag so looping the silent MP3 emits pure audio frames."""
    if len(data) < 10 or data[:3] != b"ID3":
        return data
    flags = data[5]
    tag_size = (
        ((data[6] & 0x7F) << 21)
        | ((data[7] & 0x7F) << 14)
        | ((data[8] & 0x7F) << 7)
        | (data[9] & 0x7F)
    )
    offset = 10 + tag_size + (10 if (flags & 0x10) else 0)
    return data[offset:] if 0 < offset < len(data) else data


def strip_xing_header(data: bytes) -> bytes:
    """Strip a leading Xing/Info VBR metadata frame so looping emits pure audio frames."""
    if len(data) < 64 or data[0] != 0xFF or (data[1] & 0xE0) != 0xE0:
        return data
    if b"Xing" not in data[:64] and b"Info" not in data[:64]:
        return data
    for i in range(40, min(len(data) - 3, 2048)):
        if data[i] == 0xFF and (data[i + 1] & 0xE0) == 0xE0:
            bitrate_idx = (data[i + 2] >> 4) & 0x0F
            sample_idx = (data[i + 2] >> 2) & 0x03
            if bitrate_idx not in (0, 15) and sample_idx != 3:
                return data[i:]
    return data


def validate_assets() -> bytes:
    """Verify required local media and TLS files exist, and load the silent MP3 bytes."""
    if not os.path.isfile(MP3_PATH) or os.path.getsize(MP3_PATH) == 0:
        raise FileNotFoundError(
            f"Missing or empty MP3_PATH '{MP3_PATH}'. Provide a valid silent MP3 file, or generate one with:\n"
            f"  ffmpeg -f lavfi -i anullsrc=r=44100:cl=stereo -t 600 -q:a 9 -acodec libmp3lame {MP3_PATH}"
        )

    if USE_HTTPS:
        missing = [p for p in (CERT_PATH, KEY_PATH) if not os.path.isfile(p)]
        if missing:
            raise FileNotFoundError(
                f"USE_HTTPS is true, but missing TLS file(s): {', '.join(missing)}. Generate self-signed certs with:\n"
                f"  mkdir -p {os.path.dirname(CERT_PATH) or '.'} && "
                f"openssl req -x509 -newkey rsa:2048 -keyout {KEY_PATH} -out {CERT_PATH} "
                f"-days 365 -nodes -subj '/CN=localhost'"
            )

    with open(MP3_PATH, "rb") as f:
        return strip_xing_header(strip_id3v2_header(f.read()))


def probe_soundtouch_ip(ip: str, timeout: float = 1.5) -> str | None:
    """Return the SoundTouch device name if ip:8090/info responds cleanly, else None."""
    try:
        resp = requests.get(f"http://{ip}:8090/info", timeout=timeout)
        if resp.status_code != 200:
            return None
        root = ET.fromstring(resp.text)
        if root.tag != "info":
            return None
        name_el = root.find("name")
        return (name_el.text or "").strip() if name_el is not None else "SoundTouch"
    except Exception:
        return None


def scan_subnet_soundtouch(lan_ip: str) -> dict[str, str]:
    """Fallback HTTP :8090/info scan across the local /24 subnet when mDNS fails."""
    try:
        network = ipaddress.ip_network(f"{lan_ip}/24", strict=False)
    except ValueError:
        return {}

    hosts = [str(host) for host in network.hosts() if str(host) != lan_ip]
    found: dict[str, str] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as executor:
        future_to_ip = {executor.submit(probe_soundtouch_ip, ip, 0.8): ip for ip in hosts}
        for future in concurrent.futures.as_completed(future_to_ip):
            ip = future_to_ip[future]
            name = future.result()
            if name:
                found[f"{ip}:8090"] = name
    return dict(sorted(found.items()))


def device_discovery(lan_ip: str = "") -> str:
    """Discover SoundTouch devices via mDNS with an HTTP /24 fallback; auto-select if one is found."""
    discovery = bosesoundtouchapi.SoundTouchDiscovery()
    devices = discovery.DiscoverDevices()
    if not devices:
        print("mDNS discovery found no SoundTouch devices; scanning local /24 subnet on port 8090...")
        devices = scan_subnet_soundtouch(lan_ip or get_lan_ip())

    if not devices:
        print("No SoundTouch devices were discovered.")
        return ""

    indexed_devices = list(devices.items())
    if len(indexed_devices) == 1:
        selected_key, selected_value = indexed_devices[0]
        print(f"Found 1 SoundTouch device ({selected_key}: {selected_value}); automatically selecting it.")
        return selected_key.rsplit(":", 1)[0]

    print("Select a SoundTouch device:")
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

    selected_key = indexed_devices[selected_index - 1][0]
    return selected_key.rsplit(":", 1)[0]


def resolve_device_ip(configured_ip: str, lan_ip: str) -> str:
    """Use configured WAVE_IP if reachable; otherwise run discovery (prompting only if multiple)."""
    if configured_ip:
        name = probe_soundtouch_ip(configured_ip, timeout=2.0)
        if name:
            print(f"Using configured WAVE_IP {configured_ip} ({name}).")
            return configured_ip
        print(f"Configured WAVE_IP {configured_ip} did not respond on :8090/info; falling back to discovery...")

    return device_discovery(lan_ip)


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


# Convert Open-Meteo payload into a short display string fitting DISPLAY_WIDTH.
def parse_open_meteo(data: dict, max_len: int | None = None) -> str:
    target_len = max(1, min(DISPLAY_WIDTH, MAX_TITLE_LEN) if max_len is None else max_len)
    cur = data.get("current", {}) or {}
    daily = data.get("daily", {}) or {}

    temp_f = cur.get("temperature_2m")
    code = cur.get("weather_code")
    cond_variants = WEATHER_CODE_MAP.get(code, ("WEATHER", "WTHR", "WX"))
    if isinstance(cond_variants, str):
        cond_variants = (cond_variants,)

    try:
        tmax = (daily.get("temperature_2m_max") or [None])[0]
        tmin = (daily.get("temperature_2m_min") or [None])[0]
    except Exception:
        tmax, tmin = None, None

    cur_num = f"{round(float(temp_f))}" if temp_f is not None else ""
    hilo_str = (
        f"{round(float(tmax))}/{round(float(tmin))}"
        if tmax is not None and tmin is not None
        else ""
    )

    for use_unit in (True, False):
        cur_part = f"{cur_num}F" if (cur_num and use_unit) else cur_num
        for cond in cond_variants:
            parts = [p for p in (cur_part, cond, hilo_str) if p]
            candidate = " ".join(parts)
            if len(candidate) <= target_len:
                return candidate

    # Last-resort fit for extreme multi-digit temperatures
    overhead = (len(cur_num) + 1 if cur_num else 0) + (len(hilo_str) + 1 if hilo_str else 0)
    avail_cond = target_len - overhead
    if avail_cond >= 1:
        parts = [p for p in (cur_num, cond_variants[-1][:avail_cond], hilo_str) if p]
        return " ".join(parts)
    if cur_num and hilo_str:
        return f"{cur_num} {hilo_str}"[:target_len]
    return FALLBACK_TITLE[:target_len]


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


def get_current_title() -> str:
    with message_lock:
        return current_title


def set_current_title(title: str, is_override: bool = False) -> str:
    global current_title, manual_override
    clamped = clamp_title(title)
    with message_lock:
        current_title = clamped
        manual_override = is_override
    return clamped


def fetch_weather_title() -> str:
    """Fetch Open-Meteo and return a formatted, clamped weather title."""
    try:
        r = requests.get(OPEN_METEO_URL, timeout=8)
        r.raise_for_status()
        title = parse_open_meteo(r.json())
    except Exception:
        title = FALLBACK_TITLE
    return clamp_title(title)


def build_icy_metadata(title: str) -> bytes:
    """Encode an ICY metadata block (length byte * 16 + padded StreamTitle payload)."""
    safe_title = title.replace("'", "")
    payload = f"StreamTitle='{safe_title}';".encode("ascii", errors="ignore")
    # Limit to max ICY block payload (255 * 16 = 4080 bytes)
    payload = payload[:4080]
    blocks = (len(payload) + 15) // 16
    if blocks == 0:
        return b"\x00"
    padded = payload.ljust(blocks * 16, b"\x00")
    return bytes([blocks]) + padded


def build_didl_metadata(stream_url: str, title: str) -> str:
    """Build DIDL-Lite XML so the SoundTouch OLED screen displays the weather title."""
    escaped_title = html.escape(title)
    escaped_url = html.escape(stream_url)
    return (
        '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
        'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
        '<item id="0" parentID="-1" restricted="1">'
        f"<dc:title>{escaped_title}</dc:title>"
        "<upnp:class>object.item.audioItem.audioBroadcast</upnp:class>"
        f'<res protocolInfo="http-get:*:audio/mpeg:*">{escaped_url}</res>'
        "</item>"
        "</DIDL-Lite>"
    )


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def make_stream_handler(mp3_bytes: bytes):
    """Create an HTTP handler class serving the looped silent MP3 with ICY metadata."""

    class StreamHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def _send_stream_headers(self, wants_icy: bool) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Connection", "close")
            self.send_header("icy-name", "Wave SoundTouch Weather")
            self.send_header("icy-br", "128")
            if wants_icy:
                self.send_header("icy-metaint", str(METAINT))
            self.end_headers()

        def do_HEAD(self):
            wants_icy = self.headers.get("Icy-MetaData") == "1"
            self._send_stream_headers(wants_icy)

        def do_GET(self):
            path = urlparse(self.path).path
            if path not in ("/", "/stream.mp3"):
                self.send_error(404, "Not Found")
                return

            wants_icy = self.headers.get("Icy-MetaData") == "1"
            self._send_stream_headers(wants_icy)

            audio_len = len(mp3_bytes)
            offset = 0
            until_meta = METAINT

            try:
                while not stop_event.is_set():
                    chunk_limit = until_meta if wants_icy else 4096
                    end = min(offset + chunk_limit, audio_len)
                    chunk = mp3_bytes[offset:end]
                    self.wfile.write(chunk)
                    offset = 0 if end >= audio_len else end

                    if wants_icy:
                        until_meta -= len(chunk)
                        if until_meta == 0:
                            self.wfile.write(build_icy_metadata(get_current_title()))
                            until_meta = METAINT
                    self.wfile.flush()
                    # Pace slightly so we don't spin CPU if client pauses reads
                    if offset == 0 and not wants_icy:
                        time.sleep(0.05)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

    return StreamHandler


class WaveController:
    """Coordinates SoundTouch DLNA playback, coexistence yielding, and silent volume guard."""

    def __init__(self, wave_ip: str, stream_url: str):
        self.wave_ip = wave_ip
        self.stream_url = stream_url
        self.device = bosesoundtouchapi.SoundTouchDevice(wave_ip)
        self.client = bosesoundtouchapi.SoundTouchClient(self.device)
        self.lock = threading.Lock()
        self.active_mode = False
        self.started_from_standby = False
        self.initial_power_saving: bool | None = None
        self.yield_reason: str | None = None
        self.last_volume_enforce = 0.0

    def _safe_now_playing(self):
        try:
            return self.client.GetNowPlayingStatus(True)
        except Exception:
            return None

    def _safe_volume(self):
        try:
            return self.client.GetVolume(True)
        except Exception:
            return None

    def _send_dlna_uri(self, title: str) -> None:
        """Send UPnP SetAVTransportURI with DIDL-Lite metadata so the Wave screen shows title."""
        now_playing = self._safe_now_playing()
        if now_playing is not None and now_playing.Source == "NOTIFICATION":
            self.client.MediaNextTrack()
            time.sleep(1.0)

        didl = build_didl_metadata(self.stream_url, title)
        soap = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            "<s:Body>"
            '<u:SetAVTransportURI xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
            "<InstanceID>0</InstanceID>"
            f"<CurrentURI>{html.escape(self.stream_url)}</CurrentURI>"
            f"<CurrentURIMetaData>{html.escape(didl)}</CurrentURIMetaData>"
            "</u:SetAVTransportURI>"
            "</s:Body>"
            "</s:Envelope>"
        )
        dlna_url = f"http://{self.device.Host}:{self.device.DlnaPort}/AVTransport/Control"
        resp = requests.post(
            dlna_url,
            data=soap.encode("utf-8"),
            headers={
                "User-Agent": "bosesoundtouchapi",
                "Accept": "*/*",
                "Content-Type": 'text/xml; charset="utf-8"',
                "HOST": f"{self.device.Host}:{self.device.DlnaPort}",
                "SOAPACTION": '"urn:schemas-upnp-org:service:AVTransport:1#SetAVTransportURI"',
            },
            timeout=5,
        )
        resp.raise_for_status()

    def get_power_saving(self) -> bool | None:
        """Read powersaving_enabled from /systemtimeout, or return None on error."""
        try:
            resp = requests.get(f"http://{self.device.Host}:8090/systemtimeout", timeout=3)
            if resp.status_code != 200:
                return None
            root = ET.fromstring(resp.text)
            el = root.find("powersaving_enabled")
            if el is None or el.text is None:
                return None
            return el.text.strip().lower() == "true"
        except Exception:
            return None

    def set_power_saving(self, enabled: bool) -> bool:
        """Set powersaving_enabled via POST /systemtimeout; return True on success."""
        val = "true" if enabled else "false"
        body = f"<systemtimeout><powersaving_enabled>{val}</powersaving_enabled></systemtimeout>"
        try:
            resp = requests.post(
                f"http://{self.device.Host}:8090/systemtimeout",
                data=body.encode("utf-8"),
                timeout=3,
            )
            resp.raise_for_status()
            return True
        except Exception as exc:
            print(f"Warning: failed to set powersaving_enabled={val}: {exc}")
            return False

    def record_initial_state(self) -> None:
        now_playing = self._safe_now_playing()
        self.started_from_standby = bool(now_playing and now_playing.Source == "STANDBY")
        if DISABLE_POWER_SAVING:
            self.initial_power_saving = self.get_power_saving()

    def start_stream(self) -> None:
        with self.lock:
            if DISABLE_POWER_SAVING:
                if self.set_power_saving(False):
                    print("Disabled speaker auto-standby (powersaving_enabled=false).")
            self.client.SetVolumeLevel(SILENT_VOLUME)
            self._send_dlna_uri(get_current_title())
            self.active_mode = True
            self.yield_reason = None
            self.last_volume_enforce = time.monotonic()

    def update_display_title(self, title: str) -> None:
        """Push an updated weather title to the Wave screen if our stream is active."""
        with self.lock:
            if not self.active_mode:
                return
            try:
                self._send_dlna_uri(title)
            except Exception as exc:
                print(f"Warning: failed to update Wave display metadata: {exc}")

    def stop_stream(self, on_shutdown: bool = False) -> None:
        with self.lock:
            was_active = self.active_mode
            self.active_mode = False
            if not on_shutdown:
                self.yield_reason = "Stopped via control API"

            if was_active:
                now_playing = self._safe_now_playing()
                if now_playing and (now_playing.Source or "").upper() in UPNP_SOURCES:
                    try:
                        if on_shutdown and self.started_from_standby:
                            self.client.PowerStandby()
                        else:
                            self.client.MediaStop()
                    except Exception as exc:
                        print(f"Warning: failed to stop Wave playback cleanly: {exc}")

            if on_shutdown and DISABLE_POWER_SAVING and RESTORE_POWER_SAVING_ON_EXIT and self.initial_power_saving is not None:
                self.set_power_saving(self.initial_power_saving)

    def get_status(self) -> dict:
        now_playing = self._safe_now_playing()
        volume = self._safe_volume()
        power_saving = self.get_power_saving()
        with self.lock:
            active = self.active_mode
            yield_reason = self.yield_reason
        return {
            "title": get_current_title(),
            "wave_ip": self.wave_ip,
            "device_name": self.device.DeviceName,
            "stream_url": self.stream_url,
            "active": active,
            "yield_reason": yield_reason,
            "speaker": {
                "source": now_playing.Source if now_playing else None,
                "play_status": now_playing.PlayStatus if now_playing else None,
                "track": now_playing.Track if now_playing else None,
                "volume": volume.Actual if volume else None,
                "muted": volume.IsMuted if volume else None,
                "powersaving_enabled": power_saving,
            },
        }

    def monitor_loop(self) -> None:
        poll_interval = min(15, max(5, VOLUME_ENFORCE_SECONDS))
        while not stop_event.is_set():
            stop_event.wait(poll_interval)
            if stop_event.is_set():
                break

            with self.lock:
                if not self.active_mode:
                    continue

            now_playing = self._safe_now_playing()
            if now_playing is None:
                continue

            source = (now_playing.Source or "").upper()
            if source == "STANDBY" and AUTO_RESUME_FROM_STANDBY:
                try:
                    print("Wave entered STANDBY; resuming weather display...")
                    self.start_stream()
                except Exception as exc:
                    print(f"Warning: failed to resume from STANDBY: {exc}")
                continue

            if source not in UPNP_SOURCES:
                with self.lock:
                    if self.active_mode:
                        self.active_mode = False
                        self.yield_reason = f"Yielded to speaker source: {source or 'UNKNOWN'}"
                        print(f"Weather display yielded ({self.yield_reason}).")
                continue

            if now_playing.PlayStatus == "STOP_STATE":
                try:
                    print("Weather DLNA stream stopped; reconnecting...")
                    self.start_stream()
                except Exception as exc:
                    print(f"Warning: failed to reconnect stream: {exc}")
                continue

            now = time.monotonic()
            volume = self._safe_volume()
            drifted = volume is not None and volume.Actual != SILENT_VOLUME
            if drifted or (now - self.last_volume_enforce >= VOLUME_ENFORCE_SECONDS):
                try:
                    self.client.SetVolumeLevel(SILENT_VOLUME)
                    with self.lock:
                        self.last_volume_enforce = now
                except Exception as exc:
                    print(f"Warning: failed to enforce volume: {exc}")


# Periodically refresh the current weather title.
def weather_updater_loop(controller: WaveController):
    while not stop_event.is_set():
        stop_event.wait(WEATHER_REFRESH_SECONDS)
        if stop_event.is_set():
            break
        with message_lock:
            is_override = manual_override
        if not is_override:
            prev_title = get_current_title()
            title = set_current_title(fetch_weather_title(), is_override=False)
            if title != prev_title:
                controller.update_display_title(title)


def make_status_handler(controller: WaveController):
    """Create an HTTP/HTTPS handler for status inspection and display control."""

    class StatusHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, status_code: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

        def _handle_request(self, is_post: bool = False) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            params = parse_qs(parsed.query)

            if path == "/status":
                self._send_json(200, controller.get_status())
                return

            if path == "/refresh":
                title = set_current_title(fetch_weather_title(), is_override=False)
                controller.update_display_title(title)
                self._send_json(200, {"title": title, "manual_override": False})
                return

            if path == "/start":
                try:
                    controller.start_stream()
                    self._send_json(200, {"active": True, "title": get_current_title()})
                except Exception as exc:
                    self._send_json(500, {"error": str(exc)})
                return

            if path == "/stop":
                controller.stop_stream(on_shutdown=False)
                self._send_json(200, {"active": False})
                return

            if path == "/set":
                title_param = (params.get("title") or [""])[0]
                if not title_param and is_post:
                    body = self._read_json_body()
                    title_param = str(body.get("title", ""))
                if not title_param.strip():
                    self._send_json(400, {"error": "Missing 'title' parameter"})
                    return
                title = set_current_title(title_param, is_override=True)
                controller.update_display_title(title)
                self._send_json(200, {"title": title, "manual_override": True})
                return

            self._send_json(404, {"error": "Not Found"})

        def do_GET(self):
            self._handle_request(is_post=False)

        def do_POST(self):
            self._handle_request(is_post=True)

    return StatusHandler


def main():
    try:
        mp3_bytes = validate_assets()
    except FileNotFoundError as exc:
        print(f"Startup error: {exc}", file=sys.stderr)
        sys.exit(1)

    lan_ip = get_lan_ip()
    print(f"Local device IP: {lan_ip}")

    print("Resolving SoundTouch device on the network...")
    wave_ip = resolve_device_ip(WAVE_IP, lan_ip)
    if not wave_ip:
        print("Exiting: no SoundTouch device selected or found.", file=sys.stderr)
        sys.exit(1)
    print(f"Selected Wave device IP: {wave_ip}")

    initial_title = fetch_weather_title()
    set_current_title(initial_title, is_override=False)
    print(f"Initial weather title: {initial_title}")

    stream_url = f"{STREAM_SCHEME}://{lan_ip}:{STREAM_PORT}/stream.mp3"
    controller = WaveController(wave_ip, stream_url)
    controller.record_initial_state()

    stream_server = ReusableThreadingHTTPServer((HOST, STREAM_PORT), make_stream_handler(mp3_bytes))
    status_server = ReusableThreadingHTTPServer((HOST, STATUS_PORT), make_status_handler(controller))
    if USE_HTTPS:
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(certfile=CERT_PATH, keyfile=KEY_PATH)
        status_server.socket = ssl_ctx.wrap_socket(status_server.socket, server_side=True)

    threads = [
        threading.Thread(target=stream_server.serve_forever, name="stream-server", daemon=True),
        threading.Thread(target=status_server.serve_forever, name="status-server", daemon=True),
        threading.Thread(target=weather_updater_loop, args=(controller,), name="weather-updater", daemon=True),
        threading.Thread(target=controller.monitor_loop, name="wave-monitor", daemon=True),
    ]
    for t in threads:
        t.start()

    print(f"Stream server listening on {STREAM_SCHEME}://{HOST}:{STREAM_PORT}/stream.mp3 (LAN URL: {stream_url})")
    print(f"Status server listening on {SCHEME}://{HOST}:{STATUS_PORT}/status")

    def _shutdown_handler(signum, frame):
        stop_event.set()

    signal.signal(signal.SIGINT, _shutdown_handler)
    signal.signal(signal.SIGTERM, _shutdown_handler)

    try:
        controller.start_stream()
        print("Weather display stream started on Wave SoundTouch. Press Ctrl+C to stop.")
        while not stop_event.is_set():
            stop_event.wait(1.0)
    finally:
        print("\nShutting down...")
        stop_event.set()
        controller.stop_stream(on_shutdown=True)
        stream_server.shutdown()
        stream_server.server_close()
        status_server.shutdown()
        status_server.server_close()


if __name__ == "__main__":
    main()
