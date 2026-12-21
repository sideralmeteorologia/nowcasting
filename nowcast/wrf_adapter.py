"""Adaptador das publicações atuais (sideralmeteorologia/sideral-web) para o
contrato que as páginas do site já leem.

Os workflows WRF e NWP publicam em branches raw ``sideral-data-<produto>-latest``
com um ``manifest.json`` que mapeia o caminho lógico de cada arquivo para os
arquivos físicos (``assets/...``, possivelmente divididos em partes).

* WRF (CIM, CBR, METBR, TARC, Sudeste): quadros em ``.npz``. O adaptador gera
  ``metadata.json``, ``grid.json`` e ``frames/fNNN.json.gz`` no formato já usado
  pelas páginas (campos em camelCase, lat/lon em cada quadro).
* WRF Brasil 21 km: publica os JSON legados em ``wrf_publish/``; só há
  tradução de caminho.
* NWP global: os caminhos lógicos (``data/<modelo>/<região>/...``) já coincidem
  com as rotas antigas ``/api/data/global/nwp-data/...``.

As páginas continuam chamando ``/api/data/<fonte>/<branch>/<arquivo>``; nomes
antigos de branch são aceitos como apelidos para não quebrar caches.
"""
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import io
import json
import os
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path

import numpy as np
import requests

OWNER = "sideralmeteorologia"
REPO = "sideral-web"
RAW = f"https://raw.githubusercontent.com/{OWNER}/{REPO}"
USER_AGENT = "SideralMeteorologia-DataGateway/3.1"
MANIFEST_TTL = 60
PART_LIMIT = 200 * 1024 * 1024

# ----------------------------------------------------------------------------
# Produtos e apelidos
# ----------------------------------------------------------------------------
WRF_NPZ_PRODUCTS = {
    "cbr-wrf-4km-icon", "cbr-wrf-4km-wrf2-icon",
    "cim-wrf-4km-icon", "cim-wrf-4km-wrf2-icon",
    "cim-wrf-5km-icon", "cim-wrf-5km-wrf2-icon",
    "cim-wrf-8km-icon", "cim-wrf-8km-wrf2-icon",
    "cim-wrf-8km-wrf-icon", "cim-wrf-8km-wrf-ecmwf", "cim-wrf-8km-wrf-gfs",
    "metbr-wrf-4km-icon", "metbr-wrf-4km-wrf2-icon",
    "sudeste-wrf-4km-icon", "sudeste-wrf-4km-wrf2-icon",
    # Sudeste 4 km também roda nos ciclos 06Z, 12Z e 18Z (runners próprios).
    "sudeste-wrf-4km-06z-icon", "sudeste-wrf-4km-12z-icon", "sudeste-wrf-4km-18z-icon",
    "sudeste-wrf-5km-icon", "sudeste-wrf-5km-wrf2-icon",
    "tarc-wrf-3km-icon", "tarc-wrf-3km-wrf2-icon",
}
WRF_LEGACY_JSON_PRODUCTS = {"brasil-wrf-21km-wrf-icon", "brasil-wrf-21km-wrf-ecmwf"}

# Nomes de branch usados pelas páginas antes da migração -> produto atual.
LEGACY_ALIASES = {
    "cbr-wrf-json-data": "cbr-wrf-4km-icon", "cbr-json-data": "cbr-wrf-4km-icon",
    "cbr-wrf-4km-data": "cbr-wrf-4km-icon",
    "cbr-wrf2-json-data": "cbr-wrf-4km-wrf2-icon", "cbr-wrf-4km-2-data": "cbr-wrf-4km-wrf2-icon",
    # O antigo "cim-wrf-4km-data" é o CIM 5 km (dx = 5000 m).
    "cim-wrf-4km-data": "cim-wrf-5km-icon", "cim-wrf2-4km-data": "cim-wrf-5km-wrf2-icon",
    # O antigo "cim-wrf-3km-*" é o CIM 8 km.
    "cim-wrf-3km-icon-data": "cim-wrf-8km-icon",
    "cim-wrf-3km-ecmwf-data": "cim-wrf-8km-wrf-ecmwf",
    "cim-wrf-3km-gfs-data": "cim-wrf-8km-wrf-gfs",
    "metbr-json-data": "metbr-wrf-4km-icon", "metbr-wrf2-json-data": "metbr-wrf-4km-wrf2-icon",
    "tarc-wrf-json-data": "tarc-wrf-3km-icon", "tarc-wrf-3km-data": "tarc-wrf-3km-icon",
    "tarc-wrf2-json-data": "tarc-wrf-3km-wrf2-icon", "tarc-wrf-3km-2-data": "tarc-wrf-3km-wrf2-icon",
    "sideral-wrf-4km-sudeste-data": "sudeste-wrf-4km-icon",
    "sideral-wrf-4km-2-sudeste-data": "sudeste-wrf-4km-wrf2-icon",
    "sideral-wrf-5km-sudeste-data": "sudeste-wrf-5km-icon",
    "sideral-wrf-5km-2-sudeste-data": "sudeste-wrf-5km-wrf2-icon",
    "wrf-brasil-21km-icon-data": "brasil-wrf-21km-wrf-icon",
    "wrf-brasil-21km-ecmwf-data": "brasil-wrf-21km-wrf-ecmwf",
}
GLOBAL_ALIASES = {"nwp-data": "global-nwp"}

_TAG = re.compile(r"^sideral-data-([a-z0-9][a-z0-9-]{1,80})-latest$")


