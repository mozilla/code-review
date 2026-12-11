import json
from dataclasses import dataclass, field
from functools import cached_property

import structlog
from libmozdata.phabricator import UnitResult, UnitResultState

from code_review_bot import BaseIssue, IssueType, Level
from code_review_bot import taskcluster as tc_config
from code_review_bot.tasks.base import LOG_ARTIFACT, TASK_LINK, LogAnalysisTask
from code_review_bot.tasks.log_errors import (
    MAX_ERROR_LINES,
    MAX_LINE_LENGTH,
    format_error_lines,
)
from code_review_bot.tools import treeherder

logger = structlog.get_logger(__name__)

ERRORSUMMARY_SUFFIX = "errorsummary.log"

NON_FAILING_GROUP_STATUSES = ("OK", "PASS", "SKIP")

MAX_FAILURES_PER_TASK = 10

INTERMITTENT_NOTE = (
    "Test failures may be intermittent, or already happen without this patch: "
    "check {treeherder} for known intermittent failures before investigating them."
)

ISSUE_MARKDOWN = """
## test failure

- **test**: {test}
- **tasks**: {tasks}

```
{message}
```
"""

TASK_MARKDOWN = "[{display_name}]({task_link})"
TASK_LOG_MARKDOWN = " ([log link]({log_link}))"


def intermittent_note(revision):
    repository = getattr(revision, "repository_try_name", None)
    changeset = getattr(revision, "head_changeset", None)
    if repository and changeset:
        url = treeherder.get_job_url(repository, changeset)
        return INTERMITTENT_NOTE.format(treeherder=f"[Treeherder]({url})")
    return INTERMITTENT_NOTE.format(treeherder="Treeherder")


def task_url(revision, task):
    repository = getattr(revision, "repository_try_name", None)
    changeset = getattr(revision, "head_changeset", None)
    if repository and changeset:
        return treeherder.get_job_url(repository, changeset, task.id, task.run_id)
    return TASK_LINK.format(root_url=tc_config.default_url, task_id=task.id)


@dataclass
class TestFailure:
    key: tuple
    test: str
    group: str | None = None
    lines: list[str] = field(default_factory=list)

    def add_line(self, line):
        if len(self.lines) < MAX_ERROR_LINES:
            self.lines.append(line[:MAX_LINE_LENGTH])


def parse_errorsummary(lines):
    failures = {}
    harness_errors = []
    failed_groups = {}

    def _failure(key, test, group=None):
        if key not in failures:
            if len(failures) >= MAX_FAILURES_PER_TASK:
                return None
            failures[key] = TestFailure(key=key, test=test, group=group)
        return failures[key]

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            logger.debug("Ignoring invalid errorsummary line", line=line[:200])
            continue
        if not isinstance(entry, dict):
            continue

        action = entry.get("action")
        if action == "test_result":
            test = entry.get("test")
            status = entry.get("status")
            expected = entry.get("expected", status)
            if (
                not test
                or status == expected
                or status in (entry.get("known_intermittent") or [])
            ):
                continue
            subtest = entry.get("subtest")
            message = entry.get("message") or ""
            details = f"{subtest} - {message}" if subtest else message
            failure = _failure(("test", test), test, entry.get("group"))
            if failure is not None:
                failure.add_line(f"TEST-UNEXPECTED-{status} | {test} | {details}")

        elif action == "crash":
            test = entry.get("test") or entry.get("group") or "unknown test"
            signature = entry.get("signature") or "unknown signature"
            failure = _failure(("crash", test, signature), test, entry.get("group"))
            if failure is not None:
                failure.add_line(f"PROCESS-CRASH | {test} | {signature}")

        elif action == "log" and entry.get("test"):
            test = entry["test"]
            failure = _failure(("test", test), test, entry.get("group"))
            if failure is not None:
                failure.add_line(
                    f"TEST-UNEXPECTED-{entry.get('status', 'FAIL')} | {test} | {entry.get('message') or ''}"
                )

        elif action == "log":
            if len(harness_errors) < MAX_ERROR_LINES:
                harness_errors.append(
                    f"{entry.get('level', 'ERROR')} - {entry.get('message') or ''}"[
                        :MAX_LINE_LENGTH
                    ]
                )

        elif action == "group_result":
            group = entry.get("group")
            status = entry.get("status")
            if (
                group
                and status is not None
                and status not in NON_FAILING_GROUP_STATUSES
            ):
                failed_groups[group] = status

    failing_groups = {failure.group for failure in failures.values()}
    for group, status in failed_groups.items():
        if group in failing_groups:
            continue
        failure = _failure(("group", group), group, group)
        if failure is not None:
            failure.add_line(
                f"TEST-UNEXPECTED-{status} | {group} | the manifest failed without a failing test, see the log"
            )

    return failures, harness_errors


