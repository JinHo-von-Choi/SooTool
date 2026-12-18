from __future__ import annotations

import asyncio
import time
from concurrent.futures import Future
from dataclasses import dataclass
from functools import partial
from queue import Empty, SimpleQueue
from typing import Any, NotRequired, TypedDict

from sootool.core.errors import ResponseTooLargeError, SooToolError
from sootool.core.limits import json_size_bytes, orchestration_scope, payload_limit_bytes
from sootool.core.registry import ToolRegistry
from sootool.core.request_context import WorkerCall, bounded_deadline, worker_pool
from sootool.core.result_types import ToolResult


class BatchLimitError(SooToolError):
    pass


class ExecutionError(TypedDict):
    """항목 또는 단계 하나의 실패 원인. ``type`` 은 예외 클래스 이름이다."""

    type:    str
    message: str
    code:    NotRequired[str]
    details: NotRequired[dict[str, Any]]


def execution_error(exc: BaseException) -> ExecutionError:
    error: ExecutionError = {"type": type(exc).__name__, "message": str(exc)}
    if isinstance(exc, SooToolError):
        error["code"] = exc.code
        error["details"] = exc.details()
    return error


class BatchItemResult(TypedDict):
    """배치 항목 하나의 실행 결과. ok 이면 ``result``, error 와 timeout 이면 ``error`` 가 있다."""

    id:         str
    status:     str
    result:     NotRequired[dict[str, Any]]
    error:      NotRequired[ExecutionError]
    elapsed_ms: int


class BatchResult(ToolResult):
    status:            str
    results:           list[BatchItemResult]
    count_ok:          int
    count_error:       int
    count_timeout:     int
    total_time_ms:     int
    parallelism:       int
    non_deterministic: NotRequired[bool]


