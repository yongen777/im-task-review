"""SAG JWT 登录、限定信源的问答 Agent 和引用解析。"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Iterator
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)
_MAX_ASK_SOURCES = 8
_ASK_SECONDS = 120
_KNOWLEDGE_TOOLS = {"get_time", "search_context", "get_entity"}


class SagClient:
    def __init__(self, api_url: str, user: str, *, http: httpx.Client | None = None) -> None:
        base = api_url.rstrip("/")
        self._base = base if base.endswith("/api/v1") else f"{base}/api/v1"
        self._user = user
        self._http = http if http is not None else httpx.Client(
            timeout=httpx.Timeout(30.0, connect=3.0), trust_env=False,
        )
        self._owns_http = http is None
        self._token: str | None = None
        self._token_lock = threading.Lock()

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def _access_token(self, rejected: str | None = None) -> str:
        with self._token_lock:
            if self._token and self._token != rejected:
                return self._token
            response = self._http.post(f"{self._base}/auth/login", json={"name": self._user}, timeout=5)
            response.raise_for_status()
            token = response.json()["access_token"]
            if not isinstance(token, str) or not token:
                raise ValueError("SAG access token missing")
            self._token = token
            return token

    def _request(self, method: str, path: str, **kwargs):
        token = self._access_token()

        def request(bearer: str) -> httpx.Response:
            return self._http.request(
                method, f"{self._base}{path}", headers={"Authorization": f"Bearer {bearer}"}, **kwargs,
            )

        response = request(token)
        if response.status_code == 401:
            response = request(self._access_token(rejected=token))
        response.raise_for_status()
        return response.json()

    def sources(self) -> list[dict]:
        return [
            {"id": item["id"], "name": item["name"], "document_count": item["document_count"],
             "status": item["status"]}
            for item in self._request("GET", "/sources", timeout=5)
        ]

    def documents(self, source_id: str) -> dict[str, str]:
        rows = self._request("GET", f"/sources/{quote(source_id, safe='')}/documents", timeout=5)
        return {row["id"]: row["filename"] for row in rows if row["source_id"] == source_id}

    def citation_filenames(self, source_id: str, citations: list[dict]) -> dict[int, str]:
        documents = self.documents(source_id)
        if not documents:
            return {}
        source_path = f"/sources/{quote(source_id, safe='')}"
        try:
            events = self._request("GET", f"{source_path}/graph", timeout=5,
                                   params={"entity_limit": 1})["events"]
        except httpx.HTTPError:
            events = []
        by_citation = {}
        for citation in citations:
            event_ids = {event["id"] for event in citation.get("event_refs", [])}
            chunk_id = citation.get("chunk_id")
            by_citation[citation["n"]] = {
                event["document_id"] for event in events
                if event.get("document_id") in documents and (
                    event.get("id") in event_ids or (chunk_id and event.get("chunk_id") == chunk_id)
                )
            }
        unresolved = [citation for citation in citations if citation.get("chunk_id")
                      and not by_citation[citation["n"]]]
        if unresolved and len(documents) <= 5:
            for document_id in documents:
                try:
                    result = self._request("GET", f"{source_path}/outline", timeout=5,
                                           params={"document_id": document_id})
                except httpx.HTTPError:
                    continue
                if result["document_id"] == document_id:
                    chunks = {item["chunk_id"] for item in result["outline"]}
                    for citation in unresolved:
                        if citation["chunk_id"] in chunks:
                            by_citation[citation["n"]].add(document_id)
        return {n: documents[next(iter(ids))] for n, ids in by_citation.items() if len(ids) == 1}

    def iter_ask(self, query: str, source_ids: list[str]) -> Iterator[tuple[list[str], dict]]:
        scope = list(dict.fromkeys(source_ids))
        if not scope or not all(scope):
            raise ValueError("SAG Agent requires an explicit source scope")
        for offset in range(0, len(scope), _MAX_ASK_SOURCES):
            batch = scope[offset:offset + _MAX_ASK_SOURCES]
            yield batch, self.ask(query, batch)

    def ask(self, query: str, source_ids: list[str]) -> dict:
        if not 1 <= len(source_ids) <= _MAX_ASK_SOURCES or not all(source_ids):
            raise ValueError("SAG Agent requires an explicit source scope")
        agent = self._request("GET", "/agents/default", timeout=5)
        threads_path = f"/agents/{quote(agent['id'], safe='')}/threads"
        thread = self._request("POST", threads_path, json={"title": "IMTask 知识库机器人（临时）"}, timeout=5)
        thread_path = f"{threads_path}/{quote(thread['id'], safe='')}"
        try:
            return self._ask_stream(thread_path, query, source_ids)
        finally:
            try:
                self._request("DELETE", thread_path, timeout=5)
            except Exception:
                logger.warning("SAG Agent 临时会话清理失败")

    def _ask_stream(self, thread_path: str, query: str, source_ids: list[str]) -> dict:
        token = self._access_token()
        for attempt in range(2):
            with self._http.stream(
                "POST", f"{self._base}{thread_path}/ask",
                headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"},
                json={"query": query, "source_ids": source_ids, "web_enabled": False},
                timeout=httpx.Timeout(40.0, connect=3.0),
            ) as response:
                if attempt or response.status_code != 401:
                    response.raise_for_status()
                    return self._read_ask_events(response, set(source_ids))
            token = self._access_token(rejected=token)
        raise RuntimeError("SAG Agent authentication failed")

    @staticmethod
    def _read_ask_events(response: httpx.Response, scope: set[str]) -> dict:
        if response.headers.get("content-type", "").split(";", 1)[0] != "text/event-stream":
            raise ValueError("SAG Agent did not return an event stream")
        deadline = time.monotonic() + _ASK_SECONDS
        data: list[str] = []
        resolved_scope = None
        for line in response.iter_lines():
            if time.monotonic() >= deadline:
                raise TimeoutError("SAG Agent timed out")
            if line.startswith("data:"):
                data.append(line[5:].lstrip(" "))
            if line or not data:
                continue
            event = json.loads("\n".join(data))
            data.clear()
            kind = event["type"]
            payload = event["payload"]
            if kind == "run.started":
                resolved_scope = {item["id"] for item in payload["sources"]}
                if ({item["id"] for item in payload["source_scope"]} != scope
                        or not resolved_scope.issubset(scope)
                        or payload["web_enabled"] is not False
                        or payload["knowledge_only"] is not True
                        or not _KNOWLEDGE_TOOLS.issuperset(payload["tools"])):
                    raise ValueError("SAG Agent started with an unexpected scope")
            elif kind in ("tool.started", "tool.completed", "tool.failed"):
                details = payload.get("details") or {}
                artifacts = payload.get("artifacts") or {}
                if (resolved_scope is None or payload["name"] not in _KNOWLEDGE_TOOLS
                        or details.get("scope") == "internet" or artifacts.get("external_references")
                        or not resolved_scope.issuperset(item["id"] for item in details.get("sources", []))):
                    raise ValueError("SAG Agent used a tool outside the authorized scope")
                validate_citations(artifacts.get("citations", []), resolved_scope)
            elif kind == "run.completed":
                if resolved_scope is None or not isinstance(payload["output"], str):
                    raise ValueError("SAG Agent completed without a valid scoped response")
                validate_citations(payload["citations"], resolved_scope)
                return payload
            elif kind in ("run.failed", "run.cancelled"):
                raise RuntimeError("SAG Agent did not complete")
        raise ValueError("SAG Agent stream ended without a completed run")


def validate_citations(citations: list[dict], scope: set[str]) -> None:
    if not isinstance(citations, list) or any(
        citation.get("kind") != "internal" or citation.get("source_id") not in scope
        or type(citation.get("n")) is not int or citation["n"] < 1
        for citation in citations
    ):
        raise ValueError("SAG Agent returned evidence outside the authorized source scope")
