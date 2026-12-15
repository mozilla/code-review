# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

import json
from unittest import mock

import pytest
from conftest import MockQueue
from libmozdata.phabricator import UnitResultState

from code_review_bot import IssueType, Level
from code_review_bot.tasks import test as test_tasks
from code_review_bot.tasks.base import LOG_ARTIFACT
from code_review_bot.tasks.test import (
    MAX_FAILURES_PER_TASK,
    intermittent_note,
    parse_errorsummary,
)
from code_review_bot.tools import treeherder

ERRORSUMMARY = "public/test_info/mochitest-plain_errorsummary.log"


def errorsummary(*entries):
    return "\n".join(json.dumps(entry) for entry in entries)


def make_test_task(
    state="failed", task_id="testTaskId", name="test-linux2404-64/opt-mochitest-plain-1"
):
    return test_tasks.TestTask(
        task_id,
        {
            "task": {"metadata": {"name": name}},
            "status": {"taskId": task_id, "state": state, "runs": [{"runId": 0}]},
        },
    )


def lines(failures):
    return {key: failure.lines for key, failure in failures.items()}


def test_parse_errorsummary_unexpected_result():
    failures, harness_errors = parse_errorsummary(
        errorsummary(
            {"action": "test_groups", "groups": ["dom/html/test/mochitest.toml"]},
            {
                "action": "test_result",
                "test": "dom/html/test/test_details.html",
                "subtest": "details opens",
                "group": "dom/html/test/mochitest.toml",
                "status": "FAIL",
                "expected": "PASS",
                "message": "got false, expected true",
                "known_intermittent": [],
            },
            {
                "action": "group_result",
                "group": "dom/html/test/mochitest.toml",
                "status": "ERROR",
            },
        ).splitlines()
    )

    assert lines(failures) == {
        ("test", "dom/html/test/test_details.html"): [
            "TEST-UNEXPECTED-FAIL | dom/html/test/test_details.html | details opens - got false, expected true"
        ]
    }
    assert harness_errors == []


def test_parse_errorsummary_known_intermittent_and_expected():
    failures, _ = parse_errorsummary(
        errorsummary(
            {
                "action": "test_result",
                "test": "a.html",
                "status": "FAIL",
                "expected": "PASS",
                "known_intermittent": ["FAIL"],
            },
            {
                "action": "test_result",
                "test": "b.html",
                "status": "PASS",
                "expected": "PASS",
            },
            {"action": "group_result", "group": "a.toml", "status": "OK"},
        ).splitlines()
    )

    assert failures == {}


def test_parse_errorsummary_crash():
    failures, _ = parse_errorsummary(
        errorsummary(
            {
                "action": "crash",
                "test": "dom/html/test/test_details.html",
                "group": "dom/html/test/mochitest.toml",
                "signature": "mozilla::dom::HTMLDetailsElement::Toggle",
            },
            {
                "action": "group_result",
                "group": "dom/html/test/mochitest.toml",
                "status": "ERROR",
            },
        ).splitlines()
    )

    assert lines(failures) == {
        (
            "crash",
            "dom/html/test/test_details.html",
            "mozilla::dom::HTMLDetailsElement::Toggle",
        ): [
            "PROCESS-CRASH | dom/html/test/test_details.html | mozilla::dom::HTMLDetailsElement::Toggle"
        ]
    }


def test_parse_errorsummary_group_without_failing_test():
    failures, _ = parse_errorsummary(
        errorsummary(
            {"action": "group_result", "group": "a.toml", "status": "ERROR"},
            {"action": "group_result", "group": "b.toml", "status": "SKIP"},
        ).splitlines()
    )

    assert lines(failures) == {
        ("group", "a.toml"): [
            "TEST-UNEXPECTED-ERROR | a.toml | the manifest failed without a failing test, see the log"
        ]
    }


def test_parse_errorsummary_shutdown_failure_and_harness_errors():
    failures, harness_errors = parse_errorsummary(
        errorsummary(
            {"action": "log", "level": "ERROR", "message": "Automation Error: broken"},
            {
                "action": "log",
                "status": "FAIL",
                "test": "a.toml",
                "group": "a.toml",
                "message": "leaked 2 windows",
            },
        ).splitlines()
    )

    assert lines(failures) == {
        ("test", "a.toml"): ["TEST-UNEXPECTED-FAIL | a.toml | leaked 2 windows"]
    }
    assert harness_errors == ["ERROR - Automation Error: broken"]