class TestIssue(BaseIssue):
    type_ = IssueType.BuildTest

    def __init__(self, analyzer, revision, key, test=None, error_lines=None):
        if test:
            message = f"test failed: {test}"
        else:
            message = f"test task failed: {analyzer.display_name}"
        super().__init__(analyzer, revision, level=Level.Warning, message=message)
        self.key = key
        self.test = test
        self.error_lines = error_lines or []
        self.tasks = [analyzer]

    @property
    def display_name(self):
        return self.test or self.analyzer.display_name

    @cached_property
    def hash(self):
        return f"{self.revision}-{self.display_name}"

    def add_task(self, task):
        if all(task.id != known.id for known in self.tasks):
            self.tasks.append(task)

    @property
    def sorted_tasks(self):
        return sorted(self.tasks, key=lambda task: task.display_name)

    def is_publishable(self):
        return True

    def validates(self):
        return True

    def is_build_error(self):
        return False

    def is_test_failure(self):
        return True

    def as_text(self):
        return self.message

    def tasks_markdown(self, log=False):
        task = TASK_MARKDOWN.format(
            display_name=self.analyzer.display_name,
            task_link=task_url(self.revision, self.analyzer),
        )
        if log:
            task += TASK_LOG_MARKDOWN.format(log_link=self.analyzer.log)
        if len(self.tasks) > 1:
            return f"{len(self.tasks)} tasks, including {task}"
        return task

    def as_markdown(self):
        return ISSUE_MARKDOWN.format(
            test=self.display_name,
            tasks=", ".join(task.display_name for task in self.sorted_tasks),
            message=self.message,
        )

    def as_error(self):
        if self.test:
            return f"* `{self.test}` failed on {self.tasks_markdown(log=True)}"
        return f"* {self.tasks_markdown(log=True)}"

    def as_error_details(self, collapsible=False):
        return format_error_lines(self.error_lines, collapsible)

    def as_phabricator_issue(self):
        return UnitResult(
            namespace="code-review",
            name=self.display_name,
            result=UnitResultState.Fail,
            details=(
                "Code review bot found a **test failure**. "
                f"{intermittent_note(self.revision)}\n"
                f"{self.as_error()}{self.as_error_details()}"
            ),
            format="remarkup",
        )

    def as_dict(self):
        dict_repr = super().as_dict()
        dict_repr["test"] = self.test
        dict_repr["task_ids"] = [task.id for task in self.sorted_tasks]
        dict_repr["error_lines"] = self.error_lines
        return dict_repr


class TestTask(LogAnalysisTask):
    def list_errorsummary_artifacts(self, queue_service):
        names = []
        query = {}
        while True:
            if query:
                page = queue_service.listArtifacts(self.id, self.run_id, query=query)
            else:
                page = queue_service.listArtifacts(self.id, self.run_id)
            names += [
                artifact["name"]
                for artifact in page.get("artifacts", [])
                if artifact.get("name", "").endswith(ERRORSUMMARY_SUFFIX)
            ]
            token = page.get("continuationToken")
            if not token:
                return sorted(names)
            query = {"continuationToken": token}

    def load_artifacts(self, queue_service):
        artifacts = super().load_artifacts(queue_service)
        if artifacts is None:
            return None

        try:
            names = self.list_errorsummary_artifacts(queue_service)
        except Exception as e:
            logger.warning(
                "Failed to list test artifacts",
                task_id=self.id,
                run_id=self.run_id,
                error=str(e),
            )
            names = []

        for name in names:
            content, skip = self.load_artifact(queue_service, name)
            if not skip:
                artifacts[name] = content

        return artifacts

    def parse_errorsummaries(self, artifacts):
        failures = {}
        harness_errors = []
        for name, content in sorted(artifacts.items()):
            if not name.endswith(ERRORSUMMARY_SUFFIX) or not content:
                continue
            try:
                summary_failures, summary_errors = parse_errorsummary(
                    content.decode("utf-8", errors="replace").splitlines()
                )
            except Exception as e:
                logger.warning(
                    "Failed to read test error summary",
                    task_id=self.id,
                    run_id=self.run_id,
                    artifact=name,
                    error=str(e),
                )
                continue

            for key, failure in summary_failures.items():
                if key in failures:
                    for line in failure.lines:
                        failures[key].add_line(line)
                elif len(failures) < MAX_FAILURES_PER_TASK:
                    failures[key] = failure
            harness_errors += summary_errors

        return failures, harness_errors[:MAX_ERROR_LINES]

    def parse_issues(self, artifacts, revision):
        if self.state != "failed":
            return []

        artifacts = artifacts or {}
        failures, harness_errors = self.parse_errorsummaries(artifacts)
        if failures:
            return [
                TestIssue(
                    analyzer=self,
                    revision=revision,
                    key=failure.key,
                    test=failure.test,
                    error_lines=failure.lines,
                )
                for failure in failures.values()
            ]

        lines = self.extract_log_errors(artifacts.get(LOG_ARTIFACT)) or harness_errors
        return [
            TestIssue(
                analyzer=self,
                revision=revision,
                key=("task", self.name),
                error_lines=lines,
            )
        ]
