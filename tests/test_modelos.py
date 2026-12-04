import gzip
import json

import numpy as np

from nowcast import modelos as M
from nowcast.publish import LocalStore


def _nwp_json():
    lat = np.linspace(-10, -20, 12).tolist()
    lon = np.linspace(-60, -40, 12).tolist()
    fields = []
    for short, lvl in (("10u", 0), ("10v", 0), ("t", 850), ("r", 500)):
        vals = (np.arange(12) * 1.5 + lvl / 10).tolist()
        vals[3] = None
        fields.append({"short_name": short, "level_type": "isobaricInhPa" if lvl else "heightAboveGround",
                       "level": lvl, "grid_id": "g1", "values": vals})
    doc = {"metadata": {"model": "teste", "run": "2026120400"},
           "grids": {"g1": {"nx": 12, "latitudes": lat, "longitudes": lon}},
           "fields": fields}
    return gzip.compress(json.dumps(doc).encode())


def test_nwp_entry_selection_roundtrip():
    entry, head_len = M.nwp_entry(_nwp_json())
    head = json.loads(entry[8:head_len])
    assert [f["short_name"] for f in head["fields"]] == ["10u", "10v", "t", "r"]
    full = M.assemble_sdb2(entry, None)
    sel = M.assemble_sdb2(entry, {("r", "isobaricInhPa", "500")})
    hs = json.loads(sel[8:8 + int.from_bytes(sel[4:8], "little")])
    # vento 10 m sempre vai junto (barbelas)
    assert [f["short_name"] for f in hs["fields"]] == ["10u", "10v", "r"]
    assert list(hs["grids"]) == ["g1"]
    assert len(sel) < len(full)


def test_pointer_alternates_and_trash(tmp_path):
    store = LocalStore(tmp_path / "rel")
    pub = M.Publisher(store, tmp_path / "w")
    pub.pointer["products"]["x"] = {"files": ["idx_x_1.json"]}
    pub.commit()
    pub.commit()
    names = sorted(n for n in store.assets if n.startswith("modelos-"))
    assert names == ["modelos-a.json", "modelos-b.json"]
    again = M.Publisher(store, tmp_path / "w")
    assert again.pointer["seq"] == 2
    store.put("old.bin", b"1")
    again.retire(["old.bin"])
    again.pointer["trash"]["old.bin"] = 0
    again.purge()
    assert "old.bin" not in store.assets
