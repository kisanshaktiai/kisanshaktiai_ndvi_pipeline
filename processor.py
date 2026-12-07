"""
processor.py - per-acquisition field processing.

ONE ROW PER ACQUISITION. Every statistic in a row is spatial, computed over
the same buffered field on the same scene at the same instant. Temporal
analysis happens downstream over rows.

v3 CHANGE (smallholder evidence audit)
--------------------------------------
The measurement primitive is no longer "a pixel". Every cell contributes
the exact fraction of it that lies inside the farmer's polygon, so a
10-guntha (~1012 m2) field yields an area-true statistic with an explicit
effective pixel count (EPC ~= area/100), a purity, a spatial standard
error and an evidence tier - instead of an unweighted mean over whatever
whole cells the mask happened to select.

The old area-based plausibility gate is retired: with coverage weighting
EPC*100 m2 IS the measured area, so the F-1 over-count it was guarding
against is now impossible by construction. What remains is a cheap
identity assertion (coverage_area_error) that would catch a regression.

v2.2 CHANGES (forensic audit 2026-08-29)
----------------------------------------
F-1  Field footprint comes from the 10 m reference band's rasterio mask and
     is passed to scl_masks(); out-of-polygon cells can no longer be counted.
     A pixel-count plausibility gate refuses any observation whose field
     pixel count exceeds what the surveyed area can physically contain.
F-5  One physical Sentinel-2 acquisition arriving in two overlapping MGRS
     tiles (same datetime + relative orbit) is processed ONCE: the tile whose
     footprint contains the field is preferred.
F-8/F-10  Handled in raster_utils (NaN fill, no clipping of negatives).
NEW  Temporal plausibility flag: |delta NDVI| > TEMPORAL_MAX_DELTA against
     any stored optical observation within TEMPORAL_WINDOW_DAYS is recorded
     in metadata.temporal_outlier (flag, not rejection - harvest and
     flooding are real).
NEW  Per-scene exceptions are reported to the caller (scene_errors) so they
     reach ndvi_processing_logs instead of a console warning only.
"""

from typing import List, Optional, Tuple, Dict
import time
import numpy as np
from shapely.geometry import shape

from sentinel_search import search_s2, search_s1, acquisition_meta
from raster_utils import (read_band, scl_masks, apply_crop_mask,
                          measurement_field, resolve_geometry)
from indices import (compute_indices, validate_index, index_statistics,
                     weighted_index_statistics, weighted_histogram)
from sar_vegetation import rvi_from_gamma0
from quality import clean_pixel_tier, assess, evidence_tier
from raster_io import (render_ndvi_png, storage_path, upload_png, render_zone_png, zone_path,
                       render_truecolor_png, thumbnail_path)
from zone_stats import compute_zones
from tile_reader import subset_band, geometry_fingerprint
from resource_budget import RASTER_CACHE, COUNTERS
from config import (
    S1_MODE, S1_LOOKBACK_DAYS,
    FIELD_BUFFER_M, NDVI_DECIMALS, ENABLE_S1_FALLBACK, NDVI_HISTOGRAM_BINS,
    QUALITY_SATURATION_PIXELS, MICRO_LAND_ACRES, MICRO_LAND_FACTOR,
    GEOMETRY_CONFIDENCE_FACTOR, PIXEL_AREA_M2, PIXEL_COUNT_TOLERANCE,
    DEDUPE_TILE_OVERLAP, TEMPORAL_MAX_DELTA, TEMPORAL_WINDOW_DAYS,
    CLOUD_DILATION_PX, SPATIAL_STAT_METHOD, MIN_EPC, EPC_SATURATION,
    ENABLE_NDVI_IMAGES,
)
from logger import logger

# v3.2 (2026-09-23): measurement OUTPUT changed - parcel context now obeys the
# MIN_EPC evidence floor and reports large fields as not_applicable; radar
# picks the newest covering scene. The scene ledger is keyed on this version,
# so bumping it makes every scene re-evaluate once under the corrected rules.
# v3.3 (2026-12-07): radar values are now physically correct - VV/VH read as
# linear gamma0 (no optical 1/10000 scale), no additive EPS in RVI / cross-
# ratio / dB means, and pass direction + viewing angle recorded on every radar
# row. Rows with pipeline_version <= v3.2 carry vv_db_mean ~ -49 dB and a low-
# biased RVI. Optical NDVI/NDMI computation is unchanged.
PIPELINE_VERSION = "v3.3"

from config import NDVI_IMAGE_BUCKET


def _supabase():
    """
    Lazy handle. Imported inside the call so this module stays importable
    (and unit-testable) without Supabase credentials in the environment.
    """
    from db import supabase
    return supabase

# 10 m reference bands + the 20 m bands we resample onto them.
# Upper bound on the per-scene band arrays handed to later stages (bytes).
# A 56-acre holding at 10 m is ~0.4 MB per band; 32 MB leaves headroom for the
# largest realistic parcel while keeping 10 parallel workers well inside the
# runner's memory.
BAND_CACHE_MAX_BYTES = 32 * 1024 * 1024   # one scene's arrays; see also
# resource_budget.RASTER_CACHE, the process-wide ceiling across all workers.

S2_BANDS_10M = ["B02", "B03", "B04", "B08"]
S2_BANDS_20M = ["B05", "B8A", "B11"]

INDEX_COLUMNS = (
    ("NDVI",  "ndvi"),  ("SAVI",  "savi"),  ("EVI",   "evi"),
    ("NDRE",  "ndre"),  ("MCARI", "mcari"), ("NDMI",  "ndmi"),
    ("NDWI",  "ndwi"),  ("MNDWI", "mndwi_water"),
)


