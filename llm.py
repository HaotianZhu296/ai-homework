"""Model clients: the chat model used by the classifier and the embedders used by search.

Both talk to any OpenAI-compatible endpoint, configured in .env:

    OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL           chat model
    EMBEDDING_API_KEY / EMBEDDING_BASE_URL / EMBEDDING_MODEL  /embeddings endpoint

DeepSeek has no /embeddings endpoint, so when EMBEDDING_API_KEY is not set,
make_embedder() returns HashingEmbedder: an offline bag-of-words vector that needs
no key and no network. Similarity search then works the same way, just lexically.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from pathlib import Path
from typing import Callable, Protocol

from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
ChatFn = Callable[[list[dict]], str]  # messages in, reply text out


def load_env() -> None:
    load_dotenv(HERE / ".env")


def chat_model_name() -> str:
    load_env()
    return os.environ.get("OPENAI_MODEL", "gpt-4o-mini")


def make_chat(temperature: float = 0.0, timeout: float = 60.0) -> ChatFn:
    """Return chat(messages) -> str backed by the OpenAI SDK.

    JSON mode (response_format=json_object) is asked for; OpenAI and DeepSeek both
    support it. Set LLM_JSON_MODE=0 for endpoints that do not.
    """
    from openai import OpenAI

    load_env()
    if not os.environ.get("OPENAI_API_KEY"):
        raise RuntimeError("OPENAI_API_KEY is not set. Copy .env.example to .env and add your key.")
    client = OpenAI(base_url=os.environ.get("OPENAI_BASE_URL") or None, timeout=timeout, max_retries=2)
    model = chat_model_name()
    extra = {} if os.environ.get("LLM_JSON_MODE", "1") == "0" else {"response_format": {"type": "json_object"}}

    def chat(messages: list[dict]) -> str:
        reply = client.chat.completions.create(model=model, messages=messages,
                                               temperature=temperature, **extra)
        return reply.choices[0].message.content or ""

    return chat


class Embedder(Protocol):
    name: str

    def embed(self, texts: list[str]) -> list[list[float]]: ...


TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9+#.]*[a-z0-9+#]|[a-z0-9]")
STOPWORDS = frozenset(
    "a an and are as at be by for from has have in is it its of on or our that the this to "
    "we will with you your who what can about into their they them us all any".split()
)


def stem(token: str) -> str:
    """Very light plural folding so "models" matches "model" and "policies" "policy".
    Tech names with symbols (node.js, c#) are left alone."""
    if not token.isalpha():
        return token
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
        return token[:-1]
    return token


def tokenize(text: str) -> list[str]:
    """Lowercase word tokens; keeps tech names like c++, c#, node.js; drops stop words
    and folds plurals."""
    return [stem(t) for t in TOKEN_RE.findall(text.lower()) if t not in STOPWORDS]


class HashingEmbedder:
    """Offline embedder: hash unigrams and bigrams into `dim` buckets, log-scaled
    counts, L2-normalised. Cosine of two vectors is then a lexical similarity,
    deterministic and free. It does not know synonyms the way a real model does."""

    sparse = True  # search.py applies IDF weights to sparse vectors

    def __init__(self, dim: int = 2048) -> None:
        self.dim = dim
        self.name = f"hashing-{dim}"

    def _bucket(self, feature: str) -> tuple[int, float]:
        digest = hashlib.md5(feature.encode()).digest()
        index = int.from_bytes(digest[:4], "little") % self.dim
        sign = 1.0 if digest[4] & 1 else -1.0  # signed hashing cancels collisions on average
        return index, sign

    def embed_one(self, text: str) -> list[float]:
        tokens = tokenize(text)
        features = tokens + [f"{a} {b}" for a, b in zip(tokens, tokens[1:])]
        counts: dict[str, int] = {}
        for feature in features:
            counts[feature] = counts.get(feature, 0) + 1
        vector = [0.0] * self.dim
        for feature, count in counts.items():
            index, sign = self._bucket(feature)
            vector[index] += sign * (1.0 + math.log(count))
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_one(t) for t in texts]


class OpenAIEmbedder:
    """Calls an OpenAI-compatible /embeddings endpoint in batches."""

    sparse = False

    def __init__(self, model: str, api_key: str, base_url: str | None = None, batch: int = 64) -> None:
        from openai import OpenAI

        self.client = OpenAI(api_key=api_key, base_url=base_url or None, timeout=60, max_retries=2)
        self.model, self.batch = model, batch
        self.name = f"openai:{model}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch):
            reply = self.client.embeddings.create(model=self.model, input=texts[start:start + self.batch])
            vectors.extend(item.embedding for item in sorted(reply.data, key=lambda d: d.index))
        return vectors


def make_embedder() -> Embedder:
    """OpenAIEmbedder when EMBEDDING_API_KEY is set, otherwise the offline HashingEmbedder."""
    load_env()
    key = os.environ.get("EMBEDDING_API_KEY", "")
    if key:
        return OpenAIEmbedder(model=os.environ.get("EMBEDDING_MODEL", "text-embedding-3-small"),
                              api_key=key, base_url=os.environ.get("EMBEDDING_BASE_URL"))
    return HashingEmbedder()
