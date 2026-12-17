# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

import base64
import json
from datetime import datetime
from unittest import mock
from urllib.parse import unquote_plus

import pytest
import responses
from libmozdata.phabricator import BuildState, ConduitError, UnitResultState
from structlog.testing import capture_logs
from taskcluster.exceptions import TaskclusterRestFailure

from code_review_bot import Level
from code_review_bot.analysis import AnalysisMode
from code_review_bot.config import Settings, TaskCluster
from code_review_bot.revisions import PhabricatorRevision
from code_review_bot.tasks import test as test_tasks
from code_review_bot.tasks.build import BuildIssue, BuildTask
from code_review_bot.tasks.clang_format import ClangFormatIssue, ClangFormatTask
from code_review_bot.tasks.clang_tidy import ClangTidyTask
from code_review_bot.tasks.clang_tidy_external import ExternalTidyTask
from code_review_bot.tasks.coverage import CoverageIssue, ZeroCoverageTask
from code_review_bot.tasks.docupload import DocUploadTask
from code_review_bot.tasks.lint import MozLintIssue, MozLintTask
from code_review_bot.tasks.tgdiff import TaskGraphDiffTask


@pytest.mark.parametrize(
    "task_name, result, on_autoland",
    [
        ("source-test-clang-tidy", ClangTidyTask, False),
        ("source-test-clang-tidy", ClangTidyTask, True),
        ("source-test-clang-external", ExternalTidyTask, False),
        ("source-test-clang-external", ExternalTidyTask, True),
        ("source-test-mozlint-eslint", MozLintTask, False),
        ("source-test-mozlint-eslint", MozLintTask, True),
        ("source-test-mozlint-whatever", MozLintTask, False),
        ("source-test-mozlint-whatever", MozLintTask, True),
        ("source-test-clang-format", ClangFormatTask, False),
        ("source-test-clang-format", ClangFormatTask, True),
        ("source-test-doc-upload", DocUploadTask, False),
        ("source-test-doc-upload", DocUploadTask, True),
        ("source-test-taskgraph-diff", TaskGraphDiffTask, False),
        ("source-test-taskgraph-diff", TaskGraphDiffTask, True),
        ("source-test-unsupported", None, False),
        ("source-test-unsupported", None, True),
        ("build-linux64/opt", BuildTask, False),
        ("build-linux64/opt", BuildTask, True),
        ("build-docker-image-debian12-base", None, False),
        ("build-docker-image-debian12-base", None, True),
        ("test-linux2404-64/opt-mochitest-plain-1", test_tasks.TestTask, False),
        ("test-linux2404-64/opt-mochitest-plain-1", test_tasks.TestTask, True),
    ],
)
def test_build_task(
    task_name, result, on_autoland, mock_config, mock_workflow, monkeypatch
):
    """
    Test the build_task method with different task payloads
    """
    # Setup autoland id
    monkeypatch.setattr(
        mock_config,
        "autoland_task_id",
        "someTaskId" if on_autoland else None,
        raising=False,
    )
    monkeypatch.setattr(
        mock_config,
        "autoland_group_id",
        "someGroupId" if on_autoland else None,
        raising=False,
    )

    task_status = {
        "task": {"metadata": {"name": task_name}},
        "status": {"taskId": "someTaskId"},
    }

    # Check exceptions thrown
    if result is Exception:
        with pytest.raises(Exception) as e:
            mock_workflow.build_task(task_status)
        assert str(e.value) == f"Unsupported task {task_name}"
        return

    # Normal cases
    task = mock_workflow.build_task(task_status)
    if result is None:
        assert task is None
    else:
        assert isinstance(task, result)


def test_find_issues_doc_upload_both_issues_and_notice(mock_workflow, mock_revision):
    """
    A source-test-doc-upload task both reports issues found in its
    code-review issues.json artifact, and builds a documentation preview
    notice from its doc artifacts (DocUploadTask now supports both, see #3488).
    """
    mock_revision.files = ["docs/folderA/index.rst"]

    mock_workflow.setup_mock_tasks(
        {
            "remoteTryTask": {
                "dependencies": ["doc-upload-task"],
                "name": "code-review-issues",
            },
            "doc-upload-task": {
                "name": "source-test-doc-upload",
                "artifacts": {
                    "public/code-review/issues.json": {
                        "docs/folderA/index.rst": [
                            {
                                "path": "docs/folderA/index.rst",
                                "line": 1,
                                "column": 1,
                                "level": "warning",
                                "check": "some-check",
                                "message": "A doc issue",
                            }
                        ]
                    },
                    "public/firefox-source-docs-url.txt": "http://firefox-test-docs.mozilla.org/index.html",
                    "public/trees.json": {"section1": "docs/folderA"},
                },
            },
        }
    )
    issues, task_failures, notices, reviewers = mock_workflow.find_issues(
        mock_revision,
        mock_workflow.ending_task_dependencies(
            mock_workflow.load_task_group("remoteTryGroup"), "code-review-issues"
        ),
    )

    assert len(issues) == 1
    assert issues[0].message == "A doc issue"
    assert task_failures == []
    assert len(notices) == 1
    assert "docs/folderA/index.rst" in notices[0]


def test_find_issues_doc_upload_failure_reported_once(mock_workflow, mock_revision):
    """
    A failed source-test-doc-upload task with no parsed issues or patches
    must only be reported once as a task failure, even though DocUploadTask
    exercises both the AnalysisTask and NoticeTask dispatch branches.
    """
    mock_revision.files = []

    mock_workflow.setup_mock_tasks(
        {
            "remoteTryTask": {
                "dependencies": ["doc-upload-task"],
                "name": "code-review-issues",
            },
            "doc-upload-task": {
                "name": "source-test-doc-upload",
                "state": "failed",
                "artifacts": {},
            },
        }
    )
    issues, task_failures, notices, reviewers = mock_workflow.find_issues(
        mock_revision,
        mock_workflow.ending_task_dependencies(
            mock_workflow.load_task_group("remoteTryGroup"), "code-review-issues"
        ),
    )

    assert issues == []
    assert notices == []
    assert len(task_failures) == 1


def test_find_issues_exception(mock_workflow, mock_revision):
    mock_workflow.zero_coverage_enabled = False
    mock_workflow.task_failures_ignored = ["source-test-mozlint-ignored"]
    mock_workflow.setup_mock_tasks(
        {
            "remoteTryTask": {
                "dependencies": ["exception", "canceled", "ignored"],
                "name": "code-review-issues",
            },
            "exception": {"name": "source-test-mozlint-eslint", "state": "exception"},
            "canceled": {"name": "source-test-mozlint-flake8", "state": "exception"},
            "ignored": {"name": "source-test-mozlint-ignored", "state": "exception"},
        }
    )
    mock_workflow.queue_service._status["canceled"]["status"]["runs"][0][
        "reasonResolved"
    ] = "canceled"

    with mock.patch.object(MozLintTask, "load_artifacts") as load_artifacts:
        issues, task_failures, _, _ = mock_workflow.find_issues(
            mock_revision,
            mock_workflow.ending_task_dependencies(
                mock_workflow.load_task_group("remoteTryGroup"), "code-review-issues"
            ),
        )

    assert issues == []
    assert [task.id for task in task_failures] == ["exception"]
    load_artifacts.assert_not_called()


