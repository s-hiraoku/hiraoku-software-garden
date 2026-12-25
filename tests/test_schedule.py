"""Tests for the deterministic worker execution plan (worker-schedule design §5)."""

from __future__ import annotations

import random
import unittest

from garden.control.schedule import (
    IssueRef,
    OpenPullRequest,
    ScheduleCandidate,
    ScheduleSettings,
    build_schedule,
)


def ref(number: int, repo: str = "g1") -> IssueRef:
    return IssueRef(repo, number)


def candidate(
    number: int,
    *,
    repo: str = "g1",
    paths: tuple[str, ...] | None = None,
    deps: tuple[IssueRef, ...] = (),
    rank: int = 2,
    unknown: bool = False,
) -> ScheduleCandidate:
    if paths is None and not unknown:
        paths = (f"src/file{number}.py",)
    return ScheduleCandidate(
        ref=IssueRef(repo, number),
        created_at=f"2026-12-01T00:00:{number:02d}Z",
        priority_rank=rank,
        depends_on=deps,
        paths=paths,
    )


def settings(**kwargs: object) -> ScheduleSettings:
    return ScheduleSettings(**{"max_issues_per_run": 10, **kwargs})  # type: ignore[arg-type]


def lanes(plan) -> list[tuple[str, tuple[int, ...]]]:
    return [(lane.id, lane.issues) for lane in plan.lanes]


def reasons(plan) -> dict[IssueRef, tuple[str, ...]]:
    return {w.ref: w.reasons for w in plan.waiting}


class DependencyTests(unittest.TestCase):
    def test_waits_until_dependency_is_completed(self) -> None:
        items = [candidate(1, deps=(ref(9), ref(5, "other")))]
        for states in ({}, {ref(9): False, ref(5, "other"): False}):
            plan = build_schedule(items, completed_dependencies=states, settings=settings())
            self.assertEqual(
                reasons(plan)[ref(1)],
                ("waiting_dependency:#9", "waiting_dependency:other#5"),
            )
            self.assertIn("dependency_not_in_candidates:g1#1:#9", plan.warnings)
        done = build_schedule(
            items,
            completed_dependencies={ref(9): True, ref(5, "other"): True},
            settings=settings(),
        )
        self.assertEqual(lanes(done), [("g1-1", (1,))])
        self.assertEqual(done.warnings, ())

    def test_dependency_that_is_a_candidate_is_waited_for(self) -> None:
        plan = build_schedule(
            [candidate(1), candidate(2, deps=(ref(1),))], settings=settings()
        )
        self.assertEqual(lanes(plan), [("g1-1", (1,))])
        self.assertEqual(reasons(plan)[ref(2)], ("waiting_dependency:#1",))

    def test_cycle_removes_only_members_and_their_waiters(self) -> None:
        plan = build_schedule(
            [
                candidate(1, deps=(ref(2),)),
                candidate(2, deps=(ref(1),)),
                candidate(3, deps=(ref(2),)),
                candidate(4, deps=(ref(3),)),
                candidate(5),
            ],
            settings=settings(),
        )
        self.assertEqual(lanes(plan), [("g1-1", (5,))])
        got = reasons(plan)
        self.assertEqual(got[ref(1)], ("dependency_cycle:#1,#2",))
        self.assertEqual(got[ref(2)], ("dependency_cycle:#1,#2",))
        self.assertEqual(
            got[ref(3)], ("dependency_cycle:#1,#2", "waiting_dependency:#2")
        )
        self.assertEqual(
            got[ref(4)], ("dependency_cycle:#1,#2", "waiting_dependency:#3")
        )
        self.assertNotIn(ref(5), got)

    def test_issue_behind_two_cycles_names_each_once_in_order(self) -> None:
        plan = build_schedule(
            [
                candidate(1, deps=(ref(4), ref(2))),
                candidate(2, deps=(ref(3),)),
                candidate(3, deps=(ref(2),)),
                candidate(4, deps=(ref(5),)),
                candidate(5, deps=(ref(4),)),
            ],
            settings=settings(),
        )
        self.assertEqual(
            reasons(plan)[ref(1)][:2],
            ("dependency_cycle:#2,#3", "dependency_cycle:#4,#5"),
        )


