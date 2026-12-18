from __future__ import annotations

import asyncio
import threading
import time
from queue import Empty, SimpleQueue

import pytest

from sootool.core import batch, request_context
from sootool.core.batch import BatchExecutor, BatchLimitError
from sootool.core.registry import ToolRegistry


def _make_registry() -> ToolRegistry:
    r = ToolRegistry()

    @r.tool(namespace="t", name="add")
    def _add(a: str, b: str) -> dict:
        from decimal import Decimal
        return {"result": str(Decimal(a) + Decimal(b))}

    @r.tool(namespace="t", name="boom")
    def _boom() -> dict:
        raise ValueError("terrible")

    @r.tool(namespace="t", name="slow")
    def _slow(seconds: float) -> dict:
        time.sleep(seconds)
        return {"result": "ok"}

    return r


def test_batch_runs_independent_items():
    r = _make_registry()
    ex = BatchExecutor(registry=r, max_items=100, item_timeout_s=5.0, batch_timeout_s=30.0)
    out = ex.run(items=[
        {"id": "a", "tool": "t.add", "args": {"a": "1", "b": "2"}},
        {"id": "b", "tool": "t.add", "args": {"a": "10", "b": "20"}},
    ])
    assert out["status"] == "all_ok"
    by_id = {r["id"]: r for r in out["results"]}
    assert by_id["a"]["status"] == "ok"
    assert by_id["a"]["result"]["result"] == "3"
    assert by_id["b"]["result"]["result"] == "30"


def test_batch_isolates_failure_per_item():
    r = _make_registry()
    ex = BatchExecutor(registry=r, max_items=100, item_timeout_s=5.0, batch_timeout_s=30.0)
    out = ex.run(items=[
        {"id": "ok", "tool": "t.add", "args": {"a": "1", "b": "2"}},
        {"id": "fail", "tool": "t.boom", "args": {}},
    ])
    assert out["status"] == "partial"
    by_id = {r["id"]: r for r in out["results"]}
    assert by_id["ok"]["status"] == "ok"
    assert by_id["fail"]["status"] == "error"
    assert by_id["fail"]["error"]["type"] == "ValueError"
    assert "terrible" in by_id["fail"]["error"]["message"]


def test_batch_item_timeout():
    r = _make_registry()
    ex = BatchExecutor(registry=r, max_items=10, item_timeout_s=0.05, batch_timeout_s=5.0)
    out = ex.run(items=[{"id": "s", "tool": "t.slow", "args": {"seconds": 0.3}}])
    assert out["results"][0]["status"] == "timeout"


def test_batch_rejects_over_max_items():
    r = _make_registry()
    ex = BatchExecutor(registry=r, max_items=2, item_timeout_s=5.0, batch_timeout_s=30.0)
    with pytest.raises(BatchLimitError):
        ex.run(items=[{"id": str(i), "tool": "t.add", "args": {"a": "1", "b": "1"}} for i in range(3)])


def test_batch_duplicate_ids_rejected():
    r = _make_registry()
    ex = BatchExecutor(registry=r, max_items=100, item_timeout_s=5.0, batch_timeout_s=30.0)
    with pytest.raises(ValueError, match="중복"):
        ex.run(items=[
            {"id": "x", "tool": "t.add", "args": {"a": "1", "b": "1"}},
            {"id": "x", "tool": "t.add", "args": {"a": "1", "b": "1"}},
        ])


def test_batch_metadata():
    r = _make_registry()
    ex = BatchExecutor(registry=r, max_items=10, item_timeout_s=5.0, batch_timeout_s=30.0)
    out = ex.run(items=[{"id": "a", "tool": "t.add", "args": {"a": "1", "b": "2"}}])
    assert "total_time_ms" in out
    assert "parallelism" in out
    assert out["count_ok"] == 1
    assert out["count_error"] == 0
    assert out["count_timeout"] == 0


