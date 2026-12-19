"""Bounded async execution lanes for slow Antigravity (Agy) subprocesses and fast controls.

Design goals (Wave 5):
1. Keep slow CLI / gateway probes (`agy usage`, `agy --version` discovery, ACP model sync,
   gateway start/stop/restart, interactive OAuth code login) completely off FastAPI's shared
   AnyIO worker-thread limiter and off the general `gahub-io` file/metadata executor.
2. Coalesce duplicate in-flight read/probe requests on the asyncio event loop via
   shared `asyncio.Task` futures BEFORE acquiring a worker slot, so N concurrent probes
   for the same profile consume at most 1 worker thread instead of N threads.
3. Enforce bounded concurrency (`max_workers`) AND bounded queue depth (`max_queue`)
   with a finite wait timeout (`acquire_timeout`), failing fast with HTTP 503
   (`AgySlowLaneBusyError`, code `agy_service_busy`) rather than letting an unbounded
   `ThreadPoolExecutor` queue grow indefinitely.
4. Provide a separate lightweight control executor (`gahub-agy-ctrl`) for `cancel`,
   `approve`, and `reset` so emergency control actions never queue behind slow probes.

Layering contract: zero `fastapi` or `pydantic` imports (`tests/test_import_direction.py`).
"""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Hashable
from concurrent.futures import ThreadPoolExecutor
import contextvars
import copy
from dataclasses import dataclass
import functools
import threading
from typing import Any, TypeVar

from .agy_profile import AgyProfileError

T = TypeVar("T")

DEFAULT_SLOW_MAX_WORKERS = 3
DEFAULT_SLOW_MAX_QUEUE = 3
DEFAULT_SLOW_ACQUIRE_TIMEOUT = 2.5
DEFAULT_CONTROL_MAX_WORKERS = 2


class AgySlowLaneBusyError(AgyProfileError):
    """Raised when the bounded Agy slow-task lane rejects or times out admission."""

    code = "agy_service_busy"

    def __init__(
        self,
        detail: str = "Agy 后台探测或管控任务繁忙，请稍后重试。",
        *,
        active_workers: int = 0,
        max_workers: int = DEFAULT_SLOW_MAX_WORKERS,
        queued_waiters: int = 0,
        max_queue: int = DEFAULT_SLOW_MAX_QUEUE,
    ) -> None:
        super().__init__(503, detail)
        self.active_workers = active_workers
        self.max_workers = max_workers
        self.queued_waiters = queued_waiters
        self.max_queue = max_queue

    def to_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "detail": self.detail,
            "active_workers": self.active_workers,
            "max_workers": self.max_workers,
            "queued_waiters": self.queued_waiters,
            "max_queue": self.max_queue,
        }


@dataclass
class _SlotWaiter:
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[bool]
    granted: bool = False
    abandoned: bool = False


def _resolve_waiter_future(future: asyncio.Future[bool]) -> None:
    if not future.done():
        future.set_result(True)


def _fail_waiter_future(future: asyncio.Future[bool], exc: BaseException) -> None:
    if not future.done():
        future.set_exception(exc)


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    try:
        task.exception()
    except BaseException:
        pass


