"""SIDERAL MULTIMODELS 0,25° -> contrato da página multimodels-025.html.

A publicação nova (branch ``sideral-data-multimodels-025-latest``) traz, por rodada
``<AAAAMMDDHH>/``, um ``manifest.json`` e campos globais
``fields/<var>_fNNN.json`` (grade 0,25° de -90 a 90 / -180 a 180, ~33 MB cada,
``arrays.values|spread|nmodels|agreement``).

A página espera o formato antigo da branch ``multimodels-data``:

* ``catalog.json``                         -> ``regions[{region_id,label,run_directory}]``
* ``<run_directory>/manifest.json``        -> ``initTime, forecastProducts[], variables{}, region.bounds``
* ``<run_directory>/forecast/fNNN.json``   -> ``grid.shape/latitudeStart…``, ``fields{key:{data:[[…]]}}``

Este módulo monta esses arquivos sob demanda: recorta a América do Sul uma vez por
horário (cache em disco, .npz) e corta cada região a partir desse recorte.
"""
from __future__ import annotations

import gzip
import io
import json
import re
import threading

import numpy as np

from . import wrf_adapter as RA

PRODUCT = "multimodels-025"
BRANCHES = {"multimodels-data", "multimodels-025-data", f"sideral-data-{PRODUCT}-latest"}
VARIABLES = ("t2m", "d2m", "u10", "v10", "msl", "tp6h")

# Recorte base (América do Sul + margem); as regiões da página ficam todas dentro.
SA_BOUNDS = (-95.0, -60.0, -25.0, 15.0)   # oeste, sul, leste, norte
MARGIN = 1.0

REGIONS = [
    ("argentina", "Argentina", (-74, -55, -53, -21)),
    ("centro_oeste_brasil", "Centro-Oeste do Brasil", (-61, -24.5, -50, -7)),
    ("nordeste_brasil", "Nordeste do Brasil", (-48.5, -18.5, -34, -1)),
    ("norte_brasil", "Norte do Brasil", (-74, -10, -44, 6)),
    ("sudeste_brasil", "Sudeste do Brasil", (-54.5, -25.5, -39, -14)),
    ("sul_brasil", "Sul do Brasil", (-58.5, -34, -48, -22)),
]
REGION_BY_ID = {rid: (label, bounds) for rid, label, bounds in REGIONS}

VARIABLE_INFO = {
    "t2m": ("Temperatura a 2 m", "degC"),
    "d2m": ("Ponto de orvalho a 2 m", "degC"),
    "rh2m": ("Umidade relativa a 2 m", "%"),
    "u10": ("Vento U a 10 m", "m s-1"),
    "v10": ("Vento V a 10 m", "m s-1"),
    "wind_speed_10m": ("Velocidade do vento a 10 m", "m s-1"),
    "wind_direction_10m": ("Direção do vento a 10 m", "deg"),
    "msl": ("Pressão ao nível do mar", "hPa"),
    "tp6h": ("Precipitação em 6 h", "mm/6h"),
    "t2m_spread": ("Dispersão entre modelos · temperatura a 2 m", "degC"),
    "tp6h_spread": ("Dispersão entre modelos · precipitação em 6 h", "mm/6h"),
    "msl_spread": ("Dispersão entre modelos · pressão ao nível do mar", "hPa"),
}
DECIMALS = {"msl": 1, "msl_spread": 2, "rh2m": 0, "wind_direction_10m": 0}

_FORECAST = re.compile(r"^runs/(\d{10})/([a-z_]+)/forecast/f(\d{3})\.json(?:\.gz)?$")
_REGION_MANIFEST = re.compile(r"^runs/(\d{10})/([a-z_]+)/manifest\.json$")


def handles(source: str, branch: str) -> bool:
    return source == "global" and branch in BRANCHES


def _latest_run() -> str:
    runs = sorted({p.split("/", 1)[0] for p in RA.manifest(PRODUCT)["_index"] if re.fullmatch(r"\d{10}/manifest\.json", p)})
    if not runs:
        raise FileNotFoundError("multimodels sem rodada")
    return runs[-1]


def _run_manifest(run: str) -> dict:
    return json.loads(RA.logical_file(PRODUCT, f"{run}/manifest.json"))