def test_find_issues_skips_running_tasks(mock_workflow, mock_revision):
    mock_workflow.zero_coverage_enabled = False
    mock_workflow.setup_mock_tasks(
        {
            "remoteTryTask": {
                "dependencies": ["running"],
                "name": "code-review-issues",
            },
            "running": {"name": "source-test-mozlint-eslint", "state": "running"},
        }
    )

    with mock.patch.object(MozLintTask, "load_artifacts") as load_artifacts:
        issues, task_failures, _, _ = mock_workflow.find_issues(
            mock_revision,
            mock_workflow.ending_task_dependencies(
                mock_workflow.load_task_group("remoteTryGroup"), "code-review-issues"
            ),
        )

    assert issues == []
    assert task_failures == []
    load_artifacts.assert_not_called()


def with_build_test_ending(tasks, dependencies=None):
    return {
        **tasks,
        "build-test-ending": {
            "name": "code-review-build-test-issues",
            "dependencies": list(tasks) if dependencies is None else dependencies,
        },
    }


def find_build_test_issues(workflow, revision):
    return workflow.find_build_test_issues(
        revision,
        workflow.ending_task_dependencies(
            workflow.load_task_group("remoteTryGroup"),
            "code-review-build-test-issues",
        ),
    )


def test_find_build_test_issues(mock_workflow, mock_revision):
    mock_workflow.setup_mock_tasks(
        with_build_test_ending(
            {
                "failed-build": {
                    "name": "build-linux64/opt",
                    "state": "failed",
                    "artifacts": {
                        "public/logs/live_backing.log": "\n".join(
                            [
                                "[taskcluster 2026-10-14T13:02:11.310Z] Worker Type settings:",
                                "[task 2026-10-14T13:10:45.004Z] 13:10:45     INFO -  foo.cpp:18:1: error: broken",
                                "[task 2026-10-14T13:10:46.004Z] 13:10:46     INFO -  compiling bar.cpp",
                            ]
                        )
                    },
                },
                "passed-build": {"name": "build-win64/debug", "state": "completed"},
                "docker-image": {
                    "name": "build-docker-image-debian12-base",
                    "state": "failed",
                },
                "lint": {"name": "source-test-unsupported", "state": "failed"},
            }
        )
    )

    issues, _, notices, reviewers = find_build_test_issues(mock_workflow, mock_revision)

    assert len(issues) == 1
    assert isinstance(issues[0], BuildIssue)
    assert issues[0].task_id == "failed-build"
    assert issues[0].revision is mock_revision
    assert issues[0].error_lines == ["foo.cpp:18:1: error: broken"]
    assert notices == []
    assert reviewers == []


def test_find_build_test_issues_task_error(mock_workflow, mock_revision):
    mock_workflow.setup_mock_tasks(
        with_build_test_ending(
            {
                "failed-build": {"name": "build-linux64/opt", "state": "failed"},
                "mozlint": {"name": "source-test-mozlint-eslint", "state": "failed"},
            }
        )
    )

    with mock.patch.object(
        MozLintTask, "parse_issues", side_effect=Exception("broken artifact")
    ):
        with pytest.raises(Exception, match="broken artifact"):
            find_build_test_issues(mock_workflow, mock_revision)


def test_find_build_test_issues_skips_running_tasks(mock_workflow, mock_revision):
    mock_workflow.setup_mock_tasks(
        with_build_test_ending(
            {"running-build": {"name": "build-linux64/opt", "state": "running"}}
        )
    )

    with mock.patch.object(BuildTask, "load_artifacts") as load_artifacts:
        issues, task_failures, _, _ = find_build_test_issues(
            mock_workflow, mock_revision
        )

    assert issues == []
    assert task_failures == []
    load_artifacts.assert_not_called()


def test_find_build_test_issues_exception(mock_workflow, mock_revision):
    mock_workflow.task_failures_ignored = ["build-linux64/debug"]
    mock_workflow.setup_mock_tasks(
        with_build_test_ending(
            {
                "exception-build": {"name": "build-linux64/opt", "state": "exception"},
                "canceled-build": {"name": "build-win64/debug", "state": "exception"},
                "ignored-build": {"name": "build-linux64/debug", "state": "exception"},
            }
        )
    )
    mock_workflow.queue_service._status["canceled-build"]["status"]["runs"][0][
        "reasonResolved"
    ] = "canceled"

    issues, task_failures, _, _ = find_build_test_issues(mock_workflow, mock_revision)

    assert issues == []
    assert [task.id for task in task_failures] == ["exception-build"]


def test_find_build_test_issues_tests(mock_workflow, mock_revision):
    def errorsummary(*tests):
        return "\n".join(
            json.dumps(
                {
                    "action": "test_result",
                    "test": test,
                    "status": "FAIL",
                    "expected": "PASS",
                    "message": "broken",
                }
            )
            for test in tests
        )

    errorsummary_name = "public/test_info/mochitest-plain_errorsummary.log"
    mock_workflow.setup_mock_tasks(
        with_build_test_ending(
            {
                "linux-build": {
                    "name": "build-linux64/opt",
                    "state": "failed",
                },
                "linux-test": {
                    "name": "test-linux2404-64/opt-mochitest-plain-1",
                    "state": "failed",
                    "artifacts": {errorsummary_name: errorsummary("a.html", "b.html")},
                },
                "windows-test": {
                    "name": "test-windows11-64-25h2/opt-mochitest-plain-1",
                    "state": "failed",
                    "artifacts": {errorsummary_name: errorsummary("a.html")},
                },
                "android-test": {
                    "name": "test-android-em-14-x86_64/opt-geckoview-mochitest-plain-1",
                    "state": "failed",
                    "artifacts": {
                        "public/logs/live_backing.log": "Automation Error: emulator died"
                    },
                },
                "passed-test": {
                    "name": "test-linux2404-64/debug-mochitest-plain-1",
                    "state": "completed",
                },
                "exception-test": {
                    "name": "test-windows11-64-25h2/debug-mochitest-plain-1",
                    "state": "exception",
                },
            }
        )
    )

    with mock.patch(
        "code_review_bot.workflow.DefaultTask.matches",
        side_effect=AssertionError("test tasks must not be matched as default tasks"),
    ):
        issues, task_failures, _, _ = find_build_test_issues(
            mock_workflow, mock_revision
        )

    build_issue, *issues = issues
    assert isinstance(build_issue, BuildIssue)
    assert build_issue.display_name == "build-linux64/opt"
    assert all(isinstance(issue, test_tasks.TestIssue) for issue in issues)
    assert [
        (issue.display_name, sorted(task.id for task in issue.tasks), issue.error_lines)
        for issue in issues
    ] == [
        (
            "a.html",
            ["linux-test", "windows-test"],
            ["TEST-UNEXPECTED-FAIL | a.html | broken"],
        ),
        ("b.html", ["linux-test"], ["TEST-UNEXPECTED-FAIL | b.html | broken"]),
        (
            "test-android-em-14-x86_64/opt-geckoview-mochitest-plain-1",
            ["android-test"],
            ["Automation Error: emulator died"],
        ),
    ]
    assert [task.id for task in task_failures] == ["exception-test"]


def test_load_task_group_all_pages(mock_workflow):
    mock_workflow.setup_mock_tasks(
        with_build_test_ending(
            {
                f"failed-build-{i}": {
                    "name": f"build-linux64-{i}/opt",
                    "state": "failed",
                }
                for i in range(3)
            }
        )
    )

    with mock.patch.object(
        mock_workflow.queue_service,
        "listTaskGroup",
        wraps=mock_workflow.queue_service.listTaskGroup,
    ) as list_task_group:
        tasks = mock_workflow.load_task_group("remoteTryGroup")

    assert "paginationHandler" in list_task_group.call_args.kwargs
    assert sorted(tasks) == [
        "build-test-ending",
        "failed-build-0",
        "failed-build-1",
        "failed-build-2",
    ]


