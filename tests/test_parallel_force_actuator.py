import threading
import time

import pytest

from qubot.end_effector.parallel_force_actuator import (
    corrected_counts,
    Finger,
    ParallelFingers,
    force_newton,
    home_command,
    move_command,
    parse_sample,
    rpm_for_speed,
)


def test_correction_and_newton_formula():
    assert corrected_counts(100, 2, 10) == 45
    assert force_newton(100, 2, 10, 0, 573.2622826433104) == pytest.approx(45 / 573.2622826433104 * 9.81)


def test_stream_line_and_commands():
    sample = parse_sample("-26.5,106, -26.5,0,1200\r\n")
    assert sample["displacement_mm"] == pytest.approx(-26.5)
    assert sample["end_stop"] is False
    assert sample["raw"] == 1200
    assert home_command() == "H 0\r\n"
    assert rpm_for_speed(1 / 60) == 106
    assert move_command(-26.5, 106) == "G -26.5 106\r\n"


def test_limits_reject_a_target_past_minus_30():
    with pytest.raises(ValueError):
        move_command(-30.1, 100)


def test_limits_can_be_configured():
    assert move_command(-40.5, 100, (-50.0, 0.0)) == "G -40.5 100\r\n"


def test_fingers_take_one_correction_per_port():
    fingers = ParallelFingers(["a", "b"], corrections=[(1.0, 0.0), (2.0, 5.0)], calibration_factor=500.0)
    assert fingers.finger(1).slope == 2.0
    assert fingers.finger(1).intercept == 5.0
    with pytest.raises(ValueError):
        fingers.finger(2)
    with pytest.raises(ValueError):
        ParallelFingers(["a", "b"], corrections=[(1.0, 0.0)], calibration_factor=500.0)
    with pytest.raises(ValueError):
        Finger("a", 0, slope=0, intercept=0, calibration_factor=1)


def test_stopping_force_holds_and_none_does_not():
    finger = Finger("unused", 0, slope=1, intercept=0, calibration_factor=1)
    finger._latest = {"displacement_mm": -10.0, "force_n": 8000}
    assert finger._wait_displacement(-30, 0.05, stopping_force=7500) == -10.0
    assert finger._stopped_on_force is True
    with pytest.raises(RuntimeError):
        finger._wait_displacement(-30, 0.05, stopping_force=None)


class _PressedFinger(Finger):
    """An actuator over a sample at -20 mm. Each reading moves it 1 mm towards its target."""

    def __init__(self, jammed=False):
        super().__init__("unused", 0, slope=1, intercept=0, calibration_factor=1)
        self.at = self.target = -15.0
        self.jammed = jammed

    def write_command(self, command):
        self.target = float(command.split()[1])

    def latest(self):
        sample = {"displacement_mm": self.at, "force_n": max(0.0, -20.0 - self.at) * 4000}
        if not (self.jammed and self.target > self.at):
            self.at += max(-1.0, min(1.0, self.target - self.at))
        return sample


def _press(**options):
    finger = _PressedFinger(**options)
    assert finger.move_to(-28.0, 0.3, stopping_force=7500)["stopped_on_force"] is True
    return finger


def test_a_finger_retracts_after_a_force_stop():
    retracted = _press().move_to(-10.0, 0.3, stopping_force=7500)
    assert retracted["displacement_mm"] == -10.0
    assert retracted["stopped_on_force"] is False


def test_a_loaded_finger_cannot_press_deeper():
    finger = _press()
    held_at = finger.at
    again = finger.move_to(-28.0, 0.3, stopping_force=7500)
    assert again["stopped_on_force"] is True
    assert finger.at == pytest.approx(held_at, abs=1)


def test_a_finger_that_cannot_retract_raises(monkeypatch):
    finger = _press(jammed=True)
    monkeypatch.setattr("qubot.end_effector.parallel_force_actuator.MOVE_WAIT_TIMEOUT_S", 0.05)
    with pytest.raises(RuntimeError, match="did not reach -10.0 mm"):
        finger.move_to(-10.0, 0.3, stopping_force=7500)


def test_snapshot_keeps_a_silent_channel():
    fingers = ParallelFingers(["a", "b"], corrections=[(1.0, 0.0), (1.0, 0.0)], calibration_factor=1)
    fingers.finger(1)._latest = {"channel": 1, "force_n": 1.5}
    snapshot = fingers.snapshot()
    assert snapshot["channels"]["0"] == {"channel": 0}
    assert snapshot["channels"]["1"]["force_n"] == 1.5
    snapshot["channels"]["1"]["force_n"] = 0
    assert fingers.finger(1).latest()["force_n"] == 1.5


def _two_fingers():
    return ParallelFingers(["a", "b"], corrections=[(1.0, 0.0), (1.0, 0.0)], calibration_factor=1)


def test_channels_move_at_the_same_time_and_answer_in_order(monkeypatch):
    both_moving = threading.Barrier(2, timeout=5)

    def move_to(self, *args):
        both_moving.wait()  # breaks unless both channels are inside move_to at once
        time.sleep(0.02 if self.channel == 0 else 0)
        return {"channel": self.channel, "args": args}

    monkeypatch.setattr(Finger, "move_to", move_to)
    assert _two_fingers().move_to(-5.0, 0.3, 7500) == [
        {"channel": 0, "args": (-5.0, 0.3, 7500)},
        {"channel": 1, "args": (-5.0, 0.3, 7500)},
    ]


def test_a_failed_channel_is_named_after_the_others_finish(monkeypatch):
    finished = []

    def home(self):
        if self.channel == 0:
            raise RuntimeError("did not reach -1.0 mm")
        time.sleep(0.05)
        finished.append(self.channel)

    monkeypatch.setattr(Finger, "home", home)
    with pytest.raises(RuntimeError, match=r"\{0: 'did not reach -1.0 mm'\}"):
        _two_fingers().home()
    assert finished == [1]


def test_connect_closes_open_ports_when_a_later_one_fails(monkeypatch):
    opened = set()

    def connect(self):
        if self.channel == 1:
            raise OSError("no such port")
        opened.add(self.channel)

    monkeypatch.setattr(Finger, "connect", connect)
    monkeypatch.setattr(Finger, "disconnect", lambda self: opened.discard(self.channel))
    with pytest.raises(OSError, match="no such port"):
        _two_fingers().connect()
    assert opened == set()
