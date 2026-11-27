#!/usr/bin/env python3
"""
Heizomat MQTT Monitor - VNC DIRECT Edition
Direct coordinate mapping for raw VNC (800x480)
"""

import concurrent.futures
import datetime
import json
import logging
import os
import sys
import threading
import time
from itertools import chain

import paho.mqtt.client as mqtt

from heizomat.sensors import ENUM_FALLBACK, boiler_sensors, main_sensors, sensor_dict, setpoint_sensors
import cv2

from heizomat import vnc
from heizomat.vnc import capture_hmi, read_meldungen_now, shutdown_running, switch_off_from_rgg
from heizomat.ocr import crop_and_ocr, last_raw_text

# ----------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

VNC_ADDRESS = os.environ.get("VNC_ADDRESS")
MQTT_BROKER_HOST = os.environ.get("MQTT_BROKER_HOST", "localhost")
MQTT_BROKER_PORT = int(os.environ.get("MQTT_BROKER_PORT", "1883"))
MQTT_TOPIC = os.environ.get("MQTT_TOPIC", "heizomat/values")
SENSOR_BASENAME = os.environ.get("SENSOR_BASENAME", "heizomat")
MQTT_USERNAME = os.environ.get("MQTT_USERNAME") or None
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD") or None
PUBLISH_INTERVAL = float(os.environ.get("PUBLISH_INTERVAL", "10"))

HA_DISCOVERY_PREFIX = "homeassistant"
WATCHDOG_MAX_FAILURES = int(os.environ.get("WATCHDOG_MAX_FAILURES", "5"))

AVAILABILITY_TOPIC = f"{SENSOR_BASENAME}/status"
PAYLOAD_AVAILABLE = "ready"
PAYLOAD_NOT_AVAILABLE = "lost"

if not VNC_ADDRESS:
    raise ValueError("VNC_ADDRESS environment variable required")

logger.info(f"Heizomat MQTT - VNC DIRECT Edition")
logger.info(f"MQTT={MQTT_BROKER_HOST}:{MQTT_BROKER_PORT}")
logger.info(f"VNC={VNC_ADDRESS}")

# HA announces itself here on every start; retained discovery configs can get
# lost (broker restart without persistence, manual retraction), so re-announce
# whenever HA comes online instead of relying on the broker to keep them.
HA_STATUS_TOPIC = f"{HA_DISCOVERY_PREFIX}/status"

# HA owns the timing ("RGG for > 1 h"); the bridge only executes the click and
# reports back. Commands are non-retained and retained ones are ignored, so a
# broker/bridge restart can never replay an old "switch off".
CMD_OFF_TOPIC = f"{MQTT_TOPIC}/cmd/off_from_rgg"
CMD_SHUTDOWN_TOPIC = f"{MQTT_TOPIC}/cmd/shutdown"
CMD_RESULT_TOPIC = f"{MQTT_TOPIC}/cmd/result"
# Read-only: opens the Meldungen popup via the alarm indicator, reads it, closes it.
CMD_MELDUNGEN_TOPIC = f"{MQTT_TOPIC}/cmd/read_meldungen"
MELDUNGEN_TOPIC = f"{MQTT_TOPIC}/meldungen"
MELDUNGEN_IMAGE_TOPIC = f"{MQTT_TOPIC}/meldungen/bild"
MELDUNG_EVENT_TOPIC = f"{MQTT_TOPIC}/meldungen/event"
MELDUNG_EVENT_TYPES = ["fehler", "warnung", "meldung"]

mqtt_client = None


# ----------------------------------------------------------------------
# MQTT & DISCOVERY
# ----------------------------------------------------------------------
def _slugify(name: str) -> str:
    result = name.lower()
    for src, dst in [("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")]:
        result = result.replace(src, dst)
    return result


