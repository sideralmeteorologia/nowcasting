"""Chuva do WRF de teste x pluviômetros, 06Z de 23/12 até a última hora comum."""
import glob, sys, os, gzip, json
import numpy as np
from datetime import datetime, timezone
sys.path.insert(0, ".")
from nowcast import radar as R
ing = R.RadarIngest(None)
import subprocess
raw = []
D = int(sys.argv[1])
base = R.RadarIngest.INMET_API
import requests
from concurrent.futures import ThreadPoolExecutor as P
tok = os.environ["INMET_TOKEN"].strip()
def hora(k):
    dia, h = D + k // 24, k % 24
    for _ in range(3):
        try: return requests.get(f"{base}/2026-12-{dia:02d}/{h:02d}00/{tok}", timeout=60).json()
        except Exception as e: err = type(e).__name__
    print("RES INMET", k, err); return []
with P(4) as p:
    for x in p.map(hora, range(7, 31)): raw += x if isinstance(x, list) else []
S = {}
for r in raw:
    try: S.setdefault(r["CD_ESTACAO"], [float(r["VL_LATITUDE"]), float(r["VL_LONGITUDE"]), {}])[2][r["DT_MEDICAO"] + str(r["HR_MEDICAO"])] = float(r["CHUVA"]) if r.get("CHUVA") not in (None, "") else None
    except (KeyError, ValueError): pass
print("RES estações INMET", len(S))
for reg in ("sul", "sudeste"):
    tab = {}
    for f in sorted(glob.glob(f"sim/**/{reg}-*{sys.argv[2]}.npz", recursive=True)):
        n = f.split("/")[-1][:-4]; d = np.load(f); la, lo = d["lat"], d["lon"]
        k = 48; obs, mod, viz = [], [], []
        for s, (a, o, v) in S.items():
            ok = [q for q in v.values() if q is not None]
            q = np.hypot(la - a, (lo - o) * np.cos(np.radians(a))); i = np.unravel_index(q.argmin(), q.shape)
            if len(ok) < 21 or q[i] > .04 or not (6 < i[0] < 214 and 6 < i[1] < 214): continue
            c = d["rain"][k][i[0]-3:i[0]+4, i[1]-3:i[1]+4]
            obs.append(sum(ok)); mod.append(d["rain"][k][i]); viz.append(c.mean())
        o, m, z = map(np.array, (obs, mod, viz))
        print(f"RES {n:24s} n {len(o)} | pluviômetro média {o.mean():.1f} mm, >=10 mm {100*(o>=10).mean():.0f}%, máx {o.max():.0f} | WRF no ponto {m.mean():.1f}, >=10 mm {100*(m>=10).mean():.0f}%, máx {m.max():.0f} | correlação com a média de 28 km {np.corrcoef(o, z)[0,1]:.2f}, erro médio {np.abs(o - m).mean():.1f} mm")
