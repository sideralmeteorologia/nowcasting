from datetime import datetime, timezone
from nowcast.history import History, metar_cycle, HOURS

NOW = datetime(2026, 12, 22, 14, 20, tzinfo=timezone.utc).timestamp()


def row(t, **k):
    return {"id": "X:1", "kind": "auto", "observedAt": f"2026-12-22T{t}:00Z", **k}


def test_hora_mais_proxima_rajada_maxima_e_ida_e_volta():
    h = History()
    h.add(row("12:50", temperature=20.0, windGust=30), NOW)
    h.add(row("13:00", temperature=21.0, windGust=10), NOW)
    h.add(row("13:20", temperature=25.0, windGust=55.4), NOW)
    h.add(row("14:10", temperature=26.0), NOW)
    h.add({"id": "C:9", "kind": "pluvio", "observedAt": "2026-12-22T14:00:00Z", "rain24h": 12.4}, NOW)
    assert h.changed == {"met", "rain"}
    met, rain = h.dump("met", NOW), h.dump("rain", NOW)
    g = History()
    assert g.load(met, "met") == 1 and g.load(rain, "rain") == 1
    hr = int(datetime(2026, 12, 22, 13, tzinfo=timezone.utc).timestamp() // 3600)
    assert g.st["X:1"][hr]["temperature"][1] == 21.0
    assert g.st["X:1"][hr]["windGust"][1] == 55.4
    assert g.st["X:1"][hr + 1]["temperature"][1] == 26.0
    assert g.st["C:9"][hr + 1]["rain24h"][1] == 12.4
    assert g.dump("met", NOW) == met and not g.changed


def test_descarta_velho_e_futuro():
    h = History()
    h.add({"id": "X:1", "kind": "auto", "observedAt": "2026-12-19T00:00:00Z", "temperature": 1}, NOW)
    h.add({"id": "X:1", "kind": "auto", "observedAt": "2026-12-23T00:00:00Z", "temperature": 1}, NOW)
    assert not h.st
    h.add(row("13:00", temperature=1.0), NOW)
    h.prune(NOW + (HOURS + 2) * 3600)
    assert not h.st


def test_metar_cycle():
    txt = "2026/12/22 13:00\nSBGR 221300Z 10005KT 9999 FEW030 28/18 Q1015\n\n2026/12/22 13:00\nKJFK 221300Z 10005KT 10SM 01/M05 A3010\n\n2026/12/22 13:05\nMETAR SBPA 221305Z 18010G22KT 9999 30/21 Q1009\n"
    r = metar_cycle(txt, {"SBGR": "REDEMET:SBGR", "SBPA": "REDEMET:SBPA"})
    assert [x["id"] for x in r] == ["REDEMET:SBGR", "REDEMET:SBPA"]
    assert r[0]["temperature"] == 28 and r[0]["observedAt"] == "2026-12-22T13:00:00Z"
    assert r[1]["windGust"] == 40.7 and r[1]["pressure"] == 1009


def test_vento_gravado_com_conversao_errada_e_corrigido_ao_carregar():
    import gzip, json
    now = 1_797_957_000.0
    h = History()
    for sid, vento in (("DCRS:37", 227.2), ("INUMET:4", 27.8), ("METAR:SBPA", 20.4)):
        h.add({"id": sid, "kind": "auto", "observedAt": "2026-12-22T16:00:00Z", "windSpeed": vento, "temperature": 25}, now)
    doc = json.loads(gzip.decompress(h.dump("met", now)))
    velho = {**doc}
    velho.pop("v")
    def le(d):
        g = History()
        g.load(gzip.compress(json.dumps(d).encode()), "met")
        return {k: next(iter(v.values()))["windSpeed"][1] for k, v in g.st.items()}
    assert le(velho) == {"DCRS:37": 63.1, "INUMET:4": 15.0, "METAR:SBPA": 20.4}
    assert le(doc) == {"DCRS:37": 227.2, "INUMET:4": 27.8, "METAR:SBPA": 20.4}
