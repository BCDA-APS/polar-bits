"""Local decorators"""

from logging import getLogger
from time import time

from apsbits.core.instrument_init import oregistry
from bluesky.plan_stubs import mv
from bluesky.plan_stubs import null
from bluesky.plan_stubs import rd
from bluesky.plan_stubs import sleep
from bluesky.plan_stubs import subscribe
from bluesky.plan_stubs import unsubscribe
from bluesky.preprocessors import finalize_wrapper
from bluesky.utils import FailedStatus
from bluesky.utils import make_decorator
from ophyd import Kind

from ..callbacks.dichro_stream import dichro_bec
from ..callbacks.dichro_stream import plot_dichro_settings
from ..devices.phaseplates import PRPzt
from ..utils.counters_class import counters
from ..utils.pr_setup import pr_setup
from ..utils.run_engine import bec

logger = getLogger(__name__)
logger.info(__file__)


def _oscillating_pr_pzt():
    """Return the PZT of the oscillating phase retarder, or None."""
    # Positioner is pr.th (parent=pr) or pr.pzt.localdc (parent=pzt).
    pos = pr_setup.positioner
    if pos is None:
        return None
    if isinstance(pos.parent, PRPzt):
        return pos.parent
    return getattr(pos.parent, "pzt", None)


def extra_devices_wrapper(plan, extras):
    """
    Stage extra devices during a plan without adding them to the plot hints.

    Every ``Kind.hinted`` component of the extra devices is demoted to
    ``Kind.normal`` for the duration of the plan and restored afterwards, so
    the devices are read into the data stream without showing up in the live
    plots.

    Parameters
    ----------
    plan : iterable or iterator
        a generator, list, or similar containing `Msg` objects
    extras : list
        Devices to read during the plan but keep out of the plot hints. An
        empty list passes the plan through unchanged.

    Yields
    ------
    msg : Msg
        messages from plan, with the staging messages inserted and appended
    """
    hinted_stash = []

    def _stage():
        for device in extras:
            for _, component in device._get_components_of_kind(Kind.normal):
                if component.kind == Kind.hinted:
                    component.kind = Kind.normal
                    hinted_stash.append(component)
        yield from null()

    def _unstage():
        for component in hinted_stash:
            component.kind = Kind.hinted
        yield from null()

    def _inner_plan():
        yield from _stage()
        return (yield from plan)

    if len(extras) != 0:
        return (yield from finalize_wrapper(_inner_plan(), _unstage()))
    else:
        return (yield from plan)


def configure_counts_wrapper(plan, detectors, count_time):
    """
    Set all devices with a `preset_monitor` to the same value.

    The original setting is stashed and restored at the end.

    Parameters
    ----------
    plan : iterable or iterator
        a generator, list, or similar containing `Msg` objects
    detectors : list
        Devices whose `preset_monitor` will be set to `count_time`. Their
        original presets are stashed and restored when the plan ends.
    count_time : float or None
        Preset to apply. If None, the plan passes through unchanged. If
        positive, it is written to each detector's `preset_monitor`. If
        negative, its absolute value is used as the preset of the monitor
        scaler channel, which requires `counters.monitor` to be a scaler
        channel. Zero raises a ValueError.

    Yields
    ------
    msg : Msg
        messages from plan, with 'set' messages inserted
    """
    original_times = {}

    def setup():
        if count_time < 0:
            if counters.monitor == "Time" or not counters.is_scaler_monitor:
                raise ValueError(
                    "count_time < 0 requires a scaler channel as monitor. "
                    "Run counters.plotselect() to change the monitor."
                )

            scaler = counters.monitor_detector

            scaler_channel = getattr(
                scaler.channels, scaler.channels_name_map[counters.monitor]
            )

            # Changing the preset already forces the gate to the "Y"
            yield from mv(scaler_channel.preset, abs(count_time))

        elif count_time > 0:
            args = ()
            for det in detectors:
                original_times[det.preset_monitor] = yield from rd(
                    det.preset_monitor
                )
                args += (det.preset_monitor, count_time)
            yield from mv(*args)

        else:
            raise ValueError("count_time cannot be zero.")

    def reset():
        if count_time < 0 and counters.is_scaler_monitor:
            scaler = counters.monitor_detector
            scaler_channel = getattr(
                scaler.channels, scaler.channels_name_map[counters.monitor]
            )
            yield from mv(scaler_channel.gate, "N")
        else:
            # A failed restore must not abort a long macro; the next scan sets
            # its own count time anyway (issue #111).
            for _mon, _time in original_times.items():
                if _time <= 0:
                    logger.warning(
                        "Not restoring %s to invalid preset %s.",
                        _mon.name,
                        _time,
                    )
                    continue
                try:
                    yield from mv(_mon, _time)
                except FailedStatus as exc:
                    logger.warning(
                        "Could not restore %s to %s: %s", _mon.name, _time, exc
                    )

    def _inner_plan():
        yield from setup()
        return (yield from plan)

    if count_time is None:
        return (yield from plan)
    else:
        return (yield from finalize_wrapper(_inner_plan(), reset()))