class OverlapTests(unittest.TestCase):
    def assert_overlap(self, left: ScheduleCandidate, right: ScheduleCandidate) -> None:
        plan = build_schedule([left, right], settings=settings())
        self.assertEqual(reasons(plan), {right.ref: (f"overlaps_selected:#{left.ref.number}",)})

    def test_same_file_directory_and_unknown_scope_overlap(self) -> None:
        self.assert_overlap(candidate(1, paths=("a.py",)), candidate(2, paths=("a.py",)))
        self.assert_overlap(
            candidate(1, paths=("docs/",)), candidate(2, paths=("docs/guides/x.md",))
        )
        self.assert_overlap(
            candidate(1, paths=("docs/guides/x.md",)), candidate(2, paths=("docs/",))
        )
        self.assert_overlap(candidate(1), candidate(2, unknown=True))
        self.assert_overlap(candidate(1, unknown=True), candidate(2))
        self.assert_overlap(candidate(1), candidate(2, paths=()))

    def test_similar_prefix_and_other_gardens_do_not_overlap(self) -> None:
        plan = build_schedule(
            [candidate(1, paths=("src/app",)), candidate(2, paths=("src/app.py",))],
            settings=settings(),
        )
        self.assertEqual(plan.waiting, ())
        plan = build_schedule(
            [candidate(1, unknown=True), candidate(2, repo="g2", unknown=True)],
            open_prs=[OpenPullRequest("g3", 7, None, by_worker=True)],
            settings=settings(),
        )
        self.assertEqual(plan.waiting, ())

    def test_overlap_ignore(self) -> None:
        plan = build_schedule(
            [
                candidate(1, paths=("CHANGELOG.md", "a.py")),
                candidate(2, paths=("CHANGELOG.md", "b.py")),
            ],
            settings=settings(overlap_ignore=("CHANGELOG.md",)),
        )
        self.assertEqual(plan.waiting, ())

    def test_worker_pr_blocks_and_other_pr_only_warns(self) -> None:
        items = [candidate(1, paths=("a.py",))]
        plan = build_schedule(
            items,
            open_prs=[OpenPullRequest("g1", 20, ("a.py",), by_worker=True)],
            settings=settings(),
        )
        self.assertEqual(reasons(plan)[ref(1)], ("waiting_merge:#20",))
        plan = build_schedule(
            items,
            open_prs=[OpenPullRequest("g1", 21, ("a.py",), by_worker=False)],
            settings=settings(),
        )
        self.assertEqual(lanes(plan), [("g1-1", (1,))])
        self.assertEqual(plan.warnings, ("overlaps_external_pr:g1#1:#21",))

    def test_outside_allowed_paths_only_warns(self) -> None:
        plan = build_schedule(
            [candidate(1, paths=("src/a.py", "ci/x.yml"))],
            allowed_paths={"g1": ("src/**",)},
            settings=settings(),
        )
        self.assertEqual(lanes(plan), [("g1-1", (1,))])
        self.assertEqual(plan.warnings, ("outside_allowed_paths:g1#1:ci/x.yml",))


