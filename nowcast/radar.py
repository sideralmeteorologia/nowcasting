"""Radares e estações pré-processados no GitHub para o nowcasting.

Fontes:
  CPTEC/INPE (direto): imagens por radar e produto; as cores são convertidas no
      valor físico pela legenda oficial e gravadas como PNG em tons de cinza.
  REDEMET (API oficial, com a chave REDEMET_API_KEY), SIMEPAR (direto) e IPMet (pelo site):
      imagens com as cores originais; o histórico é guardado aqui, a cada consulta.
      Se a fonte recusar o acesso daqui, usa o site do Sideral, que repassa a mesma.
  Estações: METAR (REDEMET e NOAA), em JSON compacto.

Cada janela de 10 min de cada fonte/produto vira um pacote "RPK1" com várias
imagens (economiza chamadas à API do GitHub); o índice fica em radar.json.
"""
from __future__ import annotations

import gzip
import html
import io
import re
import json
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urljoin

import numpy as np
import requests
from PIL import Image

CPTEC = "https://nowcasting.cptec.inpe.br/api/v1"
SITE = "https://sideralmeteorologia.com.br"   # o Worker do site repassa as fontes oficiais
SIMEPAR_URL = "https://lb01.simepar.br/riak/pgw-radar"
LEGENDS = json.loads((Path(__file__).with_name("radar_legends.json")).read_text(encoding="utf-8"))
CPTEC_PRODUCTS = ["cappi3km", "ppicz", "ppivr", "vil", "dvil", "echotop20dbz", "echotop35dbz", "waldvogel", "chuva24h"]
WINDOW_HOURS = 3.0
SLOT = 600
SIMEPAR_BOUNDS = [-57.0, -29.2, -45.5, -20.5]
SIMEPAR_SITE = {"id": "simepar-cascavel", "name": "Cascavel/PR", "network": "SIMEPAR", "lon": -53.4567, "lat": -24.9558}
IPMET_BOUNDS = [-55.876, -26.4, -44.516, -18.08]
IPMET_SITES = [
    {"id": "ipmet-bauru", "name": "Bauru/SP", "network": "IPMET", "lon": -49.027213, "lat": -22.358252},
    {"id": "ipmet-prudente", "name": "Presidente Prudente/SP", "network": "IPMET", "lon": -51.3742, "lat": -22.175057},
]

_s = requests.Session()
_s.headers["User-Agent"] = "sideral-nowcasting/1.0 (+https://github.com/sideralmeteorologia/nowcasting)"
_CPTEC_H = {"Origin": "https://nowcasting.cptec.inpe.br", "Referer": "https://nowcasting.cptec.inpe.br/"}


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc):%H:%M:%S} [radar] {msg}", flush=True)


def _get(url: str, *, cptec=False, timeout=40, tries=3, **kw) -> requests.Response:
    last = None
    for i in range(tries):
        try:
            r = _s.get(url, headers=_CPTEC_H if cptec else None, timeout=timeout, **kw)
            if r.status_code == 200:
                return r
            last = RuntimeError(f"HTTP {r.status_code} {url[:120]}")
            if r.status_code in (400, 401, 403, 404):
                break
        except requests.RequestException as exc:
            last = exc
        time.sleep(2 * (i + 1))
    raise last


def slot_key(t: float) -> str:
    return datetime.fromtimestamp(int(t // SLOT * SLOT), tz=timezone.utc).strftime("%Y%m%d%H%M")


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(s: str) -> float | None:
    s = str(s or "").strip().replace(" ", "T")
    if not s:
        return None
    if not s.endswith("Z") and "+" not in s[10:] and "-" not in s[10:]:
        s += "Z"
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ------------------------------------------------------------------ cores -> valores
class Decoder:
    def __init__(self, product: str):
        p = LEGENDS[product]
        self.p = p
        self.rgb = np.array([[int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)] for _, c in p["legend"]], dtype=np.int32)
        self.vals = np.array([v for v, _ in p["legend"]], dtype=np.float64)
        self.lo, self.hi = float(self.vals[0]), float(self.vals[-1])
        self.cache: dict[int, int] = {}

    def __call__(self, rgba: np.ndarray) -> np.ndarray:
        h, w, _ = rgba.shape
        out = np.zeros((h, w), dtype=np.uint8)
        op = rgba[..., 3] > 60
        if not op.any():
            return out
        px = rgba[op][:, :3].astype(np.int32)
        keys = (px[:, 0] << 16) | (px[:, 1] << 8) | px[:, 2]
        uniq, inv = np.unique(keys, return_inverse=True)
        codes = np.zeros(len(uniq), dtype=np.uint8)
        for i, k in enumerate(uniq):
            k = int(k)
            c = self.cache.get(k)
            if c is None:
                r, g, b = k >> 16, (k >> 8) & 255, k & 255
                d = ((self.rgb - [r, g, b]) ** 2).sum(axis=1)
                j = int(d.argmin())
                white = r > 240 and g > 240 and b > 240 and not self.p.get("velocity")
                v = self.vals[j]
                c = 0 if (d[j] > 3600 or white or v < self.p["min"]) else 1 + int(round((v - self.lo) / (self.hi - self.lo) * 254))
                self.cache[k] = c
            codes[i] = c
        out[op] = codes[inv]
        return out


DECODERS = {k: Decoder(k) for k in LEGENDS}


class RedemetDecoder:
    """Legenda do site da REDEMET (barra .rc-dbz-barra): gradientes por faixa de dBZ."""
    SEGMENTS = [(0, 20, "#75ffff", "#0000f6"), (20, 30, "#00ff00", "#009900"), (30, 45, "#ffff00", "#ff9900"),
                (45, 63, "#ff0000", "#c40001"), (63, 75, "#ff00ff", "#9758c9")]
    lo, hi = 0.0, 75.0

    def __init__(self):
        vals, cols = [], []
        for a, b, c0, c1 in self.SEGMENTS:
            c0 = np.array([int(c0[i:i + 2], 16) for i in (1, 3, 5)], float)
            c1 = np.array([int(c1[i:i + 2], 16) for i in (1, 3, 5)], float)
            for v in np.arange(a, b, 0.25):
                f = (v - a) / (b - a)
                vals.append(v)
                cols.append(c0 + (c1 - c0) * f)
        self.vals = np.array(vals)
        self.rgb = np.array(cols)
        self.cache: dict[int, int] = {}

    def __call__(self, rgba: np.ndarray) -> np.ndarray:
        h, w, _ = rgba.shape
        out = np.zeros((h, w), dtype=np.uint8)
        op = rgba[..., 3] > 60
        if not op.any():
            return out
        px = rgba[op][:, :3].astype(np.int32)
        keys = (px[:, 0] << 16) | (px[:, 1] << 8) | px[:, 2]
        uniq, inv = np.unique(keys, return_inverse=True)
        codes = np.zeros(len(uniq), dtype=np.uint8)
        for i, k in enumerate(uniq):
            k = int(k)
            c = self.cache.get(k)
            if c is None:
                rgb = np.array([k >> 16, (k >> 8) & 255, k & 255], float)
                d = ((self.rgb - rgb) ** 2).sum(axis=1)
                j = int(d.argmin())
                sat = rgb.max() - rgb.min()
                # cinzas (fora da legenda: eco fraco/clutter) e cores distantes viram "sem dado"
                c = 0 if (d[j] > 2500 or sat < 40) else 1 + int(round((self.vals[j] - self.lo) / (self.hi - self.lo) * 254))
                self.cache[k] = c
            codes[i] = c
        out[op] = codes[inv]
        return out


REDEMET_DECODER = RedemetDecoder()


def png_gray(a: np.ndarray) -> bytes:
    b = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(a, dtype=np.uint8)).save(b, format="PNG", compress_level=7)
    return b.getvalue()


def png_rgba(a: np.ndarray) -> bytes:
    b = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(a, dtype=np.uint8), "RGBA").save(b, format="PNG", compress_level=7)
    return b.getvalue()


def load_rgba(data: bytes) -> np.ndarray:
    return np.array(Image.open(io.BytesIO(data)).convert("RGBA"))


# ------------------------------------------------------------------ pacote RPK1
def pack(items: list[dict]) -> bytes:
    """RPK1 | u32 tamanho do JSON | JSON {items:[..., offset, length]} | alinhamento 4 | PNGs."""
    blobs, meta, off = [], [], 0
    for it in items:
        data = it["png"]
        m = {k: v for k, v in it.items() if k != "png"}
        m["offset"], m["length"] = off, len(data)
        meta.append(m)
        blobs.append(data)
        off += len(data)
    header = json.dumps({"items": meta}, ensure_ascii=False, separators=(",", ":")).encode()
    body = bytearray(b"RPK1" + struct.pack("<I", len(header)) + header)
    while len(body) % 4:
        body.append(0)
    for b in blobs:
        body += b
    return bytes(body)


def unpack(data: bytes) -> list[dict]:
    assert data[:4] == b"RPK1"
    n = struct.unpack("<I", data[4:8])[0]
    meta = json.loads(data[8:8 + n])["items"]
    base = 8 + n
    base += (-base) % 4
    for m in meta:
        m["png"] = data[base + m["offset"]: base + m["offset"] + m["length"]]
    return meta


