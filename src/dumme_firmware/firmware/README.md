# Dumm-E firmware

```
laptop (ROS) --USB--> ground ESP32 ~~ESP-NOW~~> arm ESP32 --> 5 servos
laptop <~~ Wi-Fi (MJPEG) ~~ ESP32-CAM on the wrist
```

| Folder          | Board        | Job                                                    |
|-----------------|--------------|--------------------------------------------------------|
| `dumme_control` | arm ESP32    | drives the servos; takes commands over USB or ESP-NOW; OTA |
| `dumme_ground`  | ground ESP32 | wireless serial cable: USB lines <-> ESP-NOW <-> arm   |
| `dumme_cam`     | ESP32-CAM    | wrist camera stream on Wi-Fi; OTA                      |
| `common`        | all          | `secrets.ini` (Wi-Fi + OTA password, git-ignored)      |

## Setup

```bash
cp common/secrets.ini.example common/secrets.ini   # then fill it in
```

## Servo pins (arm)

| Joint    | GPIO | Notes                    |
|----------|------|--------------------------|
| base     | 13   |                          |
| shoulder | 12 + 14 | left 12, right 14 mirrored (180 - x) |
| elbow    | 27   |                          |
| wrist    | 26   |                          |

Pulse 500-2400 us, 50 Hz. Every joint starts at 90 deg on boot.

## Motion

Each command starts a smooth (quintic, minimum-jerk) move from the arm's
current position and velocity to the target, ending at rest. All joints of
one command finish together. Limits in `dumme_control/src/main.cpp`:
`MAX_VEL` 90 deg/s, `MAX_ACC` 240 deg/s^2, `MIN_MOVE_S` 0.3 s (so commands
streamed at 10-50 Hz blend into steady motion). A 30 deg move takes ~0.9 s.
`?` reports `moving=1` until the arm has stopped.

## Protocol (same over USB and through the ground board)

115200 baud, one line per command:

| Send               | Reply                                   |
|--------------------|-----------------------------------------|
| `90 45 120 30`     | `OK 90 45 120 30` (base shoulder elbow wrist, 0-180) |
| `90 45 120`        | `OK ...` (wrist unchanged)              |
| `?`                | `STATUS b s e w moving=0/1 wifi=up ip=... ch=N` |
| anything malformed | `ERR ...` (servos do not move)          |

Through the ground board you may also see `ERR no reply from arm`, and lines
starting with `#` that the ground board prints about itself.

ROS: `DummeInterface` sends this format. Point its `port` at the ground
board's serial port.

## Flashing

```bash
cd dumme_control && pio run -e esp32dev -t upload   # arm over USB
cd dumme_control && pio run -e ota -t upload        # arm over Wi-Fi (dumme-arm.local)
cd dumme_ground  && pio run -t upload               # ground over USB
cd dumme_cam     && pio run -e esp32cam -t upload   # camera over USB (MB board)
cd dumme_cam     && pio run -e ota -t upload        # camera over Wi-Fi (dumme-cam.local)
```

An OTA upload can drop over a weak link; just run it again (the arm keeps
its old firmware if an upload fails).

## Radio channel

ESP-NOW needs both boards on the same channel. The arm joins Wi-Fi and so
uses the router's channel (channel 1 if Wi-Fi fails; then there is no OTA
until it reboots with Wi-Fi). The ground board never joins Wi-Fi: it uses
the channel saved from the last successful pairing, and if the arm stops
answering (3 missed replies) it scans for `wifi_ssid` to find the channel
again and re-pairs automatically. If the router changes channel, reboot the
arm; the ground board follows on its own.

## Wrist camera

`http://dumme-cam.local:81/stream` (MJPEG, one viewer at a time),
`http://dumme-cam.local/capture` (one JPEG), `http://dumme-cam.local/` (status).
This module has a GC2145 sensor, which has no JPEG encoder, so the firmware
takes 320x240 RGB565 frames and encodes them in software (~4 fps). An OV2640
would be picked up automatically and stream 640x480 hardware JPEG.

`tools/find_person.py` sweeps the base, runs YOLOv8n on the stream, and turns
to centre the first person it sees (needs the person 1.5-2 m away).