def _r(x, nd=NDVI_DECIMALS):
    """Round that treats 0.0 correctly and refuses non-finite values."""
    if x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(v):
        return None
    return round(v, nd)


def coverage_area_error(epc_total: float, measured_area_m2: float) -> float:
    """
    Relative error of the identity  EPC * 100 m2 == measured polygon area.

    With exact fractional coverage this is 0 to floating point, unless the
    polygon runs off the edge of the scene window (legitimate, and worth
    knowing) or the coverage computation fell back to binary. It replaces
    the v2.2 area/1.25 heuristic: that guard existed only because whole-cell
    counting could exceed the field, which coverage weighting makes
    impossible.
    """
    if not measured_area_m2 or measured_area_m2 <= 0:
        return 0.0
    return abs(epc_total * 100.0 - measured_area_m2) / measured_area_m2


# ---------------------------------------------------------------------------
# TILE-OVERLAP DEDUPLICATION  (F-5)
# ---------------------------------------------------------------------------
def dedupe_acquisitions(items: List, field_geom) -> List:
    """
    Collapse STAC items that are the SAME physical acquisition delivered in
    overlapping MGRS tiles. Key = (datetime, relative orbit, platform).
    Preference: the tile whose footprint contains the whole field, then the
    one with the larger intersection, then STAC order.
    """
    if not DEDUPE_TILE_OVERLAP:
        return items
    groups = {}
    order = []
    for it in items:
        p = it.properties
        key = (str(it.datetime), p.get("sat:relative_orbit"), p.get("platform"))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(it)

    kept = []
    for key in order:
        cands = groups[key]
        if len(cands) == 1:
            kept.append(cands[0])
            continue

        def score(it):
            try:
                g = shape(it.geometry)
                if g.contains(field_geom):
                    return 2.0 + g.intersection(field_geom).area
                return g.intersection(field_geom).area
            except Exception:
                return 0.0

        best = max(cands, key=score)
        kept.append(best)
        logger.info(
            f"Tile overlap: {len(cands)} items for {key[0]} orbit {key[1]}; "
            f"using {best.id}"
        )
    return kept


