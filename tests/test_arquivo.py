import gzip
import json

from nowcast import arquivo as A
from nowcast.publish import LocalStore
from nowcast.radar import pack
from nowcast.volumes import INDEX, PLANES


def test_guarda_a_hora_fechada_uma_vez_e_apaga_o_antigo(tmp_path):
    h = 1798840800                                   # 19:00 de 01/01/2027 em Brasília
    agora = h + 3600 + A.ESPERA + 60
    assert A.horas(agora)[-1] == h
    vivo, dest = LocalStore(tmp_path / "v"), LocalStore(tmp_path / "a")
    vivo.put("vol_1.bin", b"xxAAABBzz")
    sc = [{"r": "chapeco", "t": h + 720, "f": "vol_1.bin", "o": 2, "n": [3, 2], "max": 60, "cel": []}, {"r": "chapeco", "t": h + 4000, "f": "vol_1.bin", "o": 7, "n": [2], "max": 1, "cel": []}]
    vivo.put(INDEX, gzip.compress(json.dumps({"niveis": [2], "planos": PLANES, "radares": {"chapeco": {"nome": "Chapecó"}}, "scans": sc}).encode()))
    vivo.put("p1.bin", pack([{"id": "a", "t": h + 60, "product": "cappi3km", "src": "cptec", "png": b"PNG1"}, {"id": "b", "t": h - 60, "product": "cappi3km", "src": "cptec", "png": b"PNG2"}]))
    vivo.put("radar.json", json.dumps({"packs": {"k": {"product": "cappi3km", "file": "p1.bin", "items": [["a", h + 60], ["b", h - 60]]}, "v": {"product": "vil", "file": "nao_existe", "items": [["a", h + 60]]}}}).encode())
    dest.put("arq_2026122518_1766600000.bin", b"velho")
    dest.put("arq_20261225.json.gz", b"velho")
    dest.put("arq_2026122718_1766800000.bin", b"fica")
    arq = A.Arquivo(lambda tag: vivo if tag == "nowcast-radar" else dest, lambda *_: None)
    assert arq.rodar(agora) == 2                      # 18h (só a imagem b) e 19h
    ix = json.loads(gzip.decompress(dest.get("arq_20270101.json.gz")))
    s, i = ix["scans"][0], [x for x in ix["imgs"] if x["id"] == "a"][0]
    assert len(ix["scans"]) == 1 and dest.get(s["f"])[s["o"]: s["o"] + sum(s["n"])] == b"AAABB"
    assert dest.get(i["f"])[i["o"]: i["o"] + i["n"]] == b"PNG1" and "png" not in i
    assert "arq_2026122518_1766600000.bin" not in dest.assets and "arq_20261225.json.gz" not in dest.assets and "arq_2026122718_1766800000.bin" in dest.assets
    assert json.loads(dest.get("arq_dias.json")) == {"dias": ["20270101"]}
    assert arq.rodar(agora) == 0
