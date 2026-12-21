"""Decodificação mínima de mensagens SYNOP (FM 12, AAXX) para o mapa de estações.

Só o que o mapa usa: temperatura, ponto de orvalho, umidade, pressão, vento, rajada,
chuva (1 h / 24 h), visibilidade, máxima e mínima. Grupos ilegíveis são ignorados.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone

_GROUP = re.compile(r"^[0-9/]{5}$")


def _num(s: str) -> int | None:
    return None if "/" in s else int(s)


def _temp(g: str) -> float | None:
    sign, v = g[1], _num(g[2:])
    if v is None or sign not in "01":
        return None
    return round((-v if sign == "1" else v) / 10.0, 1)


def _rain(rrr: int | None) -> float | None:
    if rrr is None:
        return None
    if rrr == 990:
        return 0.0  # traço
    if rrr > 990:
        return round((rrr - 990) / 10.0, 1)
    return float(rrr)


_RAIN_HOURS = {"1": 6, "2": 12, "3": 18, "4": 24, "5": 1, "6": 2, "7": 3, "8": 9, "9": 15}


def _vis_km(vv: int | None) -> float | None:
    if vv is None:
        return None
    if vv <= 50:
        return vv / 10.0
    if 56 <= vv <= 80:
        return float(vv - 50)
    if 81 <= vv <= 88:
        return float(30 + (vv - 80) * 5)
    if vv == 89:
        return 70.0
    return None


def _rh(t: float | None, td: float | None) -> float | None:
    if t is None or td is None:
        return None
    a, b = 17.625, 243.04
    return round(max(0.0, min(100.0, 100 * math.exp(a * td / (b + td) - a * t / (b + t)))), 1)


def decode_report(text: str, ref: datetime) -> dict | None:
    """Decodifica um relatório 'AAXX YYGGi IIiii ...=' já sem quebras de linha."""
    tok = text.replace("=", " ").split()
    try:
        i = tok.index("AAXX")
    except ValueError:
        return None
    if len(tok) < i + 4:
        return None
    head, wmo = tok[i + 1], tok[i + 2]
    if not (_GROUP.match(head) and wmo.isdigit() and len(wmo) == 5):
        return None
    day, hour, iw = _num(head[:2]), _num(head[2:4]), head[4]
    if day is None or hour is None or not (1 <= day <= 31 and 0 <= hour <= 23):
        return None
    # dia do mês -> data: o relatório é recente, então procura o mesmo dia nos últimos 3 dias
    obs = None
    for back in range(0, 4):
        c = (ref - timedelta(days=back)).replace(hour=hour, minute=0, second=0, microsecond=0)
        if c.day == day and c <= ref + timedelta(hours=1):
            obs = c
            break
    if obs is None:
        return None
    knots = iw in "34"
    groups = [g for g in tok[i + 3:] if g != "NIL"]
    out: dict = {"wmo": wmo, "observedAt": obs.strftime("%Y-%m-%dT%H:%M:%SZ")}
    if not groups:
        return None
    # iRixhVV e Nddff
    if len(groups) >= 2 and _GROUP.match(groups[0]) and _GROUP.match(groups[1]):
        out["visibility"] = _vis_km(_num(groups[0][3:5]))
        dd, ff = _num(groups[1][1:3]), _num(groups[1][3:5])
        rest = groups[2:]
        if ff == 99 and rest and rest[0].startswith("00"):
            ff = _num(rest[0][2:5])
            rest = rest[1:]
        if ff is not None:
            out["windSpeed"] = round(ff * (1.852 if knots else 3.6), 1)
        if dd is not None and dd != 99 and ff:
            out["windDirection"] = (dd * 10) % 360
    else:
        return None
    section = 1
    for g in rest:
        if g == "333":
            section = 3
            continue
        if g in ("444", "555") or (len(g) == 5 and g.startswith("222")):
            section = 0  # navio, nuvens abaixo da estação e dados nacionais: não usados
            continue
        if not _GROUP.match(g) or section == 0:
            continue
        k = g[0]
        if section == 1:
            if k == "1":
                out["temperature"] = _temp(g)
            elif k == "2" and g[1] in "01":
                out["dewpoint"] = _temp(g)
            elif k == "3":
                v = _num(g[1:])
                if v is not None:
                    out["stationPressure"] = round((v + 10000 if v < 1000 else v) / 10.0, 1)
            elif k == "4":
                v = _num(g[1:])
                if v is not None:
                    p = (v + 10000 if v < 1000 else v) / 10.0
                    if 850 <= p <= 1090:
                        out["pressure"] = round(p, 1)
            elif k == "6":
                r, tr = _rain(_num(g[1:4])), g[4]
                h = _RAIN_HOURS.get(tr)
                if r is not None and h == 1:
                    out["rain1h"] = r
                elif r is not None and h == 24:
                    out["rain24h"] = r
        elif section == 3:
            if k == "1":
                out["tempMax"] = _temp(g)
            elif k == "2":
                out["tempMin"] = _temp(g)
            elif k == "6":
                r, tr = _rain(_num(g[1:4])), g[4]
                h = _RAIN_HOURS.get(tr)
                if r is not None and h == 1:
                    out["rain1h"] = r
                elif r is not None and h == 24:
                    out.setdefault("rain24h", r)
            elif k == "7":
                v = _num(g[1:])
                if v is not None and v != 9999:
                    out["rain24h"] = round(v / 10.0, 1) if v < 9998 else 0.0
            elif g.startswith("910") or g.startswith("911"):
                v = _num(g[3:])
                if v is not None:
                    gust = round(v * (1.852 if knots else 3.6), 1)
                    out["windGust"] = max(out.get("windGust") or 0, gust)
    out["humidity"] = _rh(out.get("temperature"), out.get("dewpoint"))
    return out


def reports(bulletin_text: str):
    """Separa os relatórios AAXX de um arquivo de boletins (vários boletins, '=' no fim de cada relatório)."""
    for bulletin in re.split(r"#{4}\d+#{4}", bulletin_text):
        flat = re.sub(r"\s+", " ", bulletin)
        m = re.search(r"\bAAXX (\S{5}) ", flat)
        if not m:
            continue
        head = m.group(1)
        body = flat[m.end():]
        for rep in body.split("="):
            rep = rep.strip()
            if len(rep) >= 11 and rep[:5].isdigit():
                yield f"AAXX {head} {rep}"