class AgySlowTaskLane:
    """Event-loop-agnostic bounded executor + async singleflight + control fast lane."""

    def __init__(
        self,
        *,
        max_workers: int = DEFAULT_SLOW_MAX_WORKERS,
        max_queue: int = DEFAULT_SLOW_MAX_QUEUE,
        acquire_timeout: float = DEFAULT_SLOW_ACQUIRE_TIMEOUT,
        control_workers: int = DEFAULT_CONTROL_MAX_WORKERS,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        if max_queue < 0:
            raise ValueError("max_queue must be >= 0")
        if control_workers < 1:
            raise ValueError("control_workers must be >= 1")
        self._max_workers = int(max_workers)
        self._max_queue = int(max_queue)
        self._acquire_timeout = max(0.0, float(acquire_timeout))
        self._control_workers = int(control_workers)
        self._lock = threading.Lock()
        self._closed = False
        self._active_workers = 0
        self._waiters: deque[_SlotWaiter] = deque()
        self._inflight: dict[tuple[int, Hashable], asyncio.Task[Any]] = {}
        self._slow_executor = ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="gahub-agy-slow",
        )
        self._control_executor = ThreadPoolExecutor(
            max_workers=self._control_workers,
            thread_name_prefix="gahub-agy-ctrl",
        )

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "closed": self._closed,
                "active_workers": self._active_workers,
                "max_workers": self._max_workers,
                "queued_waiters": len(self._waiters),
                "max_queue": self._max_queue,
                "inflight_coalesced": len(self._inflight),
            }

    async def _acquire_slot(self, timeout: float) -> None:
        loop = asyncio.get_running_loop()
        waiter: _SlotWaiter | None = None
        with self._lock:
            if self._closed:
                raise AgySlowLaneBusyError(
                    "Agy 服务正在关闭，请稍后重试。",
                    active_workers=self._active_workers,
                    max_workers=self._max_workers,
                    queued_waiters=len(self._waiters),
                    max_queue=self._max_queue,
                )
            if self._active_workers < self._max_workers and not self._waiters:
                self._active_workers += 1
                return
            if len(self._waiters) >= self._max_queue or timeout <= 0.0:
                raise AgySlowLaneBusyError(
                    active_workers=self._active_workers,
                    max_workers=self._max_workers,
                    queued_waiters=len(self._waiters),
                    max_queue=self._max_queue,
                )
            fut: asyncio.Future[bool] = loop.create_future()
            waiter = _SlotWaiter(loop=loop, future=fut)
            self._waiters.append(waiter)

        try:
            await asyncio.wait_for(waiter.future, timeout=timeout)
        except BaseException as exc:
            should_release = False
            with self._lock:
                if waiter.granted:
                    should_release = True
                else:
                    waiter.abandoned = True
                    try:
                        self._waiters.remove(waiter)
                    except ValueError:
                        pass
                active_snap = self._active_workers
                queued_snap = len(self._waiters)
            if should_release:
                self._release_slot()
            if isinstance(exc, asyncio.TimeoutError):
                raise AgySlowLaneBusyError(
                    active_workers=active_snap,
                    max_workers=self._max_workers,
                    queued_waiters=queued_snap,
                    max_queue=self._max_queue,
                ) from exc
            raise

    def _release_slot(self) -> None:
        target: _SlotWaiter | None = None
        with self._lock:
            while self._waiters:
                candidate = self._waiters.popleft()
                if candidate.abandoned or candidate.loop.is_closed():
                    continue
                candidate.granted = True
                target = candidate
                break
            if target is None:
                self._active_workers = max(0, self._active_workers - 1)
                return
        try:
            target.loop.call_soon_threadsafe(_resolve_waiter_future, target.future)
        except RuntimeError:
            # Target event loop closed concurrently; release the slot to the next waiter.
            with self._lock:
                target.granted = False
                target.abandoned = True
            self._release_slot()

    async def _execute_in_slow_pool(
        self,
        fn: Callable[..., T],
        *args: Any,
        acquire_timeout: float | None = None,
        **kwargs: Any,
    ) -> T:
        eff_timeout = self._acquire_timeout if acquire_timeout is None else max(0.0, float(acquire_timeout))
        await self._acquire_slot(eff_timeout)
        loop = asyncio.get_running_loop()
        try:
            ctx = contextvars.copy_context()
            call = functools.partial(ctx.run, fn, *args, **kwargs)
            job = self._slow_executor.submit(call)
        except BaseException:
            self._release_slot()
            raise
        # Cancelling an asyncio waiter cannot interrupt a running thread. Keep
        # the permit until completion (or successful cancellation before start).
        job.add_done_callback(lambda _: self._release_slot())
        return await asyncio.wrap_future(job, loop=loop)

    async def run_slow(
        self,
        fn: Callable[..., T],
        *args: Any,
        coalesce_key: Hashable | None = None,
        acquire_timeout: float | None = None,
        **kwargs: Any,
    ) -> T:
        """Execute `fn` on the bounded Agy slow executor, optionally coalescing concurrent callers."""
        if coalesce_key is None:
            return await self._execute_in_slow_pool(
                fn,
                *args,
                acquire_timeout=acquire_timeout,
                **kwargs,
            )

        loop = asyncio.get_running_loop()
        inflight_id = (id(loop), coalesce_key)
        task: asyncio.Task[T] | None = None
        created = False
        with self._lock:
            if self._closed:
                raise AgySlowLaneBusyError(
                    "Agy 服务正在关闭，请稍后重试。",
                    active_workers=self._active_workers,
                    max_workers=self._max_workers,
                    queued_waiters=len(self._waiters),
                    max_queue=self._max_queue,
                )
            existing = self._inflight.get(inflight_id)
            if existing is not None and not existing.done():
                task = existing
            else:
                async def _leader() -> T:
                    try:
                        return await self._execute_in_slow_pool(
                            fn,
                            *args,
                            acquire_timeout=acquire_timeout,
                            **kwargs,
                        )
                    finally:
                        with self._lock:
                            if self._inflight.get(inflight_id) is task:
                                self._inflight.pop(inflight_id, None)

                task = loop.create_task(_leader())
                task.add_done_callback(_consume_task_exception)
                self._inflight[inflight_id] = task
                created = True

        assert task is not None
        _ = created
        result = await asyncio.shield(task)
        return copy.deepcopy(result)

    async def run_control(
        self,
        fn: Callable[..., T],
        *args: Any,
        **kwargs: Any,
    ) -> T:
        """Execute a short control/cancel/approval action on the dedicated Agy control lane."""
        with self._lock:
            if self._closed:
                raise AgySlowLaneBusyError(
                    "Agy 服务正在关闭，请稍后重试。",
                    active_workers=self._active_workers,
                    max_workers=self._max_workers,
                    queued_waiters=len(self._waiters),
                    max_queue=self._max_queue,
                )
        loop = asyncio.get_running_loop()
        ctx = contextvars.copy_context()
        call = functools.partial(ctx.run, fn, *args, **kwargs)
        return await loop.run_in_executor(self._control_executor, call)

    def shutdown(self) -> None:
        """Reject pending waiters and tear down owned thread pools without blocking shutdown."""
        pending: list[_SlotWaiter] = []
        with self._lock:
            if self._closed:
                return
            self._closed = True
            pending = list(self._waiters)
            self._waiters.clear()
            self._inflight.clear()
            active_snap = self._active_workers
        stop_exc = AgySlowLaneBusyError(
            "Agy 服务正在关闭，请稍后重试。",
            active_workers=active_snap,
            max_workers=self._max_workers,
            queued_waiters=0,
            max_queue=self._max_queue,
        )
        for waiter in pending:
            waiter.abandoned = True
            if not waiter.loop.is_closed():
                try:
                    waiter.loop.call_soon_threadsafe(_fail_waiter_future, waiter.future, stop_exc)
                except RuntimeError:
                    pass
        self._slow_executor.shutdown(wait=False, cancel_futures=True)
        self._control_executor.shutdown(wait=False, cancel_futures=True)
