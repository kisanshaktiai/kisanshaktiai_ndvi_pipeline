"""
Radar values must be physically correct (v3.3 radar-gamma0 fix, 2026-12-07).

Found 2026-12-07: Sentinel-1 RTC VV/VH went through the optical converter
(raster_utils.to_reflectance) and were multiplied by the Sentinel-2 default
scale 1/10000, then sar_vegetation added EPS = 1e-6 to the tiny results. A
field of true VV 0.1 / VH 0.0135 was stored as vv_db_mean -49.59 dB,
vh_db_mean -56.29 dB and RVI 0.4372 (true 0.4758). Production ndvi_data held
225 radar rows averaging -48 to -49 dB VV. Every earlier radar test compared
the block read with the per-land read only - never an absolute value - so the
bug passed CI. These tests pin absolute values.

Local-only: synthetic GeoTIFFs, no network, no database.
"""
import datetime as dt
import os
import sys
import types

import numpy as np
import pytest
import rasterio
from pyproj import Transformer
from rasterio.transform import from_origin
from shapely.geometry import box, mapping
from shapely.ops import transform as shp_transform

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SUPABASE_URL", "http://localhost")
os.environ.setdefault("SUPABASE_KEY", "test")

import raster_utils as ru  # noqa: E402
import processor  # noqa: E402
import sar_vegetation  # noqa: E402
import tile_reader  # noqa: E402

CRS = "EPSG:32643"
TR = from_origin(400000, 1900000, 10, 10)
INV = Transformer.from_crs(CRS, "EPSG:4326", always_xy=True).transform
RTC_NODATA = -32768.0                       # as declared by live sentinel-1-rtc assets

VV, VH = 0.1, 0.0135                         # known linear gamma0
VV_DB = 10.0 * np.log10(VV)                  # -10.000
VH_DB = 10.0 * np.log10(VH)                  # -18.697
RVI = 4.0 * VH / (VV + VH)                   # 0.47577
CR_DB = 10.0 * np.log10(VH / VV)             # -8.697


def _rtc_item(tmp_path, values, sid="S1_KNOWN", props=None, nodata_cells=()):
    """A radar item shaped like a live Planetary Computer sentinel-1-rtc item:
    float32 gamma0, nodata -32768, raster:bands WITHOUT scale/offset."""
    d = tmp_path / sid
    d.mkdir()
    for k, v in values.items():
        a = np.full((60, 60), v, dtype="float32")
        for r, c in nodata_cells:
            a[r, c] = RTC_NODATA
        with rasterio.open(d / f"{k}.tif", "w", driver="GTiff", height=60, width=60, count=1,
                           dtype="float32", crs=CRS, transform=TR, nodata=RTC_NODATA) as f:
            f.write(a, 1)
    properties = {"platform": "sentinel-1a", "sat:relative_orbit": 63,
                  "sar:instrument_mode": "IW", "sat:orbit_state": "descending"}
    properties.update(props or {})
    rb = [{"nodata": RTC_NODATA, "data_type": "float32", "spatial_resolution": 10}]
    return types.SimpleNamespace(
        id=sid, datetime=dt.datetime(2026, 9, 19, tzinfo=dt.timezone.utc),
        properties=properties,
        geometry=mapping(shp_transform(INV, box(390000, 1890000, 410000, 1910000))),
        assets={k: types.SimpleNamespace(href=str(d / f"{k}.tif"), extra_fields={"raster:bands": rb})
                for k in values})


def _field(x0=400100, y0=1899600, x1=400300, y1=1899800):
    return shp_transform(INV, box(x0, y0, x1, y1))


def _radar_row(item, g, block=None):
    land = {"id": "L", "tenant_id": "T", "area_acres": 10.0}
    rows = processor._process_s1(land, g, False, "high", 40000.0, {}, 40000.0, ledger={},
                                 s1_search=lambda: [("sentinel-1-rtc", item)],
                                 s1_block_for=(lambda it: block) if block is not None else None)
    assert len(rows) == 1
    return rows[0]


