"""Mapas prontos e leves de todos os modelos, para a comparação lado a lado do site.

A página antiga baixava o quadro inteiro de cada modelo (todas as variáveis) a cada
horário. Aqui o arquivo dos meteogramas (``mg_*``), que já tem todas as variáveis e
horários da rodada, vira um arquivo de mapas: cada variável e horário é uma imagem de
8 bits numa grade regular em Mercator, com todos os horários da variável em sequência.
O navegador baixa um trecho só e anima sem novos pedidos.

Arquivo ``mp_<chave>_<versão>.bin`` ("MPC1"):
  0  "MPC1"
  4  uint32  tamanho do JSON
  8  JSON    {id, init, hours, nx, ny, box:[oeste, sul, leste, norte], vars:{nome:{k,a,b,o,n}}}
  .. imagens zlib; posições a partir do fim do JSON: a variável começa em ``o`` e ``n`` traz o
     tamanho de cada horário.
Imagem: uint8 [ny, nx], linha 0 = norte, cada linha em diferença (módulo 256). Código 0 = sem
dado. Valor: k "l" -> a + b*código; k "q" -> b*código².
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import json
import math
import re
import time
import zlib
from pathlib import Path

import numpy as np

from .meteogramas import NODATA

FORMAT = "mpc1"
PREFIX = "mp:"
MAX_SIDE = 560                   # pontos no lado maior da imagem
KEEP_AFTER_END = 12 * 3600       # rodada encerrada há mais de 12 h sai da comparação

SKIP = {"g-ecmwf-eps"}            # só traz probabilidades: nada para comparar em mapa

# nome -> (tipo, a, b)
CODES = {
    "dbz": ("l", 0, .5), "pr": ("q", 0, .004), "acc": ("q", 0, .009), "r24": ("q", 0, .009),
    "t2": ("l", -40, .35), "td2": ("l", -45, .35), "rh2": ("l", 0, .5), "ws": ("l", -1, 1), "gust": ("l", -1, 1),
    "cape": ("l", -25, 25), "shr6": ("l", 0, .3), "srh3": ("l", -805, 5), "stp": ("l", -12.7, .1),
    "pwat": ("l", 0, .35), "mslp": ("l", 950, .4), "t850": ("l", -40, .35), "gh500": ("l", 4800, 5), "cloud": ("l", -1, 1),
}


def _inflate(raw: bytes) -> np.ndarray:
    b = np.frombuffer(zlib.decompress(raw), np.uint8)
    m = len(b) // 2
    d = np.empty((m, 2), np.uint8)
    d[:, 0], d[:, 1] = b[:m], b[m:]
    return d.reshape(-1).view("<i2")


def unpack(blob: bytes, wanted: set[str]) -> tuple[dict, dict[str, np.ndarray], np.ndarray, np.ndarray]:
    """Arquivo de meteogramas -> variáveis int16 [hora, y, x] e a grade (lat, lon em 2D)."""
    if blob[:4] != b"MGC1":
        raise ValueError("arquivo de meteogramas fora do formato")
    n = int.from_bytes(blob[4:8], "little")
    head = json.loads(blob[8:8 + n])
    ny, nx, th, tw, tny, tnx = (head[k] for k in ("ny", "nx", "th", "tw", "tny", "tnx"))
    at, nt, nh = 8 + n, tny * tnx, len(head["hours"])
    offs = np.frombuffer(blob, "<u4", nt + 1, at)
    at += 4 * (nt + 1)
    curved = head["grid"]["kind"] == "pts"
    centers = None
    if curved:
        centers = np.frombuffer(blob, "<i2", nt * 2, at).reshape(-1, 2) / 100
        at += nt * 4
        lat, lon = np.empty((ny, nx)), np.empty((ny, nx))
    else:
        g = head["grid"]
        lat, lon = np.meshgrid(g["lat0"] + g["dlat"] * np.arange(ny), g["lon0"] + g["dlon"] * np.arange(nx), indexing="ij")
    pick = [(i, v[0]) for i, v in enumerate(head["vars"]) if v[0] in wanted]
    out = {name: np.empty((nh, ny, nx), np.int16) for _i, name in pick}
    nv = len(head["vars"])

    def tile(k: int) -> None:
        tj, ti = divmod(k, tnx)
        y, x = slice(tj * th, min((tj + 1) * th, ny)), slice(ti * tw, min((ti + 1) * tw, nx))
        h, w = y.stop - y.start, x.stop - x.start
        d = _inflate(blob[at + offs[k]: at + offs[k + 1]])
        if curved:
            cell = d[:h * w * 2].reshape(2, h, w) / 1e4
            lat[y, x], lon[y, x] = cell[0] + centers[k, 0], cell[1] + centers[k, 1]
            d = d[h * w * 2:]
        d = d.reshape(nv, h * w, nh)
        for i, name in pick:
            out[name][:, y, x] = np.cumsum(d[i], axis=1, dtype=np.int64).astype(np.int16).T.reshape(nh, h, w)

    with cf.ThreadPoolExecutor(4) as pool:
        list(pool.map(tile, range(nt), chunksize=64))
    return head, out, lat, lon


def merc(lat):
    return np.log(np.tan(np.pi / 4 + np.radians(lat) / 2))


def target(lat: np.ndarray, lon: np.ndarray) -> tuple[np.ndarray, list[float]]:
    """Índice do ponto do modelo mais próximo de cada pixel (-1 fora do domínio) e a caixa."""
    ny, nx = lat.shape
    w, e, s, n = float(lon.min()), float(lon.max()), float(lat.min()), float(lat.max())
    my0, my1 = float(merc(s)), float(merc(n))
    step = float(np.median(np.abs(np.diff(lon, axis=1))))
    W = max(2, int(round((e - w) / step)) + 1)
    H = max(2, int(round((my1 - my0) / math.radians(step))) + 1)
    f = min(1.0, MAX_SIDE / max(W, H))
    W, H = max(2, int(W * f)), max(2, int(H * f))
    idx = np.full((H, W), -1, np.int64)
    best = np.full((H, W), np.inf)
    # espalha a grade do modelo, três vezes mais fina, sobre os pixels
    k = 3
    yy, xx = np.arange((ny - 1) * k + 1) / k, np.arange((nx - 1) * k + 1) / k
    y0, x0 = np.minimum(yy.astype(int), ny - 2), np.minimum(xx.astype(int), nx - 2)
    fy, fx = (yy - y0)[:, None], (xx - x0)[None, :]

    def fine(a):
        return ((a[y0][:, x0] * (1 - fx) + a[y0][:, x0 + 1] * fx) * (1 - fy) + (a[y0 + 1][:, x0] * (1 - fx) + a[y0 + 1][:, x0 + 1] * fx) * fy)

    px = (fine(lon) - w) / (e - w) * (W - 1)
    py = (my1 - merc(fine(lat))) / (my1 - my0) * (H - 1)
    ix, iy = np.rint(px).astype(int), np.rint(py).astype(int)
    src = np.rint(yy).astype(int)[:, None] * nx + np.rint(xx).astype(int)[None, :]
    flat = (iy * W + ix).ravel()
    dist = ((px - ix) ** 2 + (py - iy) ** 2).ravel()
    order = np.argsort(-dist, kind="stable")          # o mais próximo é gravado por último
    idx.ravel()[flat[order]] = np.broadcast_to(src, px.shape).ravel()[order]
    best.ravel()[flat[order]] = dist[order]
    # meia célula para fora do centro dos pontos da borda
    hx, hy = (e - w) / (W - 1) / 2, (my1 - my0) / (H - 1) / 2
    inv = lambda m: math.degrees(2 * math.atan(math.exp(m)) - math.pi / 2)  # noqa: E731
    return idx, [round(w - hx, 5), round(inv(my0 - hy), 5), round(e + hx, 5), round(inv(my1 + hy), 5)]


def encode(name: str, values: np.ndarray) -> np.ndarray:
    kind, a, b = CODES[name]
    bad = ~np.isfinite(values)
    v = np.where(bad, 0, values)
    code = np.sqrt(np.maximum(v, 0) / b) if kind == "q" else (v - a) / b
    out = np.clip(np.rint(code), 1, 255).astype(np.uint8)
    out[bad] = 0
    return out


def decode(name: str, code: np.ndarray) -> np.ndarray:
    kind, a, b = CODES[name]
    c = code.astype(np.float64)
    return np.where(code == 0, np.nan, b * c * c if kind == "q" else a + b * c)


def derive(head: dict, raw: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """Variáveis do meteograma -> as do mapa, em float32 e nas unidades mostradas no site."""
    scale = dict((v[0], v[1]) for v in head["vars"])

    def val(name):
        v = raw[name].astype(np.float32) * scale[name]
        v[raw[name] == NODATA] = np.nan
        return v

    out: dict[str, np.ndarray] = {}
    for name in ("dbz", "t2", "td2", "rh2", "shr6", "srh3", "stp", "pwat", "mslp", "t850", "gh500", "cloud"):
        if name in raw:
            out[name] = val(name)
    if "u10" in raw and "v10" in raw:
        out["ws"] = np.hypot(val("u10"), val("v10")) * 3.6
    elif "ws10" in raw:
        out["ws"] = val("ws10") * 3.6
    for name in ("gust", "wmax"):
        if name in raw and "gust" not in out:
            out["gust"] = val(name) * 3.6
    for name in ("mlcape", "sbcape", "cape"):
        if name in raw and "cape" not in out:
            out["cape"] = val(name)
    if "pr" in raw:
        hours = np.asarray(head["hours"], float)
        pr = val("pr")
        total = np.cumsum(np.nan_to_num(pr, nan=0.0), axis=0, dtype=np.float32)
        out["acc"] = total
        if np.median(np.diff(hours)) <= 1.01:
            out["pr"] = pr
        if hours[-1] >= 48:
            r24 = np.full_like(total, np.nan)
            for k, h in enumerate(hours):
                if h >= 24:
                    j = int(np.searchsorted(hours, h - 24))
                    r24[k] = total[k] - total[j]
            out["r24"] = r24
    return out


SOURCES = {"dbz", "t2", "td2", "rh2", "u10", "v10", "ws10", "gust", "wmax", "mlcape", "sbcape", "cape", "shr6", "srh3", "stp",
           "pwat", "mslp", "t850", "gh500", "cloud", "pr"}


def _image(args) -> bytes:
    name, field, idx = args
    code = encode(name, field.ravel()[np.maximum(idx, 0)])
    code[idx < 0] = 0
    d = code.copy()
    d[:, 1:] = code[:, 1:] - code[:, :-1]             # módulo 256
    return zlib.compress(d.tobytes(), 7)


def build(blob: bytes) -> tuple[bytes, int]:
    """Arquivo de meteogramas -> (arquivo de mapas, tamanho do cabeçalho)."""
    head, raw, lat, lon = unpack(blob, SOURCES)
    idx, box = target(lat, lon)
    fields = derive(head, raw)
    del raw
    body, info, off = [], {}, 0
    with cf.ThreadPoolExecutor(4) as pool:            # numpy e zlib soltam o GIL
        for name in [n for n in CODES if n in fields]:
            if not np.isfinite(fields[name]).any():
                continue
            imgs = list(pool.map(_image, [(name, f, idx) for f in fields.pop(name)]))
            kind, a, b = CODES[name]
            info[name] = {"k": kind, "a": a, "b": b, "o": off, "n": [len(i) for i in imgs]}
            off += sum(len(i) for i in imgs)
            body += imgs
    if not info:
        raise ValueError("nenhuma variável de mapa")
    top = {"id": head["id"], "init": head["init"], "hours": head["hours"], "nx": idx.shape[1], "ny": idx.shape[0], "box": box, "vars": info}
    hb = json.dumps(top, ensure_ascii=False, separators=(",", ":")).encode()
    prefix = b"MPC1" + len(hb).to_bytes(4, "little") + hb
    return prefix + b"".join(body), len(prefix)


def read_map(blob: bytes, name: str, k: int) -> tuple[dict, np.ndarray]:
    """Referência em Python do que o navegador faz (usada nos testes)."""
    n = int.from_bytes(blob[4:8], "little")
    head = json.loads(blob[8:8 + n])
    v = head["vars"][name]
    at = 8 + n + v["o"] + sum(v["n"][:k])
    d = np.frombuffer(zlib.decompress(blob[at: at + v["n"][k]]), np.uint8).reshape(head["ny"], head["nx"])
    return head, decode(name, np.cumsum(d, axis=1, dtype=np.uint8))


def _over(init: str, last: int) -> bool:
    t = dt.datetime.fromisoformat(init.replace("Z", "+00:00")).timestamp()
    return t + last * 3600 < time.time() - KEEP_AFTER_END


def update(pub, deadline: float, only: set[str] | None = None, log=print) -> int:
    """Refaz os mapas dos modelos cuja rodada mudou e tira do ar as encerradas."""
    products, done = pub.pointer["products"], 0
    for key in [k for k in products if k.startswith(PREFIX)]:
        mg = products.get("mg:" + key[len(PREFIX):])
        if not mg or _over(mg["init"], mg["last"]):
            pub.retire(products.pop(key).get("files", []))
            pub.commit()
    for key in sorted(k for k in products if k.startswith("mg:")):
        mid, mg = key[3:], products[key]
        if mid in SKIP or (only is not None and mid not in only) or _over(mg["init"], mg["last"]):
            continue
        source, old = f"{FORMAT}|{mg['file']}", products.get(PREFIX + mid)
        if old and old.get("source") == source:
            continue
        if time.time() > deadline:
            log("mapas: tempo esgotado; o resto fica para a próxima execução")
            break
        t0 = time.time()
        try:
            blob = pub.store.get(mg["file"])
            if not blob:
                raise FileNotFoundError(mg["file"])
            built, size = build(blob)
        except Exception as exc:  # noqa: BLE001 - um modelo com problema não para os outros
            log(f"{mid}: mapas falharam ({type(exc).__name__}: {exc})")
            continue
        name = f"mp_{re.sub(r'[^a-z0-9]+', '-', mid.lower())}_{int(t0)}.bin"
        path = Path(pub.work) / name
        path.write_bytes(built)
        pub.upload([path])
        if old:
            pub.retire(old.get("files", []))
        products[PREFIX + mid] = {"kind": "mp", "file": name, "files": [name], "head": size, "source": source,
                                  "init": mg["init"], "first": mg["first"], "last": mg["last"]}
        pub.commit()
        done += 1
        log(f"{mid}: mapas, {len(built) / 1e6:.1f} MB em {time.time() - t0:.0f}s")
    return done
