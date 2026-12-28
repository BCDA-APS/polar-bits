"""Scaler preset writes must not hang or abort a macro on restore (#111)."""

import importlib.util
import pathlib
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from bluesky import RunEngine
from bluesky.plan_stubs import null
from bluesky.utils import FailedStatus
from id4_common.devices.scaler import PresetMonitorSignal
from ophyd.signal import Signal
from ophyd.status import Status

SRC = pathlib.Path(__file__).resolve().parents[1] / "src/id4_common"


@pytest.fixture
def configure_counts_wrapper(monkeypatch):
    """Load ``local_preprocessors`` alone, with its heavy imports stubbed."""
    pkg = types.ModuleType("id4_common.plans")
    pkg.__path__ = [str(SRC / "plans")]
    monkeypatch.setitem(sys.modules, "id4_common.plans", pkg)
    for name, attrs in (
        (
            "id4_common.callbacks.dichro_stream",
            ("dichro_bec", "plot_dichro_settings"),
        ),
        ("id4_common.devices.phaseplates", ("PRPzt",)),
        ("id4_common.utils.counters_class", ("counters",)),
        ("id4_common.utils.pr_setup", ("pr_setup",)),
        ("id4_common.utils.run_engine", ("bec",)),
    ):
        mod = types.ModuleType(name)
        for attr in attrs:
            setattr(mod, attr, MagicMock(name=attr))
        monkeypatch.setitem(sys.modules, name, mod)
    name = "id4_common.plans.local_preprocessors"
    spec = importlib.util.spec_from_file_location(
        name, SRC / "plans/local_preprocessors.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module.configure_counts_wrapper


class StaleSignal(Signal):
    """PR stand-in whose read-back never reaches the written value."""

    def get(self, **kwargs):
        """Return an off-by-one read-back."""
        return super().get() + 1


def _preset_monitor(preset):
    parent = SimpleNamespace(
        _monitor=SimpleNamespace(name="scaler_channels_chan01", preset=preset),
        freq=Signal(name="freq", value=1e7),
    )
    return PresetMonitorSignal(name="pm", parent=parent)


def test_set_writes_counts():
    preset = Signal(name="pr1", value=0)
    pm = _preset_monitor(preset)
    pm.set(0.2).wait(timeout=1)
    assert preset.get() == 2_000_000
    assert pm.get() == pytest.approx(0.2)


def test_set_times_out_instead_of_hanging():
    pm = _preset_monitor(StaleSignal(name="pr1", value=0))
    with pytest.raises(TimeoutError):
        pm.set(0.2, timeout=0.2).wait(timeout=2)
    # No leftover set thread: the next set() is not blocked.
    pm.set(0.5, timeout=0.2)


class RestoreFails(Signal):
    """Preset that accepts the scan time but fails the restore."""

    def set(self, value, **kwargs):
        """Fail any write other than the scan count time."""
        if value == 1:
            return super().set(value, **kwargs)
        st = Status(obj=self)
        st.set_exception(RuntimeError("restore failed"))
        return st


@pytest.mark.parametrize(
    "preset", [Signal(name="pm", value=0.0), RestoreFails(name="pm", value=5)]
)
def test_bad_restore_does_not_abort(configure_counts_wrapper, preset):
    det = SimpleNamespace(preset_monitor=preset)
    RE = RunEngine({})
    RE(configure_counts_wrapper(null(), [det], 1))
    assert preset.get() == 1


def test_failed_setup_still_aborts(configure_counts_wrapper):
    det = SimpleNamespace(preset_monitor=RestoreFails(name="pm", value=5))
    RE = RunEngine({})
    with pytest.raises(FailedStatus):
        RE(configure_counts_wrapper([], [det], 2))