# ---------------------------------------------------------------------------
# absolute values - the tests that would have caught the bug
# ---------------------------------------------------------------------------
def test_known_gamma0_gives_true_db_means_and_exact_rvi(tmp_path):
    item = _rtc_item(tmp_path, {"vv": VV, "vh": VH})
    row = _radar_row(item, _field())
    md = row["metadata"]
    assert md["vv_db_mean"] == pytest.approx(VV_DB, abs=5e-4)          # -10.00 dB, was -49.59
    assert md["vh_db_mean"] == pytest.approx(VH_DB, abs=5e-4)          # -18.70 dB, was -56.29
    assert row["rvi_value"] == round(RVI, 4)                           # 0.4758, was 0.4372
    assert row["cross_ratio_db"] == pytest.approx(CR_DB, abs=5e-4)     # -8.70 dB, was -9.11
    assert md["pipeline_version"] == "v3.3"


def test_block_read_gives_the_same_true_values_as_per_land_read(tmp_path):
    item = _rtc_item(tmp_path, {"vv": VV, "vh": VH})
    g = _field()
    block = tile_reader.read_scene_block(item, ["vv", "vh"], g, categorical=(), extra_pad_m=0.0)
    assert set(block.bands) == {"vv", "vh"}
    a, b = _radar_row(item, g), _radar_row(item, g, block=block)
    keys = ("rvi_value", "rvi_std", "cross_ratio_db", "effective_pixel_count", "valid_pixels",
            "total_pixels", "coverage_weighted_purity")
    assert {k: a.get(k) for k in keys} == {k: b.get(k) for k in keys}
    for k in ("vv_db_mean", "vh_db_mean"):
        assert a["metadata"][k] == b["metadata"][k]
    assert b["metadata"]["vv_db_mean"] == pytest.approx(VV_DB, abs=5e-4)
    # and array-for-array identical gamma0 through both readers
    x = ru.read_band(item, "vv", g, radar=True)
    y = tile_reader.subset_band(block, "vv", g, radar=True)
    np.testing.assert_array_equal(x[0], y[0])
    np.testing.assert_array_equal(x[3], y[3])
    assert x[1] == y[1]


def test_rvi_and_cross_ratio_carry_no_additive_eps():
    rng = np.random.default_rng(11)
    vv = 0.05 + 0.2 * rng.random(50)                  # cropland-like, VH < VV, so the
    vh = 0.002 + 0.04 * rng.random(50)                # existing [0, 2] RVI clip is not hit
    r = sar_vegetation.rvi_from_gamma0(vv, vh)
    np.testing.assert_array_equal(r["rvi_array"], 4.0 * vh / (vv + vh))   # exact, no EPS
    assert r["vv_db_mean"] == round(float(10.0 * np.log10(vv.mean())), 3)
    assert r["vh_db_mean"] == round(float(10.0 * np.log10(vh.mean())), 3)
    assert r["cross_ratio_db"] == round(float(10.0 * np.log10((vh / vv).mean())), 3)


# ---------------------------------------------------------------------------
# masking: only non-finite, <= 0 and nodata - no reflectance ceiling
# ---------------------------------------------------------------------------
def test_to_gamma0_masks_only_nonfinite_and_nonpositive():
    out = ru.to_gamma0(np.array([0.1, 1.5, 3.0, 0.0, -0.01, np.nan, np.inf], dtype="float32"))
    np.testing.assert_array_equal(out[:3], np.array([0.1, 1.5, 3.0], dtype="float32"))
    assert np.isnan(out[3:]).all()


