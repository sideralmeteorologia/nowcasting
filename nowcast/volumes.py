"""Volumes de radar do INPE: refletividade em 15 alturas (2 a 16 km), para o mapa e o 3D do site.

Fonte: coleção pública ``br-weather-radar-cappi-1`` do catálogo STAC do INPE (CC BY 4.0). São CAPPIs
já interpolados pelo INPE numa grade de 1 km, não as varreduras por elevação do radar; por isso não
há vento nem detalhe abaixo de 2 km.

Publica na release ``nowcast-radar``:
  vol_<AAAAMMDDHHMM>_<versão>.bin   planos zlib de várias varreduras, um atrás do outro
  volumes.json.gz                   índice: {"updated", "niveis", "planos", "radares", "scans"}
    scan: r (radar), t (segundos UTC), f (arquivo), o (início), n (tamanho de cada plano),
          max (dBZ), cel [[lat, lon, dBZ, topo de 18 dBZ em km, topo de 45 dBZ em km], ...]
Planos, nesta ordem: as 15 alturas, máxima na coluna, topo de 18 dBZ, topo de 45 dBZ e VIL.
Cada plano é uint8 [500, 500], linha 0 = norte, cada linha em diferença (módulo 256); 0 = sem eco e
valor = (código - 1) * passo, com o passo em ``planos``.
"""
from __future__ import annotations

import gzip
import json
import multiprocessing
import re
import threading
import time
import zlib
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone

import numpy as np
import requests

STAC = "https://data.inpe.br/bdc/stac/v1/collections/br-weather-radar-cappi-1/items"
HREF = re.compile(r"^https://data\.inpe\.br/bdc/data/br-weather-radar-cappi/[a-z]+/[a-z0-9]+/cappi/cappi15l/[\w./-]+\.nc$")
INDEX = "volumes.json.gz"
ASSET = re.compile(r"^vol_\d{12}_\d{9,11}\.bin$")
HORAS = 3
CADA = 60
MIN_DBZ = 5.0
WEAK = 15.0
LEVELS = list(range(2, 17))
PLANES = [[f"z{h:02d}", .5] for h in LEVELS] + [["max", .5], ["t18", .1], ["t45", .1], ["vil", .5]]
UA = {"User-Agent": "SideralMeteorologia/1.0 (+https://sideralmeteorologia.com.br)"}
NOMES = {
    "maceio": "Maceió", "petrolina": "Petrolina", "santatereza": "Santa Teresa", "saofrancisco": "São Francisco",
    "cangucu": "Canguçu", "gama": "Gama", "morroigreja": "Morro da Igreja", "picocouto": "Pico do Couto",
    "saoroque": "São Roque", "macae": "Macaé", "guaratiba": "Guaratiba", "chapeco": "Chapecó", "lontras": "Lontras", "ararangua": "Araranguá",
    "natal": "Natal", "salvador": "Salvador", "almenara": "Almenara", "jaraguari": "Jaraguari",
    "santiago": "Santiago", "quixeramobim": "Quixeramobim", "fortaleza": "Fortaleza", "recife": "Recife",
}
REDES = {"cemaden": "CEMADEN", "decea": "DECEA", "sdcsc": "Defesa Civil SC", "inea": "INEA", "funceme": "FUNCEME", "apac": "APAC", "sipam": "CENSIPAM", "inpe": "INPE"}


# ------------------------------------------------------------------ leitura e limpeza
def read_nc(payload: bytes) -> tuple[np.ndarray, list[float]]:
    """NetCDF -> (dBZ [altura, lat, lon] com NaN onde não há eco, [oeste, sul, leste, norte])."""
    import netCDF4

    ds = netCDF4.Dataset("volume", memory=payload)
    try:
        var = ds["dbz"]
        z = np.ma.filled(var[:].astype(np.float32), np.nan).squeeze()
        lat, lon = np.asarray(ds["lat"][:], float), np.asarray(ds["lon"][:], float)
        names = [d for d in var.dimensions if d != "time"]
    finally:
        ds.close()
    if names != ["sfc", "lat", "lon"] or z.shape != (len(LEVELS), len(lat), len(lon)) or min(len(lat), len(lon)) < 50:
        raise ValueError(f"grade inesperada: {names} {z.shape}")
    for c in (lat, lon):
        d = np.diff(c)
        if not (np.isfinite(c).all() and .003 < abs(d.mean()) < .03 and np.allclose(d, d.mean(), rtol=.02)):
            raise ValueError("coordenadas fora de passo regular")
    if lat[0] < lat[-1]:
        lat, z = lat[::-1], z[:, ::-1]
    if lon[0] > lon[-1]:
        lon, z = lon[::-1], z[:, :, ::-1]
    hy, hx = (lat[0] - lat[-1]) / (len(lat) - 1) / 2, (lon[-1] - lon[0]) / (len(lon) - 1) / 2
    z = np.where((z >= MIN_DBZ) & (z <= 90), z, np.nan)
    return z, [round(v, 5) for v in (lon[0] - hx, lat[-1] - hy, lon[-1] + hx, lat[0] + hy)]


