"""Minimal read-only, versioned research-evidence registry.

This is a deterministic retrieval boundary, not an LLM or a general web
client. Callers address server-owned source and passage IDs only. Retrieved
text is evidence data and is never executable instruction.
"""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from urllib.parse import urlparse


class RegistryError(ValueError):
    pass


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _date(value: str | None) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise RegistryError("INVALID_EFFECTIVE_DATE") from exc


@dataclass(frozen=True)
class Passage:
    passage_id: str
    source_id: str
    version: str
    text: str
    content_hash: str
    start_offset: int
    end_offset: int
    effective_from: str | None = None
    effective_to: str | None = None
    verification_status: str = "VERIFIED"
    semantic_status: str = "KNOWN"


@dataclass(frozen=True)
class Source:
    source_id: str
    title: str
    authority: str
    url: str
    version: str
    content_hash: str
    content: str
    published_at: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    jurisdiction: str | None = None
    passages: tuple[Passage, ...] = field(default_factory=tuple)


class VersionedEvidenceRegistry:
    """Server-owned, immutable-after-construction evidence registry."""

    def __init__(self, sources: list[dict[str, Any]]):
        self._sources: dict[str, Source] = {}
        for raw in sources:
            self._add(raw)

    def _add(self, raw: dict[str, Any]) -> None:
        required = ("source_id", "title", "authority", "url", "version", "content")
        if any(not raw.get(key) for key in required):
            raise RegistryError("SOURCE_METADATA_REQUIRED")
        source_id = raw["source_id"]
        parsed = urlparse(raw["url"])
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise RegistryError("SOURCE_URL_NOT_ALLOWED")
        if source_id in self._sources:
            raise RegistryError("DUPLICATE_SOURCE_ID")
        content = raw["content"]
        if not isinstance(content, str):
            raise RegistryError("SOURCE_CONTENT_INVALID")
        supplied_hash = raw.get("content_hash")
        content_hash = _hash(content)
        if supplied_hash is not None and supplied_hash != content_hash:
            raise RegistryError("SOURCE_CONTENT_HASH_MISMATCH")
        _date(raw.get("effective_from")); _date(raw.get("effective_to"))
        passages: list[Passage] = []
        for item in raw.get("passages", []):
            start, end = item.get("start_offset"), item.get("end_offset")
            if not isinstance(start, int) or not isinstance(end, int) or not (0 <= start <= end <= len(content)):
                raise RegistryError("PASSAGE_OFFSETS_INVALID")
            text = content[start:end]
            if item.get("text", text) != text:
                raise RegistryError("PASSAGE_CONTENT_MISMATCH")
            if item.get("content_hash", _hash(text)) != _hash(text):
                raise RegistryError("PASSAGE_HASH_MISMATCH")
            _date(item.get("effective_from")); _date(item.get("effective_to"))
            passages.append(Passage(
                passage_id=item.get("passage_id", ""), source_id=source_id,
                version=raw["version"], text=text, content_hash=_hash(text),
                start_offset=start, end_offset=end,
                effective_from=item.get("effective_from"), effective_to=item.get("effective_to"),
                verification_status=item.get("verification_status", "VERIFIED"),
                semantic_status=item.get("semantic_status", "KNOWN"),
            ))
        if any(not passage.passage_id for passage in passages):
            raise RegistryError("PASSAGE_ID_REQUIRED")
        self._sources[source_id] = Source(
            source_id=source_id, title=raw["title"], authority=raw["authority"],
            url=raw["url"], version=raw["version"], content_hash=content_hash,
            content=content, published_at=raw.get("published_at"),
            effective_from=raw.get("effective_from"), effective_to=raw.get("effective_to"),
            jurisdiction=raw.get("jurisdiction"), passages=tuple(passages),
        )

    def source_manifest(self, source_id: str) -> dict[str, Any]:
        source = self._sources.get(source_id)
        if source is None:
            raise RegistryError("UNKNOWN_SOURCE_ID")
        return {"source_id": source.source_id, "title": source.title, "authority": source.authority,
                "url": source.url, "version": source.version, "content_hash": source.content_hash,
                "published_at": source.published_at, "effective_from": source.effective_from,
                "effective_to": source.effective_to, "jurisdiction": source.jurisdiction}

    def retrieve(self, source_id: str, passage_id: str, *, as_of: str | None = None) -> dict[str, Any]:
        if not isinstance(source_id, str) or not isinstance(passage_id, str) or any(ch in source_id + passage_id for ch in "\n\r/\\"):
            raise RegistryError("IDENTIFIER_NOT_ALLOWED")
        source = self._sources.get(source_id)
        if source is None:
            raise RegistryError("UNKNOWN_SOURCE_ID")
        passage = next((item for item in source.passages if item.passage_id == passage_id), None)
        if passage is None:
            raise RegistryError("UNKNOWN_PASSAGE_ID")
        target = _date(as_of)
        effective_from = passage.effective_from or source.effective_from
        effective_to = passage.effective_to or source.effective_to
        if target and ((_date(effective_from) and target < _date(effective_from)) or (_date(effective_to) and target > _date(effective_to))):
            raise RegistryError("PASSAGE_NOT_APPLICABLE")
        return {"source_id": source.source_id, "source_version": source.version, "source_sha256": source.content_hash,
                "url": source.url, "passage_id": passage.passage_id, "passage_version": passage.version,
                "version": passage.version, "content": passage.text, "text": passage.text, "content_hash": passage.content_hash,
                "start_offset": passage.start_offset, "end_offset": passage.end_offset,
                "effective_from": effective_from, "effective_to": effective_to,
                "verification_status": passage.verification_status, "semantic_status": passage.semantic_status,
                "content_role": "EVIDENCE_ONLY", "instructions_executable": False}

