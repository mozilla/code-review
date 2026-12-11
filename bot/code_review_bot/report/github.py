# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

import structlog

from code_review_bot.analysis import AnalysisMode
from code_review_bot.report.base import Reporter, format_build_errors
from code_review_bot.revisions import GithubRevision
from code_review_bot.sources.github import (
    GITHUB_COMMENT_LIMIT,
    GithubClient,
    ReviewEvent,
)
from code_review_bot.tasks.test import intermittent_note

logger = structlog.get_logger(__name__)


class GithubReporter(Reporter):
    # Auth to Github using a configuration (from Taskcluster secret)

    def __init__(self, configuration={}, *args, **kwargs):
        for key in ("client_id", "private_key_pem", "installation_id"):
            if not configuration.get(key):
                raise Exception(f"Missing github reporter configuration key {key}")

        self.github_client = GithubClient.from_configuration(configuration)

        self.analyzers_skipped = configuration.get("analyzers_skipped", [])
        assert isinstance(
            self.analyzers_skipped, list
        ), "analyzers_skipped must be a list"

    def publish(
        self, issues, revision, task_failures, notices, reviewers, analysis_mode
    ):
        """
        Publish issues on a Github pull request.
        """
        if not isinstance(revision, GithubRevision):
            logger.info(
                "Skipping github reporting, only available for Github revisions"
            )
            return
        if not self.github_client:
            logger.error(
                "Github API client is not initialized, skipping Github reporting"
            )
            return

        if reviewers:
            logger.warn(
                f"These reviewer groups should be assigned, but it's not yet possible on Github: {', '.join(reviewers)}"
            )

        # Avoid publishing a patch from a de-activated analyzer
        publishable_issues = [
            issue
            for issue in issues
            if issue.is_publishable()
            and issue.analyzer.name not in self.analyzers_skipped
        ]

        if analysis_mode == AnalysisMode.Lint:
            # Remove any earlier review to get a clean state; doesn't affect the BuildTest path
            # because that only posts a comment, not inline reviews.
            nb_dismissed = self.github_client.cleanup_pr(revision)

            if publishable_issues:
                messages = [
                    f"{len(publishable_issues)} issue{'s' if len(publishable_issues) > 1 else ''} "
                    f"{'have' if len(publishable_issues) > 1 else 'has'} "
                    "been found in this revision."
                ]

                # Issues that are not in patch cannot be published directly through a Github review
                issues_in_patch_files = [
                    issue for issue in publishable_issues if issue.in_touched_files
                ]
                issues_outside_patch_files = [
                    issue for issue in publishable_issues if not issue.in_touched_files
                ]
                if issues_outside_patch_files:
                    # Mention issues outside of the patch in the review main comment, after a new line
                    messages.append("")
                    messages.append(
                        f"{len(issues_outside_patch_files)} issue{'s' if len(issues_outside_patch_files) > 1 else ''} "
                        f"{'are' if len(issues_outside_patch_files) > 1 else 'is'} located outside of the files "
                        "touched by the patch:"
                    )
                    for issue in issues_outside_patch_files:
                        if issue.line:
                            messages.append(
                                f"* `{issue.path}:{issue.line}` {issue.as_text()}"
                            )
                        else:
                            messages.append(f"* `{issue.path}` {issue.as_text()}")

                # Publish a review summarizing detected, unresolved and closed issues
                self.github_client.publish_review(
                    issues=issues_in_patch_files,
                    revision=revision,
                    message="\n".join(messages),
                    event=ReviewEvent.RequestChanges,
                )
            else:
                # Publish a comment, mentioning if previous issues were cleared up
                logger.info(
                    "No publishable issue, posting a standalone comment",
                    nb_dismissed=nb_dismissed,
                )
                if nb_dismissed > 0:
                    message = (
                        "Previous issues have been fixed. This pull request is :ok:"
                    )
                else:
                    message = "No new issues detected. This pull request is :ok:"

                self.github_client.publish_comment(
                    revision=revision,
                    message=message,
                )
        else:
            if publishable_issues:
                header = (
                    f"{len(publishable_issues)} build or test issue{'s' if len(publishable_issues) > 1 else ''} "
                    f"{'have' if len(publishable_issues) > 1 else 'has'} "
                    "been found in this revision."
                )
                if any(issue.is_test_failure() for issue in publishable_issues):
                    header += f"\n{intermittent_note(revision)}"
                errors = format_build_errors(
                    publishable_issues,
                    GITHUB_COMMENT_LIMIT - len(header) - 1,
                    collapsible=True,
                )
                self.github_client.publish_review(
                    issues=publishable_issues,
                    revision=revision,
                    message=f"{header}\n{errors}",
                    event=ReviewEvent.RequestChanges,
                )
