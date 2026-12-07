"""
raster_utils.py - band I/O, reflectance scaling, geometry, masking.

The measurement path uses exact fractional pixel coverage on the 10 m
reference grid. Spectral values are converted to surface reflectance using
STAC raster:bands semantics: physical_value = raw * scale + offset. When
raster metadata are absent, Sentinel-2 processing-baseline >= 04.00 falls
back to the ESA BOA_ADD_OFFSET representation: (DN - 1000) / 10000.

Sentinel-1 RTC bands are NOT reflectance. They are already calibrated linear
gamma0 (raster:bands declares no scale), so they take the radar conversion
(to_gamma0) - same read, same coverage, nodata and reprojection, different
value conversion only (radar-gamma0 fix, 2026-12-07).
"""

import numpy as np
import shapely
import rasterio
from rasterio.mask import mask as rio_mask
from rasterio.warp import reproject, Resampling
from scipy.ndimage import binary_dilation
from shapely.ops import transform as shp_transform
from shapely.geometry import mapping, Point
from pyproj import Transformer, CRS

from config import (
    SCL_CROP_SURFACE, SCL_CLOUD, SCL_SHADOW, SCL_WATER,
    SCL_SATURATED, SCL_SNOW, SCL_DARK, SCL_CLOUD_SHADOW,
    FIELD_BUFFER_M, MIN_BUFFERED_AREA_M2,
    CLOUD_DILATION_PX, REFLECTANCE_MAX,
    MAX_COVERAGE_CELLS, MIN_CELL_COVERAGE, ADAPTIVE_EROSION_MIN_AREA_M2,
)
from logger import logger


# ---------------------------------------------------------------------------
# GEOMETRY
# ---------------------------------------------------------------------------
import functools as _functools
import threading as _threading

_TL = _threading.local()


def _wgs84_to(crs_key: str):
    """One pyproj Transformer per target CRS per THREAD (Transformer objects
    are not shared across threads). Building one costs milliseconds; it was
    rebuilt for every band of every parcel."""
    cache = getattr(_TL, "transformers", None)
    if cache is None:
        cache = _TL.transformers = {}
    t = cache.get(crs_key)
    if t is None:
        t = cache[crs_key] = Transformer.from_crs("EPSG:4326", crs_key, always_xy=True)
    return t


@_functools.lru_cache(maxsize=8192)
def _reproject_cached(geom, crs_key: str):
    return shp_transform(_wgs84_to(crs_key).transform, geom)


def reproject_geometry(geom, dst_crs):
    """WGS84 geometry -> dst_crs. The same field geometry was projected 8+ times
    per parcel (once per band and again for context); results are cached by
    geometry VALUE (shapely 2 hashes and compares by value) and CRS, so the
    output is identical to recomputing it."""
    key = str(dst_crs)
    try:
        return _reproject_cached(geom, key)
    except TypeError:                                   # unhashable input: compute directly
        return shp_transform(_wgs84_to(key).transform, geom)


def source_crs(src, item=None, band_key: str = ""):
    """CRS of an opened raster, falling back to the STAC projection extension.

    Observed in production (run 2026-10-01, land 8897e53d): rasterio returned an
    EMPTY CRS for one Sentinel-1 RTC asset, so Transformer.from_crs("EPSG:4326", "")
    raised `CRSError: Invalid projection: ""` and the parcel got no radar reading.
    The STAC item still carried the grid definition, so use it in this order:
    asset proj:epsg / proj:code / proj:wkt2 / proj:projjson, then the same keys on
    the item. A raster whose CRS is present is returned unchanged, so every
    existing read is byte-identical."""
    crs = getattr(src, "crs", None)
    if crs:
        return crs
    sources = []
    if item is not None and band_key:
        assets = getattr(item, "assets", {}) or {}
        asset = assets.get(band_key) if hasattr(assets, "get") else None
        if asset is not None:
            sources.append(getattr(asset, "extra_fields", None) or {})
        sources.append(getattr(item, "properties", None) or {})
    for props in sources:
        epsg = props.get("proj:epsg")
        if epsg:
            return CRS.from_epsg(int(epsg))
        code = props.get("proj:code")
        if code:
            return CRS.from_user_input(str(code))
        wkt = props.get("proj:wkt2")
        if wkt:
            return CRS.from_wkt(str(wkt))
        projjson = props.get("proj:projjson")
        if projjson:
            return CRS.from_user_input(projjson)
    raise ValueError(
        f"raster for band {band_key or '?'} of {getattr(item, 'id', '?')} has no CRS "
        f"and the STAC item carries no proj:epsg/proj:code/proj:wkt2"
    )