def test_batch_deterministic_preserves_input_order():
    """With deterministic=True (default), results must be in the same order as input items."""
    r = _make_registry()
    ex = BatchExecutor(registry=r, max_items=100, item_timeout_s=5.0, batch_timeout_s=30.0, deterministic=True)
    input_ids = ["z", "a", "m"]
    out = ex.run(items=[
        {"id": "z", "tool": "t.add", "args": {"a": "1", "b": "1"}},
        {"id": "a", "tool": "t.add", "args": {"a": "2", "b": "2"}},
        {"id": "m", "tool": "t.add", "args": {"a": "3", "b": "3"}},
    ])
    result_ids = [r["id"] for r in out["results"]]
    assert result_ids == input_ids, f"Expected {input_ids}, got {result_ids}"
    assert "non_deterministic" not in out


def test_batch_non_deterministic_flag():
    """With deterministic=False, response must include non_deterministic=True."""
    r = _make_registry()
    ex = BatchExecutor(registry=r, max_items=100, item_timeout_s=5.0, batch_timeout_s=30.0, deterministic=False)
    out = ex.run(items=[
        {"id": "p", "tool": "t.add", "args": {"a": "1", "b": "1"}},
        {"id": "q", "tool": "t.add", "args": {"a": "2", "b": "2"}},
    ])
    assert out["non_deterministic"] is True


