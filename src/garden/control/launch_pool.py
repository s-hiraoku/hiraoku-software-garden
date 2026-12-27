"""Work several planned Issues at the same time in one process (worker-schedule design §7.6).

The plan already keeps overlapping Issues apart. The pool runs the launches in threads, each in
its own Git worktree, and remembers what is running so that the next plan can fill a free slot.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any

from garden.core.process_utils import terminate_children
from garden.control.schedule import IssueRef


@dataclass
class LaunchReport:
    """What launches add to the result of a poll cycle."""

    processed: list[dict[str, Any]] = field(default_factory=list)
    skipped_issues: list[dict[str, Any]] = field(default_factory=list)
    repo_errors: list[dict[str, str]] = field(default_factory=list)


class LaunchPool:
    """Not thread-safe itself: only the polling thread calls it."""

    def __init__(self, *, max_parallel: int, max_parallel_per_garden: int) -> None:
        self._max_parallel = max_parallel
        self._per_garden = max_parallel_per_garden
        self._executor = ThreadPoolExecutor(max_parallel, thread_name_prefix="garden-launch")
        self._futures: dict[IssueRef, Future[LaunchReport]] = {}
        # The expected paths of each launch; None when unknown. A finished launch stays until
        # `collect`, so that a cycle never sees its Issue as neither running nor in a PR.
        self.running: dict[IssueRef, tuple[str, ...] | None] = {}
        self.started = 0

    def __enter__(self) -> LaunchPool:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, *_exc: object) -> None:
        if exc_type is not None:
            # A second stop signal does not reach the agents, which have sessions of their own.
            terminate_children()
        self._executor.shutdown(wait=True)

    @property
    def full(self) -> bool:
        return len(self.running) >= self._max_parallel

    def has_room(self, repo: str) -> bool:
        in_garden = sum(ref.repo == repo for ref in self.running)
        return not self.full and in_garden < self._per_garden

    def start(
        self, ref: IssueRef, paths: tuple[str, ...] | None, launch: Callable[[LaunchReport], Any]
    ) -> None:
        def _run() -> LaunchReport:
            report = LaunchReport()
            try:
                launch(report)
            except Exception as error:  # the other launches go on
                report.repo_errors.append(
                    {"repo": ref.repo, "error": f"issue #{ref.number} launch_failed: {error!r}"}
                )
            return report

        self.running[ref] = paths
        self._futures[ref] = self._executor.submit(_run)
        self.started += 1

    def wait(self, timeout: float | None = None) -> None:
        """Return when a launch has finished, or after `timeout` seconds."""
        wait(self._futures.values(), timeout=timeout, return_when=FIRST_COMPLETED)

    def collect(self) -> LaunchReport:
        """Take the finished launches out of the pool."""
        total = LaunchReport()
        for ref in [ref for ref, future in self._futures.items() if future.done()]:
            report = self._futures.pop(ref).result()
            del self.running[ref]
            total.processed.extend(report.processed)
            total.skipped_issues.extend(report.skipped_issues)
            total.repo_errors.extend(report.repo_errors)
        return total