def product_for(source: str, branch: str) -> str | None:
    """Produto atual atendido por ``source/branch`` (ou None)."""
    if source == "sideral":
        if branch in LEGACY_ALIASES:
            return LEGACY_ALIASES[branch]
        match = _TAG.fullmatch(branch)
        if match and (match.group(1) in WRF_NPZ_PRODUCTS or match.group(1) in WRF_LEGACY_JSON_PRODUCTS):
            return match.group(1)
        return None
    if source == "global":
        if branch in GLOBAL_ALIASES:
            return GLOBAL_ALIASES[branch]
        match = _TAG.fullmatch(branch)
        if match and match.group(1) == "global-nwp":
            return "global-nwp"
    return None


class AdapterResult:
    __slots__ = ("status", "body", "content_type", "ttl")

    def __init__(self, status: int, body: bytes, content_type: str, ttl: int = 60):
        self.status, self.body, self.content_type, self.ttl = status, body, content_type, ttl


def _error(status: int, message: str) -> AdapterResult:
    return AdapterResult(status, json.dumps({"error": message}, ensure_ascii=False).encode("utf-8"),
                         "application/json", 0)


# ----------------------------------------------------------------------------
# Acesso ao raw (manifestos e arquivos lógicos)
# ----------------------------------------------------------------------------
_lock = threading.RLock()
_manifests: dict[str, tuple[float, dict]] = {}
_session = requests.Session()
_session.headers.update({"User-Agent": USER_AGENT, "Accept": "*/*"})
_slots = threading.BoundedSemaphore(6)


def _http_get(url: str, timeout=(8, 60)) -> bytes:
    with _slots:
        last = None
        for attempt in range(3):
            try:
                response = _session.get(url, timeout=timeout)
            except requests.RequestException as exc:
                last = exc
                time.sleep(1 + attempt)
                continue
            if response.status_code == 404:
                raise FileNotFoundError(url)
            if response.status_code in {429, 500, 502, 503, 504} and attempt < 2:
                time.sleep(1 + attempt)
                continue
            if response.status_code != 200:
                raise requests.RequestException(f"HTTP {response.status_code}")
            if len(response.content) > PART_LIMIT:
                raise requests.RequestException("arquivo grande demais")
            return response.content
        raise requests.RequestException(str(last or "falha de rede"))


def manifest(product: str) -> dict:
    now = time.monotonic()
    with _lock:
        hit = _manifests.get(product)
        if hit and hit[0] > now:
            return hit[1]
    data = json.loads(_http_get(f"{RAW}/sideral-data-{product}-latest/manifest.json"))
    index = {item["path"]: item for item in data.get("files", []) if isinstance(item, dict) and item.get("path")}
    data["_index"] = index
    with _lock:
        _manifests[product] = (now + MANIFEST_TTL, data)
    return data


def _part_url(product: str, part: dict) -> str:
    url = str(part.get("url") or "")
    if url.startswith(f"{RAW}/"):
        return url
    # Partes sem URL raw completa: monta pelo nome do arquivo na branch do produto.
    branch = part.get("rawBranch") or f"sideral-data-{product}-latest"
    return f"{RAW}/{branch}/assets/{part['name']}"


def logical_file(product: str, path: str) -> bytes:
    """Conteúdo do arquivo lógico ``path`` (partes concatenadas, sha256 conferido)."""
    entry = manifest(product)["_index"].get(path)
    if not entry:
        raise FileNotFoundError(path)
    key = f"{product}|{path}|{entry.get('sha256', '')}"
    cached = _disk_get(key)
    if cached is not None:
        return cached
    parts = sorted(entry.get("parts") or [], key=lambda p: int(p.get("part", 0)))
    if not parts:
        raise FileNotFoundError(path)
    body = b"".join(_http_get(_part_url(product, part)) for part in parts)
    digest = entry.get("sha256")
    if digest and hashlib.sha256(body).hexdigest() != digest:
        raise requests.RequestException("conteúdo não confere com o manifesto")
    _disk_put(key, body)
    return body


# ----------------------------------------------------------------------------
# Cache em disco (Render tem disco efêmero; evita reconverter quadros)
# ----------------------------------------------------------------------------
CACHE_DIR = Path(os.environ.get("SIDERAL_ADAPTER_CACHE", "/tmp/sideral-adapter-cache"))
CACHE_MAX_BYTES = int(os.environ.get("SIDERAL_ADAPTER_CACHE_BYTES", str(1500 * 1024 * 1024)))
_mem: OrderedDict[str, bytes] = OrderedDict()
_mem_bytes = 0
MEM_MAX_BYTES = 48 * 1024 * 1024


def _cache_path(key: str) -> Path:
    return CACHE_DIR / hashlib.sha256(key.encode("utf-8")).hexdigest()


def _disk_get(key: str) -> bytes | None:
    global _mem_bytes
    with _lock:
        if key in _mem:
            _mem.move_to_end(key)
            return _mem[key]
    path = _cache_path(key)
    try:
        data = path.read_bytes()
        os.utime(path, None)
        return data
    except OSError:
        return None


def _disk_put(key: str, data: bytes) -> None:
    global _mem_bytes
    if len(data) <= 8 * 1024 * 1024:
        with _lock:
            _mem[key] = data
            _mem_bytes += len(data)
            while _mem_bytes > MEM_MAX_BYTES and _mem:
                _, old = _mem.popitem(last=False)
                _mem_bytes -= len(old)
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _cache_path(key).with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(_cache_path(key))
        _trim_disk()
    except OSError:
        pass


def _trim_disk() -> None:
    try:
        files = [(p.stat().st_mtime, p.stat().st_size, p) for p in CACHE_DIR.iterdir() if p.is_file()]
    except OSError:
        return
    total = sum(size for _, size, _ in files)
    for _, size, path in sorted(files):
        if total <= CACHE_MAX_BYTES:
            break
        try:
            path.unlink()
            total -= size
        except OSError:
            pass