class IpmetDecoder:
    """Escala oficial do IPMet (ipmet_html/radar/escala.gif): 32 cores, da garoa à chuva extrema.
    Os rótulos são em mm/h; viram dBZ pela relação usual Z = 200 R^1,6 (reta ajustada à escala)."""
    COLORS = ["00ffff", "00efef", "00d2d5", "00babe", "00979a", "00837e", "008044", "008938", "00a235", "00b729", "00ca11", "00da0d",
              "00f507", "00ff00", "48ff46", "ffff3b", "ffff00", "fff000", "ffdc00", "ffc600", "ffb200", "fea500", "ff8a00", "ff7200",
              "ff4900", "ff1f00", "e50000", "c10000", "b6006a", "d300aa", "ff00ff", "ff2bff"]
    LABELS = [(0.5, 0.55), (1, 3.75), (1.5, 7.3), (3, 10.5), (6, 13.6), (12, 17.1), (25, 20.3), (50, 23.7), (100, 27.0), (200, 30.3)]  # mm/h, posição na escala
    lo, hi = 0.0, 75.0

    def __init__(self):
        mm, pos = np.array(self.LABELS, float).T
        a, b = np.polyfit(pos, 10 * np.log10(200 * mm ** 1.6), 1)
        self.vals = a * np.arange(len(self.COLORS)) + b
        self.rgb = np.array([[int(c[i:i + 2], 16) for i in (0, 2, 4)] for c in self.COLORS], float)

    def __call__(self, rgba: np.ndarray) -> np.ndarray:
        out = np.zeros(rgba.shape[:2], dtype=np.uint8)
        op = rgba[..., 3] > 127
        if op.any():
            uniq, inv = np.unique(rgba[op][:, :3], axis=0, return_inverse=True)
            d = ((uniq[:, None, :].astype(float) - self.rgb[None]) ** 2).sum(2)
            j = d.argmin(1)
            codes = 1 + np.round((self.vals[j] - self.lo) / (self.hi - self.lo) * 254)
            codes[d.min(1) > 400] = 0   # cor fora da escala
            out[op] = codes.astype(np.uint8)[inv.reshape(-1)]
        return out


IPMET_DECODER = IpmetDecoder()


