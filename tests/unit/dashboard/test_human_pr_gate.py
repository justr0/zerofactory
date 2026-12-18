"""Exercise both the card stage and its status label without test dependencies."""

import json
import unittest

from dashboard.pipeline_status import PR_OBSERVATION_TTL, project
from dispatcher.pipeline_observation import digest
from paths import derive_task_stage


class HumanPrGateTest(unittest.TestCase):
    now = 100
    pr_url = "https://github.com/example/repo/pull/1"
    private_reason = "private operator notes"

    def task(self, metadata, **overrides):
        task = dict(
            id="gate",
            status="blocked",
            assignee="human",
            pr_url=self.pr_url,
            blocked_reason=self.private_reason,
            metadata=metadata,
        )
        task.update(overrides)
        task["stage"] = derive_task_stage(
            task["status"], task["assignee"], task["pr_url"], task["metadata"]
        )
        return task

    def approval_observation(self, task):
        return json.dumps(
            dict(
                version=1,
                park=digest(task),
                observed=self.now,
                node="PR_example",
                head="a" * 40,
                result="manual",
            )
        )

    def test_linked_human_holds_are_not_merge_ready(self):
        old_approval = self.task({"blocked_reason_type": "approved"})
        stale_observation = self.approval_observation(old_approval)
        for name, metadata, observation, reason in (
            ("ordinary", {}, None, None),
            ("stale", {"automerge_queued": True}, stale_observation, None),
            (
                "explicit",
                {"blocked_reason_type": "human-gate"},
                stale_observation,
                "This task is parked for human attention.",
            ),
            (
                "operator hold",
                {"blocked_reason_type": "approved", "operator_pr_hold": True},
                stale_observation,
                "This task is parked for human attention.",
            ),
        ):
            with self.subTest(name=name):
                task = self.task(metadata)
                self.assertEqual(task["stage"], "blocked")
                badge = project(task, self.now, pr_details=observation)
                self.assertEqual(badge["label"], "Human action required")
                self.assertEqual(badge["next_action"], "Inspect the task activity.")
                self.assertEqual(badge["reason"], reason)
                self.assertNotIn(self.private_reason, json.dumps(badge))

    def test_approved_gate_requires_a_fresh_matching_observation(self):
        task = self.task({"blocked_reason_type": "approved"})
        self.assertEqual(task["stage"], "awaiting_merge")
        observation = self.approval_observation(task)
        fresh = project(task, self.now, pr_details=observation)
        self.assertEqual(fresh["label"], "Waiting for Merge")
        self.assertEqual(fresh["valid_until"], self.now + PR_OBSERVATION_TTL)

        relinked = self.task(task["metadata"], pr_url=self.pr_url[:-1] + "2")
        for parked, now, details in (
            (task, self.now, None),
            (task, self.now + PR_OBSERVATION_TTL, observation),
            (relinked, self.now, observation),
        ):
            with self.subTest(pr_url=parked["pr_url"], now=now, details=bool(details)):
                badge = project(parked, now, pr_details=details)
                self.assertEqual(badge["label"], "Check PR")
                self.assertIsNone(badge["valid_until"])

    def test_generic_gate_does_not_hide_dependencies_or_unconfirmed_stop(self):
        waiting = self.task({}, blocking_parent_count=1)
        badge = project(waiting, self.now)
        self.assertEqual(badge["label"], "Waiting on dependencies")
        stopping = self.task(
            {"pending_worker_transition": {}}, blocking_parent_count=1
        )
        badge = project(stopping, self.now)
        self.assertEqual(
            badge["reason"], "The worker stop or transition is unconfirmed."
        )