# Uma conversão por arquivo por vez (requisições simultâneas esperam a primeira).
_building: dict[str, threading.Lock] = {}


def _once(key: str, build):
    cached = _disk_get(key)
    if cached is not None:
        return cached
    with _lock:
        lock = _building.setdefault(key, threading.Lock())
    with lock:
        cached = _disk_get(key)
        if cached is not None:
            return cached
        data = build()
        _disk_put(key, data)
    with _lock:
        _building.pop(key, None)
    return data


# ----------------------------------------------------------------------------
# WRF .npz -> contrato das páginas
# ----------------------------------------------------------------------------
_SPECIAL_NAMES = {
    "reflectivity_native_dbz": "reflectivityDbz",
    "reflectivity_composite_dbz": "reflectivityCompositeDbz",
    "reflectivity_column_max_dbz": "reflectivityColumnMaxDbz",
    "q2_kgkg": "q2KgKg",
    "updraft_helicity_max_m2s2": "updraftHelicityMaxM2s2",
    "graupel_column_max_kgm2": "graupelColumnMaxKgM2",
    "hail_diameter_lowest_level_max_m": "hailDiameterLowestLevelMaxM",
    "hail_diameter_column_max_m": "hailDiameterColumnMaxM",
    "wind10m_max_ms": "wind10mMaxMs",
}
# Diagnósticos "severe_*" repetidos com outro nome no mesmo quadro.
_SEVERE_DUPLICATES = {
    "severe_dewpoint2m", "severe_wind10mMax", "severe_updraftHelicityMax", "severe_updraftVelocityMax",
    "severe_downdraftVelocityMax", "severe_hourlyMeanVerticalVelocity", "severe_graupelColumnMax",
    "severe_hailDiameterLowestLevelMax", "severe_hailDiameterColumnMax", "severe_reflectivityColumnMax",
}


def camel(name: str) -> str:
    if name in _SPECIAL_NAMES:
        return _SPECIAL_NAMES[name]
    if name.startswith("severe_"):
        return name[len("severe_"):]
    head, *rest = name.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def _decimals(values: np.ndarray) -> int:
    finite = np.abs(values[np.isfinite(values)])
    if not finite.size:
        return 1
    peak = float(np.percentile(finite, 99)) or float(finite.max()) or 1.0
    # 3 algarismos significativos no percentil 99 (ex.: dBZ 0,1; hPa 0,1; kg/kg 0,0001).
    return int(np.clip(2 - np.floor(np.log10(peak)), 1, 8))


def _json_array(values: np.ndarray, decimals: int | None = None) -> str:
    values = np.asarray(values, dtype=np.float64).ravel()
    values = np.where(np.isfinite(values) & (np.abs(values) < 1e19), values, np.nan)
    d = _decimals(values) if decimals is None else decimals
    text = json.dumps(np.round(values, d).tolist(), allow_nan=True, separators=(",", ":"))
    return text.replace("NaN", "null")


def _iso(value: str) -> str:
    text = str(value).replace("_", "T")
    if len(text) == 19:
        text += "Z"
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m-%dT%H:%M:%SZ")


def _source_key(meta: dict, product: str) -> str:
    text = str(meta.get("sourceModel") or "").lower()
    for key in ("icon", "ecmwf", "gfs"):
        if key in text or product.endswith(key):
            return key
    return "icon"


def _wrf_meta(product: str) -> tuple[dict, list[dict]]:
    raw = json.loads(logical_file(product, "metadata.json"))
    frames = [f for f in raw.get("frames") or [] if isinstance(f, dict) and f.get("product")]
    if not frames:
        raise FileNotFoundError("metadata sem quadros")
    init = _iso(raw.get("initTime") or frames[0].get("time"))
    init_dt = dt.datetime.fromisoformat(init.replace("Z", "+00:00"))
    out = []
    for frame in frames:
        valid = _iso(frame.get("time"))
        hour = int(round((dt.datetime.fromisoformat(valid.replace("Z", "+00:00")) - init_dt).total_seconds() / 3600))
        if hour < 0:
            continue
        out.append({**frame, "_valid": valid, "_hour": hour})
    out.sort(key=lambda f: f["_hour"])
    raw["_init"] = init
    return raw, out