class RadarIngest:
    def __init__(self, store):
        self.store = store
        self.index: dict = {}
        self.packs: dict[str, dict[str, dict]] = {}   # nome do pacote -> {id do radar: item}
        self.dirty: set[str] = set()
        self.cptec_catalog: list[dict] = []
        self.cptec_version = None
        self.catalog_at = 0.0
        self.seen: set[tuple] = set()
        self.last_upload = 0.0
        self.trash: list[tuple[float, str]] = []
        self.last_stations = 0.0
        self._dcrs_q = None
        self.hist = None
        self.hist_put: dict[str, float] = {}
        self._inumet_raw = None
        self._inmet_raw = None

    # ---------- índice
    def load(self) -> None:
        raw = self.store.get("radar.json")
        if raw:
            try:
                self.index = json.loads(raw)
            except ValueError:
                self.index = {}
        self.index.setdefault("packs", {})
        # imagens antigas do IPMet (composição em 1024 px, cores originais): dão lugar às de cada radar
        for name in [n for n, i in self.index["packs"].items() if i["src"] == "ipmet" and any(x[0] == "ipmet" for x in i["items"])]:
            self.trash.append((time.time(), self.index["packs"].pop(name).get("file") or name))
        # recarrega o conteúdo dos pacotes ainda abertos (últimos 30 min) para não perder imagens
        cut = slot_key(time.time() - 1800)
        for name, info in self.index["packs"].items():
            f = info.get("file") or name
            if info.get("slot", "") >= cut and f in self.store.assets:
                try:
                    items = unpack(self.store.get(f))
                    self.packs[name] = {it["id"]: it for it in items}
                    for it in items:
                        if not (it["src"] == "redemet" and it.get("kind") == "rgba"):  # refaz as antigas em cores originais
                            self.seen.add((it["src"], it["id"], it.get("product"), it["t"]))
                except Exception as exc:  # pacote corrompido: recomeça
                    log(f"pacote {name} ignorado: {exc}")

    def add(self, src: str, product: str, item: dict) -> None:
        key = (src, item["id"], product, item["t"])
        if key in self.seen:
            return
        self.seen.add(key)
        name = f"rpk_{src}_{product}_{slot_key(item['t'])}.bin"
        pk = self.packs.setdefault(name, {})
        old = pk.get(item["id"])
        if old and old["t"] > item["t"]:
            return
        pk[item["id"]] = item
        self.dirty.add(name)

    def flush(self, force=False) -> int:
        if not self.dirty or (not force and time.time() - self.last_upload < 240):
            return 0
        n = 0
        # Cada versão de um pacote vira um arquivo novo (nome com a versão); o antigo só é
        # apagado 15 min depois. Assim nenhum navegador pede um arquivo que está sendo
        # trocado (antes havia um intervalo apagar→enviar em que a imagem sumia).
        for name in sorted(self.dirty):
            items = list(self.packs[name].values())
            data = pack(items)
            v = int(time.time())
            file = f"{name[:-4]}_{v}.bin"
            self.store.put(file, data, "application/octet-stream")
            old = self.index["packs"].get(name, {}).get("file")
            if old and old != file:
                self.trash.append((time.time(), old))
            parts = name[4:-4].split("_")
            self.index["packs"][name] = {
                "src": parts[0], "product": parts[1], "slot": parts[2], "bytes": len(data), "file": file,
                "v": v, "items": [[it["id"], int(it["t"])] for it in items],
            }
            n += 1
        self.dirty.clear()
        self.prune()
        self.index["updated"] = iso(time.time())
        self.index["products"] = {k: {"label": v["label"], "short": v["short"], "unit": v["unit"],
                                      "lo": v["legend"][0][0], "hi": v["legend"][-1][0], "min": v["min"],
                                      "dbz": v["dbz"], "velocity": v["velocity"]} for k, v in LEGENDS.items()}
        self.index["sites"] = self.sites()
        self.store.put("radar.json", json.dumps(self.index, ensure_ascii=False, separators=(",", ":")).encode(), "application/json")
        self.last_upload = time.time()
        keep = []
        for t, f in self.trash:
            if time.time() - t > 900:
                self.store.delete(f)
            else:
                keep.append((t, f))
        self.trash = keep
        return n

    def prune(self) -> None:
        cut = slot_key(time.time() - WINDOW_HOURS * 3600)
        for name in [n for n, i in self.index["packs"].items() if i["slot"] < cut]:
            self.trash.append((time.time(), self.index["packs"][name].get("file") or name))
            self.index["packs"].pop(name, None)
            self.packs.pop(name, None)
        live = {i.get("file") or n for n, i in self.index["packs"].items()} | {f for _, f in self.trash}
        for name in [n for n in self.store.assets if n.startswith("rpk_") and n not in live]:
            self.store.delete(name)
        old = slot_key(time.time() - 1800)
        for name in [n for n in self.packs if self.index["packs"].get(n, {}).get("slot", "9") < old]:
            self.packs.pop(name, None)  # libera memória dos pacotes fechados

    def sites(self) -> list[dict]:
        now = time.time()
        out = []
        for r in self.cptec_catalog:
            latest = max((p["latest"] for p in r["products"].values()), default=0)
            age = (now - latest) / 60
            out.append({"id": r["id"], "name": r["name"], "network": r["network"], "source": "cptec", "lon": r["lon"], "lat": r["lat"],
                        "status": "ok" if age < 90 else "late" if age < 360 else "off", "latest": int(latest), "products": sorted(r["products"])})
        for site in getattr(self, "redemet_sites", []):
            out.append(site)
        out.append({**SIMEPAR_SITE, "source": "simepar", "status": "ok" if getattr(self, "simepar_ok", False) else "off", "products": ["cappi3km"]})
        for s in IPMET_SITES:
            out.append({**s, "source": "ipmet", "status": "ok" if getattr(self, "ipmet_ok", False) else "off", "products": ["cappi3km"]})
        return out

    # ---------- CPTEC
    def cptec_refresh_catalog(self) -> None:
        if time.time() - self.catalog_at < 900 and self.cptec_catalog:
            return
        cat = _get(f"{CPTEC}/paths/catalog", cptec=True).json()
        src = next((s for s in cat.get("sources", []) if s.get("slug") == "radar"), None)
        if not src:
            raise RuntimeError("catálogo do CPTEC sem radares")
        self.cptec_version = src.get("version")
        radars: dict[str, dict] = {}
        for it in src.get("products", []):
            layer = str(it.get("layer") or it.get("key") or "").replace("/", "~")
            parts = layer.split("~")
            if len(parts) != 4 or parts[3] not in LEGENDS:
                continue
            b = it.get("bounds")
            try:
                w, s, e, n = float(b[0][1]), float(b[0][0]), float(b[1][1]), float(b[1][0])
            except (TypeError, ValueError, IndexError):
                continue
            rid = f"{parts[0]}-{parts[1]}"
            groups = it.get("groups") or []
            r = radars.setdefault(rid, {"id": rid, "name": groups[1] if len(groups) > 1 else parts[1],
                                        "network": (groups[0] if groups else parts[0]).upper(),
                                        "bounds": [w, s, e, n], "lon": (w + e) / 2, "lat": _merc_mid_lat(s, n), "products": {}})
            r["products"][parts[3]] = {"layer": layer, "latest": parse_time(it.get("latest_time")) or 0}
        self.cptec_catalog = sorted(radars.values(), key=lambda r: r["name"])
        self.catalog_at = time.time()

    def cptec_cycle(self) -> int:
        self.cptec_refresh_catalog()
        now = time.time()
        jobs = []
        for r in self.cptec_catalog:
            for prod in CPTEC_PRODUCTS:
                p = r["products"].get(prod)
                if p and now - p["latest"] < WINDOW_HOURS * 3600:
                    jobs.append((r, prod, p))

        def times(job):
            r, prod, p = job
            j = _get(f"{CPTEC}/paths/radar/layers/{quote(p['layer'], safe='')}/times", cptec=True, timeout=25).json()
            ts = sorted(t for t in (parse_time(x) for x in (j.get("times") or [])) if t and now - t < WINDOW_HOURS * 3600)
            return [(r, prod, p, t) for t in ts if ("cptec", r["id"], prod, int(t)) not in self.seen]

        with ThreadPoolExecutor(8) as pool:
            todo = [x for lst in pool.map(lambda j: _safe(times, j) or [], jobs) for x in lst]

        def frame(x):
            r, prod, p, t = x
            stamp = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y%m%d%H%M")
            data = _get(f"{CPTEC}/paths/frames/radar/{quote(p['layer'], safe='')}/{stamp}/full?v={self.cptec_version}", cptec=True, timeout=40).content
            codes = DECODERS[prod](load_rgba(data))
            dec = DECODERS[prod]
            return prod, {"id": r["id"], "src": "cptec", "kind": "value", "product": prod, "t": int(t),
                          "name": r["name"], "network": r["network"], "bounds": r["bounds"], "site": [r["lon"], r["lat"]],
                          "lo": dec.lo, "hi": dec.hi, "w": int(codes.shape[1]), "h": int(codes.shape[0]), "png": png_gray(codes)}

        n = 0
        with ThreadPoolExecutor(8) as pool:
            for res in pool.map(lambda x: _safe(frame, x), todo):
                if res:
                    self.add("cptec", res[0], res[1])
                    n += 1
        # atualiza a idade dos radares (o catálogo só é relido a cada 15 min)
        for r, prod, p, t in todo:
            p["latest"] = max(p["latest"], t)
        return n

    # ---------- REDEMET, SIMEPAR, IPMet (o site do Sideral é a reserva dos dois primeiros)
    def redemet_cycle(self) -> int:
        """API oficial da REDEMET (com chave), com as últimas imagens de cada radar."""
        try:
            j = self.redemet_api("produtos/radar/maxcappi", anima=8)
        except Exception as exc:
            log(f"REDEMET direto: {type(exc).__name__}; usando o site")
            j = _get(f"{SITE}/api/redemet/radar?product=maxcappi&anima=8", timeout=60).json()
        if not j.get("status"):
            raise RuntimeError(j.get("error") or "REDEMET indisponível")
        frames = (j.get("data") or {}).get("radar") or []
        latest, todo, now = {}, {}, time.time()
        for fr in frames:
            for it in fr:
                if not it.get("path") or it.get("path") == "null":
                    continue
                t = parse_time(it.get("data"))
                if not t:
                    continue
                loc = it["localidade"]
                if loc not in latest or latest[loc][0] < t:
                    latest[loc] = (t, it)
                rid = f"redemet-{loc}"
                if ("redemet", rid, "cappi3km", int(t)) not in self.seen and now - t < WINDOW_HOURS * 3600:
                    todo[(rid, int(t))] = (rid, t, it)
        self.redemet_sites = [{"id": f"redemet-{loc}", "name": str(it.get("nome") or loc).replace("Radar - ", ""), "network": "REDEMET", "source": "redemet",
                               "lon": float(it["lon_center"]), "lat": float(it["lat_center"]), "status": "ok" if now - t < 3600 else "late",
                               "latest": int(t), "products": ["cappi3km"]} for loc, (t, it) in latest.items()]

        def fetch(x):
            rid, t, it = x
            try:
                data = _get(it["path"], timeout=60).content
            except Exception:
                data = _get(f"{SITE}/api/redemet/image?url={quote(it['path'], safe='')}", timeout=60).content
            codes = REDEMET_DECODER(load_rgba(data))
            return {"id": rid, "src": "redemet", "kind": "value", "product": "cappi3km", "t": int(t), "name": str(it.get("nome") or rid).replace("Radar - ", ""),
                    "network": "REDEMET", "bounds": [float(it["lon_min"]), float(it["lat_min"]), float(it["lon_max"]), float(it["lat_max"])],
                    "site": [float(it["lon_center"]), float(it["lat_center"])], "lo": REDEMET_DECODER.lo, "hi": REDEMET_DECODER.hi,
                    "w": int(codes.shape[1]), "h": int(codes.shape[0]), "png": png_gray(codes)}

        n = 0
        with ThreadPoolExecutor(6) as pool:
            for res in pool.map(lambda x: _safe(fetch, x), todo.values()):
                if res:
                    self.add("redemet", "cappi3km", res)
                    n += 1
        return n

    def simepar_cycle(self) -> int:
        # product1 é o quadro mais novo; o horário vem do cabeçalho Last-Modified.
        try:
            img = _get(f"{SIMEPAR_URL}/product1.jpeg", timeout=40, tries=2)
            frames = [(parsedate_to_datetime(img.headers["Last-Modified"]).timestamp(), img.content)]
        except Exception as exc:
            log(f"SIMEPAR direto: {str(exc)[:120]}; usando o site")
            j = _get(f"{SITE}/api/simepar/meta", timeout=60).json()
            frames = sorted((parse_time(f.get("date")), f.get("frame")) for f in j.get("frames") or [] if parse_time(f.get("date")))
        self.simepar_ok = bool(frames)
        if not frames:
            return 0
        t, fr = frames[-1]
        if ("simepar", SIMEPAR_SITE["id"], "cappi3km", int(t)) in self.seen:
            return 0
        a = load_rgba(fr if isinstance(fr, bytes) else _get(f"{SITE}/api/simepar/image?frame={fr}", timeout=60).content)
        r, g, b = (a[..., i].astype(np.int32) for i in range(3))
        mx, mn = np.maximum(np.maximum(r, g), b), np.minimum(np.minimum(r, g), b)
        sp = mx - mn
        H, W = r.shape
        yy, xx = np.mgrid[0:H, 0:W]
        echo = (~((xx > W * 0.62) & (yy > H * 0.87))) & (mx >= 105) & (sp >= 58) & (
            ((g > 125) & (g > r * 1.38) & (g > b * 1.32)) | ((r > 135) & (g > 88) & (b < np.minimum(r, g) * 0.58)) |
            ((r > 150) & (r > g * 1.55) & (r > b * 1.2)) | ((r > 125) & (b > 90) & (g < np.minimum(r, b) * 0.68)))
        a[..., 3] = np.where(echo, 255, 0).astype(np.uint8)
        self.add("simepar", "cappi3km", {"id": SIMEPAR_SITE["id"], "src": "simepar", "kind": "rgba", "product": "cappi3km", "t": int(t),
                                         "name": SIMEPAR_SITE["name"], "network": "SIMEPAR", "bounds": SIMEPAR_BOUNDS,
                                         "site": [SIMEPAR_SITE["lon"], SIMEPAR_SITE["lat"]], "polar": True, "w": W, "h": H, "png": png_rgba(a)})
        return 1

    def ipmet_cycle(self) -> int:
        """Composição Bauru + Presidente Prudente em resolução cheia, separada por radar e em dBZ.

        As células publicadas têm ~0,00823° (1381 na largura). Em um recorte de 1024 px mais de um
        quarto delas se perdia; 2 x 2 recortes de 1024 px guardam todas."""
        m = _get(f"{SITE}/api/ipmet/meta", timeout=60).json()
        self.ipmet_ok = bool(m.get("available"))
        t = parse_time(m.get("scanTime"))
        if not self.ipmet_ok or not t or ("ipmet", IPMET_SITES[0]["id"], "cappi3km", int(t)) in self.seen:
            return 0
        import math
        R, N = 6378137.0, 1024
        mx = lambda lon: math.radians(lon) * R
        my = lambda lat: R * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))
        ilon = lambda x: math.degrees(x / R)
        ilat = lambda y: math.degrees(2 * math.atan(math.exp(y / R)) - math.pi / 2)
        w, s, e, n = mx(IPMET_BOUNDS[0]), my(IPMET_BOUNDS[1]), mx(IPMET_BOUNDS[2]), my(IPMET_BOUNDS[3])
        dx, dy = (e - w) / 2, (n - s) / 2

        def tile(ij):
            i, j = ij
            q = {"service": "WMS", "version": "1.1.1", "request": "GetMap", "layers": "merged", "styles": "", "format": "image/png",
                 "transparent": "true", "srs": "EPSG:900913", "width": str(N), "height": str(N),
                 "bbox": f"{w + i * dx},{n - (j + 1) * dy},{w + (i + 1) * dx},{n - j * dy}"}
            return load_rgba(_get(f"{SITE}/api/ipmet/wms", params=q, timeout=90).content)

        with ThreadPoolExecutor(4) as pool:
            a = list(pool.map(tile, [(0, 0), (1, 0), (0, 1), (1, 1)]))
        codes = IPMET_DECODER(np.vstack([np.hstack(a[:2]), np.hstack(a[2:])]))
        H, W = codes.shape
        X = w + (np.arange(W) + 0.5) * (e - w) / W
        Y = n - (np.arange(H) + 0.5) * (n - s) / H
        # cada célula fica com o radar mais próximo (3 km de sobra na emenda), para a malha polar ter centro
        km = [np.hypot(X[None] - mx(r["lon"]), Y[:, None] - my(r["lat"])) * math.cos(math.radians(r["lat"])) / 1000 for r in IPMET_SITES]
        for k, site in enumerate(IPMET_SITES):
            mask = km[k] <= km[1 - k] + 3
            rows, cols = np.flatnonzero(mask.any(1)), np.flatnonzero(mask.any(0))
            r0, r1, c0, c1 = rows[0], rows[-1] + 1, cols[0], cols[-1] + 1
            part = np.where(mask, codes, 0)[r0:r1, c0:c1]
            self.add("ipmet", "cappi3km", {
                "id": site["id"], "src": "ipmet", "kind": "value", "product": "cappi3km", "t": int(t), "name": site["name"], "network": "IPMET",
                "bounds": [ilon(w + c0 * (e - w) / W), ilat(n - r1 * (n - s) / H), ilon(w + c1 * (e - w) / W), ilat(n - r0 * (n - s) / H)],
                "site": [site["lon"], site["lat"]], "lo": IPMET_DECODER.lo, "hi": IPMET_DECODER.hi,
                "w": int(part.shape[1]), "h": int(part.shape[0]), "png": png_gray(part)})
        return len(IPMET_SITES)

    # ---------- estações
    # Aeródromos (METAR) da América Latina, como em estacoes-sideral.html, pela API
    # pública da NOAA (aviationweather.gov, já decodificada). Os pluviômetros do
    # CEMADEN, INMET e DCRS vinham do antigo backend no Render, desativado em 18/12/2026.
    METAR_BOXES = [(-60, -120, -25, -30), (-25, -120, 5, -30), (5, -120, 33, -30)]

    def metar_rows(self) -> list[dict]:
        rows = {}
        for la0, lo0, la1, lo1 in self.METAR_BOXES:
            try:
                data = _get(f"https://aviationweather.gov/api/data/metar?bbox={la0},{lo0},{la1},{lo1}&format=json&hours=2", timeout=60).json()
            except Exception as exc:
                log(f"METAR {la0},{lo0}: {exc}")
                continue
            for m in data or []:
                icao = m.get("icaoId")
                t = m.get("obsTime")
                if not icao or m.get("lat") is None or not t:
                    continue
                if icao in rows and rows[icao]["obsTime"] >= t:
                    continue
                rows[icao] = m
        out = []
        for icao, m in rows.items():
            temp, dewp = m.get("temp"), m.get("dewp")
            rh = None
            if isinstance(temp, (int, float)) and isinstance(dewp, (int, float)):
                import math
                rh = round(100 * math.exp(17.625 * dewp / (243.04 + dewp)) / math.exp(17.625 * temp / (243.04 + temp)), 1)
            kt = lambda v: round(v * 1.852, 1) if isinstance(v, (int, float)) else None
            vis = m.get("visib")
            if isinstance(vis, str):
                vis = 10.0 if vis.strip().startswith("10") or vis.strip().endswith("+") else None
            vis_km = round(vis * 1.609, 1) if isinstance(vis, (int, float)) else None
            out.append({
                "id": f"METAR:{icao}", "network": "METAR", "code": icao, "name": (m.get("name") or icao).split(",")[0].strip(),
                "uf": None, "lat": m["lat"], "lon": m["lon"], "observedAt": iso(m["obsTime"]),
                "temperature": temp, "humidity": rh, "pressure": m.get("altim"), "dewpoint": dewp,
                "windSpeed": kt(m.get("wspd")), "windGust": kt(m.get("wgst")),
                "windDirection": m.get("wdir") if isinstance(m.get("wdir"), (int, float)) else None,
                "rain1h": None, "rain24h": None, "riverLevel": None, "visibility": vis_km,
                "weather": m.get("wxString"), "flightCategory": m.get("fltCat"), "kind": "metar",
            })
        return out

    REDEMET_COUNTRIES = ['ARGENTINA', 'ARUBA', 'ANGUILLA ISL.', 'ANTILLES', 'BAHAMAS', 'BARBADOS', 'BELIZE', 'BOLIVIA', 'BRASIL', 'CAYMAN ISLANDS', 'CHILE', 'COLOMBIA', 'COSTA RICA', 'CUBA', 'DOMINICA', 'DOMINICAN REPUBLIC', 'ECUADOR', 'EL SALVADOR', 'FALKLAND ISLANDS', 'FRENCH GUYANA', 'GALAPAGOS I. (ECUADOR)', 'GRENADA', 'GUATEMALA', 'GUYANA', 'HAITI', 'HONDURAS', 'JAMAICA', 'LEEWARD ISLANDS', 'MEXICO', 'MONTSERRAT ISLAND', 'NICARAGUA', 'PANAMA', 'PARAGUAY', 'PERU', 'PUERTO RICO', 'ST. KITTS & NEVIS', 'ST. LUCIA ISLAND', 'ST.VINCENT/GRENADINES', 'SURINAM', 'TRINIDAD & TOBAGO', 'TURKS & CAICOS I.', 'URUGUAY', 'VENEZUELA', 'VIRGIN ISL.']

    def redemet_api(self, path: str, **params):
        import os
        key = os.environ.get("REDEMET_API_KEY", "").strip()
        if not key:
            raise RuntimeError("sem REDEMET_API_KEY")
        params["api_key"] = key
        r = _s.get(f"https://api-redemet.decea.mil.br/{path}", params=params, timeout=40)
        if r.status_code != 200:
            raise RuntimeError(f"REDEMET {path}: HTTP {r.status_code}")
        return r.json()

    def redemet_aerodromes(self) -> list[dict]:
        """Mesma fonte de estacoes-sideral.html: aeródromos da América Latina e METAR de cada um."""
        from . import metar as M
        if time.time() - getattr(self, "aero_at", 0) > 86400 or not getattr(self, "aero", None):
            aero = {}
            def inv(country):
                j = self.redemet_api("aerodromos/", pais=country)
                rows = j.get("data") if isinstance(j.get("data"), list) else (j.get("data") or {}).get("data") or []
                return [(country, r) for r in rows]
            with ThreadPoolExecutor(6) as pool:
                for lst in pool.map(lambda c: _safe(inv, c) or [], self.REDEMET_COUNTRIES):
                    for country, r in lst:
                        code = str(r.get("cod") or r.get("localidade") or "").upper()
                        try:
                            lat, lon = float(r.get("lat_dec")), float(r.get("lon_dec"))
                        except (TypeError, ValueError):
                            continue
                        if code:
                            aero[code] = {"code": code, "name": str(r.get("nome") or code).strip(), "city": r.get("cidade"), "uf": r.get("uf"), "lat": lat, "lon": lon, "country": country}
            if aero:
                self.aero, self.aero_at = aero, time.time()
        aero = getattr(self, "aero", {}) or {}
        # quem está publicando METAR (status verde/amarelo/vermelho)
        st = self.redemet_api("aerodromos/status", pais=",".join(self.REDEMET_COUNTRIES))
        rows = st.get("data") if isinstance(st.get("data"), list) else (st.get("data") or {}).get("data") or []
        active = [str(r[0]).upper() for r in rows if isinstance(r, list) and len(r) >= 5 and str(r[4]).lower() in ("g", "y", "r", "verde", "amarelo", "vermelho")]
        if not active:
            active = [str(r[0]).upper() for r in rows if isinstance(r, list) and r]
        def info(code):
            j = self.redemet_api("aerodromos/info", localidade=code, metar="sim", taf="nao")
            d = j.get("data") if isinstance(j.get("data"), dict) else {}
            raw = d.get("metar") or d.get("METAR") or ""
            dec = M.decode(str(raw))
            a = aero.get(code, {})
            lat, lon = a.get("lat"), a.get("lon")
            if lat is None:
                return None
            m = re.search(r"\b(\d{2})(\d{2})(\d{2})Z\b", str(raw))
            obs = None
            if m:
                now = datetime.now(timezone.utc)
                obs = now.replace(day=int(m.group(1)), hour=int(m.group(2)), minute=int(m.group(3)), second=0, microsecond=0)
                if obs > now + timedelta(hours=1):
                    obs -= timedelta(days=28)
            return {"id": f"REDEMET:{code}", "network": "REDEMET", "code": code, "name": a.get("name") or code, "uf": a.get("uf"),
                    "lat": lat, "lon": lon, "observedAt": obs.strftime("%Y-%m-%dT%H:%M:%SZ") if obs else None,
                    "temperature": dec.get("temperature"), "humidity": dec.get("humidity"), "pressure": dec.get("pressure"),
                    "dewpoint": dec.get("dewpoint"), "windSpeed": dec.get("windSpeed"), "windGust": dec.get("windGust"),
                    "windDirection": dec.get("windDirection"), "visibility": dec.get("visibility"), "weather": dec.get("weather"),
                    "clouds": dec.get("clouds"), "kind": "metar"}
        out = []
        with ThreadPoolExecutor(6) as pool:
            for r in pool.map(lambda c: _safe(info, c), active):
                if r and r.get("temperature") is not None:
                    out.append(r)
        return out

    # Estações automáticas do INMET. Desde 2024 os dados horários só saem pela rota com
    # token (as rotas públicas respondem 204, sem conteúdo). O token é gratuito: pedido por
    # e-mail ao INMET e guardado no segredo INMET_TOKEN do repositório.
    # Uma chamada traz todas as estações de uma hora (UTC); horas fechadas ficam em cache e
    # a cada ciclo só as 3 mais recentes são pedidas de novo (dados que chegam atrasados).
    # Há máquinas do GitHub Actions que não conseguem conectar no INMET: conexão com limite curto
    # e, depois de INMET_MAX_OFFLINE falhas sem nenhuma resposta, as outras horas nem são tentadas
    # (este ciclo roda junto com o do satélite e dos raios e não pode ficar parado).
    INMET_API = "https://apitempo.inmet.gov.br/token/estacao/dados"
    INMET_TIMEOUT = (5, 60)  # conexão, leitura (s)
    INMET_MAX_OFFLINE = 4
    INMET_KEEP_HOURS = 3     # sem resposta, a última leitura publicada vale por este tempo
    _inmet_offline = 0       # falhas de conexão no ciclo
    _inmet_answered = False  # o servidor respondeu algo no ciclo
    _inmet_last: dict[str, dict] | None = None

    def inmet_down(self) -> bool:
        return self._inmet_offline > 0 and not self._inmet_answered

    def inmet_hour(self, t: datetime, token: str) -> list[dict]:
        key = t.strftime("%Y-%m-%d %H")
        cache = getattr(self, "inmet_cache", {})
        fresh = datetime.now(timezone.utc) - t < timedelta(hours=3)
        if key in cache and not fresh:
            return cache[key]
        if self.inmet_down() and self._inmet_offline >= self.INMET_MAX_OFFLINE:
            raise RuntimeError(f"INMET {key}: sem conexão, não tentada")
        try:
            r = _s.get(f"{self.INMET_API}/{t:%Y-%m-%d}/{t:%H}00/{token}", timeout=self.INMET_TIMEOUT)
            self._inmet_answered = True
        except requests.RequestException as exc:
            self._inmet_offline += 1
            # a mensagem original traz a URL, que contém o token: não vai para o log público
            raise RuntimeError(f"INMET {key}: {type(exc).__name__}") from None
        if r.status_code == 204 or not r.content:
            rows = []
        elif r.status_code != 200:
            raise RuntimeError(f"INMET {key}: HTTP {r.status_code}")
        else:
            rows = r.json()
            if not isinstance(rows, list):
                raise RuntimeError(f"INMET {key}: resposta inesperada")
        cache[key] = rows
        limit = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime("%Y-%m-%d %H")
        self.inmet_cache = {k: v for k, v in cache.items() if k >= limit}
        return rows

    def inmet_rows(self) -> list[dict]:
        import os
        token = os.environ.get("INMET_TOKEN", "").strip()
        if not token:
            raise RuntimeError("sem INMET_TOKEN (peça o token ao INMET e cadastre o segredo)")
        now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        hours = [now - timedelta(hours=h) for h in range(25)]
        raw, errors = [], {}
        self._inmet_offline, self._inmet_answered = 0, False

        def one(t):
            try:
                return self.inmet_hour(t, token)
            except Exception as exc:          # as mensagens daqui nunca levam a URL, que contém o token
                reason = str(exc).split(": ", 1)[-1] if isinstance(exc, RuntimeError) else type(exc).__name__
                errors[reason] = errors.get(reason, 0) + 1
                return []
        with ThreadPoolExecutor(4) as pool:
            for rows in pool.map(one, hours):
                raw += rows
        if errors:
            log(f"INMET: {sum(errors.values())} de {len(hours)} horas falharam ({', '.join(f'{k} x{v}' for k, v in errors.items())})")
        self._inmet_raw = raw
        out = inmet_stations(raw)
        if not out and not errors:
            log(f"INMET: respondeu sem dados ({len(raw)} linhas); confira se o token está ativo")
        return out

    def inmet_keep_last(self, fresh: list[dict]) -> list[dict]:
        """Completa ``fresh`` com a última leitura boa de cada estação, com o horário real dela.

        No início da execução a última leitura vem do stations.json.gz já publicado.
        """
        if self._inmet_last is None:
            self._inmet_last = {}
            try:
                old = self.store.get("stations.json.gz")
                if old:
                    d = json.loads(gzip.decompress(old))
                    rows = [dict(zip(d["fields"], r)) for r in d["rows"]]
                    self._inmet_last = {r["id"]: r for r in rows if r.get("network") == "INMET" and r.get("observedAt")}
            except Exception as exc:
                log(f"INMET: última leitura publicada ilegível: {exc}")
        limit = iso(time.time() - self.INMET_KEEP_HOURS * 3600)
        out = {k: r for k, r in self._inmet_last.items() if r["observedAt"] >= limit}
        for r in fresh:
            # sem conexão, o que há em ``fresh`` são só horas em cache: vale o mesmo limite
            if self.inmet_down() and r["observedAt"] < limit:
                continue
            if r["id"] not in out or r["observedAt"] >= out[r["id"]]["observedAt"]:
                out[r["id"]] = r
        self._inmet_last = out
        return list(out.values())

    # ---------- SYNOP (rede mundial da OMM): estações do INMET e dos países vizinhos.
    # Boletins brutos da NOAA (tgftp, um arquivo por hora UTC); coordenadas pelo catálogo
    # do INMET (código OMM no CD_OSCAR) e, para os outros países, pelo ISD da NOAA.
    SYNOP_URL = "https://tgftp.nws.noaa.gov/SL.us008001/DF.an/DC.sflnd/DS.synop/sn.{h:04d}.txt"
    SA_BOX = (-60.0, -92.0, 15.0, -25.0)  # s, w, n, e

    def wmo_coords(self) -> dict[str, dict]:
        if time.time() - getattr(self, "wmo_at", 0) < 86400 and getattr(self, "wmo", None):
            return self.wmo
        out: dict[str, dict] = {}
        s0, w0, n0, e0 = self.SA_BOX
        try:
            import csv
            text = _get("https://www.ncei.noaa.gov/pub/data/noaa/isd-history.csv", timeout=90).text
            for r in csv.DictReader(io.StringIO(text)):
                usaf, lat, lon = r.get("USAF", ""), r.get("LAT", ""), r.get("LON", "")
                if len(usaf) != 6 or not usaf.endswith("0") or not lat or not lon or (r.get("END") or "") < "2025":
                    continue
                la, lo = float(lat), float(lon)
                if s0 <= la <= n0 and w0 <= lo <= e0:
                    out[usaf[:5]] = {"lat": la, "lon": lo, "name": (r.get("STATION NAME") or usaf[:5]).title(), "uf": r.get("STATE") or None}
        except Exception as exc:
            log(f"ISD (coordenadas OMM): {exc}")
        for kind in ("M", "T"):  # o catálogo do INMET é mais preciso para o Brasil
            try:
                for r in _get(f"https://apitempo.inmet.gov.br/estacoes/{kind}", timeout=self.INMET_TIMEOUT, tries=1 if self.inmet_down() else 3).json():
                    oscar = str(r.get("CD_OSCAR") or "")
                    m = re.search(r"-(\d{5})$", oscar)
                    la, lo = _num(r.get("VL_LATITUDE")), _num(r.get("VL_LONGITUDE"))
                    if m and la is not None and lo is not None:
                        out[m.group(1)] = {"lat": la, "lon": lo, "name": str(r.get("DC_NOME") or m.group(1)).title(), "uf": r.get("SG_ESTADO")}
            except Exception as exc:
                log(f"INMET catálogo {kind}: {exc}")
        if out:
            self.wmo, self.wmo_at = out, time.time()
        return getattr(self, "wmo", out)

    def synop_rows(self) -> list[dict]:
        from . import synop as S
        coords = self.wmo_coords()
        now = datetime.now(timezone.utc)
        # Os arquivos sn.NNNN.txt são pedaços em rodízio (não horas): a lista ls-l diz quais
        # mudaram nas últimas horas. Pedaços já lidos ficam em cache pela data de modificação.
        base = self.SYNOP_URL.rsplit("/", 1)[0]
        listing = _get(f"{base}/ls-l", timeout=60).text
        cache = getattr(self, "synop_cache", {})
        files = re.findall(r"(\w{3}\s+\d+\s+\d\d:\d\d)\s+(sn\.\d{4}\.txt)", listing)
        latest: dict[str, dict] = {}
        keep = {}
        for stamp, name in files:
            try:
                mt = datetime.strptime(f"{now.year} {stamp}", "%Y %b %d %H:%M").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if mt > now + timedelta(days=1):
                mt = mt.replace(year=now.year - 1)
            if now - mt > timedelta(hours=7):
                continue
            key = f"{name}@{stamp}"
            if key not in cache:
                try:
                    text = _get(f"{base}/{name}", timeout=60).text
                except Exception as exc:
                    log(f"SYNOP {name}: {exc}")
                    continue
                cache[key] = [rep for rep in S.reports(text) if rep[11:13] in ("80", "81", "82", "83", "84", "85", "86", "87", "88")]
            keep[key] = cache[key]
            for rep in cache[key]:
                d = S.decode_report(rep, now)
                if not d or d["wmo"] not in coords:
                    continue
                if d["wmo"] in latest and latest[d["wmo"]]["observedAt"] >= d["observedAt"]:
                    continue
                latest[d["wmo"]] = d
        self.synop_cache = keep
        out = []
        for wmo, d in latest.items():
            c = coords[wmo]
            if datetime.strptime(d["observedAt"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) < now - timedelta(hours=7):
                continue
            out.append({"id": f"SYNOP:{wmo}", "network": "SYNOP", "code": wmo, "name": c["name"], "uf": c.get("uf"),
                        "lat": c["lat"], "lon": c["lon"], "observedAt": d["observedAt"],
                        "temperature": d.get("temperature"), "humidity": d.get("humidity"), "pressure": d.get("pressure"),
                        "dewpoint": d.get("dewpoint"), "windSpeed": d.get("windSpeed"), "windGust": d.get("windGust"),
                        "windDirection": d.get("windDirection"), "rain1h": d.get("rain1h"), "rain24h": d.get("rain24h"),
                        "visibility": d.get("visibility"), "kind": "synop"})
        return out

    # ---------- CEMADEN: pluviômetros automáticos (chuva acumulada em 24 h), dados públicos
    CEMADEN_URL = "https://resources.cemaden.gov.br/dados/311_24.json"

    def cemaden_rows(self) -> list[dict]:
        r = _get(self.CEMADEN_URL, timeout=90)
        m = re.fullmatch(r"\s*\w+\((.*)\)\s*;?\s*", r.content.decode("utf-8", "replace"), re.DOTALL)
        raw = json.loads(m.group(1) if m else r.content)
        block = raw[0] if isinstance(raw, list) and raw and isinstance(raw[0], dict) else raw if isinstance(raw, dict) else {}
        upd = str(block.get("atualizado") or "").strip()
        zone = timezone(timedelta(hours=-3))
        if upd.upper().endswith("UTC"):          # hoje vem "2026-12-22 17:40:44 UTC"
            upd, zone = upd[:-3].strip(), timezone.utc
        obs = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%Y-%m-%dT%H:%M:%S"):
            try:
                obs = datetime.strptime(upd, fmt).replace(tzinfo=zone).astimezone(timezone.utc)
                break
            except (TypeError, ValueError):
                pass
        obs_iso = (obs or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        out, seen = [], set()
        for x in block.get("estacao") or []:
            if not isinstance(x, dict):
                continue
            try:
                if int(x.get("idtipoestacao") or 0) != 1 or int(x.get("status") or 0) != 0:
                    continue
            except (TypeError, ValueError):
                continue
            la, lo = _num(x.get("latitude")), _num(x.get("longitude"))
            code = str(x.get("codestacao") or x.get("idestacao") or "").strip()
            if la is None or lo is None or not code or code in seen or not (-35.8 <= la <= 6.8 and -75.5 <= lo <= -30):
                continue
            seen.add(code)
            out.append({"id": f"CEMADEN:{code}", "network": "CEMADEN", "code": code,
                        "name": str(x.get("nomeestacao") or "Pluviômetro").strip(), "uf": (x.get("uf") or None),
                        "lat": la, "lon": lo, "observedAt": obs_iso, "rain24h": _num(x.get("acumulado")), "kind": "pluvio"})
        return out

    # ---------- Defesa Civil do RS: rede hidrometeorológica estadual (dados abertos)
    DCRS_URL = "https://redehidrometeorologica.defesacivil.rs.gov.br/graphql"

    def dcrs_query(self) -> str:
        """A API só aceita o texto exato da consulta Tags_data que o próprio site usa: lido do bundle público, cache 24 h."""
        if self._dcrs_q and time.time() - self._dcrs_q[0] < 86400:
            return self._dcrs_q[1]
        base = self.DCRS_URL.rsplit("/", 1)[0] + "/"
        page = _s.get(base, timeout=30); page.raise_for_status()
        for src in re.findall(r'<script[^>]+src=["\']([^"\']+)', page.text):
            js = _s.get(urljoin(base, src), timeout=60).text
            m = re.search(r"`\s*(query\s+Tags_data[^`]*)`", js)
            if m:
                self._dcrs_q = (time.time(), m.group(1))
                return m.group(1)
        raise RuntimeError("consulta Tags_data não encontrada no site")

    def dcrs_rows(self) -> list[dict]:
        r = _s.post(self.DCRS_URL, json={"query": self.dcrs_query()}, headers={"Accept": "application/json"}, timeout=60)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
        p = r.json()
        if p.get("errors"):
            raise RuntimeError(str(p["errors"][0].get("message"))[:120])
        tags = (p.get("data") or {}).get("tags_data")
        rows = []
        for g in tags if isinstance(tags, list) else [tags] if isinstance(tags, dict) else []:
            v = g.get("qualle_meteorologia") if isinstance(g, dict) else None
            rows += [x for x in (v if isinstance(v, list) else [v] if isinstance(v, dict) else []) if isinstance(x, dict)]
        def val(d, *path):
            for k in path:
                d = d.get(k) if isinstance(d, dict) else None
            if isinstance(d, dict):
                d = d.get("value")
            return _num(d)
        # vento já em km/h: é a unidade que o próprio site da Defesa Civil mostra para estes campos
        out = []
        for x in rows:
            pos, data, names = x.get("position") or {}, x.get("data") or {}, x.get("name") or {}
            la, lo, code = _num(pos.get("latitude")), _num(pos.get("longitude")), str(x.get("codigo") or "").strip()
            if la is None or lo is None or not code:
                continue
            if str(x.get("show")).lower() == "false":
                continue
            ts = str(x.get("timestamp") or "")
            try:
                t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                t = t if t.tzinfo else t.replace(tzinfo=timezone(timedelta(hours=-3)))  # horário de Brasília sem fuso
                obs = t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                obs = None
            out.append({"id": f"DCRS:{code}", "network": "DEFESA CIVIL RS", "code": code,
                        "name": str(names.get("local") or names.get("general") or code).strip(), "uf": "RS",
                        "lat": la, "lon": lo, "observedAt": obs,
                        "temperature": val(data, "temperatura", "atual"), "humidity": val(data, "umidade", "atual"),
                        "pressure": val(data, "pressaoatmos", "atual"), "windSpeed": val(data, "vento", "velocidade_media"),
                        "windGust": val(data, "vento", "velocidade_maxima"), "windDirection": val(data, "vento", "direcao"),
                        "rain1h": val(data, "chuva", "acumulado", "h001"), "rain24h": val(data, "chuva", "acumulado", "h024"),
                        "riverLevel": val(data, "rio", "rio_nivel"), "kind": "auto"})
        return out

    # Postos do CGE/SP: o site não publica coordenadas; posição aproximada do bairro (geocodificada uma vez, revisada à mão).
    CGE_POSTOS = [["1000887", "Penha", -23.5335, -46.5427], ["504", "Perus", -23.4075, -46.7521], ["515", "Pirituba", -23.4855, -46.7219], ["509", "Freguesia do Ó", -23.4875, -46.6951], ["510", "Santana/Tucuruvi", -23.4993, -46.6289], ["1000944", "Tremembé", -23.455, -46.611], ["1000862", "São Miguel Paulista", -23.4949, -46.4391], ["1000882", "Itaim Paulista", -23.5018, -46.3996], ["1000844", "São Mateus", -23.5983, -46.4817], ["503", "Sé - CGE", -23.5504, -46.6334], ["1000842", "Butantã", -23.5694, -46.7278], ["1000840", "Ipiranga", -23.5893, -46.6062], ["1000852", "Santo Amaro", -23.6425, -46.6999], ["1000850", "M'Boi Mirim", -23.7397, -46.7931], ["592", "Cidade Ademar", -23.673, -46.6553], ["507", "Barragem Parelheiros", -23.8273, -46.7278], ["1000300", "Marsilac", -23.9084, -46.7061], ["1000848", "Lapa", -23.5216, -46.7043], ["1000854", "Campo Limpo", -23.6362, -46.7628], ["846", "Capela do Socorro (Subprefeitura)", -23.711, -46.7], ["1000857", "Capela do Socorro", -23.6808, -46.7597], ["1000859", "Vila Formosa", -23.5661, -46.5446], ["1000860", "Mooca", -23.5607, -46.5972], ["1000864", "Itaquera", -23.5423, -46.4712], ["524", "Vila Prudente", -23.5846, -46.5834], ["540", "Vila Maria / Guilherme", -23.5132, -46.5892], ["495", "Vila Mariana", -23.5837, -46.6327], ["400", "Riacho Grande", -23.7814, -46.5281], ["1000876", "Mauá - Paço Municipal", -23.6655, -46.468], ["1000880", "Santana de Parnaíba", -23.4447, -46.9168], ["634", "Jabaquara", -23.6487, -46.6455], ["1000635", "Pinheiros", -23.5673, -46.7019]]

    def cge_rows(self) -> list[dict]:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        def one(p):
            code, name, la, lo = p
            r = _s.get(f"https://www.cgesp.org/v3/estacao.jsp?POSTO={code}", timeout=30)
            r.raise_for_status()
            v = cge_parse(r.text)
            if not v:
                return None
            return {"id": f"CGE:{code}", "network": "CGE/SP", "code": code, "name": name, "uf": "SP", "lat": la, "lon": lo,
                    "observedAt": now, "kind": "auto", **v}
        with ThreadPoolExecutor(4) as ex:
            res = list(ex.map(lambda p: _safe(one, p), self.CGE_POSTOS))
        return [r for r in res if r]

    INUMET_URL = "https://www.inumet.gub.uy/reportes/estadoActual/datos_inumet_ui_publica.mch"

    def inumet_rows(self) -> list[dict]:
        """Estações do INUMET (Uruguai) e algumas do SMN argentino: um único JSON público com as últimas 72 h."""
        d = _s.get(self.INUMET_URL, timeout=60).json()
        self._inumet_raw = d
        return inumet_parse(d, time.time())

    def stations_cycle(self) -> int:
        if time.time() - self.last_stations < 600:
            return 0
        rows, src = [], {}
        try:
            rows = self.redemet_aerodromes()
            src["REDEMET"] = {"count": len(rows), "ok": bool(rows)}
        except Exception as exc:
            log(f"REDEMET aeródromos: {exc}")
            src["REDEMET"] = {"count": 0, "ok": False}
        try:
            inmet = self.inmet_rows()
            inmet_ok = bool(inmet) and not self.inmet_down()
        except Exception as exc:
            log(f"INMET estações: {exc}")
            inmet, inmet_ok = [], False
        inmet = self.inmet_keep_last(inmet)
        src["INMET"] = {"count": len(inmet), "ok": inmet_ok}
        if inmet and not inmet_ok:
            log(f"INMET: fora do ar, mantida a última leitura de {len(inmet)} estações")
        have = {r["code"] for r in rows}
        noaa = [r for r in self.metar_rows() if r["code"] not in have]
        rows += inmet
        for name, fn in (("DEFESA CIVIL RS", self.dcrs_rows), ("CGE/SP", self.cge_rows), ("INUMET", self.inumet_rows), ("SYNOP", self.synop_rows), ("CEMADEN", self.cemaden_rows)):
            try:
                extra = fn()
                if name in ("SYNOP", "INUMET"):
                    extra = _far_from(extra, rows + noaa, km=3.0)  # aeroporto que já veio por METAR
                rows += extra
                src[name] = {"count": len(extra), "ok": bool(extra)}
            except Exception as exc:
                log(f"{name} estações: {str(exc)[:160]}")
                src[name] = {"count": 0, "ok": False}
        rows += noaa
        src["METAR (NOAA)"] = {"count": len(noaa), "ok": bool(noaa)}
        keys = ["id", "network", "code", "name", "uf", "lat", "lon", "observedAt", "temperature", "humidity", "pressure", "dewpoint",
                "windSpeed", "windGust", "windDirection", "rain1h", "rain24h", "riverLevel", "visibility", "weather", "clouds", "flightCategory", "kind"]
        payload = {"updated": iso(time.time()), "fields": keys, "rows": [[r.get(k) for k in keys] for r in rows], "sources": src}
        self.store.put("stations.json.gz", gzip.compress(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(), 6, mtime=0), "application/gzip")
        self.last_stations = time.time()
        try:
            self.history_cycle(rows)
        except Exception as exc:
            log(f"histórico das estações: {exc}")
        return len(rows)

    # ---------- histórico horário (meteogramas)
    def history_cycle(self, rows: list[dict]) -> None:
        from . import history as H
        now = time.time()
        if self.hist is None:
            h = H.History()
            for kind, name in H.FILES.items():
                try:
                    old = self.store.get(name)
                    if old:
                        log(f"histórico {kind}: {h.load(old, kind)} estações")
                except Exception as exc:
                    log(f"histórico {kind} ilegível, recomeçando: {exc}")
            self.hist = h
            self.history_backfill(rows, now)
        h = self.hist
        for r in rows:
            h.add(r, now)
        for r in inumet_series(self._inumet_raw or {}):
            h.add(r, now)
        for r in inmet_series(self._inmet_raw or []):
            h.add(r, now)
        for kind, name in H.FILES.items():
            # no máximo uma publicação a cada 20 min por arquivo
            if kind in h.changed and now - self.hist_put.get(kind, 0) > 1200:
                data = h.dump(kind, now)
                self.store.put(name, data, "application/gzip")
                self.hist_put[kind] = now
                h.changed.discard(kind)
                log(f"{name}: {len(data) // 1024} KB")

    def history_backfill(self, rows: list[dict], now: float) -> None:
        """No início de cada execução: preenche as últimas 24 h de METAR e SYNOP que faltaram enquanto o coletor esteve parado."""
        from . import history as H, synop as S
        ids = {r["code"]: r["id"] for r in rows if r.get("kind") == "metar"}
        def cyc(hh):
            return H.metar_cycle(_get(H.CYCLE_URL.format(h=hh), timeout=90).content.decode("latin-1"), ids)
        n = 0
        with ThreadPoolExecutor(4) as pool:
            for lst in pool.map(lambda x: _safe(cyc, x) or [], range(24)):
                for r in lst:
                    self.hist.add(r, now); n += 1
        wmo = {r["code"]: r["id"] for r in rows if r.get("network") == "SYNOP"}
        ref, m = datetime.now(timezone.utc), 0
        base = self.SYNOP_URL.rsplit("/", 1)[0]
        names = []
        for stamp, name in re.findall(r"(\w{3}\s+\d+\s+\d\d:\d\d)\s+(sn\.\d{4}\.txt)", _get(f"{base}/ls-l", timeout=60).text):
            try:
                mt = datetime.strptime(f"{ref.year} {stamp}", "%Y %b %d %H:%M").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if timedelta(0) <= ref - mt <= timedelta(hours=25):
                names.append(name)
        def syn(name):
            return [S.decode_report(rep, ref) for rep in S.reports(_get(f"{base}/{name}", timeout=60).text) if rep[11:13] in ("80", "81", "82", "83", "84", "85", "86", "87", "88")]
        with ThreadPoolExecutor(6) as pool:
            for lst in pool.map(lambda x: _safe(syn, x) or [], names):
                for d in lst:
                    if d and d["wmo"] in wmo:
                        self.hist.add({**d, "id": wmo[d["wmo"]], "kind": "synop"}, now); m += 1
        log(f"histórico recuperado: {n} METAR, {m} SYNOP")

    def cycle(self) -> None:
        for name, fn in (("cptec", self.cptec_cycle), ("redemet", self.redemet_cycle), ("simepar", self.simepar_cycle),
                         ("ipmet", self.ipmet_cycle), ("estações", self.stations_cycle)):
            t0 = time.time()
            try:
                n = fn()
                if n:
                    log(f"{name}: {n} novos em {time.time() - t0:.0f}s")
            except Exception as exc:
                log(f"{name} falhou: {exc}")
        up = self.flush()
        if up:
            log(f"{up} pacotes publicados")


def _merc_mid_lat(s: float, n: float) -> float:
    import math
    y = lambda lat: math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))
    return math.degrees(2 * math.atan(math.exp((y(s) + y(n)) / 2)) - math.pi / 2)


