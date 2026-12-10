"""Replaceable embedding interface with a deterministic local default."""

import hashlib
import math
import os
import re
from typing import Protocol
from urllib.parse import urlsplit

import httpx


class EmbeddingProvider(Protocol):
    """Backend-neutral interface for query and document embeddings."""

    def embed_query(self, text: str) -> list[float]: ...

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...


class LocalHashEmbeddingProvider:
    """Bounded local feature hashing; no model, network, or generated code."""

    def __init__(self, dimensions: int = 2048) -> None:
        if dimensions < 128:
            raise ValueError("embedding dimensions 不能小于 128")
        self.dimensions = dimensions

    def embed_query(self, text: str) -> list[float]:
        return self._embed(text)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(text) for text in texts]

    def _embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        for index, value in self.embed_sparse(text).items():
            vector[index] = value
        return vector

    def embed_sparse(self, text: str) -> dict[int, float]:
        """Same normalized feature hash as _embed, without a dense allocation."""
        vector: dict[int, float] = {}
        for token in _tokens(text):
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "big") % self.dimensions
            vector[index] = vector.get(index, 0.0) + 1.0
        norm = math.sqrt(sum(value * value for value in vector.values()))
        return {index: value / norm for index, value in vector.items()} if norm else {}


class OpenAICompatibleEmbeddingProvider:
    """Embed through an explicitly configured OpenAI-compatible endpoint."""

    def __init__(
        self, *, base_url: str, model: str, dimensions: int, api_key: str = "",
        model_revision: str = "", timeout: float = 3.0,
    ) -> None:
        base_url = base_url.rstrip("/")
        parts = urlsplit(base_url)
        if (
            parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username is not None or parts.query or parts.fragment
        ):
            raise ValueError("Invalid embedding endpoint")
        if not model or not 1 <= dimensions <= 16384 or not 0 < timeout <= 60:
            raise ValueError("Invalid embedding model, dimensions or timeout")
        if not parts.path:
            base_url += "/v1"
        self.endpoint = base_url if base_url.endswith("/embeddings") else base_url + "/embeddings"
        self.model = model
        self.dimensions = dimensions
        self.api_key = api_key
        self.timeout = timeout
        signature = f"{self.endpoint}\n{model}\n{model_revision}\n{dimensions}"
        self.model_key = "openai:" + hashlib.sha256(signature.encode()).hexdigest()

    @classmethod
    def from_env(cls) -> "OpenAICompatibleEmbeddingProvider":
        return cls(
            base_url=os.getenv("SDA_EMBEDDING_BASE_URL", "").strip(),
            model=os.getenv("SDA_EMBEDDING_MODEL", "").strip(),
            dimensions=int(os.getenv("SDA_EMBEDDING_DIMENSIONS", "0")),
            api_key=os.getenv("SDA_EMBEDDING_API_KEY", "").strip(),
            model_revision=os.getenv("SDA_EMBEDDING_MODEL_REVISION", "").strip(),
            timeout=float(os.getenv("SDA_EMBEDDING_TIMEOUT_SECONDS", "3")),
        )

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            response = httpx.post(
                self.endpoint,
                json={"input": texts, "model": self.model},
                headers=headers,
                timeout=self.timeout,
            )
            response.raise_for_status()
            data = response.json()["data"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise ValueError("Embedding endpoint unavailable or returned invalid JSON") from None
        if not isinstance(data, list) or len(data) != len(texts):
            raise ValueError("Embedding response count mismatch")
        by_index: dict[int, list[float]] = {}
        for item in data:
            if not isinstance(item, dict):
                raise ValueError("Invalid embedding result")
            index = item.get("index")
            vector = item.get("embedding")
            if type(index) is not int or not 0 <= index < len(texts) or index in by_index:
                raise ValueError("Invalid or duplicate embedding result index")
            if not isinstance(vector, list) or len(vector) != self.dimensions:
                raise ValueError("Embedding dimensions mismatch")
            if any(type(value) not in (float, int) for value in vector):
                raise ValueError("Invalid embedding value")
            try:
                norm = math.hypot(*vector)
            except OverflowError:
                raise ValueError("Invalid embedding magnitude") from None
            if not math.isfinite(norm) or norm <= 0:
                raise ValueError("Invalid embedding magnitude")
            by_index[index] = [value / norm for value in vector]
        return [by_index[index] for index in range(len(texts))]


def get_default_embedding_provider() -> EmbeddingProvider:
    return LocalHashEmbeddingProvider()


def _tokens(text: str) -> list[str]:
    normalized = str(text).strip().casefold()
    words = re.findall(r"[a-z0-9]+", normalized)
    chinese = re.findall(r"[\u4e00-\u9fff]", normalized)
    chinese_bigrams = [
        "".join(chinese[index : index + 2])
        for index in range(max(0, len(chinese) - 1))
    ]
    return words + chinese + chinese_bigrams
