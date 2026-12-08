"""Peak statistics for a single 1D curve.

One implementation, used by two callers that must not disagree:

* :mod:`id4_common.plans.peak_position` -- the ``cen``/``com``/``maxi``/
  ``mini`` plans that actually move a positioner, in the Bluesky session.
* :mod:`id4_common.gui.tabs.scanplot` -- the peak readout, the dotted marker
  lines and the four "Go to" buttons, in the *GUI* process.  The buttons run
  the plans, so the number on screen is the number the plan moves to.

``com``/``max``/``min``/``fwhm`` come from ``apstools.utils.xy_statistics``;
``cen`` is the midpoint of the half-maximum crossings of the tallest peak
(``scipy.signal.peak_widths``).  The module imports nothing from the session
(no catalog, no devices), so the GUI process can use it directly.
"""

import numpy as np
from apstools.utils import xy_statistics
from scipy import signal

__all__ = ["STATISTICS", "derivative", "peak_statistics"]

#: Statistics returned by :func:`peak_statistics`, in display order.
STATISTICS = ("cen", "com", "max", "min", "fwhm")


def _finite_pairs(x, y):
    """Return ``x``/``y`` as float arrays with non-finite pairs dropped.

    Dividing a detector by a monitor yields ``NaN`` wherever the monitor read
    zero, and the derivative has ``NaN`` where a step in x is zero, so holes
    in the middle of a curve are normal.
    """
    x = np.asarray(x, dtype=float).ravel()
    y = np.asarray(y, dtype=float).ravel()
    size = min(x.size, y.size)
    x, y = x[:size], y[:size]
    keep = np.isfinite(x) & np.isfinite(y)
    return x[keep], y[keep]


def _fwhm_midpoint(x, y):
    """Return the midpoint of the half-max crossings (``cen``).

    Falls back to ``x_at_max_y`` if no peak is found; ``None`` for a flat
    curve, which has no peak at all.
    """
    if x.size < 2:
        return float(x[0]) if x.size else None
    if y.min() == y.max():
        return None

    peaks_idx, _ = signal.find_peaks(y)
    if peaks_idx.size == 0:
        # No real peaks; fall back to the global max.
        peaks_idx = np.array([int(np.argmax(y))])

    # Use the tallest peak as the reference.
    main = peaks_idx[int(np.argmax(y[peaks_idx]))]
    widths = signal.peak_widths(y, [main], rel_height=0.5)
    # peak_widths returns (widths, width_heights, left_ips, right_ips) where
    # left_ips/right_ips are interpolated sample positions.
    left_x = float(np.interp(widths[2][0], np.arange(x.size), x))
    right_x = float(np.interp(widths[3][0], np.arange(x.size), x))
    return 0.5 * (left_x + right_x)


def peak_statistics(x, y):
    """Compute peak statistics for one curve.

    Parameters
    ----------
    x, y : sequence of float
        The curve, in acquisition order.  Non-finite pairs are dropped.

    Returns
    -------
    dict
        Keys ``"cen"``, ``"com"``, ``"max"``, ``"min"`` and ``"fwhm"``.
        ``cen``, ``com`` and ``fwhm`` are floats; ``max`` and ``min`` are
        ``(x, y)`` tuples.  A statistic that is not defined for this curve
        (a flat line has no ``max``) is ``None`` rather than an error.
    """
    x, y = _finite_pairs(x, y)
    out = dict.fromkeys(STATISTICS)
    if x.size == 0:
        return out
    try:
        stats = xy_statistics(x, y)
    except (ValueError, ZeroDivisionError, FloatingPointError):
        # A curve summing to zero (a derivative, say) has no centroid.
        stats = {}

    if stats.get("centroid") is not None:
        out["com"] = float(stats["centroid"])
    if stats.get("x_at_max_y") is not None:
        out["max"] = (float(stats["x_at_max_y"]), float(stats["max_y"]))
    if stats.get("x_at_min_y") is not None:
        out["min"] = (float(stats["x_at_min_y"]), float(stats["min_y"]))
    if stats.get("fwhm") is not None:
        out["fwhm"] = float(stats["fwhm"])
    cen = _fwhm_midpoint(x, y)
    if cen is not None:
        out["cen"] = float(cen)
    return out


def derivative(x, y):
    """Return ``dy/dx``, one value per point.

    ``numpy.gradient`` copes with the uneven point spacing a ``lup`` on a
    slow axis can produce.  A step in x of zero would divide by zero, so
    those points become ``NaN``, which :func:`peak_statistics` drops.
    """
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    size = min(x.size, y.size)
    out = np.full(y.size, np.nan)
    # Two points are the minimum numpy.gradient will accept.
    if size < 2:
        return out
    with np.errstate(divide="ignore", invalid="ignore"):
        slope = np.gradient(y[:size], x[:size])
    slope[~np.isfinite(slope)] = np.nan
    out[:size] = slope
    return out