def _safe(fn, x):
    try:
        return fn(x)
    except Exception as exc:
        log(f"falha: {str(exc)[:160]}")
        return None


def _num(v):
    try:
        x = float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None
    return x if np.isfinite(x) else None


def _inmet_lines(raw: list[dict], now: datetime):
    """(código, hora UTC, campos) de cada linha horária válida."""
    for r in raw or []:
        if not isinstance(r, dict):
            continue
        g = {str(k).upper(): v for k, v in r.items()}
        code = str(g.get("CD_ESTACAO") or "").strip().upper()
        day, hour = str(g.get("DT_MEDICAO") or ""), str(g.get("HR_MEDICAO") or "").zfill(4)
        try:
            t = datetime.strptime(f"{day[:10]} {hour[:4]}", "%Y-%m-%d %H%M").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if code and t <= now + timedelta(minutes=30):
            yield code, t, g


def _inmet_values(g: dict) -> dict:
    """Vento do INMET vem em m/s; no site tudo é km/h."""
    ms = lambda v: round(v * 3.6, 1) if v is not None else None
    return {"temperature": _num(g.get("TEM_INS")), "humidity": _num(g.get("UMD_INS")), "pressure": _num(g.get("PRE_INS")), "dewpoint": _num(g.get("PTO_INS")),
            "windSpeed": ms(_num(g.get("VEN_VEL"))), "windGust": ms(_num(g.get("VEN_RAJ"))), "windDirection": _num(g.get("VEN_DIR")), "rain1h": _num(g.get("CHUVA"))}