def test_parse_errorsummary_invalid_lines():
    failures, _ = parse_errorsummary(
        [
            "",
            "not json",
            "[1, 2]",
            json.dumps(
                {
                    "action": "test_result",
                    "test": "a.html",
                    "status": "TIMEOUT",
                    "expected": "PASS",
                }
            ),
            '{"action": "test_result", "test": "trunc',
        ]
    )

    assert lines(failures) == {
        ("test", "a.html"): ["TEST-UNEXPECTED-TIMEOUT | a.html | "]
    }


def test_parse_errorsummaries_invalid_utf8(mock_revision):
    summary = (
        b'{"action": "test_result", "test": "a.html", "status": "FAIL", '
        b'"expected": "PASS", "message": "got \xff"}\n'
    )

    issues = make_test_task().parse_issues({ERRORSUMMARY: summary}, mock_revision)

    assert [issue.error_lines for issue in issues] == [
        ["TEST-UNEXPECTED-FAIL | a.html | got \ufffd"]
    ]


def test_parse_errorsummaries_merges_artifacts(mock_revision):
    def failure(test, message):
        return {
            "action": "test_result",
            "test": test,
            "status": "FAIL",
            "expected": "PASS",
            "message": message,
        }

    artifacts = {
        "public/test_info/a_errorsummary.log": errorsummary(
            failure("a.html", "first"),
            {"action": "log", "level": "ERROR", "message": "harness a"},
        ).encode(),
        "public/test_info/b_errorsummary.log": errorsummary(
            failure("a.html", "second"),
            failure("b.html", "broken"),
            {"action": "log", "level": "ERROR", "message": "harness b"},
        ).encode(),
        "public/test_info/empty_errorsummary.log": None,
    }

    failures, harness_errors = make_test_task().parse_errorsummaries(artifacts)

    assert lines(failures) == {
        ("test", "a.html"): [
            "TEST-UNEXPECTED-FAIL | a.html | first",
            "TEST-UNEXPECTED-FAIL | a.html | second",
        ],
        ("test", "b.html"): ["TEST-UNEXPECTED-FAIL | b.html | broken"],
    }
    assert harness_errors == ["ERROR - harness a", "ERROR - harness b"]


def test_parse_errorsummaries_caps_failures():
    artifacts = {
        f"public/test_info/{i}_errorsummary.log": errorsummary(
            *(
                {
                    "action": "test_result",
                    "test": f"test_{i}_{j}.html",
                    "status": "FAIL",
                    "expected": "PASS",
                }
                for j in range(MAX_FAILURES_PER_TASK)
            )
        ).encode()
        for i in range(2)
    }

    failures, _ = make_test_task().parse_errorsummaries(artifacts)

    assert len(failures) == MAX_FAILURES_PER_TASK


def test_parse_errorsummary_caps_failures():
    failures, _ = parse_errorsummary(
        errorsummary(
            *(
                {
                    "action": "test_result",
                    "test": f"test_{i}.html",
                    "status": "FAIL",
                    "expected": "PASS",
                }
                for i in range(MAX_FAILURES_PER_TASK + 5)
            )
        ).splitlines()
    )

    assert len(failures) == MAX_FAILURES_PER_TASK


@pytest.mark.parametrize("state", ["completed", "exception", "running"])
def test_parse_issues_without_failure(mock_revision, state):
    assert make_test_task(state).parse_issues({}, mock_revision) == []


def test_parse_issues_from_errorsummary(mock_revision):
    task = make_test_task()
    artifacts = {
        ERRORSUMMARY: errorsummary(
            {
                "action": "test_result",
                "test": "a.html",
                "status": "FAIL",
                "expected": "PASS",
                "message": "broken",
            },
            {"action": "crash", "test": "b.html", "signature": "Crash"},
        ).encode(),
        LOG_ARTIFACT: iter(
            [b"TEST-UNEXPECTED-FAIL | ignored | when errorsummary is there"]
        ),
    }

    issues = task.parse_issues(artifacts, mock_revision)

    assert [(issue.key, issue.test, issue.error_lines) for issue in issues] == [
        (("test", "a.html"), "a.html", ["TEST-UNEXPECTED-FAIL | a.html | broken"]),
        (("crash", "b.html", "Crash"), "b.html", ["PROCESS-CRASH | b.html | Crash"]),
    ]
    for issue in issues:
        assert isinstance(issue, test_tasks.TestIssue)
        assert issue.type_ == IssueType.BuildTest
        assert issue.level == Level.Warning
        assert issue.is_publishable()
        assert not issue.is_build_error()
        assert issue.is_test_failure()
        assert issue.tasks == [task]


