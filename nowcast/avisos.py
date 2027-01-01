"""Avisos e alertas oficiais em polígono (formato CAP 1.2) para o mapa do Nowcasting.

Só republica o que os órgãos emitem, com autor, validade e texto originais; nada é criado aqui.
  dc     Defesa Civil (estados e municípios), pela Interface de Divulgação de Alertas Públicos
  inmet  INMET
  ar     Servicio Meteorológico Nacional (Argentina, CC BY 4.0)
  py     Dirección de Meteorología e Hidrología (Paraguai)
  uy     Instituto Uruguayo de Meteorología

Arquivo ``alertas.json.gz``: {"updated", "fontes": {org: {ok, em, n}}, "avisos": [...]}; cada aviso:
  id, org, ev (evento), sev 1 a 4, em (emissão), ini, fim (segundos UTC), por, tit, txt, agir, area, web,
  g: anéis [[lon, lat, dlon, dlat, ...]] em milésimos de grau (o primeiro ponto é absoluto).
Os encerrados ficam ``GUARDA`` segundos para a linha do tempo mostrar o que valia em cada horário.
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import re
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import requests

NAME = "alertas.json.gz"
GUARDA = 6 * 3600
ADIANTE = 72 * 3600              # aviso que só começa depois disso fica de fora
CADA = 90                        # segundos entre consultas
REFAZ = 300                      # publica ao menos a cada 5 min, para o site saber que está em dia
UA = {"User-Agent": "SideralMeteorologia/1.0 (+https://sideralmeteorologia.com.br)"}
CAP = "{urn:oasis:names:tc:emergency:cap:1.2}"
IDAP = "https://idapfile.mdr.gov.br/idap/api/rss/cap"
FEEDS = {
    "inmet": ("https://apiprevmet3.inmet.gov.br/avisos/rss", re.compile(r"^https://apiprevmet3\.inmet\.gov\.br/avisos/rss/\d+$")),
    "ar": ("https://ssl.smn.gob.ar/CAP/AR.php", re.compile(r"^https://ssl\.smn\.gob\.ar/feeds/CAP/.+\.xml$")),
    "py": ("https://cap-sources.s3.amazonaws.com/py-dmh-es/rss.xml", re.compile(r"^https://cap-sources\.s3\.amazonaws\.com/py-dmh-es/\d.+\.xml$")),
    "uy": ("https://www.inumet.gub.uy/reportes/riesgo/rss.xml", re.compile(r"^https://www\.inumet\.gub\.uy/reportes/riesgo/cap_.+\.xml$")),
}
SEV = {"Minor": 1, "Moderate": 2, "Severe": 3, "Extreme": 4}


def _ts(text: str | None) -> int | None:
    try:
        t = dt.datetime.fromisoformat((text or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).timestamp())


def _clean(text: str | None, limit: int) -> str:
    t = re.sub(r"[ \t\r\f\v]+", " ", text or "")
    t = re.sub(r" ?\n ?", "\n", t)
    t = re.sub(r"\n{2,}", "\n", t).strip()
    return t if len(t) <= limit else t[:limit].rsplit(" ", 1)[0] + "…"


def simplify(p: np.ndarray, tol: float) -> np.ndarray:
    """Douglas-Peucker sem recursão."""
    keep = np.zeros(len(p), bool)
    keep[[0, -1]] = True
    stack = [(0, len(p) - 1)]
    while stack:
        a, b = stack.pop()
        if b <= a + 1:
            continue
        d, q = p[b] - p[a], p[a + 1:b] - p[a]
        size = float(np.hypot(*d))
        e = np.hypot(q[:, 0], q[:, 1]) if size < 1e-9 else np.abs(d[0] * q[:, 1] - d[1] * q[:, 0]) / size
        k = int(e.argmax())
        if e[k] > tol:
            keep[a + 1 + k] = True
            stack += [(a, a + 1 + k), (a + 1 + k, b)]
    return p[keep]


def ring(text: str) -> np.ndarray | None:
    """"lat,lon lat,lon ..." -> [[lon, lat], ...] fechado, ou None se não servir."""
    try:
        p = np.array([[float(x) for x in pair.split(",")[:2]] for pair in text.split()])
    except ValueError:
        return None
    if p.ndim != 2 or p.shape[1] != 2 or len(p) < 3 or not np.isfinite(p).all():
        return None
    p = p[:, ::-1]
    if (np.abs(p[:, 0]) > 180).any() or (np.abs(p[:, 1]) > 90).any():
        return None
    return p if (p[0] == p[-1]).all() else np.vstack([p, p[:1]])


def _area(p: np.ndarray) -> float:
    return abs(float(np.sum(p[:-1, 0] * p[1:, 1] - p[1:, 0] * p[:-1, 1]))) / 2


def rings(alert_info) -> list[list[int]]:
    got = [r for poly in alert_info.iter(CAP + "polygon") if (r := ring(poly.text or "")) is not None]
    for c in alert_info.iter(CAP + "circle"):
        try:
            center, radius = (c.text or "").split()
            la, lo = (float(x) for x in center.split(","))
            a = np.linspace(0, 2 * np.pi, 33)
            r = max(float(radius), 1) / 111.2
            got.append(np.column_stack([lo + r * np.cos(a) / max(.2, np.cos(np.radians(la))), la + r * np.sin(a)]))
        except ValueError:
            continue
    if not got:
        return []
    big = max(_area(r) for r in got)
    out = []
    for r in got:
        if _area(r) < big * 2e-4:                 # ilhotas que não aparecem no mapa
            continue
        span = float(np.ptp(r, axis=0).max())
        q = np.rint(simplify(r, min(.02, max(.0015, span * .0015))) * 1000).astype(int)
        q = q[np.r_[True, (np.diff(q, axis=0) != 0).any(axis=1)]]
        if len(q) < 4:
            continue
        out.append(np.diff(q, axis=0, prepend=[[0, 0]]).ravel().tolist())
    return out


def parse(alert, org: str) -> tuple[dict | None, list[tuple[str, int]]]:
    """<alert> -> (aviso ou None, [(id substituído, quando)])."""
    g = lambda tag: (alert.findtext(CAP + tag) or "").strip()  # noqa: E731
    sent = _ts(g("sent"))
    if g("status") != "Actual" or g("scope") not in ("", "Public") or sent is None:
        return None, []
    gone = []
    if g("msgType") in ("Update", "Cancel"):
        for ref in g("references").split():
            parts = ref.split(",")
            if len(parts) >= 2:
                gone.append((f"{org}:{parts[1]}", sent))
    if g("msgType") not in ("Alert", "Update"):
        return None, gone
    infos = alert.findall(CAP + "info")
    info = next((i for i in infos if (i.findtext(CAP + "language") or "").lower().startswith(("pt", "es"))), infos[0] if infos else None)
    if info is None:
        return None, gone
    f = lambda tag: info.findtext(CAP + tag)  # noqa: E731
    end, sev = _ts(f("expires")), SEV.get((f("severity") or "").strip())
    if end is None or sev is None:
        return None, gone
    geo = rings(info)
    if not geo:
        return None, gone
    head = re.sub(r"^Defesa Civil:\s*", "", _clean(f("headline"), 400))
    areas = [_clean(a.findtext(CAP + "areaDesc"), 300) for a in info.findall(CAP + "area")]
    web = (f("web") or "").strip()
    return {
        "id": f"{org}:{g('identifier')}", "org": org, "ev": _clean(f("event"), 140), "sev": sev, "em": sent,
        "ini": _ts(f("onset")) or _ts(f("effective")) or sent, "fim": end, "por": _clean(f("senderName"), 120),
        "tit": head, "txt": _clean(f("description"), 1600), "agir": _clean(f("instruction"), 1400),
        "area": _clean("; ".join(dict.fromkeys(a for a in areas if a)), 600), "web": web if web.startswith(("http://", "https://")) else "", "g": geo,
    }, gone


class Avisos:
    def __init__(self, log=print):
        self.log = log
        self.http = requests.Session()
        self.http.headers.update(UA)
        self.items: dict[str, dict] = {}
        self.gone: dict[str, int] = {}
        self.read: dict[str, float] = {}           # CAP avulso já lido -> quando
        self.falhas: dict[str, int] = {}
        self.fontes: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.last, self.published, self.sig = 0.0, 0.0, None
        self.busy = False

    def load(self, raw: bytes | None) -> None:
        try:
            old = json.loads(gzip.decompress(raw)) if raw else {}
            self.items = {a["id"]: a for a in old.get("avisos", [])}
            self.fontes = old.get("fontes", {})
        except (ValueError, OSError, KeyError, TypeError):
            self.items = {}

    def _add(self, alert, org: str) -> None:
        item, gone = parse(alert, org)
        for key, when in gone:
            self.gone[key] = min(when, self.gone.get(key, when))
        if item:
            with self.lock:
                self.items[item["id"]] = item

    def _get(self, url: str) -> bytes:
        r = self.http.get(url, timeout=(10, 45))
        r.raise_for_status()
        return r.content

    def idap(self) -> None:
        for alert in ET.fromstring(self._get(IDAP)).iter(CAP + "alert"):
            self._add(alert, "dc")

    def feed(self, org: str) -> None:
        url, ok = FEEDS[org]
        root = ET.fromstring(self._get(url))
        links = list(dict.fromkeys(t for e in root.iter("link") if ok.match(t := (e.text or "").strip())))[:150]
        new = [u for u in links if u not in self.read]
        fails = 0

        def one(u):
            return u, ET.fromstring(self._get(u))

        with ThreadPoolExecutor(6) as pool:
            for u, job in [(u, pool.submit(one, u)) for u in new]:
                try:
                    self._add(job.result()[1], org)
                    self.read[u] = time.time()
                except (requests.RequestException, ET.ParseError):
                    fails += 1
                    self.falhas[u] = self.falhas.get(u, 0) + 1
                    if self.falhas[u] >= 5:        # avisos antigos somem do servidor, mas ficam na lista
                        self.read[u] = time.time()
        if new and fails == len(links):
            raise RuntimeError("nenhum aviso pôde ser lido")

    def collect(self) -> None:
        for org in ("dc", *FEEDS):
            try:
                self.idap() if org == "dc" else self.feed(org)
                self.fontes[org] = {"ok": True, "em": int(time.time())}
            except Exception as exc:  # noqa: BLE001 - uma fonte fora não derruba as outras
                self.fontes[org] = {"ok": False, "em": self.fontes.get(org, {}).get("em", 0)}
                self.log(f"[avisos] {org}: {type(exc).__name__}: {str(exc)[:160]}")
        self.clean()

    def clean(self, now: float | None = None) -> None:
        now = now or time.time()
        with self.lock:
            for key, when in self.gone.items():
                if key in self.items:
                    self.items[key]["fim"] = min(self.items[key]["fim"], when)
            self.items = {k: a for k, a in self.items.items() if a["fim"] > now - GUARDA and a["ini"] < now + ADIANTE}
        self.read = {u: t for u, t in self.read.items() if t > now - 7 * 86400}

    def pack(self, now: float | None = None) -> bytes:
        now = now or time.time()
        with self.lock:
            rows = sorted(self.items.values(), key=lambda a: (-a["sev"], -a["em"], a["id"]))
        fontes = {k: {**v, "n": sum(a["org"] == k and a["ini"] <= now < a["fim"] for a in rows)} for k, v in self.fontes.items()}
        seen = max((v["em"] for v in fontes.values()), default=0) or now      # hora da consulta, não da publicação
        out = {"updated": dt.datetime.fromtimestamp(seen, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "fontes": fontes, "avisos": rows}
        return gzip.compress(json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode(), 6)

    # a consulta roda à parte para não atrasar raios, radar e satélite; quem publica é o laço principal
    def start(self) -> None:
        if self.busy or time.time() - self.last < CADA:
            return
        self.busy, self.last = True, time.time()

        def job():
            try:
                self.collect()
            finally:
                self.busy = False

        threading.Thread(target=job, daemon=True).start()

    def publish(self, store, force: bool = False) -> bool:
        if self.busy and not force:
            return False
        if not self.fontes:
            return False
        with self.lock:
            sig = (tuple(sorted((k, a["fim"]) for k, a in self.items.items())), tuple(sorted((k, v["ok"]) for k, v in self.fontes.items())))
        if sig == self.sig and time.time() - self.published < REFAZ and not force:
            return False
        store.put(NAME, self.pack(), "application/gzip")
        self.sig, self.published = sig, time.time()
        return True