# ---------------------------------------------------------------------------
# SENTINEL-2
# ---------------------------------------------------------------------------
def process_acquisition(item, geom_measured, buffer_applied: bool,
                        land: dict, geom_conf: str = "high",
                        raw_area_m2: float = None,
                        reject_sink: Optional[list] = None,
                        error_sink: Optional[list] = None,
                        measured_area_m2: float = None,
                        geom_wgs84=None,
                        band_sink: Optional[dict] = None,
                        block=None,
                        history: Optional[List[dict]] = None) -> Optional[dict]:
    """
    Process ONE Sentinel-2 acquisition over ONE field.
    Returns a complete row dict, or None if the acquisition is rejected.
    """
    meta = acquisition_meta(item)
    _t0 = time.time()

    try:
        # --- band access: from the tile block when this scene was read for
        # the whole block, else a per-parcel read. tile_reader.subset_band
        # reproduces read_band exactly (tests/test_tile_reader.py asserts
        # array, coverage, transform and dilated SCL equality), so values are
        # identical either way and any block failure falls back silently.
        def _band(bk, reference=None, categorical=False):
            if block is not None:
                try:
                    got = subset_band(block, bk, geom_measured, reference=reference,
                                      categorical=categorical)
                except Exception as exc:
                    # A block-slicing failure must never become a lost
                    # observation: record why, then take the canonical path.
                    COUNTERS.bump("block_subset_errors")
                    logger.warning(f"block subset failed band={bk} scene={meta.get('scene_id')}: "
                                   f"{type(exc).__name__}: {exc} - falling back to per-parcel read")
                    got = None
                if got is not None:
                    return got
                COUNTERS.bump("block_fallback_reads")
            # read_band counts itself and classifies failures (raster_utils).
            return read_band(item, bk, geom_measured, reference=reference,
                             categorical=categorical)

        # --- reference grid: B04 at 10 m, WITH exact coverage -----------
        b04, ref_transform, ref_crs, coverage = _band("B04")
        ref = (b04.shape, ref_transform, ref_crs, coverage)

        with_ref = {"B04": b04}
        for bk in S2_BANDS_10M:
            if bk != "B04":
                with_ref[bk], _, _, _ = _band(bk, reference=ref)

        for bk in S2_BANDS_20M:
            try:
                with_ref[bk], _, _, _ = _band(bk, reference=ref)
            except Exception as e:
                logger.debug(f"Band {bk} unavailable on {meta['scene_id']}: {e}")

        # --- SCL: nearest resampling, padded+dilated --------------------
        scl, _, _, _ = _band("SCL", reference=ref, categorical=True)

        masks = scl_masks(scl, coverage=coverage)

        # --- SHARE THE BANDS ALREADY PAID FOR ----------------------------
        # Every band above is a windowed HTTP read against Planetary Computer.
        # The water-layer stage needs exactly these same bands over exactly
        # this window, and used to read all six again per scene. Hand the
        # arrays over instead. This happens for EVERY evaluated scene, not
        # only accepted ones, so no water evidence is lost when NDVI rejects
        # a scene (e.g. for cloud) that still shows open water in the clear
        # part of the field. Bounded by BAND_CACHE_MAX_BYTES so a very large
        # holding cannot exhaust the runner's memory; above that the water
        # stage falls back to reading, exactly as before.
        if band_sink is not None and meta.get("scene_id"):
            try:
                nbytes = sum(int(getattr(a, "nbytes", 0)) for a in with_ref.values())
                # Two ceilings: this scene's own size, and the PROCESS-WIDE budget
                # shared by every worker. The second one is what makes the memory
                # bound real rather than theoretical (release audit, 2026-09-22):
                # once the budget is spent, nothing is cached and the water stage
                # reads exactly as it did before caching existed.
                if nbytes > BAND_CACHE_MAX_BYTES:
                    logger.debug(f"band cache skipped for {meta['scene_id']}: {nbytes} bytes > per-scene cap")
                    COUNTERS.bump("band_cache_skipped_scene_cap")
                elif not RASTER_CACHE.acquire(nbytes):
                    logger.info(f"band cache skipped for {meta['scene_id']}: process raster budget full")
                    COUNTERS.bump("band_cache_skipped_budget")
                else:
                    band_sink[meta["scene_id"]] = {
                        "bands": with_ref, "masks": masks, "coverage": coverage,
                        "ref_transform": ref_transform, "ref_crs": ref_crs,
                        "geom_measured": geom_measured, "_nbytes": nbytes,
                    }
                    COUNTERS.bump("band_cache_stored")
            except Exception as e:
                logger.debug(f"band cache skipped: {type(e).__name__}: {e}")

        # --- AREA IDENTITY CHECK ----------------------------------------
        # EPC * 100 m2 must equal the measured polygon area. A large error
        # means the field runs off the scene window or coverage fell back to
        # binary - both are worth recording, neither is a silent failure.
        area_err = coverage_area_error(masks["epc_total"], measured_area_m2)
        if area_err > 0.10:
            logger.warning(
                f"land={land['id']} scene={meta['scene_id']}: coverage area "
                f"error {area_err:.1%} (EPC {masks['epc_total']:.2f} vs "
                f"{measured_area_m2:.0f} m2) - partial scene coverage?")

        # --- indices over crop-surface pixels, coverage-weighted ---------
        masked = apply_crop_mask(with_ref, masks)
        idx = compute_indices(masked)
        crop_w = np.where(masks["crop"], masks["coverage"], 0.0)
        ndvi_stats = weighted_index_statistics(idx.get("NDVI"), crop_w) if idx.get("NDVI") is not None else None

        qa = assess(masks, buffer_applied,
                    area_acres=land.get("area_acres"),
                    geometry_confidence=geom_conf,
                    stats=ndvi_stats)

        if not qa.accepted:
            logger.info(
                f"REJECT optical | land={land['id']} scene={meta['scene_id']} "
                f"| {qa.reject_reason} | EPC={qa.epc_valid:.2f}/{qa.epc_total:.2f} "
                f"| cloud={qa.cloud_fraction:.0%} shadow={qa.shadow_fraction:.0%} "
                f"snow={qa.snow_fraction:.0%} water={qa.water_fraction:.0%} "
                f"valid_px={qa.valid_pixels}/{qa.field_pixels} "
                f"valid_frac={qa.valid_fraction:.0%} q={qa.quality_score}"
            )
            if reject_sink is not None:
                reject_sink.append({
                    "scene_id": meta["scene_id"],
                    "acquisition_date": meta["acquisition_date"],
                    "reason": qa.reject_reason,
                    "cloud_fraction": qa.cloud_fraction,
                    "shadow_fraction": qa.shadow_fraction,
                    "snow_fraction": qa.snow_fraction,
                    "water_fraction": qa.water_fraction,
                    "valid_pixels": qa.valid_pixels,
                    "field_pixels": qa.field_pixels,
                    "valid_fraction": qa.valid_fraction,
                    "quality_score": qa.quality_score,
                    "epc_valid": qa.epc_valid,
                    "purity": qa.purity,
                })
            return None

        row = {
            "land_id": land["id"],
            "tenant_id": land["tenant_id"],

            "scene_id": meta["scene_id"],
            "acquisition_time": meta["acquisition_time"],
            "acquisition_date": meta["acquisition_date"],
            "date": meta["acquisition_date"],
            "cloud_cover": _r(qa.cloud_fraction * 100.0, 2),
            "scene_cloud_cover": meta["scene_cloud_cover"],
            "tile_id": meta["mgrs_tile"],
            "relative_orbit": meta["relative_orbit"],
            "platform": meta["platform"],
            "processing_baseline": meta["processing_baseline"],

            "observation_source": "sentinel-2",
            "observation_type": "observed",
            "is_interpolated": False,
            "source_scene_count": 1,

            "quality_score": qa.quality_score,
            "confidence_score": qa.confidence_score,
            "confidence_level": qa.confidence_level,
            "valid_pixels": qa.valid_pixels,
            "total_pixels": qa.field_pixels,
            "coverage_percentage": _r(qa.valid_fraction * 100.0, 2),
            "shadow_fraction": qa.shadow_fraction,
            "water_fraction": qa.water_fraction,
            "snow_fraction": qa.snow_fraction,
            "saturated_fraction": qa.saturated_fraction,
            "valid_fraction": qa.valid_fraction,
            "buffer_applied": qa.buffer_applied,
            "geometry_confidence": geom_conf,

            "satellite_source": "sentinel-2",
            "collection_id": "sentinel-2-l2a",
            "processing_level": "L2A",
            "spatial_resolution": 10,
        }

        index_quality = {}
        for name, col in INDEX_COLUMNS:
            arr = idx.get(name)
            if arr is None:
                continue
            st = ndvi_stats if name == "NDVI" else weighted_index_statistics(arr, crop_w)
            if not st:
                continue
            ok, why = validate_index(name, st["mean"])
            index_quality[name] = {"valid": ok, "reason": why,
                                   "epc": st["epc"], "cells": st["n_cells"]}
            if not ok:
                logger.warning(f"{name} rejected ({why}, mean={st['mean']}) on "
                               f"{meta['scene_id']} land {land['id']}")
                continue

            row[f"{col}_value" if col != "mndwi_water" else "mndwi_water"] = _r(st["mean"])

            if name == "NDVI":
                row["valid_pixels"] = st["n_cells"]
                row["coverage_percentage"] = _r(qa.valid_fraction * 100.0, 2)
                row["ndvi_spatial_min"]    = _r(st["min"])
                row["ndvi_spatial_max"]    = _r(st["max"])
                row["ndvi_spatial_std"]    = _r(st["std"])
                row["ndvi_spatial_median"] = _r(st["median"])
                row["ndvi_p10"]            = _r(st["p10"])
                row["ndvi_p90"]            = _r(st["p90"])
                row["uniformity_cv"]       = _r(st["cv"], 4) if st["cv"] is not None else None
                hist = weighted_histogram(arr, crop_w, NDVI_HISTOGRAM_BINS)
                if hist:
                    row["ndvi_histogram"] = hist

        if "ndvi_value" not in row:
            return None

        row["processing_duration_ms"] = int((time.time() - _t0) * 1000)

        # Calibration provenance is part of the measurement contract.
        from production_intelligence import calibration_provenance
        row.setdefault("metadata", {})
        row["metadata"]["calibration"] = {
            bk: calibration_provenance(item, bk)
            for bk in ("B02", "B03", "B04", "B05", "B8A", "B08", "B11")
            if bk in item.assets
        }

        # ---- EVIDENCE BLOCK -------------------------------------------
        # Written to metadata ALWAYS (jsonb, no migration needed) and to
        # real columns only where they exist (db.py filters unknown keys).
        from production_intelligence import spatial_effective_sample_size
        spatial_support = spatial_effective_sample_size(idx.get("NDVI"), crop_w)

        evidence = {
            "spatial_stat_method": SPATIAL_STAT_METHOD,
            "effective_pixel_count": ndvi_stats["epc"],
            "effective_pixel_count_total": round(masks["epc_total"], 4),
            "raw_valid_cell_count": ndvi_stats["n_cells"],
            "coverage_weighted_purity": ndvi_stats["purity"],
            "interior_share": ndvi_stats["interior_share"],
            "boundary_contamination_fraction": ndvi_stats["boundary_share"],
            "valid_weighted_fraction": qa.valid_fraction,
            "cloud_weighted_fraction": qa.cloud_fraction,
            "n_eff_kish": ndvi_stats["n_eff"],
            "n_eff_spatial": spatial_support.get("n_eff_spatial"),
            "spatial_se": spatial_support.get("spatial_se"),
            "spatial_support_method": spatial_support.get("method"),
            "ndvi_spatial_se": spatial_support.get("spatial_se") or ndvi_stats["se"],
            "ndvi_lower_95_spatial": _r(ndvi_stats["mean"] - 1.96 * (ndvi_stats["se"] or 0.0)),
            "ndvi_upper_95_spatial": _r(ndvi_stats["mean"] + 1.96 * (ndvi_stats["se"] or 0.0)),
            "uncertainty_scope": ("spatial sampling only; excludes sensor, "
                                  "atmospheric-correction, geolocation and "
                                  "boundary-delineation error"),
            "measurement_status": qa.measurement_status,
            "evidence_confidence": qa.evidence_confidence,
            # Accuracy, stated for EVERY reading (agronomic decision 2026-09-23):
            # the tier from clean interior pixels, and the smallest NDVI change
            # between two passes this reading can prove at 95 % (2*sqrt(2)*SE).
            "clean_interior_pixels": ndvi_stats.get("interior_epc"),
            "accuracy_tier": clean_pixel_tier(ndvi_stats.get("interior_epc"))[2],
            "min_provable_ndvi_change": _r(2.0 * np.sqrt(2.0) * float(ndvi_stats["se"])) if ndvi_stats.get("se") is not None else None,
            "measured_area_m2": round(measured_area_m2, 1) if measured_area_m2 else None,
            "raw_area_m2": round(raw_area_m2, 1) if raw_area_m2 else None,
            "erosion_applied_m": FIELD_BUFFER_M if buffer_applied else 0.0,
            "coverage_area_error": round(area_err, 4),
            "observed_or_predicted": "observed",
        }
        row["effective_pixel_count"] = ndvi_stats["epc"]
        row["coverage_weighted_purity"] = ndvi_stats["purity"]
        row["boundary_contamination_fraction"] = ndvi_stats["boundary_share"]
        row["ndvi_spatial_se"] = ndvi_stats["se"]
        row["evidence_confidence"] = qa.evidence_confidence
        row["measurement_status"] = qa.measurement_status
        row["spatial_stat_method"] = SPATIAL_STAT_METHOD

        # ---- FIELD IMAGE ----------------------------------------------
        # Rendered from the SAME array the statistics came from, so the
        # picture and the number can never describe different things -
        # the mismatch the first forensic audit found when an August
        # metric sat beside a June PNG.
        image_meta = None
        if ENABLE_NDVI_IMAGES and geom_wgs84 is not None:
            try:
                rendered = render_ndvi_png(
                    ndvi=idx.get("NDVI"),
                    visible=crop_w,
                    src_transform=ref_transform,
                    src_crs=ref_crs,
                    geom_wgs84=geom_wgs84,
                )
                # IMAGES ARE A DOWNSTREAM PRODUCT (release review FIX-3): render
                # here (CPU, data already in memory) but do NOT upload. The
                # measurement completes without touching Storage; main.persist_block
                # uploads a whole block's images concurrently, and a failed upload
                # only clears the image fields - the NDVI row is still stored and
                # the scene is left out of the ledger so it retries next night.
                if rendered:
                    png, image_meta = rendered
                    path = storage_path(land["tenant_id"], land["id"],
                                        meta["acquisition_date"], meta["scene_id"])
                    row["image_url"] = path                # PATH, not a URL (cleared if upload fails)
                    image_meta["storage_path"] = path
                    image_meta["bucket"] = NDVI_IMAGE_BUCKET
                    row.setdefault("_uploads", []).append({"path": path, "data": png, "kind": "ndvi"})
                # three-colour zone map (field median +/- noise floor) - the farmer's default map view
                zr = render_zone_png(idx.get("NDVI"), crop_w, ref_transform, ref_crs, geom_wgs84,
                                     ndvi_stats.get("median") if ndvi_stats else None)
                if zr and image_meta is not None:
                    zpath = zone_path(land["tenant_id"], land["id"], meta["acquisition_date"], meta["scene_id"])
                    image_meta["zones"] = {**zr[1], "storage_path": zpath}
                    row.setdefault("_uploads", []).append({"path": zpath, "data": zr[0], "kind": "zones"})
            except Exception as e:
                logger.warning(f"NDVI image step failed for land {land['id']} "
                               f"scene {meta['scene_id']}: {type(e).__name__}: {e}")
                image_meta = {"error": f"{type(e).__name__}: {str(e)[:200]}"}

        # ---- WHERE TO CHECK (quarter statistics; growth and moisture) ----------
        try:
            prev_zones = None
            for h in (history or []):
                if h.get("acquisition_date") and h["acquisition_date"] < meta["acquisition_date"]:
                    md = h.get("metadata") if isinstance(h.get("metadata"), dict) else {}
                    if md.get("zones"):
                        prev_zones = md["zones"]; break
            zones = compute_zones(idx, crop_w, masks["coverage"], masks["crop"],
                                  ndvi_stats.get("median") if ndvi_stats else None,
                                  evidence.get("ndvi_spatial_se"), qa.evidence_confidence, prev_zones)
        except Exception as e:
            logger.warning(f"zone stats failed for land {land['id']} scene {meta['scene_id']}: {type(e).__name__}: {e}")
            zones = {"level": "none", "reason": f"error:{type(e).__name__}"}

        # ---- ONE-TIME LAND THUMBNAIL (only while the land has none, clean pass) -
        if ENABLE_NDVI_IMAGES and geom_wgs84 is not None and land.get("_thumbnail_pending") and (qa.cloud_fraction or 0) <= 0.10:
            try:
                tc = render_truecolor_png(with_ref.get("B02"), with_ref.get("B03"), with_ref.get("B04"),
                                          masks["coverage"], ref_transform, ref_crs, geom_wgs84)
                if tc:
                    # deferred like every other image; persist_block sets
                    # land["_thumbnail_path"] only after the upload succeeds
                    tpath = thumbnail_path(land["tenant_id"], land["id"], meta["acquisition_date"])
                    land["_thumbnail_upload"] = {"path": tpath, "data": tc[0], "kind": "thumbnail"}
                    land["_thumbnail_pending"] = False
            except Exception as e:
                logger.warning(f"thumbnail step failed for land {land['id']}: {type(e).__name__}: {e}")

        row["metadata"] = {
            "evidence": evidence,
            "zones": zones,
            "image": image_meta,
            "quality_breakdown": qa.to_dict(),
            "index_quality": index_quality,
            "scene_cloud_cover": meta["scene_cloud_cover"],
            "bands_available": sorted(k for k in with_ref if with_ref[k] is not None),
            "scl_accounting": {
                "cloud": qa.cloud_fraction, "shadow": qa.shadow_fraction,
                "water": qa.water_fraction, "snow": qa.snow_fraction,
                "saturated": qa.saturated_fraction,
                "unaccounted": qa.unaccounted_fraction,
            },
            "footprint": {
                "candidate_cells": qa.field_pixels,
                "cloud_dilation_px": CLOUD_DILATION_PX,
            },
            "pipeline_version": PIPELINE_VERSION,
        }
        return row

    except Exception as e:
        logger.warning(f"Acquisition {meta.get('scene_id')} failed for land {land['id']}: {e}")
        if error_sink is not None:
            error_sink.append({"scene_id": meta.get("scene_id"),
                               "acquisition_date": meta.get("acquisition_date"),
                               "error": f"{type(e).__name__}: {str(e)[:300]}"})
        return None


