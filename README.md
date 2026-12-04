# Bose Wave SoundTouch Weather Display

Turns a Bose Wave SoundTouch speaker into an ambient live weather display by streaming a silent MP3 over local HTTP/DLNA and pushing compact Open-Meteo weather summaries (`<temp>F <COND> <hi>/<lo>`, fitted to `DISPLAY_WIDTH`, e.g., `68F CLDY 74/58`) to the front display.

![Bose Wave SoundTouch displaying live weather (45F CLEAR H53)](assets/bose-weather-display.jpg)

## How It Works

1. **Weather Polling:** Fetches current conditions and daily high/low temperatures from the Open-Meteo URL in `config.yaml` and formats an uppercase, ASCII-safe summary—progressively choosing condition abbreviations (and omitting `F` for 3-digit or negative temperatures if needed) so the weather line fits within `DISPLAY_WIDTH` (default `14`), while clamping manual overrides to `MAX_TITLE_LEN`.
2. **Silent Audio Stream (`STREAM_PORT: 8000`):** Serves a looped `silent.mp3` over HTTP (with ICY metadata framing when `Icy-MetaData: 1` is requested).
3. **DLNA Playback & Display Metadata:** Sets the Wave SoundTouch volume to `SILENT_VOLUME` and sends a UPnP `SetAVTransportURI` SOAP request to port `8091` with **DIDL-Lite XML** (`<dc:title>`), which populates the speaker's screen and `/now_playing` metadata. Whenever the displayed weather text changes or a manual title is set, the DIDL-Lite metadata is re-pushed.
4. **Coexistence & Volume Guard:** Polls `/now_playing` and re-enforces `SILENT_VOLUME` while the weather UPnP stream is active. If you switch to another source (e.g., Spotify, Bluetooth, AirPlay) or put the unit in `STANDBY`, the script yields and stops enforcing volume until restarted or resumed via `/start`.
5. **Status & Control API (`STATUS_PORT: 8443`):** Exposes HTTP (or HTTPS when `USE_HTTPS: true`) endpoints to inspect state, force a refresh, pause/resume, or override the display text.

## Requirements

- Python 3.13+ (or Python 3.10+)
- Dependencies listed in `requirements.txt` (`bosesoundtouchapi`, `requests`, `PyYAML`, etc.)
- A `silent.mp3` audio file at the path configured by `MP3_PATH` in `config.yaml`
- Optional: TLS certificate and private key (`CERT_PATH`, `KEY_PATH`) if `USE_HTTPS` is set to `true`

## Setup

