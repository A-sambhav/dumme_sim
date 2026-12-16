# Dumm-E quick reference (read this before exploring)

Desk robot arm, ROS 2 Humble workspace in `src/`, real hardware on ESP32s.
Codex is out of usage: implement directly, ask before committing.

## Real robot (no ROS needed)
- Chain: laptop USB → ground ESP32 → ESP-NOW → arm ESP32 (4 servos: base shoulder elbow wrist, 0-180°).
  Wrist camera: ESP32-CAM, `http://dumme-cam.local:81/stream` (one viewer only); `/control?quality=10-95&mode=color|gray|half|half_gray` (saved in NVS).
  Video goes over UDP 5006 (send "DMSB" each second; HTTP is the fallback): TCP stalled for seconds on the weak hotspot link.
  GC2145 = software JPEG on 2 cores. fps: color ~8, gray ~11, half (160x120) ~13 = the sensor's limit.
  Never: change frame size at runtime (GC2145 stops), or malloc big buffers in internal RAM (starves Wi-Fi, camera drops off; power-cycle to recover).
  Robot Wi-Fi is `user` (hotspot): the laptop must be on it to see the camera (NIT_Student can't).
- Protocol: `b s e w\n` → `OK ...`; `?` → `STATUS b s e w moving=0/1 ...`; `#` lines = ground board chatter.
  Opening the port restarts the ground board; pairing takes ~8 s. Details: `src/dumme_firmware/firmware/README.md`.
- Only one program may own the serial port: dashboard OR ROS controller OR `tools/find_person.py`.
- Python for all tools: `ml/.venv/bin/python` (has serial, cv2, ultralytics, vosk). Models in `ml/models`, `ml/voice/models`, `ml/spaghetti/models`.

## Helper: `tools/dumme <cmd>`
`dashboard` (http://localhost:8080) · `selftest` · `ports` · `status` · `move b s e w` · `cam` · `flash arm|ground|cam [ota]`

## Dashboard (`tools/dashboard/`)
- `server.py`: stdlib HTTP server; Arm (serial), Camera (MJPEG fan-out + skill overlays), Skills, Voice (Vosk).
  API list in its docstring. `--selftest` checks it without hardware.
- `static/index.html`: whole UI (no build step). `config.json`: joint limits, named poses, skill settings.
- Voice words → commands: `words_to_command()` in server.py (keep in step with `src/dumme_interaction/dumme_interaction/voice_listener.py`).

## Sim
`ros2 launch dumme_controller sim.launch.py` (`wall:=True` for the wall shelf). Build: `colcon build` from repo root.
