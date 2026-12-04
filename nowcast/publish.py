"""Publicação dos quadros como assets de uma release do GitHub (não incha o histórico git)."""
from __future__ import annotations

import os
import time
from pathlib import Path

import requests

from . import config

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"


class ReleaseStore:
    def __init__(self, repo: str | None = None, token: str | None = None, tag: str = config.RELEASE_TAG):
        self.repo = repo or os.environ["GITHUB_REPOSITORY"]
        token = token or os.environ["GITHUB_TOKEN"]
        self.tag = tag
        self.s = requests.Session()
        self.s.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "sideral-nowcasting",
        })
        self.release_id: int | None = None
        self.assets: dict[str, int] = {}
        self.calls = 0

    # --- HTTP com novas tentativas -------------------------------------------------
    def _req(self, method: str, url: str, ok=(200, 201, 204), timeout: float = 120, **kw) -> requests.Response:
        last = None
        for attempt in range(5):
            self.calls += 1
            try:
                r = self.s.request(method, url, timeout=timeout, **kw)
            except requests.RequestException as exc:
                last = exc
                time.sleep(min(30, 2 ** attempt))
                continue
            if r.status_code in ok:
                return r
            if r.status_code in (403, 429) and "rate limit" in r.text.lower():
                reset = int(r.headers.get("x-ratelimit-reset", time.time() + 60))
                wait = max(5, min(900, reset - time.time() + 2))
                print(f"[publish] limite da API; aguardando {wait:.0f}s", flush=True)
                time.sleep(wait)
                continue
            if r.status_code >= 500:
                last = RuntimeError(f"{r.status_code} {r.text[:200]}")
                time.sleep(min(30, 2 ** attempt))
                continue
            return r
        raise RuntimeError(f"{method} {url} falhou: {last}")

    # --- release -----------------------------------------------------------------
    def open(self) -> None:
        r = self._req("GET", f"{API}/repos/{self.repo}/releases/tags/{self.tag}", ok=(200,))
        if r.status_code == 404:
            r = self._req("POST", f"{API}/repos/{self.repo}/releases", json={
                "tag_name": self.tag,
                "name": "Dados de nowcasting (" + self.tag + ")",
                "body": "Quadros recentes gerados automaticamente. Janela móvel: arquivos antigos são apagados.",
                "prerelease": True,
                "make_latest": "false",
            })
            if r.status_code not in (200, 201):
                raise RuntimeError(f"não foi possível criar a release: {r.status_code} {r.text[:300]}")
        elif r.status_code != 200:
            raise RuntimeError(f"release: {r.status_code} {r.text[:300]}")
        self.release_id = r.json()["id"]
        self.refresh()

    def refresh(self) -> None:
        self.assets = {}
        page = 1
        while True:
            r = self._req("GET", f"{API}/repos/{self.repo}/releases/{self.release_id}/assets",
                          params={"per_page": 100, "page": page})
            items = r.json() if r.status_code == 200 else []
            for a in items:
                self.assets[a["name"]] = a["id"]
            if len(items) < 100:
                break
            page += 1

    def delete(self, name: str) -> None:
        aid = self.assets.pop(name, None)
        if aid is None:
            return
        self._req("DELETE", f"{API}/repos/{self.repo}/releases/assets/{aid}", ok=(204, 404))

    def put(self, name: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        if name in self.assets:
            self.delete(name)
        url = f"{UPLOADS}/repos/{self.repo}/releases/{self.release_id}/assets"
        timeout = max(120, len(data) / (5 * 1024 * 1024))  # arquivos grandes: ~5 MB/s no pior caso
        r = self._req("POST", url, ok=(201,), timeout=timeout, params={"name": name}, data=data,
                      headers={"Content-Type": content_type})
        if r.status_code == 422:  # já existe (lista desatualizada): atualiza e tenta de novo
            self.refresh()
            if name in self.assets:
                self.delete(name)
            r = self._req("POST", url, ok=(201,), timeout=timeout, params={"name": name}, data=data,
                          headers={"Content-Type": content_type})
        if r.status_code != 201:
            raise RuntimeError(f"upload de {name} falhou: {r.status_code} {r.text[:300]}")
        self.assets[name] = r.json()["id"]

    def get(self, name: str) -> bytes | None:
        aid = self.assets.get(name)
        if aid is None:
            return None
        r = self._req("GET", f"{API}/repos/{self.repo}/releases/assets/{aid}", ok=(200,),
                      headers={"Accept": "application/octet-stream"})
        return r.content if r.status_code == 200 else None


class LocalStore:
    """Mesmo contrato, gravando numa pasta (testes e execução local)."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.assets: dict[str, int] = {}
        self.calls = 0

    def open(self) -> None:
        self.refresh()

    def refresh(self) -> None:
        self.assets = {p.name: 0 for p in self.root.iterdir() if p.is_file()}

    def put(self, name: str, data: bytes, content_type: str = "") -> None:
        (self.root / name).write_bytes(data)
        self.assets[name] = 0

    def delete(self, name: str) -> None:
        p = self.root / name
        if p.exists():
            p.unlink()
        self.assets.pop(name, None)

    def get(self, name: str) -> bytes | None:
        p = self.root / name
        return p.read_bytes() if p.exists() else None
