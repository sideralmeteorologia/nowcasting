"""Raios GLM: leitura dos flashes L2 LCFA e empacotamento binário compacto (GLM1)."""
from __future__ import annotations

import gzip
import json
import struct
from datetime import datetime, timezone
from pathlib import Path

import netCDF4
import numpy as np

from . import config

LAT_SCALE = 500.0
STATS = {"files": 0, "total": 0, "bad_quality": 0, "outside": 0, "kept": 0}
LON_CENTER = -57.5


def _epoch(units: str, values: np.ndarray) -> np.ndarray:
    dates = netCDF4.num2date(values, units, only_use_cftime_datetimes=False, only_use_python_datetimes=True)
    dates = np.atleast_1d(dates)
    return np.array([d.replace(tzinfo=timezone.utc).timestamp() for d in dates], dtype=np.float64)


def read_flashes(path: Path) -> dict[str, np.ndarray]:
    """Flashes dentro do recorte (o flag de qualidade do GLM marca metadados degradados, não detecções falsas; todos entram): t (epoch s), lat, lon, energia (fJ), área (km²)."""
    with netCDF4.Dataset(path) as ds:
        ds.set_auto_maskandscale(True)
        if "flash_lat" not in ds.variables or ds.dimensions["number_of_flashes"].size == 0:
            return _empty()
        lat = np.ma.filled(np.ma.asarray(ds.variables["flash_lat"][:], dtype=np.float64), np.nan)
        lon = np.ma.filled(np.ma.asarray(ds.variables["flash_lon"][:], dtype=np.float64), np.nan)
        tv = ds.variables["flash_time_offset_of_first_event"]
        off = np.ma.filled(np.ma.asarray(tv[:], dtype=np.float64), np.nan)
        units = getattr(tv, "units", "")
        energy = np.ma.filled(np.ma.asarray(ds.variables["flash_energy"][:], dtype=np.float64), np.nan) if "flash_energy" in ds.variables else np.full_like(lat, np.nan)
        area = np.ma.filled(np.ma.asarray(ds.variables["flash_area"][:], dtype=np.float64), np.nan) if "flash_area" in ds.variables else np.full_like(lat, np.nan)
        if "flash_quality_flag" in ds.variables:
            qf = np.ma.filled(np.ma.asarray(ds.variables["flash_quality_flag"][:]), 1)
        else:
            qf = np.zeros(lat.shape, dtype=np.int8)
    STATS["files"] += 1
    STATS["total"] += int(lat.size)
    STATS["bad_quality"] += int((qf != 0).sum())
    inside = (lat >= config.LAT0) & (lat <= config.LAT1) & (lon >= config.LON0) & (lon <= config.LON1)
    STATS["outside"] += int((~inside).sum())
    ok = (
        np.isfinite(lat) & np.isfinite(lon) & np.isfinite(off)
        & (lat >= config.LAT0) & (lat <= config.LAT1) & (lon >= config.LON0) & (lon <= config.LON1)
    )
    if not ok.any():
        return _empty()
    STATS["kept"] += int(ok.sum())
    t = _epoch(units, off[ok]) if "since" in units else off[ok]
    return {
        "t": t,
        "lat": lat[ok],
        "lon": lon[ok],
        "energy": energy[ok] * 1e15,
        "area": area[ok] / 1e6,
    }


def _empty() -> dict[str, np.ndarray]:
    z = np.zeros(0, dtype=np.float64)
    return {"t": z, "lat": z, "lon": z, "energy": z, "area": z}


def bin_start(t: float) -> int:
    return int(t // config.GLM_BIN_SECONDS * config.GLM_BIN_SECONDS)


def pack(t0: int, fl: dict[str, np.ndarray]) -> bytes:
    """GLM1 | u32 len | JSON | pad 4 | int16 lat | int16 lon | uint16 dt(0,1 s) | uint16 energia(fJ) | uint16 área(km²); gzip."""
    order = np.argsort(fl["t"], kind="stable")
    n = int(order.size)
    lat = np.clip(np.rint(fl["lat"][order] * LAT_SCALE), -32767, 32767).astype("<i2")
    lon = np.clip(np.rint((fl["lon"][order] - LON_CENTER) * LAT_SCALE), -32767, 32767).astype("<i2")
    dt = np.clip(np.rint((fl["t"][order] - t0) * 10.0), 0, 65535).astype("<u2")
    en = np.clip(np.rint(np.nan_to_num(fl["energy"][order], nan=0.0)), 0, 65535).astype("<u2")
    ar = np.clip(np.rint(np.nan_to_num(fl["area"][order], nan=0.0)), 0, 65535).astype("<u2")
    header = json.dumps({
        "t0": t0, "n": n, "binSeconds": config.GLM_BIN_SECONDS,
        "latScale": LAT_SCALE, "lonCenter": LON_CENTER, "dtScale": 10,
        "fields": ["lat:i16", "lon:i16", "dt:u16", "energy_fJ:u16", "area_km2:u16"],
    }, separators=(",", ":")).encode()
    body = bytearray(b"GLM1" + struct.pack("<I", len(header)) + header)
    while len(body) % 4:
        body.append(0)
    for arr in (lat, lon, dt, en, ar):
        body += arr.tobytes()
    return gzip.compress(bytes(body), compresslevel=6, mtime=0)


def unpack(blob: bytes) -> tuple[dict, dict[str, np.ndarray]]:
    raw = gzip.decompress(blob)
    assert raw[:4] == b"GLM1"
    hl = struct.unpack("<I", raw[4:8])[0]
    header = json.loads(raw[8:8 + hl])
    off = 8 + hl
    off += (-off) % 4
    n = header["n"]
    out = {}
    for name, dt in (("lat", "<i2"), ("lon", "<i2"), ("dt", "<u2"), ("energy", "<u2"), ("area", "<u2")):
        out[name] = np.frombuffer(raw, dtype=dt, count=n, offset=off)
        off += 2 * n
    out["lat"] = out["lat"] / header["latScale"]
    out["lon"] = out["lon"] / header["latScale"] + header["lonCenter"]
    out["t"] = header["t0"] + out.pop("dt") / header["dtScale"]
    return header, out


def utc_label(t: int) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y%m%d%H%M")