class OrderTests(unittest.TestCase):
    def test_dependency_inherits_priority_transitively(self) -> None:
        plan = build_schedule(
            [
                candidate(1, rank=1),
                candidate(2),
                candidate(3, deps=(ref(2),)),
                candidate(4, deps=(ref(3),), rank=0),
            ],
            settings=settings(max_issues_per_run=1),
        )
        self.assertEqual(lanes(plan), [("g1-1", (2,))])
        self.assertEqual(reasons(plan)[ref(1)], ("run_limit",))

    def test_more_waiters_then_older_first_and_deferred_last(self) -> None:
        items = [candidate(1), candidate(2), candidate(3, deps=(ref(2),))]
        plan = build_schedule(items, settings=settings())
        self.assertEqual(lanes(plan), [("g1-1", (2, 1))])
        plan = build_schedule(items, deferred=[ref(2)], settings=settings())
        self.assertEqual(lanes(plan), [("g1-1", (1, 2))])

    def test_run_and_daily_limits(self) -> None:
        items = [candidate(1), candidate(2)]
        plan = build_schedule(items, remaining_runs=1, settings=settings())
        self.assertEqual(reasons(plan), {ref(2): ("daily_limit",)})
        plan = build_schedule(items, remaining_runs=0, settings=settings())
        self.assertEqual(plan.lanes, ())


class LaneTests(unittest.TestCase):
    def design_example(self) -> list[ScheduleCandidate]:
        return [
            candidate(1, paths=("src/a.py",)),  # A
            candidate(2, paths=("src/a.py",)),  # B
            candidate(3, paths=("src/c.py",)),  # C
            candidate(4, repo="g2"),  # D
        ]

    def test_design_example(self) -> None:
        a, b, c, d = self.design_example()
        first = build_schedule([a, b, c, d], settings=settings())
        self.assertEqual(lanes(first), [("g1-1", (1, 3)), ("g2-1", (4,))])
        self.assertEqual(reasons(first), {ref(2): ("overlaps_selected:#1",)})
        # A's PR is merged: A is gone, C and D have their own PRs.
        after = build_schedule([b], settings=settings())
        self.assertEqual(lanes(after), [("g1-1", (2,))])

    def test_round_robin_and_pr_care_only_lane(self) -> None:
        plan = build_schedule(
            [candidate(1), candidate(2), candidate(3)],
            pr_care_repos=["g1", "g2"],
            settings=settings(max_parallel_per_garden=2),
        )
        self.assertEqual(
            lanes(plan), [("g1-1", (1, 3)), ("g1-2", (2,)), ("g2-1", ())]
        )

    def test_garden_uses_as_many_lanes_as_it_has_issues_up_to_the_limit(self) -> None:
        for count, expected in (
            (2, [("g1-1", (1,)), ("g1-2", (2,))]),
            (4, [("g1-1", (1, 4)), ("g1-2", (2,)), ("g1-3", (3,))]),
        ):
            with self.subTest(count=count):
                plan = build_schedule(
                    [candidate(n) for n in range(1, count + 1)],
                    settings=settings(max_parallel_per_garden=3),
                )
                self.assertEqual(lanes(plan), expected)

    def test_input_order_does_not_change_the_plan(self) -> None:
        items = self.design_example() + [
            candidate(5, deps=(ref(6),)),
            candidate(6, deps=(ref(5),)),
            candidate(7, deps=(ref(9), ref(8)), unknown=True),
        ]
        prs = [
            OpenPullRequest("g1", 20, ("src/c.py",), by_worker=True),
            OpenPullRequest("g2", 21, ("x.py",), by_worker=False),
        ]
        expected = build_schedule(
            items, open_prs=prs, pr_care_repos=["g3", "g2"], settings=settings()
        ).to_dict()
        rng = random.Random(0)
        for _ in range(20):
            shuffled = [
                ScheduleCandidate(
                    c.ref,
                    c.created_at,
                    c.priority_rank,
                    tuple(rng.sample(c.depends_on, len(c.depends_on))),
                    c.paths,
                )
                for c in rng.sample(items, len(items))
            ]
            got = build_schedule(
                shuffled,
                open_prs=rng.sample(prs, len(prs)),
                pr_care_repos=["g2", "g3"],
                settings=settings(),
            )
            self.assertEqual(got.to_dict(), expected)

    def test_rejects_invalid_input(self) -> None:
        with self.assertRaises(ValueError):
            build_schedule([candidate(1), candidate(1)])
        with self.assertRaises(ValueError):
            ScheduleSettings(max_issues_per_run=True)


if __name__ == "__main__":
    unittest.main()