def box_count(m: np.ndarray, r: int) -> np.ndarray:
    """Quantos pontos verdadeiros há na janela (2r+1)² em volta de cada ponto."""
    p = np.pad(m.astype(np.int32), ((r + 1, r), (r + 1, r))).cumsum(0).cumsum(1)
    k = 2 * r + 1
    return p[k:, k:] - p[:-k, k:] - p[k:, :-k] + p[:-k, :-k]


def clean(z: np.ndarray) -> np.ndarray:
    """Tira interferência (traços retos saindo do radar), anel da borda do alcance e pontos soltos."""
    z = z.copy()
    _, ny, nx = z.shape
    y, x = np.mgrid[:ny, :nx]
    dy, dx = (ny - 1) / 2 - y, x - (nx - 1) / 2
    far = np.hypot(dx, dy) > 10
    az = ((np.degrees(np.arctan2(dx, dy)) + 360) % 360).astype(int) % 360
    echo = np.isfinite(z).any(axis=0)
    cover = np.bincount(az[far & echo], minlength=360) / np.maximum(np.bincount(az[far], minlength=360), 1)
    side = np.median([np.roll(cover, k) for k in (-8, -7, -6, -5, -4, -3, 3, 4, 5, 6, 7, 8)], axis=0)
    bad = (cover >= .15) & (cover - side >= .12) & (cover >= 3 * side)
    bad = bad | np.roll(bad, 1) | np.roll(bad, -1)
    z[:, bad[az] & far] = np.nan
    # anel na borda do alcance: cobre a volta toda numa faixa de poucos km, com sinal fraco
    dist = np.hypot(dx, dy).astype(int)
    full = np.maximum(np.bincount(dist.ravel()), 1)
    echo = np.isfinite(z).any(axis=0)
    cover = np.bincount(dist[echo], minlength=len(full)) / full
    side = np.median([np.roll(cover, k) for k in (-10, -9, -8, -7, 7, 8, 9, 10)], axis=0)
    ring = (np.arange(len(full)) > 60) & (cover >= .2) & (cover >= 2.5 * side)
    ring = ring | np.roll(ring, 1) | np.roll(ring, -1)
    z[:, ring[dist]] = np.where(z[:, ring[dist]] < WEAK, np.nan, z[:, ring[dist]])
    # ponto solto sai; eco fraco só fica onde há área contínua (ruído do receptor é salpicado)
    for k in range(len(z)):
        ok = np.isfinite(z[k])
        n = box_count(ok, 2)
        z[k][ok & ((n < 6) | ((z[k] < WEAK) & (n < 13)))] = np.nan
    return z


# ------------------------------------------------------------------ campos derivados
def echo_top(z: np.ndarray, limit: float) -> np.ndarray:
    """Altura (km) em que o eco cai abaixo do limiar, interpolada; NaN sem eco."""
    v = np.nan_to_num(z, nan=-10.0)
    hit = v >= limit
    n = len(LEVELS)
    k = n - 1 - np.argmax(hit[::-1], axis=0)
    a = np.take_along_axis(v, k[None], 0)[0]
    b = np.take_along_axis(v, np.minimum(k + 1, n - 1)[None], 0)[0]
    f = np.where(k < n - 1, np.clip((a - limit) / np.maximum(a - b, .5), 0, 1), 0)
    return np.where(hit.any(axis=0), LEVELS[0] + k + f, np.nan)


def vil(z: np.ndarray) -> np.ndarray:
    """Água na coluna entre 2 e 16 km (Greene e Clark 1972), em kg/m², com teto de 56 dBZ."""
    v = np.nan_to_num(np.minimum(z, 56.0), nan=-60.0)
    e = 10 ** (v / 10)
    out = (3.44e-6 * ((e[1:] + e[:-1]) / 2) ** (4 / 7) * 1000).sum(axis=0)
    return np.where(out >= .5, out, np.nan)


