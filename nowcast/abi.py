"""Leitura do ABI L2 CMIPF e geração dos quadros de dados (PNG em tons de cinza = valor quantizado)."""
from __future__ import annotations

import io
from pathlib import Path

import netCDF4
import numpy as np
from PIL import Image

from . import config
from .goes_grid import Projection, Remap, block_mean, quantize

_remap_cache: dict[tuple, Remap] = {}


def band_of(key: str) -> str | None:
    name = key.rsplit("/", 1)[-1]
    i = name.find("-M6C")
    if i < 0:
        i = name.find("-M3C")
    if i < 0:
        return None
    return "C" + name[i + 4:i + 6]


def _remap_for(ds: netCDF4.Dataset, block: int) -> Remap:
    proj = Projection.from_attrs(ds.variables["goes_imager_projection"].__dict__)
    x = np.asarray(ds.variables["x"][:], dtype=np.float64)
    y = np.asarray(ds.variables["y"][:], dtype=np.float64)
    if block > 1:  # eixos da grade de 2 km equivalentes
        x = x[: len(x) // block * block].reshape(-1, block).mean(axis=1)
        y = y[: len(y) // block * block].reshape(-1, block).mean(axis=1)
    key = (round(proj.lon0, 3), round(proj.h), len(x), round(float(x[0]), 9), round(float(y[0]), 9))
    rm = _remap_cache.get(key)
    if rm is None:
        rm = Remap.build(x, y, proj)
        _remap_cache[key] = rm
    return rm


def read_band(path: Path, band: str) -> np.ndarray:
    """Retorna a banda já reprojetada na grade hi (float32, NaN = sem dado)."""
    block = config.NATIVE_BLOCK.get(band, 1)
    with netCDF4.Dataset(path) as ds:
        ds.set_auto_maskandscale(True)
        rm = _remap_for(ds, block)
        var = ds.variables["CMI"]
        sub = var[rm.row0 * block: rm.row1 * block, rm.col0 * block: rm.col1 * block]
        sub = np.ma.filled(np.ma.asarray(sub, dtype=np.float32), np.nan)
        if "DQF" in ds.variables:
            dqf = ds.variables["DQF"][rm.row0 * block: rm.row1 * block, rm.col0 * block: rm.col1 * block]
            dqf = np.ma.filled(np.ma.asarray(dqf), 255)
            sub[(dqf != 0) & (dqf != 1)] = np.nan  # 0 bom, 1 condicionalmente utilizável
        sub = block_mean(sub, block)
        # recorte da grade de 2 km pode ter ficado 1 linha/coluna menor após o bloco
        need = (rm.row1 - rm.row0, rm.col1 - rm.col0)
        if sub.shape != need:
            pad = np.full(need, np.nan, dtype=np.float32)
            h, w = min(need[0], sub.shape[0]), min(need[1], sub.shape[1])
            pad[:h, :w] = sub[:h, :w]
            sub = pad
        return rm.apply(sub)


def png_bytes(q: np.ndarray) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(q, dtype=np.uint8)).save(buf, format="PNG", compress_level=7)
    return buf.getvalue()


def encode_band(band: str, hi: np.ndarray, want_hi: bool) -> dict[str, bytes]:
    _, _, vmin, vmax = config.BANDS[band]
    out = {"lo": png_bytes(quantize(block_mean(hi, config.LO_FACTOR), vmin, vmax))}
    if want_hi:
        out["hi"] = png_bytes(quantize(hi, vmin, vmax))
    return out
