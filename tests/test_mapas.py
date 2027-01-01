import numpy as np

from nowcast import mapas as MP


def test_codigo_vai_e_volta():
    for name, v in (("t2", 23.4), ("acc", 87.0), ("dbz", 52.5), ("mslp", 1008.2), ("cape", 1800.0)):
        back = MP.decode(name, MP.encode(name, np.array([v, np.nan])))
        kind, _a, b = MP.CODES[name]
        tol = b if kind == "l" else 2 * np.sqrt(v * b) + b
        assert abs(back[0] - v) <= tol
        assert np.isnan(back[1])


def test_grade_regular_fica_no_lugar():
    lat, lon = np.meshgrid(np.arange(-30, -19.9, .25), np.arange(-60, -49.9, .25), indexing="ij")
    idx, box = MP.target(lat, lon)
    assert (idx >= 0).all()
    H, W = idx.shape
    assert abs(lat.ravel()[idx[0, 0]] + 20) < .3 and abs(lon.ravel()[idx[0, W - 1]] + 50) < .3
    assert box[0] < -60 < box[2] and box[1] < -30 < box[3]


def test_grade_curva_sem_buracos_no_meio():
    y, x = np.meshgrid(np.linspace(-1, 1, 90), np.linspace(-1, 1, 110), indexing="ij")
    lat, lon = -25 + 6 * y - .6 * x * x, -50 + 7 * x * (1 + .05 * y)
    idx, _ = MP.target(lat, lon)
    H, W = idx.shape
    assert (idx[H // 5: -H // 5, W // 5: -W // 5] >= 0).all()
    assert (idx == -1).any()


def test_acumulado_e_24h():
    hours = list(range(0, 61))
    raw = {"pr": np.full((61, 2, 2), 10, np.int16)}
    raw["pr"][0] = 0
    out = MP.derive({"vars": [["pr", .1]], "hours": hours}, raw)
    assert np.allclose(out["acc"][-1], 60) and np.allclose(out["r24"][-1], 24)
    assert np.isnan(out["r24"][10]).all()
