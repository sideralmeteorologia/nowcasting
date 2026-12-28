"""Troca da área do satélite: nada do recorte antigo sobra nem é refeito com o mesmo nome."""
import json
from datetime import timedelta
from pathlib import Path

from nowcast import config, main
from nowcast.goes_grid import target_axes


class Store:
    def __init__(self, files):
        self.files, self.assets = dict(files), {k: 1 for k in files}

    def open(self): pass
    def get(self, n): return self.files.get(n)
    def put(self, n, d, *_): self.files[n] = d; self.assets[n] = 1
    def delete(self, n): self.files.pop(n, None); self.assets.pop(n, None)


def build(domain):
    k = main.frame_key(main.utcnow() - timedelta(minutes=30))
    m = {"domain": domain, "frames": [{"key": k, "bands": ["C13"], "hi": []}], "glm": []}
    s = Store({"manifest.json": json.dumps(m).encode(), main.sat_asset(k, "C13", "lo"): b"x"})
    n = main.Nowcast(s, Path("/tmp"))
    n.load()
    return k, s, n


def test_area_nova_descarta_e_nao_refaz(monkeypatch):
    k, s, n = build({"lon0": -82.0, "lon1": -32.0, "lat0": -45.0, "lat1": 10.0})
    assert n.manifest["frames"] == [] and main.sat_asset(k, "C13", "lo") not in s.assets
    now = main.utcnow()
    novo = main.frame_key(now - timedelta(minutes=20))
    full = {b: b for b in config.BANDS}
    monkeypatch.setattr(n, "abi_candidates", lambda: {k: {"start": now, "files": full}, novo: {"start": now, "files": full}})
    feitos = []
    monkeypatch.setattr(n, "process_frame", lambda fk, g: feitos.append(fk))
    n.abi_cycle()
    assert feitos == [novo]


def test_mesma_area_mantem():
    k, s, n = build({"lon0": config.LON0, "lon1": config.LON1, "lat0": config.LAT0, "lat1": config.LAT1})
    assert [f["key"] for f in n.manifest["frames"]] == [k] and "satAfter" not in n.manifest


def test_cobre_a_america_do_sul():
    assert config.LON0 <= -82 and config.LON1 >= -34 and config.LAT0 <= -56 and config.LAT1 >= 13
    assert max(map(len, target_axes())) <= 4096