def test_ending_task_dependencies_skips_tasks_outside_group(mock_workflow):
    mock_workflow.setup_mock_tasks(
        with_build_test_ending(
            {
                "failed-build": {"name": "build-linux64/opt", "state": "failed"},
                "other-build": {"name": "build-win64/debug", "state": "failed"},
            },
            dependencies=["failed-build", "docker-image-not-in-group"],
        )
    )

    dependencies = mock_workflow.ending_task_dependencies(
        mock_workflow.load_task_group("remoteTryGroup"),
        "code-review-build-test-issues",
    )

    assert [dep["status"]["taskId"] for dep in dependencies] == ["failed-build"]


def test_find_build_test_issues_only_ending_task_dependencies(
    mock_workflow, mock_revision
):
    mock_workflow.setup_mock_tasks(
        with_build_test_ending(
            {
                "failed-build": {"name": "build-linux64/opt", "state": "failed"},
                "other-build": {"name": "build-win64/debug", "state": "failed"},
                "exception-lint": {
                    "name": "source-test-mozlint-eslint",
                    "state": "exception",
                },
                "lint-ending": {
                    "name": "code-review-issues",
                    "dependencies": ["exception-lint"],
                },
            },
            dependencies=["failed-build", "docker-image-not-in-group"],
        )
    )

    issues, task_failures, _, _ = find_build_test_issues(mock_workflow, mock_revision)

    assert [issue.task_id for issue in issues] == ["failed-build"]
    assert task_failures == []


@pytest.mark.parametrize(
    "ending_task_name", ["code-review-issues", "code-review-build-test-issues"]
)
def test_ending_task_dependencies_without_ending_task(mock_workflow, ending_task_name):
    mock_workflow.setup_mock_tasks(
        {"failed-build": {"name": "build-linux64/opt", "state": "failed"}}
    )

    with pytest.raises(AssertionError, match=f"No {ending_task_name} task"):
        mock_workflow.ending_task_dependencies(
            mock_workflow.load_task_group("remoteTryGroup"), ending_task_name
        )


def test_ending_task_dependencies_without_dependencies(mock_workflow):
    mock_workflow.setup_mock_tasks(
        {
            "remoteTryTask": {"dependencies": [], "name": "code-review-issues"},
            "other-task": {"name": "source-test-mozlint-eslint"},
        }
    )

    with pytest.raises(AssertionError, match="No task dependencies to analyze"):
        mock_workflow.ending_task_dependencies(
            mock_workflow.load_task_group("remoteTryGroup"), "code-review-issues"
        )


def test_find_issues_only_decision_task(mock_workflow, mock_revision):
    mock_workflow.zero_coverage_enabled = True
    mock_workflow.build_task = mock.Mock()
    decision = {
        "task": {"metadata": {"name": "Gecko Decision Task"}},
        "status": {"taskId": "decision"},
    }

    assert mock_workflow.find_issues(mock_revision, [decision]) == ([], [], [], [])
    mock_workflow.build_task.assert_not_called()


def test_ingest_revision_skips_exception_tasks(
    mock_workflow, mock_autoland_task, mock_phabricator, mock_hgmo
):
    mock_workflow.setup_mock_tasks(
        {
            "completed": {
                "name": "source-test-mozlint-eslint",
                "state": "completed",
            },
            "exception": {
                "name": "source-test-mozlint-cargo-audit",
                "state": "exception",
            },
        }
    )
    mock_workflow.index = mock.Mock()
    mock_workflow.backend_api = mock.Mock(enabled=True)
    with mock_phabricator as api:
        revision = PhabricatorRevision.from_decision_task(mock_autoland_task, api)

    with mock.patch.object(
        MozLintTask, "load_artifacts", return_value={}
    ) as load_artifacts:
        mock_workflow.ingest_revision(revision, "autolandGroup")

    assert load_artifacts.call_count == 1


LINT_ONLY_TASKS = {
    "remoteTryTask": {"dependencies": ["lint-task"], "name": "code-review-issues"},
    "lint-task": {"name": "source-test-mozlint-eslint"},
}


@pytest.mark.parametrize(
    "tasks, skipped",
    [
        (LINT_ONLY_TASKS, True),
        (with_build_test_ending(LINT_ONLY_TASKS, dependencies=["lint-task"]), False),
    ],
)
def test_run_lint_skips_build_test_without_ending_task(
    mock_workflow, mock_revision, tasks, skipped
):
    mock_workflow.setup_mock_tasks(tasks)
    mock_workflow.index = mock.Mock()
    mock_workflow.publish = mock.Mock()
    mock_workflow.backend_api.publish_revision = lambda rev: {}
    mock_workflow.find_issues = mock.Mock(return_value=([], [], [], []))
    mock_workflow.skip_build_test_analysis = mock.Mock()

    mock_workflow.run(mock_revision, AnalysisMode.Lint)

    if skipped:
        mock_workflow.skip_build_test_analysis.assert_called_once_with(mock_revision)
    else:
        mock_workflow.skip_build_test_analysis.assert_not_called()
    assert [
        dep["status"]["taskId"] for dep in mock_workflow.find_issues.call_args.args[1]
    ] == ["lint-task"]
    mock_workflow.publish.assert_called_once()


def test_skip_build_test_analysis(mock_workflow, mock_revision, monkeypatch):
    find = mock.Mock(return_value="PHID-HMBT-buildtest")
    monkeypatch.setattr("code_review_bot.workflow.find_build_test_target", find)
    mock_workflow.update_build = True
    mock_workflow.phabricator = mock.Mock()
    lando = mock.Mock()
    mock_workflow.reporters = {"lando": lando}

    mock_workflow.skip_build_test_analysis(mock_revision)

    find.assert_called_once_with(mock_workflow.phabricator, "PHID-HMBT-test")
    update = mock_workflow.phabricator.update_build_target
    update.assert_called_once()
    assert update.call_args.args == ("PHID-HMBT-buildtest", BuildState.Pass)
    assert [unit["result"] for unit in update.call_args.kwargs["unit"]] == [
        UnitResultState.Skip.value
    ]
    lando.publish.assert_called_once_with(
        [], mock_revision, [], [], [], AnalysisMode.BuildTest
    )


def test_skip_build_test_analysis_lookup_failure(
    mock_workflow, mock_revision, monkeypatch
):
    find = mock.Mock(side_effect=Exception("No build/test build target found"))
    monkeypatch.setattr("code_review_bot.workflow.find_build_test_target", find)
    mock_workflow.update_build = True
    mock_workflow.phabricator = mock.Mock()
    lando = mock.Mock()
    mock_workflow.reporters = {"lando": lando}

    mock_workflow.skip_build_test_analysis(mock_revision)

    mock_workflow.phabricator.update_build_target.assert_not_called()
    lando.publish.assert_called_once_with(
        [], mock_revision, [], [], [], AnalysisMode.BuildTest
    )


