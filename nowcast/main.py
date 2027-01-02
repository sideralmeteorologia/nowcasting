"""Loop de processamento: ABI (a cada 10 min) e GLM (contínuo), publicando numa release do GitHub.

Modos:
  loop  – roda até --max-seconds processando os arquivos assim que aparecem no bucket.
  once  – uma passada (recupera o que falta) e encerra.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from . import abi, config, glm, s3
from .avisos import NAME as AVISOS, Avisos
from .arquivo import Arquivo
from .volumes import Volumes
from .goes_grid import target_axes
from .publish import LocalStore, ReleaseStore
from .radar import RadarIngest

MANIFEST = "manifest.json"
ASSET_RE = re.compile(r"^(sat_\d{12}_C\d{2}_(lo|hi)\.png|glm_\d{12}\.bin\.gz)$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def frame_key(dt: datetime) -> str:
    dt = dt.astimezone(timezone.utc)
    return dt.replace(minute=dt.minute // 10 * 10, second=0, microsecond=0).strftime("%Y%m%d%H%M")


def key_time(key: str) -> datetime:
    return datetime.strptime(key, "%Y%m%d%H%M").replace(tzinfo=timezone.utc)


def sat_asset(key: str, band: str, level: str) -> str:
    return f"sat_{key}_{band}_{level}.png"


def glm_asset(key: str) -> str:
    return f"glm_{key}.bin.gz"


def log(msg: str) -> None:
    print(f"{utcnow():%H:%M:%S} {msg}", flush=True)


class Nowcast:
    def __init__(self, store, workdir: Path, radar_store=None):
        self.store = store
        self.radar = None
        if radar_store is not None:
            radar_store.open()
            self.radar = RadarIngest(radar_store)
            self.radar.load()
        self.radar_store = radar_store
        self.volumes = Volumes(log)
        if radar_store is not None:
            self.volumes.load(radar_store)
        self.arquivo = Arquivo(lambda tag: ReleaseStore(tag=tag), log) if isinstance(radar_store, ReleaseStore) else None
        self.last_radar = 0.0
        self.avisos = Avisos(log)
        self.work = workdir
        self.manifest: dict = {}
        self.glm_seen: set[str] = set()
        self.glm_bins: dict[int, dict[str, list]] = {}
        self.glm_dirty: set[int] = set()
        self.last_glm_publish = 0.0
        self.manifest_dirty = False
        self.glm_floor = 0

    # --- manifesto -------------------------------------------------------------
    def load(self) -> None:
        self.store.open()
        raw = self.store.get(MANIFEST)
        m = {}
        if raw:
            try:
                m = json.loads(raw)
            except ValueError:
                m = {}
        # Mudou a área: os quadros antigos não servem, porque o site desenha todos com o mesmo
        # recorte. Também não dá para refazê-los com o mesmo nome (a borda guarda por 7 dias).
        area = {"lon0": config.LON0, "lon1": config.LON1, "lat0": config.LAT0, "lat1": config.LAT1}
        old = m.get("domain")
        if old and any(old.get(k) != v for k, v in area.items()):
            m["satAfter"] = max((f["key"] for f in m.get("frames", [])), default=m.get("satAfter", ""))
            m["frames"] = []
            log(f"[init] área nova do satélite; quadros só depois de {m['satAfter']}")
        lons, lats = target_axes()
        hi_w, hi_h = len(lons), len(lats)
        m.update({
            "version": 1,
            "satellite": "GOES-19",
            "source": "NOAA GOES-19 ABI L2 CMIPF + GLM L2 LCFA (AWS Open Data)",
            "domain": {
                "lon0": config.LON0, "lon1": config.LON1, "lat0": config.LAT0, "lat1": config.LAT1,
                "hi": {"w": hi_w, "h": hi_h, "step": config.HI_STEP},
                "lo": {"w": hi_w // config.LO_FACTOR, "h": hi_h // config.LO_FACTOR,
                       "step": config.HI_STEP * config.LO_FACTOR},
            },
            "bands": {b: {"name": n, "unit": u, "vmin": lo, "vmax": hi}
                      for b, (n, u, lo, hi) in config.BANDS.items()},
            "encoding": "PNG 8 bits em tons de cinza; 0 = sem dado; valor = vmin + (p-1)/254*(vmax-vmin)",
        })
        m.setdefault("frames", [])
        m.setdefault("glm", [])
        self.manifest = m
        # remove assets órfãos (não citados no manifesto)
        referenced = {MANIFEST}
        for f in m["frames"]:
            for b in f.get("bands", []):
                referenced.add(sat_asset(f["key"], b, "lo"))
            for b in f.get("hi", []):
                referenced.add(sat_asset(f["key"], b, "hi"))
        for g in m["glm"]:
            referenced.add(glm_asset(g["key"]))
        orphans = [n for n in list(self.store.assets) if n not in referenced and ASSET_RE.match(n)]
        for n in orphans:
            self.store.delete(n)
        if orphans:
            log(f"[init] {len(orphans)} arquivos órfãos removidos")

    def save(self) -> None:
        self.prune()
        self.manifest["updated"] = iso(utcnow())
        self.manifest["frames"].sort(key=lambda f: f["key"])
        self.manifest["glm"].sort(key=lambda g: g["key"])
        data = json.dumps(self.manifest, ensure_ascii=False, separators=(",", ":")).encode()
        self.store.put(MANIFEST, data, "application/json")
        self.manifest_dirty = False

    def prune(self) -> None:
        now = utcnow()
        lo_cut = frame_key(now - timedelta(hours=config.LO_WINDOW_HOURS))
        keep = []
        for f in self.manifest["frames"]:
            if f["key"] < lo_cut:
                for b in f.get("bands", []):
                    self.store.delete(sat_asset(f["key"], b, "lo"))
                for b in f.get("hi", []):
                    self.store.delete(sat_asset(f["key"], b, "hi"))
            else:
                keep.append(f)
        keep.sort(key=lambda f: f["key"])
        for f in keep[:-config.HI_WINDOW_FRAMES] if len(keep) > config.HI_WINDOW_FRAMES else []:
            for b in f.get("hi", []):
                self.store.delete(sat_asset(f["key"], b, "hi"))
            f["hi"] = []
        self.manifest["frames"] = keep
        glm_cut = frame_key(now - timedelta(hours=config.GLM_WINDOW_HOURS))
        gkeep = []
        for g in self.manifest["glm"]:
            if g["key"] < glm_cut:
                self.store.delete(glm_asset(g["key"]))
            else:
                gkeep.append(g)
        self.manifest["glm"] = gkeep
        for t0 in [t for t in self.glm_bins if glm.utc_label(t) < glm_cut]:
            self.glm_bins.pop(t0, None)

    # --- ABI -------------------------------------------------------------------
    def abi_candidates(self) -> dict[str, dict]:
        now = utcnow()
        groups: dict[str, dict] = {}
        for key, _size in s3.list_recent("ABI-L2-CMIPF", 2, now):
            band = abi.band_of(key)
            if band not in config.BANDS:
                continue
            start = s3.scan_start(key)
            if start is None:
                continue
            fk = frame_key(start)
            g = groups.setdefault(fk, {"start": start, "files": {}})
            g["start"] = min(g["start"], start)
            g["files"][band] = key
        return groups

    def abi_cycle(self, backfill: int | None = None) -> int:
        groups = self.abi_candidates()
        have = {f["key"]: f for f in self.manifest["frames"]}
        lo_cut = frame_key(utcnow() - timedelta(hours=config.LO_WINDOW_HOURS))
        todo = []
        for fk in sorted(groups):
            if fk < lo_cut or fk <= self.manifest.get("satAfter", ""):
                continue
            g = groups[fk]
            complete = len(g["files"]) == len(config.BANDS)
            age = (utcnow() - g["start"]).total_seconds()
            prev = have.get(fk)
            if prev and (prev.get("complete") or not complete):
                continue
            if complete or age > config.ABI_COMPLETE_WAIT_SECONDS:
                todo.append(fk)
        if backfill is not None:
            todo = todo[-backfill:]
        done = 0
        for fk in todo:
            try:
                self.process_frame(fk, groups[fk])
                done += 1
            except Exception:
                log(f"[abi] erro no quadro {fk}:\n{traceback.format_exc()}")
        return done

    def process_frame(self, fk: str, g: dict) -> None:
        t0 = time.time()
        newest = not self.manifest["frames"] or fk >= max(f["key"] for f in self.manifest["frames"])
        bands_ok, hi_ok = [], []
        tmp = self.work / "abi"
        tmp.mkdir(parents=True, exist_ok=True)

        def fetch(item):
            band, key = item
            return band, s3.download(key, tmp / key.rsplit("/", 1)[-1])

        with ThreadPoolExecutor(max_workers=4) as pool:
            paths = dict(pool.map(fetch, sorted(g["files"].items())))
        for band in sorted(paths):
            try:
                hi = abi.read_band(paths[band], band)
                want_hi = newest and band in config.HI_BANDS
                enc = abi.encode_band(band, hi, want_hi)
                self.store.put(sat_asset(fk, band, "lo"), enc["lo"], "image/png")
                bands_ok.append(band)
                if "hi" in enc:
                    self.store.put(sat_asset(fk, band, "hi"), enc["hi"], "image/png")
                    hi_ok.append(band)
            except Exception:
                log(f"[abi] {fk} {band} falhou:\n{traceback.format_exc()}")
            finally:
                paths[band].unlink(missing_ok=True)
        if not bands_ok:
            return
        entry = {
            "key": fk, "t": iso(g["start"]), "bands": bands_ok, "hi": hi_ok,
            "complete": len(bands_ok) == len(config.BANDS),
        }
        self.manifest["frames"] = [f for f in self.manifest["frames"] if f["key"] != fk] + [entry]
        self.save()
        log(f"[abi] quadro {fk} publicado: {len(bands_ok)} bandas, hi={hi_ok} em {time.time() - t0:.0f}s")

    # --- GLM -------------------------------------------------------------------
    def glm_cycle(self, since: datetime) -> int:
        now = utcnow()
        hours = max(1, int((now - since).total_seconds() // 3600) + 2)
        keys = [k for k, _ in s3.list_recent("GLM-L2-LCFA", min(hours, 4), now)]
        new = []
        for k in keys:
            if k in self.glm_seen:
                continue
            st = s3.scan_start(k)
            if st is None or st < since - timedelta(seconds=30):
                continue
            new.append(k)
        if not new:
            return 0
        tmp = self.work / "glm"
        tmp.mkdir(parents=True, exist_ok=True)

        def fetch(key):
            return key, s3.download(key, tmp / key.rsplit("/", 1)[-1])

        # Downloads em paralelo; a leitura NetCDF/HDF5 não é segura entre threads: fica sequencial.
        with ThreadPoolExecutor(max_workers=8) as pool:
            fetched = [r for r in pool.map(lambda k: _safe(fetch, k), new) if r is not None]
        count = 0
        for key, path in fetched:
            fl = _safe(glm.read_flashes, path)
            path.unlink(missing_ok=True)
            if fl is None:
                continue
            self.glm_seen.add(key)
            if fl["t"].size == 0:
                continue
            bins = (fl["t"] // config.GLM_BIN_SECONDS * config.GLM_BIN_SECONDS).astype(np.int64)
            for b in np.unique(bins):
                if b < self.glm_floor:  # bloco já publicado por uma execução anterior
                    continue
                sel = bins == b
                acc = self.glm_bins.setdefault(int(b), {k: [] for k in fl})
                for name, arr in fl.items():
                    acc[name].append(arr[sel])
                self.glm_dirty.add(int(b))
                count += int(sel.sum())
        return count

    def glm_publish(self) -> None:
        if not self.glm_dirty:
            return
        idx = {g["key"]: g for g in self.manifest["glm"]}
        for t0 in sorted(self.glm_dirty):
            acc = self.glm_bins.get(t0)
            if not acc:
                continue
            fl = {k: np.concatenate(v) if v else np.zeros(0) for k, v in acc.items()}
            key = glm.utc_label(t0)
            self.store.put(glm_asset(key), glm.pack(t0, fl), "application/gzip")
            idx[key] = {"key": key, "t0": t0, "n": int(fl["t"].size)}
        self.manifest["glm"] = list(idx.values())
        self.glm_dirty.clear()
        self.last_glm_publish = time.time()
        self.save()

    def glm_rebuild_start(self) -> datetime:
        """Recomeça pelo bloco seguinte ao último completo no manifesto (até 90 min atrás)."""
        now = utcnow()
        floor = now - timedelta(minutes=90)
        until = self.manifest.get("glmCompleteUntil")
        start = floor
        if until:
            try:
                t = datetime.strptime(until, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                start = max(floor, t - timedelta(seconds=config.GLM_BIN_SECONDS))
            except ValueError:
                pass
        # sempre reconstrói o bloco inteiro onde começa
        b = glm.bin_start(start.timestamp())
        return datetime.fromtimestamp(b, tz=timezone.utc)

    # --- execução ----------------------------------------------------------------
    def run(self, mode: str, max_seconds: float) -> None:
        t_start = time.time()
        self.load()
        glm_since = self.glm_rebuild_start()
        self.glm_floor = int(glm_since.timestamp())
        log(f"[init] modo={mode}; quadros no manifesto={len(self.manifest['frames'])}; GLM desde {iso(glm_since)}")
        self.avisos.load(_safe(self.store.get, AVISOS))
        self.avisos.start()
        n = self.glm_cycle(glm_since)
        log(f"[glm] recuperação: {n} flashes; {glm.STATS}")
        self.mark_glm_complete()
        self.glm_publish()
        self.avisos_cycle()
        self.radar_cycle(force=True)
        self.avisos_cycle()
        self.abi_cycle(backfill=config.BACKFILL_FRAMES)
        self.avisos_cycle()
        if mode == "once":
            self.save()
            self.avisos_cycle()
            self.radar_cycle(force=True, flush_only=True)
            self.volumes.close()
            return
        while time.time() - t_start < max_seconds:
            loop_t = time.time()
            try:
                n = self.glm_cycle(utcnow() - timedelta(minutes=20))
                if n:
                    self.mark_glm_complete()
                if time.time() - self.last_glm_publish >= config.GLM_PUBLISH_SECONDS:
                    self.glm_publish()
                self.radar_cycle()
                self.avisos_cycle()
                self.abi_cycle()
                self.avisos_cycle()
            except Exception:
                log(f"[loop] erro:\n{traceback.format_exc()}")
            sleep = config.POLL_SECONDS - (time.time() - loop_t)
            if sleep > 0:
                time.sleep(min(sleep, max(0, max_seconds - (time.time() - t_start))))
        self.glm_publish()
        self.save()
        self.radar_cycle(force=True, flush_only=True)
        self.volumes.close()
        log(f"[fim] tempo esgotado ({max_seconds:.0f}s); chamadas à API: {getattr(self.store, 'calls', 0)}")

    def radar_cycle(self, force=False, flush_only=False) -> None:
        if not self.radar:
            return
        try:
            if not flush_only and (force or time.time() - self.last_radar >= 120):
                self.last_radar = time.time()
                self.radar.cycle()
            if force:
                self.radar.flush(force=True)
        except Exception:
            log(f"[radar] erro:\n{traceback.format_exc()}")

    def avisos_cycle(self) -> None:
        try:
            if self.avisos.publish(self.store):
                log(f"[avisos] publicados: {len(self.avisos.items)}")
            self.avisos.start()
        except Exception:
            log(f"[avisos] erro:\n{traceback.format_exc()}")
        if self.radar_store is None:
            return
        try:
            n = self.volumes.publish(self.radar_store)
            if n:
                log(f"[volumes] publicadas {n} varreduras; {len(self.volumes.scans)} no índice")
            self.volumes.start()
            if self.arquivo:
                self.arquivo.start()
        except Exception:
            log(f"[volumes] erro:\n{traceback.format_exc()}")

    def mark_glm_complete(self) -> None:
        # Arquivos chegam com ~1 min de atraso: considera completo até 2 min atrás.
        self.manifest["glmCompleteUntil"] = iso(utcnow() - timedelta(minutes=2))


def _safe(fn, arg):
    try:
        return fn(arg)
    except Exception:
        log(f"[glm] {arg} falhou: {traceback.format_exc(limit=2)}")
        return None


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("loop", "once"), default="loop")
    ap.add_argument("--max-seconds", type=float, default=10200)
    ap.add_argument("--local", type=Path, help="grava numa pasta em vez da release (teste)")
    ap.add_argument("--no-radar", action="store_true", help="não processa radares e estações")
    args = ap.parse_args(argv)
    work = Path(tempfile.mkdtemp(prefix="nowcast-"))
    try:
        store = LocalStore(args.local) if args.local else ReleaseStore()
        rstore = None
        if not args.no_radar:
            rstore = LocalStore(Path(args.local) / "radar") if args.local else ReleaseStore(tag="nowcast-radar")
        Nowcast(store, work, rstore).run(args.mode, args.max_seconds)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
