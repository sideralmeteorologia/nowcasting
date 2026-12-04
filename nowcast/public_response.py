"""Sanitize public API payloads before they leave the server process."""
from __future__ import annotations

import re
from typing import Any

_PRIVATE_KEYS = {
    "repo", "repository", "repository_name", "repository_full_name",
    "workflow", "workflow_file", "workflow_name", "release_tag",
    "tag_name", "asset_url", "download_url", "raw_url", "source_url",
    "upstream_url", "origin_url", "repository_url", "git_url",
    "commit_url", "release_id", "workflow_run_id", "source_release_tag",
}
_PRIVATE_KEY_PARTS = (
    "repository", "workflow", "releasetag", "releaseid", "asseturl",
    "downloadurl", "rawurl", "sourceurl", "upstreamurl", "originurl",
    "repositoryurl", "giturl", "commiturl",
)

_EXTERNAL_URL = re.compile(
    r"https?://(?:api\.)?(?:github\.com|raw\.githubusercontent\.com|"
    r"release-assets\.githubusercontent\.com|objects\.githubusercontent\.com)[^\s\"'<>]*",
    re.IGNORECASE,
)
_PROVIDER_WORD = re.compile(r"\bgithub(?:\s+actions)?\b", re.IGNORECASE)
_HOST_WORD = re.compile(r"\brender\b", re.IGNORECASE)


def _clean_string(value: str) -> str:
    value = _EXTERNAL_URL.sub("fonte de publicação", value)
    value = _PROVIDER_WORD.sub("serviço de publicação", value)
    value = _HOST_WORD.sub("servidor", value)
    return value


def sanitize_public_payload(value: Any) -> Any:
    """Recursively remove private upstream metadata and sanitize public text."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            normalized = str(key).strip().lower()
            compact = normalized.replace("_", "").replace("-", "")
            if normalized in _PRIVATE_KEYS or compact in {item.replace("_", "") for item in _PRIVATE_KEYS}:
                continue
            if any(part in compact for part in _PRIVATE_KEY_PARTS):
                continue
            result[key] = sanitize_public_payload(item)
        return result
    if isinstance(value, list):
        return [sanitize_public_payload(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize_public_payload(item) for item in value]
    if isinstance(value, str):
        return _clean_string(value)
    return value
