from __future__ import annotations

import asyncio
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from typing import Any, NotRequired, TypedDict

from sootool.core.batch import ExecutionError, execution_error
from sootool.core.errors import DomainConstraintError, SooToolError
from sootool.core.limits import limit, orchestration_scope
from sootool.core.registry import ToolRegistry
from sootool.core.request_context import WorkerCall, bounded_deadline, worker_pool
from sootool.core.result_types import ToolResult

# Non-recursive linear scanner, single finditer, no nested quantifiers.
REF_PATTERN = re.compile(
    r"\$\{([a-zA-Z_][a-zA-Z0-9_]*)(\.[a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)*)\}"
)

_SNAPSHOT_TTL_S: float = 600.0  # 10 minutes

_PIPELINE_SNAPSHOTS: OrderedDict[str, dict[str, Any]] = OrderedDict()
_SNAPSHOT_LOCK = threading.Lock()

class CircularDependencyError(SooToolError):
    pass


class UnresolvedReferenceError(SooToolError):
    pass


class PipelineStepResult(TypedDict):
    """파이프라인 단계 하나의 실행 결과.

    ``result`` 는 ok 단계, ``error`` 는 error, timeout, skipped 단계에 있다. ``reused`` 는 재개 시
    이전 실행의 결과를 다시 쓴 단계에만 있다.
    """

    id:         str
    tool:       str
    status:     str
    result:     NotRequired[dict[str, Any]]
    error:      NotRequired[ExecutionError]
    elapsed_ms: NotRequired[int]
    reused:     NotRequired[bool]


class PipelineResult(ToolResult):
    status:        str
    steps:         dict[str, PipelineStepResult]
    total_time_ms: int
    order:         list[str]
    pipeline_id:   str


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _evict_expired() -> None:
    """Remove snapshots older than TTL. Must be called under _SNAPSHOT_LOCK."""
    now = time.monotonic()
    expired = [pid for pid, snap in _PIPELINE_SNAPSHOTS.items()
               if now - snap["_ts"] > _SNAPSHOT_TTL_S]
    for pid in expired:
        del _PIPELINE_SNAPSHOTS[pid]

    # 크기 상한: TTL 이 지나지 않아도 항목 수가 한도를 넘으면 오래된 것부터 버린다.
    # OrderedDict 앞쪽이 가장 오래된 항목이므로 popitem(last=False) 로 앞에서부터 제거한다.
    # 스냅샷은 파이프라인 실행 결과와 _meta.integrity 를 통째로 담기 때문에 개수 제한이
    # 없으면 장기 실행 서버에서 메모리가 계속 늘어난다.
    cap = limit("PIPELINE_SNAPSHOT_MAX")
    while len(_PIPELINE_SNAPSHOTS) > cap:
        _PIPELINE_SNAPSHOTS.popitem(last=False)


def _extract_refs(value: Any) -> list[tuple[str, str]]:
    """Return list of (step_id, dot_path) for all ${step.field...} refs in value."""
    refs: list[tuple[str, str]] = []
    if isinstance(value, str):
        for m in REF_PATTERN.finditer(value):
            refs.append((m.group(1), m.group(2).lstrip(".")))
    elif isinstance(value, dict):
        for v in value.values():
            refs.extend(_extract_refs(v))
    elif isinstance(value, list):
        for v in value:
            refs.extend(_extract_refs(v))
    return refs


def _resolve_refs(value: Any, completed: dict[str, dict[str, Any]]) -> Any:
    if isinstance(value, str):
        # Full-match: return the resolved value as its native type
        fm = REF_PATTERN.fullmatch(value)
        if fm:
            step_id = fm.group(1)
            path = fm.group(2).lstrip(".").split(".")
            if step_id not in completed:
                raise UnresolvedReferenceError(f"참조 불가: {step_id}")
            node: Any = completed[step_id]
            for key in path:
                if not isinstance(node, dict) or key not in node:
                    raise UnresolvedReferenceError(
                        f"경로 없음: ${{{step_id}.{'.'.join(path)}}}"
                    )
                node = node[key]
            return node

        def _sub(m: re.Match[str]) -> str:
            step_id = m.group(1)
            path = m.group(2).lstrip(".").split(".")
            if step_id not in completed:
                raise UnresolvedReferenceError(f"참조 불가: {step_id}")
            node: Any = completed[step_id]
            for key in path:
                if not isinstance(node, dict) or key not in node:
                    raise UnresolvedReferenceError(
                        f"경로 없음: ${{{step_id}.{'.'.join(path)}}}"
                    )
                node = node[key]
            return str(node)

        return REF_PATTERN.sub(_sub, value)

    if isinstance(value, dict):
        return {k: _resolve_refs(v, completed) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_refs(v, completed) for v in value]
    return value


