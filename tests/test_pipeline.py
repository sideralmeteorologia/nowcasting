"""Testes com arquivos sintéticos no formato do ABI L2 CMIPF e do GLM L2 LCFA."""
from __future__ import annotations

import io
import json
import time as time_mod
from datetime import datetime, timedelta, timezone
from pathlib import Path

import netCDF4
import numpy as np
from PIL import Image

from nowcast import abi, config, glm, main, s3
from nowcast.goes_grid import Projection, latlon_to_scan, target_axes
from nowcast.publish import LocalStore

PROJ = {
    "perspective_point_height": 35786023.0,
    "semi_major_axis": 6378137.0,
    "semi_minor_axis": 6356752.31414,
    "longitude_of_projection_origin": -75.2,
    "sweep_angle_axis": "x",
}
STEP = 112e-6  # rad (~4 km, grade reduzida para o teste ser rápido)
N = 2712


def axes(block=1):
    n = N * block
    step = STEP / block
    x = (np.arange(n) - (n - 1) / 2) * step
    y = -x
    return x, y


def field(x, y):
    # campo linear no ângulo de varredura: bilinear deve reproduzir exatamente
    return 250.0 + 150.0 * x[None, :] / 0.15 - 40.0 * y[:, None] / 0.15


def make_abi(path: Path, band: str, start: datetime, block: int = 1):
    x, y = axes(block)
    with netCDF4.Dataset(path, "w") as ds:
        ds.createDimension("x", len(x))
        ds.createDimension("y", len(y))
        p = ds.createVariable("goes_imager_projection", "i4")
        p.setncatts(PROJ)
        for name, arr in (("x", x), ("y", y)):
            v = ds.createVariable(name, "i2", (name,))
            v.scale_factor = float(arr[1] - arr[0])
            v.add_offset = float(arr[0])
            v[:] = arr
        _, unit, vmin, vmax = config.BANDS[band]
        v = ds.createVariable("CMI", "i2", ("y", "x"), fill_value=-1, zlib=True, chunksizes=(226, 226))
        v.setncattr("_Unsigned", "true")
        if unit == "K":
            data = field(x, y)
            v.scale_factor = np.float32(0.01)
            v.add_offset = np.float32(0.0)
        else:
            data = (field(x, y) - 100.0) / 300.0
            v.scale_factor = np.float32(2.0e-5)
            v.add_offset = np.float32(0.0)
        v[:] = data
        d = ds.createVariable("DQF", "i1", ("y", "x"))
        d[:] = 0
        ds.time_coverage_start = start.strftime("%Y-%m-%dT%H:%M:%S.0Z")


def test_subsatellite_point():
    proj = Projection.from_attrs(PROJ)
    x, y = latlon_to_scan(np.array(0.0), np.array(-75.2), proj)
    assert abs(float(x)) < 1e-9 and abs(float(y)) < 1e-9
    # Brasília é visível e fica a leste/sul do ponto subsatélite
    x, y = latlon_to_scan(np.array(-15.8), np.array(-47.9), proj)
    assert float(x) > 0 and float(y) < 0


def test_remap_linear_field(tmp_path):
    path = tmp_path / "OR_ABI-L2-CMIPF-M6C13_G19_s20263381200208_e1_c1.nc"
    make_abi(path, "C13", datetime(2026, 12, 4, 12, tzinfo=timezone.utc))
    out = abi.read_band(path, "C13")
    lons, lats = target_axes()
    assert out.shape == (len(lats), len(lons))
    proj = Projection.from_attrs(PROJ)
    LON, LAT = np.meshgrid(lons, lats)
    sx, sy = latlon_to_scan(LAT, LON, proj)
    expect = 250.0 + 150.0 * sx / 0.15 - 40.0 * sy / 0.15
    ok = np.isfinite(out)
    assert ok.mean() > 0.99
    assert np.nanmax(np.abs(out[ok] - expect[ok])) < 0.05


def test_block_band(tmp_path):
    path = tmp_path / "OR_ABI-L2-CMIPF-M6C02_G19_s20263381200208_e1_c1.nc"
    make_abi(path, "C02", datetime(2026, 12, 4, 12, tzinfo=timezone.utc), block=4)
    out = abi.read_band(path, "C02")
    assert np.isfinite(out).mean() > 0.99
    assert 0.0 <= np.nanmin(out) and np.nanmax(out) <= 1.2