def inmet_series(raw: list[dict], now: datetime | None = None) -> list[dict]:
    """Todas as horas de todas as estações, para o histórico (meteograma e extremos)."""
    now = now or datetime.now(timezone.utc)
    out = []
    for code, t, g in _inmet_lines(raw, now):
        values = _inmet_values(g)
        if any(x is not None for x in values.values()):
            out.append({"id": f"INMET:{code}", "kind": "auto", "observedAt": t.strftime("%Y-%m-%dT%H:%M:%SZ"), **values})
    return out


def inmet_stations(raw: list[dict], now: datetime | None = None) -> list[dict]:
    """Última observação de cada estação automática do INMET, com chuva de 1 h e 24 h.

    ``raw`` são as linhas horárias de /estacao/dados/AAAA-MM-DD (hora em UTC, "HHMM").
    """
    now = now or datetime.now(timezone.utc)
    per: dict[str, list[tuple[datetime, dict]]] = {}
    for code, t, g in _inmet_lines(raw, now):
        per.setdefault(code, []).append((t, g))
    out = []
    for code, obs in per.items():
        obs.sort(key=lambda x: x[0])
        # mais recente com temperatura (as horas futuras do dia vêm vazias)
        latest = next(((t, g) for t, g in reversed(obs) if _num(g.get("TEM_INS")) is not None), None)
        if not latest:
            continue
        t, g = latest
        lat, lon = _num(g.get("VL_LATITUDE")), _num(g.get("VL_LONGITUDE"))
        if lat is None or lon is None or not (-60 < lat < 15 and -90 < lon < -25):
            continue
        rain = [(_t, _num(_g.get("CHUVA"))) for _t, _g in obs if t - timedelta(hours=24) < _t <= t]
        rain24 = [v for _, v in rain if v is not None]
        out.append({
            "id": f"INMET:{code}", "network": "INMET", "code": code,
            "name": str(g.get("DC_NOME") or code).strip().title(), "uf": g.get("UF"),
            "lat": lat, "lon": lon, "observedAt": t.strftime("%Y-%m-%dT%H:%M:%SZ"), **_inmet_values(g),
            "rain24h": round(sum(rain24), 1) if len(rain24) >= 12 else None,
            "riverLevel": None, "visibility": None, "weather": None, "kind": "auto",
        })
    return out


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None


