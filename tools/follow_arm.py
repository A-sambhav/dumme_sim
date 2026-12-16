#!/usr/bin/env python3
"""Point Dumm-E's wrist camera at your hand and keep it there.

YOLOv8n-pose finds the person's wrists/elbows in the wrist-camera stream;
the base pans and the wrist tilts to bring the tracked hand to the image
centre. It sticks to one arm (left or right) once it has picked one, and
holds still when it loses the hand.

  ml/.venv/bin/python tools/follow_arm.py --seconds 60
"""
import argparse
import time

import cv2
import numpy as np
from ultralytics import YOLO

from find_person import Arm, Camera

# COCO keypoint ids
L_ELBOW, R_ELBOW, L_WRIST, R_WRIST = 7, 8, 9, 10
SIDES = {"left": (L_WRIST, L_ELBOW), "right": (R_WRIST, R_ELBOW)}


def find_hand(model, frame, side, kconf):
    """Returns (x, y, side, label) of the hand to follow, or None."""
    res = model(frame, verbose=False)[0]
    if res.keypoints is None or len(res.keypoints) == 0:
        return None, res
    # biggest person = closest
    areas = (res.boxes.xywh[:, 2] * res.boxes.xywh[:, 3]).cpu().numpy()
    kp = res.keypoints.data[int(areas.argmax())].cpu().numpy()  # 17 x (x, y, conf)

    sides = [side] if side else ["left", "right"]
    # Most confident wrist; failing that, most confident elbow.
    for idx, label in ((0, "wrist"), (1, "elbow")):
        seen = [(kp[SIDES[s][idx]][2], s) for s in sides if kp[SIDES[s][idx]][2] >= kconf]
        if seen:
            _, s = max(seen)
            x, y, _ = kp[SIDES[s][idx]]
            return (float(x), float(y), s, label), res
    if side:  # lost the chosen arm: allow switching to the other one
        return find_hand(model, frame, None, kconf)
    return None, res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="/dev/ttyUSB1", help="ground ESP32 serial port")
    ap.add_argument("--cam", default="http://dumme-cam.local:81/stream")
    ap.add_argument("--model", default="ml/models/yolov8n-pose.pt")
    ap.add_argument("--seconds", type=float, default=60)
    ap.add_argument("--hfov", type=float, default=60.0)
    ap.add_argument("--gain", type=float, default=0.5, help="fraction of the error corrected per frame")
    ap.add_argument("--deadband", type=float, default=2.0, help="degrees of error ignored")
    ap.add_argument("--kconf", type=float, default=0.4, help="keypoint confidence needed")
    ap.add_argument("--base-range", type=int, nargs=2, default=[30, 160])
    ap.add_argument("--wrist-range", type=int, nargs=2, default=[45, 140])
    ap.add_argument("--start-base", type=int, default=None, help="base angle to start at")
    ap.add_argument("--sheet", default=None, help="save a contact sheet of tracked frames here")
    args = ap.parse_args()

    model = YOLO(args.model)
    cam = Camera(args.cam)
    try:
        follow(args, model, cam, Arm(args.port))
    finally:
        cam.close()


def follow(args, model, cam, arm):
    if args.start_base is not None:
        arm.move(args.start_base)
        arm.wait_still()

    vfov = args.hfov * 0.75  # 4:3 sensor
    side = None
    last_cmd = time.time()
    last_seen = None
    tiles, last_tile = [], 0.0
    end = time.time() + args.seconds
    print(f"Following for {args.seconds:.0f}s. Show the camera your hand.")

    while time.time() < end:
        # Only use frames taken after the last command had time to start
        # moving the camera, or we would correct the same error twice.
        frame = cam.fresh(last_cmd + 0.25)
        hand, res = find_hand(model, frame, side, args.kconf)
        now = time.time()

        if hand is None:
            if last_seen is not None and now - last_seen > 2:
                print("  lost the hand, holding still")
                last_seen = None
            last_cmd = now - 0.25
            continue

        x, y, side, label = hand
        h, w = frame.shape[:2]
        err_x = (x - w / 2) / w * args.hfov   # + = hand right of centre
        err_y = (y - h / 2) / h * vfov        # + = hand below centre
        if last_seen is None:
            print(f"  tracking {side} {label}")
        last_seen = now

        if abs(err_x) < args.deadband and abs(err_y) < args.deadband:
            last_cmd = now - 0.25
            continue

        # Higher base angle pans right; higher wrist angle tilts down.
        db = max(-15, min(15, args.gain * err_x)) if abs(err_x) >= args.deadband else 0
        dw = max(-15, min(15, args.gain * err_y)) if abs(err_y) >= args.deadband else 0
        arm.pose[0] = int(round(np.clip(arm.pose[0] + db, *args.base_range)))
        arm.pose[3] = int(round(np.clip(arm.pose[3] + dw, *args.wrist_range)))
        arm.move()
        last_cmd = time.time()
        print(f"  {side} {label} err=({err_x:+5.1f},{err_y:+5.1f})deg -> base {arm.pose[0]} wrist {arm.pose[3]}")

        if args.sheet and now - last_tile > 1.0 and len(tiles) < 12:
            im = res.plot()
            cv2.circle(im, (int(x), int(y)), 8, (0, 0, 255), 2)
            cv2.drawMarker(im, (w // 2, h // 2), (0, 255, 0), cv2.MARKER_CROSS, 20, 2)
            tiles.append(im)
            last_tile = now

    print(f"Done. Arm left at base {arm.pose[0]} wrist {arm.pose[3]}.")
    if args.sheet and tiles:
        while len(tiles) % 4:
            tiles.append(np.zeros_like(tiles[0]))
        rows = [np.hstack(tiles[i:i + 4]) for i in range(0, len(tiles), 4)]
        cv2.imwrite(args.sheet, np.vstack(rows))


if __name__ == "__main__":
    main()