def stage_dichro_wrapper(plan, dichro, lockin, sgz, positioner):
    """
    Stage dichoic scans.

    Parameters
    ----------
    plan : iterable or iterator
        a generator, list, or similar containing `Msg` objects
    dichro : boolean
        Flag that triggers the stage/unstage process of dichro scans.
    lockin : boolean
        Flag that triggers the stage/unstage process of lockin scans.
    sgz : boolean
        Flag for softgluezynq-triggered scans. Like `lockin`, it switches the
        phase retarder into AC mode while the plan runs.
    positioner : list
        Motors being scanned. Their names are passed to the dichro plotting
        settings as ``positioner1``...``positionerN``. Entries may be None.

    Yields
    ------
    msg : Msg
        messages from plan, with 'subscribe' and 'unsubscribe' messages
        inserted and appended
    """
    _hinted_devices = []
    _lockin_devices = []
    _dichro_token = [None, None]

    def _stage():
        if dichro and lockin:
            raise ValueError("Cannot have both dichro and lockin = True.")

        if lockin:
            for det in counters.detectors:
                hints = det.hints["fields"]
                for name in hints:
                    if det in oregistry.findall("scaler"):
                        dev = getattr(
                            det.channels, det.channels_name_map[name]
                        ).s
                    else:
                        dev = oregistry.find(name.replace("_", "."))
                    _hinted_devices.append(dev)
                    dev.kind = "normal"

            for scaler in counters._available_scalers:
                for ch in ["LockDC", "LockAC"]:
                    if ch in scaler.channels_name_map.keys():
                        device = getattr(
                            scaler.channels, scaler.channels_name_map[ch]
                        ).s
                        device.kind = "hinted"
                        _lockin_devices.append(device)

            if pr_setup.positioner is None:
                raise ValueError("Phase retarder was not selected.")

            if "th" in pr_setup.positioner.name:
                raise TypeError(
                    "Theta motor cannot be used in lock in!"
                    "Please run pr_setup.config() and choose pzt."
                )

        if lockin or sgz:
            # TODO: This is a bit of a workaround because the select DC and
            # select AC button have a bit of a lag. If we do multiple lockin
            # scans back to back, it may not turn on the AC because the
            # select DC done in the previous scan may not have taken effect.
            # Ideally this would be in the device itself, it would wait until
            # the status changed.

            def _change_mode(mode):
                _val = 0 if mode == "selectDC" else 2
                _button = getattr(pr_setup.positioner.parent, mode)
                yield from mv(_button, 1)
                for _ in range(10):
                    _st = yield from rd(pr_setup.positioner.parent.ACstatus)
                    if _st == _val:
                        break
                    yield from sleep(0.1)

            initial_status = yield from rd(pr_setup.positioner.parent.ACstatus)
            if initial_status != 0:
                yield from _change_mode("selectDC")

            yield from _change_mode("selectAC")

        if dichro:
            for i in range(len(positioner)):
                setattr(
                    plot_dichro_settings.settings,
                    f"positioner{i + 1}",
                    None if positioner[i] is None else positioner[i].name,
                )

            if len(counters.plot_names) != 0:
                if len(counters.plot_names) > 1:
                    msg = (
                        "There is more than one plotting detector selected, "
                        "but only one can be used. Will use the first one: "
                        f"{counters.plot_names[0]}."
                    )
                    logger.warning(msg)
                    print(f"\n=== Warning: {msg} ===")

                plot_dichro_settings.settings.detector = counters.plot_names[0]

            plot_dichro_settings.settings.monitor = counters.monitor_field

            dichro_bec.enable_plots()
            bec.disable_plots()

            _dichro_token[0] = yield from subscribe("all", plot_dichro_settings)
            # move PZT to center.
            if "pzt" in pr_setup.positioner.name:
                yield from mv(
                    pr_setup.positioner, pr_setup.positioner.parent.center.get()
                )

            pzt = _oscillating_pr_pzt()
            if pzt is not None:
                yield from mv(pzt.selectDC, 1)

    def _unstage():
        pzt = _oscillating_pr_pzt()
        if pzt is not None:
            yield from mv(pzt.selectDC, 1)

        if lockin:
            for dev in _lockin_devices:
                dev.kind = "normal"

            for dev in _hinted_devices:
                dev.kind = "hinted"

        if dichro:
            # move PZT to off center.
            if "pzt" in pr_setup.positioner.name:
                yield from mv(
                    pr_setup.positioner,
                    pr_setup.positioner.parent.center.get()
                    + pr_setup.offset.get(),
                )

            yield from unsubscribe(_dichro_token[0])
            dichro_bec.disable_plots()
            bec.enable_plots()

        if sgz:
            sgz_vortex = oregistry.find("sgz_vortex")
            if sgz_vortex in counters.detectors:
                counters.detectors.remove(sgz_vortex)

    def _inner_plan():
        yield from _stage()
        return (yield from plan)

    return (yield from finalize_wrapper(_inner_plan(), _unstage()))