def cells(top: np.ndarray, t18: np.ndarray, t45: np.ndarray, box: list[float], limit=40.0, near=14, most=8) -> list[list[float]]:
    """Núcleos mais fortes, separados por pelo menos ``near`` km."""
    v = np.nan_to_num(top, nan=0.0)
    ok = v >= limit
    v = np.where(ok & (box_count(ok, 2) >= 5), v, 0)      # núcleo de verdade, não um ponto isolado
    ny, nx = v.shape
    out = []
    while len(out) < most:
        j, i = np.unravel_index(int(v.argmax()), v.shape)
        if v[j, i] < limit:
            break
        w = (slice(max(0, j - 4), j + 5), slice(max(0, i - 4), i + 5))
        g = lambda a: round(float(np.nan_to_num(a[w], nan=0).max()), 1)  # noqa: E731
        out.append([round(box[3] - (j + .5) / ny * (box[3] - box[1]), 3), round(box[0] + (i + .5) / nx * (box[2] - box[0]), 3),
                    int(round(float(v[j, i]))), g(t18), g(t45)])
        v[max(0, j - near): j + near + 1, max(0, i - near): i + near + 1] = 0
    return out


def encode(field: np.ndarray, step: float) -> bytes:
    c = np.where(np.isfinite(field), np.clip(np.rint(np.nan_to_num(field) / step) + 1, 1, 255), 0).astype(np.uint8)
    d = c.copy()
    d[:, 1:] = c[:, 1:] - c[:, :-1]
    return zlib.compress(d.tobytes(), 7)


def decode(raw: bytes, shape: tuple[int, int], step: float) -> np.ndarray:
    c = np.cumsum(np.frombuffer(zlib.decompress(raw), np.uint8).reshape(shape), axis=1, dtype=np.uint8)
    return np.where(c > 0, (c.astype(float) - 1) * step, np.nan)


def build(payload: bytes) -> tuple[list[bytes], dict]:
    z, box = read_nc(payload)
    z = clean(z)
    top = np.nanmax(np.where(np.isfinite(z), z, -99), axis=0)
    top = np.where(top > 0, top, np.nan)
    t18, t45 = echo_top(z, 18), echo_top(z, 45)
    planes = [encode(f, step) for f, (_n, step) in zip([*z, top, t18, t45, vil(z)], PLANES)]
    peak = np.nan_to_num(top, nan=0).max()
    return planes, {"box": box, "nx": z.shape[2], "ny": z.shape[1], "max": int(round(float(peak))), "cel": cells(top, t18, t45, box)}


