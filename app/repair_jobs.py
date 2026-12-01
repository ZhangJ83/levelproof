"""Bounded in-process repair jobs for clients behind short HTTP gateway timeouts."""
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Lock
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException
from fastapi.responses import JSONResponse


class RepairJobs:
    def __init__(self, handler):
        self._handler = handler
        self._workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="levelproof-repair")
        self._jobs: dict[str, tuple[float, Future]] = {}
        self._lock = Lock()

    def _prune(self, now):
        for job_id, (created, future) in tuple(self._jobs.items()):
            if future.done() and now - created > 900:
                self._jobs.pop(job_id)

    def submit(self, body):
        now = monotonic()
        with self._lock:
            self._prune(now)
            if sum(not future.done() for _, future in self._jobs.values()) >= 4:
                raise HTTPException(429, "修复队列已满，请稍后重试。")
            if len(self._jobs) >= 64:
                oldest_completed = next(key for key, (_, future) in self._jobs.items() if future.done())
                self._jobs.pop(oldest_completed)
            job_id = uuid4().hex
            self._jobs[job_id] = (now, self._workers.submit(self._handler, "/api/repair", body))
        return JSONResponse({"job_id": job_id, "status": "pending"}, status_code=202, headers={"Cache-Control": "no-store"})

    def read(self, job_id):
        with self._lock:
            self._prune(monotonic())
            entry = self._jobs.get(job_id)
        if entry is None:
            raise HTTPException(404, "修复任务不存在或已过期，请重新提交。")
        future = entry[1]
        if not future.done():
            return JSONResponse({"status": "pending"}, status_code=202, headers={"Cache-Control": "no-store"})
        try:
            return JSONResponse(future.result(), headers={"Cache-Control": "no-store"})
        except HTTPException:
            raise
        except Exception as error:
            raise HTTPException(500, "修复任务处理失败。") from error