# ---------------------------------------------------------------------------
# TEMPORAL PLAUSIBILITY  (flag only)
# ---------------------------------------------------------------------------
def flag_temporal_outliers(rows: List[dict], history: List[dict]) -> None:
    """
    history: [{acquisition_date: 'YYYY-MM-DD', ndvi_value: float}, ...] from
    the DB (previous optical observations). Rows are compared against history
    AND against each other. Sets metadata.temporal_outlier / temporal_ref.
    """
    from datetime import date as _date
    pts = [(r["acquisition_date"], r["ndvi_value"]) for r in history
           if r.get("ndvi_value") is not None and r.get("acquisition_date")]
    pts += [(r["acquisition_date"], r["ndvi_value"]) for r in rows
            if r.get("ndvi_value") is not None]
    for r in rows:
        if r.get("ndvi_value") is None:
            continue
        d0 = _date.fromisoformat(r["acquisition_date"])
        worst = None
        for d, v in pts:
            if d == r["acquisition_date"]:
                continue
            dd = abs((_date.fromisoformat(d) - d0).days)
            if 0 < dd <= TEMPORAL_WINDOW_DAYS:
                delta = abs(float(v) - float(r["ndvi_value"]))
                if delta > TEMPORAL_MAX_DELTA and (worst is None or delta > worst[1]):
                    worst = (d, delta)
        r.setdefault("metadata", {})["temporal_outlier"] = worst is not None
        if worst:
            r["metadata"]["temporal_ref"] = {"date": worst[0], "abs_delta": round(worst[1], 4)}
            logger.warning(f"Land {r['land_id']} {r['acquisition_date']}: NDVI jump "
                           f"{worst[1]:.2f} vs {worst[0]} flagged temporal_outlier")


