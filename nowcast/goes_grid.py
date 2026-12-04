"""Reprojeção da grade fixa do GOES (ângulos de varredura) para lat/lon regular.

Fórmulas do GOES-R Product User Guide (PUG), vol. 4, seção 4.2.8.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from . import config


@dataclass(frozen=True)
class Projection:
    h: float          # altura do satélite acima do elipsoide (m)
    r_eq: float
    r_pol: float
    lon0: float       # graus

    @classmethod
    def from_attrs(cls, attrs: dict) -> "Projection":
        return cls(
            h=float(attrs["perspective_point_height"]),
            r_eq=float(attrs["semi_major_axis"]),
            r_pol=float(attrs["semi_minor_axis"]),
            lon0=float(attrs["longitude_of_projection_origin"]),
        )


def target_axes(step: float = config.HI_STEP):
    """Centros das células: longitudes crescentes, latitudes decrescentes (norte no topo)."""
    nx = int(round((config.LON1 - config.LON0) / step))
    ny = int(round((config.LAT1 - config.LAT0) / step))
    lons = config.LON0 + (np.arange(nx) + 0.5) * step
    lats = config.LAT1 - (np.arange(ny) + 0.5) * step
    return lons, lats


def latlon_to_scan(lat_deg, lon_deg, proj: Projection):
    """Converte lat/lon geodésicas em ângulos de varredura x, y (rad). NaN onde não é visível."""
    lat = np.radians(lat_deg)
    lon = np.radians(lon_deg)
    lon0 = np.radians(proj.lon0)
    H = proj.h + proj.r_eq
    req2, rpol2 = proj.r_eq ** 2, proj.r_pol ** 2
    e2 = (req2 - rpol2) / req2
    phic = np.arctan((rpol2 / req2) * np.tan(lat))
    cosc = np.cos(phic)
    rc = proj.r_pol / np.sqrt(1.0 - e2 * cosc ** 2)
    sx = H - rc * cosc * np.cos(lon - lon0)
    sy = -rc * cosc * np.sin(lon - lon0)
    sz = rc * np.sin(phic)
    visible = H * (H - sx) >= sy ** 2 + (req2 / rpol2) * sz ** 2
    x = np.arcsin(-sy / np.sqrt(sx ** 2 + sy ** 2 + sz ** 2))
    y = np.arctan(sz / sx)
    x = np.where(visible, x, np.nan)
    y = np.where(visible, y, np.nan)
    return x, y


@dataclass
class Remap:
    """Mapa bilinear da grade de 2 km do ABI para a grade alvo (hi)."""
    row0: int
    row1: int
    col0: int
    col1: int
    i0: np.ndarray    # índices linearizados no recorte [row0:row1, col0:col1]
    w: np.ndarray     # pesos (4, N) float32
    valid: np.ndarray  # bool (ny, nx)
    shape: tuple

    @classmethod
    def build(cls, x_axis: np.ndarray, y_axis: np.ndarray, proj: Projection) -> "Remap":
        lons, lats = target_axes()
        LON, LAT = np.meshgrid(lons, lats)
        sx, sy = latlon_to_scan(LAT, LON, proj)
        dx = float(x_axis[1] - x_axis[0])
        dy = float(y_axis[1] - y_axis[0])
        fc = (sx - float(x_axis[0])) / dx
        fr = (sy - float(y_axis[0])) / dy
        ncol, nrow = len(x_axis), len(y_axis)
        valid = np.isfinite(fc) & np.isfinite(fr) & (fc >= 0) & (fr >= 0) & (fc <= ncol - 1) & (fr <= nrow - 1)
        fc = np.where(valid, fc, 0.0)
        fr = np.where(valid, fr, 0.0)
        c0 = np.floor(fc).astype(np.int64)
        r0 = np.floor(fr).astype(np.int64)
        c0 = np.clip(c0, 0, ncol - 2)
        r0 = np.clip(r0, 0, nrow - 2)
        tc = (fc - c0).astype(np.float32)
        tr = (fr - r0).astype(np.float32)
        rows = r0[valid]
        cols = c0[valid]
        row0, row1 = int(rows.min()), int(rows.max()) + 2
        col0, col1 = int(cols.min()), int(cols.max()) + 2
        width = col1 - col0
        base = (r0 - row0) * width + (c0 - col0)
        base = np.where(valid, base, 0).ravel()
        tcv, trv = tc.ravel(), tr.ravel()
        w = np.stack([
            (1 - tcv) * (1 - trv),
            tcv * (1 - trv),
            (1 - tcv) * trv,
            tcv * trv,
        ]).astype(np.float32)
        return cls(row0, row1, col0, col1, base, w, valid, LON.shape)

    def apply(self, sub: np.ndarray) -> np.ndarray:
        """`sub` é o recorte float32 [row0:row1, col0:col1] da grade de 2 km (NaN = sem dado)."""
        width = self.col1 - self.col0
        flat = sub.ravel()
        idx = self.i0
        v = np.stack([flat[idx], flat[idx + 1], flat[idx + width], flat[idx + width + 1]])
        w = self.w
        good = np.isfinite(v)
        wsum = np.where(good, w, 0).sum(axis=0)
        acc = np.where(good, v * w, 0).sum(axis=0)
        with np.errstate(invalid="ignore", divide="ignore"):
            out = np.where(wsum > 0.25, acc / wsum, np.nan).astype(np.float32)
        out = out.reshape(self.shape)
        out[~self.valid] = np.nan
        return out


def block_mean(a: np.ndarray, k: int) -> np.ndarray:
    """Média em blocos k×k ignorando NaN (para levar 0,5/1 km a 2 km, ou hi a lo)."""
    if k == 1:
        return a
    ny, nx = a.shape
    ny2, nx2 = ny // k, nx // k
    b = a[: ny2 * k, : nx2 * k].reshape(ny2, k, nx2, k)
    good = np.isfinite(b)
    cnt = good.sum(axis=(1, 3))
    s = np.where(good, b, 0).sum(axis=(1, 3))
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(cnt > 0, s / cnt, np.nan).astype(np.float32)


def quantize(a: np.ndarray, vmin: float, vmax: float) -> np.ndarray:
    """float -> uint8 em 1..255 (0 = sem dado)."""
    q = np.clip((a - vmin) / (vmax - vmin), 0.0, 1.0) * 254.0 + 1.0
    out = np.where(np.isfinite(a), np.rint(q), 0).astype(np.uint8)
    return out
