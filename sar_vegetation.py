"""
sar_vegetation.py - Sentinel-1 Radar Vegetation Index (monsoon fallback).

WHY THIS EXISTS
---------------
Optical NDVI is unavailable under monsoon cloud. Evidence from production:
the pipeline skipped 100% of lands in August 2026 and 99.1% in July.
Kharif (June-September) is the primary Indian growing season, so the
platform was blind exactly when advisory value is highest.

Radar penetrates cloud. v1 already fetched Sentinel-1 every night on a
30-day lookback and fed it to this (sar_soil_moisture.py, verbatim):

    index = 0.6 * vv_db + 0.4 * (vv_db - vh_db)

which used uncalibrated GRD DN, had no cited derivation for the weights,
returned dimensionless dB compared against thresholds as if it were
volumetric moisture, and produced NULL in 100% of rows.

v2 computes RVI (Radar Vegetation Index), the dual-pol form
(RVI = 4*sigma0_VH / (sigma0_VV + sigma0_VH), Mandal et al. 2020, RSE 247)
in linear power. Its mathematical range is [0, 2] (maximum when VH == VV);
v2.1 clipped it to [0, 1], which truncated every pixel with VH/VV > 1/3 -
i.e. exactly the dense-canopy pixels the index exists to detect (F-9).

RVI is NOT NDVI and is never written to ndvi_value. It is stored in its own
column with observation_source='sentinel-1' so the decision brain can weight
it appropriately and never confuse a radar proxy for an optical measurement.
"""

import numpy as np
from config import S1_MIN_VALID_PIXELS


# radar-gamma0 fix (2026-12-07): the old guard ADDED EPS = 1e-6 to every
# denominator and to every mean before log10. Real gamma0 over a field is
# ~1e-3..1, so a fixed additive term is a bias, not a guard (it was ~10-100 %
# of the wrongly scaled values the radar read produced). VV and VH are masked
# to finite values > 0 below, so a valid denominator or mean is never 0; the
# guards here only turn an impossible 0 into "no value" and change nothing else.
def _safe_div(num, den):
    return num / np.where(den > 0, den, np.nan)


def _db(x):
    return round(float(10.0 * np.log10(x)), 3) if (np.isfinite(x) and x > 0) else None


def rvi_from_gamma0(vv: np.ndarray, vh: np.ndarray,
                    weights: np.ndarray = None) -> dict:
    """
    vv, vh: linear-power gamma0 arrays (sentinel-1-rtc assets are already
    calibrated gamma0; do NOT pass dB).
    weights: per-cell coverage fraction (v3). When given, every mean is
    coverage-weighted and `epc` is the radar effective pixel count - the
    same spatial-support primitive the optical path uses. One
    implementation, two sensors: a boundary cell must not count as a whole
    radar pixel any more than as a whole optical one.
    """
    vv = np.where(np.isfinite(vv) & (vv > 0), vv, np.nan)
    vh = np.where(np.isfinite(vh) & (vh > 0), vh, np.nan)

    rvi = _safe_div(4.0 * vh, vv + vh)
    rvi = np.clip(rvi, 0.0, 2.0)

    # Cross-pol ratio: complementary structure/moisture signal
    cr = _safe_div(vh, vv)

    valid = np.isfinite(rvi) & np.isfinite(cr)
    if weights is not None:
        w = np.where(valid, np.asarray(weights, dtype="float64"), 0.0)
        valid = valid & (w > 0)
    else:
        w = valid.astype("float64")

    n = int(np.count_nonzero(valid))
    epc = float(w.sum())
    if n < S1_MIN_VALID_PIXELS:
        return {"rvi_mean": None, "rvi_std": None, "cross_ratio_db": None,
                "valid_pixels": n, "epc": round(epc, 4), "rvi_array": rvi,
                "accepted": False,
                "reject_reason": f"valid_pixels {n} < {S1_MIN_VALID_PIXELS}"}

    sw = w.sum()
    wmean = lambda a: float((np.where(valid, a, 0.0) * w).sum() / sw)
    m_rvi = wmean(rvi)
    wstd = float(np.sqrt(max((w * (np.where(valid, rvi, m_rvi) - m_rvi) ** 2).sum() / sw, 0.0)))

    return {
        "rvi_mean": round(m_rvi, 4),
        "rvi_std": round(wstd, 4),
        "cross_ratio_db": _db(wmean(cr)),
        "vv_db_mean": _db(wmean(vv)),
        "vh_db_mean": _db(wmean(vh)),
        "valid_pixels": n,
        "epc": round(epc, 4),
        "rvi_array": rvi,
        "accepted": True,
        "reject_reason": None,
    }
