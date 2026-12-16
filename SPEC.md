# Goal
A local web dashboard to drive the real Dumm-E without ROS: joint control,
the wrist-camera view, one-click skills and voice commands (browser mic or
laptop mic, recognised offline with Vosk). Plus small helper scripts so
everyday tasks don't need re-exploring the repo.

Lives in:
- `tools/dashboard/server.py` (stdlib HTTP server, runs in `ml/.venv`)
- `tools/dashboard/static/index.html` (single-page UI, no build step)
- `tools/dashboard/config.json` (joint limits, named poses, skill settings)
- `tools/dumme` (bash helper: dashboard / ports / status / flash / cam)
- `CLAUDE.md` (short project quick-reference)

# Acceptance criteria
- [x] `ml/.venv/bin/python tools/dashboard/server.py` serves http://localhost:8080 and finds the ground board by itself (`--port auto`).
- [x] `GET /api/state` returns JSON: link status, pose, moving, current skill, camera status, recent log lines.
- [x] `POST /api/move {"pose":[b,s,e,w]}` moves the arm; values are clamped to the limits in `config.json`.
- [x] Sliders in the page move the arm live (throttled), plus named poses and saving the current pose.
- [x] `/cam/stream` re-serves the wrist camera as MJPEG to any number of viewers (the ESP32-CAM itself allows one); `/cam/snapshot.jpg` gives one frame. Skills draw their detections on it.
- [x] Skills, one at a time and stoppable: home, wave, find person, follow hand, look at printer, stop.
- [x] Voice: hold-to-talk in the page sends 16 kHz PCM to `POST /api/voice`; a typed command box uses `POST /api/say`; an optional laptop-mic listener (arecord). All map words to the same commands as `voice_listener.py` (hi, dummy, hey dummy, printer, stop, home).
- [x] Server and page keep working (with a clear "offline" state) when the arm or camera is unreachable.
- [x] Verify command prints PASS.

# Test/verify command
```bash
cd /home/asambhav/Storage/dumme_sim && ml/.venv/bin/python tools/dashboard/server.py --selftest && echo PASS || echo FAIL
```
