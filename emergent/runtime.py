from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any, Callable

from .config import EmergentConfig
from .models import LoopResult
from .pi_loop import PiLoopDriver
from .store import EmergentStore
from .validation import FinalAction, FinalDecision

LOG = logging.getLogger("emergent.runtime")


class ResourcePool:
    def __init__(self, limit: int):
        self.limit = limit
        self._active = 0
        self._condition = threading.Condition()

    def acquire(self, stop: threading.Event) -> bool:
        with self._condition:
            while self._active >= self.limit:
                if stop.is_set():
                    return False
                self._condition.wait(timeout=0.2)
            self._active += 1
            return True

    def release(self) -> None:
        with self._condition:
            self._active = max(0, self._active - 1)
            self._condition.notify_all()

    def has_capacity(self) -> bool:
        with self._condition:
            return self._active < self.limit

    def has_capacity_after_release(self) -> bool:
        with self._condition:
            return self._active <= self.limit


class EmergentRuntime:
    def __init__(
        self,
        store: EmergentStore,
        interaction_id: str,
        driver: PiLoopDriver,
        *,
        resource_pool: ResourcePool | None = None,
        on_result: Callable[[str, dict[str, Any]], None] | None = None,
        final_validator: Callable[[str, LoopResult], FinalDecision] | None = None,
        material_source: Any | None = None,
    ):
        self.store = store
        self.interaction_id = interaction_id
        self.driver = driver
        self.config = store.config
        self.resource_pool = resource_pool or ResourcePool(self.config.max_concurrency)
        self.on_result = on_result
        self.final_validator = final_validator
        self.material_source = material_source
        self._stop = threading.Event()

    def run(self) -> dict[str, Any]:
        futures: dict[Future, str] = {}
        waiting_since: float | None = None
        with ThreadPoolExecutor(max_workers=self.config.max_concurrency, thread_name_prefix="emergent-pi") as pool:
            while not self._stop.is_set():
                if self.material_source is not None:
                    try:
                        for change in self.material_source.poll():
                            self.store.publish_material(self.interaction_id, **change)
                    except Exception as exc:
                        LOG.warning("material source poll failed interaction=%s error=%s", self.interaction_id, exc)
                interaction = self.store.interaction(self.interaction_id)
                if interaction["status"] != "running":
                    break
                while len(futures) < self.config.max_concurrency and self.resource_pool.has_capacity():
                    activation = self.store.claim_next(self.interaction_id)
                    if activation is None:
                        break
                    futures[pool.submit(self._execute, activation)] = activation["run_id"]
                if not futures:
                    current = self.store.interaction(self.interaction_id)
                    if current["status"] != "running":
                        break
                    waiting_since = waiting_since or time.monotonic()
                    idle = time.monotonic() - waiting_since
                    if self.config.idle_timeout_seconds > 0 and idle >= self.config.idle_timeout_seconds:
                        self.store.stop(self.interaction_id, "idle timeout while waiting for external evidence")
                        break
                    self.store.wait_for_change(self.interaction_id, current["revision"], min(1.0, max(0.01, self.config.idle_timeout_seconds - idle)))
                    continue
                waiting_since = None
                done, _ = wait(set(futures), timeout=self.config.poll_seconds, return_when="FIRST_COMPLETED")
                for future in done:
                    run_id = futures.pop(future)
                    try:
                        future.result()
                    except Exception as exc:
                        LOG.error("unexpected run failure run=%s error=%s", run_id, exc)
            if self._stop.is_set():
                self.driver.cancel_all()
                for future in futures:
                    future.result()
                self.store.stop(self.interaction_id)
        self.driver.release_interaction(self.interaction_id)
        return self.store.export_snapshot(self.interaction_id)

    def _execute(self, activation: dict[str, Any]) -> None:
        if not self.resource_pool.acquire(self._stop):
            self.store.fail(activation["run_id"], "cancelled while waiting for a resource slot")
            return
        try:
            context = self.store.context(activation["run_id"])
            context["new_results"] = activation["deliveries"]
            memories = [] if context["fresh_probe"] else self.store.memories(include_inactive=False)[:20]
            result = self.driver.run(activation, context, memories=memories)
            final_accepted = True
            final_feedback = ""
            if result.result.status == "final":
                decision = self._validate_final(result.result)
                if decision.action == FinalAction.RETRY:
                    self.store.fail(
                        activation["run_id"], f"final validation temporarily unavailable: {decision.error}",
                        result.usage, session_id=result.session_id,
                    )
                    return
                final_accepted = decision.action == FinalAction.ACCEPT
                final_feedback = decision.feedback
            outcome = self.store.settle(
                activation["run_id"], result.result, result.usage, session_id=result.session_id,
                can_birth=self.resource_pool.has_capacity_after_release(),
                final_accepted=final_accepted, final_feedback=final_feedback,
            )
            if self.on_result:
                stored_results = self.store.results(self.interaction_id)
                for result_id in outcome.get("result_ids") or ([outcome["result_id"]] if outcome.get("result_id") else []):
                    row = next((item for item in stored_results if item["id"] == result_id), None)
                    if row:
                        try:
                            self.on_result(result_id, row)
                        except Exception as exc:
                            LOG.warning("result observer failed interaction=%s result=%s error=%s", self.interaction_id, result_id, exc)
            for loop in self.store.loops(self.interaction_id):
                if loop["status"] == "stopped":
                    self.driver.release_loop(self.interaction_id, loop["id"])
        except Exception as exc:
            self.store.fail(activation["run_id"], str(exc))
        finally:
            self.resource_pool.release()

    def _validate_final(self, result: LoopResult) -> FinalDecision:
        evidence_problem = self.store.final_evidence_problem(self.interaction_id, result)
        if evidence_problem:
            return FinalDecision.reject(evidence_problem)
        if self.final_validator is None:
            return FinalDecision.accept()
        try:
            return self.final_validator(self.interaction_id, result)
        except Exception as exc:
            return FinalDecision.retry(str(exc))

    def stop(self) -> None:
        self._stop.set()
        self.driver.cancel_all()
