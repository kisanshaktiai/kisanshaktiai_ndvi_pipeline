"""
Every radar pass is measured, and a backfill widens the radar window too
(2026-12-07).

Found 2026-12-07: processor._process_s1 measured only pairs[0] - the newest
radar pass - so each land had 2-8 radar readings since August, and the
--backfill run widened the OPTICAL search to 120 days while the radar search
stayed at 24 days. Old radar rows (stored with the 1/10000 bug) could never be
re-measured, and a soil-wetness time series had too few passes to learn from.

Local-only: synthetic GeoTIFFs, no network, no database.
"""
import datetime as dt
import os
import sys
import types
from datetime import datetime, timezone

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

import processor  # noqa: E402

CRS = "EPSG:32643"
TR = from_origin(400000, 1900000, 10, 10)
INV = Transformer.from_crs(CRS, "EPSG:4326", always_xy=True).transform
LAND = {"id": "L", "tenant_id": "T", "area_acres": 10.0}


def _pass(tmp_path, sid, day, vv, vh, footprint=(390000, 1890000, 410000, 1910000), orbit=136):
    """One radar pass shaped like a live sentinel-1-rtc item (float32 gamma0)."""
    d = tmp_path / sid
    d.mkdir()
    for k, v in (("vv", vv), ("vh", vh)):
        with rasterio.open(d / f"{k}.tif", "w", driver="GTiff", height=60, width=60, count=1,
                           dtype="float32", crs=CRS, transform=TR, nodata=-32768.0) as f:
            f.write(np.full((60, 60), v, dtype="float32"), 1)
    return types.SimpleNamespace(
        id=sid, datetime=dt.datetime(2026, 11, day, 0, 55, tzinfo=dt.timezone.utc),
        properties={"platform": "sentinel-1d", "sat:relative_orbit": orbit,
                    "sat:orbit_state": "descending", "sar:instrument_mode": "IW"},
        geometry=mapping(shp_transform(INV, box(*footprint))),
        assets={k: types.SimpleNamespace(href=str(d / f"{k}.tif"), extra_fields={}) for k in ("vv", "vh")})


def _field():
    return shp_transform(INV, box(400100, 1899600, 400300, 1899800))


def _run(pairs, ledger=None, report=None):
    report = report if report is not None else {"geometry_fingerprint": "fp"}
    rows = processor._process_s1(LAND, _field(), False, "high", 40000.0, report, 40000.0,
                                 ledger=ledger or {}, s1_search=lambda: pairs)
    return rows, report


def test_every_pass_in_the_window_is_measured_newest_first(tmp_path):
    p24 = _pass(tmp_path, "S1_D24", 24, 0.10, 0.0135)
    p12 = _pass(tmp_path, "S1_D12", 12, 0.05, 0.0100)
    p6 = _pass(tmp_path, "S1_D6", 6, 0.08, 0.0120)
    rows, _ = _run([("sentinel-1-rtc", p) for p in (p24, p12, p6)])
    assert [r["scene_id"] for r in rows] == ["S1_D24", "S1_D12", "S1_D6"]
    assert [r["acquisition_date"] for r in rows] == ["2026-11-24", "2026-11-12", "2026-11-06"]
    # each pass keeps its OWN values (no pass is a copy of another)
    vv = [r["metadata"]["vv_db_mean"] for r in rows]
    assert vv == pytest.approx([10 * np.log10(0.10), 10 * np.log10(0.05), 10 * np.log10(0.08)], abs=5e-4)


def test_ledger_skips_only_the_passes_already_measured(tmp_path):
    p24 = _pass(tmp_path, "S1_D24", 24, 0.10, 0.0135)
    p12 = _pass(tmp_path, "S1_D12", 12, 0.05, 0.0100)
    rows, report = _run([("sentinel-1-rtc", p24), ("sentinel-1-rtc", p12)],
                        ledger={"S1_D24": [("fp", "accepted")]})
    # before 2026-12-07 a known NEWEST pass meant no radar at all; the older
    # pass is now measured
    assert [r["scene_id"] for r in rows] == ["S1_D12"]
    assert report["scenes_skipped_known"] == 1 and report["prior_accepted_in_window"] is True
    # a pass known for a DIFFERENT boundary is measured again
    rows2, _ = _run([("sentinel-1-rtc", p24)], ledger={"S1_D24": [("other-fp", "accepted")]})
    assert [r["scene_id"] for r in rows2] == ["S1_D24"]


def test_two_slices_of_one_pass_give_one_row_from_the_slice_holding_the_field(tmp_path):
    partial = _pass(tmp_path, "S1_SLICE_PARTIAL", 24, 0.20, 0.02,
                    footprint=(400200, 1890000, 410000, 1910000))     # cuts through the field
    whole = _pass(tmp_path, "S1_SLICE_WHOLE", 24, 0.10, 0.0135)       # contains the field
    rows, _ = _run([("sentinel-1-rtc", partial), ("sentinel-1-rtc", whole)])
    assert [r["scene_id"] for r in rows] == ["S1_SLICE_WHOLE"]
    # different orbits on the same date are different passes: both kept
    other = _pass(tmp_path, "S1_ORBIT63", 24, 0.09, 0.0110, orbit=63)
    rows2, _ = _run([("sentinel-1-rtc", whole), ("sentinel-1-rtc", other)])
    assert [r["scene_id"] for r in rows2] == ["S1_SLICE_WHOLE", "S1_ORBIT63"]


def test_a_failing_pass_does_not_lose_the_other_passes(tmp_path):
    good = _pass(tmp_path, "S1_GOOD", 24, 0.10, 0.0135)
    bad = _pass(tmp_path, "S1_BAD", 12, 0.10, 0.0135)
    bad.assets["vv"].href = str(tmp_path / "missing.tif")
    rows, report = _run([("sentinel-1-rtc", good), ("sentinel-1-rtc", bad)],
                        report={"geometry_fingerprint": "fp", "scene_errors": []})
    assert [r["scene_id"] for r in rows] == ["S1_GOOD"]
    assert [e["scene_id"] for e in report["scene_errors"]] == ["S1_BAD"]


def test_backfill_widens_the_per_land_radar_search(monkeypatch):
    seen = []
    monkeypatch.setattr(processor, "search_s1", lambda geom, days=None, end=None: seen.append(days) or [])
    monkeypatch.setattr(processor, "S1_MODE", "always")
    land = {"id": "L", "tenant_id": "T", "area_acres": 10.0, "boundary_geom": mapping(_field()),
            "ndvi_thumbnail_url": "x"}
    for lookback, want in ((None, None), (20, 24), (120, 120)):
        seen.clear()
        processor.process_land(dict(land), lookback_days=lookback, scenes=[], history=[])
        assert seen == [want]


def test_backfill_widens_the_block_radar_search(monkeypatch):
    import main
    import sentinel_search
    seen = []
    monkeypatch.setattr(sentinel_search, "search_s1", lambda geom, days=None, end=None: seen.append(days) or [])
    monkeypatch.setattr(main, "optical_history_batch", lambda ids, days: {})

    def fake_measure(land, lookback, scenes, blocks, ledger=None, history=None,
                     s1_search=None, s1_block_for=None):
        s1_search()
        return {}
    monkeypatch.setattr(main, "measure_land", fake_measure)
    monkeypatch.setattr(main, "persist_block", lambda pendings, lookback, run: [])
    for lookback, want in ((20, 24), (120, 120)):
        seen.clear()
        main.handle_block([{"id": "L", "tenant_id": "T"}], _field(), [], lookback,
                          datetime.now(timezone.utc), incremental=False)
        assert seen == [want]
