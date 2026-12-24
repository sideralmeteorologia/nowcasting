"""Radar observado (dia inteiro) na grade das simulações de teste do WRF."""
import glob, json, sys, time
from concurrent.futures import ThreadPoolExecutor as P
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
import numpy as np
from scipy import ndimage as nd
sys.path.insert(0, ".")
from nowcast import radar as R

T0 = datetime(2026, 12, 23, 6, tzinfo=timezone.utc)
AGORA = datetime.now(timezone.utc) - timedelta(minutes=15)
HORAS = [T0 + timedelta(minutes=30 * k) for k in range(49)]
sim = {}
for f in glob.glob("sim/**/*.npz", recursive=True):
    d = np.load(f); sim[f.split("/")[-1][:-4]] = d
print("RES simulações", sorted(sim))
grade = {r: next(d for k, d in sim.items() if k.startswith(r)) for r in ("sul", "sudeste")}
grade = {r: (d["lat"], d["lon"]) for r, d in grade.items()}
ing = R.RadarIngest(None)
quadros = []   # (fonte, id, t, bounds, site, função que baixa)

def perto(site):
    return any(la.min() - 2.5 < site[1] < la.max() + 2.5 and lo.min() - 2.5 < site[0] < lo.max() + 2.5 for la, lo in grade.values())

vistos = set()
def redemet_hora(h):
    try:
        return ing.redemet_api("produtos/radar/maxcappi", data=h.strftime("%Y%m%d%H"), anima=8).get("data", {}).get("radar") or []
    except Exception as e:
        print("RES redemet", h.strftime("%H"), type(e).__name__, str(e)[:80]); return []
hs = [h for h in (T0 + timedelta(hours=k) for k in range(25)) if h <= AGORA + timedelta(hours=1)]
for h, frames in zip(hs, map(redemet_hora, hs)):
    n = 0
    for fr in frames:
        for it in fr:
            t = R.parse_time(it.get("data") or "")
            if not t or not it.get("path") or it["path"] == "null" or (it["localidade"], t) in vistos: continue
            site = (float(it["lon_center"]), float(it["lat_center"]))
            if not perto(site): continue
            vistos.add((it["localidade"], t)); n += 1
            b = [float(it[k]) for k in ("lon_min", "lat_min", "lon_max", "lat_max")]
            quadros.append(("redemet", it["localidade"], t, b, site, (lambda u=it["path"]: R.REDEMET_DECODER(R.load_rgba(R._get(u, timeout=60).content)).astype("f4")), R.REDEMET_DECODER))
    print("RES redemet pedido", h.strftime("%d %HZ"), "quadros novos", n)
try:
    ing.cptec_refresh_catalog()
    for r in ing.cptec_catalog:
        p = r["products"].get("cappi3km")
        if not p or not perto((r["lon"], r["lat"])): continue
        try:
            j = R._get(f"{R.CPTEC}/paths/radar/layers/{quote(p['layer'], safe='')}/times", cptec=True, timeout=25).json()
        except Exception as e:
            print("RES cptec", r["id"], type(e).__name__); continue
        ts = sorted(t for t in (R.parse_time(x) for x in j.get("times") or []) if t and t >= T0.timestamp() - 600)
        print("RES cptec", r["id"], len(ts), R.iso(ts[0]) if ts else "-", R.iso(ts[-1]) if ts else "-")
        for t in ts:
            s = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y%m%d%H%M")
            u = f"{R.CPTEC}/paths/frames/radar/{quote(p['layer'], safe='')}/{s}/full?v={ing.cptec_version}"
            quadros.append(("cptec", r["id"], t, r["bounds"], (r["lon"], r["lat"]), (lambda u=u: R.DECODERS["cappi3km"](R.load_rgba(R._get(u, cptec=True, timeout=40).content)).astype("f4")), R.DECODERS["cappi3km"]))
except Exception as e:
    print("RES cptec falhou", type(e).__name__, str(e)[:120])

merc = lambda la: np.log(np.tan(np.pi / 4 + np.radians(la) / 2))
out = {}
for fonte in ("redemet", "cptec"):
    for r, (la, lo) in grade.items():
        Z = np.full((49, *la.shape), np.nan, "f4"); usados = {}
        tarefas = []
        for k, h in enumerate(HORAS):
            if h > AGORA: break
            por = {}
            for q in quadros:
                if q[0] != fonte: continue
                dt = abs(q[2] - h.timestamp())
                if dt <= 600 and dt < por.get(q[1], (1e9,))[0]: por[q[1]] = (dt, q)
            tarefas += [(k, q) for _, q in por.values()]
        def faz(x):
            k, q = x; _, rid, t, b, site, baixa, dec = q
            dist = np.hypot(la - site[1], (lo - site[0]) * np.cos(np.radians(site[1]))) * 111.2
            if dist.min() > 200: return None
            c = None
            for _ in range(2):
                try: c = baixa(); break
                except Exception: time.sleep(2)
            if c is None: return None
            H, W = c.shape
            z = np.where(c > 0, 10 ** ((dec.lo + (c - 1) / 254 * (dec.hi - dec.lo)) / 10), 0)
            km = (b[2] - b[0]) * 111.2 * np.cos(np.radians(site[1])) / W
            z = nd.uniform_filter(z, max(1, round(4 / km)))
            i = ((lo - b[0]) / (b[2] - b[0]) * W).astype(int); j = ((merc(b[3]) - merc(la)) / (merc(b[3]) - merc(b[1])) * H).astype(int)
            ok = (i >= 0) & (i < W) & (j >= 0) & (j < H) & (dist <= 200)
            v = np.full(la.shape, np.nan, "f4"); v[ok] = z[j[ok], i[ok]]
            return k, rid, v
        with P(8) as p:
            for x in p.map(faz, tarefas):
                if x: k, rid, v = x; Z[k] = np.fmax(Z[k], v); usados[rid] = usados.get(rid, 0) + 1
        db = np.where(np.isnan(Z), 255, np.clip(np.round(10 * np.log10(np.maximum(Z, 1))), 0, 80)).astype("u1")
        out[f"{fonte}_{r}"] = db
        print("RES", fonte, r, "radares", usados, "cobertura %", [int(100 * (q != 255).mean()) for q in db])
for n, d in sim.items():
    out["sim_" + n] = np.clip(np.round(d["dbz"].astype("f4")), 0, 80).astype("u1")
for r, (la, lo) in grade.items(): out["lat_" + r], out["lon_" + r] = la.astype("f4"), lo.astype("f4")
for r in ("sul", "sudeste"):
    for e in ("antiga", "completa"):
        d = sim.get(f"{r}-{e}-mp8")
        if d is not None: out[f"hgt_{r}_{e}"] = d["hgt"].astype("f4")
np.savez_compressed("teste/resultado.npz", **out)