def on_connect(client, userdata, flags, reason_code, properties=None):
    if reason_code == 0:
        logger.info("MQTT Connected")
        # Every (re)connect, not just the first: a broker restart can drop the
        # retained configs, and HA only (re)creates entities from them.
        send_ha_discovery(client)
        client.publish(AVAILABILITY_TOPIC, PAYLOAD_AVAILABLE, qos=1, retain=True)
        client.subscribe(HA_STATUS_TOPIC, qos=1)
        client.subscribe(CMD_OFF_TOPIC, qos=1)
        client.subscribe(CMD_SHUTDOWN_TOPIC, qos=1)
        client.subscribe(CMD_MELDUNGEN_TOPIC, qos=1)
    else:
        logger.error(f"MQTT Connection failed: {reason_code}")


def _run_off_command(client, name, action):
    try:
        ok, message = action()
    except Exception as e:
        logger.exception(f"{name} crashed")
        ok, message = False, f"Fehler: {e}"
    logger.info(f"Command {name}: ok={ok} {message}")
    client.publish(
        CMD_RESULT_TOPIC,
        json.dumps({"command": name, "ok": ok, "message": message,
                    "timestamp": datetime.datetime.now().isoformat()}),
        qos=1,
    )


def on_message(client, userdata, msg):
    actions = {
        CMD_OFF_TOPIC: ("off_from_rgg", switch_off_from_rgg),
        CMD_SHUTDOWN_TOPIC: ("shutdown", shutdown_running),
        CMD_MELDUNGEN_TOPIC: ("read_meldungen", read_meldungen_now),
    }
    if msg.topic in actions:
        if msg.retain:
            return
        name, action = actions[msg.topic]
        # Own thread: this callback must not block on the VNC lock while a poll runs.
        threading.Thread(target=_run_off_command, args=(client, name, action), daemon=True).start()
        return
    if msg.topic == HA_STATUS_TOPIC and msg.payload == b"online":
        send_ha_discovery(client)
        client.publish(AVAILABILITY_TOPIC, PAYLOAD_AVAILABLE, qos=1, retain=True)


def _event_type(typ):
    low = (typ or "").lower()
    if low.startswith("fehler"):
        return "fehler"
    if low.startswith("warnung"):
        return "warnung"
    return "meldung"


def publish_meldungen(info):
    """Callback from vnc.py after every Meldungen read (poll or command)."""
    client = mqtt_client
    if client is None:
        return
    now = datetime.datetime.now().isoformat(timespec="seconds")
    fields = ("typ", "nr", "text", "hmi_zeit")
    rows = [{k: r[k] for k in fields} for r in info["rows"] if r["ok"]]
    payload = {
        "anzahl": len(rows),
        "fehler": sum(1 for r in rows if _event_type(r["typ"]) == "fehler"),
        "meldungen": rows,
        "text": "; ".join(f"{r['typ']} {r['nr']}: {r['text']}" for r in rows) or "keine",
        "gelesen": now,
        "quelle": info["source"],
    }
    modes = info.get("modes") or {}
    if modes:
        payload["betriebsart"] = modes.get("Betriebsart")
        payload["betriebszustand"] = modes.get("Betriebszustand")
    client.publish(MELDUNGEN_TOPIC, json.dumps(payload, ensure_ascii=False), qos=1, retain=True)

    img = info.get("img")
    if img is not None:
        ok, png = cv2.imencode(".png", img)
        if ok:
            client.publish(MELDUNGEN_IMAGE_TOPIC, png.tobytes(), qos=1, retain=True)

    for r in info["new"]:
        client.publish(MELDUNG_EVENT_TOPIC, json.dumps(
            {"event_type": _event_type(r["typ"]), "typ": r["typ"], "nr": r["nr"],
             "text": r["text"], "hmi_zeit": r["hmi_zeit"], "gesehen": now},
            ensure_ascii=False), qos=1)


def on_disconnect(client, userdata, flags, reason_code, properties=None):
    logger.warning(f"MQTT Disconnected: {reason_code}")