# ---------------------------------------------------------------------------
# PER-LAND DRIVER
# ---------------------------------------------------------------------------
def process_land(land: dict, lookback_days: int = None,
                 scenes: Optional[List] = None,
                 history: Optional[List[dict]] = None,
                 blocks: Optional[dict] = None,
                 ledger: Optional[Dict[str, list]] = None,
                 s1_search=None, s1_block_for=None) -> Tuple[List[dict], dict]:
    """
    Returns (rows, report). rows: one per accepted acquisition.
    report: {"optical_rejects": [...], "scene_errors": [...], "items": n,
             "deduped": n, "geometry_confidence": str}
    scenes: pre-fetched STAC items (tile group). None -> per-land search.
    """
    land["_thumbnail_pending"] = not land.get("ndvi_thumbnail_url")
    report = {"optical_rejects": [], "scene_errors": [], "items": 0,
              "deduped": 0, "geometry_confidence": None}

    try:
        geom, geom_conf = resolve_geometry(land)
    except Exception as e:
        logger.error(f"No usable geometry for land {land['id']}: {e}")
        report["scene_errors"].append({"error": f"geometry: {e}"})
        return [], report
    report["geometry_confidence"] = geom_conf

    geom_meas, buffer_applied, raw_area_m2, measured_area_m2 = measurement_field(geom)

    items = scenes if scenes is not None else search_s2(geom, days=lookback_days)
    report["items"] = len(items)
    items = dedupe_acquisitions(items, geom)
    report["deduped"] = report["items"] - len(items)

    # --- INCREMENTAL: skip scenes this pipeline already measured ------------
    # ledger: {scene_id: [(geometry_fingerprint, outcome), ...]} for THIS land.
    # A scene is skipped only if it was evaluated with the SAME geometry (a
    # boundary edit re-evaluates it) under the same pipeline version (checked
    # by the caller's query). Transient read failures are never in the ledger,
    # so they are retried.
    fingerprint = geometry_fingerprint(geom)
    report["geometry_fingerprint"] = fingerprint
    report["prior_accepted_in_window"] = False
    report["scenes_skipped_known"] = 0
    if ledger:
        pending = []
        for it in items:
            known = [o for fp, o in ledger.get(getattr(it, "id", None), []) if fp == fingerprint]
            if known:
                report["scenes_skipped_known"] += 1
                if "accepted" in known:
                    report["prior_accepted_in_window"] = True
            else:
                pending.append(it)
        items = pending
    report["pending_scene_ids"] = [getattr(it, "id", None) for it in items]

    rows = []
    report["scene_bands"] = {}
    for item in items:
        r = process_acquisition(item, geom_meas, buffer_applied, land, geom_conf,
                                block=(blocks or {}).get(getattr(item, "id", None)),
                                raw_area_m2=raw_area_m2,
                                reject_sink=report["optical_rejects"],
                                error_sink=report["scene_errors"],
                                measured_area_m2=measured_area_m2,
                                geom_wgs84=geom_meas,
                                band_sink=report["scene_bands"],
                                history=history)
        if r:
            r["field_area_m2"] = round(raw_area_m2, 1)
            rows.append(r)

    if rows:
        flag_temporal_outliers(rows, history or [])
        logger.info(
            f"Land {land['id']}: {len(rows)}/{len(items)} acquisitions accepted "
            f"(dates {rows[-1]['acquisition_date']} .. {rows[0]['acquisition_date']})"
        )

    rejects = report["optical_rejects"]
    if rejects and not rows:
        reasons = {}
        for r in rejects:
            key = (r.get("reason") or "unknown").split()[0]
            reasons[key] = reasons.get(key, 0) + 1
        cf = [r["cloud_fraction"] for r in rejects if r.get("cloud_fraction") is not None]
        logger.info(f"Land {land['id']}: optical 0/{len(items)} accepted | reasons={reasons}"
                    + (f" | mean_field_cloud={sum(cf)/len(cf):.0%}" if cf else ""))

    # Radar search window: the normal S1 window, widened to the run's lookback
    # for a backfill (2026-12-07: --backfill widened only the optical search,
    # so old radar passes could never be re-measured).
    s1_days = max(int(lookback_days), S1_LOOKBACK_DAYS) if lookback_days else None

    if S1_MODE == "always" and ENABLE_S1_FALLBACK:
        # Radar is a signal of its own, not only a stand-in for optical: every
        # pass in the window is measured for EVERY land (the ledger skips each
        # one once measured), so a field under monsoon cloud still gets fresh
        # evidence. Radar rejections are attached to the radar rows as before.
        s1_rows = _process_s1(land, geom_meas, buffer_applied, geom_conf, raw_area_m2,
                              report, measured_area_m2, ledger=ledger, s1_search=s1_search,
                              s1_block_for=s1_block_for, s1_days=s1_days) or []
        for row in s1_rows:
            row.setdefault("metadata", {})["optical_rejects"] = rejects[:6]
        return list(rows) + list(s1_rows), report

    if rows:
        return rows, report

    # Nothing new was accepted, but an optical scene in this window WAS
    # accepted on an earlier night. The pre-ledger pipeline would have re-read
    # and re-accepted it, so it would NOT have fallen back to Sentinel-1.
    # Preserve that exactly: no radar fallback here.
    if report.get("prior_accepted_in_window"):
        logger.info(f"Land {land['id']}: no new optical acceptance; "
                    f"{report['scenes_skipped_known']} scene(s) already measured - unchanged")
        return [], report

    if not ENABLE_S1_FALLBACK:
        return [], report

    logger.info(f"Land {land['id']}: no usable optical data, trying Sentinel-1")
    s1 = _process_s1(land, geom_meas, buffer_applied, geom_conf, raw_area_m2,
                     report, measured_area_m2, ledger=ledger, s1_search=s1_search,
                     s1_block_for=s1_block_for, s1_days=s1_days)
    for row in s1:
        row.setdefault("metadata", {})["optical_rejects"] = rejects[:6]
    return s1, report


