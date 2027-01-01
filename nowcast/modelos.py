"""Pré-processamento dos modelos (WRF e globais) para o site.

Hoje o site pede /api/data/... e o backend no Render baixa a publicação do
modelo e converte na hora (o .npz de um horário WRF tem 20-40 MB; um arquivo
global tem 12-34 MB de JSON). Aqui a mesma conversão (código do próprio backend,
``wrf_adapter``) roda uma vez por rodada, no GitHub, e o resultado vai para a
release ``modelos-data`` deste repositório. O Worker da Cloudflare lê dali com
pedidos de intervalo (Range) e só recorre ao Render se faltar algum arquivo.

Arquivos na release
  modelos-a.json / modelos-b.json   ponteiro (escrito alternadamente: sempre há um
                                    inteiro enquanto o outro é trocado)
  mg_<chave>_<versão>.bin           séries por ponto dos meteogramas (ver meteogramas.py);
                                    no ponteiro ficam em "mg:<modelo>"
  mp_<chave>_<versão>.bin           mapas prontos da comparação lado a lado (ver mapas.py), "mp:<modelo>"
  c3_<chave>_<versão>.bin           volumes 3D das tempestades do WRF (ver celulas3d.py), "c3:<produto>"
  idx_<chave>_<versão>.json         índice: caminho público -> onde está o conteúdo
  mpk_<chave>_<versão>_<n>.bin      pacotes com os arquivos convertidos (sem cabeçalho)

Entradas do índice (``entries[caminho]``):
  ["p", pacote, início, tamanho, content-type]   arquivo pronto dentro de um pacote
  ["n", pacote, início, tamanho, tamanho_cab]    arquivo global por variável (NWX1)
  ["w", pacote, início, tamanho, tamanho_cab]    quadro WRF por variável (WRX1)
  ["u", url, tamanho, content-type]              arquivo original servido como está
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import functools
import gzip
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("SIDERAL_ADAPTER_CACHE", str(Path(tempfile.gettempdir()) / "sideral-adapter-cache"))
os.environ.setdefault("SIDERAL_ADAPTER_CACHE_BYTES", str(3 * 1024 ** 3))

import numpy as np  # noqa: E402

from . import wrf_adapter as A  # noqa: E402
from . import mm_adapter as MM  # noqa: E402
from . import meteogramas as MG  # noqa: E402
from . import celulas3d as C3  # noqa: E402
from . import mapas as MP  # noqa: E402
from .public_response import sanitize_public_payload  # noqa: E402
from .publish import LocalStore, ReleaseStore  # noqa: E402

TAG = "modelos-data"
POINTERS = ("modelos-a.json", "modelos-b.json")
PACK_MAX = 280 * 1024 * 1024
TRASH_DELAY = 45 * 60          # arquivos substituídos somem 45 min depois
WORKERS = max(1, min(4, os.cpu_count() or 1))

A._prefetch = lambda *a, **k: None   # no runner a conversão já percorre todos os horários

_orig_get = A._http_get
_token = os.environ.get("GITHUB_TOKEN") or ""
_token_ok = bool(_token)


def _http_get(url: str, timeout=(8, 60)) -> bytes:
    """raw.githubusercontent com o token do job (limite por token, não pelo IP
    compartilhado do runner); se o token não servir, segue sem ele."""
    global _token_ok
    if _token_ok and url.startswith("https://raw.githubusercontent.com/"):
        A._session.headers["Authorization"] = "token " + _token
        try:
            return _orig_get(url, timeout)
        except FileNotFoundError:
            pass  # arquivo inexistente ou token recusado: tenta sem o token
        finally:
            A._session.headers.pop("Authorization", None)
        body = _orig_get(url, timeout)   # se também falhar, o arquivo não existe (token segue valendo)
        _token_ok = False
        log("token não vale para o raw; seguindo sem ele")
        return body
    return _orig_get(url, timeout)


A._http_get = _http_get


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), "[modelos]", msg, flush=True)


def _json_public(body: bytes) -> bytes:
    """O que o backend faz com todo JSON pequeno antes de responder."""
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return body
    return json.dumps(sanitize_public_payload(data), ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _direct_url(entry: dict) -> str | None:
    parts = entry.get("parts") or []
    if len(parts) != 1:
        return None
    part = parts[0]
    return part.get("releaseUrl") or part.get("url") or None


# ----------------------------------------------------------------------------
# Pacotes
# ----------------------------------------------------------------------------
class PackWriter:
    def __init__(self, work: Path, key: str, version: int):
        self.work, self.key, self.version = work, key, version
        self.files: list[Path] = []
        self.fh = None
        self.size = 0
        self.entries: dict[str, list] = {}

    def _name(self, n: int) -> str:
        return f"mpk_{self.key}_{self.version}_{n}.bin"

    def _open_new(self) -> None:
        if self.fh:
            self.fh.close()
        path = self.work / self._name(len(self.files))
        self.files.append(path)
        self.fh = open(path, "wb")
        self.size = 0

    def add(self, path: str, data: bytes, ctype: str, kind: str = "p", head_len: int = 0) -> None:
        if self.fh is None or (self.size and self.size + len(data) > PACK_MAX):
            self._open_new()
        off = self.size
        self.fh.write(data)
        self.size += len(data)
        name = self.files[-1].name
        self.entries[path] = [kind, name, off, len(data), head_len if kind in ("n", "w") else ctype]

    def alias(self, path: str, other: str) -> None:
        self.entries[path] = list(self.entries[other])

    def close(self) -> list[Path]:
        if self.fh:
            self.fh.close()
            self.fh = None
        return [p for p in self.files if p.stat().st_size > 0]


def _safe_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


# ----------------------------------------------------------------------------
# Global: arquivo F###.json.gz -> NWX1 (todas as variáveis, cada uma com posição)
# O Worker lê o cabeçalho, escolhe as variáveis pedidas (?sel=) e monta o mesmo
# SDB2 que o backend devolve hoje.
# ----------------------------------------------------------------------------
def nwp_entry(gz_bytes: bytes) -> tuple[bytes, int]:
    text = gzip.decompress(gz_bytes)
    head = {"schema": "sideral-nwp-index-v1", "metadata": None, "grids": {}, "gridOrder": [], "fields": []}
    blocks: list[bytes] = []
    off = 0
    at = text.find(b'"metadata"')
    if at >= 0:
        colon = text.index(b":", at)
        head["metadata"] = A._DECODER.raw_decode(text[colon + 1: colon + 1 + 200000].decode("utf-8", "ignore").lstrip())[0]
    fields_at = text.find(b'"fields"')
    grids_at = text.find(b'"grids"')
    if fields_at < 0 or grids_at < 0:
        raise ValueError("formato NWP inesperado")

    pos = fields_at
    while True:
        vk = text.find(b'"values"', pos)
        if vk < 0:
            break
        obj_start = text.rfind(b"{", fields_at, vk)
        arr_start = text.index(b"[", vk)
        span = A._array_span(text, arr_start)
        obj_end = text.index(b"}", span[1])
        meta = A._strip_values(text[obj_start:obj_end + 1], b"values", (span[0] - obj_start, span[1] - obj_start))
        pos = obj_end + 1
        values = A._numbers(text[span[0] + 1:span[1]])
        finite = values[np.isfinite(values)]
        peak = float(np.percentile(np.abs(finite), 99)) if finite.size else 1.0
        decimals = int(np.clip(3 - np.floor(np.log10(peak or 1.0)), 1, 8))
        info, blob = A._bin_flat(values, decimals)
        meta.pop("values", None)
        key = "|".join((str(meta.get("short_name")), str(meta.get("level_type")), str(meta.get("level"))))
        head["fields"].append({**meta, "__enc": info, "__off": [off, len(blob)], "__key": key})
        blocks.append(blob)
        off += len(blob)

    gpos = grids_at
    while True:
        lk = text.find(b'"latitudes"', gpos, fields_at if fields_at > grids_at else len(text))
        if lk < 0:
            break
        obj_start = text.rfind(b"{", grids_at, lk)
        id_end = text.rfind(b'":', grids_at, obj_start)
        id_start = text.rfind(b'"', grids_at, id_end)
        grid_id = text[id_start + 1:id_end].decode()
        la = A._array_span(text, text.index(b"[", lk))
        lo_key = text.index(b'"longitudes"', la[1])
        lo = A._array_span(text, text.index(b"[", lo_key))
        obj_end = text.index(b"}", lo[1])
        gpos = obj_end + 1
        small = text[obj_start:la[0]] + b"[]" + text[la[1] + 1:lo[0]] + b"[]" + text[lo[1] + 1:obj_end + 1]
        gmeta = json.loads(small)
        enc, offs = {}, []
        for name, span in (("latitudes", la), ("longitudes", lo)):
            info, blob = A._bin_flat(A._numbers(text[span[0] + 1:span[1]]), 4)
            enc[name] = info
            offs += [off, len(blob)]
            blocks.append(blob)
            off += len(blob)
        gmeta["__enc"] = enc
        gmeta["__off"] = offs
        head["grids"][grid_id] = gmeta
        head["gridOrder"].append(grid_id)
    head_bytes = json.dumps(head, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    prefix = b"NWX1" + len(head_bytes).to_bytes(4, "little") + head_bytes
    return prefix + b"".join(blocks), len(prefix)


def assemble_sdb2(entry: bytes, sel: set[tuple[str, str, str]] | None) -> bytes:
    """Referência em Python do que o Worker faz (usada nos testes)."""
    head_len = int.from_bytes(entry[4:8], "little")
    head = json.loads(entry[8:8 + head_len])
    base = 8 + head_len
    out_fields, field_blocks, grids_used = [], [], set()
    for f in head["fields"]:
        key = tuple(f["__key"].split("|", 2))
        if sel is not None and key not in sel and key[0] not in {"10u", "10v"}:
            continue
        o, n = f["__off"]
        meta = {k: v for k, v in f.items() if k not in ("__off", "__key")}
        out_fields.append(meta)
        field_blocks.append(entry[base + o: base + o + n])
        grids_used.add(f.get("grid_id"))
    grids, grid_blocks = {}, []
    for gid in head["gridOrder"]:
        if gid not in grids_used:
            continue
        g = head["grids"][gid]
        grids[gid] = {k: v for k, v in g.items() if k != "__off"}
        lo1, ln1, lo2, ln2 = g["__off"]
        grid_blocks += [entry[base + lo1: base + lo1 + ln1], entry[base + lo2: base + lo2 + ln2]]
    out = {"schema": "sideral-nwp-bin-v1", "metadata": head["metadata"], "grids": grids, "fields": out_fields}
    hb = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return b"SDB2" + len(hb).to_bytes(4, "little") + hb + b"".join(grid_blocks) + b"".join(field_blocks)


# ----------------------------------------------------------------------------
# WRF: quadro .npz -> WRX1 (cada variável em um bloco, com o grupo de apelidos)
# O Worker escolhe as variáveis pedidas (?fields=) com a mesma regra do backend
# (_select_fields + BIN_BASE_FIELDS + apelidos) e monta o SDB1.
# ----------------------------------------------------------------------------
WRX_FORMAT = "wrx1"


def wrf_entry(product: str, hour: int) -> tuple[bytes, int]:
    meta, frames = A._wrf_meta(product)
    frame = next((f for f in frames if f["_hour"] == hour), None)
    if frame is None:
        raise FileNotFoundError(f"F{hour:03d}")
    fields, (nx, ny) = A._npz_fields(product, frame)
    order = list(fields)
    gid: dict[str, int] = {}
    reps: dict[int, int] = {}
    groups, blocks, off = [], [], 0
    for name in order:
        key = id(fields[name])
        if key in reps:
            gid[name] = reps[key]
            continue
        decimals = 3 if name in {"lat", "lon"} else A._decimals(np.asarray(fields[name], dtype=np.float64))
        info, blob = A._bin_field(fields[name], ny, nx, decimals)
        reps[key] = gid[name] = len(groups)
        groups.append({**info, "off": off, "len": len(blob), "first": name})
        blocks.append(blob)
        off += len(blob)
    base = {
        "schema": "sideral-frame-bin-v1", "model": A._source_key(meta, product), "modelName": meta.get("model"),
        "productId": product, "resolutionKm": meta.get("resolutionKm"), "reflectivitySource": "REFL_10CM_NATIVE",
        "nativeGrid": True, "gridX": nx, "gridY": ny, "forecastHour": hour, "initTime": meta["_init"],
        "validTime": frame["_valid"],
    }
    head = {"format": WRX_FORMAT, "base": base, "order": order, "gid": gid, "groups": groups,
            "frameBase": list(A.FRAME_BASE_FIELDS), "binBase": list(A.BIN_BASE_FIELDS),
            "binDerived": sorted(A.BIN_DERIVED), "aliasSources": {k: list(v) for k, v in A.ALIAS_SOURCES.items()}}
    hb = json.dumps(head, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    prefix = b"WRX1" + len(hb).to_bytes(4, "little") + hb
    return prefix + b"".join(blocks), len(prefix)


def assemble_sdb1(entry: bytes, wanted: tuple[str, ...] | None) -> bytes:
    """Referência em Python do que o Worker faz com ?fields= (usada nos testes)."""
    json_len = int.from_bytes(entry[4:8], "little")
    head = json.loads(entry[8:8 + json_len])
    base_at = 8 + json_len
    order, gid, groups = head["order"], head["gid"], head["groups"]
    present = set(order)
    if wanted and not any(n not in present for n in wanted):
        keep = set(head["frameBase"]) | set(wanted)
        for alias, sources in head["aliasSources"].items():
            if alias in keep or any(src in keep for src in sources):
                keep.add(alias)
                keep.update(sources)
        selected = [n for n in order if n in keep]
    else:
        selected = list(order)
    derived = set(head["binDerived"])
    names = [n for n in selected if n not in derived]
    for b in head["binBase"]:
        if b in present and b not in names:
            names.append(b)
    seen, unique = set(), []
    for n in names:
        if gid[n] in seen:
            continue
        seen.add(gid[n]); unique.append(n)
    header = dict(head["base"])
    header["fields"] = []
    header["aliases"] = {n: next((o for o in unique if gid[o] == gid[n]), None) for n in names if n not in unique}
    blobs = []
    for n in unique:
        g = groups[gid[n]]
        header["fields"].append({"name": n, "decimals": g["decimals"], "delta": g["delta"],
                                 "nanBytes": g["nanBytes"], "bytes": g["bytes"]})
        blobs.append(entry[base_at + g["off"]: base_at + g["off"] + g["len"]])
    # mesma ordem de chaves do backend: ... validTime, fields, aliases
    hb = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return b"SDB1" + len(hb).to_bytes(4, "little") + hb + b"".join(blobs)


def _nwp_job(path: str, series: bool = False) -> tuple[str, bytes, int, tuple | None]:
    data, head_len = nwp_entry(A.logical_file("global-nwp", path))
    if not series:
        return path, data, head_len, None
    meta, fields, lat, lon = MG.nwp_decode(data, head_len, path.rsplit("/", 1)[0])
    fields = {k: v if k.startswith("_") else MG.quantize(k, v) for k, v in fields.items()}
    return path, data, head_len, (meta, fields, lat, lon)


# ----------------------------------------------------------------------------
# Publicação
# ----------------------------------------------------------------------------
class Publisher:
    def __init__(self, store, work: Path):
        self.store, self.work = store, work
        self.store.open()
        self.pointer = self._read_pointer()
        self.slot = 0 if self.pointer.get("_slot") == 1 else 1   # próximo a escrever = o mais antigo

    def _read_pointer(self) -> dict:
        best = {"seq": 0, "products": {}, "trash": {}}
        for i, name in enumerate(POINTERS):
            raw = self.store.get(name) if name in self.store.assets else None
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if data.get("seq", 0) > best.get("seq", 0):
                best = data
                best["_slot"] = i
        best.setdefault("products", {})
        best.setdefault("trash", {})
        return best

    def read_idx(self, name: str | None) -> dict | None:
        if not name or name not in self.store.assets:
            return None
        raw = self.store.get(name)
        return json.loads(raw) if raw else None

    def upload(self, files: list[Path]) -> None:
        for path in files:
            self.store.put(path.name, path.read_bytes(), "application/octet-stream")
            path.unlink()

    def put_idx(self, name: str, idx: dict) -> None:
        self.store.put(name, json.dumps(idx, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), "application/json")

    def retire(self, names) -> None:
        due = time.time() + TRASH_DELAY
        for name in names:
            if name:
                self.pointer["trash"][name] = due

    def commit(self) -> None:
        self.pointer["seq"] = int(self.pointer.get("seq", 0)) + 1
        self.pointer["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        body = {k: v for k, v in self.pointer.items() if not k.startswith("_")}
        name = POINTERS[self.slot]
        self.store.put(name, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), "application/json")
        self.pointer["_slot"] = self.slot
        self.slot = 1 - self.slot

    def purge(self) -> None:
        now = time.time()
        live = set()
        for info in self.pointer["products"].values():
            live.update(info.get("files", []))
        for name, due in list(self.pointer["trash"].items()):
            if name in live:
                self.pointer["trash"].pop(name)
                continue
            if due <= now:
                self.store.delete(name)
                self.pointer["trash"].pop(name)


def _files_of(idx: dict, idx_name: str) -> list[str]:
    names = {idx_name}
    for e in idx.get("entries", {}).values():
        if e[0] in ("p", "n", "w"):
            names.add(e[1])
    return sorted(names)


# ---------------------------- WRF (.npz) ------------------------------------
def wrf_product(pub: Publisher, product: str) -> bool:
    try:
        man = A.manifest(product)
    except FileNotFoundError:
        return False
    index = man["_index"]
    meta_entry = index.get("metadata.json")
    if not meta_entry or not any(p.endswith(".npz") for p in index):
        log(f"{product}: sem .npz (fica com o Render)")
        return False
    source = f"{WRX_FORMAT}|{man.get('publishedAt')}|{meta_entry.get('sha256')}"
    prev = pub.pointer["products"].get(product)
    if prev and prev.get("source") == source:
        return False
    t0 = time.time()
    version = int(t0)
    key = _safe_key(product)
    w = PackWriter(pub.work, key, version)
    metadata = json.loads(A.wrf_metadata(product))
    w.add("metadata.json", _json_public(json.dumps(metadata).encode()), "application/json")
    w.alias("manifest.json", "metadata.json")
    w.add("grid.json", A.wrf_grid(product), "application/json")
    hodo = set(metadata.get("hodographHours") or [])
    for frame in metadata["frames"]:
        hour = int(frame["forecastHour"])
        data, head_len = wrf_entry(product, hour)
        w.add(f"frames/f{hour:03d}.wrx", data, "", kind="w", head_len=head_len)
        if hour in hodo:
            try:
                w.add(f"hodographs/f{hour:03d}.json", _json_public(A.hodograph_frame(product, hour)), "application/json")
            except FileNotFoundError:
                pass
    # Demais arquivos lógicos pequenos (variable_catalog.json etc.).
    for path, entry in index.items():
        if path.endswith(".json") and path not in {"metadata.json", "manifest.json", "grid.json"}:
            w.add(path, _json_public(A.logical_file(product, path)), "application/json")
    files = w.close()
    idx_name = f"idx_{key}_{version}.json"
    idx = {"product": product, "kind": "wrf", "version": version, "source": source,
           "initTime": metadata.get("initTime"), "entries": w.entries}
    total = sum(p.stat().st_size for p in files)
    pub.upload(files)
    pub.put_idx(idx_name, idx)
    if prev:
        pub.retire(prev.get("files", []))
    pub.pointer["products"][product] = {"kind": "wrf", "idx": idx_name, "source": source,
                                        "files": _files_of(idx, idx_name)}
    pub.commit()
    log(f"{product}: {len(metadata['frames'])} horários, {total / 1e6:.0f} MB em {time.time() - t0:.0f}s")
    return True


def wrf_series(pub: Publisher, product: str) -> bool:
    """Séries por ponto do mesmo WRF (os .npz já estão no cache em disco)."""
    try:
        man = A.manifest(product)
    except FileNotFoundError:
        return False
    meta_entry = man["_index"].get("metadata.json")
    if not meta_entry or not any(p.endswith(".npz") for p in man["_index"]):
        return False
    source = f"{man.get('publishedAt')}|{meta_entry.get('sha256')}"
    if MG.is_current(pub, product, source):
        return False
    raw, frames = A._wrf_meta(product)
    if _expired(raw["_init"], frames[-1]["_hour"]):
        return False
    t0 = time.time()
    built = MG.wrf_cube(product, WORKERS)
    MG.publish(pub, product, source, built, int(t0))
    pub.commit()
    log(f"{product}: meteogramas, {len(built[0]) / 1e6:.0f} MB em {time.time() - t0:.0f}s")
    return True


def _expired(init: str, last_hour: int) -> bool:
    """Rodada que já terminou há mais de um dia não vira meteograma."""
    t = dt.datetime.fromisoformat(init.replace("Z", "+00:00")).timestamp()
    return t + last_hour * 3600 < time.time() - 86400


# ------------------------- WRF legado (JSON pronto) -------------------------
def legacy_product(pub: Publisher, product: str) -> bool:
    try:
        man = A.manifest(product)
    except FileNotFoundError:
        return False
    source = str(man.get("publishedAt"))
    prev = pub.pointer["products"].get(product)
    if prev and prev.get("source") == source:
        return False
    version = int(time.time())
    key = _safe_key(product)
    w = PackWriter(pub.work, key, version)
    entries: dict[str, list] = {}
    # O backend procura primeiro o caminho pedido e só depois "wrf_publish/<caminho>":
    # os da raiz são gravados por último para prevalecer.
    ordered = sorted(man["_index"].items(), key=lambda kv: not kv[0].startswith("wrf_publish/"))
    for path, entry in ordered:
        public = path[len("wrf_publish/"):] if path.startswith("wrf_publish/") else path
        if path.endswith(".json") and (entry.get("size") or 0) <= 8 * 1024 * 1024:
            w.add(public, _json_public(A.logical_file(product, path)), A._content_type(path))
            entries[public] = w.entries[public]
            continue
        url = _direct_url(entry)
        if url:
            entries[public] = ["u", url, entry.get("size") or 0, A._content_type(path)]
        else:
            w.add(public, A.logical_file(product, path), A._content_type(path))
            entries[public] = w.entries[public]
    files = w.close()
    idx_name = f"idx_{key}_{version}.json"
    idx = {"product": product, "kind": "legacy", "version": version, "source": source, "entries": entries}
    pub.upload(files)
    pub.put_idx(idx_name, idx)
    if prev:
        pub.retire(prev.get("files", []))
    pub.pointer["products"][product] = {"kind": "legacy", "idx": idx_name, "source": source,
                                        "files": _files_of(idx, idx_name)}
    pub.commit()
    log(f"{product}: {len(entries)} arquivos (legado)")
    return True


# ------------------------------ Globais -------------------------------------
_F_FILE = re.compile(r"^(data/[a-z0-9_]+/[a-z0-9_]+)/F\d{3}(?:-part\d+)?\.json\.gz$")


def _publish_cube(pub: Publisher, cube, mid: str, source: str, version: int) -> None:
    t0 = time.time()
    try:
        built = cube.finish()
        if built and not _expired(built[2]["init"], built[2]["last"]):
            MG.publish(pub, mid, source, built, version)
            pub.commit()
            log(f"{mid}: meteogramas, {len(built[0]) / 1e6:.0f} MB em {time.time() - t0:.0f}s")
    except Exception as exc:  # noqa: BLE001 - o mapa do modelo não depende disto
        log(f"{mid}: meteogramas falharam ({type(exc).__name__}: {exc})")


def global_nwp(pub: Publisher, deadline: float) -> bool:
    product = "global-nwp"
    try:
        man = A.manifest(product)
    except FileNotFoundError:
        return False
    index = man["_index"]
    groups: dict[str, list[str]] = {}
    others = []
    for path in index:
        m = _F_FILE.fullmatch(path)
        (groups.setdefault(m.group(1), []).append(path) if m else others.append(path))
    prev = pub.pointer["products"].get(product) or {}
    prev_groups = prev.get("groups", {})
    changed = False
    new_groups = dict(prev_groups)
    for group in sorted(groups):
        paths = sorted(groups[group])
        source = hashlib.sha256("|".join(f"{p}:{index[p].get('sha256')}" for p in paths).encode()).hexdigest()[:20]
        old = prev_groups.get(group)
        mid = MG.GLOBAL_IDS.get(group)
        fresh = bool(old and old.get("source") == source)
        series = bool(mid and not MG.is_current(pub, mid, source))
        if fresh and not series:
            continue
        if time.time() > deadline:
            log("tempo esgotado; os grupos restantes ficam para a próxima execução")
            break
        t0 = time.time()
        version = int(t0)
        key = _safe_key(group.replace("data/", "g-"))
        w = PackWriter(pub.work, key, version)
        entries: dict[str, list] = {}
        cube = MG.NwpCube(group, mid) if series else None
        with cf.ProcessPoolExecutor(WORKERS) as pool:
            for path, data, head_len, extra in pool.map(functools.partial(_nwp_job, series=series), paths):
                if not fresh:
                    w.add(path[:-len(".json.gz")] + ".nwx", data, "", kind="n", head_len=head_len)
                if extra:
                    cube.add(*extra)
        if cube:
            _publish_cube(pub, cube, mid, source, version)
        if fresh:
            changed = True
            continue
        for path in paths:
            url = _direct_url(index[path])
            if url:
                entries[path] = ["u", url, index[path].get("size") or 0, "application/gzip"]
        entries.update(w.entries)
        files = w.close()
        idx_name = f"idx_{key}_{version}.json"
        idx = {"product": product, "group": group, "version": version, "source": source, "entries": entries}
        total = sum(p.stat().st_size for p in files)
        pub.upload(files)
        pub.put_idx(idx_name, idx)
        if old:
            pub.retire(old.get("files", []))
        new_groups[group] = {"idx": idx_name, "source": source, "files": _files_of(idx, idx_name)}
        changed = True
        log(f"{group}: {len(paths)} arquivos, {total / 1e6:.0f} MB em {time.time() - t0:.0f}s")
        pub.pointer["products"][product] = {**prev, "kind": "nwp", "groups": new_groups,
                                            "files": sorted({f for g in new_groups.values() for f in g["files"]}
                                                            | set(prev.get("metaFiles", []))),
                                            "meta": prev.get("meta"), "metaFiles": prev.get("metaFiles", [])}
        prev = pub.pointer["products"][product]
        pub.commit()

    # Arquivos pequenos (catálogo, manifestos, estado dos modelos): mudam a cada publicação.
    meta_source = str(man.get("publishedAt"))
    if prev.get("metaSource") != meta_source:
        version = int(time.time())
        w = PackWriter(pub.work, "g-meta", version)
        entries = {}
        for path in sorted(others):
            entry = index[path]
            if path.endswith(".json") and (entry.get("size") or 0) <= 8 * 1024 * 1024:
                body = A.logical_file(product, path)
                if path.endswith("/manifest.json"):
                    body = A._strip_relative_urls(body)
                w.add(path, _json_public(body), "application/json")
            else:
                url = _direct_url(entry)
                if url:
                    entries[path] = ["u", url, entry.get("size") or 0, A._content_type(path)]
        entries.update(w.entries)
        files = w.close()
        idx_name = f"idx_g-meta_{version}.json"
        idx = {"product": product, "group": "_meta", "version": version, "source": meta_source, "entries": entries}
        pub.upload(files)
        pub.put_idx(idx_name, idx)
        pub.retire(prev.get("metaFiles", []))
        meta_files = _files_of(idx, idx_name)
        pub.pointer["products"][product] = {**prev, "kind": "nwp", "groups": new_groups, "meta": idx_name,
                                            "metaSource": meta_source, "metaFiles": meta_files,
                                            "files": sorted({f for g in new_groups.values() for f in g["files"]}
                                                            | set(meta_files))}
        pub.commit()
        changed = True
        log(f"global: {len(entries)} arquivos de catálogo/manifesto")
    return changed


# ------------------------------ Multimodelos ---------------------------------
def _mm_hour(args: tuple[str, int]) -> list[tuple[str, bytes]]:
    run_id, hour = args
    return [(f"runs/{run_id}/{rid}/forecast/f{hour:03d}.json", MM.region_frame(run_id, rid, hour))
            for rid, _label, _b in MM.REGIONS]


def multimodels(pub: Publisher) -> bool:
    product = MM.PRODUCT
    try:
        man = A.manifest(product)
        run_id = MM._latest_run()
    except FileNotFoundError:
        return False
    source = f"mm1|{man.get('publishedAt')}|{run_id}"
    prev = pub.pointer["products"].get(product)
    if prev and prev.get("source") == source:
        return False
    t0 = time.time()
    version = int(t0)
    w = PackWriter(pub.work, "mm", version)
    w.add("catalog.json", _json_public(MM.catalog()), "application/json")
    hours: list[int] = []
    for rid, _label, _b in MM.REGIONS:
        body = MM.region_manifest(run_id, rid)
        w.add(f"runs/{run_id}/{rid}/manifest.json", _json_public(body), "application/json")
        if not hours:
            hours = [int(p["forecastHour"]) for p in json.loads(body)["forecastProducts"]]
    with cf.ProcessPoolExecutor(WORKERS) as pool:
        for items in pool.map(_mm_hour, [(run_id, h) for h in hours]):
            for path, data in items:
                w.add(path, data, "application/gzip")
    files = w.close()
    idx_name = f"idx_mm_{version}.json"
    idx = {"product": product, "kind": "mm", "version": version, "source": source, "run": run_id, "entries": w.entries}
    total = sum(f.stat().st_size for f in files)
    pub.upload(files)
    pub.put_idx(idx_name, idx)
    if prev:
        pub.retire(prev.get("files", []))
    pub.pointer["products"][product] = {"kind": "mm", "idx": idx_name, "source": source,
                                        "files": _files_of(idx, idx_name)}
    pub.commit()
    log(f"multimodels {run_id}: {len(hours)} horários x {len(MM.REGIONS)} regiões, {total / 1e6:.0f} MB em {time.time() - t0:.0f}s")
    return True


def multimodels_series(pub: Publisher) -> bool:
    product = MM.PRODUCT
    try:
        man = A.manifest(product)
        run_id = MM._latest_run()
    except FileNotFoundError:
        return False
    source = f"{man.get('publishedAt')}|{run_id}"
    if MG.is_current(pub, product, source):
        return False
    m = json.loads(MM.region_manifest(run_id, MM.REGIONS[0][0]))
    hours = [int(p["forecastHour"]) for p in m["forecastProducts"]]
    if _expired(m["initTime"], hours[-1]):
        return False
    t0 = time.time()
    built = MG.mm_cube(run_id, m["initTime"], hours, WORKERS)
    MG.publish(pub, product, source, built, int(t0))
    pub.commit()
    log(f"{product}: meteogramas, {len(built[0]) / 1e6:.0f} MB em {time.time() - t0:.0f}s")
    return True


# ----------------------------------------------------------------------------
def run(store, work: Path, max_seconds: float, only: set[str] | None = None) -> None:
    t0 = time.time()
    deadline = t0 + max_seconds
    work.mkdir(parents=True, exist_ok=True)
    pub = Publisher(store, work)
    pub.purge()
    want = lambda p: only is None or p in only  # noqa: E731
    for product in sorted(A.WRF_NPZ_PRODUCTS):
        if time.time() > deadline:
            break
        if want(product):
            try:
                wrf_product(pub, product)
            except Exception as exc:  # noqa: BLE001 - um produto com problema não para os outros
                log(f"{product}: falhou ({type(exc).__name__}: {exc})")
            try:
                wrf_series(pub, product)
            except Exception as exc:  # noqa: BLE001
                log(f"{product}: meteogramas falharam ({type(exc).__name__}: {exc})")
            try:
                if C3.product(pub, product):
                    log(f"{product}: volumes 3D atualizados")
            except FileNotFoundError:
                pass
            except Exception as exc:  # noqa: BLE001
                log(f"{product}: volumes 3D falharam ({type(exc).__name__}: {exc})")
    for product in sorted(A.WRF_LEGACY_JSON_PRODUCTS):
        if want(product):
            try:
                legacy_product(pub, product)
            except Exception as exc:  # noqa: BLE001
                log(f"{product}: falhou ({type(exc).__name__}: {exc})")
    if want(MM.PRODUCT):
        try:
            multimodels(pub)
        except Exception as exc:  # noqa: BLE001
            log(f"multimodels: falhou ({type(exc).__name__}: {exc})")
        try:
            multimodels_series(pub)
        except Exception as exc:  # noqa: BLE001
            log(f"multimodels: meteogramas falharam ({type(exc).__name__}: {exc})")
    if want("global-nwp"):
        try:
            global_nwp(pub, deadline)
        except Exception as exc:  # noqa: BLE001
            log(f"global-nwp: falhou ({type(exc).__name__}: {exc})")
    try:
        MP.update(pub, deadline, only, log)
    except Exception as exc:  # noqa: BLE001 - a comparação não derruba o resto
        log(f"mapas: falharam ({type(exc).__name__}: {exc})")
    pub.purge()
    if pub.pointer.get("trash"):
        pub.commit()
    log(f"fim em {time.time() - t0:.0f}s; chamadas à API: {getattr(store, 'calls', 0)}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-seconds", type=float, default=float(os.environ.get("MODELOS_MAX_SECONDS", 3 * 3600)))
    ap.add_argument("--local", help="pasta para gravar em vez da release (teste)")
    ap.add_argument("--only", help="produtos separados por vírgula")
    args = ap.parse_args(argv)
    work = Path(tempfile.gettempdir()) / "modelos-work"
    store = LocalStore(Path(args.local)) if args.local else ReleaseStore(tag=TAG)
    only = set(args.only.split(",")) if args.only else None
    run(store, work, args.max_seconds, only)
    return 0


if __name__ == "__main__":
    sys.exit(main())