def test_skip_build_test_analysis_no_build_test_build(
    mock_workflow, mock_revision, monkeypatch
):
    find = mock.Mock(return_value=None)
    monkeypatch.setattr("code_review_bot.workflow.find_build_test_target", find)
    mock_workflow.update_build = True
    mock_workflow.phabricator = mock.Mock()
    lando = mock.Mock()
    mock_workflow.reporters = {"lando": lando}

    mock_workflow.skip_build_test_analysis(mock_revision)

    find.assert_called_once_with(mock_workflow.phabricator, "PHID-HMBT-test")
    mock_workflow.phabricator.update_build_target.assert_not_called()
    lando.publish.assert_called_once_with(
        [], mock_revision, [], [], [], AnalysisMode.BuildTest
    )


def test_skip_build_test_analysis_without_update_build(
    mock_workflow, mock_revision, monkeypatch
):
    """Ensure that the Phabricator build is not updated when Phabricator
    reporting is turned off."""
    find = mock.Mock()
    monkeypatch.setattr("code_review_bot.workflow.find_build_test_target", find)
    mock_workflow.phabricator = mock.Mock()

    mock_workflow.skip_build_test_analysis(mock_revision)

    find.assert_not_called()
    assert mock_workflow.phabricator.method_calls == []


def test_start_analysis_early_stop_leaves_build_test_target_alone(
    mock_workflow, mock_revision, monkeypatch
):
    monkeypatch.setattr(PhabricatorRevision, "is_blacklisted", property(lambda _: True))
    find = mock.Mock(return_value="PHID-HMBT-buildtest")
    monkeypatch.setattr("code_review_bot.workflow.find_build_test_target", find)
    mock_workflow.update_build = True
    mock_workflow.phabricator = mock.Mock()
    mock_workflow.index = mock.Mock()

    assert mock_workflow.start_analysis(mock_revision) is None

    assert mock_workflow.phabricator.method_calls == []
    find.assert_not_called()


def test_run_build_test(mock_workflow, mock_revision):
    issues = [mock.Mock()]
    mock_workflow.index = mock.Mock()
    mock_workflow.publish = mock.Mock()
    tasks = {"task": mock.Mock()}
    dependencies = [mock.Mock()]
    mock_workflow.load_task_group = mock.Mock(return_value=tasks)
    mock_workflow.ending_task_dependencies = mock.Mock(return_value=dependencies)
    mock_workflow.find_build_test_issues = mock.Mock(return_value=(issues, [], [], []))

    assert mock_workflow.run(mock_revision, AnalysisMode.BuildTest) == issues

    mock_workflow.load_task_group.assert_called_once_with("remoteTryGroup")
    mock_workflow.ending_task_dependencies.assert_called_once_with(
        tasks, "code-review-build-test-issues"
    )
    mock_workflow.find_build_test_issues.assert_called_once_with(
        mock_revision, dependencies
    )
    assert mock_workflow.index.call_args_list == [
        mock.call(mock_revision, namespace_suffixes=["build-test"], state="started")
    ]
    assert mock_revision._state == BuildState.Work
    mock_workflow.publish.assert_called_once_with(
        mock_revision,
        issues,
        [],
        [],
        [],
        AnalysisMode.BuildTest,
        ["build-test"],
        publish_to_backend=False,
    )


@pytest.mark.parametrize(
    "tasks, expected_state",
    [
        ({"passed-build": {"name": "build-linux64/opt"}}, BuildState.Pass),
        (
            {
                "passed-build": {"name": "build-linux64/opt"},
                "failed-build": {"name": "build-win64/debug", "state": "failed"},
            },
            BuildState.Fail,
        ),
    ],
)
def test_run_build_test_state(mock_workflow, mock_revision, tasks, expected_state):
    mock_workflow.setup_mock_tasks(with_build_test_ending(tasks))

    mock_workflow.run(mock_revision, AnalysisMode.BuildTest)

    assert mock_revision._state == expected_state


@pytest.mark.parametrize(
    "analysis_mode, expected",
    [(AnalysisMode.Lint, "lint"), (AnalysisMode.BuildTest, "build")],
)
def test_publish_filters_issues_by_analysis_mode(
    mock_workflow, mock_revision, mock_task, analysis_mode, expected
):
    issues = {
        "build": BuildIssue(
            task_id="failed-build",
            analyzer=mock_task(BuildTask, "build-linux64/opt"),
            revision=mock_revision,
            level=Level.Error,
            message="build failed",
        ),
        "lint": MozLintIssue(
            mock_task(MozLintTask, "source-test-mozlint-eslint"),
            "dom/file.js",
            column=1,
            level="error",
            lineno=42,
            linter="eslint",
            message="Some issue",
            check="no-shadow",
            revision=mock_revision,
        ),
    }
    reporter = mock.Mock()
    mock_workflow.reporters = {"mock": reporter}
    mock_workflow.backend_api.publish_issues = mock.Mock()

    mock_workflow.publish(
        mock_revision, list(issues.values()), [], [], [], analysis_mode, [""]
    )

    reporter.publish.assert_called_once_with(
        [issues[expected]], mock_revision, [], [], [], analysis_mode
    )


@pytest.mark.parametrize("publish_to_backend", [True, False])
def test_publish_to_backend(
    mock_workflow, mock_revision, mock_task, publish_to_backend
):
    issue = BuildIssue(
        task_id="failed-build",
        analyzer=mock_task(BuildTask, "build-linux64/opt"),
        revision=mock_revision,
        level=Level.Error,
        message="build failed",
    )
    mock_workflow.backend_api.publish_issues = mock.Mock()

    mock_workflow.publish(
        mock_revision,
        [issue],
        [],
        [],
        [],
        AnalysisMode.BuildTest,
        ["build-test"],
        publish_to_backend=publish_to_backend,
    )

    if publish_to_backend:
        mock_workflow.backend_api.publish_issues.assert_called_once_with(
            [issue], mock_revision
        )
    else:
        mock_workflow.backend_api.publish_issues.assert_not_called()
    assert mock_revision._state == BuildState.Fail


def test_on_production(mock_config, mock_repositories, monkeypatch):
    """
    Test the production environment detection
    """
    # By default mock_config is not as production
    assert mock_config.app_channel == "test"
    assert mock_config.taskcluster.local is True
    assert mock_config.on_production is False
    assert mock_config.taskcluster_url is None

    # Taskcluster env + testing is not production
    monkeypatch.setenv("TASK_ID", "testingTask")
    monkeypatch.setenv("RUN_ID", "0")
    testing = Settings()
    testing.setup("testing", [], mock_repositories)
    assert testing.app_channel == "testing"
    assert testing.taskcluster.local is False
    assert testing.on_production is False
    assert (
        testing.taskcluster_url
        == "https://firefox-ci-tc.services.mozilla.com/tasks/testingTask"
    )

    # Taskcluster env + production is production
    monkeypatch.setenv("TASK_ID", "prodTask")
    monkeypatch.setenv("RUN_ID", "0")
    testing = Settings()
    testing.setup("production", [], mock_repositories)
    assert testing.app_channel == "production"
    assert testing.taskcluster.local is False
    assert testing.on_production is True
    assert (
        testing.taskcluster_url
        == "https://firefox-ci-tc.services.mozilla.com/tasks/prodTask"
    )


