from datetime import datetime, timezone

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
