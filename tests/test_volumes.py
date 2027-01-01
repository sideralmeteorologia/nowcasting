import gzip
import json
import time

import netCDF4
import numpy as np
import pytest

from nowcast import volumes as V
from nowcast.publish import LocalStore

N = 200


def field():
    z = np.full((15, N, N), -99.0)
    y, x = np.mgrid[:N, :N]
    r = np.hypot(y - 60, x - 140)                 # célula a nordeste (linha 0 = norte)
    for k in range(15):
        h = k + 2
        v = 62 - 1.2 * r - 2.5 * max(0, h - 5)
        z[k] = np.where(v > 0, v, z[k])
    return z


def nc(z, north_first=True, step=.009):
    lat = -27 - np.arange(N) * step
    lon = -53 + np.arange(N) * step
    if not north_first:
        lat, z = lat[::-1], z[:, ::-1]
    ds = netCDF4.Dataset("t.nc", "w", memory=1024)
    for d, n in (("time", 1), ("sfc", 15), ("lat", N), ("lon", N)):
        ds.createDimension(d, n)
    for n, v in (("sfc", np.arange(2000, 17000, 1000)), ("lat", lat), ("lon", lon)):
        ds.createVariable(n, "f8", (n,))[:] = v
    ds.createVariable("dbz", "f8", ("time", "sfc", "lat", "lon"), fill_value=-99.0)[:] = z[None]
    return bytes(ds.close())


def test_planos_conferem_com_o_arquivo():
    z = field()
    planes, meta = V.build(nc(z))
    assert len(planes) == len(V.PLANES) == 19 and meta["nx"] == meta["ny"] == N
    want = np.where(z >= V.MIN_DBZ, z, np.nan)
    for k in range(15):
        got = V.decode(planes[k], (N, N), .5)
        both = np.isfinite(got) & np.isfinite(want[k])
        assert np.abs(got[both] - want[k][both]).max() <= .2501
        assert (np.isfinite(got) != np.isfinite(want[k])).sum() < 40          # só a beirada fraca some
    assert meta["max"] == 62
    la, lo, dbz, t18, t45 = meta["cel"][0]
    assert abs(la - (-27 - 60 * .009)) < .01 and abs(lo - (-53 + 140 * .009)) < .01 and dbz == 62
    assert t18 == 16 and abs(t45 - (5 + 17 / 2.5)) < .15                        # 62 - 2,5 (h-5) = 45
    w, s, e, n = meta["box"]
    assert w < -53 < e and s < n and abs(n - (-27 + .0045)) < 1e-4


def test_arquivo_com_sul_primeiro_da_o_mesmo_resultado():
    a, ma = V.build(nc(field()))
    b, mb = V.build(nc(field(), north_first=False))
    assert a == b and ma == mb


def test_traco_de_interferencia_sai_e_celula_fica():
    z = field()
    i = np.arange(12, 99)
    for w in (0, 1, 2):
        z[:4, 99 + w, 99 - i] = 30                                             # traço reto para oeste
    z = np.where(z >= V.MIN_DBZ, z, np.nan)
    out = V.clean(z)
    assert np.isfinite(out[0, 99:102, :88]).sum() < 10
    assert np.isfinite(out[0, 55:65, 135:145]).all()


def test_anel_da_borda_e_chuvisco_de_ruido_saem():
    rng = np.random.default_rng(1)
    z = field()
    y, x = np.mgrid[:N, :N]
    r = np.hypot(y - 99.5, x - 99.5)
    z[0] = np.where((r > 88) & (r < 91) & (z[0] < 0), 9, z[0])
    z[1] = np.where((rng.random((N, N)) < .2) & (z[1] < 0), 8, z[1])
    out = V.clean(np.where(z >= V.MIN_DBZ, z, np.nan))
    far = np.hypot(y - 60, x - 140) > 60
    assert np.isfinite(out[0][far]).sum() == 0 and np.isfinite(out[1][far]).sum() < 60
    assert np.nanmax(out[0]) == 62


def test_grade_estranha_e_recusada():
    with pytest.raises(ValueError):
        V.build(nc(field(), step=0.0))


class Resp:
    def __init__(self, content=b"", js=None):
        self.content, self.js = content, js

    def raise_for_status(self):
        pass

    def json(self):
        return self.js


def item(radar, t, href=None):
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    href = href or f"https://data.inpe.br/bdc/data/br-weather-radar-cappi/sdcsc/{radar}/cappi/cappi15l/2027/01/R1_{t}.nc"
    return {"properties": {"datetime": iso, "owner": "sdcsc", "radar": radar}, "assets": {"cappi15l": {"href": href}}}


def test_ciclo_publica_indice_e_apaga_o_velho(tmp_path):
    now = int(time.time()) // 60 * 60
    body = nc(field())
    v = V.Volumes(lambda *_: None)
    items = [item("chapeco", now - 600), item("chapeco", now - 1200), item("chapeco", now - 5 * 3600), item("gama", now - 600, "https://outro.site/x.nc")]
    v.http = type("H", (), {"get": lambda _s, url, **_k: Resp(js={"features": items}) if "stac" in url else Resp(body)})()
    store = LocalStore(tmp_path)
    store.put("vol_202601010000_1700000000.bin", b"orfao")
    store.put("rpk_cptec_x.bin", b"outro")
    v.load(store)
    assert set(store.assets) == {"rpk_cptec_x.bin"}
    v.collect()
    assert v.publish(store) == 2 and v.publish(store) == 0
    idx = json.loads(gzip.decompress(store.get(V.INDEX)))
    assert [s["t"] for s in idx["scans"]] == [now - 1200, now - 600] and list(idx["radares"]) == ["chapeco"]
    s = idx["scans"][1]
    raw = store.get(s["f"])
    at = s["o"] + sum(s["n"][:15])
    assert np.nanmax(V.decode(raw[at:at + s["n"][15]], (N, N), .5)) == 62
    v.collect()
    assert not v.ready                                                        # não baixa de novo
    w = V.Volumes(lambda *_: None)
    w.load(store)
    assert w.seen == {("chapeco", now - 600), ("chapeco", now - 1200)}
    w.scans[0]["t"] -= 6 * 3600
    w.scans[1]["t"] -= 6 * 3600
    w.publish(store)
    assert json.loads(gzip.decompress(store.get(V.INDEX)))["scans"] == [] and s["f"] not in store.assets


def test_arquivo_ruim_nao_derruba_e_leitura_em_paralelo_e_segura():
    import threading

    v = V.Volumes(lambda *_: None)
    body = nc(field())
    try:
        with pytest.raises(Exception):
            v.build(b"isto nao e netcdf")
        stop = threading.Event()

        def busy():
            while not stop.is_set():                       # o laço principal lendo outros NetCDF
                V.read_nc(body)

        t = threading.Thread(target=busy)
        t.start()
        for _ in range(12):
            assert v.build(body)[1]["max"] == 62
        stop.set()
        t.join()
    finally:
        v.close()
