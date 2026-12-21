from datetime import datetime, timezone

from nowcast import synop

REF = datetime(2026, 12, 21, 16, 30, tzinfo=timezone.utc)


def test_brazil_report_knots_and_333():
    txt = "AAXX 21151 83781 32565 72408 10312 20195 39219 40112 56010 60004 81041 333 10334 20211 58004 70125 91025="
    r = synop.decode_report(txt, REF)
    assert r["wmo"] == "83781" and r["observedAt"] == "2026-12-21T15:00:00Z"
    assert r["temperature"] == 31.2 and r["dewpoint"] == 19.5 and r["pressure"] == 1011.2
    assert r["windDirection"] == 240 and r["windSpeed"] == 8 * 3.6
    assert r["tempMax"] == 33.4 and r["tempMin"] == 21.1 and r["rain24h"] == 12.5
    assert r["windGust"] == 25 * 3.6 and r["visibility"] == 15.0
    assert 40 < r["humidity"] < 55


def test_knots_negative_temp_and_previous_day():
    txt = "AAXX 20004 87582 31558 63602 11023 21050 30124 40030 52018 60014 333 20263="
    r = synop.decode_report(txt, REF)
    assert r["observedAt"] == "2026-12-20T00:00:00Z"
    assert r["temperature"] == -2.3 and r["windSpeed"] == round(2 * 1.852, 1)
    assert r["pressure"] == 1003.0 and r["rain24h"] == 1.0


def test_bulletin_split():
    text = "####018####\r\r\nSMBZ01 SBBR 211500\r\r\nAAXX 21151\r\r\n83781 32565 72408 10312=\r\r\n83377 32970 50000 10280\r\r\n 20200=\r\r\n####019####\r\r\nSMAG01 SABM 211500\r\r\nAAXX 21154\r\r\n87576 NIL=\r\r\n"
    reps = list(synop.reports(text))
    assert reps[0].startswith("AAXX 21151 83781") and reps[1].startswith("AAXX 21151 83377")
    assert synop.decode_report(reps[1], REF)["temperature"] == 28.0
    assert len(reps) == 2
