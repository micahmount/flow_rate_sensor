# Gredia 1/4" Hall Effect Flow Sensor — ESP32 MicroPython
# Publishes flow rate and keg level to Home Assistant via MQTT.
#
# Wiring:
#   Red    → 5V (the sensor is rated 5-24V)
#   Black  → GND
#   Yellow → GPIO 4 (must never exceed 3.3V)

import sys
import time
import network
import ntptime
import webrepl
import esp32
import machine
from machine import Pin, deepsleep
import calculations
from calculations import PULSES_PER_LITER
import state as state_module
import mqtt as mqtt_module
try:
    import secrets
except ImportError as exc:
    raise ImportError("Copy secrets.py.example to secrets.py and configure.") from exc

# ─── Configuration ────────────────────────────────────────────────────────────

VERSION                = "1.3.5"  # Keep in sync with git tag v<VERSION> (see README)
FLOW_PIN               = 4
KEG_VOLUME_LITERS      = 18.93     # 5 US gallon corny keg
PUBLISH_INTERVAL       = 30        # seconds between publishes
SLEEP_INTERVAL         = 270000    # ms (4.5 minutes)
COMMAND_LISTEN_SECONDS = 5         # seconds to listen for HA commands after publish
MINIMUM_AWAKE_SECONDS  = 30        # minimum time device stays awake per cycle
FLOW_IDLE_SECONDS      = 5         # a pour is over after this long without a pulse
RETRY_SECONDS          = 30        # wait between publish attempts after a failure
WIFI_CONNECT_SECONDS   = 20        # how long to wait for WiFi per attempt
WATCHDOG_SECONDS       = 60        # reboot if the main loop stalls for this long
INTERRUPTED_WATCHDOG_MS = 86400000 # 24h, so Ctrl-C at the REPL is not cut short by a reboot
TIMEZONE_BASE          = -8 * 3600 # PST (UTC-8)
COUNTER_FILTER_NS      = 12700     # hardware counter ignores glitches shorter than this
MIN_PULSE_INTERVAL_MS  = 1         # interrupt fallback only: reject pulses closer than this
MAX_FLOW_RATE          = 30        # L/min sanity cap

MQTT_CONFIG = {
    "client_id":          secrets.MQTT_CLIENT_ID,
    "broker":             secrets.MQTT_BROKER,
    "port":               secrets.MQTT_PORT,
    "user":               secrets.MQTT_USER,
    "password":           secrets.MQTT_PASSWORD,
    "topic_state":        b"home/flow_sensor/state",
    "topic_availability": b"home/flow_sensor/availability",
    "topic_reset":        b"home/flow_sensor/reset",
    "topic_wake":         b"home/flow_sensor/wake",
    "topic_wake_state":   b"home/flow_sensor/wake_state",
}

# ─── Pulse Counting ───────────────────────────────────────────────────────────

# Interrupt fallback state, used only when the firmware has no machine.Counter.
pulse_count     = 0
last_pulse_time = 0


def pulse_handler(_pin):
    """Count one pulse. pulse_count only ever increases, so no pulse is lost to a reset."""
    global pulse_count, last_pulse_time
    now = time.ticks_ms()
    if time.ticks_diff(now, last_pulse_time) < MIN_PULSE_INTERVAL_MS:
        return
    last_pulse_time = now
    pulse_count += 1


def start_counting(sensor_pin):
    """
    Start counting pulses and return a function that reads the running total.
    Uses the ESP32's hardware counter (MicroPython 1.26+), which keeps counting while
    the CPU is busy. Older firmware falls back to a pin interrupt, which can drop
    pulses during network calls because MicroPython queues at most 8 of them.
    """
    try:
        counter = machine.Counter(0, sensor_pin, filter_ns=COUNTER_FILTER_NS)
        log("Counting pulses in hardware")
        return counter.value
    except AttributeError:
        sensor_pin.irq(trigger=Pin.IRQ_RISING, handler=pulse_handler)
        log("Counting pulses by interrupt (MicroPython 1.26+ is more accurate)")
        return lambda: pulse_count


