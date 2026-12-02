"""SAG JWT 登录、信源内检索和显式限定信源的全局检索。"""
from __future__ import annotations

import threading
from collections.abc import Iterator
from urllib.parse import quote

import httpx

MAX_SEARCH_SOURCES = 256
_DEFAULT_SEARCH_BATCH = 16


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

    def document_ids_for_evidence(
        self, source_id: str, event_ids: set[str], chunk_ids: set[str],
    ) -> set[str]:
        # SAG 1.9.2 的检索分段只透出 event_ids，图谱用应用层 document_id 标记事件。
        graph = self._request("GET", f"/sources/{quote(source_id, safe='')}/graph", timeout=5,
                              params={"entity_limit": 1})
        return {
            event["document_id"] for event in graph["events"]
            if event.get("document_id") and (
                event.get("id") in event_ids or event.get("chunk_id") in chunk_ids
            )
        }

    def document_contains_chunks(self, source_id: str, document_id: str, chunk_ids: set[str]) -> bool:
        result = self._request("GET", f"/sources/{quote(source_id, safe='')}/outline", timeout=5,
                               params={"document_id": document_id})
        return result["document_id"] == document_id and any(
            item["chunk_id"] in chunk_ids for item in result["outline"]
        )

    def search(self, query: str, source_ids: list[str]) -> dict:
        if not 1 <= len(source_ids) <= MAX_SEARCH_SOURCES or not all(source_ids):
            raise ValueError("SAG search requires an explicit source scope")
        body = {"query": query, "strategy": "multi", "top_k": 10}
        if len(source_ids) == 1:
            return self._request("POST", f"/sources/{quote(source_ids[0], safe='')}/search", json=body)
        return self._request("POST", "/search", json={
            **body, "source_ids": source_ids, "save_exploration": False,
        })

    def iter_search(self, query: str, source_ids: list[str]) -> Iterator[tuple[list[str], dict]]:
        if not source_ids:
            raise ValueError("SAG search requires an explicit source scope")
        for offset in range(0, len(source_ids), _DEFAULT_SEARCH_BATCH):
            yield from self._search_batch(query, source_ids[offset:offset + _DEFAULT_SEARCH_BATCH])

    def _search_batch(self, query: str, scope: list[str]) -> Iterator[tuple[list[str], dict]]:
        try:
            result = self.search(query, scope)
        except httpx.HTTPStatusError as exc:
            if len(scope) <= 1 or exc.response.status_code != 422:
                raise
            try:
                code = exc.response.json()["error"]["code"]
            except (ValueError, TypeError, KeyError):
                code = None
            if code != "too_many_search_sources":
                raise
            # SAG 可以配置更低的上限。拆分后每次请求仍携带明确授权范围。
            midpoint = len(scope) // 2
            yield from self._search_batch(query, scope[:midpoint])
            yield from self._search_batch(query, scope[midpoint:])
        else:
            yield scope, result