1. Create and activate a virtual environment, then install dependencies:

   ```zsh
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

2. Create your local configuration from the example template:

   ```zsh
   cp config.example.yaml config.yaml
   ```

   Edit `config.yaml` if you want to set `WAVE_IP` or customize `OPEN_METEO_URL` for your location.

3. Provide a `silent.mp3` file in the repository root (or generate a 10-minute silent MP3 with `ffmpeg`):

   ```zsh
   ffmpeg -f lavfi -i anullsrc=r=44100:cl=stereo -t 600 -q:a 9 -acodec libmp3lame silent.mp3
   ```

4. *(Optional)* If you enable `USE_HTTPS: true` in `config.yaml`, generate a self-signed certificate for the status server:

   ```zsh
   mkdir -p certs
   openssl req -x509 -newkey rsa:2048 -keyout certs/key.pem -out certs/cert.pem -days 365 -nodes -subj '/CN=localhost'
   ```

## Configuration (`config.yaml`)

| Key | Description | Default |
| --- | --- | --- |
| `WAVE_IP` | Target Wave SoundTouch IPv4 address. Used directly if `:8090/info` responds; otherwise discovery runs. | `""` |
| `HOST` | Bind address for both the stream and status servers. | `"0.0.0.0"` |
| `STREAM_PORT` | HTTP port for the silent MP3 stream (`/stream.mp3`). | `8000` |
| `STATUS_PORT` | Port for the status/control API. | `8443` |
| `MP3_PATH` | Path to the silent MP3 file to loop. | `"silent.mp3"` |
| `USE_HTTPS` | Enable TLS on `STATUS_PORT` using `CERT_PATH` and `KEY_PATH`. | `false` |
| `CERT_PATH` | Path to TLS certificate PEM file (used when `USE_HTTPS: true`). | `"certs/cert.pem"` |
| `KEY_PATH` | Path to TLS private key PEM file (used when `USE_HTTPS: true`). | `"certs/key.pem"` |
| `SILENT_VOLUME` | Volume level enforced while the silent weather stream is active (`1` avoids snap-back on units that reject `0`). | `1` |
| `WEATHER_REFRESH_SECONDS` | Interval between Open-Meteo weather fetches. | `900` |
| `VOLUME_ENFORCE_SECONDS` | Maximum interval between `SILENT_VOLUME` checks/re-assertions. | `120` |
| `DISABLE_POWER_SAVING` | Send `powersaving_enabled=false` to `/systemtimeout` on startup to prevent auto-standby. | `true` |
| `RESTORE_POWER_SAVING_ON_EXIT` | Restore the speaker's prior `powersaving_enabled` state on clean exit. | `false` |
| `AUTO_RESUME_FROM_STANDBY` | Automatically wake and resume the display if the speaker enters `STANDBY` while running. | `true` |
| `METAINT` | ICY metadata byte interval for `Icy-MetaData: 1` clients. | `16384` |
| `OPEN_METEO_URL` | Open-Meteo forecast URL (change `latitude`, `longitude`, `temperature_unit`, and `timezone` for your location). | NYC Fahrenheit |
| `DISPLAY_WIDTH` | Visible OLED character limit used to compact Open-Meteo weather text so all fields fit statically. | `14` |
| `MAX_TITLE_LEN` | Maximum length of any title (including `/set`) before truncating with `...`. | `32` |
| `FALLBACK_TITLE` | Text displayed if Open-Meteo is unreachable. | `"WEATHER ERR"` |

## Usage

Run the display controller:

```zsh
.venv/bin/python wave_display.py
```

On startup:
- Validates `MP3_PATH` (and TLS files if `USE_HTTPS: true`).
- Resolves the speaker using `WAVE_IP` if reachable; otherwise discovers devices via mDNS (`SoundTouchDiscovery`) with an automatic `/24` HTTP `:8090/info` fallback scan, automatically selecting the device if only one is found or prompting interactively if multiple are found.
- Fetches initial weather, starts the stream and status servers, records whether the unit started in `STANDBY`, sets volume to `SILENT_VOLUME`, and starts playback.

Press `Ctrl+C` to stop. If the weather stream is active on exit, it stops playback (or returns the unit to `STANDBY` if it started in `STANDBY`) and closes both servers.

## Status & Control API

Both `GET` and `POST` are supported on `http://<host>:8443` (or `https://` if `USE_HTTPS: true`):

- `GET /status` — Returns JSON with the current title, Wave IP/name, stream URL, `active` / `yield_reason` state, and speaker `/now_playing` & volume info.
- `POST /refresh` — Clears any manual title override and immediately fetches fresh weather from Open-Meteo.
- `POST /start` — Starts/resumes the silent weather display stream on the Wave SoundTouch.
- `POST /stop` — Stops the weather stream and pauses volume enforcement until `/start` is called.
- `POST /set?title=...` (or JSON body `{"title": "..."}`) — Temporarily overrides the displayed text until `/refresh` is called.

Example:

```zsh
curl http://localhost:8443/status
curl -X POST "http://localhost:8443/set?title=HELLO%20WORLD"
curl -X POST http://localhost:8443/refresh
```

## Troubleshooting

- **mDNS discovery finds no devices:** Some SoundTouch units stop answering mDNS SRV/TXT lookups even while port `8090` works normally. Set `WAVE_IP` in `config.yaml` or rely on the built-in `/24` HTTP `:8090/info` fallback scan.
- **Screen only displays `UPNP`:** Bose's DLNA renderer requires DIDL-Lite XML in `SetAVTransportURI`'s `<CurrentURIMetaData>` (which `bosesoundtouchapi.PlayUrlDlna` leaves empty). `wave_display.py` sends DIDL-Lite metadata directly to port `8091` so the weather text appears on the display.

## Devices Tested On

- Bose Wave SoundTouch Series IV

## Credits

- Built on [bosesoundtouchapi](https://github.com/thlucas1/bosesoundtouchapi) for SoundTouch device discovery, client control, volume management, and status queries.