_DIRS = {d: i * 22.5 for i, d in enumerate("N NNE NE ENE E ESE SE SSE S SSW SW WSW W WNW NW NNW".split())}


def cge_parse(page: str) -> dict:
    """Página de um posto do CGE: valores 'Atual' de temperatura e umidade, vento e rajada (km/h)."""
    t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))
    def f(rx):
        m = re.search(rx, t)
        return _num(m.group(1).replace(",", ".")) if m else None
    out = {"temperature": f(r"Atual:\s*(-?[\d.,]+)\s*[^\s\d%]{0,3}\s*C\b"), "humidity": f(r"Atual:\s*([\d.,]+)\s*%"),
           "windSpeed": f(r"Velocidade:\s*([\d.,]+)\s*km/h"), "windGust": f(r"Rajada:\s*([\d.,]+)\s*km/h")}
    m = re.search(r"Dire\S*o:\s*([NSEWO]{1,3})\b", t)
    if m:
        out["windDirection"] = _DIRS.get(m.group(1).replace("O", "W"))
    return out if out["temperature"] is not None or out["humidity"] is not None else {}


def inumet_series(d: dict) -> list[dict]:
    """Todas as horas do arquivo do INUMET (72 h), para o histórico dos meteogramas."""
    ests, vars_, fechas, obs = d.get("estaciones") or [], d.get("variables") or [], d.get("fechas") or [], d.get("observaciones") or []
    names = {"TempAire": "temperature", "HumRelativa": "humidity", "TempPtoRocio": "dewpoint", "PresAtmMar": "pressure",
             "IntViento": "windSpeed", "IntRafaga": "windGust", "DirViento": "windDirection", "precipHoraria": "rain1h"}
    rows: dict[tuple[int, int], dict] = {}
    for v, o in zip(vars_, obs):
        f = names.get(str(v.get("idStr") or ""))
        if not f:
            continue
        idx = o.get("iFechas") or []
        for si, serie in enumerate(o.get("datos") or []):
            if si >= len(ests):
                break
            for k, raw in zip(idx, serie or []):
                val = _num(raw)
                if val is None or not 0 <= k < len(fechas):
                    continue
                row = rows.setdefault((si, k), {"id": f"INUMET:{ests[si].get('id')}", "kind": "auto", "observedAt": str(fechas[k])})
                row[f] = val   # vento: o arquivo diz "nudos", mas os valores são km/h (METAR do mesmo aeroporto x 1,852)
    return list(rows.values())