def test_batch_deterministic_wall_clock_bounded_by_max_item(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR-020 회귀 테스트.

    deterministic=True 경로에서도 완료 알림을 바로 수집해 wall-clock 이
    max(item_time) 수준에 근접해야 한다. 특히 가장 느린 item 이 입력 id 기준
    앞쪽에 있어도, 뒤따르는 빠른 item 들의 수집이 선행 item 의 완료를 기다리지
    않아야 한다.
    """
    r = _make_registry()
    ex = BatchExecutor(
        registry=r, max_items=100, item_timeout_s=5.0, batch_timeout_s=30.0, deterministic=True,
    )
    # 첫 item 은 0.3s, 나머지 9개는 0.05s. 순차 수집이라면 wall-clock >= 0.3 + 9*0.05 = 0.75s.
    # 병렬 수집이라면 wall-clock ~= max(0.3, 0.05*ceil(9/workers))
    items = [{"id": "slow", "tool": "t.slow", "args": {"seconds": 0.3}}]
    items += [
        {"id": f"fast-{i}", "tool": "t.slow", "args": {"seconds": 0.05}}
        for i in range(9)
    ]
    t0 = time.monotonic()
    out = ex.run(items=items)
    wall = time.monotonic() - t0

    # 입력 id 순서 불변
    assert [r["id"] for r in out["results"]] == [it["id"] for it in items]
    # 전부 성공
    assert out["count_ok"] == 10
    # 순차 수집 대비 단축: 느슨한 상한(0.6s). 순차였다면 >= 0.75s.
    assert wall < 0.6, f"wall-clock {wall:.3f}s > 0.6s, 순차 수집 회귀 가능성"


def test_batch_deterministic_order_independent_of_completion() -> None:
    """ADR-011 invariant 재확인.

    완료 순서가 입력 역순이 되도록 구성해도 results 는 입력 id 순서로 반환.
    """
    r = _make_registry()
    ex = BatchExecutor(
        registry=r, max_items=100, item_timeout_s=5.0, batch_timeout_s=30.0, deterministic=True,
    )
    # 입력 순서: [a, b, c] 이지만 소요 시간은 a 가 가장 길다 → 완료 순서 c, b, a.
    items = [
        {"id": "a", "tool": "t.slow", "args": {"seconds": 0.25}},
        {"id": "b", "tool": "t.slow", "args": {"seconds": 0.10}},
        {"id": "c", "tool": "t.slow", "args": {"seconds": 0.02}},
    ]
    out = ex.run(items=items)
    assert [r["id"] for r in out["results"]] == ["a", "b", "c"]
    assert all(r["status"] == "ok" for r in out["results"])


# ---------------------------------------------------------------------------
# item_timeout_s 는 대기 시간이 아니라 실행 시간을 구속한다 (ADR-020 개정)
# ---------------------------------------------------------------------------


def test_batch_item_timeout_excludes_queue_wait() -> None:
    """워커 대기 시간이 item_timeout_s 에 포함되면 안 된다.

    항목 수가 워커 수보다 많으면 뒤쪽 항목은 제출 후 대기만으로 시한을 넘긴다.
    실제로는 milliseconds 만에 끝나는 항목이 대량으로 타임아웃 처리되면
    core.batch 가 사실상 unusable 이 된다. 시한은 실행 시작부터 센다.
    """
    r = _make_registry()
    ex = BatchExecutor(
        registry=r, max_items=100, max_workers=4, item_timeout_s=0.4, batch_timeout_s=30.0,
    )
    items = [
        {"id": f"i{i}", "tool": "t.slow", "args": {"seconds": 0.08}}
        for i in range(32)
    ]
    out = ex.run(items=items)
    assert out["count_timeout"] == 0, (
        f"대기 시간만으로 타임아웃 처리된 항목이 있다: "
        f"{[r_['id'] for r_ in out['results'] if r_['status'] != 'ok']}"
    )
    assert out["count_ok"] == 32
    assert out["status"] == "all_ok"


def test_batch_item_timeout_still_fires_for_a_genuinely_slow_item() -> None:
    """실행 시간이 시한을 넘으면 여전히 타임아웃 처리되어야 한다."""
    r = _make_registry()
    ex = BatchExecutor(registry=r, max_items=10, item_timeout_s=0.2, batch_timeout_s=5.0)
    out = ex.run(items=[{"id": "s", "tool": "t.slow", "args": {"seconds": 3.0}}])
    assert out["results"][0]["status"] == "timeout"
    assert out["results"][0]["error"]["message"] == "item_timeout_s=0.2"


@pytest.mark.parametrize(("times", "statuses"), [
    ((0.16, 0.16), ["timeout", "timeout"]),
    ((0.16, 0.005), ["timeout", "ok"]),
    ((0.005, 0.16), ["ok", "timeout"]),
])
def test_batch_tracks_each_start_on_a_single_worker(times, statuses):
    ex = BatchExecutor(_make_registry(), max_workers=1, item_timeout_s=0.05, batch_timeout_s=1)
    out = ex.run([
        {"id": str(i), "tool": "t.slow", "args": {"seconds": t}}
        for i, t in enumerate(times)
    ])
    assert [r["id"] for r in out["results"]] == ["0", "1"]
    assert [r["status"] for r in out["results"]] == statuses
    assert out["count_timeout"] == statuses.count("timeout")
    assert out["count_ok"] + out["count_error"] + out["count_timeout"] == 2


def test_batch_counts_worker_time_even_if_collector_is_delayed(monkeypatch):
    submit = request_context.submit_with_context

    def delayed_submission(*args, **kwargs):
        future = submit(*args, **kwargs)
        future.result(timeout=1)
        time.sleep(0.1)
        return future

    monkeypatch.setattr(request_context, "submit_with_context", delayed_submission)
    out = BatchExecutor(_make_registry(), item_timeout_s=0.05).run([
        {"id": "done", "tool": "t.add", "args": {"a": "1", "b": "2"}},
    ])
    assert out["count_ok"] == 1
    assert out["results"][0]["elapsed_ms"] < 50


def test_cancelled_worker_is_reported_as_an_error():
    registry = _make_registry()

    @registry.tool(namespace="t", name="cancel")
    def cancel():
        raise asyncio.CancelledError("cancelled")

    out = BatchExecutor(registry, item_timeout_s=0.2).run([{"id": "x", "tool": "t.cancel"}])
    assert out["count_error"] == 1 and out["count_timeout"] == 0
    assert out["results"][0]["error"] == {"type": "CancelledError", "message": "cancelled"}


def test_batch_keeps_result_before_future_notifies_collector(monkeypatch):
    submit = request_context.submit_with_context
    release = threading.Event()
    returned = threading.Event()

    def delayed_return(pool, fn, *args):
        def run(*worker_args):
            result = fn(*worker_args)
            returned.set()
            release.wait(timeout=2)
            return result

        return submit(pool, run, *args)

    monkeypatch.setattr(request_context, "submit_with_context", delayed_return)
    try:
        out = BatchExecutor(_make_registry(), item_timeout_s=0.1).run([
            {"id": "x", "tool": "t.add", "args": {"a": "1", "b": "2"}},
        ])
        assert returned.wait(timeout=1)
        assert out["count_ok"] == 1
        assert out["results"][0]["result"]["result"] == "3"
    finally:
        release.set()


def test_batch_stops_submitting_after_deadline(monkeypatch):
    submit = request_context.submit_with_context
    submitted = []

    def delayed_submit(pool, fn, item_id, *args):
        submitted.append(item_id)
        future = submit(pool, fn, item_id, *args)
        future.result(timeout=1)
        time.sleep(0.1)
        return future

    monkeypatch.setattr(request_context, "submit_with_context", delayed_submit)
    out = BatchExecutor(_make_registry(), batch_timeout_s=0.05).run([
        {"id": str(i), "tool": "t.add", "args": {"a": "1", "b": "2"}} for i in range(3)
    ])
    assert submitted == ["0"]
    assert [r["status"] for r in out["results"]] == ["ok", "timeout", "timeout"]
    assert out["count_timeout"] == 2


def test_batch_late_result_excludes_collector_delay(monkeypatch):
    submit = request_context.submit_with_context

    def delayed_submit(*args):
        future = submit(*args)
        future.result(timeout=1)
        time.sleep(0.3)
        return future

    monkeypatch.setattr(request_context, "submit_with_context", delayed_submit)
    out = BatchExecutor(_make_registry(), item_timeout_s=0.05).run([
        {"id": "slow", "tool": "t.slow", "args": {"seconds": 0.1}},
    ])
    item = out["results"][0]
    assert item["status"] == "timeout"
    assert item["elapsed_ms"] <= out["total_time_ms"] - 250


def test_batch_expiry_does_not_discard_a_later_completion(monkeypatch):
    registry = _make_registry()
    release = threading.Event()
    submit = request_context.submit_with_context

    @registry.tool(namespace="t", name="wait")
    def wait():
        assert release.wait(timeout=2)
        return {"result": "done"}

    def staggered_submit(pool, fn, item_id, *args):
        if item_id == "second":
            time.sleep(0.1)
        return submit(pool, fn, item_id, *args)

    class DelayedQueue(SimpleQueue):
        def get(self, *args, **kwargs):
            try:
                return super().get(*args, **kwargs)
            except Empty:
                # 첫 시한 직후 둘째 작업을 끝내고, 수집기는 둘째 시한 뒤에 재개한다.
                release.set()
                time.sleep(0.2)
                raise

    monkeypatch.setattr(batch, "SimpleQueue", DelayedQueue)
    monkeypatch.setattr(request_context, "submit_with_context", staggered_submit)
    out = BatchExecutor(registry, item_timeout_s=0.25, batch_timeout_s=2).run([
        {"id": name, "tool": "t.wait"} for name in ("first", "second")
    ])
    assert [r["status"] for r in out["results"]] == ["timeout", "ok"]


def test_batch_timeout_still_bounds_items_that_never_started() -> None:
    """batch_timeout_s 는 배치 전체 wall-clock 을 구속한다."""
    r = _make_registry()
    ex = BatchExecutor(
        registry=r, max_items=100, max_workers=2, item_timeout_s=30.0, batch_timeout_s=0.5,
    )
    items = [
        {"id": f"i{i}", "tool": "t.slow", "args": {"seconds": 5.0}}
        for i in range(10)
    ]
    t0 = time.monotonic()
    out = ex.run(items=items)
    wall = time.monotonic() - t0
    assert wall < 2.0, f"batch wall-clock {wall:.2f}s 가 batch_timeout_s 를 넘었다"
    assert out["count_timeout"] == 10
    assert out["status"] == "all_failed"


def test_batch_timeout_response_is_complete_even_when_workers_are_abandoned() -> None:
    """포기된 워커가 남아 있어도 응답은 모든 항목을 빠짐없이 담아야 한다."""
    r = _make_registry()
    ex = BatchExecutor(
        registry=r, max_items=100, max_workers=2, item_timeout_s=0.2, batch_timeout_s=2.0,
    )
    items = [
        {"id": "slow", "tool": "t.slow", "args": {"seconds": 3.0}},
        {"id": "fast", "tool": "t.add", "args": {"a": "1", "b": "2"}},
    ]
    out = ex.run(items=items)
    assert [r_["id"] for r_ in out["results"]] == ["slow", "fast"]
    by_id = {r_["id"]: r_ for r_ in out["results"]}
    assert by_id["slow"]["status"] == "timeout"
    assert by_id["fast"]["status"] == "ok"
    assert by_id["fast"]["result"]["result"] == "3"
