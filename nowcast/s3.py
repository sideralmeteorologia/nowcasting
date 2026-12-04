"""Acesso anônimo ao bucket público noaa-goes19 (listagem e download)."""
from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from . import config

_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"
_session = requests.Session()
_session.headers["User-Agent"] = "sideral-nowcasting/1.0 (+https://github.com/sideralmeteorologia/nowcasting)"


def _get(url: str, *, params=None, stream=False, timeout=60) -> requests.Response:
    last = None
    for attempt in range(5):
        try:
            r = _session.get(url, params=params, stream=stream, timeout=timeout)
            if r.status_code == 200:
                return r
            if r.status_code in (403, 404):
                r.raise_for_status()
            last = RuntimeError(f"HTTP {r.status_code} em {url}")
        except requests.RequestException as exc:  # rede instável
            last = exc
            if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in (403, 404):
                raise
        time.sleep(min(20, 2 ** attempt))
    raise RuntimeError(f"falha ao acessar {url}: {last}")


def list_keys(prefix: str) -> list[tuple[str, int]]:
    """Lista (chave, tamanho) sob o prefixo."""
    out: list[tuple[str, int]] = []
    token = None
    while True:
        params = {"list-type": "2", "prefix": prefix, "max-keys": "1000"}
        if token:
            params["continuation-token"] = token
        r = _get(config.BUCKET_URL + "/", params=params, timeout=30)
        root = ET.fromstring(r.content)
        for c in root.iter(_NS + "Contents"):
            key = c.findtext(_NS + "Key") or ""
            size = int(c.findtext(_NS + "Size") or 0)
            out.append((key, size))
        if (root.findtext(_NS + "IsTruncated") or "false").lower() != "true":
            break
        token = root.findtext(_NS + "NextContinuationToken")
        if not token:
            break
    return out


def hour_prefix(product: str, when: datetime) -> str:
    when = when.astimezone(timezone.utc)
    return f"{product}/{when:%Y}/{when.timetuple().tm_yday:03d}/{when:%H}/"


def list_recent(product: str, hours: int, now: datetime | None = None) -> list[tuple[str, int]]:
    now = now or datetime.now(timezone.utc)
    keys: list[tuple[str, int]] = []
    for h in range(hours - 1, -1, -1):
        keys.extend(list_keys(hour_prefix(product, now - timedelta(hours=h))))
    return keys


def download(key: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    r = _get(f"{config.BUCKET_URL}/{key}", stream=True, timeout=120)
    with open(tmp, "wb") as fh:
        for chunk in r.iter_content(chunk_size=4 << 20):
            fh.write(chunk)
    tmp.replace(dest)
    return dest


def scan_start(key: str) -> datetime | None:
    """Extrai o início da varredura (campo _sYYYYDDDHHMMSSs) do nome do arquivo."""
    name = key.rsplit("/", 1)[-1]
    i = name.find("_s")
    if i < 0 or len(name) < i + 15:
        return None
    s = name[i + 2:i + 15]
    try:
        base = datetime.strptime(s[:7], "%Y%j").replace(tzinfo=timezone.utc)
        return base + timedelta(hours=int(s[7:9]), minutes=int(s[9:11]), seconds=int(s[11:13]))
    except ValueError:
        return None
