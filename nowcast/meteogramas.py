"""Séries por ponto (meteogramas) de todos os modelos.

Os pacotes de ``modelos.py`` são organizados por horário (um mapa por vez). Um
meteograma precisa do contrário: todos os horários de um ponto. Este módulo gira
o cubo [variável, hora, y, x] e grava blocos pequenos de pontos vizinhos, para o
navegador baixar só o bloco do ponto clicado (~10-60 KB) com um pedido Range.

Arquivo ``mg_<chave>_<versão>.bin`` ("MGC1"):
  0   "MGC1"
  4   uint32  tamanho do JSON (já com espaços para alinhar em 4)
  8   JSON    {id, init, hours, ny, nx, th, tw, tny, tnx, vars:[[nome, escala]], grid}
  ..  uint32  [tny*tnx + 1]  posição de cada bloco, a partir do fim do cabeçalho
  ..  int16   [tny*tnx][2]   só em grade curva (WRF): centro do bloco, lat/lon x 100
  ..  blocos zlib, um por ladrilho th x tw

Bloco: int16 little-endian com os bytes separados (primeiro todos os baixos, depois
todos os altos). Conteúdo: [grade curva: dlat, dlon de cada ponto em 1e-4 grau a
partir do centro] e, para cada variável, para cada ponto, os horários em diferença
(o primeiro é absoluto). -32768 = sem dado. Valor = inteiro x escala.
"""
from __future__ import annotations

import concurrent.futures as cf
import io
import json
import math
import re
import zlib
from pathlib import Path

import numpy as np

FORMAT = "mgc1"
NODATA = -32768
TILE = 6                 # 6 x 6 pontos por bloco
NEAR_KM = 40.0           # vizinhança das tempestades (modelos que resolvem convecção)
KEEP_PREVIOUS = 2        # rodadas anteriores guardadas para comparar
REVISION = {"g-cmc-gdps": 2}     # mudar refaz só o modelo citado

# nome -> escala do inteiro
SCALE = {
    "t2": .1, "td2": .1, "rh2": 1, "u10": .05, "v10": .05, "ws10": .05, "gust": .1, "wmax": .1,
    "mslp": .1, "pr": .02, "prn": .1, "cloud": 1, "cape": 2, "mlcape": 2, "sbcape": 2, "cape_con": 2,
    "dbz": .5, "dbn": .5, "p40": 1, "shr6": .1, "srh1": 1, "srh3": 1, "stp": .01, "scp": .02,
    "lcl": 5, "pwat": .1, "w850": .1, "w500": .1, "kidx": .1, "the850": .1,
    "t850": .1, "t500": .1, "r850": 1, "r500": 1, "gh500": 1, "u850": .1, "v850": .1, "u500": .1, "v500": .1, "u250": .1, "v250": .1,
}


def scale_of(name: str) -> float:
    if name in SCALE:
        return SCALE[name]
    if name.endswith("_sd"):
        return min(.05, SCALE.get(name[:-3], .05)) if name != "gh500_sd" else .1
    return 1 if name.startswith(("pp", "pg")) else .05   # probabilidades (%) e percentis


def quantize(name: str, values: np.ndarray) -> np.ndarray:
    v = np.asarray(values, dtype=np.float32) / scale_of(name)
    bad = ~np.isfinite(v)
    out = np.clip(np.rint(np.where(bad, 0, v)), -32767, 32767).astype(np.int16)
    out[bad] = NODATA
    return out