# Campos derivados que as páginas antigas usam com outro nome/unidade.
def _aliases(fields: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    extra = {}
    pick = lambda *names: next((fields[n] for n in names if n in fields), None)
    pairs = {
        "reflectivity": pick("reflectivityCompositeDbz", "reflectivityDbz"),
        "precipitation": pick("rainTotalMm"),
        "temperature": pick("t2C"), "humidity": pick("rh2Pct"),
        "windDirection": pick("wind10DirDeg"),
        "slpHpa": pick("mslp"), "seaLevelPressure": pick("mslp"), "surfacePressure": pick("psfcHpa"),
        "mucape": pick("mucapeWrf2"), "bulkShear": pick("bulkShear06"), "waterVapor": pick("pwat"),
        "dewpoint2m": pick("td2C", "dewpoint2m"), "lcl": pick("lclHeight"),
    }
    for name, value in pairs.items():
        if value is not None and name not in fields:
            extra[name] = value
    wind = pick("wind10Ms")
    if wind is not None and "windSpeed" not in fields:
        extra["windSpeed"] = wind * 3.6
    return extra


def _npz_fields(product: str, frame: dict) -> tuple[dict[str, np.ndarray], tuple[int, int]]:
    data = np.load(io.BytesIO(logical_file(product, frame["product"])), allow_pickle=False)
    lat = np.asarray(data["lat"], dtype=np.float64)
    ny, nx = lat.shape
    fields: dict[str, np.ndarray] = {}
    for key in data.files:
        if key in _SEVERE_DUPLICATES:
            continue
        values = np.asarray(data[key], dtype=np.float64)
        if values.shape != (ny, nx) or not np.isfinite(values).any():
            continue
        name = camel(key)
        if name in fields and not key.startswith("severe_"):
            continue
        fields[name] = values.ravel()
    fields.update(_aliases(fields))
    return fields, (nx, ny)


def wrf_metadata(product: str) -> bytes:
    meta, frames = _wrf_meta(product)
    nx = ny = None
    shape = frames[0].get("shape") or []
    if len(shape) == 2:
        ny, nx = int(shape[0]), int(shape[1])
    grid = frames[0].get("grid") or {}
    names = sorted({camel(v) for f in frames for v in (f.get("variables") or [])
                    if v not in {"lat", "lon"} and v not in _SEVERE_DUPLICATES and not v.startswith("hodo_")})
    names += [a for a in ("reflectivity", "precipitation", "temperature", "humidity", "windSpeed", "windDirection",
                          "mucape", "bulkShear", "waterVapor", "slpHpa", "seaLevelPressure", "surfacePressure",
                          "dewpoint2m", "lcl") if a not in names]
    domain = meta.get("domain") if isinstance(meta.get("domain"), dict) else {}
    bbox = domain.get("displayBoundingBox") or domain.get("viewport") or None
    if not bbox and isinstance(domain.get("approxLon"), list) and isinstance(domain.get("approxLat"), list):
        (west, east), (south, north) = domain["approxLon"][:2], domain["approxLat"][:2]
        bbox = {"west": west, "east": east, "south": south, "north": north}
    out_frames = []
    for index, frame in enumerate(frames):
        name = f"frames/f{frame['_hour']:03d}.json.gz"
        out_frames.append({
            "index": index, "file": name, "dataFile": name, "assetName": name,
            "forecastHour": frame["_hour"], "time": frame["_valid"], "validTime": frame["_valid"],
            "grid": {"nx": nx, "ny": ny}, "availableVariables": names,
            "hodograph": _frame_has_hodograph(frame),
        })
    hours = [f["forecastHour"] for f in out_frames]
    hodo_hours = [f["forecastHour"] for f in out_frames if f["hodograph"]]
    if not hodo_hours and _has_vertical_f000(product) and 0 in hours:
        hodo_hours = [0]   # rodadas antigas: só F000, a partir do perfil vertical publicado
    result = {
        "status": True,
        "productId": product,
        "model": meta.get("model"), "modelKey": meta.get("modelKey"), "modelVariant": meta.get("modelVariant"),
        "sourceModel": meta.get("sourceModel"), "source": _source_key(meta, product),
        "resolutionKm": meta.get("resolutionKm"),
        "initTime": meta["_init"], "generatedAt": manifest(product).get("publishedAt"),
        "temporalResolutionMinutes": meta.get("temporalResolutionMinutes") or 60,
        "forecastHours": [min(hours), max(hours)], "frameCount": len(out_frames),
        "grid": {"nx": nx, "ny": ny},
        "wrfGridConfig": {"gridX": nx, "gridY": ny, "dxMeters": grid.get("dx_m"), "dyMeters": grid.get("dy_m")},
        "nativeGrid": True, "reflectivitySource": "REFL_10CM_NATIVE",
        "displayBoundingBox": bbox, "domain": bbox,
        "fields": names, "availableVariables": names,
        "frames": out_frames, "availableFrames": out_frames,
        "hodographHours": hodo_hours,
        "publicationStatus": "complete",
    }
    return json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def wrf_grid(product: str) -> bytes:
    _, frames = _wrf_meta(product)
    data = np.load(io.BytesIO(logical_file(product, frames[0]["product"])), allow_pickle=False)
    ny, nx = data["lat"].shape
    body = ('{"grid":{"nx":%d,"ny":%d},"nx":%d,"ny":%d,"fields":{"lat":%s,"lon":%s}}'
            % (nx, ny, nx, ny, _json_array(data["lat"], 4), _json_array(data["lon"], 4)))
    return body.encode("utf-8")


# Campos sempre enviados num quadro filtrado: coordenadas e vento (barbelas).
FRAME_BASE_FIELDS = ("lat", "lon", "reflectivity", "u10Ms", "v10Ms", "wind10Ms", "wind10DirDeg", "windSpeed", "windDirection")


def parse_fields(raw) -> tuple[str, ...] | None:
    """``?fields=a,b`` -> nomes válidos (ou None = quadro completo)."""
    if not raw:
        return None
    names = sorted({n.strip() for n in str(raw).split(",") if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", n.strip())})
    return tuple(names[:24]) or None


# Nome usado pelas páginas -> campos de origem que algumas delas leem direto
# (ex.: o CIM monta "precipitation" a partir de rainTotalMm/raincMm/rainncMm).
ALIAS_SOURCES = {
    "reflectivity": ("reflectivityCompositeDbz", "reflectivityDbz"),
    "precipitation": ("rainTotalMm", "raincMm", "rainncMm", "rainshMm"),
    "temperature": ("t2C",), "humidity": ("rh2Pct",), "dewpoint2m": ("td2C",),
    "windSpeed": ("wind10Ms",), "windDirection": ("wind10DirDeg",),
    "slpHpa": ("mslp",), "seaLevelPressure": ("mslp", "slpHpa"), "surfacePressure": ("psfcHpa",),
    "mucape": ("mucapeWrf2",), "bulkShear": ("bulkShear06",), "waterVapor": ("pwat",), "lcl": ("lclHeight",),
}


def _select_fields(fields: dict[str, np.ndarray], wanted: tuple[str, ...] | None) -> dict[str, np.ndarray]:
    # Um nome desconhecido devolve o quadro completo: a página nunca fica sem o campo que pediu.
    if not wanted or any(name not in fields for name in wanted):
        return fields
    keep = set(FRAME_BASE_FIELDS) | set(wanted)
    for alias, sources in ALIAS_SOURCES.items():
        if alias in keep or any(src in keep for src in sources):
            keep.add(alias)
            keep.update(sources)
    return {name: values for name, values in fields.items() if name in keep}


def _prefetch(product: str, frames: list[dict], hour: int, ahead: int = 2) -> None:
    """Baixa em segundo plano os .npz dos próximos horários (animação e GIF)."""
    upcoming = [f for f in frames if hour < f["_hour"]][:ahead]
    if not upcoming:
        return

    def run() -> None:
        for frame in upcoming:
            try:
                logical_file(product, frame["product"])
            except Exception:  # noqa: BLE001 - aquecimento opcional
                return
    threading.Thread(target=run, daemon=True, name=f"prefetch-{product}-{hour}").start()


def wrf_frame(product: str, hour: int, wanted: tuple[str, ...] | None = None) -> bytes:
    meta, frames = _wrf_meta(product)
    frame = next((f for f in frames if f["_hour"] == hour), None)
    if frame is None:
        raise FileNotFoundError(f"F{hour:03d}")
    _prefetch(product, frames, hour)

    def build() -> bytes:
        fields, (nx, ny) = _npz_fields(product, frame)
        fields = _select_fields(fields, wanted)
        head = {
            "model": _source_key(meta, product), "modelName": meta.get("model"), "productId": product,
            "resolutionKm": meta.get("resolutionKm"), "reflectivitySource": "REFL_10CM_NATIVE", "nativeGrid": True,
            "gridX": nx, "gridY": ny, "forecastHour": hour, "initTime": meta["_init"], "validTime": frame["_valid"],
        }
        # Comprime campo a campo: a memória fica no tamanho de um campo, não do quadro inteiro.
        out = io.BytesIO()
        with gzip.GzipFile(fileobj=out, mode="wb", compresslevel=5, mtime=0) as gz:
            gz.write((json.dumps(head, ensure_ascii=False, separators=(",", ":"))[:-1] + ',"fields":{').encode("utf-8"))
            for index, name in enumerate(list(fields)):
                values = fields.pop(name)
                gz.write(((',' if index else '') + f'"{name}":' + _json_array(values, 3 if name in {"lat", "lon"} else None)).encode("utf-8"))
            gz.write(b"}}")
        return out.getvalue()

    key = (f"wrf-frame|{product}|{frame['product']}|{manifest(product)['_index'][frame['product']].get('sha256', '')}"
           f"|{','.join(wanted) if wanted else '*'}|v5")
    return _once(key, build)


# ----------------------------------------------------------------------------
# Quadro binário compacto (frames/fNNN.bin): ~3x menor que o JSON e sem parse.
#   gzip( b"SDB1" | u32 tamanho do cabeçalho | cabeçalho JSON | blocos )
#   Cada campo: valores inteiros (valor * 10^decimais); 1ª coluna em int32 e o
#   resto como diferença para o vizinho da esquerda (int16 ou int32); máscara de
#   NaN em bits quando houver. O navegador refaz os campos derivados de vento e
#   os nomes alternativos (aliases), que não viajam.
# ----------------------------------------------------------------------------
BIN_BASE_FIELDS = ("lat", "lon", "reflectivity", "u10Ms", "v10Ms")
BIN_DERIVED = {"wind10Ms", "wind10DirDeg", "windSpeed", "windDirection"}


def _bin_field(values: np.ndarray, ny: int, nx: int, decimals: int) -> tuple[dict, bytes]:
    v = np.asarray(values, dtype=np.float64).reshape(ny, nx)
    nan = ~np.isfinite(v) | (np.abs(v) >= 1e19)
    q = np.where(nan, 0, np.round(np.where(nan, 0, v) * 10.0 ** decimals)).astype(np.int64)
    first = q[:, 0].astype("<i4")
    delta = np.diff(q, axis=1)
    small = bool(delta.size == 0 or np.abs(delta).max() < 32767)
    body = first.tobytes() + (delta.astype("<i2") if small else delta.astype("<i4")).tobytes()
    mask = np.packbits(nan.ravel()).tobytes() if nan.any() else b""
    return {"decimals": decimals, "delta": "i2" if small else "i4", "nanBytes": len(mask), "bytes": len(body)}, mask + body


def wrf_frame_binary(product: str, hour: int, wanted: tuple[str, ...] | None = None) -> bytes:
    meta, frames = _wrf_meta(product)
    frame = next((f for f in frames if f["_hour"] == hour), None)
    if frame is None:
        raise FileNotFoundError(f"F{hour:03d}")
    _prefetch(product, frames, hour)

    def build() -> bytes:
        fields, (nx, ny) = _npz_fields(product, frame)
        selected = _select_fields(fields, wanted) if wanted else fields
        names = [n for n in selected if n not in BIN_DERIVED]
        for base in BIN_BASE_FIELDS:
            if base in fields and base not in names:
                names.append(base)
        # Um campo por grupo de alias: o navegador recria os outros nomes.
        seen = set()
        unique = []
        for name in names:
            key = id(fields[name])
            if key in seen:
                continue
            seen.add(key); unique.append(name)
        header = {
            "schema": "sideral-frame-bin-v1", "model": _source_key(meta, product), "modelName": meta.get("model"),
            "productId": product, "resolutionKm": meta.get("resolutionKm"), "reflectivitySource": "REFL_10CM_NATIVE",
            "nativeGrid": True, "gridX": nx, "gridY": ny, "forecastHour": hour, "initTime": meta["_init"],
            "validTime": frame["_valid"], "fields": [],
            "aliases": {name: next((o for o in unique if fields[o] is fields[name]), None)
                        for name in names if name not in unique},
        }
        blocks = []
        for name in unique:
            decimals = 3 if name in {"lat", "lon"} else _decimals(np.asarray(fields[name], dtype=np.float64))
            info, blob = _bin_field(fields[name], ny, nx, decimals)
            header["fields"].append({"name": name, **info})
            blocks.append(blob)
        head = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        raw = b"SDB1" + len(head).to_bytes(4, "little") + head + b"".join(blocks)
        return gzip.compress(raw, compresslevel=6, mtime=0)

    key = (f"wrf-bin|{product}|{frame['product']}|{manifest(product)['_index'][frame['product']].get('sha256', '')}"
           f"|{','.join(wanted) if wanted else '*'}|v1")
    return _once(key, build)


# ----------------------------------------------------------------------------
# Modelos globais: F###.bin com só as variáveis pedidas (?sel=short|tipo|nível,...)
# O JSON publicado tem 12-34 MB descompactado; aqui ele é varrido como texto,
# sem montar o objeto inteiro, e só os campos pedidos viram números.
# ----------------------------------------------------------------------------
_GLOBAL_BIN = re.compile(r"^(data/[a-z0-9_]+/[a-z0-9_]+/F\d{3}(?:-part\d+)?)\.bin$")
_DECODER = json.JSONDecoder()


def parse_selection(raw) -> set[tuple[str, str, str]] | None:
    if not raw:
        return None
    out = set()
    for token in str(raw).split(",")[:40]:
        parts = token.split("|")
        if len(parts) == 3 and all(re.fullmatch(r"[A-Za-z0-9_.\-]{1,40}", p) for p in parts):
            out.add((parts[0], parts[1], parts[2]))
    return out or None


def _array_span(text: bytes, start: int) -> tuple[int, int]:
    """(início, fim) do array numérico que começa em text[start] == '['."""
    end = text.index(b"]", start)
    return start, end


def _numbers(text: bytes) -> np.ndarray:
    return np.fromstring(text.replace(b"null", b"nan").decode("ascii"), dtype=np.float64, sep=",") if text.strip() else np.zeros(0)


def _bin_flat(values: np.ndarray, decimals: int) -> tuple[dict, bytes]:
    v = np.asarray(values, dtype=np.float64)
    nan = ~np.isfinite(v) | (np.abs(v) >= 1e19)
    q = np.where(nan, 0, np.round(np.where(nan, 0, v) * 10.0 ** decimals)).astype(np.int64)
    first = q[:1].astype("<i4")
    delta = np.diff(q)
    small = bool(delta.size == 0 or np.abs(delta).max() < 32767)
    body = first.tobytes() + (delta.astype("<i2") if small else delta.astype("<i4")).tobytes()
    mask = np.packbits(nan).tobytes() if nan.any() else b""
    return {"decimals": decimals, "delta": "i2" if small else "i4", "nanBytes": len(mask), "bytes": len(body), "count": int(v.size)}, mask + body


def _strip_values(obj_text: bytes, key: bytes, span: tuple[int, int]) -> dict:
    """Metadados de um objeto JSON sem o array grande (troca o array por [])."""
    small = obj_text[:span[0]] + b"[]" + obj_text[span[1] + 1:]
    return json.loads(small)


def global_frame_binary(json_path: str, selection: set[tuple[str, str, str]] | None) -> bytes:
    entry = manifest("global-nwp")["_index"].get(json_path)
    if not entry:
        raise FileNotFoundError(json_path)

    def build() -> bytes:
        text = gzip.decompress(logical_file("global-nwp", json_path))
        head = {"schema": "sideral-nwp-bin-v1", "metadata": None, "grids": {}, "fields": []}
        blocks = []
        at = text.find(b'"metadata"')
        if at >= 0:
            colon = text.index(b":", at)
            head["metadata"] = _DECODER.raw_decode(text[colon + 1: colon + 1 + 200000].decode("utf-8", "ignore").lstrip())[0]
        fields_at = text.find(b'"fields"')
        grids_at = text.find(b'"grids"')
        if fields_at < 0 or grids_at < 0:
            raise ValueError("formato NWP inesperado")

        wanted_grids = set()
        # Campos: cada objeto tem "values":[...]
        pos = fields_at
        while True:
            vk = text.find(b'"values"', pos)
            if vk < 0:
                break
            obj_start = text.rfind(b"{", fields_at, vk)
            arr_start = text.index(b"[", vk)
            span = _array_span(text, arr_start)
            obj_end = text.index(b"}", span[1])
            meta = _strip_values(text[obj_start:obj_end + 1], b"values", (span[0] - obj_start, span[1] - obj_start))
            pos = obj_end + 1
            key = (str(meta.get("short_name")), str(meta.get("level_type")), str(meta.get("level")))
            always = key[0] in {"10u", "10v"}
            if selection is not None and key not in selection and not always:
                continue
            values = _numbers(text[span[0] + 1:span[1]])
            finite = values[np.isfinite(values)]
            peak = float(np.percentile(np.abs(finite), 99)) if finite.size else 1.0
            decimals = int(np.clip(3 - np.floor(np.log10(peak or 1.0)), 1, 8))
            info, blob = _bin_flat(values, decimals)
            meta.pop("values", None)
            head["fields"].append({**meta, "__enc": info})
            blocks.append(blob)
            wanted_grids.add(meta.get("grid_id"))

        # Grades: só as usadas pelos campos enviados.
        gpos = grids_at
        grid_blocks = []
        while True:
            lk = text.find(b'"latitudes"', gpos, fields_at if fields_at > grids_at else len(text))
            if lk < 0:
                break
            obj_start = text.rfind(b"{", grids_at, lk)
            id_end = text.rfind(b'":', grids_at, obj_start)
            id_start = text.rfind(b'"', grids_at, id_end)
            grid_id = text[id_start + 1:id_end].decode()
            la = _array_span(text, text.index(b"[", lk))
            lo_key = text.index(b'"longitudes"', la[1])
            lo = _array_span(text, text.index(b"[", lo_key))
            obj_end = text.index(b"}", lo[1])
            gpos = obj_end + 1
            if grid_id not in wanted_grids:
                continue
            small = text[obj_start:la[0]] + b"[]" + text[la[1] + 1:lo[0]] + b"[]" + text[lo[1] + 1:obj_end + 1]
            gmeta = json.loads(small)
            enc = {}
            for name, span in (("latitudes", la), ("longitudes", lo)):
                info, blob = _bin_flat(_numbers(text[span[0] + 1:span[1]]), 4)
                enc[name] = info
                grid_blocks.append(blob)
            gmeta["__enc"] = enc
            head["grids"][grid_id] = gmeta
        head_bytes = json.dumps(head, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        raw = b"SDB2" + len(head_bytes).to_bytes(4, "little") + head_bytes + b"".join(grid_blocks) + b"".join(blocks)
        return gzip.compress(raw, compresslevel=6, mtime=0)

    sel_key = ",".join("|".join(t) for t in sorted(selection)) if selection else "*"
    return _once(f"nwp-bin|{json_path}|{entry.get('sha256', '')}|{sel_key}|v1", build)


# ----------------------------------------------------------------------------
# Hodógrafas 0-9 km (chaves hodo_* do .npz; rodadas antigas: F000 do perfil vertical)
# ----------------------------------------------------------------------------
HODO_HEIGHTS_M = [0.0, 500.0, 1000.0, 1500.0, 2000.0, 3000.0, 4000.0, 5000.0, 6000.0, 7000.0, 8000.0, 9000.0]
HODO_BUNKERS_M = [0.0] + [float(h) for h in range(250, 6001, 250)]


def _frame_has_hodograph(frame: dict) -> bool:
    return bool(frame.get("hodograph")) or "hodo_u_ms" in (frame.get("variables") or [])


def _has_vertical_f000(product: str) -> bool:
    try:
        return "vertical-f000.npz" in manifest(product)["_index"]
    except Exception:  # noqa: BLE001
        return False


def _interp_heights(z: np.ndarray, values: np.ndarray, targets: list[float]) -> np.ndarray:
    """Interpolação linear em altura AGL, coluna a coluna (z crescente com o índice)."""
    out = np.full((len(targets),) + z.shape[1:], np.nan)
    for k in range(z.shape[0] - 1):
        z0, z1, v0, v1 = z[k], z[k + 1], values[k], values[k + 1]
        ok = np.isfinite(z0) & np.isfinite(z1) & np.isfinite(v0) & np.isfinite(v1) & (np.abs(z1 - z0) > 1e-9)
        for i, t in enumerate(targets):
            hit = ok & ((t - z0) * (t - z1) <= 0) & ~np.isfinite(out[i])
            frac = np.divide(t - z0, z1 - z0, out=np.zeros_like(z0), where=ok)
            out[i] = np.where(hit, v0 + frac * (v1 - v0), out[i])
    return out


def _bunkers_cyclonic(lat, u, v, hs):
    hs = np.asarray(hs)
    with np.errstate(invalid="ignore"):
        um, vm = np.nanmean(u[hs <= 6000], 0), np.nanmean(v[hs <= 6000], 0)
        ul, vl = np.nanmean(u[hs <= 500], 0), np.nanmean(v[hs <= 500], 0)
        uh, vh = np.nanmean(u[hs >= 5500], 0), np.nanmean(v[hs >= 5500], 0)
    du, dv = uh - ul, vh - vl
    mag = np.hypot(du, dv)
    sign = np.where(lat < 0, -1, 1)
    ok = np.isfinite(mag) & (mag > 1e-6)
    su = np.where(ok, um + sign * 7.5 * np.divide(dv, mag, out=np.zeros_like(mag), where=ok), np.nan)
    sv = np.where(ok, vm - sign * 7.5 * np.divide(du, mag, out=np.zeros_like(mag), where=ok), np.nan)
    return su, sv


def _hodo_from_vertical(product: str) -> dict[str, np.ndarray]:
    d = np.load(io.BytesIO(logical_file(product, "vertical-f000.npz")), allow_pickle=False)
    ny, nx = d["latitude"].shape
    stride = max(1, int(round(40.0 / float(manifest(product).get("resolutionKm") or 4))))
    r = np.arange(stride // 2, ny, stride)
    c = np.arange(stride // 2, nx, stride)
    p2 = lambda a: np.asarray(a, dtype=np.float64)[np.ix_(r, c)]
    p3 = lambda a: np.asarray(a, dtype=np.float64)[:, r][:, :, c]
    z, u, v = p3(d["height_agl_m"]), p3(d["u_ms"]), p3(d["v_ms"])
    u10, v10, lat = p2(d["u10_ms"]), p2(d["v10_ms"]), p2(d["latitude"])
    up = np.concatenate([u10[None], _interp_heights(z, u, HODO_HEIGHTS_M[1:])])
    vp = np.concatenate([v10[None], _interp_heights(z, v, HODO_HEIGHTS_M[1:])])
    ub = np.concatenate([u10[None], _interp_heights(z, u, HODO_BUNKERS_M[1:])])
    vb = np.concatenate([v10[None], _interp_heights(z, v, HODO_BUNKERS_M[1:])])
    su, sv = _bunkers_cyclonic(lat, ub, vb, HODO_BUNKERS_M)
    return {"hodo_heights_m": np.asarray(HODO_HEIGHTS_M), "hodo_lat": lat, "hodo_lon": p2(d["longitude"]),
            "hodo_u_ms": up, "hodo_v_ms": vp, "hodo_storm_u_ms": su, "hodo_storm_v_ms": sv}


def _nested(values: np.ndarray, decimals: int) -> list:
    arr = np.round(np.asarray(values, dtype=np.float64), decimals)
    return np.where(np.isfinite(arr), arr, np.nan).tolist()


def hodograph_frame(product: str, hour: int) -> bytes:
    meta, frames = _wrf_meta(product)
    frame = next((f for f in frames if f["_hour"] == hour), None)
    if frame is None:
        raise FileNotFoundError(f"F{hour:03d}")

    def build() -> bytes:
        data = None
        if _frame_has_hodograph(frame):
            npz = np.load(io.BytesIO(logical_file(product, frame["product"])), allow_pickle=False)
            if "hodo_u_ms" in npz.files:
                data = {k: npz[k] for k in npz.files if k.startswith("hodo_")}
        source = "wrfout"
        if data is None:
            if hour != 0 or not _has_vertical_f000(product):
                raise FileNotFoundError(f"hodógrafa F{hour:03d}")
            data, source = _hodo_from_vertical(product), "vertical-f000"
        body = {
            "schema": "sideral-hodograph-v1", "productId": product, "model": meta.get("model"),
            "initTime": meta["_init"], "validTime": frame["_valid"], "forecastHour": hour, "source": source,
            "units": "m/s", "reference": "earth-relative",
            "stormMotion": "Bunkers ciclônico (LM no Hemisfério Sul), 0-6 km",
            "heightsM": [float(h) for h in data["hodo_heights_m"]],
            "lat": _nested(data["hodo_lat"], 4), "lon": _nested(data["hodo_lon"], 4),
            "u": _nested(data["hodo_u_ms"], 1), "v": _nested(data["hodo_v_ms"], 1),
            "stormU": _nested(data["hodo_storm_u_ms"], 1), "stormV": _nested(data["hodo_storm_v_ms"], 1),
        }
        return json.dumps(body, ensure_ascii=False, separators=(",", ":")).replace("NaN", "null").encode("utf-8")

    key = f"hodo|{product}|{frame['product']}|{manifest(product)['_index'].get(frame['product'], {}).get('sha256', '')}|v1"
    return _once(key, build)


_FRAME = re.compile(r"^frames/f(\d{3})\.json(?:\.gz)?$")
_HODO = re.compile(r"^hodographs/f(\d{3})\.json$")
_FRAME_BIN = re.compile(r"^frames/f(\d{3})\.bin$")


def fetch(source: str, branch: str, path: str, fields=None, sel=None) -> AdapterResult | None:
    """Resposta adaptada para ``/api/data/<source>/<branch>/<path>`` ou None."""
    from . import multimodels_adapter
    if multimodels_adapter.handles(source, branch):
        return multimodels_adapter.fetch(path)
    product = product_for(source, branch)
    if not product:
        return None
    try:
        if product == "global-nwp":
            match = _GLOBAL_BIN.fullmatch(path)
            if match:
                return AdapterResult(200, global_frame_binary(match.group(1) + ".json.gz", parse_selection(sel)),
                                     "application/gzip", 600)
            body = logical_file(product, path)
            if path.endswith("/manifest.json"):
                body = _strip_relative_urls(body)
            return AdapterResult(200, body, _content_type(path), 20 if path.endswith("manifest.json") else 300)
        if product in WRF_LEGACY_JSON_PRODUCTS:
            index = manifest(product)["_index"]
            logical = path if path in index else f"wrf_publish/{path}"
            body = logical_file(product, logical)
            return AdapterResult(200, body, _content_type(path), 20 if path.endswith(".json") else 300)
        if path in {"metadata.json", "manifest.json"}:
            return AdapterResult(200, wrf_metadata(product), "application/json", 20)
        if path == "grid.json":
            return AdapterResult(200, _once(f"wrf-grid|{product}|{manifest(product).get('publishedAt')}", lambda: wrf_grid(product)),
                                 "application/json", 600)
        match = _FRAME_BIN.fullmatch(path)
        if match:
            return AdapterResult(200, wrf_frame_binary(product, int(match.group(1)), parse_fields(fields)), "application/gzip", 600)
        match = _HODO.fullmatch(path)
        if match:
            return AdapterResult(200, hodograph_frame(product, int(match.group(1))), "application/json", 600)
        match = _FRAME.fullmatch(path)
        if match:
            return AdapterResult(200, wrf_frame(product, int(match.group(1)), parse_fields(fields)), "application/gzip", 600)
        # Demais arquivos lógicos do produto (variable_catalog.json, etc.).
        body = logical_file(product, path)
        return AdapterResult(200, body, _content_type(path), 300)
    except FileNotFoundError:
        return _error(404, "Arquivo meteorológico não publicado.")
    except (requests.RequestException, ValueError, KeyError, OSError) as exc:
        return _error(502, f"Publicação meteorológica indisponível ({type(exc).__name__}).")


_URL_KEYS = {"download_urls", "download_url", "file_urls", "download_base_url"}


def _strip_relative_urls(body: bytes) -> bytes:
    """Os manifestos NWP trazem URLs relativas à raiz da publicação; a página
    deve montar ``<base>/<arquivo>`` pela própria rota /api/data."""
    data = json.loads(body)

    def clean(value):
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items() if k not in _URL_KEYS}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return value
    return json.dumps(clean(data), ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _content_type(path: str) -> str:
    if path.endswith(".gz"):
        return "application/gzip"
    if path.endswith(".json"):
        return "application/json"
    if path.endswith(".png"):
        return "image/png"
    return "application/octet-stream"