def test_encode_png(tmp_path):
    hi = np.full((20, 30), 250.0, dtype=np.float32)
    hi[0, 0] = np.nan
    enc = abi.encode_band("C13", hi, True)
    lo = np.array(Image.open(io.BytesIO(enc["lo"])))
    h = np.array(Image.open(io.BytesIO(enc["hi"])))
    assert lo.shape == (10, 15) and h.shape == (20, 30)
    assert h[0, 0] == 0
    _, _, vmin, vmax = config.BANDS["C13"]
    assert abs(vmin + (int(h[5, 5]) - 1) / 254 * (vmax - vmin) - 250.0) < 0.4


def make_glm(path: Path, start: datetime, lats, lons, offsets):
    with netCDF4.Dataset(path, "w") as ds:
        n = len(lats)
        ds.createDimension("number_of_flashes", n)
        for name, vals in (("flash_lat", lats), ("flash_lon", lons)):
            v = ds.createVariable(name, "f4", ("number_of_flashes",))
            v[:] = vals
        t = ds.createVariable("flash_time_offset_of_first_event", "i2", ("number_of_flashes",))
        t.setncattr("_Unsigned", "true")
        t.scale_factor = np.float32(0.00038147)
        t.add_offset = np.float32(-5.0)
        t.units = "seconds since " + start.strftime("%Y-%m-%d %H:%M:%S.000")
        t[:] = offsets
        e = ds.createVariable("flash_energy", "i2", ("number_of_flashes",))
        e.setncattr("_Unsigned", "true")
        e.scale_factor = np.float32(1.52597e-15)
        e.add_offset = np.float32(0.0)
        e[:] = [3e-14] * n
        a = ds.createVariable("flash_area", "i2", ("number_of_flashes",))
        a.setncattr("_Unsigned", "true")
        a.scale_factor = np.float32(152601.9)
        a.add_offset = np.float32(0.0)
        a[:] = [5.0e8] * n
        q = ds.createVariable("flash_quality_flag", "i2", ("number_of_flashes",))
        q[:] = [0] * n


def test_glm_read_and_pack(tmp_path):
    start = datetime(2026, 12, 4, 12, 0, 20, tzinfo=timezone.utc)
    p = tmp_path / "OR_GLM-L2-LCFA_G19_s20263381200200_e20263381200400_c1.nc"
    make_glm(p, start, [-23.5, -15.8, 40.0], [-46.6, -47.9, -100.0], [1.0, 10.5, 3.0])
    fl = glm.read_flashes(p)
    assert fl["t"].size == 2  # terceiro está fora do recorte
    assert abs(fl["t"][0] - (start.timestamp() + 1.0)) < 0.01
    assert abs(fl["energy"][0] - 30.0) < 1.0
    assert abs(fl["area"][0] - 500.0) < 1.0
    t0 = glm.bin_start(fl["t"][0])
    hdr, out = glm.unpack(glm.pack(t0, fl))
    assert hdr["n"] == 2
    assert np.allclose(out["lat"], [-23.5, -15.8], atol=0.002)
    assert np.allclose(out["lon"], [-46.6, -47.9], atol=0.002)
    assert np.allclose(out["t"], fl["t"], atol=0.06)