# ----------------------------------------------------------------------------
# Cubo -> arquivo
# ----------------------------------------------------------------------------
def _pack_tile(cube: np.ndarray, y0: int, x0: int, th: int, tw: int, extra: np.ndarray | None) -> bytes:
    sub = cube[:, :, y0:y0 + th, x0:x0 + tw]                       # [var, hora, y, x]
    nv, nt = sub.shape[:2]
    ser = np.ascontiguousarray(sub.reshape(nv, nt, -1).transpose(0, 2, 1))   # [var, ponto, hora]
    d = ser.copy()
    d[:, :, 1:] = (ser[:, :, 1:].astype(np.int32) - ser[:, :, :-1]).astype(np.int16)   # módulo 2^16
    flat = d.ravel() if extra is None else np.concatenate([extra.ravel(), d.ravel()])
    raw = flat.astype("<i2").view(np.uint8).reshape(-1, 2)
    return zlib.compress(raw[:, 0].tobytes() + raw[:, 1].tobytes(), 6)


def build_file(meta: dict, names: list[str], cube: np.ndarray, lat: np.ndarray, lon: np.ndarray) -> tuple[bytes, int]:
    """cube int16 [var, hora, y, x]; lat/lon 2D (WRF) ou 1D (grade regular)."""
    nv, nt, ny, nx = cube.shape
    th = tw = TILE
    tny, tnx = math.ceil(ny / th), math.ceil(nx / tw)
    curved = lat.ndim == 2
    grid: dict = {"kind": "pts"}
    centers = np.zeros((0, 2), "<i2")
    extras: list[np.ndarray | None] = [None] * (tny * tnx)
    if curved:
        cs = []
        for j in range(tny):
            for i in range(tnx):
                la, lo = lat[j * th:(j + 1) * th, i * tw:(i + 1) * tw], lon[j * th:(j + 1) * th, i * tw:(i + 1) * tw]
                c = (int(round(float(la.mean()) * 100)), int(round(float(lo.mean()) * 100)))
                cs.append(c)
                extras[j * tnx + i] = np.rint(np.stack([la.ravel() - c[0] / 100, lo.ravel() - c[1] / 100]) * 1e4).astype(np.int16)
        centers = np.asarray(cs, "<i2")
    else:
        grid = {"kind": "ll", "lat0": round(float(lat[0]), 5), "dlat": round(float(lat[-1] - lat[0]) / (ny - 1), 7),
                "lon0": round(float(lon[0]), 5), "dlon": round(float(lon[-1] - lon[0]) / (nx - 1), 7)}
    jobs = [(cube, j * th, i * tw, th, tw, extras[j * tnx + i]) for j in range(tny) for i in range(tnx)]
    with cf.ThreadPoolExecutor(4) as pool:                       # zlib solta o GIL
        tiles = list(pool.map(lambda a: _pack_tile(*a), jobs, chunksize=64))
    offs = np.zeros(len(tiles) + 1, "<u4")
    offs[1:] = np.cumsum([len(t) for t in tiles])
    head = {**meta, "ny": ny, "nx": nx, "th": th, "tw": tw, "tny": tny, "tnx": tnx,
            "vars": [[n, scale_of(n)] for n in names], "grid": grid}
    hb = json.dumps(head, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    hb += b" " * (-len(hb) % 4)
    prefix = b"MGC1" + len(hb).to_bytes(4, "little") + hb + offs.tobytes() + centers.tobytes()
    return prefix + b"".join(tiles), len(prefix)


def read_point(blob: bytes, lat: float, lon: float) -> dict:
    """Referência em Python do que o navegador faz (usada nos testes)."""
    n = int.from_bytes(blob[4:8], "little")
    head = json.loads(blob[8:8 + n])
    at = 8 + n
    nt = head["tny"] * head["tnx"]
    offs = np.frombuffer(blob, "<u4", nt + 1, at)
    at += 4 * (nt + 1)
    g = head["grid"]
    th, tw = head["th"], head["tw"]
    if g["kind"] == "pts":
        c = np.frombuffer(blob, "<i2", nt * 2, at).reshape(-1, 2) / 100
        at += nt * 4
        k = int(np.argmin((c[:, 0] - lat) ** 2 + ((c[:, 1] - lon) * math.cos(math.radians(lat))) ** 2))
    else:
        j, i = round((lat - g["lat0"]) / g["dlat"]), round((lon - g["lon0"]) / g["dlon"])
        k = (j // th) * head["tnx"] + i // tw
    raw = np.frombuffer(zlib.decompress(blob[at + offs[k]: at + offs[k + 1]]), np.uint8)
    m = len(raw) // 2
    d = np.empty((m, 2), np.uint8)
    d[:, 0], d[:, 1] = raw[:m], raw[m:]
    d = d.reshape(-1).view("<i2")
    tj, ti = divmod(k, head["tnx"])
    h, w = min(th, head["ny"] - tj * th), min(tw, head["nx"] - ti * tw)
    if g["kind"] == "pts":
        cell = d[:h * w * 2].reshape(2, -1) / 1e4 + c[k][:, None]
        d = d[h * w * 2:]
        p = int(np.argmin((cell[0] - lat) ** 2 + ((cell[1] - lon) * math.cos(math.radians(lat))) ** 2))
        where = (float(cell[0][p]), float(cell[1][p]))
    else:
        p = (j - tj * th) * w + (i - ti * tw)
        where = (g["lat0"] + j * g["dlat"], g["lon0"] + i * g["dlon"])
    nh = len(head["hours"])
    d = d.reshape(len(head["vars"]), h * w, nh)
    out = {}
    for v, (name, sc) in enumerate(head["vars"]):
        s = np.cumsum(d[v, p].astype(np.int64)).astype(np.int16)
        out[name] = np.where(s == NODATA, np.nan, s * sc)
    return {"head": head, "lat": where[0], "lon": where[1], "series": out}


def outline(lat: np.ndarray, lon: np.ndarray, n: int = 6) -> list[list[float]]:
    """Contorno do domínio (lon, lat), para desenhar e testar se o ponto está dentro."""
    ny, nx = lat.shape
    ys, xs = np.linspace(0, ny - 1, n + 1).round().astype(int), np.linspace(0, nx - 1, n + 1).round().astype(int)
    path = [(0, x) for x in xs[:-1]] + [(y, nx - 1) for y in ys[:-1]] + [(ny - 1, x) for x in xs[:0:-1]] + [(y, 0) for y in ys[:0:-1]]
    return [[round(float(lon[y, x]), 3), round(float(lat[y, x]), 3)] for y, x in path]


# ----------------------------------------------------------------------------
# WRF (.npz por hora)
# ----------------------------------------------------------------------------
WRF_FIELDS = {     # nome aqui -> campos no .npz, por ordem de preferência
    "t2": ("t2_c",), "td2": ("td2_c", "severe_dewpoint2m"), "rh2": ("rh2_pct",), "u10": ("u10_ms",), "v10": ("v10_ms",),
    "gust": ("severe_windGust10m",), "wmax": ("wind10m_max_ms", "severe_wind10mMax"), "mslp": ("severe_mslp",),
    "acc": ("rain_total_mm",), "dbz": ("reflectivity_composite_dbz", "reflectivity_native_dbz"),
    "mlcape": ("severe_mlcape",), "sbcape": ("severe_sbcape",), "shr6": ("severe_bulkShear06",),
    "srh1": ("severe_srh01",), "srh3": ("severe_srh03",), "stp": ("severe_stp",), "scp": ("severe_scp",),
    "lcl": ("severe_lclHeight",), "pwat": ("severe_pwat",), "w850": ("severe_wind850",), "w500": ("severe_wind500",),
    "kidx": ("severe_kIndex",), "the850": ("severe_thetaE850",),
}


def _window(a: np.ndarray, r: int, how: str) -> np.ndarray:
    """Máximo ou média numa janela de (2r+1)², sem sair do domínio."""
    for axis in (0, 1):
        pad = [(0, 0), (0, 0)]
        pad[axis] = (r, r)
        if how == "max":
            v = np.lib.stride_tricks.sliding_window_view(np.pad(a, pad, constant_values=-np.inf), 2 * r + 1, axis=axis)
            a = v.max(axis=-1)
        else:
            c = np.cumsum(np.pad(a, pad), axis=axis, dtype=np.float64)
            c = np.concatenate([np.zeros_like(np.take(c, [0], axis)), c], axis=axis)
            n = c.shape[axis]
            a = np.take(c, range(2 * r + 1, n), axis) - np.take(c, range(0, n - 2 * r - 1), axis)
    return a


def grid_angle(lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    """Ângulo entre o eixo x da grade e o leste verdadeiro (projeção Lambert)."""
    dlat, dlon = np.gradient(lat, axis=1), np.gradient(lon, axis=1) * np.cos(np.radians(lat))
    return np.arctan2(dlat, dlon)


def _wrf_hour(args) -> tuple[int, dict[str, np.ndarray], np.ndarray | None, np.ndarray | None]:
    from . import wrf_adapter as A
    product, frame, first = args
    data = np.load(io.BytesIO(A.logical_file(product, frame["product"])), allow_pickle=False)
    lat, lon = np.asarray(data["lat"], np.float64), np.asarray(data["lon"], np.float64)
    f: dict[str, np.ndarray] = {}
    for name, keys in WRF_FIELDS.items():
        for k in keys:
            if k in data.files:
                v = np.asarray(data[k], np.float32)
                if v.shape == lat.shape and np.isfinite(v).any():
                    f[name] = v
                    break
    if "u10" in f and "v10" in f:      # o WRF grava o vento no eixo da grade; o meteograma mostra o rumo real
        a = grid_angle(lat, lon).astype(np.float32)
        u, v = f["u10"], f["v10"]
        f["u10"], f["v10"] = u * np.cos(a) - v * np.sin(a), u * np.sin(a) + v * np.cos(a)
    if "dbz" in f:
        ny = lat.shape[0]
        cell = abs(lat[ny // 2 + 1, 0] - lat[ny // 2, 0]) * 111.2 or 4.0
        r = max(1, int(round(NEAR_KM * .886 / cell)))    # quadrado com a mesma área do círculo de 40 km
        base = np.nan_to_num(f["dbz"], nan=-35.0)
        f["dbn"] = _window(base, r, "max")
        area = _window(np.ones_like(base), r, "sum")
        f["p40"] = 100 * _window((base >= 40).astype(np.float32), r, "sum") / area
        f["_r"] = np.asarray(r)
    return frame["_hour"], f, (lat if first else None), (lon if first else None)


def wrf_cube(product: str, workers: int) -> tuple[bytes, int, dict]:
    from . import wrf_adapter as A
    raw, frames = A._wrf_meta(product)
    hours = [f["_hour"] for f in frames]
    jobs = [(product, f, i == 0) for i, f in enumerate(frames)]
    cube: dict[str, np.ndarray] = {}
    lat = lon = None
    acc = np.full((len(hours),) + (0, 0), np.nan)
    r = 9
    with cf.ProcessPoolExecutor(workers) as pool:
        for k, (_h, f, la, lo) in enumerate(pool.map(_wrf_hour, jobs)):
            if la is not None:
                lat, lon = la, lo
                acc = np.full((len(hours),) + la.shape, np.nan, np.float32)
            r = int(f.pop("_r", r))
            if "acc" in f:
                acc[k] = f.pop("acc")
            for name, v in f.items():
                if name not in cube:
                    cube[name] = np.full((len(hours),) + lat.shape, NODATA, np.int16)
                cube[name][k] = quantize(name, v)
    if np.isfinite(acc).any():
        pr = accum_to_steps(acc)
        cube["pr"] = quantize("pr", pr)
        cube["prn"] = np.stack([quantize("prn", _window(np.nan_to_num(p, nan=0.0), r, "max")) for p in pr])
    names = [n for n in list(SCALE) if n in cube]
    meta = {"id": product, "init": raw["_init"], "hours": hours}
    blob, head = build_file(meta, names, np.stack([cube[n] for n in names]), lat, lon)
    return blob, head, {"init": raw["_init"], "first": hours[0], "last": hours[-1], "poly": outline(lat, lon)}


def accum_to_steps(acc: np.ndarray) -> np.ndarray:
    """Acumulado desde o início -> chuva de cada intervalo (termina na hora indicada)."""
    out = np.zeros_like(acc)
    prev = np.nan_to_num(acc[0], nan=0.0)
    for k in range(1, len(acc)):
        ok = np.isfinite(acc[k])
        out[k] = np.where(ok, np.maximum(acc[k] - prev, 0), np.nan)
        prev = np.where(ok, np.maximum(acc[k], prev), prev)
    out[0] = np.nan_to_num(acc[0], nan=0.0)
    return out


# ----------------------------------------------------------------------------
# Globais (campos do NWX1 já decodificados)
# ----------------------------------------------------------------------------
K = lambda v: v - 273.15                 # noqa: E731
HPA = lambda v: v / 100                  # noqa: E731
_NWP = {   # (short_name, nível) -> (nome, conversão)
    ("2t", 2): ("t2", K), ("2d", 2): ("td2", K), ("2r", 2): ("rh2", None),
    ("10u", 10): ("u10", None), ("10v", 10): ("v10", None), ("10si", 10): ("ws10", None),
    ("prmsl", 0): ("mslp", HPA), ("msl", 0): ("mslp", HPA),
    ("gust", 0): ("gust", None), ("i10fg", 10): ("gust", None), ("10fg", 10): ("gust", None), ("max_i10fg", 10): ("gust", None),
    ("cape", 0): ("cape", None), ("mucape", 0): ("cape", None), ("CAPE_ML", 0): ("cape", None),
    ("tcc", 0): ("cloud", None), ("CLCT", 0): ("cloud", None),
    ("t", 850): ("t850", K), ("t", 500): ("t500", K), ("r", 850): ("r850", None), ("r", 500): ("r500", None),
    ("gh", 500): ("gh500", None), ("z", 500): ("gh500", lambda v: v / 9.80665),
    ("u", 850): ("u850", None), ("v", 850): ("v850", None), ("u", 500): ("u500", None), ("v", 500): ("v500", None),
    ("u", 250): ("u250", None), ("v", 250): ("v250", None),
}
_PROB = re.compile(r"^(tpg|10fgg)(\d+)$")


def _span(step_range) -> tuple[int, int] | None:
    m = re.fullmatch(r"(\d+)(?:-(\d+))?m?", str(step_range or ""))
    return None if not m else (int(m.group(1)), int(m.group(2) or m.group(1)))


def _coarse(rate: np.ndarray) -> bool:
    """Taxa arredondada em 0,001 kg/m²/s (degraus de 3,6 mm/h) apaga a chuva fraca: melhor
    não mostrar do que mostrar 0 mm. O coletor publicava assim até dezembro de 2026."""
    wet = rate[np.isfinite(rate) & (rate > 0)]
    return bool(wet.size and np.allclose(wet * 1000, np.rint(wet * 1000), atol=1e-3))


def nwp_fields(group: str, hour: int, fields: list[tuple[dict, np.ndarray]]) -> dict[str, np.ndarray]:
    """Campos de um horário -> variáveis do meteograma. ``_acc``/``_step``/``_rate`` são
    chuva acumulada desde o início, chuva do intervalo e taxa (resolvidas no cubo)."""
    out: dict[str, np.ndarray] = {}
    model = group.split("/")[1]
    for meta, v in fields:
        short, level = str(meta.get("short_name")), int(float(meta.get("level") or 0))
        units = str(meta.get("units") or "")
        src = str(meta.get("source_file") or "")
        span = _span(meta.get("step_range"))
        spread = ".spr." in src or "enfo-es" in src
        lower = meta.get("lower_limit")
        pct = meta.get("percentile")
        if model == "cmc_geps":
            med = float(np.nanmedian(v))
            if short == "10si" and pct is not None:
                out[f"wp{int(pct)}"] = v
            elif short == "prmsl":
                out["mslp" if med > 50000 else "mslp_sd"] = v / 100
            elif short == "gh":
                out["gh500" if med > 2000 else "gh500_sd"] = v
            elif short in ("10fgg15", "max_i10fg") and span and lower and span[1] - span[0] in (3, 6, 12):
                key = {15: "pg54", 25: "pg90", 35: "pg126"}.get(int(round(float(lower))))
                win = span[1] - span[0]
                if key and (key not in out or win == 6):      # janela de 6 h quando existe
                    out[key] = v
            continue
        m = _PROB.fullmatch(short)
        if m:
            n = int(m.group(2))
            if m.group(1) == "tpg":
                out[f"pp{n}"] = v
            elif n in (10, 15, 25):
                out[{10: "pg36", 15: "pg54", 25: "pg90"}[n]] = v
            continue
        if short == "tp":
            mm = v * 1000 if units == "m" else v
            if spread:
                out["pr_sd"] = mm
            elif span and span[0] == 0:
                out["_acc"] = mm
                if span[1] <= 6:
                    out.setdefault("_step", mm)
            else:
                out["_step"] = mm
            continue
        if short == "prate":
            if not _coarse(v):
                out["_rate"] = v                 # kg/m²/s
            continue
        spec = _NWP.get((short, level))
        if spec is None:
            continue
        name, conv = spec
        if spread:
            out[name + "_sd"] = v / 100 if name == "mslp" else v / 9.80665 if short == "z" else v
            continue
        if name == "cloud":
            if span and span[0] != span[1] and "cloud" in out:
                continue                         # fica com o instantâneo
            v = v * 100 if float(np.nanmax(v)) <= 1.0001 and units.startswith("(") else v
        if short == "z" and name in out:
            continue                             # já veio como altura geopotencial
        out[name] = conv(v) if conv else v
    return out


def nwp_decode(entry: bytes, head_len: int, group: str) -> tuple[dict, dict[str, np.ndarray], np.ndarray, np.ndarray]:
    """Lê o NWX1 (modelos.nwp_entry) e devolve metadados, variáveis em int16/float e a grade."""
    head = json.loads(entry[8:head_len])

    def blob(info: dict, off: int, n: int) -> np.ndarray:
        raw = entry[head_len + off: head_len + off + n]
        nan = int(info.get("nanBytes") or 0)
        first = np.frombuffer(raw, "<i4", 1, nan).astype(np.int64)
        d = np.frombuffer(raw, "<i2" if info["delta"] == "i2" else "<i4", offset=nan + 4).astype(np.int64)
        v = np.cumsum(np.concatenate([first, d])).astype(np.float64) / 10 ** info["decimals"]
        if nan:
            v[np.unpackbits(np.frombuffer(raw[:nan], np.uint8))[:info["count"]].astype(bool)] = np.nan
        return v

    gid = head["fields"][0]["grid_id"]
    g = head["grids"][gid]
    la, lo = blob(g["__enc"]["latitudes"], *g["__off"][:2]), blob(g["__enc"]["longitudes"], *g["__off"][2:])
    nx = int(np.argmax(np.abs(la - la[0]) > 1e-6)) or la.size
    ny = la.size // nx
    lat, lon = la.reshape(ny, nx)[:, 0], lo.reshape(ny, nx)[0]
    lon = np.where(lon > 180, lon - 360, lon)
    fields = [(f, blob(f["__enc"], *f["__off"]).reshape(ny, nx).astype(np.float32)) for f in head["fields"] if f["grid_id"] == gid]
    hour = int(head["metadata"]["forecast_hour"])
    return head["metadata"], nwp_fields(group, hour, fields), lat, lon


class NwpCube:
    """Junta os horários de um grupo global à medida que são convertidos."""

    def __init__(self, group: str, mid: str):
        self.group, self.mid = group, mid
        self.parts: dict[int, dict[str, np.ndarray]] = {}
        self.init = None
        self.lat = self.lon = None

    def add(self, meta: dict, fields: dict[str, np.ndarray], lat: np.ndarray, lon: np.ndarray) -> None:
        if self.lat is None:
            self.lat, self.lon, self.init = lat, lon, meta["run_utc"]
        if lat.shape != self.lat.shape or lon.shape != self.lon.shape or meta["run_utc"] != self.init:
            return
        self.parts.setdefault(int(meta["forecast_hour"]), {}).update(fields)   # -part002 completa o mesmo horário

    def finish(self) -> tuple[bytes, int, dict] | None:
        hours = sorted(self.parts)
        if len(hours) < 3:
            return None
        shape = (len(hours), self.lat.size, self.lon.size)
        cube: dict[str, np.ndarray] = {}
        for k, h in enumerate(hours):
            for name, v in self.parts[h].items():
                if name.startswith("_"):
                    continue
                if name not in cube:
                    cube[name] = np.full(shape, NODATA, np.int16)
                cube[name][k] = v if v.dtype == np.int16 else quantize(name, v)
        pr = self._rain(hours, shape)
        if pr is not None:
            cube["pr"] = quantize("pr", pr)
        if "pr_sd" in cube and pr is None:
            cube.pop("pr_sd")
        names = [n for n in list(SCALE) if n in cube] + sorted(n for n in cube if n not in SCALE)
        init = self.init.replace("+00:00", "Z")
        blob, head = build_file({"id": self.mid, "init": init, "hours": hours}, names, np.stack([cube[n] for n in names]), self.lat, self.lon)
        w, e, s, n = self.lon.min(), self.lon.max(), self.lat.min(), self.lat.max()
        return blob, head, {"init": init, "first": hours[0], "last": hours[-1],
                            "poly": [[round(float(a), 3), round(float(b), 3)] for a, b in ((w, s), (e, s), (e, n), (w, n))]}

    def _rain(self, hours, shape) -> np.ndarray | None:
        P = self.parts
        if any("_acc" in P[h] for h in hours[1:]):
            # acumulado desde o início; se faltar em um horário, usa o do intervalo
            n_acc = sum("_acc" in P[h] for h in hours[1:])
            n_step = sum("_step" in P[h] for h in hours[1:])
            if n_acc >= n_step:
                acc = np.stack([P[h].get("_acc", np.zeros(shape[1:], np.float32) if k == 0 else np.full(shape[1:], np.nan, np.float32))
                                for k, h in enumerate(hours)])
                acc[0] = 0
                return accum_to_steps(acc)
        if any("_step" in P[h] for h in hours[1:]):
            return np.stack([np.zeros(shape[1:], np.float32) if k == 0 else P[h].get("_step", np.full(shape[1:], np.nan, np.float32))
                             for k, h in enumerate(hours)])
        if any("_rate" in P[h] for h in hours[1:]):
            # só a taxa instantânea é publicada: integra pela média das pontas do intervalo
            rate = [P[h].get("_rate") for h in hours]
            out = [np.zeros(shape[1:], np.float32)]
            for k in range(1, len(hours)):
                a, b = rate[k - 1], rate[k]
                if b is None:
                    out.append(np.full(shape[1:], np.nan, np.float32))
                    continue
                out.append(np.maximum((b if a is None else (a + b) / 2) * 3600 * (hours[k] - hours[k - 1]), 0))
            return np.stack(out)
        return None


GLOBAL_IDS = {f"data/{k}/south_america": f"g-{k.replace('_', '-')}" for k in
              ("cmc_gdps", "cmc_geps", "ecmwf_aifs", "ecmwf_aifs_ens", "ecmwf_eps", "ecmwf_ifs", "gefs_ai", "gfs", "gfs_ai",
               "hgefs", "icon_ai", "icon_dwd")}


# ----------------------------------------------------------------------------
# Multimodels (média ponderada e dispersão entre modelos)
# ----------------------------------------------------------------------------
def mm_hour(args: tuple[str, int]) -> tuple[int, dict[str, np.ndarray], tuple]:
    from . import mm_adapter as MM
    run_id, hour = args
    sa = MM._sa_frame(run_id, hour)
    grid = tuple(float(x) for x in sa.pop("_grid"))
    ren = {"t2m": "t2", "d2m": "td2", "u10": "u10", "v10": "v10", "msl": "mslp", "tp6h": "pr"}
    out = {}
    for k, v in sa.items():
        sd = k.endswith("_spread")
        name = ren.get(k[:-7] if sd else k)
        if name:
            n = name + ("_sd" if sd else "")
            out[n] = quantize(n, v)
    return hour, out, grid


def mm_cube(run_id: str, init: str, hours: list[int], workers: int) -> tuple[bytes, int, dict]:
    cube: dict[str, np.ndarray] = {}
    lat = lon = None
    with cf.ProcessPoolExecutor(workers) as pool:
        for k, (_h, f, (la0, dla, lo0, dlo)) in enumerate(pool.map(mm_hour, [(run_id, h) for h in hours])):
            for name, v in f.items():
                if lat is None:
                    lat, lon = la0 + dla * np.arange(v.shape[0]), lo0 + dlo * np.arange(v.shape[1])
                if name not in cube:
                    cube[name] = np.full((len(hours),) + v.shape, NODATA, np.int16)
                cube[name][k] = v
    names = [n for n in list(SCALE) if n in cube] + sorted(n for n in cube if n not in SCALE)
    init = init.replace("+00:00", "Z")
    blob, head = build_file({"id": "multimodels-025", "init": init, "hours": hours}, names, np.stack([cube[n] for n in names]), lat, lon)
    w, e, s, n = lon.min(), lon.max(), lat.min(), lat.max()
    return blob, head, {"init": init, "first": hours[0], "last": hours[-1],
                        "poly": [[round(float(a), 3), round(float(b), 3)] for a, b in ((w, s), (e, s), (e, n), (w, n))]}


# ----------------------------------------------------------------------------
# Publicação (chamada por modelos.py)
# ----------------------------------------------------------------------------
def stamp(mid: str, source: str) -> str:
    return f"{FORMAT}.{REVISION[mid]}|{source}" if mid in REVISION else f"{FORMAT}|{source}"


def is_current(pub, mid: str, source: str) -> bool:
    p = pub.pointer["products"].get("mg:" + mid)
    return bool(p and p.get("source") == stamp(mid, source))


def publish(pub, mid: str, source: str, built: tuple[bytes, int, dict], version: int) -> str:
    blob, head, info = built
    key = "mg:" + mid
    old = pub.pointer["products"].get(key)
    name = f"mg_{re.sub(r'[^a-z0-9]+', '-', mid.lower())}_{version}.bin"
    path = Path(pub.work) / name
    path.write_bytes(blob)
    pub.upload([path])
    prev = []
    if old:
        chain = [{k: old[k] for k in ("file", "head", "init", "first", "last")}] + list(old.get("prev") or [])
        prev = [p for p in chain if p["init"] < info["init"]][:KEEP_PREVIOUS]     # mesma rodada refeita não conta
    files = [name] + [p["file"] for p in prev]
    if old:
        pub.retire([f for f in old.get("files", []) if f not in files])
    pub.pointer["products"][key] = {"kind": "mg", "file": name, "head": head, "source": stamp(mid, source), **info, "prev": prev, "files": files}
    return name