def test_bright_gamma0_above_reflectance_max_is_kept_and_nodata_is_dropped(tmp_path):
    # 1.5 > REFLECTANCE_MAX (1.2) would have been masked by the optical converter
    item = _rtc_item(tmp_path, {"vv": 1.5, "vh": 0.3}, sid="S1_BRIGHT",
                     nodata_cells=[(30, 15), (31, 16), (32, 17)])
    clean = _rtc_item(tmp_path, {"vv": 1.5, "vh": 0.3}, sid="S1_BRIGHT_CLEAN")
    g = _field(400100, 1899600, 400300, 1899800)        # covers rows 20-39, cols 10-29
    arr, _tr, _crs, cov = ru.read_band(item, "vv", g, radar=True)
    arr_c, _, _, cov_c = ru.read_band(clean, "vv", g, radar=True)
    vals = arr[cov > 0]
    assert not np.isnan(vals).any()                       # 1.5 is NOT masked
    assert np.nanmax(vals) == pytest.approx(1.5) and np.nanmin(vals) == pytest.approx(1.5)
    # exactly the three -32768 cells leave the footprint (coverage 0, value NaN)
    dropped = (cov_c > 0) & ~(cov > 0)
    assert int(dropped.sum()) == 3 and np.isnan(arr[dropped]).all()
    row = _radar_row(item, g)
    assert row["metadata"]["vv_db_mean"] == pytest.approx(10.0 * np.log10(1.5), abs=5e-4)


# ---------------------------------------------------------------------------
# optical path unchanged
# ---------------------------------------------------------------------------
def test_optical_band_is_still_scaled_exactly_as_before(tmp_path):
    p = tmp_path / "B04.tif"
    dn = np.full((40, 40), 3000, dtype="uint16")
    dn[0, 0] = 13500                                       # > REFLECTANCE_MAX after scaling
    with rasterio.open(p, "w", driver="GTiff", height=40, width=40, count=1, dtype="uint16",
                       crs=CRS, transform=TR, nodata=0) as f:
        f.write(dn, 1)
    item = types.SimpleNamespace(
        id="S2_T", properties={"s2:processing_baseline": "05.12"},
        assets={"B04": types.SimpleNamespace(href=str(p), extra_fields={})})
    g = _field(400000, 1899600, 400200, 1900000)
    default = ru.read_band(item, "B04", g)
    explicit = ru.read_band(item, "B04", g, radar=False)
    np.testing.assert_array_equal(default[0], explicit[0])
    vals = default[0][default[3] > 0]
    # baseline >= 04.00, no raster:bands: (DN - 1000) / 10000 -> 3000 DN = 0.2
    assert np.nanmax(vals) == pytest.approx(0.2, abs=1e-7)
    assert np.isnan(vals).sum() == 1                       # the 13500 DN cell, masked as before
    raw = np.array([3000, 13500, 900], dtype="uint16")
    np.testing.assert_array_equal(ru.band_values(raw, item, "B04"),
                                  ru.to_reflectance(raw, item, "B04"))


# ---------------------------------------------------------------------------
# viewing geometry on the radar row (metadata only, no new column)
# ---------------------------------------------------------------------------
def test_radar_row_records_pass_direction_and_null_angle_when_item_has_none(tmp_path):
    item = _rtc_item(tmp_path, {"vv": VV, "vh": VH})
    vg = _radar_row(item, _field())["metadata"]["viewing_geometry"]
    assert vg == {"orbit_state": "descending", "incidence_angle_deg": None,
                  "incidence_angle_source": None}


def test_radar_row_records_incidence_angle_when_item_carries_one(tmp_path):
    item = _rtc_item(tmp_path, {"vv": VV, "vh": VH}, sid="S1_ANGLE",
                     props={"sat:orbit_state": "ascending", "view:incidence_angle": 38.41})
    vg = _radar_row(item, _field())["metadata"]["viewing_geometry"]
    assert vg == {"orbit_state": "ascending", "incidence_angle_deg": 38.41,
                  "incidence_angle_source": "view:incidence_angle"}


# ---------------------------------------------------------------------------
# version / processing identity
# ---------------------------------------------------------------------------
def test_pipeline_version_and_processing_identity_are_bumped():
    import main
    assert processor.PIPELINE_VERSION == "v3.3"
    assert main.PROCESSING_IDENTITY.startswith("measure:v3.3+")
