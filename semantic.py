#!/usr/bin/env python3
"""Semantic search over the gallery via provider embeddings.

Pluggable provider interface: an embedding provider is any object with
    embed(texts: list[str]) -> list[list[float]]
    model: str
The bundled implementation talks to the configured OpenAI-compatible
provider's /embeddings endpoint. Semantic search has its own
semantic_base_url/semantic_api_key settings (falling back to the shared
AI provider when unset), so a local embedding service on 127.0.0.1 can
serve semantic search without touching AI tagging/copy. Loopback
endpoints need no API key.

Vectors live in a sidecar embeddings.json:
    {image_id: {"vector": [...], "model": "...", "updated_at": ts}}
Writes are atomic (tmp + os.replace). Cosine search is plain Python,
which is fine for thousands of images. The indexed text per image is
prompt + tags + evaluation + note + category + model name, so tagging an image
also makes it findable semantically after (re)indexing.
"""
import json
import math
import os
import threading
import time
import urllib.error
import urllib.request

EMBED_BATCH = 32          # texts per /embeddings request
MAX_TEXT_LEN = 2000


class SemanticError(RuntimeError):
    """User-facing semantic-search failure (safe to display)."""


def _base(cfg):
    base = ((cfg or {}).get("base_url") or "").rstrip("/")
    if base and not base.endswith("/v1"):
        base += "/v1"
    return base


def _scrub(cfg, text):
    key = (cfg or {}).get("api_key") or ""
    text = str(text or "")
    return text.replace(key, "***") if key else text


class OpenAIEmbeddingProvider:
    """Embeddings via an OpenAI-compatible /embeddings endpoint."""

    def __init__(self, cfg):
        self.cfg = cfg or {}
        self.model = (self.cfg.get("embedding_model") or "").strip()

    def _loopback(self):
        base = (self.cfg.get("base_url") or "").lower()
        return ("://127.0.0.1" in base or "://localhost" in base
                or "://[::1]" in base)

    def configured(self):
        return bool(self.cfg.get("base_url") and self.model
                    and (self.cfg.get("api_key") or self._loopback()))

    def embed(self, texts, timeout=60):
        if not self.configured():
            raise SemanticError(
                "尚未配置语义搜索：请到设置 → AI 设置里填写语义服务"
                "地址和 Embedding 模型名，并打开语义搜索开关")
        out = []
        for i in range(0, len(texts), EMBED_BATCH):
            chunk = [str(t)[:MAX_TEXT_LEN] or " " for t in texts[i:i + EMBED_BATCH]]
            payload = {"model": self.model, "input": chunk}
            req = urllib.request.Request(
                _base(self.cfg) + "/embeddings",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json",
                         "User-Agent": "OpenAI/Python 1.0 (sorrel-gallery)",
                         **({"Authorization": "Bearer " + self.cfg["api_key"]}
                            if self.cfg.get("api_key") else {})},
                method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    resp = json.loads(r.read().decode("utf-8", "ignore"))
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = e.read().decode("utf-8", "ignore")[:200]
                except Exception:
                    pass
                raise SemanticError("Embedding 接口返回 HTTP %s：%s"
                                    % (e.code, _scrub(self.cfg, detail)))
            except Exception as e:
                raise SemanticError("Embedding 接口连接失败：%s"
                                    % _scrub(self.cfg, e))
            try:
                rows = sorted(resp["data"], key=lambda d: d.get("index", 0))
                vecs = [[float(x) for x in d["embedding"]] for d in rows]
            except Exception:
                raise SemanticError("Embedding 返回内容解析失败")
            if len(vecs) != len(chunk) or any(not v for v in vecs):
                raise SemanticError("Embedding 返回数量不对")
            out.extend(vecs)
        return out


def image_text(item):
    """Text indexed for one image."""
    gen = item.get("gen") or {}
    parts = [item.get("prompt") or "",
             " ".join(item.get("tags") or []),
             item.get("evaluation") or "",
             item.get("note") or "",
             item.get("category") or "",
             gen.get("model") or "",
             item.get("original_name") or ""]
    return " ".join(p for p in parts if p).strip()[:MAX_TEXT_LEN]


def cosine(a, b):
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = na = nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


class EmbeddingStore:
    """Sidecar vector store with atomic writes. Thread-safe."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self._data = None  # lazy cache; file is the source of truth
        self._mtime = None

    def _load_locked(self):
        # Reload when the file changed under us (another process rebuilt
        # the index): a stale cache put_many would silently drop vectors.
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            mtime = None
        if self._data is None or mtime != self._mtime:
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
                self._data = data if isinstance(data, dict) else {}
            except Exception:
                if self._data is None:
                    self._data = {}
            self._mtime = mtime
        return self._data

    def _save_locked(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f)
        os.replace(tmp, self.path)
        try:
            self._mtime = os.path.getmtime(self.path)
        except OSError:
            self._mtime = None

    def get(self, image_id):
        with self.lock:
            rec = self._load_locked().get(image_id)
            return dict(rec) if isinstance(rec, dict) else None

    def put_many(self, records):
        """records: {image_id: (vector, model)}"""
        now = int(time.time())
        with self.lock:
            data = self._load_locked()
            for iid, (vec, model) in records.items():
                data[iid] = {"vector": list(vec), "model": model,
                             "updated_at": now}
            self._save_locked()

    def remove(self, image_ids):
        with self.lock:
            data = self._load_locked()
            changed = False
            for iid in image_ids:
                if iid in data:
                    del data[iid]
                    changed = True
            if changed:
                self._save_locked()
            return changed

    def prune(self, valid_ids):
        """Drop vectors whose image no longer exists (purged)."""
        valid = set(valid_ids)
        with self.lock:
            data = self._load_locked()
            stale = [k for k in data if k not in valid]
            for k in stale:
                del data[k]
            if stale:
                self._save_locked()
            return len(stale)

    def clear(self):
        with self.lock:
            self._data = {}
            self._save_locked()

    def count(self, model=None):
        with self.lock:
            data = self._load_locked()
            if model:
                return sum(1 for r in data.values()
                           if isinstance(r, dict)
                           and r.get("model") == model)
            return len(data)

    def search(self, vector, limit=60, model=None, exclude_id=None):
        """Ranked [(image_id, score)] by cosine, best first. Vectors
        from a different embedding model are skipped (incomparable)."""
        with self.lock:
            data = dict(self._load_locked())
        scored = []
        for iid, rec in data.items():
            if iid == exclude_id or not isinstance(rec, dict):
                continue
            if model and rec.get("model") != model:
                continue
            vec = rec.get("vector") or []
            if len(vec) != len(vector):
                continue
            scored.append((iid, cosine(vector, vec)))
        scored.sort(key=lambda kv: kv[1], reverse=True)
        return scored[:max(1, limit)]
