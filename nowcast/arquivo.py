"""Arquivo do radar: cada hora fechada vira um arquivo só, guardado por DIAS dias (datas de Brasília).

Release ``radar-arquivo``:
  arq_<AAAAMMDDHH>_<versão>.bin   planos dos volumes e imagens de refletividade da hora, um atrás do outro
  arq_<AAAAMMDD>.json.gz          índice do dia: {"dia", "horas", "niveis", "planos", "radares", "scans", "imgs"}
``scans`` é igual ao índice dos volumes; em ``imgs`` cada item traz f (arquivo), o (início), n (tamanho) e a ficha da imagem.
"""
from __future__ import annotations

import gzip
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from .radar import unpack
from .volumes import INDEX, PLANES

DIAS = 7
BR = timezone(timedelta(hours=-3))
ESPERA = 75 * 60                # o INPE atrasa até cerca de uma hora
ATRAS = 2                       # quantas horas fechadas ainda cabem na janela ao vivo
NOME = re.compile(r"^arq_(\d{8})(?:\d{2}_\d{9,11}\.bin|\.json\.gz)$")


def horas(agora: float) -> list[int]:
    fim = int((agora - ESPERA) // 3600) * 3600
    return [fim - 3600 * k for k in range(ATRAS, 0, -1)]


def monta(hora: int, volumes: dict, radar: dict, ler) -> tuple[bytes, list[dict], list[dict]]:
    """Junta tudo que começou nesta hora. ``ler(nome)`` devolve os bytes de um arquivo da janela ao vivo."""
    cache: dict[str, bytes] = {}

    def arquivo(nome: str) -> bytes:
        if nome not in cache:
            raw = ler(nome)
            if raw is None:
                raise KeyError(nome)
            cache[nome] = raw
        return cache[nome]

    corpo, at, scans, imgs = [], 0, [], []
    for s in volumes.get("scans", []):
        if hora <= s["t"] < hora + 3600:
            try:
                raw = arquivo(s["f"])[s["o"]: s["o"] + sum(s["n"])]
            except KeyError:
                continue
            scans.append({**s, "o": at})
            corpo.append(raw)
            at += len(raw)
    for nome, p in radar.get("packs", {}).items():
        if p.get("product") != "cappi3km" or not any(hora <= t < hora + 3600 for _i, t in p["items"]):
            continue
        try:
            itens = unpack(arquivo(p.get("file") or nome))
        except (KeyError, AssertionError, ValueError):
            continue
        for it in itens:
            if not hora <= it["t"] < hora + 3600:
                continue
            imgs.append({**{k: v for k, v in it.items() if k not in ("png", "offset", "length")}, "o": at, "n": len(it["png"])})
            corpo.append(it["png"])
            at += len(it["png"])
    return b"".join(corpo), scans, imgs


class Arquivo:
    def __init__(self, abrir, log=print):
        self.abrir, self.log = abrir, log      # abrir(tag) -> depósito novo: a sessão HTTP não é dividida entre linhas
        self.busy, self.last = False, 0.0

    def rodar(self, agora: float | None = None) -> int:
        agora = agora or time.time()
        dest = self.abrir("radar-arquivo")
        dest.open()
        feitas, n = {}, 0

        def indice(dia: str) -> dict:
            if dia not in feitas:
                raw = dest.get(f"arq_{dia}.json.gz")
                feitas[dia] = json.loads(gzip.decompress(raw)) if raw else {"dia": dia, "horas": [], "radares": {}, "scans": [], "imgs": []}
            return feitas[dia]

        fila = [h for h in horas(agora) if h not in indice(datetime.fromtimestamp(h, BR).strftime("%Y%m%d"))["horas"]]
        if fila:
            vivo = self.abrir("nowcast-radar")
            vivo.open()
            raw = vivo.get(INDEX)
            volumes = json.loads(gzip.decompress(raw)) if raw else {}
            radar = json.loads(vivo.get("radar.json") or b"{}")
            if volumes.get("planos") != PLANES:
                volumes = {}
            for h in fila:
                corpo, scans, imgs = monta(h, volumes, radar, vivo.get)
                if not corpo:
                    continue
                quando = datetime.fromtimestamp(h, BR)
                nome, ix = f"arq_{quando:%Y%m%d%H}_{int(agora)}.bin", indice(f"{quando:%Y%m%d}")
                dest.put(nome, corpo)
                ix["scans"] += [{**s, "f": nome} for s in scans]
                ix["imgs"] += [{**i, "f": nome} for i in imgs]
                ix["radares"].update(volumes.get("radares", {}))
                ix.update(horas=sorted({*ix["horas"], h}), niveis=volumes.get("niveis", ix.get("niveis")), planos=PLANES)
                dest.put(f"arq_{ix['dia']}.json.gz", gzip.compress(json.dumps(ix, ensure_ascii=False, separators=(",", ":")).encode(), 6), "application/gzip")
                n += 1
                self.log(f"[arquivo] {quando:%d/%m %Hh}: {len(scans)} volumes, {len(imgs)} imagens, {len(corpo) / 1e6:.1f} MB")
        corte = (datetime.fromtimestamp(agora, BR) - timedelta(days=DIAS - 1)).strftime("%Y%m%d")
        for nome in [x for x in list(dest.assets) if (m := NOME.match(x)) and m[1] < corte]:
            dest.delete(nome)
        dias = sorted({m[1] for x in dest.assets if (m := NOME.match(x)) and x.endswith(".json.gz")})
        if n or "arq_dias.json" not in dest.assets:
            dest.put("arq_dias.json", json.dumps({"dias": dias}).encode(), "application/json")
        return n

    def start(self) -> None:
        if self.busy or time.time() - self.last < 600:
            return
        self.busy, self.last = True, time.time()

        def job():
            try:
                self.rodar()
            except Exception as exc:  # noqa: BLE001
                self.log(f"[arquivo] falhou: {type(exc).__name__}: {str(exc)[:160]}")
            finally:
                self.busy = False

        threading.Thread(target=job, daemon=True).start()