def test_mercurial_cache_checkout(mock_config, tmpdir, monkeypatch):
    """
    Test the checkout used to build issues is shared with the analysis task
    for configured repositories
    """
    monkeypatch.setattr(mock_config, "mercurial_cache", None)
    assert (
        mock_config.mercurial_cache_checkout("https://hg.mozilla.org/mozilla-central")
        is None
    )

    monkeypatch.setattr(mock_config, "mercurial_cache", tmpdir)
    # Same directory as the one used by the analysis task (named after the repository)
    assert (
        mock_config.mercurial_cache_checkout("https://hg.mozilla.org/mozilla-central")
        == tmpdir / "mozilla-central"
    )
    assert (
        mock_config.mercurial_cache_checkout("https://hg.mozilla.org/mozilla-central/")
        == tmpdir / "mozilla-central"
    )

    # Fallback for unknown repositories, logged only once per URL
    mock_config.mercurial_cache_fallback_logged.clear()
    with capture_logs() as cap_logs:
        for _ in range(2):
            assert (
                mock_config.mercurial_cache_checkout("https://hg.mozilla.org/unknown")
                == tmpdir / "checkout"
            )
            assert mock_config.mercurial_cache_checkout(None) == tmpdir / "checkout"
    assert [log["url"] for log in cap_logs] == ["https://hg.mozilla.org/unknown", None]


def test_before_after(mock_taskcluster_config, mock_workflow, mock_task, mock_revision):
    """
    Test the before/after feature running a try task workflow.
    Issues that are unknown to the backend are tagged as new issues.
    """
    mock_taskcluster_config.secrets = {"BEFORE_AFTER_RATIO": 1}
    issues = [
        ClangFormatIssue(
            mock_task(ClangFormatTask, "source-test-clang-format"),
            "outside/of/the/patch.cpp",
            [(42, 42, b"This is a new warning.")],
            mock_revision,
        ),
        ClangFormatIssue(
            mock_task(ClangFormatTask, "source-test-clang-format"),
            "outside/of/the/patch.cpp",
            [(42, 42, b"This is a warning known by the backend.")],
            mock_revision,
        ),
    ]
    mock_workflow.publish = mock.Mock()
    mock_workflow.load_task_group = mock.Mock(return_value={})
    mock_workflow.ending_task_dependencies = mock.Mock(return_value=[])
    mock_workflow.backend_api.publish_revision = lambda rev: {}
    mock_workflow.find_issues = mock.Mock()
    mock_workflow.find_issues.return_value = (
        issues,
        # No failure nor notices nor reviewers
        [],
        [],
        [],
    )
    mock_workflow.queue_service.task = lambda x: {}
    mock_workflow.mercurial_repository = None
    mock_workflow.backend_api.url = "https://backend.test"
    mock_workflow.backend_api.username = "root"
    mock_workflow.backend_api.password = "hunter2"
    for index, hash_val in enumerate(("aaaa", "bbbb")):
        issues[index].hash = hash_val

    current_date = datetime.now().strftime("%Y-%m-%d")
    responses.add(
        responses.GET,
        f"https://backend.test/v1/issues/mozilla-central/?path=outside%2Fof%2Fthe%2Fpatch.cpp&date={current_date}",
        json={
            "count": 2,
            "previous": None,
            "next": None,
            "results": [
                {"id": "issue 1", "hash": "bbbb"},
                {"id": "issue 42", "hash": "xxxx"},
            ],
        },
    )

    # Set backend ID as the publication is disabled for tests
    mock_revision.id = 1337
    assert mock_revision.before_after_feature is True
    mock_workflow.run(mock_revision, AnalysisMode.Lint)
    assert mock_workflow.publish.call_args_list == [
        mock.call(
            mock_revision,
            issues,
            [],
            [],
            [],
            AnalysisMode.Lint,
            ["", "lint"],
        )
    ]
    assert issues[0].new_issue is True
    assert issues[1].new_issue is False


def test_publish_link_duplicate_harbormaster_uri(mock_workflow):
    """
    When publish_link raises a ConduitError due to a duplicate Harbormaster URI
    artifact (e.g. on task retry after worker shutdown), the error should be
    swallowed and a warning logged.
    """
    mock_workflow.update_build = True
    mock_workflow.phabricator = mock.MagicMock()
    mock_workflow.phabricator.create_harbormaster_uri.side_effect = ConduitError(
        "Duplicate entry",
        error_code="ERR-CONDUIT-CORE",
        error_info="Duplicate entry 'uri-VEVIsJOfD0wc' for key 'harbormaster_buildartifact.key_artifact'",
    )

    revision = mock.MagicMock(spec=PhabricatorRevision)
    revision.build_target_phid = "PHID-HMBT-test"

    mock_workflow.publish_link(
        revision, "treeherder", "CI Jobs", "https://treeherder.mozilla.org/"
    )

    mock_workflow.phabricator.create_harbormaster_uri.assert_called_once()


def test_publish_link_reraises_other_conduit_errors(mock_workflow):
    """
    Non-duplicate ConduitErrors must still propagate from publish_link.
    """
    mock_workflow.update_build = True
    mock_workflow.phabricator = mock.MagicMock()
    mock_workflow.phabricator.create_harbormaster_uri.side_effect = ConduitError(
        "Some other error",
        error_code="ERR-CONDUIT-CORE",
        error_info="Some unrelated error",
    )

    revision = mock.MagicMock(spec=PhabricatorRevision)
    revision.build_target_phid = "PHID-HMBT-test"

    with pytest.raises(ConduitError):
        mock_workflow.publish_link(
            revision, "treeherder", "CI Jobs", "https://treeherder.mozilla.org/"
        )


def test_publish_link(mock_phabricator, mock_workflow):
    # Allow build updates
    mock_workflow.update_build = True

    with mock_phabricator as api:
        mock_workflow.phabricator = api

        revision = PhabricatorRevision.from_phabricator_trigger(
            build_target_phid="PHID-HMBT-test",
            phabricator=api,
        )
        mock_workflow.publish_link(
            revision,
            "some-unique-code",
            "A nice display name",
            "http://taskcluster/x.y.z",
        )

    # Check request & response for the link publication
    call = responses.calls[-1]
    assert call.request.method == "POST"
    assert call.request.url == "http://phabricator.test/api/harbormaster.createartifact"
    assert (
        unquote_plus(call.request.body)
        == 'params={"buildTargetPHID": "PHID-HMBT-test", "artifactType": "uri", "artifactKey": "some-unique-code", "artifactData": {"uri": "http://taskcluster/x.y.z", "name": "A nice display name", "ui.external": true}, "__conduit__": {"token": "deadbeef"}}&output=json'
    )


TREEHERDER_LOG = """
2026-08-21 05:51:27 [INFO] Mercurial stdout=b'remote: Follow the progress of your build on Treeherder:\\n'
2026-08-21 05:51:27 [INFO] Mercurial stdout=b'remote:   https://treeherder.mozilla.org/jobs?repo=try&revision=02af25daadb64b42939b5a3f382c6d5f2a6f311e\\n'
2026-08-21 05:51:41 [INFO] Created HarborMaster link on PHID-HMBT-old : https://treeherder.mozilla.org/#/jobs?repo=try&revision=02af25daadb64b42939b5a3f382c6d5f2a6f311e
"""

DECISION_ROUTE = (
    "gecko.v2.try.revision.02af25daadb64b42939b5a3f382c6d5f2a6f311e.taskgraph.decision"
)

BUILDABLES = {
    "PHID-HMBB-old": "PHID-DIFF-old",
    "PHID-HMBB-current": "PHID-DIFF-current",
}

DIFF_IDS = {
    "PHID-DIFF-old": 1,
    "PHID-DIFF-current": 2,
    "PHID-DIFF-next": 3,
}

CURRENT_DIFF_ID = DIFF_IDS["PHID-DIFF-current"]