# ---------------------------------------------------------------------------
# SENTINEL-1 FALLBACK
# ---------------------------------------------------------------------------
def _s1_viewing_geometry(item) -> dict:
    """Pass direction and viewing (incidence) angle of a radar pass, from the
    STAC item only (v3.3). Backscatter depends on both, so a soil-wetness
    signal can only compare passes with the same geometry.

    Checked 2026-12-07 on a live Planetary Computer sentinel-1-rtc item: it
    carries sat:orbit_state but NO incidence-angle property. The angle is
    taken from the STAC view extension (view:incidence_angle) when an item has
    it, and is otherwise stored as null - never estimated."""
    p = getattr(item, "properties", None) or {}
    state = p.get("sat:orbit_state")
    angle, source = None, None
    raw = p.get("view:incidence_angle")
    if raw is not None:
        try:
            v = float(raw)
            if np.isfinite(v):
                angle, source = round(v, 3), "view:incidence_angle"
        except (TypeError, ValueError):
            pass
    return {
        "orbit_state": str(state).lower() if state else None,
        "incidence_angle_deg": angle,
        "incidence_angle_source": source,
    }


def _process_s1(land: dict, geom_measured, buffer_applied: bool,
                geom_conf: str, raw_area_m2: float, report: dict,
                measured_area_m2: float = None, ledger: Optional[Dict[str, list]] = None,
                s1_search=None, s1_block_for=None, s1_days: int = None) -> List[dict]:
    # s1_search: one radar search shared by the whole read-block (main.py),
    # newest first. Keep only scenes whose footprint covers THIS field, so a
    # block-level search never hands a field a scene that does not contain it.
    # s1_days: radar search window for this field's own search (None = default).
    block_pairs = s1_search() if s1_search is not None else None
    if block_pairs is not None:
        from shapely.geometry import shape as _shape
        pairs = []
        for coll, it in block_pairs:
            try:
                if _shape(it.geometry).intersects(geom_measured):
                    pairs.append((coll, it))
            except Exception:
                pairs.append((coll, it))           # no usable footprint: keep, never drop data
    else:
        # no shared search, or it failed: this field's own search, as before
        pairs = search_s1(geom_measured, days=s1_days)
    if not pairs:
        return []

    # EVERY pass in the window (2026-12-07). Until now only pairs[0] - the
    # newest pass - was measured, so each land had 2-8 radar readings since
    # August and an old pass could never be re-measured. A soil-wetness
    # time series needs every pass; one row per physical pass, newest first.
    rows = []
    fp = report.get("geometry_fingerprint")
    for collection, item in _dedupe_s1_passes(pairs, geom_measured):
        meta = acquisition_meta(item)

        # Incremental: this radar scene was already measured for this boundary
        # on an earlier night -> nothing new; do not re-read VV/VH.
        known = [o for f, o in (ledger or {}).get(meta["scene_id"], []) if f == fp] if fp else []
        if known:
            report["scenes_skipped_known"] = int(report.get("scenes_skipped_known") or 0) + 1
            if "accepted" in known:
                report["prior_accepted_in_window"] = True
            continue
        rows.extend(_measure_s1_pass(land, geom_measured, buffer_applied, geom_conf, raw_area_m2,
                                     report, measured_area_m2, collection, item, meta,
                                     s1_block_for=s1_block_for))
    return rows