class Monitor:
    """
    Tracks pulses and time while awake. Time is summed from ticks_ms differences, so
    NTP clock changes and ticks_ms wrap-around do not affect it.
    """

    def __init__(self, read_pulses, watchdog):
        self._read_pulses = read_pulses
        self._watchdog    = watchdog
        self._last_total  = 0
        self._last_tick   = time.ticks_ms()
        self._uptime_ms   = 1000   # not 0, because last_publish == 0 means "never published"
        self._idle_ms     = 0
        self._flowing_ms  = 0
        self._pulses      = 0

    def tick(self):
        """Feed the watchdog and pick up new pulses. Call about once a second."""
        self._watchdog.feed()
        now   = time.ticks_ms()
        delta = time.ticks_diff(now, self._last_tick)
        self._last_tick  = now
        self._uptime_ms += delta
        total = self._read_pulses()
        if total != self._last_total:
            self._pulses     += total - self._last_total
            self._last_total  = total
            self._flowing_ms += delta
            self._idle_ms     = 0
        else:
            self._idle_ms += delta

    def pause(self, seconds):
        """Sleep while still feeding the watchdog and collecting pulses."""
        for _ in range(seconds):
            time.sleep(1)
            self.tick()

    def take(self):
        """Return (pulses, seconds the beer was flowing) since the last call."""
        self.tick()
        taken = (self._pulses, self._flowing_ms / 1000)
        self._pulses     = 0
        self._flowing_ms = 0
        return taken

    def uptime(self):
        """Whole seconds since boot."""
        return self._uptime_ms // 1000

    def has_pulses(self):
        """True if pulses are waiting to be taken."""
        return self._pulses > 0

    def is_flowing(self):
        """True until FLOW_IDLE_SECONDS pass without a pulse."""
        return self._idle_ms < FLOW_IDLE_SECONDS * 1000


# ─── Logging ──────────────────────────────────────────────────────────────────

def log(msg):
    ts = calculations.format_timestamp(time.time(), TIMEZONE_BASE)
    print(f"[{ts}] {msg}")


def human_duration(ms):
    """Convert milliseconds to human-readable string like '4m 30s'."""
    total_seconds = ms // 1000
    if total_seconds >= 3600:
        hours = total_seconds // 3600
        minutes = (total_seconds % 3600) // 60
        return f"{hours}h {minutes}m"
    if total_seconds >= 60:
        minutes = total_seconds // 60
        seconds = total_seconds % 60
        return f"{minutes}m {seconds}s"
    return f"{total_seconds}s"


# ─── WiFi ─────────────────────────────────────────────────────────────────────

def connect_wifi(wlan, monitor):
    """Connect if needed. Returns True when WiFi is up; never raises on a WiFi error."""
    if wlan.isconnected():
        return True
    log("Connecting to WiFi...")
    try:
        wlan.active(True)
        wlan.config(pm=0)
        wlan.connect(secrets.WIFI_SSID, secrets.WIFI_PASSWORD)
    except OSError as e:
        # Also raised when the driver is already reconnecting, so still wait below.
        log(f"WiFi connect error: {e}")
    for _ in range(WIFI_CONNECT_SECONDS):
        if wlan.isconnected():
            break
        monitor.pause(1)
    if not wlan.isconnected():
        log("WiFi failed")
        return False
    log("WiFi connected: " + wlan.ifconfig()[0])
    try:
        ntptime.settime()
        log("NTP synced")
    except Exception as e:
        log("NTP failed: " + str(e))
    try:
        webrepl.start()
        log(f"WebREPL at ws://{wlan.ifconfig()[0]}:8266")
    except Exception:
        pass
    monitor.tick()
    return True


def disconnect_wifi(wlan):
    try:
        wlan.disconnect()
        wlan.active(False)
    except Exception:
        pass

# ─── Deepsleep ────────────────────────────────────────────────────────────────

def enter_deepsleep(sensor_pin):
    # The rotor can stop with the signal high or low. Wake on the opposite level, so a
    # low resting signal does not wake the device again straight away.
    level = esp32.WAKEUP_ALL_LOW if sensor_pin.value() else esp32.WAKEUP_ANY_HIGH
    esp32.wake_on_ext0(pin=sensor_pin, level=level)
    log(f"Entering deepsleep for {human_duration(SLEEP_INTERVAL)}...")
    time.sleep_ms(100)
    deepsleep(SLEEP_INTERVAL)

# ─── Publish Cycle ────────────────────────────────────────────────────────────

def collect(state_ref, monitor):
    """Add new pulses to state and save them. Returns the flow rate while beer was flowing."""
    count, flowing_seconds = monitor.take()
    if not count:
        return 0
    state_ref[0] = state_module.on_pulse(state_ref[0], count, PULSES_PER_LITER)
    state_module.save(state_ref[0])
    return min(calculations.calculate_flow_rate(count, flowing_seconds, PULSES_PER_LITER), MAX_FLOW_RATE)


def published_view(state):
    """The parts of state that Home Assistant shows."""
    return state["total_pulses"], state["keg_dispensed"], state["stay_awake_enabled"]