def utm_crs_for(geom):
    """Local UTM zone so buffering happens in metres, not degrees."""
    lon = geom.centroid.x
    lat = geom.centroid.y
    zone = int((lon + 180) // 6) + 1
    epsg = 32600 + zone if lat >= 0 else 32700 + zone
    return CRS.from_epsg(epsg)


def measurement_field(geom):
    """
    Return (geometry_wgs84, erosion_applied, raw_area_m2, measured_area_m2).

    Small fields are measured on the farmer polygon because exact fractional
    coverage already handles mixed boundary cells. Larger fields retain the
    existing -10 m erosion policy.
    """
    utm = utm_crs_for(geom)
    fwd = Transformer.from_crs("EPSG:4326", utm, always_xy=True).transform
    inv = Transformer.from_crs(utm, "EPSG:4326", always_xy=True).transform
    g_utm = shp_transform(fwd, geom)
    raw_area = g_utm.area

    if raw_area < ADAPTIVE_EROSION_MIN_AREA_M2:
        return geom, False, raw_area, raw_area

    eroded = g_utm.buffer(FIELD_BUFFER_M)
    if eroded.is_empty or eroded.area < MIN_BUFFERED_AREA_M2:
        return geom, False, raw_area, raw_area

    return shp_transform(inv, eroded), True, raw_area, eroded.area


def buffered_field(geom):
    """Backwards-compatible alias returning the historical 3-tuple."""
    g, applied, raw, _ = measurement_field(geom)
    return g, applied, raw


# ---------------------------------------------------------------------------
# EXACT FRACTIONAL COVERAGE
# ---------------------------------------------------------------------------
def coverage_fractions(geom_proj, transform, shape):
    """Exact fraction of every raster cell covered by geom_proj."""
    h, w = shape
    a, b, _c, d, e, _f = transform.a, transform.b, transform.c, transform.d, transform.e, transform.f
    if b != 0 or d != 0:
        return None, "binary_rotated_grid"
    if h * w > MAX_COVERAGE_CELLS:
        return None, "binary_window_too_large"

    cols = np.arange(w)
    rows = np.arange(h)
    x0 = transform.c + cols * a
    x1 = x0 + a
    y0 = transform.f + rows * e
    y1 = y0 + e

    X0, Y0 = np.meshgrid(x0, y0)
    X1, Y1 = np.meshgrid(x1, y1)
    xmin = np.minimum(X0, X1).ravel()
    xmax = np.maximum(X0, X1).ravel()
    ymin = np.minimum(Y0, Y1).ravel()
    ymax = np.maximum(Y0, Y1).ravel()

    cov = np.zeros(h * w, dtype="float64")
    gminx, gminy, gmaxx, gmaxy = geom_proj.bounds
    cand = np.where((xmax > gminx) & (xmin < gmaxx) &
                    (ymax > gminy) & (ymin < gmaxy))[0]
    if cand.size:
        cells = shapely.box(xmin[cand], ymin[cand], xmax[cand], ymax[cand])
        inter = shapely.intersection(cells, geom_proj)
        cov[cand] = shapely.area(inter) / abs(a * e)

    cov = np.clip(cov, 0.0, 1.0).reshape(h, w).astype("float32")
    cov[cov < MIN_CELL_COVERAGE] = 0.0
    return cov, "exact_shapely"


def bbox_cells(geom, cell_m: float = 10.0) -> int:
    """Hard upper bound on native cells in the geometry bounding box."""
    utm = utm_crs_for(geom)
    fwd = Transformer.from_crs("EPSG:4326", utm, always_xy=True).transform
    minx, miny, maxx, maxy = shp_transform(fwd, geom).bounds
    nx = int(np.ceil((maxx - minx) / cell_m)) + 1
    ny = int(np.ceil((maxy - miny) / cell_m)) + 1
    return max(nx * ny, 1)


# ---------------------------------------------------------------------------
# REFLECTANCE SCALING
# ---------------------------------------------------------------------------
def _baseline_number(item) -> float | None:
    try:
        value = str(item.properties.get("s2:processing_baseline", "")).strip()
        return float(value) if value else None
    except (TypeError, ValueError):
        return None


def band_scale_offset(item, band_key: str):
    """
    Return (scale, physical_offset) for the asset.

    STAC raster:bands `offset` is in the scaled physical unit and therefore
    MUST be applied after multiplication: physical = raw * scale + offset.

    If raster:bands metadata are absent, Sentinel-2 baseline >= 04.00 uses
    ESA's +1000 DN BOA shift, equivalent to physical_offset = -1000 * 1e-4.
    The old implementation added the physical offset to DN before scaling,
    which was dimensionally wrong and biased reflectance/NDVI.
    """
    default_scale = 1.0 / 10000.0
    scale = default_scale
    offset = 0.0
    metadata_found = False

    try:
        raster_bands = item.assets[band_key].extra_fields.get("raster:bands")
        if raster_bands:
            rb = raster_bands[0] or {}
            if rb.get("scale") is not None:
                scale = float(rb["scale"])
            if rb.get("offset") is not None:
                offset = float(rb["offset"])
            metadata_found = ("scale" in rb) or ("offset" in rb)
    except (AttributeError, KeyError, TypeError, ValueError):
        metadata_found = False

    if not metadata_found and offset == 0.0:
        baseline = _baseline_number(item)
        if baseline is not None and baseline >= 4.0:
            offset = -1000.0 * scale

    if not np.isfinite(scale) or scale <= 0.0:
        raise ValueError(f"Invalid STAC scale for {band_key}: {scale!r}")
    if not np.isfinite(offset):
        raise ValueError(f"Invalid STAC offset for {band_key}: {offset!r}")
    return scale, offset


def to_reflectance(data: np.ndarray, item, band_key: str) -> np.ndarray:
    """Convert DN to surface reflectance with physically valid masking."""
    scale, offset = band_scale_offset(item, band_key)
    if np.ma.isMaskedArray(data):
        arr = np.ma.filled(data.astype("float32"), np.nan)
        arr[np.ma.getmaskarray(data)] = np.nan
    else:
        arr = np.asarray(data, dtype="float32")

    # STAC semantics: scale first, then add the physical offset.
    out = arr * scale + offset
    out[(out < 0.0) | (out > REFLECTANCE_MAX)] = np.nan
    return out.astype("float32", copy=False)


# ---------------------------------------------------------------------------
# RADAR VALUES  (radar-gamma0 fix, 2026-12-07)
# ---------------------------------------------------------------------------
def to_gamma0(data: np.ndarray) -> np.ndarray:
    """Sentinel-1 RTC VV/VH as linear-power gamma0, unchanged.

    Found 2026-12-07: radar bands went through to_reflectance(), which applied
    the Sentinel-2 default scale 1/10000 (the RTC asset has raster:bands with
    no scale) - a field of true VV 0.1 (-10 dB) was stored as -49.6 dB and the
    RVI came out ~8 % low. The RTC values are already calibrated gamma0, so no
    scale, no offset and no reflectance ceiling (gamma0 > 1.2 is real on
    double-bounce targets). Only non-finite and <= 0 values are masked; nodata
    is masked by the caller exactly as for optical bands."""
    if np.ma.isMaskedArray(data):
        arr = np.ma.filled(data.astype("float32"), np.nan)
        arr[np.ma.getmaskarray(data)] = np.nan
    else:
        arr = np.array(data, dtype="float32")
    arr[~np.isfinite(arr) | (arr <= 0.0)] = np.nan
    return arr


def band_values(data: np.ndarray, item, band_key: str, radar: bool = False) -> np.ndarray:
    """The ONE place that turns raw band values into physical values, used by
    read_band and tile_reader.subset_band alike: optical -> reflectance,
    radar -> linear gamma0. Everything else in the read is shared."""
    if radar:
        return to_gamma0(data)
    return to_reflectance(data, item, band_key)


# ---------------------------------------------------------------------------
# BAND READ
# ---------------------------------------------------------------------------
def read_band(item, band_key: str, geometry, reference=None, categorical=False,
              radar=False):
    """Every remote Sentinel-2 raster read in the pipeline goes through here -
    processor, parcel context, water layers and the block-path fallback. So
    this is the one place where counting is COMPLETE by construction: the
    canary's raster_reads and throttling counters cannot miss a stage.
    (release-audit finding: counters in individual stages undercounted.)
    radar=True: Sentinel-1 VV/VH, returned as linear gamma0 (band_values)."""
    from resource_budget import COUNTERS
    try:
        out = _read_band_impl(item, band_key, geometry, reference=reference,
                              categorical=categorical, radar=radar)
    except Exception as exc:
        COUNTERS.classify_read_error(exc)
        raise
    COUNTERS.bump("raster_reads")
    return out


def _read_band_impl(item, band_key: str, geometry, reference=None, categorical=False,
                    radar=False):
    """Read a band clipped to geometry and optionally reproject to reference."""
    asset = item.assets[band_key]

    with rasterio.open(asset.href) as src:
        src_crs = source_crs(src, item, band_key)
        geom_proj = reproject_geometry(geometry, src_crs)
        nodata = src.nodata if src.nodata is not None else 0

        pad_m = 0.0
        if categorical and CLOUD_DILATION_PX > 0:
            pad_m = CLOUD_DILATION_PX * 10.0 + max(abs(src.res[0]), 10.0)
        clip_geom = geom_proj.buffer(pad_m) if pad_m else geom_proj

        data, transform = rio_mask(
            src, [mapping(clip_geom)], crop=True, filled=False,
            all_touched=True, nodata=nodata,
        )
        data = data[0] if data.ndim == 3 else data

        if reference is None:
            cov, cov_method = coverage_fractions(geom_proj, transform, data.shape)
            if cov is None:
                cov = (~np.ma.getmaskarray(data)).astype("float32")
                logger.warning(f"coverage fallback ({cov_method}) for {band_key}")
        else:
            cov = None

        inside = (cov > 0) if cov is not None else ~np.ma.getmaskarray(data)
        inside &= (np.ma.getdata(data) != nodata)
        if cov is not None:
            cov = np.where(inside, cov, 0.0).astype("float32")

        if categorical:
            arr = np.ma.filled(data, 0).astype("int16")
            arr[~inside] = 0
            if CLOUD_DILATION_PX > 0:
                arr = dilate_scl(arr, native_res_m=abs(src.res[0]))
        else:
            arr = band_values(data, item, band_key, radar=radar)
            arr[~inside] = np.nan

        if reference is None:
            return arr, transform, src_crs, cov

        ref_shape, ref_transform, ref_crs, ref_coverage = reference
        ref_footprint = ref_coverage > 0
        if ref_crs is None:
            raise ValueError(
                f"reference grid for band {band_key} has no CRS; "
                f"read_band must return (array, transform, crs, footprint)"
            )

        if categorical:
            dst = np.zeros(ref_shape, dtype="int16")
            reproject(
                source=arr, destination=dst,
                src_transform=transform, src_crs=src_crs,
                dst_transform=ref_transform, dst_crs=ref_crs,
                src_nodata=0, dst_nodata=0,
                resampling=Resampling.nearest,
            )
        else:
            dst = np.full(ref_shape, np.nan, dtype="float32")
            reproject(
                source=arr, destination=dst,
                src_transform=transform, src_crs=src_crs,
                dst_transform=ref_transform, dst_crs=ref_crs,
                src_nodata=np.nan, dst_nodata=np.nan,
                resampling=Resampling.bilinear,
            )
            dst[~ref_footprint] = np.nan
        return dst, ref_transform, ref_crs, ref_coverage


# ---------------------------------------------------------------------------
# MASKING
# ---------------------------------------------------------------------------
def dilate_scl(scl: np.ndarray, native_res_m: float = 20.0) -> np.ndarray:
    """Dilate SCL cloud/shadow classes on the native grid."""
    if CLOUD_DILATION_PX <= 0:
        return scl
    iters = max(1, int(np.ceil(CLOUD_DILATION_PX * 10.0 / max(native_res_m, 1.0))))
    out = scl.copy()
    valid = scl != 0
    cloud = np.isin(scl, SCL_CLOUD)
    shadow = np.isin(scl, SCL_CLOUD_SHADOW)
    if cloud.any():
        grown = binary_dilation(cloud, iterations=iters) & valid & ~cloud
        out[grown] = 9
    if shadow.any():
        grown = binary_dilation(shadow, iterations=iters) & valid & ~np.isin(out, SCL_CLOUD) & ~shadow
        out[grown] = 3
    return out


def scl_masks(scl: np.ndarray, coverage: np.ndarray = None) -> dict:
    """Return area-weighted SCL masks over the measured field."""
    in_field = scl != 0
    if coverage is not None:
        w = np.where(in_field, coverage, 0.0).astype("float64")
    else:
        w = in_field.astype("float64")
    in_field = w > 0
    n = int(np.count_nonzero(in_field))
    epc_total = float(w.sum())

    cloud = np.isin(scl, SCL_CLOUD) & in_field
    shadow = np.isin(scl, SCL_SHADOW) & in_field & ~cloud
    dark = np.isin(scl, SCL_DARK) & in_field
    water = np.isin(scl, SCL_WATER) & in_field & ~cloud & ~shadow
    saturated = np.isin(scl, SCL_SATURATED) & in_field & ~cloud & ~shadow
    snow = np.isin(scl, SCL_SNOW) & in_field & ~cloud & ~shadow
    crop = np.isin(scl, SCL_CROP_SURFACE) & in_field & ~cloud & ~shadow

    frac = lambda m: (float(w[m].sum()) / epc_total) if epc_total > 0 else 0.0
    accounted = crop | cloud | shadow | water | saturated | snow | dark
    unaccounted = in_field & ~accounted

    return {
        "in_field": in_field,
        "coverage": w,
        "epc_total": epc_total,
        "epc_crop": float(w[crop].sum()),
        "crop": crop,
        "cloud": cloud,
        "shadow": shadow,
        "water": water,
        "saturated": saturated,
        "snow": snow,
        "dark": dark,
        "n_field_pixels": n,
        "n_crop_pixels": int(np.count_nonzero(crop)),
        "cloud_fraction": frac(cloud),
        "shadow_fraction": frac(shadow),
        "water_fraction": frac(water),
        "saturated_fraction": frac(saturated),
        "snow_fraction": frac(snow),
        "dark_fraction": frac(dark),
        "unaccounted_fraction": frac(unaccounted),
        "crop_fraction": frac(crop),
        "cloud_dilation_px": CLOUD_DILATION_PX,
    }


def apply_crop_mask(bands: dict, masks: dict) -> dict:
    """Set every non-crop-surface pixel to NaN across spectral bands."""
    keep = masks["crop"]
    return {
        k: (v if k == "SCL" else np.where(keep, v, np.nan))
        for k, v in bands.items()
    }


# ---------------------------------------------------------------------------
# GEOMETRY RESOLUTION WITH HONEST CONFIDENCE
# ---------------------------------------------------------------------------
CENTROID_BUFFER_DEG = 0.00036


def resolve_geometry(land: dict):
    """Return (geometry, confidence) from surveyed/legacy land geometry."""
    from shapely.geometry import shape as _shape

    for key, conf in (("boundary_geom", "high"),
                      ("boundary_geojson", "high"),
                      ("boundary", "high"),
                      ("boundary_polygon_old", "medium")):
        raw = land.get(key)
        if not raw:
            continue
        try:
            g = _shape(raw)
            if not g.is_valid:
                g = g.buffer(0)
            if not g.is_empty:
                return g, conf
        except Exception:
            continue

    lat, lon = land.get("center_lat"), land.get("center_lon")
    if lat is not None and lon is not None:
        logger.warning(
            f"Land {land.get('id')}: no polygon, using 40 m centroid buffer "
            f"(geometry_confidence=low)"
        )
        return Point(float(lon), float(lat)).buffer(CENTROID_BUFFER_DEG), "low"

    raise ValueError(f"Land {land.get('id')} has no usable geometry")
