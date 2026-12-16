#!/usr/bin/env python3
"""Minimal local JobStore fallback.

Group A owns the real jobs.py (JobStore(path).create(type,
source_image_id, params) / get / list / update / cancel / retry).
Until that lands on main, app.py imports this fallback with the same
interface so AI-tag / semantic-index jobs still record progress.
Coordinator integration should delete this file once jobs.py exists;
app.py prefers `jobs` whenever it is importable.

Job record: {id, type, source_image_id, params, status, progress,
total, done, result, error, created_at, updated_at}
status: queued | running | done | error | cancelled
"""
import json
import os
import secrets
import threading
import time


class JobStore:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save(self, jobs):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(jobs[-200:], f, ensure_ascii=False)
        os.replace(tmp, self.path)

    def create(self, type, source_image_id=None, params=None):
        now = int(time.time())
        job = {"id": secrets.token_hex(8), "type": type,
               "source_image_id": source_image_id,
               "params": params or {}, "status": "queued",
               "progress": 0, "total": 0, "done": 0,
               "result": None, "error": "",
               "created_at": now, "updated_at": now}
        with self.lock:
            jobs = self._load()
            jobs.append(job)
            self._save(jobs)
        return dict(job)

    def get(self, job_id):
        with self.lock:
            for j in self._load():
                if j.get("id") == job_id:
                    return dict(j)
        return None

    def list(self, type=None, limit=50):
        with self.lock:
            jobs = self._load()
        if type:
            jobs = [j for j in jobs if j.get("type") == type]
        return [dict(j) for j in jobs[-limit:]][::-1]

    def update(self, job_id, **fields):
        with self.lock:
            jobs = self._load()
            for j in jobs:
                if j.get("id") == job_id:
                    j.update(fields)
                    j["updated_at"] = int(time.time())
                    self._save(jobs)
                    return dict(j)
        return None

    def cancel(self, job_id):
        job = self.get(job_id)
        if job and job.get("status") in ("queued", "running"):
            return self.update(job_id, status="cancelled")
        return job

    def retry(self, job_id):
        job = self.get(job_id)
        if not job:
            return None
        return self.create(job.get("type"), job.get("source_image_id"),
                           job.get("params"))
