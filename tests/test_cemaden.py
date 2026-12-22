import json

from nowcast import radar as R


def test_hora_do_arquivo_em_utc(monkeypatch):
    est = {"acumulado": 0.79, "codestacao": "260140901A", "idtipoestacao": 1, "status": 0, "latitude": -8.813, "longitude": -35.199, "nomeestacao": "Barreiros", "uf": "PE"}
    class Resp:
        def __init__(self, upd):
            self.content = json.dumps([{"atualizado": upd, "estacao": [est]}]).encode()
    ing = object.__new__(R.RadarIngest)
    for upd, esperado in (("2026-12-22 17:40:44 UTC", "2026-12-22T17:40:44Z"), ("2026-12-22 14:40:44", "2026-12-22T17:40:44Z")):
        monkeypatch.setattr(R, "_get", lambda *a, **k: Resp(upd))
        rows = ing.cemaden_rows()
        assert rows[0]["observedAt"] == esperado and rows[0]["rain24h"] == 0.79 and rows[0]["kind"] == "pluvio"
