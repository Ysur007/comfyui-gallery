#!/usr/bin/env python3
"""Tiny local embedding service: bge-small-zh-v1.5 via ONNX Runtime.

OpenAI-compatible POST /v1/embeddings {model, input:[...]} ->
{data:[{index, embedding:[...]}]}. Binds 127.0.0.1 only, no auth
(loopback only), threads capped for small containers.
Env: EMBED_PORT (8199), EMBED_MODEL_DIR (./model), EMBED_THREADS (2)
"""
import json, os, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

PORT = int(os.environ.get("EMBED_PORT", "8199"))
MODEL_DIR = os.environ.get("EMBED_MODEL_DIR",
                           os.path.join(os.path.dirname(__file__), "model"))
THREADS = max(1, int(os.environ.get("EMBED_THREADS", "2")))
MAX_LEN = 512

_tok = Tokenizer.from_file(os.path.join(MODEL_DIR, "tokenizer.json"))
_opts = ort.SessionOptions()
_opts.intra_op_num_threads = THREADS
_opts.inter_op_num_threads = 1
_opts.enable_cpu_mem_arena = False  # small containers: arena balloons to >1GB
_opts.enable_mem_pattern = False
_sess = ort.InferenceSession(os.path.join(MODEL_DIR, "model.onnx"),
                             _opts, providers=["CPUExecutionProvider"])
_inputs = {i.name for i in _sess.get_inputs()}

def embed(texts):
    if len(texts) > 8:  # chunk: bounds activation memory on small hosts
        out = []
        for i in range(0, len(texts), 8):
            out.extend(embed(texts[i:i + 8]))
        return out
    encs = _tok.encode_batch([t or " " for t in texts])
    maxlen = min(MAX_LEN, max(len(e.ids) for e in encs))
    ids = np.zeros((len(encs), maxlen), dtype=np.int64)
    mask = np.zeros((len(encs), maxlen), dtype=np.int64)
    for i, e in enumerate(encs):
        n = min(len(e.ids), MAX_LEN)
        ids[i, :n] = e.ids[:n]
        mask[i, :n] = e.attention_mask[:n]
    feed = {"input_ids": ids, "attention_mask": mask}
    if "token_type_ids" in _inputs:
        feed["token_type_ids"] = np.zeros_like(ids)
    out = _sess.run(None, feed)[0]          # (n, seq, hidden)
    vecs = out[:, 0, :]                      # BGE: CLS pooling
    vecs = vecs / np.maximum(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-12)
    return vecs.tolist()

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        if self.path.rstrip("/") in ("/health", "/v1/health", ""):
            self._json({"ok": True, "model": "bge-small-zh-v1.5"})
        else:
            self._json({"error": "not found"}, 404)
    def do_POST(self):
        if not self.path.rstrip("/").endswith("/embeddings"):
            return self._json({"error": "not found"}, 404)
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            inp = d.get("input")
            texts = [inp] if isinstance(inp, str) else list(inp or [])
            if not texts or len(texts) > 64:
                return self._json({"error": "input must be 1..64 texts"}, 400)
            vecs = embed([str(t)[:2000] for t in texts])
            self._json({"object": "list", "model": d.get("model") or "bge-small-zh-v1.5",
                        "data": [{"object": "embedding", "index": i, "embedding": v}
                                 for i, v in enumerate(vecs)]})
        except Exception as e:
            self._json({"error": str(e)[:200]}, 500)

if __name__ == "__main__":
    print("embed service on 127.0.0.1:%d threads=%d" % (PORT, THREADS), flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
