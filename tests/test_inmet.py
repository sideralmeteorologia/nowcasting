import gzip
import json
import time
from datetime import datetime, timedelta, timezone

import requests

from nowcast import radar as R
from nowcast.radar import inmet_series, inmet_stations


def row(code, day, hour, **kw):
    base = {"CD_ESTACAO": code, "DC_NOME": "BRASILIA", "UF": "DF", "DT_MEDICAO": day, "HR_MEDICAO": hour,
            "VL_LATITUDE": "-15.789", "VL_LONGITUDE": "-47.925", "TEM_INS": None, "CHUVA": None}
    base.update(kw)
    return base


def test_latest_and_rain():
    now = datetime(2026, 12, 21, 14, 20, tzinfo=timezone.utc)
    raw = []
    for h in range(24):
        raw.append(row("A001", "2026-12-20", f"{h:02d}00", TEM_INS="22.0", CHUVA="1.0"))
    for h in range(15):  # 14h e 15h vazias (ainda não medidas / futuro)
        raw.append(row("A001", "2026-12-21", f"{h:02d}00", TEM_INS="25.5" if h <= 13 else None, CHUVA="0.5",
                       UMD_INS="60", VEN_VEL="5", VEN_RAJ="10", VEN_DIR="90", PRE_INS="886.1", PTO_INS="17.0"))
    raw.append(row("A002", "2026-12-21", "1300", VL_LATITUDE=None, TEM_INS="30"))
    out = inmet_stations(raw, now)
    assert len(out) == 1
    s = out[0]
    assert s["id"] == "INMET:A001" and s["observedAt"] == "2026-12-21T13:00:00Z"
    assert s["temperature"] == 25.5 and s["windSpeed"] == 18.0 and s["windGust"] == 36.0
    # 24 h até 13Z: 14..23Z de ontem (10 x 1.0) + 00..13Z de hoje (14 x 0.5)
    assert s["rain24h"] == 17.0 and s["rain1h"] == 0.5
    assert s["name"] == "Brasilia"


def test_historico_leva_todas_as_horas_e_ignora_as_vazias():
    now = datetime(2026, 12, 21, 14, 20, tzinfo=timezone.utc)
    raw = [row("A001", "2026-12-21", "1200", TEM_INS="24", VEN_RAJ="12.5", CHUVA="0"), row("A001", "2026-12-21", "1300", TEM_INS="25"),
           row("A001", "2026-12-21", "1400"), row("A001", "2026-12-21", "1800", TEM_INS="30")]
    out = inmet_series(raw, now)
    assert [(r["id"], r["observedAt"][11:13], r["temperature"], r["windGust"]) for r in out] == [("INMET:A001", "12", 24.0, 45.0), ("INMET:A001", "13", 25.0, None)]


def test_erro_do_token_aparece_no_log_sem_o_token(monkeypatch):
    linhas = []
    class Resp:
        status_code, content = 403, b"x"
    ing = object.__new__(R.RadarIngest)
    monkeypatch.setenv("INMET_TOKEN", "SEGREDO123")
    monkeypatch.setattr(R._s, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(R, "log", linhas.append)
    assert ing.inmet_rows() == []
    assert any("25 de 25" in x and "HTTP 403" in x for x in linhas) and not any("SEGREDO123" in x for x in linhas)


def _iso(horas):
    return (datetime.now(timezone.utc) - timedelta(hours=horas)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _est(code, horas, temp=20.0):
    return {"id": f"INMET:{code}", "network": "INMET", "code": code, "observedAt": _iso(horas), "temperature": temp}


class Loja:
    def __init__(self, rows):
        campos = ["id", "network", "code", "observedAt", "temperature"]
        self.data = gzip.compress(json.dumps({"fields": campos, "rows": [[r.get(k) for k in campos] for r in rows]}).encode())

    def get(self, name):
        assert name == "stations.json.gz"
        return self.data


def test_sem_conexao_desiste_cedo(monkeypatch):
    linhas, pedidos = [], []
    def get(*a, **k):
        pedidos.append(k["timeout"])
        time.sleep(0.02)
        raise requests.ConnectTimeout("url com SEGREDO123")
    ing = object.__new__(R.RadarIngest)
    monkeypatch.setenv("INMET_TOKEN", "SEGREDO123")
    monkeypatch.setattr(R._s, "get", get)
    monkeypatch.setattr(R, "log", linhas.append)
    assert ing.inmet_rows() == [] and ing.inmet_down()
    assert 4 <= len(pedidos) <= 8 and pedidos[0] == (5, 60)
    assert any("25 de 25" in x and "ConnectTimeout" in x for x in linhas) and not any("SEGREDO123" in x for x in linhas)


def test_mantem_a_ultima_leitura_publicada_por_3_horas():
    ing = object.__new__(R.RadarIngest)
    ing.store = Loja([_est("A001", 1), _est("A002", 4), {**_est("X", 1), "id": "SBBR", "network": "REDEMET"}])
    out = ing.inmet_keep_last([])
    assert [(r["id"], r["temperature"]) for r in out] == [("INMET:A001", 20.0)]


def test_leitura_nova_substitui_e_mais_antiga_nao():
    ing = object.__new__(R.RadarIngest)
    ing.store = Loja([_est("A001", 2), _est("A002", 1)])
    out = {r["code"]: r["temperature"] for r in ing.inmet_keep_last([_est("A001", 1, 25.0), _est("A002", 2, 30.0), _est("A003", 6, 15.0)])}
    assert out == {"A001": 25.0, "A002": 20.0, "A003": 15.0}
    # sem conexão, horas antigas do cache não entram
    ing._inmet_offline = 4
    assert "A003" not in {r["code"] for r in ing.inmet_keep_last([_est("A003", 6)])}
