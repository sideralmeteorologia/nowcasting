"""Volumes 3D das tempestades do WRF para o visualizador do site (/celula-3d.html).

O runner do WRF grava um arquivo "C3D1" por horário (cells3d.py, no repositório do
site) e a lista fica em metadata.json -> cells3d.frames. Aqui os horários da rodada
são juntados num arquivo só (c3_<produto>_<versão>.bin); no ponteiro, em
"c3:<produto>", ficam a posição de cada horário e a célula mais forte dele, que é o
que o navegador precisa para pedir só os trechos que vai desenhar.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
from pathlib import Path

from . import wrf_adapter as A

PREFIX = "c3:"
KEEP_AFTER_END = 86400           # rodada encerrada há mais de um dia sai do ar


def header(data: bytes) -> tuple[dict, int]:
    """JSON do volume e o tamanho do cabeçalho (com a tabela de blocos)."""
    if data[:4] != b"C3D1":
        raise ValueError("volume 3D fora do formato C3D1")
    n = int.from_bytes(data[4:8], "little")
    head = json.loads(data[8:8 + n])
    size = 8 + n + 4 * (head["tnx"] * head["tny"] + 1)
    end = int.from_bytes(data[size - 4:size], "little")
    if len(data) != size + end:
        raise ValueError("volume 3D cortado")
    return head, size


def pack(hours: list[tuple[int, bytes]]) -> tuple[bytes, dict]:
    """(hora, volume) em ordem -> arquivo único e o índice para o ponteiro."""
    blob, info = bytearray(), {"dx": None, "h": [], "o": [], "k": [], "r": []}
    for hour, data in sorted(hours):
        head, size = header(data)
        info["dx"] = round(head["dx"] / 1000, 3)
        info["h"].append(hour)
        info["o"].append(len(blob))
        info["k"].append(size)
        top = max(head["cells"], key=lambda c: c["dbz"] + c["w"], default=None)
        info["r"].append([top["lat"], top["lon"], top["dbz"], top["w"]] if top else None)
        blob += data
    return bytes(blob), info


def _over(init: str, last: int) -> bool:
    t = dt.datetime.fromisoformat(init.replace("Z", "+00:00")).timestamp()
    return t + last * 3600 < time.time() - KEEP_AFTER_END


def product(pub, name: str) -> bool:
    """Atualiza o pacote 3D do produto. True se publicou ou tirou do ar."""
    key = PREFIX + name
    old = pub.pointer["products"].get(key)
    raw, frames = A._wrf_meta(name)
    files = {str(f.get("time")): f.get("file") for f in (raw.get("cells3d") or {}).get("frames") or [] if (raw.get("cells3d") or {}).get("format") == "C3D1"}
    wanted = [(f["_hour"], files[str(f.get("time"))]) for f in frames if files.get(str(f.get("time")))]
    if not wanted or _over(raw["_init"], frames[-1]["_hour"]):
        if old and _over(old["init"], old["h"][-1]):
            pub.pointer["products"].pop(key)
            pub.retire(old.get("files", []))
            pub.commit()
            return True
        return False
    man = A.manifest(name)
    source = f"{man.get('publishedAt')}|{man['_index']['metadata.json'].get('sha256')}"
    if old and old.get("source") == source:
        return False
    hours = []
    for hour, path in wanted:
        data = A.logical_file(name, path)
        try:
            header(data)
        except (ValueError, KeyError) as exc:          # um horário ruim não tira os outros do ar
            print(f"[celulas3d] {name} f{hour:03d}: {exc}")
            continue
        hours.append((hour, data))
    if not hours:
        return False
    blob, info = pack(hours)
    file = f"c3_{re.sub(r'[^a-z0-9]+', '-', name.lower())}_{int(time.time())}.bin"
    path = Path(pub.work) / file
    path.write_bytes(blob)
    pub.upload([path])
    if old:
        pub.retire(old.get("files", []))
    pub.pointer["products"][key] = {"kind": "c3", "file": file, "files": [file], "source": source, "init": raw["_init"], **info}
    pub.commit()
    return True