def test_parse_issues_falls_back_to_log(mock_revision):
    task = make_test_task()
    artifacts = {
        ERRORSUMMARY: errorsummary(
            {"action": "log", "level": "ERROR", "message": "harness broke"}
        ).encode(),
        LOG_ARTIFACT: iter(
            [
                b"[taskcluster 2026-12-08T10:00:00.000Z] Worker Type settings:",
                b"[task 2026-12-08T10:00:01.000Z] 10:00:01     INFO - TEST-INFO | fine",
                b"[task 2026-12-08T10:00:02.000Z] 10:00:02     INFO - Automation Error: mozprocess timed out",
            ]
        ),
    }

    issues = task.parse_issues(artifacts, mock_revision)

    assert len(issues) == 1
    assert issues[0].key == ("task", "test-linux2404-64/opt-mochitest-plain-1")
    assert issues[0].test is None
    assert issues[0].display_name == "test-linux2404-64/opt-mochitest-plain-1"
    assert issues[0].error_lines == ["Automation Error: mozprocess timed out"]


def test_parse_issues_falls_back_to_harness_errors(mock_revision):
    artifacts = {
        ERRORSUMMARY: errorsummary(
            {"action": "log", "level": "CRITICAL", "message": "harness broke"}
        ).encode(),
    }

    issues = make_test_task().parse_issues(artifacts, mock_revision)

    assert [issue.error_lines for issue in issues] == [["CRITICAL - harness broke"]]


def test_parse_issues_without_artifacts(mock_revision):
    issues = make_test_task().parse_issues(None, mock_revision)

    assert len(issues) == 1
    assert issues[0].error_lines == []


def configure_queue(artifacts, state="failed"):
    queue = MockQueue()
    queue.configure(
        {
            "testTaskId": {
                "name": "test-linux2404-64/opt-mochitest-plain-1",
                "state": state,
                "artifacts": artifacts,
            }
        }
    )
    return queue


def test_load_artifacts():
    summary = errorsummary(
        {
            "action": "test_result",
            "test": "a.html",
            "status": "FAIL",
            "expected": "PASS",
        }
    )
    queue = configure_queue(
        {
            ERRORSUMMARY: summary,
            "public/test_info/other.txt": "ignored",
            LOG_ARTIFACT: "TEST-UNEXPECTED-FAIL | a.html | broken",
        }
    )

    artifacts = make_test_task().load_artifacts(queue)

    assert sorted(artifacts) == [LOG_ARTIFACT, ERRORSUMMARY]
    assert artifacts[ERRORSUMMARY] == summary.encode()
    assert list(artifacts[LOG_ARTIFACT]) == [b"TEST-UNEXPECTED-FAIL | a.html | broken"]


def test_load_artifacts_download_error():
    queue = configure_queue({ERRORSUMMARY: "", LOG_ARTIFACT: ""})
    queue.session = mock.Mock()
    queue.session.get.side_effect = Exception("connection reset")

    assert make_test_task().load_artifacts(queue) == {}


def test_load_artifacts_paginated():
    queue = configure_queue({})
    pages = [
        {"artifacts": [{"name": "a_errorsummary.log"}], "continuationToken": "next"},
        {"artifacts": [{"name": "b_errorsummary.log"}]},
    ]
    calls = []

    def list_artifacts(task_id, run_id, query=None):
        calls.append(query)
        return pages[len(calls) - 1]

    queue.listArtifacts = list_artifacts

    assert make_test_task().list_errorsummary_artifacts(queue) == [
        "a_errorsummary.log",
        "b_errorsummary.log",
    ]
    assert calls == [None, {"continuationToken": "next"}]


def test_load_artifacts_listing_failure():
    queue = configure_queue({LOG_ARTIFACT: "Automation Error: broken"})

    def list_artifacts(task_id, run_id, query=None):
        raise Exception("listing failed")

    queue.listArtifacts = list_artifacts

    artifacts = make_test_task().load_artifacts(queue)

    assert list(artifacts) == [LOG_ARTIFACT]


@pytest.mark.parametrize("state", ["completed", "exception"])
def test_load_artifacts_skipped(state):
    assert make_test_task(state).load_artifacts(configure_queue({}, state)) is None


