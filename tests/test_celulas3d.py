import json
import time
from datetime import datetime, timezone

import numpy as np

from nowcast import celulas3d as C
from nowcast.modelos import Publisher
from nowcast.publish import LocalStore


def volume(dbz=None, blocos=(5, 0, 9)):
    head = {"time": "2026-12-22T18:00:00Z", "nx": 40, "ny": 10, "nz": 37, "tnx": 3, "tny": 1, "dx": 4000.0,
            "cells": [{"lat": -30, "lon": -55, "dbz": dbz, "w": 20}, {"lat": -31, "lon": -54, "dbz": dbz - 1, "w": 30}] if dbz else []}
    hb = json.dumps(head).encode()
    hb += b" " * (-len(hb) % 4)
    offs = np.cumsum([0, *blocos]).astype("<u4")
    return b"C3D1" + len(hb).to_bytes(4, "little") + hb + offs.tobytes() + bytes(range(sum(blocos)))


def test_pack_guarda_posicao_e_celula_mais_forte():
    a, b = volume(60), volume(None)
    blob, info = C.pack([(3, b), (0, a)])
    assert info["h"] == [0, 3] and info["o"] == [0, len(a)] and blob == a + b
    assert info["r"] == [[-31, -54, 59, 30], None] and info["dx"] == 4.0
    head, size = C.header(blob[info["o"][1]:])
    assert size == info["k"][1] and head["cells"] == []


def test_volume_cortado_e_recusado():
    try:
        C.header(volume(60)[:-1])
    except ValueError:
        return
    raise AssertionError("deveria recusar")


def test_publica_troca_e_tira_do_ar(tmp_path, monkeypatch):
    now = time.time()
    init = datetime.fromtimestamp(now // 3600 * 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    estado = {"pub": "1", "init": init}
    frames = [{"time": f"t{h}", "_hour": h} for h in range(4)]
    meta = lambda p: ({"_init": estado["init"], "cells3d": {"format": "C3D1", "frames": [{"time": "t0", "file": "a"}, {"time": "t2", "file": "b"}, {"time": "t3", "file": "ruim"}]}}, frames)
    monkeypatch.setattr(C.A, "_wrf_meta", meta)
    monkeypatch.setattr(C.A, "manifest", lambda p: {"publishedAt": estado["pub"], "_index": {"metadata.json": {"sha256": "x"}}})
    monkeypatch.setattr(C.A, "logical_file", lambda p, f: {"a": volume(60), "b": volume(50), "ruim": b"nada"}[f])
    work = tmp_path / "w"
    work.mkdir()
    pub = Publisher(LocalStore(tmp_path / "out"), work)
    assert C.product(pub, "x-wrf") is True
    p = pub.pointer["products"]["c3:x-wrf"]
    assert p["h"] == [0, 2] and p["file"].startswith("c3_x-wrf_") and (tmp_path / "out" / p["file"]).stat().st_size == len(volume(60)) + len(volume(50))
    assert C.product(pub, "x-wrf") is False                      # nada mudou
    estado["pub"] = "2"
    monkeypatch.setattr(C.time, "time", lambda: now + 60)
    assert C.product(pub, "x-wrf") is True
    assert p["file"] in pub.pointer["trash"] and pub.pointer["products"]["c3:x-wrf"]["file"] != p["file"]
    monkeypatch.setattr(C.time, "time", lambda: now + 3 * 86400)
    assert C.product(pub, "x-wrf") is True                       # rodada velha sai do ar
    assert "c3:x-wrf" not in pub.pointer["products"]