def mock_harbormaster(logs, buildables=BUILDABLES, abort_error=None, diff_ids=DIFF_IDS):
    """
    Mock the Conduit calls used to cancel and abort the previous updates

    logs maps a file PHID to a (build target PHID, raw log content) tuple.
    buildables maps a buildable PHID to the PHID of the diff it builds.
    diff_ids maps a diff PHID to its id, which orders the updates.
    abort_error is raised on every harbormaster.sendmessage call when set.

    Every buildable has a single build, itself having a single build target,
    all sharing the suffix of the buildable PHID. (In production these suffixs
    differ; but for testing purposes this is fine.)
    """
    api = mock.MagicMock()

    def related(phids, kind):
        return {
            "data": [
                {"phid": f"PHID-{kind}-{phid.rsplit('-', 1)[1]}"} for phid in phids
            ]
        }

    def request(path, **payload):
        if path == "harbormaster.buildable.search":
            return {
                "data": [
                    {"phid": phid, "fields": {"objectPHID": diff_phid}}
                    for phid, diff_phid in sorted(buildables.items())
                ]
            }

        if path == "differential.diff.search":
            return {
                "data": [
                    {"phid": phid, "id": diff_ids[phid]}
                    for phid in payload["constraints"]["phids"]
                    if phid in diff_ids
                ]
            }

        if path == "harbormaster.build.search":
            return related(payload["constraints"]["buildables"], "HMBD")

        if path == "harbormaster.target.search":
            return related(payload["constraints"]["buildPHIDs"], "HMBT")

        if path == "harbormaster.sendmessage":
            if abort_error is not None:
                raise abort_error
            return None

        if path == "harbormaster.log.search":
            wanted = payload["constraints"]["buildTargetPHIDs"]
            return {
                "data": [
                    {"fields": {"filePHID": phid}}
                    for phid, (target, _) in sorted(logs.items())
                    if target in wanted
                ]
            }

        if path == "file.download":
            content = logs[payload["phid"]][1]
            return base64.b64encode(content.encode("utf-8")).decode("utf-8")

        raise AssertionError(f"Unexpected conduit call {path}")

    api.request.side_effect = request
    return api


def test_find_try_decision_task(mock_config, mock_workflow):
    """
    The try changeset is read from the publication task log, then resolved to a
    decision task through the Taskcluster index
    """
    mock_workflow.queue_service.session.add(
        "get",
        "http://tc.test/oldPublicationTask/artifacts/public/logs/live_backing.log",
        TREEHERDER_LOG,
    )
    mock_workflow.index_service.configure(
        {"decisionTask": {"route": DECISION_ROUTE}},
    )

    assert mock_workflow.find_try_decision_task("oldPublicationTask") == "decisionTask"


def test_find_try_decision_task_without_try_push(mock_config, mock_workflow):
    """
    A build that never reached the try push stage is simply skipped
    """
    mock_workflow.queue_service.session.add(
        "get",
        "http://tc.test/oldPublicationTask/artifacts/public/logs/live_backing.log",
        "Nothing was pushed to try",
    )
    mock_workflow.index_service.configure({})

    assert mock_workflow.find_try_decision_task("oldPublicationTask") is None


def test_find_try_decision_task_missing_log(mock_config, mock_workflow):
    """
    An expired or missing publication log does not raise
    """
    mock_workflow.index_service.configure({})

    assert mock_workflow.find_try_decision_task("oldPublicationTask") is None


def abort_calls(phabricator):
    return [
        call.kwargs
        for call in phabricator.request.call_args_list
        if call.args[0] == "harbormaster.sendmessage"
    ]


def test_cancel_previous(mock_config, mock_workflow, monkeypatch):
    """
    Task groups of previous try pushes are cancelled, and the buildables of the
    previous updates are aborted
    """
    monkeypatch.setattr(
        mock_config, "taskcluster", TaskCluster("/tmp/dummy", "currentTask", 0, False)
    )
    mock_workflow.phabricator = mock_harbormaster(
        {
            "PHID-FILE-old-headers": ("PHID-HMBT-old", "HTTP 200\n"),
            "PHID-FILE-old-body": ("PHID-HMBT-old", '{"taskId": "oldPublicationTask"}'),
            "PHID-FILE-current-body": (
                "PHID-HMBT-current",
                '{"taskId": "currentTask"}',
            ),
        }
    )
    mock_workflow.queue_service.session.add(
        "get",
        "http://tc.test/oldPublicationTask/artifacts/public/logs/live_backing.log",
        TREEHERDER_LOG,
    )
    mock_workflow.index_service.configure({"decisionTask": {"route": DECISION_ROUTE}})

    revision = mock.MagicMock(spec=PhabricatorRevision)
    revision.phabricator_phid = "PHID-DREV-1"
    revision.diff_phid = "PHID-DIFF-current"
    revision.diff_id = CURRENT_DIFF_ID
    revision.build_target_phid = "PHID-HMBT-current"

    mock_workflow.cancel_previous(revision)

    assert mock_workflow.queue_service.sealed_groups == ["decisionTask"]
    assert mock_workflow.queue_service.cancelled_groups == ["decisionTask"]
    assert abort_calls(mock_workflow.phabricator) == [
        {"receiver": "PHID-HMBB-old", "type": "abort"}
    ]


def test_cancel_previous_without_previous_build(
    mock_config, mock_workflow, monkeypatch
):
    """
    A revision whose only buildable is the current one has nothing to cancel
    nor to abort, and no Conduit call is made past the buildable lookup
    """
    monkeypatch.setattr(
        mock_config, "taskcluster", TaskCluster("/tmp/dummy", "currentTask", 0, False)
    )
    mock_workflow.phabricator = mock_harbormaster(
        {
            "PHID-FILE-current-body": (
                "PHID-HMBT-current",
                '{"taskId": "currentTask"}',
            ),
        },
        buildables={"PHID-HMBB-current": "PHID-DIFF-current"},
    )
    mock_workflow.index_service.configure({})

    revision = mock.MagicMock(spec=PhabricatorRevision)
    revision.phabricator_phid = "PHID-DREV-1"
    revision.diff_phid = "PHID-DIFF-current"
    revision.diff_id = CURRENT_DIFF_ID
    revision.build_target_phid = "PHID-HMBT-current"

    mock_workflow.cancel_previous(revision)

    assert mock_workflow.queue_service.cancelled_groups == []
    assert abort_calls(mock_workflow.phabricator) == []
    mock_workflow.phabricator.request.assert_called_once()


def test_cancel_previous_without_publication_task(
    mock_config, mock_workflow, monkeypatch
):
    """
    A previous buildable whose logs hold no publication task is still aborted
    """
    monkeypatch.setattr(
        mock_config, "taskcluster", TaskCluster("/tmp/dummy", "currentTask", 0, False)
    )
    mock_workflow.phabricator = mock_harbormaster(
        {"PHID-FILE-old-headers": ("PHID-HMBT-old", "HTTP 200\n")}
    )
    mock_workflow.index_service.configure({})

    revision = mock.MagicMock(spec=PhabricatorRevision)
    revision.phabricator_phid = "PHID-DREV-1"
    revision.diff_phid = "PHID-DIFF-current"
    revision.diff_id = CURRENT_DIFF_ID
    revision.build_target_phid = "PHID-HMBT-current"

    mock_workflow.cancel_previous(revision)

    assert mock_workflow.queue_service.cancelled_groups == []
    assert abort_calls(mock_workflow.phabricator) == [
        {"receiver": "PHID-HMBB-old", "type": "abort"}
    ]


