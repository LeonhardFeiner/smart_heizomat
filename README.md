# smart_heizomat

Reads sensor values from a **Heizomat RHK-AK 100** wood chip boiler by connecting to its HMI via VNC, capturing screenshots, and extracting values with OCR. Publishes results to MQTT with Home Assistant auto-discovery.

## How it works

```
Heizomat HMI (VNC) ──► screenshot ──► OCR ──► MQTT ──► Home Assistant
```

1. `heizomat-mqtt` connects to the boiler's VNC server and takes screenshots of the HMI display
2. It navigates between the main screen and the boiler/setpoint screen by simulating mouse clicks
3. Tesseract OCR extracts ~28 sensor values from fixed pixel regions
4. Values are published as a JSON payload to MQTT, with Home Assistant discovery config on first connect

## Services

| Service | Image | Description |
|---|---|---|
| `heizomat-mqtt` | `feiner/heizomat-mqtt` | VNC capture + OCR + MQTT publisher |
| `novnc` | `feiner/novnc-dotcursor` | noVNC web proxy (view the HMI in a browser), with dot cursor patch |

## Quick start

1. Copy `.env.example` to `.env` and fill in your values:

```sh
cp .env.example .env
```

2. Start the stack (requires the external `mqtt_net` bridge network, created by the `mosquitto` stack, to already exist):

```sh
docker compose up -d
```

The noVNC web UI is available at `http://<raspberry-pi-ip>:6080`. Three pages are served:

| URL | Description |
|---|---|
| `http://<raspberry-pi-ip>:6080/vnc_lite_modified.html?password=<vnc_password>` | Lite UI with dot cursor patch (recommended) |
| `http://<raspberry-pi-ip>:6080/vnc_lite.html?password=<vnc_password>` | Lite UI (original) |
| `http://<raspberry-pi-ip>:6080/vnc.html?password=<vnc_password>` | Full noVNC UI |

## Configuration

Non-sensitive settings are hardcoded in `docker-compose.yml`. Secrets go in `.env` (never committed).

### `.env`

| Variable | Description |
|---|---|
| `MQTT_USERNAME` | MQTT username |
| `MQTT_PASSWORD` | MQTT password |
| `VNC_ADDRESS` | IP of the Heizomat VNC server |
| `VNC_PASSWORD` | VNC password |

### `docker-compose.yml` (non-sensitive)

| Variable | Default | Description |
|---|---|---|
| `TZ` | `Europe/Berlin` | Timezone |
| `MQTT_BROKER_HOST` | `mosquitto` | MQTT broker hostname (resolved on the shared `mqtt_net` bridge network) |
| `MQTT_BROKER_PORT` | `1883` | MQTT broker port |
| `MQTT_TOPIC` | `heizomat/hackschnitzel` | Topic for sensor JSON payload |
| `SENSOR_BASENAME` | `hackschnitzel` | Prefix for HA entity IDs and discovery topics |
| `PUBLISH_INTERVAL` | `600` | Seconds between readings |
| `DEBUG_OCR` | `false` | Save debug crop images to `./debug_crops/` |

## MQTT topics

| Topic | Content |
|---|---|
| `heizomat/hackschnitzel` | Retained JSON with all sensor values, published every `PUBLISH_INTERVAL` seconds |
| `homeassistant/sensor/hackschnitzel/<sensor>/config` | Retained HA discovery config per sensor, sent once on first connect |
| `hackschnitzel/status` | Retained availability topic (`ready` / `lost`) — LWT on ungraceful disconnect, explicit on graceful shutdown/watchdog restart |

### Removing stale entities

Discovery configs are retained forever once published, so renaming/removing a sensor from `heizomat/sensors.py` leaves a ghost entity in HA. Clear it manually:

```sh
# List currently retained discovery topics
mosquitto_sub -h <broker> -u <user> -P <pass> -t 'homeassistant/sensor/hackschnitzel/#' --retained-only -v -W 2

# Retract one (empty retained payload removes the entity from HA)
mosquitto_pub -h <broker> -u <user> -P <pass> -t 'homeassistant/sensor/hackschnitzel/<old_sensor>/config' -n -r
```

## Meldungen (alarm) log

The HMI's "Meldungen" popup only lists alarms that are **currently pending** -- acknowledged ones vanish -- so the bridge builds the history itself (`heizomat/meldungen.py`):

- Whenever a poll finds the popup open, its rows (Typ, Nr, HMI time, Text) are OCR'd and logged *before* it's dismissed (also when the header is red/green). No alarm indicator (the triangle box at the right edge) = nothing pending.
- `heizomat/hackschnitzel/cmd/read_meldungen` (HA button "Meldungen auslesen"): wake the panel, tap the alarm indicator, read, close, read the operating mode. Read-only taps only. HA's Störung-mail automation sends this and puts the result + screenshot into its push.
- Log: `debug_crops/meldungen/meldungen.jsonl` -- one record per `neu` / `weg` / `unlesbar`, with the HMI's own timestamp (`hmi_zeit`; the panel clock runs ~25 min slow) and the Pi's `gesehen`; screenshot of each sighting with new rows next to it; `active.json` = last pending set.
- MQTT: `.../meldungen` (retained JSON, HA sensor "Anstehende Meldungen" with the rows as attributes), `.../meldungen/bild` (retained PNG, HA image entity), `.../meldungen/event` (one per new row, HA event entity, types `fehler`/`warnung`/`meldung`).

## Sensors

The following values are read via OCR:

**Main screen:** Kessel_Temperatur, Kessel_Solltemperatur, Betriebszustand, Betriebsart, Brennstoff, Abgas_Temperatur, Abgas_Restsauerstoff, Geblaeseleistung, Partikelabscheider_Strom, Partikelabscheider_Spannung, Primärluft, Sekundärluft, Takt, Pause, RuecklaufMischer_Temperatur, Uhrzeit

**Boiler screen:** BoilerUnten_Temperatur, BoilerMitte_Temperatur, BoilerOben_Temperatur, Heizkreis_1, Heizkreis_2, Sensor_Temperatur, Sensor_Durschnittstemperatur

**Setpoint screen:** Soll_BoilerMitte_Temperatur, Soll_BoilerOben_Temperatur, Soll_Heizkreis_1, Soll_Heizkreis_2, Soll_RuecklaufMischer_Temperatur

## Debugging OCR

Set `DEBUG_OCR=true` in `docker-compose.yml` and mount `./debug_crops`. The container will save cropped images for each sensor region so you can verify OCR input quality.

## CI

Docker images are built for `linux/amd64` and `linux/arm64` via GitHub Actions and pushed to Docker Hub on every push to `main` or a `v*` tag.