def _compute_dag_depth(graph: dict[str, set[str]], order: list[str]) -> int:
    """Compute the length of the longest path in the DAG (1-indexed depth)."""
    depth: dict[str, int] = {}
    for node in order:
        if not graph[node]:
            depth[node] = 1
        else:
            depth[node] = 1 + max(depth[d] for d in graph[node])
    return max(depth.values()) if depth else 0


# ---------------------------------------------------------------------------
# PipelineExecutor
# ---------------------------------------------------------------------------

@dataclass
class PipelineExecutor:
    registry: ToolRegistry
    max_steps: int = 50
    max_depth: int = 10
    step_timeout_s: float = 2.0
    pipeline_timeout_s: float = 30.0

    def run(self, steps: list[dict[str, Any]]) -> PipelineResult:
        if len(steps) > self.max_steps:
            raise DomainConstraintError(
                f"파이프라인 step 수 {len(steps)} > max_steps {self.max_steps}"
            )

        ids = [s["id"] for s in steps]
        if len(set(ids)) != len(ids):
            raise ValueError("파이프라인 step id 중복")
        by_id = {s["id"]: s for s in steps}

        # Build dependency graph
        graph: dict[str, set[str]] = {s["id"]: set() for s in steps}
        for s in steps:
            for dep_id, _ in _extract_refs(s.get("args", {})):
                if dep_id not in by_id:
                    raise UnresolvedReferenceError(f"정의되지 않은 step 참조: {dep_id}")
                graph[s["id"]].add(dep_id)

        sorter = TopologicalSorter(graph)
        try:
            order = list(sorter.static_order())
        except CycleError as e:
            raise CircularDependencyError(str(e)) from e

        # Check DAG depth
        dag_depth = _compute_dag_depth(graph, order)
        if dag_depth > self.max_depth:
            raise DomainConstraintError(
                f"DAG 깊이 {dag_depth} > max_depth {self.max_depth}"
            )

        return self._execute(steps, by_id, graph, order)

    def _execute(
        self,
        steps: list[dict[str, Any]],
        by_id: dict[str, dict[str, Any]],
        graph: dict[str, set[str]],
        order: list[str],
        seed_completed: dict[str, dict[str, Any]] | None = None,
        from_step: str | None = None,
    ) -> PipelineResult:
        started = time.monotonic()
        pipeline_deadline = bounded_deadline(started + self.pipeline_timeout_s)
        step_results: dict[str, PipelineStepResult] = {}
        completed: dict[str, dict[str, Any]] = {}
        if from_step is not None and seed_completed is not None:
            # 재실행 구간이 실패하더라도 이전 실행의 성공값이 새 스냅샷에 남지 않게 한다.
            for sid in order[:order.index(from_step)]:
                if sid in seed_completed:
                    completed[sid] = seed_completed[sid]

        def run_step(
            tool: str, args: dict[str, Any], inputs: dict[str, dict[str, Any]], deadline: float,
        ) -> Any:
            if time.monotonic() >= deadline:
                raise TimeoutError
            resolved_args = _resolve_refs(args, inputs)
            if time.monotonic() >= deadline:
                raise TimeoutError
            return self.registry.invoke_read_only(tool, **resolved_args)

        # 최초 실행과 재개에 동일한 중첩 한도와 워커 상한을 적용한다.
        with orchestration_scope("pipeline") as depth:
            workers = worker_pool("pipeline", depth)
            pipeline_deadline_hit = False

            for step_id in order:
                step = by_id[step_id]

                # Remaining steps after a pipeline timeout are marked skipped
                if pipeline_deadline_hit:
                    step_results[step_id] = {
                        "id":    step_id,
                        "tool":  step["tool"],
                        "status": "skipped",
                        "error": {
                            "type":    "PipelineTimeout",
                            "message": f"pipeline_timeout_s={self.pipeline_timeout_s}",
                        },
                    }
                    continue

                # Check pipeline-level deadline before executing this step
                if time.monotonic() >= pipeline_deadline:
                    pipeline_deadline_hit = True
                    step_results[step_id] = {
                        "id":    step_id,
                        "tool":  step["tool"],
                        "status": "timeout",
                        "error": {
                            "type":    "PipelineTimeout",
                            "message": f"pipeline_timeout_s={self.pipeline_timeout_s}",
                        },
                        "elapsed_ms": int((time.monotonic() - started) * 1000),
                    }
                    continue

                if step_id in completed:
                    # Reuse seeded result
                    step_results[step_id] = {
                        "id":         step_id,
                        "tool":       step["tool"],
                        "status":     "ok",
                        "result":     completed[step_id]["result"],
                        "elapsed_ms": 0,
                        "reused":     True,
                    }
                    continue

                # ADR-011 결정론: graph[step_id] 는 set 이라 순회 순서가 프로세스마다
                # 달라진다(PYTHONHASHSEED). 그 순서를 그대로 오류 메시지에 담으면 같은 입력에
                # 다른 응답 본문과 다른 result_hash 가 나온다. step 선언 순서(by_id)를 따라
                # 순회해 결정론을 보장한다.
                deps_failed = [
                    d for d in by_id
                    if d in graph[step_id]
                    and d not in completed
                ]
                if deps_failed:
                    step_results[step_id] = {
                        "id":    step_id,
                        "tool":  step["tool"],
                        "status": "skipped",
                        "error": {"type": "DependencyFailed", "message": f"deps: {deps_failed}"},
                    }
                    continue

                try:
                    t0 = time.monotonic()
                    step_deadline = t0 + self.step_timeout_s
                    deadline = min(pipeline_deadline, step_deadline)
                    call = WorkerCall()
                    fut = workers.submit(
                        deadline, call.run, deadline, run_step, step["tool"], step.get("args", {}), completed.copy(), deadline,
                    )
                    outcome = call.outcome(deadline) if fut is not None else None
                    if outcome is None or outcome.finished >= deadline:
                        if fut is not None:
                            fut.cancel()
                        pipeline_deadline_hit = pipeline_deadline <= step_deadline
                        end = outcome.finished if outcome is not None else time.monotonic()
                        step_results[step_id] = {
                            "id":    step_id,
                            "tool":  step["tool"],
                            "status": "timeout",
                            "error": {
                                "type": "PipelineTimeout" if pipeline_deadline_hit else "TimeoutError",
                                "message": (
                                    f"pipeline_timeout_s={self.pipeline_timeout_s}" if pipeline_deadline_hit
                                    else f"step_timeout_s={self.step_timeout_s}"
                                ),
                            },
                            "elapsed_ms": int((end - t0) * 1000),
                        }
                        continue
                    if outcome.error is not None:
                        raise outcome.error
                    res, finished = outcome.value, outcome.finished
                    step_results[step_id] = {
                        "id":         step_id,
                        "tool":       step["tool"],
                        "status":     "ok",
                        "result":     res,
                        "elapsed_ms": int((finished - t0) * 1000),
                    }
                    completed[step_id] = {"result": res}
                except (Exception, asyncio.CancelledError) as e:
                    step_results[step_id] = {
                        "id":    step_id,
                        "tool":  step["tool"],
                        "status": "timeout" if isinstance(e, TimeoutError) else "error",
                        "error": execution_error(e),
                    }
        total_ms = int((time.monotonic() - started) * 1000)
        all_ok  = all(r["status"] == "ok" for r in step_results.values())
        any_ok  = any(r["status"] == "ok" for r in step_results.values())
        status  = "ok" if all_ok else ("failed" if not any_ok else "partial")

        pipeline_id = uuid.uuid4().hex
        snapshot = {
            "_ts":       time.monotonic(),
            "steps":     steps,
            "by_id":     by_id,
            "graph":     graph,
            "order":     order,
            "completed": {
                sid: completed[sid] for sid in completed
            },
        }
        with _SNAPSHOT_LOCK:
            # 삽입 후에 정리해야 크기 상한이 정확히 지킨다(정리 후 삽입이면 상한+1 이 남는다).
            _PIPELINE_SNAPSHOTS[pipeline_id] = snapshot
            _evict_expired()

        return {
            "status":        status,
            "steps":         step_results,
            "total_time_ms": total_ms,
            "order":         order,
            "pipeline_id":   pipeline_id,
        }