def send_ha_discovery(client):
    prefix = SENSOR_BASENAME
    logger.info(f"Sending HA Discovery using prefix: {prefix}...")

    for sensor in chain.from_iterable(sensor_dict.values()):
        obj_id = _slugify(sensor.name)
        topic = f"{HA_DISCOVERY_PREFIX}/sensor/{prefix}/{obj_id}/config"

        config = {
            "name": sensor.name,
            "default_entity_id": f"sensor.{prefix}_{obj_id}",
            "unique_id": f"{prefix}_{obj_id}",
            "state_topic": MQTT_TOPIC,
            # Values that fail OCR/range validation are left out of the payload;
            # an empty render makes HA's MQTT sensor keep its last state (debug log
            # only) instead of warning "dict object has no attribute" every cycle.
            "value_template": f"{{{{ value_json.{sensor.name} | default('') }}}}",
            "availability_topic": AVAILABILITY_TOPIC,
            "payload_available": PAYLOAD_AVAILABLE,
            "payload_not_available": PAYLOAD_NOT_AVAILABLE,
            "device": {
                "identifiers": [prefix],
                "name": prefix,
                "manufacturer": "Heizomat",
                "model": "RHK-AK 100",
            },
            "icon": sensor.icon,
        }
        if sensor.unit:
            config["unit_of_measurement"] = sensor.unit
        if sensor.device_class:
            config["device_class"] = sensor.device_class
        if sensor.state_class:
            config["state_class"] = sensor.state_class
        if sensor.enum_options:
            config["options"] = list(sensor.enum_options) + [ENUM_FALLBACK]

        client.publish(topic, json.dumps(config), qos=1, retain=True)

    # Manual "press the red button" from HA: running -> Wartung mit RGG.
    client.publish(
        f"{HA_DISCOVERY_PREFIX}/button/{prefix}/ausschalten/config",
        json.dumps({
            "name": "Ausschalten (RGG)",
            "default_entity_id": f"button.{prefix}_ausschalten",
            "unique_id": f"{prefix}_ausschalten",
            "command_topic": CMD_SHUTDOWN_TOPIC,
            "payload_press": "press",
            "availability_topic": AVAILABILITY_TOPIC,
            "payload_available": PAYLOAD_AVAILABLE,
            "payload_not_available": PAYLOAD_NOT_AVAILABLE,
            "device": {"identifiers": [prefix], "name": prefix},
            "icon": "mdi:power",
        }),
        qos=1,
        retain=True,
    )

    device = {"identifiers": [prefix], "name": prefix}
    availability = {
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_available": PAYLOAD_AVAILABLE,
        "payload_not_available": PAYLOAD_NOT_AVAILABLE,
    }
    extra_entities = {
        ("button", "meldungen_auslesen"): {
            "name": "Meldungen auslesen",
            "command_topic": CMD_MELDUNGEN_TOPIC,
            "payload_press": "press",
            "icon": "mdi:alert-circle-check-outline",
        },
        ("sensor", "meldungen"): {
            "name": "Anstehende Meldungen",
            "state_topic": MELDUNGEN_TOPIC,
            "value_template": "{{ value_json.anzahl }}",
            "json_attributes_topic": MELDUNGEN_TOPIC,
            "state_class": "measurement",
            "icon": "mdi:alert-outline",
        },
        ("event", "meldung"): {
            "name": "Meldung",
            "state_topic": MELDUNG_EVENT_TOPIC,
            "event_types": MELDUNG_EVENT_TYPES,
            "icon": "mdi:alert-decagram-outline",
        },
        ("image", "meldungen_bild"): {
            "name": "Meldungen Bild",
            "image_topic": MELDUNGEN_IMAGE_TOPIC,
            "content_type": "image/png",
        },
    }
    for (component, obj_id), cfg in extra_entities.items():
        client.publish(
            f"{HA_DISCOVERY_PREFIX}/{component}/{prefix}/{obj_id}/config",
            json.dumps({
                **cfg,
                "default_entity_id": f"{component}.{prefix}_{obj_id}",
                "unique_id": f"{prefix}_{obj_id}",
                **availability,
                "device": device,
            }, ensure_ascii=False),
            qos=1,
            retain=True,
        )