def publish_cycle(state_ref, callback, discovery_done, flow_rate, monitor):
    """
    Connect to MQTT, publish state, then listen for commands and clear them.
    state_ref is a one-element list shared with the callback.
    Returns (discovery_done, what was published, or None if publishing failed).
    """
    published = None
    client = None
    try:
        client = mqtt_module.connect(MQTT_CONFIG, callback)
        monitor.tick()
        if not discovery_done:
            mqtt_module.publish_discovery(client, MQTT_CONFIG)
            discovery_done = True

        # Built after connecting, because connecting can deliver a keg reset
        state = state_ref[0]
        keg_remaining = calculations.calculate_keg_remaining(state["keg_dispensed"], KEG_VOLUME_LITERS)
        keg_percent = calculations.calculate_keg_percent(keg_remaining, KEG_VOLUME_LITERS)
        payload = calculations.build_mqtt_payload(
            flow_rate,
            round(state["total_pulses"] / PULSES_PER_LITER, 3),
            keg_remaining,
            keg_percent,
            calculations.format_timestamp(time.time(), TIMEZONE_BASE),
            version=VERSION,
        )
        view = published_view(state)
        mqtt_module.publish_state(client, payload, MQTT_CONFIG)
        wake_state = "ON" if state["stay_awake_enabled"] else "OFF"
        client.publish(MQTT_CONFIG["topic_wake_state"], wake_state.encode(), retain=True)
        published = view
        log(f"Published — flow: {flow_rate} L/min | "
            f"remaining: {keg_remaining}L ({keg_percent}%)")
        mqtt_module.listen(client, COMMAND_LISTEN_SECONDS, monitor.tick)
        # Reset goes last: reading stops at its echo, so a later press stays for the next connection
        mqtt_module.clear_command(client, MQTT_CONFIG["topic_wake"], callback, monitor.tick)
        mqtt_module.clear_command(client, MQTT_CONFIG["topic_reset"], callback, monitor.tick)
    except Exception as e:
        log(f"MQTT error: {e}")
    if client is not None:
        mqtt_module.disconnect(client)
    monitor.tick()
    return discovery_done, published

# ─── Main ─────────────────────────────────────────────────────────────────────

def make_callback(state_ref):
    """Return the MQTT command handler for keg reset and the Stay Awake switch."""
    def callback(topic, msg):
        if not msg:
            return  # a retained command being cleared, not a new command
        if topic == MQTT_CONFIG["topic_reset"]:
            state_ref[0] = state_module.on_reset(state_ref[0])
            log("Keg reset")
        elif topic == MQTT_CONFIG["topic_wake"] and msg in (b"ON", b"OFF"):
            state_ref[0] = dict(state_ref[0], stay_awake_enabled=msg == b"ON")
            log("Wake mode " + msg.decode())
        else:
            return
        state_module.save(state_ref[0])
    return callback


def main():
    # Count first: a pour may be what woke the device
    sensor_pin = Pin(FLOW_PIN, Pin.IN, Pin.PULL_UP)
    monitor = Monitor(start_counting(sensor_pin), machine.WDT(timeout=WATCHDOG_SECONDS * 1000))
    wlan = network.WLAN(network.STA_IF)

    state_ref = [state_module.load()]
    callback = make_callback(state_ref)
    log(f"Flow Sensor v{VERSION}")
    log(f"  stay_awake={state_ref[0]['stay_awake_enabled']}, "
        f"dispensed={state_ref[0]['keg_dispensed']}L, pulses={state_ref[0]['total_pulses']}")

    discovery_done = False
    published      = None   # what Home Assistant last received
    shown_flow     = 0      # flow rate Home Assistant last received
    retry_at       = 0      # uptime before which a failed publish is not retried

    while True:
        monitor.tick()
        now = monitor.uptime()
        pour_over = not monitor.is_flowing()

        # Publish on schedule, and as soon as a pour ends or a command changed something
        changed = published_view(state_ref[0]) != published or shown_flow or monitor.has_pulses()
        due = state_module.should_publish(state_ref[0], now, PUBLISH_INTERVAL) or (pour_over and changed)
        if due and now >= retry_at:
            connected = connect_wifi(wlan, monitor)
            # Collect last, and save before MQTT, so a hang or reboot cannot lose the pour
            flow_rate = collect(state_ref, monitor)
            result = None
            if connected:
                discovery_done, result = publish_cycle(state_ref, callback, discovery_done, flow_rate, monitor)
            if result is None:
                retry_at = monitor.uptime() + RETRY_SECONDS
            else:
                published  = result
                shown_flow = flow_rate
                state_ref[0] = state_module.on_publish(state_ref[0], now)
            continue

        if state_module.should_sleep(state_ref[0]) and now >= MINIMUM_AWAKE_SECONDS and pour_over:
            # Reached with unpublished pulses only when publishing failed; the next wake sends them
            collect(state_ref, monitor)
            disconnect_wifi(wlan)
            monitor.tick()
            if not monitor.has_pulses():
                enter_deepsleep(sensor_pin)
        monitor.pause(1)


def run():
    """Run main() forever, rebooting on an unexpected error instead of stopping."""
    try:
        main()
    except KeyboardInterrupt:
        machine.WDT(timeout=INTERRUPTED_WATCHDOG_MS)  # the watchdog cannot be stopped
        raise
    except Exception as e:
        sys.print_exception(e)
        time.sleep(5)
        machine.reset()

if __name__ == "__main__":
    run()