def inumet_parse(d: dict, now: float) -> list[dict]:
    """observaciones[v].datos[estação][k] com data fechas[iFechas[k]]; pega o último valor de cada variável (até 3 h)."""
    ests, vars_, fechas, obs = d.get("estaciones") or [], d.get("variables") or [], d.get("fechas") or [], d.get("observaciones") or []
    times = []
    for f in fechas:
        try:
            times.append(datetime.fromisoformat(str(f)).timestamp())
        except ValueError:
            times.append(None)
    latest: dict[int, dict] = {}
    for v, o in zip(vars_, obs):
        key = str(v.get("idStr") or "")
        idx = o.get("iFechas") or []
        for si, serie in enumerate(o.get("datos") or []):
            for k in range(min(len(idx), len(serie or [])) - 1, -1, -1):
                val = _num(serie[k])
                t = times[idx[k]] if 0 <= idx[k] < len(times) else None
                if val is not None and t and now - t < 3 * 3600:
                    cur = latest.setdefault(si, {})
                    cur[key] = val
                    cur["_t"] = max(cur.get("_t", 0), t)
                    break
    out = []
    for si, v in latest.items():
        if si >= len(ests):
            continue
        e = ests[si]
        la, lo = _num(e.get("latitud")), _num(e.get("longitud"))
        if la is None or lo is None or ("TempAire" not in v and "HumRelativa" not in v and "IntViento" not in v):
            continue
        code = str(e.get("codigoOMM") or e.get("idOACI") or e.get("idStr") or e.get("id"))
        pres = v.get("PresAtmMar", v.get("PresAtmEst"))
        out.append({"id": f"INUMET:{e.get('id')}", "network": "INUMET", "code": code,
                    "name": str(e.get("displayNamePublic") or e.get("nombre") or code).strip(),
                    "uf": "UY" if str(e.get("gerencia") or "").upper() != "SMN" else "AR", "lat": la, "lon": lo,
                    "observedAt": datetime.fromtimestamp(v["_t"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "temperature": v.get("TempAire"), "humidity": v.get("HumRelativa"), "dewpoint": v.get("TempPtoRocio"),
                    "pressure": pres, "windSpeed": v.get("IntViento"), "windGust": v.get("IntRafaga"),
                    "windDirection": v.get("DirViento"), "visibility": (v["Visibilidad"] * 1000 if v.get("Visibilidad") is not None else None),
                    "rain1h": v.get("precipHoraria"), "kind": "auto" if e.get("tipoAutomatica") else "synop"})
    return out


def _far_from(rows: list[dict], others: list[dict], km: float) -> list[dict]:
    """Remove de rows as estações a menos de km de alguma de others (duplicatas)."""
    import math
    cell = {}
    for o in others:
        if o.get("lat") is None or o.get("lon") is None:
            continue
        cell.setdefault((math.floor(o["lat"] * 10), math.floor(o["lon"] * 10)), []).append(o)
    out = []
    for r in rows:
        la, lo = r["lat"], r["lon"]
        near = False
        ci, cj = math.floor(la * 10), math.floor(lo * 10)
        for dla in (-1, 0, 1):
            for dlo in (-1, 0, 1):
                for o in cell.get((ci + dla, cj + dlo), []):
                    dx = (o["lon"] - lo) * 111.32 * math.cos(math.radians(la)); dy = (o["lat"] - la) * 110.57
                    if dx * dx + dy * dy < km * km:
                        near = True
        if not near:
            out.append(r)
    return out