def test_cancel_previous_abort_failure(mock_config, mock_workflow, monkeypatch):
    """
    A Conduit failure while aborting a buildable does not break the workflow
    """
    monkeypatch.setattr(
        mock_config, "taskcluster", TaskCluster("/tmp/dummy", "currentTask", 0, False)
    )
    mock_workflow.phabricator = mock_harbormaster(
        {
            "PHID-FILE-old-body": ("PHID-HMBT-old", '{"taskId": "oldPublicationTask"}'),
        },
        abort_error=ConduitError("Boom"),
    )
    mock_workflow.queue_service.session.add(
        "get",
        "http://tc.test/oldPublicationTask/artifacts/public/logs/live_backing.log",
        TREEHERDER_LOG,
    )
    mock_workflow.index_service.configure({"decisionTask": {"route": DECISION_ROUTE}})

    revision = mock.MagicMock(spec=PhabricatorRevision)
    revision.phabricator_phid = "PHID-DREV-1"
    revision.diff_phid = "PHID-DIFF-current"
    revision.diff_id = CURRENT_DIFF_ID
    revision.build_target_phid = "PHID-HMBT-current"

    mock_workflow.cancel_previous(revision)

    assert mock_workflow.queue_service.cancelled_groups == ["decisionTask"]
    assert abort_calls(mock_workflow.phabricator) == [
        {"receiver": "PHID-HMBB-old", "type": "abort"}
    ]


@pytest.mark.parametrize(
    "status_code, warned, cancelled_groups",
    [(404, False, []), (409, False, ["decisionTask"]), (500, True, ["decisionTask"])],
)
def test_previous_publication_task_cancellation_failure(
    mock_config, mock_workflow, monkeypatch, status_code, warned, cancelled_groups
):
    """
    Failing to cancel a publication task that expired or is past its deadline
    should not be reported and, when expired, should leave their try pushes alone
    """
    monkeypatch.setattr(
        mock_config, "taskcluster", TaskCluster("/tmp/dummy", "currentTask", 0, False)
    )
    mock_workflow.phabricator = mock_harbormaster(
        {
            "PHID-FILE-old-body": ("PHID-HMBT-old", '{"taskId": "oldPublicationTask"}'),
        }
    )
    mock_workflow.queue_service.session.add(
        "get",
        "http://tc.test/oldPublicationTask/artifacts/public/logs/live_backing.log",
        TREEHERDER_LOG,
    )
    mock_workflow.index_service.configure({"decisionTask": {"route": DECISION_ROUTE}})
    mock_workflow.queue_service.cancelTask = mock.Mock(
        side_effect=TaskclusterRestFailure("Boom", None, status_code=status_code)
    )

    revision = mock.MagicMock(spec=PhabricatorRevision)
    revision.phabricator_phid = "PHID-DREV-1"
    revision.diff_phid = "PHID-DIFF-current"
    revision.diff_id = CURRENT_DIFF_ID
    revision.build_target_phid = "PHID-HMBT-current"

    with capture_logs() as logs:
        mock_workflow.cancel_previous(revision)

    assert (
        any(
            log["event"] == "Failed to cancel a previous publication task"
            for log in logs
        )
        is warned
    )
    assert mock_workflow.queue_service.cancelled_groups == cancelled_groups


def test_cancel_previous_publication_tasks_failure(
    mock_config, mock_workflow, monkeypatch
):
    """
    A Conduit failure while looking for publication tasks does not prevent the
    previous buildables from being aborted
    """
    monkeypatch.setattr(
        mock_config, "taskcluster", TaskCluster("/tmp/dummy", "currentTask", 0, False)
    )
    mock_workflow.phabricator = mock_harbormaster({})
    harbormaster = mock_workflow.phabricator.request.side_effect

    def request(path, **payload):
        if path == "harbormaster.build.search":
            raise ConduitError("Boom")
        return harbormaster(path, **payload)

    mock_workflow.phabricator.request.side_effect = request

    revision = mock.MagicMock(spec=PhabricatorRevision)
    revision.phabricator_phid = "PHID-DREV-1"
    revision.diff_phid = "PHID-DIFF-current"
    revision.diff_id = CURRENT_DIFF_ID
    revision.build_target_phid = "PHID-HMBT-current"

    mock_workflow.cancel_previous(revision)

    assert mock_workflow.queue_service.cancelled_groups == []
    assert abort_calls(mock_workflow.phabricator) == [
        {"receiver": "PHID-HMBB-old", "type": "abort"}
    ]


def test_cancel_previous_conduit_failure(mock_config, mock_workflow, monkeypatch):
    """
    A Conduit failure while listing previous buildables is swallowed
    """
    monkeypatch.setattr(
        mock_config, "taskcluster", TaskCluster("/tmp/dummy", "currentTask", 0, False)
    )
    mock_workflow.phabricator = mock.MagicMock()
    mock_workflow.phabricator.request.side_effect = ConduitError("Boom")

    revision = mock.MagicMock(spec=PhabricatorRevision)
    revision.phabricator_phid = "PHID-DREV-1"
    revision.diff_phid = "PHID-DIFF-current"
    revision.diff_id = CURRENT_DIFF_ID
    revision.build_target_phid = "PHID-HMBT-current"

    mock_workflow.cancel_previous(revision)

    assert mock_workflow.queue_service.cancelled_groups == []
    mock_workflow.phabricator.request.assert_called_once()


def test_cancel_previous_ignores_later_buildables(
    mock_config, mock_workflow, monkeypatch
):
    """
    The buildable of a later diff is left alone: it belongs to an update that is
    itself superseding the one being processed
    """
    monkeypatch.setattr(
        mock_config, "taskcluster", TaskCluster("/tmp/dummy", "currentTask", 0, False)
    )
    mock_workflow.phabricator = mock_harbormaster(
        {
            "PHID-FILE-old-body": ("PHID-HMBT-old", '{"taskId": "oldPublicationTask"}'),
            "PHID-FILE-next-body": (
                "PHID-HMBT-next",
                '{"taskId": "nextPublicationTask"}',
            ),
        },
        buildables={
            "PHID-HMBB-old": "PHID-DIFF-old",
            "PHID-HMBB-current": "PHID-DIFF-current",
            "PHID-HMBB-next": "PHID-DIFF-next",
        },
    )
    mock_workflow.queue_service.task_states["oldPublicationTask"] = "running"
    mock_workflow.queue_service.task_states["nextPublicationTask"] = "running"
    mock_workflow.index_service.configure({})

    revision = mock.MagicMock(spec=PhabricatorRevision)
    revision.phabricator_phid = "PHID-DREV-1"
    revision.diff_phid = "PHID-DIFF-current"
    revision.diff_id = CURRENT_DIFF_ID
    revision.build_target_phid = "PHID-HMBT-current"

    mock_workflow.cancel_previous(revision)

    assert mock_workflow.queue_service.cancelled_tasks == ["oldPublicationTask"]
    assert abort_calls(mock_workflow.phabricator) == [
        {"receiver": "PHID-HMBB-old", "type": "abort"}
    ]


