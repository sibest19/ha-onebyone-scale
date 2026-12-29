"""Constants for the 1byone Health Scale integration."""

DOMAIN = "onebyone_scale"

# Event fired on the HA bus once per stabilized (final) measurement.
EVENT_MEASUREMENT = "onebyone_scale_measurement"

# Advertised BLE local name of the 1byone "classic" (Health Scale) scale.
DEVICE_NAME = "Health Scale"

# Vendor GATT characteristics (service 0xFFF0).
UUID_FFF4 = "0000fff4-0000-1000-8000-00805f9b34fb"  # NOTIFY: CF weight frames + ACKs
UUID_FFF1 = "0000fff1-0000-1000-8000-00805f9b34fb"  # WRITE : command pipe (FD/F1/F2)

# Values of byte 9 in a CF frame that mean the reading is settled.
FINAL_STATUSES = (0x00, 0x36)

# Weight unit sent to the scale: 0x00=kg, 0x01=lb, 0x02=st.
WEIGHT_UNIT_KG = 0x00

# Seconds of inactivity after which we drop the connection to save battery.
IDLE_DISCONNECT_SECONDS = 45

# Shorter idle timeout once a stabilized (final) reading has been received.
FINAL_DISCONNECT_SECONDS = 8

# Abort a connection attempt after this many seconds. Guarantees the "connecting"
# state can never get stuck (a hung BLE connect would otherwise block every
# future weigh-in until Home Assistant restarts).
CONNECT_TIMEOUT_SECONDS = 20

# Safety net: while disconnected, periodically retry connecting in case an
# advertisement callback was missed. When the scale is asleep there is no
# connectable device, so these attempts return immediately without any BLE I/O.
RECONNECT_INTERVAL_SECONDS = 5

# Only let the periodic reconnect fire while the scale is actually advertising
# (an advertisement was seen within this window). Prevents pointless connection
# attempts -- and the resulting Bluetooth-proxy failure-score penalty -- when the
# scale is asleep or out of range.
ADVERTISEMENT_FRESH_SECONDS = 30

# History commands on 0xFFF1: request past measurements, then clear them.
HISTORY_REQUEST = b"\xf2\x00"
HISTORY_CLEAR = b"\xf2\x01"

# Ignore stored history entries older than this (avoids replaying old weigh-ins);
# just-completed measurements are always well within it.
HISTORY_MAX_AGE_SECONDS = 300

# De-duplication window: a measurement with (nearly) the same weight reported
# again within this many seconds does not fire a second event. Prevents a
# weigh-in caught live from also being reported via the history read.
DEDUP_SECONDS = 90
DEDUP_WEIGHT_DELTA = 0.3