# ----------------------------------------------------------------------
# MAIN
# ----------------------------------------------------------------------
def main():
    global mqtt_client
    vnc.on_meldungen = publish_meldungen
    mqtt_client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2, client_id="heizomat_vnc_monitor"
    )
    mqtt_client.on_connect = on_connect
    mqtt_client.on_disconnect = on_disconnect
    mqtt_client.on_message = on_message
    if MQTT_USERNAME:
        mqtt_client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)
    mqtt_client.will_set(AVAILABILITY_TOPIC, PAYLOAD_NOT_AVAILABLE, qos=1, retain=True)

    # connect_async + loop_start: the network thread keeps retrying even if the
    # broker (or its DNS name) isn't up yet at container start.
    mqtt_client.reconnect_delay_set(min_delay=1, max_delay=30)
    mqtt_client.connect_async(MQTT_BROKER_HOST, MQTT_BROKER_PORT, 60)
    mqtt_client.loop_start()

    consecutive_failures = 0

    try:
        while True:
            cycle_start = time.time()
            screens = capture_hmi()

            if screens:
                try:
                    final_data = {}

                    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                        future_to_sensor = {}
                        for name, img in screens.items():
                            sensors = sensor_dict[name]
                            for s in sensors:
                                future = executor.submit(crop_and_ocr, img, s)
                                future_to_sensor[future] = s.name

                        for future in concurrent.futures.as_completed(future_to_sensor):
                            sensor_name = future_to_sensor[future]
                            try:
                                val = future.result()
                                if val is not None:
                                    final_data[sensor_name] = val
                            except Exception as exc:
                                logger.error(f"Sensor '{sensor_name}' exception: {exc}")

                    for s in chain.from_iterable(sensor_dict.values()):
                        if s.parser_type == "enum" and s.name in final_data:
                            final_data[f"{s.name}_raw"] = last_raw_text.get(s.name, "")

                    total_expected = len(main_sensors) + len(boiler_sensors)
                    success_count = len(final_data)

                    if success_count < total_expected:
                        missing = [
                            s.name
                            for s in chain(main_sensors, boiler_sensors)
                            if s.name not in final_data
                        ]
                        logger.warning(
                            f"Missing {total_expected - success_count} sensors: {', '.join(missing)}"
                        )

                    if final_data:
                        final_data["timestamp"] = datetime.datetime.now().isoformat()
                        mqtt_client.publish(MQTT_TOPIC, json.dumps(final_data), qos=1, retain=True)
                        logger.info(f"Published {len(final_data)} sensors")
                        consecutive_failures = 0
                    else:
                        logger.warning("Empty data set after OCR")
                        consecutive_failures += 1

                except Exception as e:
                    logger.error(f"Processing error: {e}")
                    consecutive_failures += 1
            elif screens is None:
                consecutive_failures += 1

            if consecutive_failures >= WATCHDOG_MAX_FAILURES:
                logger.error("Watchdog failure limit reached. Restarting...")
                sys.exit(1)

            elapsed = time.time() - cycle_start
            if elapsed > PUBLISH_INTERVAL:
                logger.warning(
                    f"Cycle took longer ({elapsed:.1f}s) than interval ({PUBLISH_INTERVAL}s)!"
                )

            now = time.time()
            next_target = (now // PUBLISH_INTERVAL + 1) * PUBLISH_INTERVAL
            time.sleep(next_target - now)

    finally:
        # A clean disconnect() below suppresses the broker-side LWT, so publish
        # the "lost" availability ourselves for graceful shutdowns (e.g. the
        # watchdog restart above). Ungraceful deaths still fall back to the LWT.
        try:
            mqtt_client.publish(
                AVAILABILITY_TOPIC, PAYLOAD_NOT_AVAILABLE, qos=1, retain=True
            ).wait_for_publish(timeout=2)
        except Exception:
            pass
        mqtt_client.loop_stop()
        mqtt_client.disconnect()


if __name__ == "__main__":
    main()