@pytest.mark.parametrize("before_after_ratio", [0, 1])
@pytest.mark.parametrize("issues_kind", ["none", "silent", "publishable"])
def test_clone_repository_only_for_issues_needing_files(
    mock_taskcluster_config,
    mock_workflow,
    mock_task,
    mock_revision,
    before_after_ratio,
    issues_kind,
):
    mock_taskcluster_config.secrets = {"BEFORE_AFTER_RATIO": before_after_ratio}
    silent = ClangFormatIssue(
        mock_task(ClangFormatTask, "source-test-clang-format"),
        "dom/file.cpp",
        [(42, 42, b"This is a new warning.")],
        mock_revision,
    )
    error = MozLintIssue(
        mock_task(MozLintTask, "source-test-mozlint-eslint"),
        "dom/other.js",
        column=1,
        level="error",
        lineno=12,
        linter="eslint",
        message="Some error",
        check="no-undef",
        revision=mock_revision,
    )
    issues = {"none": [], "silent": [silent], "publishable": [silent, error]}[
        issues_kind
    ]
    mock_workflow.publish = mock.Mock()
    mock_workflow.load_task_group = mock.Mock(return_value={})
    mock_workflow.ending_task_dependencies = mock.Mock(return_value=[])
    mock_workflow.backend_api.publish_revision = lambda rev: {}
    mock_workflow.find_issues = mock.Mock(return_value=(issues, [], [], []))
    mock_workflow.find_previous_issues = mock.Mock()
    mock_workflow.clone_repository = mock.Mock()
    mock_workflow.queue_service.task = lambda x: {}
    # Set backend ID as it is required by the before/after feature
    mock_revision.id = 1337
    assert mock_revision.before_after_feature is bool(before_after_ratio)

    mock_workflow.run(mock_revision, AnalysisMode.Lint)

    if before_after_ratio and issues:
        mock_workflow.clone_repository.assert_called_once_with(mock_revision, issues)
    elif issues_kind == "publishable":
        mock_workflow.clone_repository.assert_called_once_with(mock_revision, [error])
    else:
        mock_workflow.clone_repository.assert_not_called()
    assert mock_workflow.find_previous_issues.called is bool(before_after_ratio)


def test_debug_hash_not_built_for_files_not_extracted(
    mock_config, mock_workflow, mock_task, mock_revision, tmp_path, monkeypatch
):
    mock_config.mercurial_cache = tmp_path
    monkeypatch.setattr("code_review_bot.workflow.robust_checkout", mock.Mock())

    def _cat_files(repo_dir, revision, paths, output_dir):
        for path in paths:
            (output_dir / path).parent.mkdir(parents=True, exist_ok=True)
            (output_dir / path).write_text("\n" * 11 + "content\n")

    cat_files = mock.Mock(side_effect=_cat_files)
    monkeypatch.setattr("code_review_bot.workflow.cat_files", cat_files)

    silent = ClangFormatIssue(
        mock_task(ClangFormatTask, "source-test-clang-format"),
        "dom/file.cpp",
        [(42, 42, b"This is a new warning.")],
        mock_revision,
    )
    error = MozLintIssue(
        mock_task(MozLintTask, "source-test-mozlint-eslint"),
        "dom/other.js",
        column=1,
        level="error",
        lineno=12,
        linter="eslint",
        message="Some error",
        check="no-undef",
        revision=mock_revision,
    )
    mock_workflow.find_issues = mock.Mock(return_value=([silent, error], [], [], []))
    mock_workflow.publish = mock.Mock()
    mock_workflow.load_task_group = mock.Mock(return_value={})
    mock_workflow.ending_task_dependencies = mock.Mock(return_value=[])
    mock_workflow.backend_api.publish_revision = lambda rev: {}

    try:
        mock_workflow.clone_available = False
        mock_workflow.run(mock_revision, AnalysisMode.Lint)

        assert cat_files.call_args.kwargs["paths"] == ["dom/other.js"]
        assert error.hash is not None

        with capture_logs() as logs:
            assert silent.as_dict()["hash"] is None
            assert error.as_dict()["hash"] == error.hash
        assert not [log for log in logs if log["log_level"] == "warning"]
    finally:
        mock_config.mercurial_cache = None


def test_clone_repository_extracts_coverage_files(
    mock_config, mock_workflow, mock_task, mock_revision, tmp_path, monkeypatch
):
    mock_config.mercurial_cache = tmp_path
    monkeypatch.setattr("code_review_bot.workflow.robust_checkout", mock.Mock())

    def _cat_files(repo_dir, revision, paths, output_dir):
        for path in paths:
            (output_dir / path).parent.mkdir(parents=True, exist_ok=True)
            (output_dir / path).write_text("content\n")

    cat_files = mock.Mock(side_effect=_cat_files)
    monkeypatch.setattr("code_review_bot.workflow.cat_files", cat_files)

    analyzer = mock_task(ZeroCoverageTask, "coverage")
    uncovered = CoverageIssue(
        analyzer, "dom/file.cpp", 0, "This file is uncovered", mock_revision
    )
    header = CoverageIssue(
        analyzer, "dom/file.h", 0, "This file is uncovered", mock_revision
    )
    mock_workflow.find_issues = mock.Mock(
        return_value=([uncovered, header], [], [], [])
    )
    mock_workflow.publish = mock.Mock()
    mock_workflow.load_task_group = mock.Mock(return_value={})
    mock_workflow.ending_task_dependencies = mock.Mock(return_value=[])
    mock_workflow.backend_api.publish_revision = lambda rev: {}

    try:
        mock_workflow.clone_available = False
        mock_workflow.run(mock_revision, AnalysisMode.Lint)

        assert cat_files.call_args.kwargs["paths"] == ["dom/file.cpp"]
        assert uncovered.is_publishable() is True
        assert header.is_publishable() is False
    finally:
        mock_config.mercurial_cache = None


def test_clone_repository_extracts_issues_files(
    mock_config, mock_workflow, mock_task, mock_revision, tmp_path, monkeypatch
):
    """
    Only the files with issues are extracted from the local repository,
    outside of the persisted cache
    """
    monkeypatch.setattr(mock_config, "mercurial_cache", tmp_path)
    files_dir = mock_config.mercurial_cache_files
    assert tmp_path not in files_dir.parents

    checkouts = []
    monkeypatch.setattr(
        "code_review_bot.workflow.robust_checkout",
        lambda **kwargs: checkouts.append(kwargs),
    )

    def _cat_files(repo_dir, revision, paths, output_dir):
        for path in paths:
            (output_dir / path).parent.mkdir(parents=True, exist_ok=True)
            (output_dir / path).write_text("\n" * 41 + "content\n")

    cat_files = mock.Mock(side_effect=_cat_files)
    monkeypatch.setattr("code_review_bot.workflow.cat_files", cat_files)

    issue = MozLintIssue(
        mock_task(MozLintTask, "source-test-mozlint-eslint"),
        "dom/file.js",
        column=1,
        level="warning",
        lineno=42,
        linter="eslint",
        message="Some issue",
        check="no-shadow",
        revision=mock_revision,
    )

    mock_workflow.clone_available = False
    mock_workflow.clone_repository(mock_revision, [issue, issue])

    assert checkouts == [
        {
            "repo_upstream_url": mock_revision.base_repository,
            "repo_url": mock_revision.head_repository,
            "revision": mock_revision.head_changeset,
            "checkout_dir": tmp_path / "mozilla-central",
            "sharebase_dir": tmp_path / "shared",
            "noupdate": True,
        }
    ]
    cat_files.assert_called_once_with(
        repo_dir=tmp_path / "mozilla-central",
        revision=mock_revision.head_changeset,
        paths=["dom/file.js"],
        output_dir=files_dir,
    )

    # The hash is built from the extracted file
    assert issue.hash is not None
    assert issue.file_exists is True
