import time
import ujson
from umqtt.simple import MQTTClient


SOCKET_TIMEOUT_SECONDS = 10
CLEAR_TIMEOUT_MS       = 5000
EXPIRE_AFTER_SECONDS   = 900  # HA marks sensors unavailable after this long without an update


class TimeoutSocket:
    """
    Wraps a socket so that it never blocks forever. umqtt calls setblocking(True) after
    every read, which would otherwise remove the timeout.
    """

    def __init__(self, sock):
        self._sock = sock
        self.read  = sock.read
        self.write = sock.write
        self.close = sock.close
        self.setblocking(True)

    def setblocking(self, blocking):
        """Use the timeout in place of unlimited blocking."""
        self._sock.settimeout(SOCKET_TIMEOUT_SECONDS if blocking else 0)


# ─── Connect / Disconnect ─────────────────────────────────────────────────────

def connect(config, callback):
    """
    Connect to MQTT broker. Sets callback, LWT, subscribes to command topics,
    publishes availability=online. Returns connected client.
    callback must be set before subscribe() so messages are not missed.
    """
    client = MQTTClient(
        config["client_id"],
        config["broker"],
        port=config["port"],
        user=config["user"],
        password=config["password"],
        keepalive=60,
    )
    client.set_callback(callback)
    client.set_last_will(config["topic_availability"], b"offline", retain=True)
    try:
        try:
            client.connect(timeout=SOCKET_TIMEOUT_SECONDS)
        except TypeError:
            client.connect()  # older umqtt has no timeout; the watchdog covers a hang here
        client.sock = TimeoutSocket(client.sock)
        client.subscribe(config["topic_reset"])
        client.subscribe(config["topic_wake"])
        client.publish(config["topic_availability"], b"online", retain=True)
    except Exception:
        if client.sock:
            client.sock.close()
        raise
    return client


def disconnect(client):
    """Disconnect from MQTT broker. Silently ignores errors."""
    try:
        client.disconnect()
    except Exception:
        pass


# ─── Publish ──────────────────────────────────────────────────────────────────

def publish_state(client, payload, config):
    """Publish state JSON payload to state topic (retained so entities see initial value)."""
    client.publish(config["topic_state"], payload.encode(), retain=True)


def listen(client, seconds, tick):
    """
    Poll for incoming MQTT messages for `seconds` seconds.
    Callback must already be set via connect(). Calls tick() every second.
    Raises OSError if the connection is lost.
    """
    for _ in range(seconds):
        client.check_msg()
        time.sleep(1)
        tick()


def clear_command(client, topic, callback, tick):
    """
    Remove the retained command on topic so it is not repeated on the next connection.
    The broker echoes the empty message back to us, after any command it received first.
    Reading until that echo arrives means no command is cleared without being handled.
    """
    echoed = []

    def handle(msg_topic, msg):
        if msg_topic == topic and not msg:
            echoed.append(True)
        else:
            callback(msg_topic, msg)

    client.set_callback(handle)
    client.publish(topic, b"", retain=True)
    start = time.ticks_ms()
    while not echoed:
        if time.ticks_diff(time.ticks_ms(), start) > CLEAR_TIMEOUT_MS:
            raise OSError("command was not cleared")
        client.check_msg()
        tick()
        time.sleep_ms(20)
    client.set_callback(callback)


# ─── Discovery ────────────────────────────────────────────────────────────────

