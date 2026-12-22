"""Decodificador simples de METAR/SPECI (vento, visibilidade, tempo, nuvens, T/Td, QNH)."""
from __future__ import annotations

import math
import re

WIND = re.compile(r"^(VRB|\d{3})(\d{2,3})(?:G(\d{2,3}))?(KT|MPS)$")
TEMP = re.compile(r"^(M?\d{2})/(M?\d{2})?$")
QNH = re.compile(r"^([QA])(\d{4})$")
VIS = re.compile(r"^(\d{4})(NDV)?$")
CLOUD = re.compile(r"^(FEW|SCT|BKN|OVC|VV)(\d{3})")
WX = re.compile(r"^(\+|-|VC)?(MI|PR|BC|DR|BL|SH|TS|FZ)?(DZ|RA|SN|SG|IC|PL|GR|GS|UP|BR|FG|FU|VA|DU|SA|HZ|PO|SQ|FC|SS|DS)+$")


def _t(s: str) -> float:
    return -float(s[1:]) if s.startswith("M") else float(s)


def decode(raw: str) -> dict:
    out: dict = {}
    if not raw:
        return out
    toks = raw.replace("=", " ").split()
    wx, clouds = [], []
    for tok in toks:
        if tok in ("RMK", "TEMPO", "BECMG"):
            break
        m = WIND.match(tok)
        if m and "windSpeed" not in out:
            f = 1.852 if m.group(4) == "KT" else 3.6
            out["windDirection"] = None if m.group(1) == "VRB" else int(m.group(1))
            out["windSpeed"] = round(int(m.group(2)) * f, 1)
            if m.group(3):
                out["windGust"] = round(int(m.group(3)) * f, 1)
            continue
        if tok == "CAVOK":
            out["visibility"] = 10.0
            continue
        m = VIS.match(tok)
        if m and "visibility" not in out and "windSpeed" in out:
            out["visibility"] = 10.0 if m.group(1) == "9999" else round(int(m.group(1)) / 1000, 1)
            continue
        m = TEMP.match(tok)
        if m and "temperature" not in out:
            out["temperature"] = _t(m.group(1))
            if m.group(2):
                out["dewpoint"] = _t(m.group(2))
            continue
        m = QNH.match(tok)
        if m:
            v = int(m.group(2))
            out["pressure"] = float(v) if m.group(1) == "Q" else round(v / 100 * 33.8639, 1)
            continue
        m = CLOUD.match(tok)
        if m:
            clouds.append(f"{m.group(1)}{m.group(2)}")
            continue
        if WX.match(tok):
            wx.append(tok)
    t, d = out.get("temperature"), out.get("dewpoint")
    if t is not None and d is not None:
        out["humidity"] = min(100.0, round(100 * math.exp(17.625 * d / (243.04 + d)) / math.exp(17.625 * t / (243.04 + t)), 1))
    if wx:
        out["weather"] = " ".join(wx)
    if clouds:
        out["clouds"] = " ".join(clouds)
    return out
