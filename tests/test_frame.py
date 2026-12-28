import pytest

from qubot.gantry import Frame


class Recorder:
    def __init__(self):
        self.calls = []
        self.homed = []

    def set_axis_limits(self, axis, low, high):
        self.calls.append((axis, low, high))

    def home(self, axis=None):
        self.homed.append(axis)


def frame(**overrides):
    values = dict(axes=("X", "Y", "Z"), hardware_limits={"X": (-116, 0), "Y": (-28, 0), "Z": (0, 0)})
    values.update(overrides)
    return Frame(**values)


def test_frame_normalizes_its_values():
    f = Frame(
        axes=["X", "Y", "Z"],
        hardware_limits={"X": [0, 830], "Y": [-280, 0], "Z": [-240, 0]},
        default_deck={"rows": 4, "cols": 8},
        home_order=["Z", "X", "Y"],
        required_settings={"130": 175},
    )
    assert f.axes == ("X", "Y", "Z")
    assert f.hardware_limits["X"] == (0.0, 830.0)
    assert f.home_order == ("Z", "X", "Y")
    assert f.required_settings == {130: 175.0}
    assert len(f.slot_names()) == 32


def test_bad_frames_are_refused():
    with pytest.raises(ValueError):
        frame(axes=("X", "Y"))
    with pytest.raises(ValueError):
        frame(hardware_limits={"X": (1, 0), "Y": (-28, 0), "Z": (0, 0)})
    with pytest.raises(ValueError):
        frame(home_order=("A",))


def test_apply_skips_a_zero_travel_axis():
    recorder = Recorder()
    frame().apply_axis_limits(recorder)
    assert recorder.calls == [("X", -116.0, 0.0), ("Y", -28.0, 0.0)]


def test_soft_limits_must_sit_inside_the_frame():
    recorder = Recorder()
    frame().apply_axis_limits(recorder, {"X": (-100, 0)})
    assert recorder.calls == [("X", -100.0, 0.0)]
    with pytest.raises(ValueError):
        frame().apply_axis_limits(recorder, {"X": (-119, 0)})
    with pytest.raises(ValueError):
        frame().apply_axis_limits(recorder, {"A": (0, 1)})
    with pytest.raises(ValueError):
        frame().apply_axis_limits(recorder, {"X": (-5, -5)})


def test_home_follows_the_home_order():
    recorder = Recorder()
    frame(home_order=("Y", "X")).home(recorder)
    assert recorder.homed == ["Y", "X"]


def test_home_without_an_order_homes_every_axis_at_once():
    recorder = Recorder()
    frame().home(recorder)
    assert recorder.homed == [None]


def test_home_stops_at_the_first_axis_that_fails():
    class Jammed(Recorder):
        def home(self, axis=None):
            super().home(axis)
            raise RuntimeError("alarm")

    jammed = Jammed()
    with pytest.raises(RuntimeError):
        frame(home_order=("Y", "X")).home(jammed)
    assert jammed.homed == ["Y"]
