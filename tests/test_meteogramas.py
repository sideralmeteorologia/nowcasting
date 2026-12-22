import numpy as np

from nowcast import meteogramas as MG


def _cube(ny, nx, nt=9):
    rng = np.random.default_rng(3)
    t2 = 25 + np.cumsum(rng.normal(0, 1.5, (nt, ny, nx)), axis=0).astype(np.float32)
    t2[4, 3, 5] = np.nan
    pr = np.maximum(rng.normal(-1, 4, (nt, ny, nx)), 0)
    return {"t2": t2, "pr": pr}


def _file(c, lat, lon):
    names = ["t2", "pr"]
    q = np.stack([MG.quantize(n, c[n]) for n in names])
    return MG.build_file({"id": "x", "init": "2026-12-22T00:00:00Z", "hours": list(range(9))}, names, q, lat, lon)


def _check(got, want, scale):
    assert np.array_equal(np.isnan(got), np.isnan(want))
    assert np.nanmax(np.abs(got - want)) <= scale / 2 + 1e-4


def test_curved_grid_roundtrip():
    ny, nx = 20, 27                       # blocos incompletos nas bordas
    yy, xx = np.mgrid[0:ny, 0:nx]
    lat = -33 + yy * .036 + xx * .0009
    lon = -55 + xx * .041 - yy * .0011
    c = _cube(ny, nx)
    blob, head = _file(c, lat, lon)
    for y, x in ((3, 5), (0, 0), (ny - 1, nx - 1), (11, 6), (6, 12)):
        r = MG.read_point(blob, lat[y, x], lon[y, x])
        assert abs(r["lat"] - lat[y, x]) < 1e-3 and abs(r["lon"] - lon[y, x]) < 1e-3
        _check(r["series"]["t2"], c["t2"][:, y, x], .1)
        _check(r["series"]["pr"], c["pr"][:, y, x], .02)
    assert head % 4 == 0


def test_regular_grid_roundtrip():
    lat, lon = np.linspace(15, -60, 31), np.linspace(-85, -30, 23)   # norte -> sul
    c = _cube(31, 23)
    blob, _ = _file(c, lat, lon)
    r = MG.read_point(blob, lat[17] + .3, lon[9] - .4)
    assert abs(r["lat"] - lat[17]) < 1e-3 and abs(r["lon"] - lon[9]) < 1e-3
    _check(r["series"]["t2"], c["t2"][:, 17, 9], .1)


def test_accumulated_rain_becomes_steps():
    acc = np.array([0, 1, 1, np.nan, 4, 3.9, 10], np.float32).reshape(-1, 1, 1)
    out = MG.accum_to_steps(acc)[:, 0, 0]
    assert np.isnan(out[3])
    assert np.allclose(np.delete(out, 3), [0, 1, 0, 3, 0, 6], atol=1e-5)


def test_window_max_and_fraction():
    a = np.zeros((9, 11), np.float32)
    a[4, 5] = 50
    m = MG._window(a, 2, "max")
    assert (m[2:7, 3:8] == 50).all() and m.sum() == 25 * 50
    n = MG._window(np.ones_like(a), 2, "sum")
    assert n[4, 5] == 25 and n[0, 0] == 9


def test_nwp_fields_choose_the_right_ones():
    ones = np.ones((2, 2), np.float32)
    f = [({"short_name": "tp", "level": 0, "units": "m", "step_range": "0-24"}, ones * .01),
         ({"short_name": "2t", "level": 2, "units": "K", "step_range": "24", "source_file": "aigefs.sfc.avg.f024"}, ones * 300),
         ({"short_name": "2t", "level": 2, "units": "K", "step_range": "24", "source_file": "aigefs.t06z.sfc.spr.f024.grib2"}, ones * .7),
         ({"short_name": "tcc", "level": 0, "units": "(0 - 1)", "step_range": "24"}, ones * .4)]
    out = MG.nwp_fields("data/ecmwf_ifs/south_america", 24, f)
    assert np.allclose(out["_acc"], 10) and np.allclose(out["t2"], 26.85, atol=1e-3)
    assert np.allclose(out["t2_sd"], .7) and np.allclose(out["cloud"], 40)
    g = MG.nwp_fields("data/cmc_geps/south_america", 24, [
        ({"short_name": "prmsl", "level": 0, "step_range": "24"}, ones * 101000),
        ({"short_name": "prmsl", "level": 0, "step_range": "24"}, ones * 80),
        ({"short_name": "10si", "level": 10, "step_range": "24", "percentile": 90}, ones * 6),
        ({"short_name": "max_i10fg", "level": 10, "step_range": "12-24", "lower_limit": 25.0}, ones * 9),
        ({"short_name": "max_i10fg", "level": 10, "step_range": "18-24", "lower_limit": 25.0}, ones * 4)])
    assert np.allclose(g["mslp"], 1010) and np.allclose(g["mslp_sd"], .8) and np.allclose(g["wp90"], 6)
    assert np.allclose(g["pg90"], 4)      # janela de 6 h tem preferência


def test_coarse_rain_rate_is_dropped():
    m = {"short_name": "prate", "level": 0, "units": "kg m**-2 s**-1", "step_range": "24"}
    coarse = np.array([[0, .001], [.004, 0]], np.float32)
    assert "_rate" not in MG.nwp_fields("data/cmc_gdps/south_america", 24, [(m, coarse)])
    assert "_rate" in MG.nwp_fields("data/cmc_gdps/south_america", 24, [(m, np.array([[0, .00014], [.0042, 0]], np.float32))])
