import gzip
import json
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from nowcast import avisos as A
from nowcast.publish import LocalStore

iso = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def cap(idt="1", tipo="Alert", sev="Severe", ini=0, fim=3600, ref="", poly="-25,-50 -25,-49 -26,-49 -26,-50 -25,-50", status="Actual"):
    now = time.time()
    return ET.fromstring(f"""<cap:alert xmlns:cap="urn:oasis:names:tc:emergency:cap:1.2"><cap:identifier>{idt}</cap:identifier><cap:sender>x</cap:sender>
<cap:sent>{iso(now - 60)}</cap:sent><cap:status>{status}</cap:status><cap:msgType>{tipo}</cap:msgType><cap:scope>Public</cap:scope><cap:references>{ref}</cap:references>
<cap:info><cap:language>pt-BR</cap:language><cap:event>GRANIZO</cap:event><cap:severity>{sev}</cap:severity><cap:onset>{iso(now + ini)}</cap:onset><cap:expires>{iso(now + fim)}</cap:expires>
<cap:senderName>Defesa Civil X</cap:senderName><cap:headline>Defesa Civil:Chuva  forte</cap:headline><cap:web>javascript:alert(1)</cap:web><cap:area><cap:areaDesc>A</cap:areaDesc><cap:polygon>{poly}</cap:polygon></cap:area></cap:info></cap:alert>""")


def test_le_o_aviso_e_o_poligono():
    item, gone = A.parse(cap(), "dc")
    assert item["sev"] == 3 and item["tit"] == "Chuva forte" and item["web"] == "" and not gone
    g = item["g"][0]
    assert g[:4] == [-50000, -25000, 1000, 0] and sum(g[0::2][1:]) == 0


def test_cancelamento_encerra_o_original_e_teste_nao_entra():
    a = A.Avisos(log=lambda *_: None)
    a._add(cap("1"), "uy")
    a._add(cap("2", tipo="Cancel", ref="x,1,2027"), "uy")
    a._add(cap("3", status="Test"), "uy")
    a.clean()
    assert list(a.items) == ["uy:1"] and a.items["uy:1"]["fim"] < time.time()


def test_vencido_sai_depois_da_guarda():
    a = A.Avisos(log=lambda *_: None)
    a._add(cap("1", fim=-60), "dc")
    a._add(cap("2", fim=-A.GUARDA - 60), "dc")
    a._add(cap("3", ini=A.ADIANTE + 999, fim=A.ADIANTE + 9999), "dc")
    a.clean()
    assert list(a.items) == ["dc:1"]


def test_fonte_fora_nao_apaga_e_publica(tmp_path, monkeypatch):
    a = A.Avisos(log=lambda *_: None)
    a._add(cap("1"), "dc")
    monkeypatch.setattr(a, "_get", lambda u: (_ for _ in ()).throw(RuntimeError("fora")))
    a.collect()
    store = LocalStore(tmp_path)
    store.open()
    assert a.publish(store) is True and a.publish(store) is False
    d = json.loads(gzip.decompress((tmp_path / A.NAME).read_bytes()))
    assert d["fontes"]["dc"] == {"ok": False, "em": 0, "n": 1} and len(d["avisos"]) == 1
    b = A.Avisos()
    b.load((tmp_path / A.NAME).read_bytes())
    assert list(b.items) == ["dc:1"]


def test_poligono_ruim_e_recusado():
    assert A.ring("1,2 3") is None and A.ring("1,2 3,4") is None and A.ring("-25,-250 1,2 3,4") is None