def publish_discovery(client, config):
    """
    Publish Home Assistant MQTT auto-discovery messages for all entities.
    Should be called once per boot.
    """
    device = {
        "identifiers":    [config["client_id"]],
        "name":           "Flow Rate Sensor",
        "model":          "Gredia 1/4\" Hall Effect",
        "manufacturer":   "Gredia",
    }

    entities = [
        (
            b"homeassistant/sensor/flow_sensor/flow_rate/config",
            {
                "name":                 "Flow Rate",
                "unique_id":            "flow_rate",
                "default_entity_id":    "sensor.flow_rate",
                "state_topic":          config["topic_state"].decode(),
                "availability_topic":   config["topic_availability"].decode(),
                "value_template":       "{{ value_json.flow_rate }}",
                "unit_of_measurement":  "L/min",
                "device_class":         "volume_flow_rate",
                "state_class":          "measurement",
                "icon":                 "mdi:water-pump",
                "force_update":         True,
                "expire_after":         EXPIRE_AFTER_SECONDS,
                "device":               device,
            },
        ),
        (
            b"homeassistant/sensor/flow_sensor/total_volume/config",
            {
                "name":                 "Dispensed",
                "unique_id":            "total_volume",
                "default_entity_id":    "sensor.total_volume",
                "state_topic":          config["topic_state"].decode(),
                "availability_topic":   config["topic_availability"].decode(),
                "value_template":       "{{ value_json.total_volume }}",
                "unit_of_measurement":  "L",
                "device_class":         "water",
                "state_class":          "total_increasing",
                "icon":                 "mdi:water",
                "force_update":         True,
                "expire_after":         EXPIRE_AFTER_SECONDS,
                "device":               device,
            },
        ),
        (
            b"homeassistant/sensor/flow_sensor/keg_level/config",
            {
                "name":                 "Keg Level",
                "unique_id":            "keg_level",
                "default_entity_id":    "sensor.keg_level",
                "state_topic":          config["topic_state"].decode(),
                "availability_topic":   config["topic_availability"].decode(),
                "value_template":       "{{ value_json.keg_percent }}",
                "unit_of_measurement":  "%",
                "state_class":          "measurement",
                "icon":                 "mdi:beer",
                "force_update":         True,
                "expire_after":         EXPIRE_AFTER_SECONDS,
                "device":               device,
            },
        ),
        (
            b"homeassistant/sensor/flow_sensor/keg_remaining/config",
            {
                "name":                 "Remaining",
                "unique_id":            "keg_remaining",
                "default_entity_id":    "sensor.keg_remaining",
                "state_topic":          config["topic_state"].decode(),
                "availability_topic":   config["topic_availability"].decode(),
                "value_template":       "{{ value_json.keg_remaining }}",
                "unit_of_measurement":  "L",
                "device_class":         "volume_storage",
                "state_class":          "measurement",
                "icon":                 "mdi:beer-outline",
                "force_update":         True,
                "expire_after":         EXPIRE_AFTER_SECONDS,
                "device":               device,
            },
        ),
        (
            b"homeassistant/sensor/flow_sensor/last_updated/config",
            {
                "name":                 "Last Updated",
                "unique_id":            "last_updated",
                "default_entity_id":    "sensor.last_updated",
                "state_topic":          config["topic_state"].decode(),
                "availability_topic":   config["topic_availability"].decode(),
                "value_template":       "{{ value_json.last_updated }}",
                "icon":                 "mdi:clock-time-four",
                "force_update":         True,
                "expire_after":         EXPIRE_AFTER_SECONDS,
                "device":               device,
            },
        ),
        (
            b"homeassistant/sensor/flow_sensor/version/config",
            {
                "name":                 "Firmware Version",
                "unique_id":            "version",
                "default_entity_id":    "sensor.version",
                "state_topic":          config["topic_state"].decode(),
                "availability_topic":   config["topic_availability"].decode(),
                "value_template":       "{{ value_json.version }}",
                "icon":                 "mdi:creation",
                "force_update":         True,
                "expire_after":         EXPIRE_AFTER_SECONDS,
                "device":               device,
            },
        ),
        (
            b"homeassistant/button/flow_sensor/reset/config",
            {
                "name":             "Reset Keg",
                "unique_id":        "flow_sensor_reset",
                "default_entity_id": "button.flow_sensor_reset_keg",
                "command_topic":    config["topic_reset"].decode(),
                "payload_press":    "RESET",
                "retain":           True,
                "device":           device,
            },
        ),
        (
            b"homeassistant/switch/flow_sensor/wake/config",
            {
                "name":             "Stay Awake",
                "unique_id":        "flow_sensor_wake",
                "default_entity_id": "switch.flow_sensor_stay_awake",
                "command_topic":    config["topic_wake"].decode(),
                "state_topic":      config["topic_wake_state"].decode(),
                "payload_on":       "ON",
                "payload_off":      "OFF",
                "retain":           True,
                "device":           device,
            },
        ),
    ]

    for topic, cfg in entities:
        client.publish(topic, ujson.dumps(cfg).encode(), retain=True)