def _dump(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def catalog() -> bytes:
    run = _latest_run()
    meta = _run_manifest(run)
    return _dump({
        "schema": "sideral-multimodels-catalog-adapter-v1",
        "product": meta.get("product", "SIDERAL MULTIMODELS 0.25"),
        "latestRun": run,
        "initTime": meta.get("initTime"),
        "regions": [
            {"region_id": rid, "label": label, "run_directory": f"runs/{run}/{rid}",
             "bounds": {"longitudeMin": b[0], "latitudeMin": b[1], "longitudeMax": b[2], "latitudeMax": b[3]}}
            for rid, label, b in REGIONS
        ],
    })


def region_manifest(run: str, region_id: str) -> bytes:
    label, b = REGION_BY_ID[region_id]
    meta = _run_manifest(run)
    hours = sorted({int(h) for h in meta.get("forecastHours", [])})
    published = {(f.get("field"), int(f.get("forecastHour", -1))) for f in meta.get("files", [])}
    hours = [h for h in hours if all((v, h) in published for v in VARIABLES)]
    if not hours:
        raise FileNotFoundError("multimodels sem horários completos")
    return _dump({
        "schema": "sideral-multimodels-region-manifest-adapter-v1",
        "product": meta.get("product"),
        "runDate": meta.get("runDate"),
        "runCycle": meta.get("runCycle"),
        "initTime": meta.get("initTime"),
        "models": meta.get("models"),
        "minimumModelsPerCell": meta.get("minimumModelsPerCell"),
        "region": {"id": region_id, "name": label,
                   "bounds": {"longitudeMin": b[0], "latitudeMin": b[1], "longitudeMax": b[2], "latitudeMax": b[3]}},
        "forecastProducts": [{"forecastHour": h, "json": f"forecast/f{h:03d}.json"} for h in hours],
        "variables": {k: {"label": lab, "units": unit, "sourceAvailability": meta.get("models") or []}
                      for k, (lab, unit) in VARIABLE_INFO.items()},
    })

_BUILD_SLOT = threading.Lock()
_DECODER = json.JSONDecoder()


def _grid_of(body: bytes) -> dict:
    """Lê só o objeto ``grid`` do cabeçalho do campo (sem decodificar ~33 MB)."""
    at = body.find(b'"grid":', 0, 8192)
    if at < 0:
        raise ValueError("campo multimodels sem grade")
    head = body[at + 7: at + 7 + 4096].decode("utf-8", "replace")
    return _DECODER.raw_decode(head.lstrip())[0]


def _rows(body: bytes, key: str, r0: int, r1: int, c0: int, c1: int) -> np.ndarray | None:
    """Extrai as linhas r0..r1-1 (colunas c0..c1-1) da matriz ``arrays.<key>``
    percorrendo o texto, sem montar a matriz global em memória."""
    at = body.find(f'"{key}":'.encode())
    if at < 0:
        return None
    pos = body.find(b"[", body.find(b"[", at) + 1)   # primeiro "[" da linha 0
    rows = []
    for r in range(r1):
        if pos < 0:
            raise ValueError(f"matriz {key} truncada")
        end = body.find(b"]", pos)
        if r >= r0:
            text = body[pos + 1:end].replace(b"null", b"nan").decode("ascii")
            row = np.fromstring(text, dtype=np.float32, sep=",")
            rows.append(row[c0:c1])
        pos = body.find(b"[", end, end + 4)
    return np.vstack(rows)


def _sa_frame(run: str, hour: int) -> dict[str, np.ndarray]:
    """Recorte da América do Sul de todas as variáveis de um horário (cache em disco)."""
    key = f"mm-sa|{run}|{hour}|" + "|".join(
        RA.manifest(PRODUCT)["_index"].get(f"{run}/fields/{v}_f{hour:03d}.json", {}).get("sha256", "") for v in VARIABLES) + "|v2"

    def build() -> bytes:
        out: dict[str, np.ndarray] = {}
        grid = None
        with _BUILD_SLOT:   # um horário por vez: limita o pico de memória no Render
            for var in VARIABLES:
                body = RA.logical_file(PRODUCT, f"{run}/fields/{var}_f{hour:03d}.json")
                g = _grid_of(body)
                lat0, dlat = float(g["latitudeStart"]), float(g["latitudeStep"])
                lon0, dlon = float(g["longitudeStart"]), float(g["longitudeStep"])
                r0 = int(round((SA_BOUNDS[1] - lat0) / dlat)); r1 = int(round((SA_BOUNDS[3] - lat0) / dlat)) + 1
                c0 = int(round((SA_BOUNDS[0] - lon0) / dlon)); c1 = int(round((SA_BOUNDS[2] - lon0) / dlon)) + 1
                if dlat <= 0 or dlon <= 0 or r0 < 0 or c0 < 0:
                    raise ValueError("grade multimodels inesperada")
                grid = (lat0 + r0 * dlat, dlat, lon0 + c0 * dlon, dlon)
                for name, suffix in (("values", ""), ("spread", "_spread")):
                    sub = _rows(body, name, r0, r1, c0, c1)
                    if sub is not None:
                        out[var + suffix] = sub
                del body
        buf = io.BytesIO()
        np.savez_compressed(buf, _grid=np.asarray(grid, dtype=np.float64), **out)
        return buf.getvalue()

    npz = np.load(io.BytesIO(RA._once(key, build)), allow_pickle=False)
    return {k: npz[k] for k in npz.files}


def _rh(t: np.ndarray, td: np.ndarray) -> np.ndarray:
    es = lambda x: np.exp(17.625 * x / (243.04 + x))
    with np.errstate(invalid="ignore", over="ignore"):
        return np.clip(100.0 * es(td) / es(t), 0, 100)


def region_frame(run: str, region_id: str, hour: int) -> bytes:
    _, b = REGION_BY_ID[region_id]
    meta = _run_manifest(run)
    key_src = "|".join(RA.manifest(PRODUCT)["_index"].get(f"{run}/fields/{v}_f{hour:03d}.json", {}).get("sha256", "")
                       for v in VARIABLES)

    def build() -> bytes:
        sa = _sa_frame(run, hour)
        lat0, dlat, lon0, dlon = (float(x) for x in sa.pop("_grid"))
        west, south, east, north = b[0] - MARGIN, b[1] - MARGIN, b[2] + MARGIN, b[3] + MARGIN
        r0 = max(0, int(np.floor((south - lat0) / dlat))); r1 = int(np.ceil((north - lat0) / dlat)) + 1
        c0 = max(0, int(np.floor((west - lon0) / dlon))); c1 = int(np.ceil((east - lon0) / dlon)) + 1
        f = {k: v[r0:r1, c0:c1].astype(np.float64) for k, v in sa.items()}
        u, v = f["u10"], f["v10"]
        f["wind_speed_10m"] = np.hypot(u, v)
        f["wind_direction_10m"] = np.mod(270.0 - np.degrees(np.arctan2(v, u)), 360.0)
        f["rh2m"] = _rh(f["t2m"], f["d2m"])
        ny, nx = f["t2m"].shape
        head = {
            "schema": "sideral-multimodels-frame-adapter-v1",
            "product": meta.get("product"), "region": region_id,
            "initTime": meta.get("initTime"), "forecastHour": hour,
            "validTime": RA._iso(np.datetime_as_string(np.datetime64(meta["initTime"].rstrip("Z")) + np.timedelta64(hour, "h"), unit="s")),
            "grid": {"shape": [ny, nx], "latitudeStart": lat0 + r0 * dlat, "latitudeStep": dlat,
                     "longitudeStart": lon0 + c0 * dlon, "longitudeStep": dlon},
        }
        out = io.BytesIO()
        with gzip.GzipFile(fileobj=out, mode="wb", compresslevel=6, mtime=0) as gz:
            gz.write((json.dumps(head, ensure_ascii=False, separators=(",", ":"))[:-1] + ',"fields":{').encode("utf-8"))
            names = [k for k in VARIABLE_INFO if k in f]
            for i, name in enumerate(names):
                d = DECIMALS.get(name, 2)
                rows = ",".join(RA._json_array(row, d) for row in f[name])
                gz.write(((',' if i else '') + f'"{name}":{{"units":"{VARIABLE_INFO[name][1]}","data":[{rows}]}}').encode("utf-8"))
            gz.write(b"}}")
        return out.getvalue()

    return RA._once(f"mm-region|{run}|{region_id}|{hour}|{key_src}|v1", build)


def fetch(path: str) -> "RA.AdapterResult":
    try:
        if path == "catalog.json":
            return RA.AdapterResult(200, catalog(), "application/json", 60)
        m = _REGION_MANIFEST.fullmatch(path)
        if m and m.group(2) in REGION_BY_ID:
            return RA.AdapterResult(200, region_manifest(m.group(1), m.group(2)), "application/json", 60)
        m = _FORECAST.fullmatch(path)
        if m and m.group(2) in REGION_BY_ID:
            return RA.AdapterResult(200, region_frame(m.group(1), m.group(2), int(m.group(3))), "application/gzip", 3600)
        return RA._error(404, "Arquivo meteorológico não publicado.")
    except FileNotFoundError:
        return RA._error(404, "Arquivo meteorológico não publicado.")
    except (RA.requests.RequestException, ValueError, KeyError, OSError) as exc:
        return RA._error(502, f"Publicação meteorológica indisponível ({type(exc).__name__}).")