# ---------------------------------------------------------------------------
# Resume API
# ---------------------------------------------------------------------------

def get_pipeline_snapshot(pipeline_id: str) -> dict[str, Any] | None:
    with _SNAPSHOT_LOCK:
        _evict_expired()
        snapshot = _PIPELINE_SNAPSHOTS.get(pipeline_id)
        if snapshot is not None:
            # 읽힌 항목은 최근 사용으로 취급해 LRU 순서를 갱신한다.
            _PIPELINE_SNAPSHOTS.move_to_end(pipeline_id)
        return snapshot


def resume_pipeline(
    pipeline_id: str,
    from_step: str,
    registry: ToolRegistry,
) -> PipelineResult:
    snap = get_pipeline_snapshot(pipeline_id)
    if snap is None:
        raise KeyError(f"파이프라인 스냅샷 없음: {pipeline_id}")

    steps    = snap["steps"]
    by_id    = snap["by_id"]
    graph    = snap["graph"]
    order    = snap["order"]
    completed_seed = snap["completed"]

    if from_step not in by_id:
        raise KeyError(f"step 없음: {from_step}")

    ex = PipelineExecutor(registry=registry)
    return ex._execute(
        steps=steps,
        by_id=by_id,
        graph=graph,
        order=order,
        seed_completed=completed_seed,
        from_step=from_step,
    )