def test_intermittent_note(mock_revision):
    mock_revision.repository_try_name = "try"
    mock_revision.head_changeset = "deadbeef"

    assert intermittent_note(mock_revision) == (
        "Test failures may be intermittent, or already happen without this patch: "
        "check [Treeherder](https://treeherder.mozilla.org/#/jobs?repo=try&revision=deadbeef) "
        "for known intermittent failures before investigating them."
    )

    mock_revision.repository_try_name = None
    assert "check Treeherder for known" in intermittent_note(mock_revision)


def test_task_url(mock_revision):
    task = make_test_task(
        task_id="linuxId", name="test-linux2404-64/opt-mochitest-plain-1"
    )
    mock_revision.repository_try_name = "try"
    mock_revision.head_changeset = "deadbeef"
    assert test_tasks.task_url(mock_revision, task) == treeherder.get_job_url(
        "try", "deadbeef", "linuxId", 0
    )
    mock_revision.repository_try_name = None
    assert (
        test_tasks.task_url(mock_revision, task)
        == "https://firefox-ci-tc.services.mozilla.com/tasks/linuxId"
    )


def test_rendering(mock_revision):
    mock_revision.repository_try_name = "try"
    mock_revision.head_changeset = "deadbeef"
    linux = make_test_task(
        task_id="linuxId", name="test-linux2404-64/opt-mochitest-plain-1"
    )
    windows = make_test_task(
        task_id="windowsId", name="test-windows11-64-25h2/opt-mochitest-plain-1"
    )
    issue = test_tasks.TestIssue(
        windows,
        mock_revision,
        ("test", "a.html"),
        "a.html",
        ["TEST-UNEXPECTED-FAIL | a.html | broken"],
    )
    issue.add_task(linux)
    issue.add_task(linux)

    assert issue.display_name == "a.html"
    assert issue.message == "test failed: a.html"
    assert issue.as_text() == "test failed: a.html"
    windows_url = treeherder.get_job_url("try", "deadbeef", "windowsId", 0)
    tasks = (
        "2 tasks, including "
        f"[test-windows11-64-25h2/opt-mochitest-plain-1]({windows_url}) "
        "([log link](https://firefox-ci-tc.services.mozilla.com/api/queue/v1/task/windowsId/runs/0/artifacts/public/logs/live_backing.log))"
    )
    assert issue.as_error() == f"* `a.html` failed on {tasks}"
    assert issue.as_error_details() == (
        "\n```\nTEST-UNEXPECTED-FAIL | a.html | broken\n```\n"
    )
    assert issue.as_markdown() == (
        "\n## test failure\n\n- **test**: a.html\n"
        "- **tasks**: test-linux2404-64/opt-mochitest-plain-1, test-windows11-64-25h2/opt-mochitest-plain-1\n"
        "\n```\ntest failed: a.html\n```\n"
    )

    unit = issue.as_phabricator_issue()
    assert unit["name"] == "a.html"
    assert unit["result"] == UnitResultState.Fail.value
    assert unit["namespace"] == "code-review"
    assert unit["format"] == "remarkup"
    assert unit["details"] == (
        "Code review bot found a **test failure**. "
        f"{intermittent_note(mock_revision)}\n"
        f"* `a.html` failed on {tasks}"
        "\n```\nTEST-UNEXPECTED-FAIL | a.html | broken\n```\n"
    )

    as_dict = issue.as_dict()
    assert as_dict["test"] == "a.html"
    assert as_dict["task_ids"] == ["linuxId", "windowsId"]
    assert as_dict["error_lines"] == ["TEST-UNEXPECTED-FAIL | a.html | broken"]
    assert as_dict["level"] == "warning"
    assert as_dict["hash"] == f"{mock_revision}-a.html"

    task_issue = test_tasks.TestIssue(linux, mock_revision, ("task", linux.name))
    assert task_issue.display_name == linux.name
    assert task_issue.message == f"test task failed: {linux.name}"
    assert task_issue.as_error() == (
        f"* [test-linux2404-64/opt-mochitest-plain-1]({treeherder.get_job_url('try', 'deadbeef', 'linuxId', 0)}) "
        "([log link](https://firefox-ci-tc.services.mozilla.com/api/queue/v1/task/linuxId/runs/0/artifacts/public/logs/live_backing.log))"
    )
    assert task_issue.as_error_details() == ""
