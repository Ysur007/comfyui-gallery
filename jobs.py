#!/usr/bin/env python3
"""Persistent background-job store shared by gallery job features.

This is the stable contract other job types build on (replicate /
variant / edit / tag / semantic). One JSON sidecar file (jobs.json
next to app.py), atomic replace on every write, one lock around
read-modify-write so worker threads and request handlers can share
a single JobStore instance.

Job record:
    {id, type, status, source_image_id, result_image_ids, progress,
     label, error, created_at, updated_at, params}
    type:   replicate | variant | edit | tag | semantic |
            quark_sync | github_sync
            (other strings are stored as-is; runners decide)
    status: queued | running | done | failed | cancelled
            ("error" is accepted as an alias and normalized to
            "failed" so older callers keep working)
    progress: 0-100 int
    params: free-form dict owned by the job type

Compatibility extras kept on every record for batch-style jobs:
    total, done (ints), result (any JSON value or None)

API:
    store = JobStore(path)
    job = store.create(type, source_image_id=None, params=None,
                       label="")
    store.get(job_id)            -> dict | None
    store.list(type=None, status=None, limit=50)
                                 -> [dict], newest first
    store.update(job_id, **fields) -> dict | None
    store.cancel(job_id)         -> dict | None (queued/running only;
                                    terminal jobs returned unchanged)
    store.retry(job_id)          -> new queued job copying
                                    type/source/params/label, with
                                    params["retry_of"] = old id
    store.fail_stale(message)    -> mark queued/running jobs failed
                                    (service restart), returns count

Records are plain dicts; every accessor returns copies so callers
cannot mutate the store by accident. The file keeps the newest
MAX_JOBS records.
"""
import json
import os
import secrets
import threading
import time

JOB_TYPES = ("replicate", "variant", "edit", "tag", "semantic",
             "quark_sync", "github_sync")
JOB_STATUSES = ("queued", "running", "done", "failed", "cancelled")
ACTIVE_STATUSES = ("queued", "running")
MAX_JOBS = 500


def _now():
    return int(time.time())


def _normalize_status(status):
    if status == "error":
        return "failed"
    return status


def _clamp_progress(value):
    try:
        return max(0, min(100, int(value)))
    except (TypeError, ValueError):
        return 0


class JobStore:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()

    # -- persistence -------------------------------------------------
    def _load(self):
        for attempt in range(4):
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
                return data if isinstance(data, list) else []
            except FileNotFoundError:
                return []
            except Exception:
                if attempt == 3:
                    return []
                time.sleep(0.05 * (attempt + 1))

    def _save(self, jobs):
        jobs = jobs[-MAX_JOBS:]
        tmp = "%s.tmp-%s" % (self.path, secrets.token_hex(4))
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(jobs, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    # -- CRUD --------------------------------------------------------
    def create(self, type, source_image_id=None, params=None, label=""):
        now = _now()
        job = {
            "id": secrets.token_hex(8),
            "type": str(type or ""),
            "status": "queued",
            "source_image_id": source_image_id,
            "result_image_ids": [],
            "progress": 0,
            "label": str(label or ""),
            "error": "",
            "created_at": now,
            "updated_at": now,
            "params": dict(params) if isinstance(params, dict) else {},
            # batch-job compatibility extras
            "total": 0,
            "done": 0,
            "result": None,
        }
        with self.lock:
            jobs = self._load()
            jobs.append(job)
            self._save(jobs)
        return dict(job)

    def get(self, job_id):
        with self.lock:
            for job in self._load():
                if job.get("id") == job_id:
                    return dict(job)
        return None

    def list(self, type=None, status=None, limit=50):
        with self.lock:
            jobs = self._load()
        if type:
            jobs = [j for j in jobs if j.get("type") == type]
        if status:
            status = _normalize_status(status)
            jobs = [j for j in jobs
                    if _normalize_status(j.get("status")) == status]
        try:
            limit = max(1, min(MAX_JOBS, int(limit)))
        except (TypeError, ValueError):
            limit = 50
        return [dict(j) for j in jobs[-limit:]][::-1]

    def update(self, job_id, **fields):
        if "status" in fields:
            fields["status"] = _normalize_status(fields["status"])
        if "progress" in fields:
            fields["progress"] = _clamp_progress(fields["progress"])
        if "result_image_ids" in fields and \
                not isinstance(fields["result_image_ids"], list):
            fields["result_image_ids"] = []
        with self.lock:
            jobs = self._load()
            for job in jobs:
                if job.get("id") == job_id:
                    job.update(fields)
                    job["updated_at"] = _now()
                    self._save(jobs)
                    return dict(job)
        return None

    def cancel(self, job_id):
        """Mark queued/running cancelled. Terminal jobs (and unknown
        ids) are returned unchanged / None. Side effects on the
        upstream worker (e.g. ComfyUI /interrupt) are the caller's
        job; workers must re-check status while polling."""
        with self.lock:
            job = self.get(job_id)
            if not job:
                return None
            if job.get("status") in ACTIVE_STATUSES:
                return self.update(job_id, status="cancelled",
                                   label="已取消")
            return job

    def retry(self, job_id):
        job = self.get(job_id)
        if not job:
            return None
        params = dict(job.get("params") or {})
        params["retry_of"] = job_id
        return self.create(job.get("type"), job.get("source_image_id"),
                           params, label=job.get("label") or "")

    def fail_stale(self, message):
        """Fail every queued/running job (previous process died)."""
        count = 0
        with self.lock:
            jobs = self._load()
            for job in jobs:
                if job.get("status") in ACTIVE_STATUSES:
                    job["status"] = "failed"
                    job["error"] = message
                    job["label"] = "已中断"
                    job["updated_at"] = _now()
                    count += 1
            if count:
                self._save(jobs)
        return count
