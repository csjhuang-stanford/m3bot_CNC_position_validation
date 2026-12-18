#!/usr/bin/env python3
"""Space-to-jog positive Y on a GRBL controller and log position samples."""

import csv
from datetime import datetime, timezone
import msvcrt
from pathlib import Path
import re
import sys
import time

import serial


PORT = "COM5"
BAUDRATE = 115200
SPEED_MM_S = 60.0
FEED_MM_MIN = SPEED_MM_S * 60.0
SAMPLE_INTERVAL_NS = 50_000_000  # 0.05 s
STATUS_POLL_INTERVAL_S = 0.05
Y_LIMIT_MARGIN_MM = 10.0
# RELATIVE +Y travel from the jog start position (not an absolute Y target).
# Sent as an incremental (G91) jog of exactly this length, so GRBL decelerates
# and stops there on its own (no over shoot from a mid-motion cancel).
TARGET_Y_DISTANCE_MM = 245.2
TARGET_TOLERANCE_MM = 0.5

STATUS_POSITION_RE = re.compile(r"MPos:([-+]?\d+(?:\.\d+)?),([-+]?\d+(?:\.\d+)?),([-+]?\d+(?:\.\d+)?)")
SETTING_RE = re.compile(r"^\$(\d+)=([-+]?\d+(?:\.\d+)?)$")


def read_settings(port):
    port.write(b"$$\n")
    settings = {}
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        line = port.readline().decode("ascii", errors="replace").strip()
        match = SETTING_RE.match(line)
        if match:
            settings[int(match.group(1))] = float(match.group(2))
        elif line == "ok":
            return settings
        elif line.startswith("error:") or line.startswith("ALARM:"):
            raise RuntimeError("GRBL settings query failed: " + line)
    raise RuntimeError("Timed out reading GRBL settings")


def read_status(port, timeout=0.25):
    port.write(b"?")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = port.readline().decode("ascii", errors="replace").strip()
        if line.startswith("<"):
            return line
    raise RuntimeError("No GRBL status response")


def status_parts(status):
    state = status[1:].split("|", 1)[0]
    match = STATUS_POSITION_RE.search(status)
    if not match:
        raise RuntimeError("Status does not contain MPos: " + status)
    position = tuple(float(value) for value in match.groups())
    pin_match = re.search(r"\|Pn:([^|>]*)", status)
    active_pins = pin_match.group(1) if pin_match else ""
    return state, position, active_pins


