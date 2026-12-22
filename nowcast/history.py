"""Histórico horário das estações (últimas 48 h), usado nos meteogramas do site.

Um valor por estação e por hora cheia (UTC): fica a leitura mais próxima da hora; na
rajada fica a maior da hora. Dois arquivos na release:
  stations_history.json.gz       estações meteorológicas (todas as variáveis)
  stations_history_rain.json.gz  pluviômetros (só chuva), que são milhares
"""
from __future__ import annotations

import gzip
import json
import re
from datetime import datetime, timezone

HOURS = 48
FIELDS = ["temperature", "dewpoint", "humidity", "pressure", "windSpeed", "windGust", "windDirection", "rain1h", "rain24h", "riverLevel"]
RAIN_FIELDS = ["rain1h", "rain24h"]
# até a versão 1 o vento destas redes foi gravado com conversão indevida (as duas já publicam em km/h)
VERSION = 2
WIND_FIX = {"DCRS": 3.6, "INUMET": 1.852}
FILES = {"met": "stations_history.json.gz", "rain": "stations_history_rain.json.gz"}


def _ts(s) -> float | None:
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


class History:
    def __init__(self):
        # id -> hora -> {campo: (distância até a hora cheia em s, valor)}
        self.st: dict[str, dict[int, dict[str, tuple[float, float]]]] = {}
        self.kind: dict[str, str] = {}
        self.changed: set[str] = set()

    def add(self, row: dict, now: float) -> None:
        t = _ts(row.get("observedAt"))
        if t is None or t > now + 1800 or now - t > HOURS * 3600:
            return
        hour = int((t + 1800) // 3600)
        dist = abs(t - hour * 3600)
        kind = "rain" if row.get("kind") == "pluvio" else "met"
        sid = row["id"]
        self.kind[sid] = kind
        cell = self.st.setdefault(sid, {}).setdefault(hour, {})
        for f in (RAIN_FIELDS if kind == "rain" else FIELDS):
            v = row.get(f)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
                continue
            old = cell.get(f)
            if old is not None and (v <= old[1] if f == "windGust" else dist >= old[0]):
                continue
            cell[f] = (dist, round(float(v), 1))
            if old is None or old[1] != cell[f][1]:
                self.changed.add(kind)

    def prune(self, now: float) -> None:
        first = int(now // 3600) - HOURS + 1
        for sid in list(self.st):
            h = {k: v for k, v in self.st[sid].items() if k >= first and v}
            if h:
                self.st[sid] = h
            else:
                del self.st[sid]
                self.kind.pop(sid, None)

    def dump(self, kind: str, now: float) -> bytes:
        self.prune(now)
        last = int((now + 1800) // 3600)
        first = last - HOURS + 1
        fields = RAIN_FIELDS if kind == "rain" else FIELDS
        out = {}
        for sid, hours in self.st.items():
            if self.kind.get(sid) != kind:
                continue
            cols = []
            for f in fields:
                c = [hours[h][f][1] if h in hours and f in hours[h] else None for h in range(first, last + 1)]
                c = [int(v) if v is not None and v == int(v) else v for v in c]
                cols.append(c if any(v is not None for v in c) else 0)
            if any(cols):
                out[sid] = cols
        doc = {"updated": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "v": VERSION, "start": first * 3600, "step": 3600, "n": HOURS, "fields": fields, "stations": out}
        return gzip.compress(json.dumps(doc, separators=(",", ":")).encode(), 6, mtime=0)

    def load(self, data: bytes, kind: str) -> int:
        doc = json.loads(gzip.decompress(data))
        h0 = doc["start"] // 3600
        for sid, cols in doc["stations"].items():
            self.kind[sid] = kind
            hours = self.st.setdefault(sid, {})
            fix = WIND_FIX.get(sid.split(":")[0], 1) if doc.get("v", 1) < VERSION else 1
            for f, c in zip(doc["fields"], cols):
                for i, v in enumerate(c or []):
                    if v is not None:
                        if fix != 1 and f in ("windSpeed", "windGust"):
                            v = round(v / fix, 1)
                        # distância 0: o que já foi publicado não é trocado por leitura mais distante
                        hours.setdefault(h0 + i, {}).setdefault(f, (0.0, float(v)))
        return len(doc["stations"])


# ---- recuperação das últimas 24 h de METAR (arquivos horários públicos da NOAA)
CYCLE_URL = "https://tgftp.nws.noaa.gov/data/observations/metar/cycles/{h:02d}Z.TXT"
_STAMP = re.compile(r"^(\d{4})/(\d\d)/(\d\d) (\d\d):(\d\d)$")


def metar_cycle(text: str, ids: dict[str, str]) -> list[dict]:
    """Linhas "AAAA/MM/DD HH:MM" seguidas do METAR; só as estações de ids (ICAO -> id nosso)."""
    from . import metar as M
    out, stamp = [], None
    for line in text.splitlines():
        line = line.strip()
        m = _STAMP.match(line)
        if m:
            stamp = "{}-{}-{}T{}:{}:00Z".format(*m.groups())
            continue
        if not line or not stamp:
            continue
        toks = line.split(None, 2)
        code = toks[1] if toks[0] in ("METAR", "SPECI") and len(toks) > 1 else toks[0]
        if code in ids:
            d = M.decode(line)
            if d:
                out.append({"id": ids[code], "observedAt": stamp, "kind": "metar", **d})
        stamp = None
    return out
