from datetime import datetime, timezone
from nowcast.radar import inumet_parse

def test_inumet_parse_ultimo_valor():
    now = datetime(2026, 12, 21, 17, 0, tzinfo=timezone.utc).timestamp()
    d = {"estaciones": [{"id": 1, "nombre": "Prado", "latitud": -34.86, "longitud": -56.2, "codigoOMM": "86585", "tipoAutomatica": True},
                        {"id": 2, "nombre": "Sem dado", "latitud": -33, "longitud": -55}],
         "variables": [{"idStr": "TempAire"}, {"idStr": "IntViento"}],
         "fechas": ["2026-12-21T12:00:00.000-03:00", "2026-12-21T13:00:00.000-03:00"],
         "observaciones": [{"iFechas": [0, 1], "datos": [["24.1", "25.3"], [None, None]]},
                           {"iFechas": [0, 1], "datos": [["10", None], [None, None]]}]}
    rows = inumet_parse(d, now)
    assert len(rows) == 1
    r = rows[0]
    assert r["temperature"] == 25.3 and r["windSpeed"] == 10.0 and r["observedAt"] == "2026-12-21T16:00:00Z"
    assert r["network"] == "INUMET" and r["uf"] == "UY"


def test_cge_parse():
    from nowcast.radar import cge_parse
    page = ("<b>Atual:</b> 32.4 °C Mãxima: 32.8 °C <b>Atual:</b> 49.3% Mãxima: 87.8% Direção: WNW "
            "Velocidade: 10.2 km/h Rajada: 16.9 km/h Atual: 919.4 hPa")
    v = cge_parse(page)
    assert v == {"temperature": 32.4, "humidity": 49.3, "windSpeed": 10.2, "windGust": 16.9, "windDirection": 292.5}