# ------------------------------------------------------------------ coleta
def item_time(item: dict) -> int:
    t = datetime.fromisoformat(item["properties"]["datetime"].replace("Z", "+00:00"))
    return int((t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp())


class Volumes:
    def __init__(self, log=print):
        self.log = log
        self.http = requests.Session()
        self.http.headers.update(UA)
        self.scans: list[dict] = []
        self.radares: dict[str, dict] = {}
        self.ready: list[tuple[dict, list[bytes]]] = []
        self.seen: set[tuple[str, int]] = set()
        self.fails: dict[str, int] = {}
        self.lock = threading.Lock()
        self.last, self.published, self.checked = 0.0, 0.0, 0
        self.busy = False
        self.first = True
        self.pool = None

    def load(self, store) -> None:
        try:
            raw = store.get(INDEX)
            old = json.loads(gzip.decompress(raw)) if raw else {}
            if old.get("planos") == PLANES:
                self.scans, self.radares = old.get("scans", []), old.get("radares", {})
        except (ValueError, OSError, KeyError, TypeError):
            pass
        self.scans = [s for s in self.scans if s["f"] in store.assets]
        self.seen = {(s["r"], s["t"]) for s in self.scans}
        used = {s["f"] for s in self.scans}
        for name in [n for n in list(store.assets) if ASSET.match(n) and n not in used]:
            store.delete(name)

    def build(self, payload: bytes) -> tuple[list[bytes], dict]:
        # Em outro processo: a biblioteca NetCDF/HDF5 não aceita duas linhas de execução ao mesmo
        # tempo (o laço principal lê satélite e raios) e derruba o programa inteiro se isso ocorre.
        if self.pool is None:
            self.pool = ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn"))
        try:
            return self.pool.submit(build, payload).result(timeout=120)
        except ValueError:
            raise
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        pool, self.pool = self.pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    def collect(self) -> None:
        r = self.http.get(STAC, params={"limit": 300 if self.first else 60}, timeout=(10, 60))
        r.raise_for_status()
        floor = time.time() - HORAS * 3600
        todo = []
        for item in r.json().get("features", []):
            href = (item.get("assets", {}).get("cappi15l") or {}).get("href", "")
            radar, t = str(item["properties"].get("radar", "")), item_time(item)
            if t < floor or t > time.time() + 900 or (radar, t) in self.seen or not HREF.match(href) or self.fails.get(href, 0) >= 3:
                continue
            todo.append((t, radar, str(item["properties"].get("owner", "")), href))
        # os mais novos primeiro: depois de uma parada, o mapa de agora volta antes do histórico
        for t, radar, owner, href in sorted(todo, reverse=True)[:40]:
            try:
                q = self.http.get(href, timeout=(10, 60))
                q.raise_for_status()
                planes, meta = self.build(q.content)
            except Exception as exc:  # noqa: BLE001 - um radar com problema não para os outros
                self.fails[href] = self.fails.get(href, 0) + 1
                self.log(f"[volumes] {radar} {t}: {type(exc).__name__}: {str(exc)[:140]}")
                continue
            box = meta["box"]
            with self.lock:
                self.radares[radar] = {"nome": NOMES.get(radar, radar.capitalize()), "rede": REDES.get(owner, owner.upper()), "box": box, "nx": meta["nx"], "ny": meta["ny"],
                                       "lon": round((box[0] + box[2]) / 2, 4), "lat": round((box[1] + box[3]) / 2, 4)}
                self.ready.append(({"r": radar, "t": t, "max": meta["max"], "cel": meta["cel"]}, planes))
                self.seen.add((radar, t))
        self.first = bool(todo) and len(todo) > 40
        self.checked = int(time.time())

    # consulta e conta à parte: raios, satélite e avisos não esperam
    def start(self) -> None:
        if self.busy or time.time() - self.last < CADA:
            return
        self.busy, self.last = True, time.time()

        def job():
            try:
                self.collect()
            except Exception as exc:  # noqa: BLE001
                self.log(f"[volumes] consulta falhou: {type(exc).__name__}: {str(exc)[:160]}")
            finally:
                self.busy = False

        threading.Thread(target=job, daemon=True).start()

    def publish(self, store) -> int:
        if self.busy:                                       # espera a leva terminar: um arquivo só por ciclo
            return 0
        with self.lock:
            new, self.ready = self.ready, []
        floor = time.time() - HORAS * 3600
        old = [s for s in self.scans if s["t"] < floor]
        if not new and not old and time.time() - self.published < 600:
            return 0
        if new:
            stamp = datetime.fromtimestamp(max(s["t"] for s, _p in new), timezone.utc).strftime("%Y%m%d%H%M")
            name, body, at = f"vol_{stamp}_{int(time.time())}.bin", [], 0
            for scan, planes in new:
                scan.update(f=name, o=at, n=[len(p) for p in planes])
                at += sum(scan["n"])
                body += planes
            try:
                store.put(name, b"".join(body), "application/octet-stream")
            except Exception:
                with self.lock:
                    self.ready = [({k: v for k, v in s.items() if k not in "fon"}, p) for s, p in new] + self.ready
                raise
        before = {s["f"] for s in self.scans}
        self.scans = sorted([s for s in self.scans if s["t"] >= floor] + [s for s, _p in new], key=lambda s: (s["r"], s["t"]))
        self.seen = {k for k in self.seen if k[1] > floor - 3600}
        alive = {s["r"] for s in self.scans}
        with self.lock:
            radares = {k: v for k, v in sorted(self.radares.items()) if k in alive}
        out = {"updated": datetime.fromtimestamp(self.checked or time.time(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "niveis": LEVELS, "planos": PLANES, "radares": radares, "scans": self.scans}
        store.put(INDEX, gzip.compress(json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode(), 6), "application/gzip")
        self.published = time.time()
        # só apaga depois que o índice novo deixou de citar o arquivo
        for gone in before - {s["f"] for s in self.scans}:
            store.delete(gone)
        return len(new)