def wait_for_ack(port, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = port.readline().decode("ascii", errors="replace").strip()
        if line == "ok":
            return
        if line.startswith("error:") or line.startswith("ALARM:"):
            raise RuntimeError("GRBL rejected the command: " + line)
    raise RuntimeError("Timed out waiting for GRBL to acknowledge the command")


def wait_until_idle(port, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = read_status(port)
        state, position, active_pins = status_parts(status)
        if state == "Alarm" or active_pins:
            raise RuntimeError("Jog stopped in an unsafe state: " + status)
        if state == "Idle":
            return position, active_pins
        time.sleep(0.02)
    raise RuntimeError("Timed out waiting for jog cancellation")


def home_machine(port):
    port.write(b"$H\n")
    port.flush()
    wait_for_ack(port, timeout=120)
    status = read_status(port)
    state, position, active_pins = status_parts(status)
    if state != "Idle" or active_pins:
        raise RuntimeError("Homing did not finish in a safe Idle state: " + status)
    return position


def move_axis_to_start(port, axis, distance_mm, start_position):
    axis_index = 0 if axis == "X" else 1
    expected_position = start_position[axis_index] + distance_mm
    command = f"$J=G21 G91 {axis}{distance_mm:.3f} F{FEED_MM_MIN:.0f}\n".encode("ascii")
    port.write(command)
    port.flush()
    wait_for_ack(port)

    saw_jog = False
    deadline = time.monotonic() + abs(distance_mm) / SPEED_MM_S + 30
    while time.monotonic() < deadline:
        if key_pressed() == b"q":
            port.write(b"\x85")
            port.flush()
            wait_until_idle(port)
            raise RuntimeError("Starting-position move cancelled by q")

        status = read_status(port)
        state, position, active_pins = status_parts(status)
        current_position = position[axis_index]
        if state == "Alarm" or active_pins:
            raise RuntimeError("Limit/alarm while moving to the start position: " + status)
        if current_position < start_position[axis_index] - 0.5:
            port.write(b"\x85")
            port.flush()
            wait_until_idle(port)
            raise RuntimeError(f"{axis} moved in the unexpected negative direction")
        if current_position > expected_position + 0.5:
            port.write(b"\x85")
            port.flush()
            wait_until_idle(port)
            raise RuntimeError(f"{axis} moved past the requested start position")

        if state in ("Jog", "Run"):
            saw_jog = True
        if state == "Idle" and saw_jog:
            if abs(current_position - expected_position) > 0.5:
                raise RuntimeError(
                    f"{axis} stopped at {current_position:.3f} mm, "
                    f"expected {expected_position:.3f} mm"
                )
            return position
        time.sleep(0.01)

    port.write(b"\x85")
    port.flush()
    wait_until_idle(port)
    raise RuntimeError(f"Timed out moving {axis} to the requested start position")


def key_pressed():
    if not msvcrt.kbhit():
        return None
    return msvcrt.getch().lower()


def wait_for_start():
    print("Press SPACE to start the positive-Y jog, or q to quit.")
    while True:
        key = key_pressed()
        if key == b" ":
            return True
        if key == b"q":
            return False
        time.sleep(0.01)


def log_sample(writer, csv_file, started_ns, machine_y, start_y, event="sample"):
    now_ns = time.perf_counter_ns()
    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    elapsed_ms = (now_ns - started_ns) // 1_000_000
    distance_mm = max(0.0, machine_y - start_y)
    writer.writerow((timestamp, elapsed_ms, f"{machine_y:.3f}", f"{distance_mm:.3f}", event))
    csv_file.flush()


def run():
    port = serial.Serial()
    port.port = PORT
    port.baudrate = BAUDRATE
    port.timeout = STATUS_POLL_INTERVAL_S
    port.dtr = False
    port.rts = False

    jog_active = False
    try:
        port.open()
        time.sleep(0.2)
        port.reset_input_buffer()

        settings = read_settings(port)
        if settings.get(22) != 1:
            raise RuntimeError("Homing is not enabled ($22 must be 1)")
        if (int(settings.get(23, 0)) & 0b011) != 0b011:
            raise RuntimeError("X and Y must be configured to home in the positive direction ($23)")
        if settings.get(21) != 1:
            raise RuntimeError("Hard limits are not enabled ($21 must be 1)")
        for axis, setting_number in (("X", 110), ("Y", 111)):
            max_rate = settings.get(setting_number)
            if max_rate is None or max_rate < FEED_MM_MIN:
                raise RuntimeError(
                    f"Requested F{FEED_MM_MIN:.0f} exceeds the configured {axis} max rate "
                    f"(${setting_number}={max_rate}); no machine settings were changed"
                )

        x_travel = settings.get(130)
        y_travel = settings.get(131)
        pull_off = settings.get(27)
        if (
            x_travel is None
            or y_travel is None
            or pull_off is None
            or x_travel <= 0
            or y_travel <= 0
            or pull_off < 0
        ):
            raise RuntimeError("Invalid X/Y travel or homing pull-off settings")

        status = read_status(port)
        state, _, active_pins = status_parts(status)
        if state not in ("Idle", "Alarm"):
            raise RuntimeError("Controller must be Idle or Alarm before homing: " + status)
        if active_pins:
            raise RuntimeError("A limit input is active: " + active_pins)

        print(f"Connected to {PORT}. Jog speed: {SPEED_MM_S:.1f} mm/s (F{FEED_MM_MIN:.0f})")
        print(
            "This will home all axes, then move +80 mm in X and +5 mm in Y "
            "to the starting position."
        )
        if input("Confirm homing and both travel paths are clear; type YES: ").strip() != "YES":
            print("Not confirmed; no motion sent.")
            return

        print("Homing all axes...")
        home_position = home_machine(port)
        x_min = pull_off - x_travel
        y_min = pull_off - y_travel
        x_target = home_position[0] + 80.0
        y_target = home_position[1] + 10.0
        if not x_min + Y_LIMIT_MARGIN_MM <= x_target <= pull_off - Y_LIMIT_MARGIN_MM:
            raise RuntimeError(
                f"Requested start X={x_target:.3f} is outside the safe configured travel range"
            )
        if not y_min + Y_LIMIT_MARGIN_MM <= y_target <= pull_off - Y_LIMIT_MARGIN_MM:
            raise RuntimeError(
                f"Requested start Y={y_target:.3f} is outside the safe configured travel range"
            )

        print("Moving +80 mm in X...")
        jog_active = True
        position = move_axis_to_start(port, "X", 80.0, home_position)
        jog_active = False
        print("Moving +10 mm in Y...")
        jog_active = True
        position = move_axis_to_start(port, "Y", 10.0, position)
        jog_active = False
        start_y = position[1]
        positive_y_limit = pull_off
        available_travel = positive_y_limit - start_y - Y_LIMIT_MARGIN_MM
        if available_travel < TARGET_Y_DISTANCE_MM:
            raise RuntimeError(
                f"Only {available_travel:.1f} mm of safe +Y travel available; "
                f"{TARGET_Y_DISTANCE_MM:.1f} mm is required"
            )
        jog_distance = TARGET_Y_DISTANCE_MM

        print(f"At starting position. Current MPos: {position}")
        print(f"Positive-Y jog will stop automatically after {jog_distance:.1f} mm.")
        if not wait_for_start():
            print("Quit; no motion sent.")
            return

        velocity_tag = f"{SPEED_MM_S:g}mmps"
        local_now = datetime.now().astimezone()
        timestamp_tag = local_now.strftime("%Y%m%d_%H%M%SPT")
        log_path = Path(__file__).resolve().with_name(
            f"cnc_y_jog_{velocity_tag}_{timestamp_tag}.csv"
        )
        command = f"$J=G21 G91 Y{jog_distance:.3f} F{FEED_MM_MIN:.0f}\n".encode("ascii")
        started_ns = time.perf_counter_ns()
        port.write(command)
        port.flush()
        jog_active = True
        wait_for_ack(port)

        with log_path.open("w", newline="", encoding="utf-8") as csv_file:
            writer = csv.writer(csv_file)
            writer.writerow(
                ("timestamp_utc", "elapsed_ms", "machine_y_mm", "positive_y_distance_mm", "event")
            )
            log_sample(writer, csv_file, started_ns, start_y, start_y, "start")
            next_sample_ns = started_ns + SAMPLE_INTERVAL_NS
            previous_y = start_y
            saw_jog = False
            stop_reason = ""
            safe_y_limit = positive_y_limit - Y_LIMIT_MARGIN_MM

            print("Jogging. Press q to cancel.")
            while True:
                key = key_pressed()
                if key == b"q":
                    port.write(b"\x85")
                    port.flush()
                    final_position, _ = wait_until_idle(port)
                    log_sample(writer, csv_file, started_ns, final_position[1], start_y, "q_stop")
                    jog_active = False
                    stop_reason = "q was pressed"
                    break

                status = read_status(port)
                state, current_position, active_pins = status_parts(status)
                current_y = current_position[1]
                if state == "Alarm" or active_pins:
                    port.write(b"\x85")
                    port.flush()
                    jog_active = False
                    raise RuntimeError(
                        "Stopped because GRBL reported a limit/alarm during the jog: " + status
                    )
                if current_y < previous_y - 0.5:
                    port.write(b"\x85")
                    port.flush()
                    jog_active = False
                    raise RuntimeError("Y moved in the unexpected negative direction")
                if current_y >= safe_y_limit - 0.5:
                    port.write(b"\x85")
                    port.flush()
                    final_position, _ = wait_until_idle(port)
                    log_sample(writer, csv_file, started_ns, final_position[1], start_y, "travel_cap")
                    jog_active = False
                    stop_reason = "the configured positive-Y safety travel limit was reached"
                    break

                if state in ("Jog", "Run"):
                    saw_jog = True
                now_ns = time.perf_counter_ns()
                if now_ns >= next_sample_ns:
                    log_sample(writer, csv_file, started_ns, current_y, start_y)
                    while next_sample_ns <= now_ns:
                        next_sample_ns += SAMPLE_INTERVAL_NS
                previous_y = current_y

                if state == "Idle" and saw_jog:
                    distance = current_y - start_y
                    reached_target = abs(distance - TARGET_Y_DISTANCE_MM) <= TARGET_TOLERANCE_MM
                    reached_safe_limit = current_y >= safe_y_limit - 0.5
                    if reached_target:
                        event = "target_reached"
                        stop_reason = (
                            f"the {TARGET_Y_DISTANCE_MM:.1f} mm target was reached "
                            f"(measured {distance:.3f} mm)"
                        )
                    elif reached_safe_limit:
                        event = "travel_cap"
                        stop_reason = "the configured positive-Y safety travel limit was reached"
                    else:
                        event = "jog_complete"
                        stop_reason = (
                            f"the jog ended at {distance:.3f} mm, short of the "
                            f"{TARGET_Y_DISTANCE_MM:.1f} mm target"
                        )
                    log_sample(writer, csv_file, started_ns, current_y, start_y, event)
                    jog_active = False
                    break
                time.sleep(0.01)

        print(f"Stopped because {stop_reason}. Data saved to: {log_path}")
    finally:
        try:
            if jog_active and port.is_open:
                port.write(b"\x85")
                port.flush()
        finally:
            if port.is_open:
                port.close()


if __name__ == "__main__":
    try:
        run()
    except (OSError, RuntimeError, serial.SerialException) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