def stage_magnet911_wrapper(plan, magnet, persistent=True):
    """
    Stage the 911T magnet.

    Turns on/off the persistence switch heater before/after the magnetic field
    scan or move.

    Parameters
    ----------
    plan : iterable or iterator
        a generator, list, or similar containing `Msg` objects
    magnet : boolean
        Flag that triggers the stage/unstage.
    persistent : boolean, optional
        If True (default), the persistence switch heater is turned back off
        when the plan ends, leaving the magnet in persistent mode. Set False
        to leave the heater on, e.g. between the moves of a field sequence.

    Yields
    ------
    msg : Msg
        messages from plan, with 'subscribe' and 'unsubscribe' messages
        inserted and appended
    """

    magnet911 = oregistry.find("magnet911", allow_none=True)
    if magnet911 is None:
        # raise ValueError("magnet911 is not registered in the oregistry.")
        logger.debug("magnet911 is not registered in the oregistry.")

    def _stage():
        _ready = yield from rd(magnet911.ps.ready)
        if _ready == 0:
            logger.info("Waiting for magnet to be ready.")

        _start_time = time()
        while _ready == 0:
            _message = yield from rd(magnet911.ps.status)
            print(_message, end="\r")

            if time() - _start_time > 10 * 60:
                raise TimeoutError("Magnet took more than 10 min to be ready.")

            yield from sleep(0.1)
            _ready = yield from rd(magnet911.ps.ready)

    def _unstage():
        _heater = yield from rd(magnet911.ps.heater)
        if _heater in [0, "ON"]:
            if persistent:
                yield from mv(magnet911.ps.set_persistent, 1)
        else:
            logger.warning("Persistent heater is already off.")

    def _inner_plan():
        yield from _stage()
        return (yield from plan)

    if magnet:
        return (yield from finalize_wrapper(_inner_plan(), _unstage()))
    else:
        return (yield from plan)


def stage_4idg_softglue_wrapper(plan, use_sg):
    """Stage the 4IDG SoftGlue FPGA for fly-scan position streaming.

    Resets the SoftGlue buffers, enables DMA and starts the position stream
    before the plan, then flushes the circular buffer, disables DMA and stops
    the stream afterwards.

    Parameters
    ----------
    plan : iterable or iterator
        a generator, list, or similar containing `Msg` objects
    use_sg : boolean
        Flag that triggers the stage/unstage. If False, the plan passes
        through unchanged. If True, the 'gsgz' and 'pos_stream' devices must
        be in the oregistry otherwise a ValueError is raised.

    Yields
    ------
    msg : Msg
        messages from plan, with the staging messages inserted and appended
    """
    sg = oregistry.find("gsgz", allow_none=True)
    pos_stream = oregistry.find("pos_stream", allow_none=True)

    def _stage():
        if sg is None:
            raise ValueError("4idG softglue must be loaded in oregistry!")

        if pos_stream is None:
            raise ValueError("Positioner stream must be loaded in oregistry!")

        # Reset softglue, make sure ckInt is enabled.
        yield from mv(
            sg.buffers.in1.signal,
            "1!",
            # sg.buffers.in2.signal, "1!",
            sg.buffers.in4.signal,
            "1",
        )

        # Clear and enable DMA
        yield from sg.clear_enable_dma()

        # Start pos stream

        yield from mv(
            pos_stream.cam.array_counter, 0, pos_stream.hdf1.capture, 1
        )
        yield from mv(pos_stream.cam.acquire, 1)

    def _unstage():
        # Make sure that the circular buffer is emptied
        for _ in range(7):
            yield from mv(sg.scaltostream.flush.signal, "1!")
            yield from sleep(0.1)

        # Clear and disable DMA
        yield from sg.clear_disable_dma()

        # Stop softglue
        yield from mv(sg.buffers.in4.signal, "0")

        # Stop position stream
        yield from mv(pos_stream.hdf1.capture, 0)
        yield from mv(pos_stream.cam.acquire, 0)

    def _inner_plan():
        yield from _stage()
        return (yield from plan)

    if use_sg:
        return (yield from finalize_wrapper(_inner_plan(), _unstage()))
    else:
        return (yield from plan)


extra_devices_decorator = make_decorator(extra_devices_wrapper)
configure_counts_decorator = make_decorator(configure_counts_wrapper)
stage_dichro_decorator = make_decorator(stage_dichro_wrapper)
stage_magnet911_decorator = make_decorator(stage_magnet911_wrapper)
stage_4idg_softglue_decorator = make_decorator(stage_4idg_softglue_wrapper)