def test_main_end_to_end(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    scan = (now - timedelta(minutes=12)).replace(second=20, microsecond=0)
    scan = scan.replace(minute=scan.minute // 10 * 10)
    src = tmp_path / "src"
    src.mkdir()
    keys = []
    doy = scan.timetuple().tm_yday
    stamp = f"{scan:%Y}{doy:03d}{scan:%H%M%S}0"
    for band in config.BANDS:
        name = f"OR_ABI-L2-CMIPF-M6{band}_G19_s{stamp}_e1_c1.nc"
        make_abi(src / name, band, scan, block=config.NATIVE_BLOCK.get(band, 1))
        keys.append((f"ABI-L2-CMIPF/x/{name}", 1))
    g_start = now - timedelta(minutes=3)
    gstamp = f"{g_start:%Y}{g_start.timetuple().tm_yday:03d}{g_start:%H%M%S}0"
    gname = f"OR_GLM-L2-LCFA_G19_s{gstamp}_e1_c1.nc"
    make_glm(src / gname, g_start, [-23.5, -23.6], [-46.6, -46.7], [1.0, 2.0])
    gkeys = [(f"GLM-L2-LCFA/x/{gname}", 1)]

    monkeypatch.setattr(s3, "list_recent", lambda product, hours, now=None: keys if product.startswith("ABI") else gkeys)
    def fake_download(key, dest):
        dest.write_bytes((src / key.rsplit("/", 1)[-1]).read_bytes())
        return dest

    monkeypatch.setattr(s3, "download", fake_download)

    out = tmp_path / "out"
    main.main(["--mode", "once", "--local", str(out), "--no-radar"])
    m = json.loads((out / "manifest.json").read_text())
    assert len(m["frames"]) == 1
    f = m["frames"][0]
    assert f["complete"] and sorted(f["hi"]) == sorted(config.HI_BANDS)
    for band in config.BANDS:
        assert (out / f"sat_{f['key']}_{band}_lo.png").exists()
    assert m["glm"] and m["glm"][-1]["n"] == 2
    assert (out / f"glm_{m['glm'][-1]['key']}.bin.gz").exists()
    # segunda execução não duplica nem apaga
    main.main(["--mode", "once", "--local", str(out), "--no-radar"])
    m2 = json.loads((out / "manifest.json").read_text())
    assert len(m2["frames"]) == 1 and m2["glm"][-1]["n"] == 2


def test_radar_decoder_and_pack():
    from nowcast import radar
    leg = radar.LEGENDS["cappi3km"]["legend"]
    col = {v: c for v, c in leg}
    a = np.zeros((2, 3, 4), dtype=np.uint8)
    def put(y, x, v):
        c = col[v]
        a[y, x] = [int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16), 255]
    put(0, 0, 40); put(0, 1, 3); put(1, 2, 72)
    codes = radar.DECODERS["cappi3km"](a)
    lo, hi = leg[0][0], leg[-1][0]
    val = lambda c: lo + (c - 1) / 254 * (hi - lo)
    assert abs(val(codes[0, 0]) - 40) < 0.3
    assert codes[0, 1] == 0 and codes[1, 0] == 0
    assert abs(val(codes[1, 2]) - 72) < 0.3
    items = [{"id": "x", "t": 1, "png": b"abc"}, {"id": "y", "t": 2, "png": b"defgh"}]
    back = radar.unpack(radar.pack(items))
    assert [b["png"] for b in back] == [b"abc", b"defgh"] and back[1]["id"] == "y"


def test_metar_decode():
    from nowcast import metar
    d = metar.decode("METAR SBGR 041800Z 15012G25KT 9999 -TSRA FEW030CB BKN040 27/M02 Q1012=")
    assert d["windDirection"] == 150 and abs(d["windSpeed"] - 22.2) < 0.1 and abs(d["windGust"] - 46.3) < 0.1
    assert d["visibility"] == 10.0 and d["temperature"] == 27 and d["dewpoint"] == -2 and d["pressure"] == 1012
    assert d["weather"] == "-TSRA" and "FEW030" in d["clouds"] and 10 < d["humidity"] < 20


def test_redemet_decoder():
    from nowcast import radar
    d = radar.REDEMET_DECODER
    a = np.zeros((1, 4, 4), dtype=np.uint8)
    a[0, 0] = [0, 255, 0, 255]       # 20 dBZ
    a[0, 1] = [255, 0, 0, 255]       # 45 dBZ
    a[0, 2] = [148, 148, 148, 255]   # cinza: sem dado
    a[0, 3] = [255, 153, 0, 255]     # ~45 (fim do laranja)
    c = d(a)
    val = lambda k: d.lo + (k - 1) / 254 * (d.hi - d.lo)
    assert abs(val(c[0, 0]) - 20) < 0.6 and abs(val(c[0, 1]) - 45) < 0.6 and c[0, 2] == 0 and 43 < val(c[0, 3]) < 45.1


def test_radar_versioned_packs(tmp_path):
    from nowcast import radar
    from nowcast.publish import LocalStore
    st = LocalStore(tmp_path)
    st.open()
    ing = radar.RadarIngest(st)
    ing.load()
    now = int(time_mod.time())
    item = {"id": "x", "src": "cptec", "kind": "value", "product": "cappi3km", "t": now, "png": b"p1"}
    ing.add("cptec", "cappi3km", item)
    ing.flush(force=True)
    (name, info), = ing.index["packs"].items()
    assert info["file"] in st.assets and info["file"] != name
    first = info["file"]
    time_mod.sleep(1.1)
    ing.add("cptec", "cappi3km", {**item, "id": "y", "png": b"p2"})
    ing.flush(force=True)
    info2 = ing.index["packs"][name]
    assert info2["file"] != first and first in st.assets  # o antigo fica até o prazo
    assert len(radar.unpack(st.get(info2["file"]))) == 2
