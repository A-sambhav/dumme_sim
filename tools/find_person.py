#!/usr/bin/env python3
"""Sweep Dumm-E's base until the wrist camera sees a person, then centre on them.

Talks to the arm through the ground ESP32 (USB serial, "base shoulder elbow
wrist" lines) and reads the wrist ESP32-CAM's MJPEG stream. No ROS needed.

  ml/.venv/bin/python tools/find_person.py
  ml/.venv/bin/python tools/find_person.py --port /dev/ttyUSB1 --cam http://dumme-cam.local:81/stream

Saves the frame with the person boxed to --out (default found_person.jpg).
"""
import argparse
import threading
import time

import cv2
import serial
from ultralytics import YOLO

PERSON = 0  # COCO class id


class Camera:
    """Keeps only the newest frame from the MJPEG stream."""

    def __init__(self, url):
        self.url = url
        self.cap = cv2.VideoCapture(url)
        if not self.cap.isOpened():
            raise SystemExit(f"cannot open camera stream {url}")
        self.frame = None
        self.stamp = 0.0
        self.lock = threading.Lock()
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def close(self):
        self.running = False
        self.thread.join(timeout=3)
        self.cap.release()

    def _run(self):
        while self.running:
            ok, frame = self.cap.read()
            if ok:
                with self.lock:
                    self.frame, self.stamp = frame, time.time()
            else:  # stream dropped (camera restarted?): reconnect
                self.cap.release()
                time.sleep(1.0)
                self.cap = cv2.VideoCapture(self.url)

    def fresh(self, after, timeout=15.0):
        """First frame captured after time `after`."""
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                if self.frame is not None and self.stamp > after:
                    return self.frame.copy()
            time.sleep(0.02)
        raise RuntimeError("camera stopped sending frames")


class Arm:
    def __init__(self, port):
        self.ser = serial.Serial()
        self.ser.port, self.ser.baudrate, self.ser.timeout = port, 115200, 0.1
        self.ser.dtr = self.ser.rts = False
        self.ser.open()  # this restarts the ground board
        end = time.time() + 15
        while time.time() < end:
            line = self.ser.readline().decode(errors="replace").strip()
            if line.startswith("# STATUS"):
                print("arm:", line[2:])
                break
        else:
            raise SystemExit("ground board never paired with the arm")
        # Start from where the arm really is: "# STATUS b s e w ..."
        self.pose = [int(v) for v in line.split()[2:6]]

    def wait_still(self, timeout=5.0):
        """Waits until the arm reports moving=0 (its moves are smooth, not instant)."""
        end = time.time() + timeout
        while time.time() < end:
            self.ser.reset_input_buffer()
            self.ser.write(b"?\n")
            reply = self.ser.readline().decode(errors="replace")
            if "moving=0" in reply:
                return
            time.sleep(0.05)

    def move(self, base=None):
        if base is not None:
            self.pose[0] = int(max(0, min(180, round(base))))
        self.ser.reset_input_buffer()
        self.ser.write((" ".join(map(str, self.pose)) + "\n").encode())
        reply = self.ser.readline().decode(errors="replace").strip()
        if not reply.startswith("OK"):
            print("  arm said:", reply or "(nothing)")


def best_person(model, frame, conf):
    res = model(frame, classes=[PERSON], conf=conf, verbose=False)[0]
    if len(res.boxes) == 0:
        return None, res
    i = int(res.boxes.conf.argmax())
    return res.boxes[i], res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="/dev/ttyUSB1", help="ground ESP32 serial port")
    ap.add_argument("--cam", default="http://dumme-cam.local:81/stream")
    ap.add_argument("--model", default="ml/models/yolov8n.pt")
    ap.add_argument("--conf", type=float, default=0.4)
    ap.add_argument("--min", type=int, default=45, help="lowest base angle to sweep")
    ap.add_argument("--max", type=int, default=150, help="highest base angle to sweep")
    ap.add_argument("--step", type=int, default=10)
    ap.add_argument("--hfov", type=float, default=60.0, help="camera horizontal FOV, degrees")
    ap.add_argument("--settle", type=float, default=0.3,
                    help="extra seconds after the arm stops, for a sharp frame")
    ap.add_argument("--out", default="found_person.jpg")
    args = ap.parse_args()

    model = YOLO(args.model)
    cam = Camera(args.cam)
    try:
        search(args, model, cam, Arm(args.port))
    finally:
        cam.close()


def search(args, model, cam, arm):
    def look(base):
        arm.move(base)
        arm.wait_still()
        time.sleep(args.settle)
        frame = cam.fresh(time.time())
        box, res = best_person(model, frame, args.conf)
        return frame, box, res

    # 1) sweep
    angles = list(range(90, args.max + 1, args.step)) + list(range(90 - args.step, args.min - 1, -args.step))
    found = None
    for a in angles:
        frame, box, res = look(a)
        print(f"base {a:3d}: " + (f"person {float(box.conf):.2f}" if box is not None else "nobody"))
        if box is not None:
            found = (a, frame, box, res)
            break

    if found is None:
        arm.move(90)
        print(f"No person seen between {args.min} and {args.max} degrees.")
        return

    # 2) centre: turn by the person's offset from the image centre. Which way
    # is "right" isn't known yet, so flip the sign if the error grows.
    base, frame, box, res = found
    sign = 1.0
    for _ in range(6):
        w = frame.shape[1]
        cx = float(box.xywh[0][0])
        err_deg = (cx - w / 2) / w * args.hfov
        if abs(err_deg) < 4:
            break
        new_base = base + sign * err_deg
        frame2, box2, res2 = look(new_base)
        if box2 is None:
            sign = -sign  # turned the wrong way and lost them
            arm.move(base)
            arm.wait_still()
            continue
        err2 = (float(box2.xywh[0][0]) - w / 2) / w * args.hfov
        if abs(err2) > abs(err_deg):
            sign = -sign
        base, frame, box, res = arm.pose[0], frame2, box2, res2

    cv2.imwrite(args.out, res.plot())
    print(f"Found a person ({float(box.conf):.2f}) at base {arm.pose[0]} deg. "
          f"Saved {args.out}. Camera-to-base direction sign: {'+' if sign > 0 else '-'}")


if __name__ == "__main__":
    main()