@dataclass
class BatchExecutor:
    registry: ToolRegistry
    max_items: int = 500
    item_timeout_s: float = 10.0
    batch_timeout_s: float = 60.0
    max_workers: int = 16
    deterministic: bool = True

    def run(self, items: list[dict[str, Any]]) -> BatchResult:
        # 중첩 배치로 인한 스레드 풀 증폭을 막는다(limits.orchestration_scope).
        with orchestration_scope("batch") as depth:
            return self._run(items, depth)

    def _run(self, items: list[dict[str, Any]], depth: int) -> BatchResult:
        if len(items) > self.max_items:
            raise BatchLimitError(f"배치 항목 수 {len(items)} > 한도 {self.max_items}")
        ids = [it["id"] for it in items]
        if len(set(ids)) != len(ids):
            raise ValueError("배치 항목 id 중복")

        started = time.monotonic()
        if self.max_workers <= 0:
            raise ValueError("max_workers must be greater than 0")
        pool = worker_pool("batch", depth)
        workers = min(self.max_workers, pool.capacity, max(1, len(items)))
        nested = depth > 0 or any(item["tool"] == "core.batch" for item in items)
        size_limit = payload_limit_bytes()
        collected_bytes = 0
        results: dict[str, BatchItemResult] = {}
        batch_deadline = bounded_deadline(started + self.batch_timeout_s)
        submitted_at: dict[str, float] = {}
        running: dict[str, float] = {}
        pending: dict[str, Future[Any]] = {}
        active: set[str] = set()
        calls: dict[str, WorkerCall] = {}
        # 시작도 알림으로 보낸다. 대기 항목만 남은 수집기는 첫 시작 즉시 새 시한을 계산한다.
        events: SimpleQueue[tuple[str, float | None] | None] = SimpleQueue()

        def wake() -> None:
            events.put(None)

        def run_item(item_id: str, call: WorkerCall, tool: str, args: dict[str, Any]) -> None:
            t0 = time.monotonic()
            events.put((item_id, t0))
            if t0 < batch_deadline:
                deadline = min(batch_deadline, t0 + self.item_timeout_s)
                call.run(deadline, lambda: self.registry.invoke_read_only(tool, **args))

        def notify_done(item_id: str, _future: Future[Any]) -> None:
            events.put((item_id, None))

        def record(result: BatchItemResult) -> None:
            nonlocal collected_bytes
            if nested:
                collected_bytes += json_size_bytes(dict(result))
                if collected_bytes > size_limit:
                    raise ResponseTooLargeError(collected_bytes, size_limit, partial=True)
            results[result["id"]] = result

        def record_timeout(item_id: str, reason: str, elapsed: float) -> None:
            record({
                "id": item_id,
                "status": "timeout",
                "error": {"type": "TimeoutError", "message": reason},
                "elapsed_ms": int(elapsed * 1000),
            })

        def collect(item_id: str) -> None:
            future = pending.pop(item_id)
            outcome = calls.pop(item_id).outcome()
            t0 = running.pop(item_id, None)
            start = t0 if t0 is not None else submitted_at[item_id]
            deadline = min(batch_deadline, start + self.item_timeout_s)
            if outcome is not None and outcome.finished < deadline:
                result: BatchItemResult = {
                    "id": item_id, "status": "ok", "elapsed_ms": int((outcome.finished - start) * 1000),
                }
                if outcome.error is None:
                    result["result"] = outcome.value
                else:
                    exc = outcome.error
                    if isinstance(exc, ResponseTooLargeError) or not isinstance(exc, (Exception, asyncio.CancelledError)):
                        raise exc
                    result["status"] = "timeout" if isinstance(exc, TimeoutError) else "error"
                    result["error"] = execution_error(exc)
                record(result)
                return

            future.cancel()
            if t0 is not None and t0 + self.item_timeout_s < batch_deadline:
                reason = f"item_timeout_s={self.item_timeout_s}"
            else:
                reason = f"batch_timeout_s={self.batch_timeout_s}"
            end = outcome.finished if outcome is not None else time.monotonic()
            record_timeout(item_id, reason, end - start)

        try:
            while pending or len(submitted_at) < len(items):
                # 타임아웃 처리된 항목도 워커가 실제로 끝나야 다음 작업을 제출할 수 있다.
                while len(active) < workers and len(submitted_at) < len(items):
                    item = items[len(submitted_at)]
                    item_id = item["id"]
                    call = WorkerCall()
                    future = pool.submit(
                        batch_deadline, run_item, item_id, call, item["tool"], item.get("args", {}),
                        wake=wake if pending else None,
                    )
                    if future is None:
                        break
                    submitted_at[item_id] = time.monotonic()
                    calls[item_id] = call
                    pending[item_id] = future
                    active.add(item_id)
                    future.add_done_callback(partial(notify_done, item_id))

                if not pending and (len(submitted_at) == len(items) or time.monotonic() >= batch_deadline):
                    break

                deadline = batch_deadline
                if running:
                    deadline = min(deadline, min(running.values()) + self.item_timeout_s)
                try:
                    # 이미 도착한 완료 알림은 수집 시각과 관계없이 워커 종료 시각으로 판정한다.
                    event = events.get(timeout=max(0.0, deadline - time.monotonic()))
                except Empty:
                    # 수집기 재개가 늦어진 사이 도착한 다른 항목의 완료 알림은 다음 회차에 확인한다.
                    if deadline >= batch_deadline:
                        expired = list(pending)
                    else:
                        expired = [key for key, t0 in running.items() if t0 + self.item_timeout_s <= deadline]
                    for key in expired:
                        collect(key)
                    continue

                if event is None:
                    continue
                item_id, timestamp = event
                if timestamp is None:
                    active.discard(item_id)
                if item_id not in pending:
                    continue  # 시한이 지난 워커의 뒤늦은 완료
                if timestamp is not None:
                    running[item_id] = timestamp
                else:
                    collect(item_id)
        finally:
            pool.stop_waiting(wake)
            for future in pending.values():
                future.cancel()

        for item_id in ids[len(submitted_at):]:
            record_timeout(item_id, f"batch_timeout_s={self.batch_timeout_s}", 0.0)

        total_ms = int((time.monotonic() - started) * 1000)

        if self.deterministic:
            # ADR-011 invariant: results 는 입력 id 순서
            ordered = [results[it["id"]] for it in items]
        else:
            # non-deterministic: 완료 순서 그대로 노출 (results 에 완료 순으로 누적됨)
            ordered = list(results.values())

        count_ok      = sum(1 for r in ordered if r["status"] == "ok")
        count_error   = sum(1 for r in ordered if r["status"] == "error")
        count_timeout = sum(1 for r in ordered if r["status"] == "timeout")

        if count_ok == len(ordered):
            status = "all_ok"
        elif count_ok == 0:
            status = "all_failed"
        else:
            status = "partial"

        response: BatchResult = {
            "status":         status,
            "results":        ordered,
            "count_ok":       count_ok,
            "count_error":    count_error,
            "count_timeout":  count_timeout,
            "total_time_ms":  total_ms,
            "parallelism":    workers,
        }
        if not self.deterministic:
            response["non_deterministic"] = True
        return response
