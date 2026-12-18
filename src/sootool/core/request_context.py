"""요청 단위 컨텍스트: 로케일, 무상태 여부, 인증 범위.

MCP 2026-07-28 사양은 프로토콜 세션을 없애고 모든 요청을 독립으로 다룬다. 네트워크 전송
(HTTP, SSE, Unix 소켓)의 미들웨어가 요청마다 이 값을 설정하고, 도구는 같은 요청 안에서만
읽는다. 값이 설정되지 않은 호출(stdio, 프로세스 내 직접 호출)은 로컬 신뢰 컨텍스트로 본다.

작성자: 최진호
작성일: 2026-10-03
"""
from __future__ import annotations

import contextvars
import os
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final, Literal, NamedTuple

SCOPE_READ:         Final = "read"
SCOPE_POLICY_WRITE: Final = "policy-write"

# Accept-Language 에서 해석한 로케일. None 이면 요청이 로케일을 지정하지 않았다.
REQUEST_LOCALE: ContextVar[str | None] = ContextVar("sootool_request_locale", default=None)

# True 이면 호출 이력(세션)을 쓰지 않는 요청이다. 네트워크 전송의 요청이 해당한다.
STATELESS_REQUEST: ContextVar[bool] = ContextVar("sootool_stateless_request", default=False)

# 요청의 인증 범위. None 이면 범위가 부여되지 않은 요청이다. 로컬(stdio, 프로세스 내)은 모든 범위를
# 가진 것으로 보고, 네트워크 요청은 아무 범위도 갖지 않은 것으로 본다(has_scope 참고).
REQUEST_SCOPES: ContextVar[frozenset[str] | None] = ContextVar("sootool_request_scopes", default=None)


@contextmanager
def request_context(
    *,
    locale:    str | None            = None,
    stateless: bool                  = False,
    scopes:    frozenset[str] | None = None,
) -> Iterator[None]:
    """요청 범위의 컨텍스트 값을 설정하고 종료 시 복원한다."""
    tokens = (
        REQUEST_LOCALE.set(locale),
        STATELESS_REQUEST.set(stateless),
        REQUEST_SCOPES.set(scopes),
    )
    try:
        yield
    finally:
        REQUEST_SCOPES.reset(tokens[2])
        STATELESS_REQUEST.reset(tokens[1])
        REQUEST_LOCALE.reset(tokens[0])


def has_scope(scope: str) -> bool:
    """현재 요청이 범위를 가졌는지 반환한다.

    범위가 부여되지 않은 요청(None)은 출처에 따라 갈린다. 로컬 호출(stdio, 프로세스 내)은 모든 범위를
    가진 것으로 보지만, 네트워크 요청(무상태 표식이 있는 요청)은 아무 범위도 갖지 않은 것으로 거부한다.
    인증을 구성하지 않았거나 미들웨어를 거치지 않은 네트워크 경로가 쓰기 권한을 얻지 못하게 하는
    기본 거부다. 신뢰하는 네트워크 계열 전송(Unix 소켓)은 미들웨어가 범위를 명시적으로 부여한다.
    """
    scopes = REQUEST_SCOPES.get()
    if scopes is None:
        return not STATELESS_REQUEST.get()
    return scope in scopes


def submit_with_context(pool: Executor, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future[Any]:
    """현재 컨텍스트를 복사해 워커 스레드에서 ``fn`` 을 실행한다.

    ThreadPoolExecutor 는 contextvar 를 상속하지 않으므로, batch·pipeline 의 중첩 호출이 요청의
    로케일, 무상태 표식, 인증 범위, 정책 해석 시점을 잃지 않게 호출마다 컨텍스트를 복사한다.
    """
    return pool.submit(contextvars.copy_context().run, fn, *args, **kwargs)


_WORKER_LIMITS = {"pipeline": 16, "batch": 32}


class WorkerPool:
    """시한을 넘긴 작업도 실제로 종료할 때까지 워커 한 자리를 점유한다."""

    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self.pool = ThreadPoolExecutor(max_workers=capacity)
        self.slots = threading.BoundedSemaphore(capacity)
        self._lock = threading.Lock()
        self._waiting: set[Callable[[], None]] = set()

    def _release(self, _future: Future[Any] | None = None) -> None:
        with self._lock:
            self.slots.release()
            waiting, self._waiting = self._waiting, set()
        for wake in waiting:
            wake()

    def stop_waiting(self, wake: Callable[[], None]) -> None:
        with self._lock:
            self._waiting.discard(wake)

    def submit(
        self, deadline: float, fn: Callable[..., Any], *args: Any, wake: Callable[[], None] | None = None,
    ) -> Future[Any] | None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        if wake is None:
            if not self.slots.acquire(timeout=remaining):
                return None
        else:
            # 빈자리 확인과 대기 등록 사이에 다른 요청의 반납 알림이 사라지지 않게 한다.
            with self._lock:
                if not self.slots.acquire(blocking=False):
                    self._waiting.add(wake)
                    return None
        try:
            if time.monotonic() >= deadline:
                self._release()
                return None
            future = submit_with_context(self.pool, fn, *args)
        except BaseException:
            self._release()
            raise
        future.add_done_callback(self._release)
        return future


_WORKER_POOLS: dict[tuple[int, str, int], WorkerPool] = {}
_POOL_LOCK = threading.Lock()


def worker_pool(kind: Literal["batch", "pipeline"], depth: int) -> WorkerPool:
    # 부모 워커들이 자식 단계의 자리를 모두 차지하지 않도록 중첩 단계별로 나눈다.
    key = (os.getpid(), kind, depth)
    with _POOL_LOCK:
        if key not in _WORKER_POOLS:
            _WORKER_POOLS[key] = WorkerPool(_WORKER_LIMITS[kind])
        return _WORKER_POOLS[key]


_WORKER_DEADLINE: ContextVar[float] = ContextVar("sootool_worker_deadline", default=float("inf"))


def bounded_deadline(deadline: float) -> float:
    return min(deadline, _WORKER_DEADLINE.get())


class WorkerOutcome(NamedTuple):
    finished: float
    value: Any
    error: BaseException | None


class WorkerCall:
    """Future 알림이 늦어져도 워커의 반환값 또는 예외와 종료 시각을 함께 조회한다."""

    def __init__(self) -> None:
        self._ready = threading.Condition()
        self._outcome: WorkerOutcome | None = None

    def run(self, deadline: float, fn: Callable[..., Any], /, *args: Any) -> None:
        value = None
        error = None
        token = _WORKER_DEADLINE.set(bounded_deadline(deadline))
        try:
            value = fn(*args)
        except BaseException as exc:
            # Future와 마찬가지로 제어 흐름 예외도 수집 스레드에 전달한다.
            error = exc
        finally:
            _WORKER_DEADLINE.reset(token)
        with self._ready:
            self._outcome = WorkerOutcome(time.monotonic(), value, error)
            self._ready.notify_all()

    def outcome(self, deadline: float | None = None) -> WorkerOutcome | None:
        with self._ready:
            if deadline is not None:
                self._ready.wait_for(lambda: self._outcome is not None, max(0.0, deadline - time.monotonic()))
            return self._outcome
