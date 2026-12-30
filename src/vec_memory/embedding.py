"""Query embeddings are opt-in. Read-only previews never use a remote provider."""

import json
import os
import re
from urllib.parse import urlsplit

import httpx

from .state import timestamp
from .storage import digest


class QueryEncoder:
    def __init__(self, config, transport=None):
        base = config["endpoint"].rstrip("/")
        url = urlsplit(base)
        if (
            (
                url.scheme != "https"
                and not (
                    url.scheme == "http"
                    and url.hostname in ("localhost", "127.0.0.1", "::1")
                )
            )
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("invalid embedding endpoint")
        self.url = base + "/embeddings"
        self.identity = {
            "version": 1,
            "model": config["model"],
            "endpoint": base,
            "dimensions": config["dimensions"],
            "revision": config.get("revision", ""),
            "normalizer": 3,
            "documentFraming": 1,
        }
        self.encoding = digest(self.identity)
        self.instruction = (
            config.get("instruction")
            or "Given a web search query, retrieve relevant passages that answer the query"
        )
        self.index_recent = config.get("indexRecent") is True
        self.index_kinds = [
            kind
            for kind, flag in (("message", "indexMessages"), ("event", "indexEvents"))
            if config.get(flag) is True
        ]
        self.last_request = None
        self.timeout = float(config.get("timeout", 1.2))
        if not 0 < self.timeout <= 600:
            raise ValueError("Invalid embedding timeout")
        self.api_key = (
            config["apiKey"] if "apiKey" in config else os.environ.get("VEC_EMBED_KEY")
        )
        self.client = httpx.Client(
            transport=transport, timeout=self.timeout, trust_env=False
        )

    def encode(self, db, query, *, document=False):
        # Replace directory names locally before any model request.
        if len(query) > 1024:
            raise ValueError("query too long")
        known = {}
        for key, data in db.execute("SELECT id,data FROM entities"):
            row = json.loads(data)
            for name in [
                key,
                row.get("displayName"),
                *row.get("aliases", []),
                *row.get("surfaces", []),
            ]:
                if name and name in query:
                    known.setdefault(name, set()).add(key)
        if known:
            pattern = re.compile(
                "|".join(re.escape(k) for k in sorted(known, key=len, reverse=True))
            )
            query = pattern.sub("某人", query)
        if re.search(
            r"(?:https?://|@|\d{5,}|(?:qq|group|private):)", query, re.IGNORECASE
        ):
            raise ValueError("unnormalized input")
        key = self.api_key
        payload = {
            "model": self.identity["model"],
            "input": [
                query
                if document
                else "Instruct: " + self.instruction.strip() + "\nQuery:" + query
            ],
        }
        if self.identity["dimensions"]:
            payload["dimensions"] = self.identity["dimensions"]
        headers = {"Authorization": "Bearer " + key} if key else {}
        try:
            vector = self.request(payload, headers)
        except (
            httpx.HTTPError,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
        ) as exc:
            self.last_request = {"at": timestamp(), "error": type(exc).__name__}
            raise
        self.last_request = {"at": timestamp(), "error": None}
        return vector

    def request(self, payload, headers):
        response = self.client.post(self.url, headers=headers, json=payload)
        response.raise_for_status()
        result = response.json()
        if result.get("model", payload["model"]) != payload["model"]:
            raise ValueError("unexpected embedding model")
        return result["data"][0]["embedding"]


class SharedQuery:
    """One request, one provider call, including when the call fails."""

    def __init__(self, provider, image=None, automatic=False):
        self.automatic = automatic
        self.local_vl = getattr(provider, "local_vl", False)
        self.image = image
        self.provider = provider
        self.encoding = provider.encoding
        self.index_kinds = getattr(provider, "index_kinds", ())
        self.identity = getattr(provider, "identity", {})
        self.value = None
        self.attempted = False

    def encode(self, db, query):
        if not self.attempted:
            self.attempted = True
            if self.local_vl and self.automatic:
                self.value = self.provider.automatic_query(query, self.image)
            elif self.image is not None:
                self.value = self.provider.encode(db, query, image=self.image)
            else:
                self.value = self.provider.encode(db, query)
        if self.value is None:
            raise ValueError("embedding unavailable")
        return self.value