def _dedupe_s1_passes(pairs, field_geom):
    """One radar pass can reach a field in two overlapping slices of the same
    datatake (different scene ids, same date and orbit). Keep ONE per
    (acquisition date, relative orbit, platform), preferring the slice whose
    footprint contains the whole field, then the larger intersection - the
    same rule as the optical tile-overlap dedupe (F-5). Order is kept."""
    groups, order = {}, []
    for coll, it in pairs:
        m = acquisition_meta(it)
        key = (m["acquisition_date"], m["relative_orbit"], m["platform"])
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append((coll, it))

    def score(pair):
        try:
            g = shape(pair[1].geometry)
            if g.contains(field_geom):
                return 2.0 + g.intersection(field_geom).area
            return g.intersection(field_geom).area
        except Exception:
            return 0.0

    return [groups[k][0] if len(groups[k]) == 1 else max(groups[k], key=score) for k in order]


def _measure_s1_pass(land: dict, geom_measured, buffer_applied: bool, geom_conf: str,
                     raw_area_m2: float, report: dict, measured_area_m2: float,
                     collection: str, item, meta: dict, s1_block_for=None) -> List[dict]:
    """Measure ONE radar pass over one field -> [row] or []. A failure here
    is recorded in report['scene_errors'] and never loses the other passes."""
    report.setdefault("s1_rejects", [])
    _t0 = time.time()

    try:
        assets = {k.lower(): k for k in item.assets}
        # SAME coverage machinery as the optical path - one implementation.
        # Served from a block-wide VV/VH read when main.py provides one
        # (subset_band reproduces read_band exactly), else per-parcel.
        s1_block = s1_block_for(item) if s1_block_for is not None else None

        # radar=True: VV/VH are linear gamma0, never optical reflectance
        # (v3.3 radar-gamma0 fix; same read, only the value conversion differs).
        def _s1_band(bk, reference=None):
            if s1_block is not None:
                try:
                    got = subset_band(s1_block, bk, geom_measured, reference=reference,
                                      radar=True)
                    if got is not None:
                        return got
                except Exception as exc:
                    COUNTERS.bump("block_subset_errors")
                    logger.warning(f"S1 block subset failed band={bk}: {type(exc).__name__}: {exc}")
                COUNTERS.bump("block_fallback_reads")
            return read_band(item, bk, geom_measured, reference=reference, radar=True)

        vv, ref_transform, ref_crs, coverage = _s1_band(assets["vv"])
        ref = (vv.shape, ref_transform, ref_crs, coverage)
        vh, _, _, _ = _s1_band(assets["vh"], reference=ref)

        n_fp = int(np.count_nonzero(coverage > 0))
        epc_total = float(coverage.sum())
        area_err = coverage_area_error(epc_total, measured_area_m2)

        res = rvi_from_gamma0(vv, vh, weights=coverage)
        epc_valid = float(res.get("epc") or 0.0)
        # Same purity definition as the optical path: EPC over the cells
        # that contributed, so radar is held to one standard, not two.
        s1_cells = int(res.get("valid_pixels") or 0)
        s1_purity = (epc_valid / s1_cells) if s1_cells else None
        s1_status, s1_ev = evidence_tier(epc_valid, s1_purity)
        if epc_valid < MIN_EPC:
            logger.info(f"REJECT radar | land={land['id']} | EPC {epc_valid:.2f} < {MIN_EPC}")
            report["s1_rejects"].append({"scene_id": meta["scene_id"], "acquisition_date": meta["acquisition_date"],
                                         "reason": f"EPC {epc_valid:.2f} < {MIN_EPC}"})
            return []
        _px = res.get("valid_pixels") or 0
        _s1_quality = 0.50 * min(epc_valid / EPC_SATURATION, 1.0)
        _area = land.get("area_acres")
        _s1_confidence = _s1_quality * 0.70
        if _area is not None and _area < MICRO_LAND_ACRES:
            _s1_confidence *= MICRO_LAND_FACTOR
        _s1_confidence *= GEOMETRY_CONFIDENCE_FACTOR.get(geom_conf, 0.5)
        if s1_ev in ("low", "insufficient"):
            _s1_confidence *= 0.75
        _s1_quality = round(_s1_quality, 3)
        # strictly below quality by a float4-safe margin (F-2 guard)
        _s1_confidence = round(min(_s1_confidence, _s1_quality - 1e-3), 3)
        _s1_confidence = max(_s1_confidence, 0.0)

        if not res["accepted"]:
            logger.info(f"REJECT radar | land={land['id']} | {res['reject_reason']}")
            report["s1_rejects"].append({"scene_id": meta["scene_id"], "acquisition_date": meta["acquisition_date"],
                                         "reason": str(res.get("reject_reason"))[:200]})
            return []

        return [{
            "land_id": land["id"],
            "tenant_id": land["tenant_id"],
            "scene_id": meta["scene_id"],
            "acquisition_time": meta["acquisition_time"],
            "acquisition_date": meta["acquisition_date"],
            "date": meta["acquisition_date"],
            "ndvi_value": None,
            "rvi_value": res["rvi_mean"],
            "rvi_std": res["rvi_std"],
            "cross_ratio_db": res["cross_ratio_db"],
            "observation_source": "sentinel-1",
            "observation_type": "observed",
            "is_interpolated": False,
            "source_scene_count": 1,
            "satellite_source": "sentinel-1",
            "collection_id": collection,
            "processing_level": "RTC" if "rtc" in collection else "GRD",
            "spatial_resolution": 10,
            "relative_orbit": meta["relative_orbit"],
            "platform": meta["platform"],
            "valid_pixels": res["valid_pixels"],
            "total_pixels": n_fp,
            "effective_pixel_count": round(epc_valid, 4),
            "coverage_weighted_purity": round(s1_purity, 4) if s1_purity else None,
            "evidence_confidence": s1_ev,
            "measurement_status": s1_status,
            "spatial_stat_method": SPATIAL_STAT_METHOD,
            "field_area_m2": round(raw_area_m2, 1),
            "quality_score": _s1_quality,
            "confidence_score": _s1_confidence,
            "confidence_level": ("high" if _s1_confidence >= 0.40
                                 else "medium" if _s1_confidence >= 0.25 else "low"),
            "geometry_confidence": geom_conf,
            "buffer_applied": buffer_applied,
            "processing_duration_ms": int((time.time() - _t0) * 1000),
            "metadata": {
                "note": "optical unavailable (cloud); radar vegetation proxy",
                "index": "RVI = 4*VH/(VV+VH), linear gamma0, range [0,2]",
                "vv_db_mean": res.get("vv_db_mean"),
                "vh_db_mean": res.get("vh_db_mean"),
                "viewing_geometry": _s1_viewing_geometry(item),
                "evidence": {
                    "spatial_stat_method": SPATIAL_STAT_METHOD,
                    "effective_pixel_count": round(epc_valid, 4),
                    "effective_pixel_count_total": round(epc_total, 4),
                    "raw_valid_cell_count": n_fp,
                    "coverage_weighted_purity": round(s1_purity, 4) if s1_purity else None,
                    "measurement_status": s1_status,
                    "evidence_confidence": s1_ev,
                    "coverage_area_error": round(area_err, 4),
                    "measured_area_m2": round(measured_area_m2, 1) if measured_area_m2 else None,
                    "observed_or_predicted": "observed",
                },
                "pipeline_version": PIPELINE_VERSION,
            },
        }]
    except Exception as e:
        logger.warning(f"S1 processing failed for land {land['id']}: {e}")
        report["scene_errors"].append({"scene_id": meta.get("scene_id"),
                                       "error": f"S1 {type(e).__name__}: {str(e)[:300]}"})
        return []
