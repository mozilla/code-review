# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

from __future__ import annotations

import os
import time
import urllib.parse
from pathlib import Path

import requests
import sentry_sdk
import structlog
from libmozdata.phabricator import PhabricatorAPI

from code_review_bot import InvalidRepository, InvalidTrigger, taskcluster
from code_review_bot.config import (
    PHABRICATOR_POLL_DELAYS,
    REPO_AUTOLAND,
    REPO_MOZILLA_CENTRAL,
    GetAppUserAgent,
    settings,
)
from code_review_bot.revisions.base import Revision

logger = structlog.get_logger(__name__)


def find_build_test_target(
    phabricator: PhabricatorAPI, lint_build_target_phid: str
) -> str | None:
    plan_phid = taskcluster.secrets.get("BUILD_TEST_PLAN_PHID")
    if not plan_phid:
        logger.error(
            "No build/test build plan configured, cannot find its build target",
            lint_build_target_phid=lint_build_target_phid,
        )
        raise Exception("Cannot find build/test build target")

    buildable = phabricator.find_target_buildable(lint_build_target_phid)
    diff_phid = buildable["fields"]["objectPHID"]
    assert diff_phid.startswith("PHID-DIFF-")

    try:
        builds = phabricator.search_build(
            buildable_phid=buildable["phid"], plans=[plan_phid]
        )
        if not builds:
            logger.info(
                "No build/test build exists for this diff",
                lint_build_target_phid=lint_build_target_phid,
                diff_phid=diff_phid,
                plan=plan_phid,
            )
            return None
        targets = phabricator.search_build_target(build_phid=builds[0]["phid"])
    except Exception as e:
        logger.error(
            "Failed to find the build/test build target",
            lint_build_target_phid=lint_build_target_phid,
            diff_phid=diff_phid,
            plan=plan_phid,
            error=str(e),
        )
        raise

    if not targets:
        logger.warning(
            "No build/test build target found",
            lint_build_target_phid=lint_build_target_phid,
            diff_phid=diff_phid,
            plan=plan_phid,
        )
        raise Exception("No build/test build target found")

    target_phid = max(targets, key=lambda target: target["id"])["phid"]
    logger.info(
        "Found build/test build target",
        lint_build_target_phid=lint_build_target_phid,
        diff_phid=diff_phid,
        target=target_phid,
    )
    return target_phid


class PhabricatorRevision(Revision):
    """
    A Phabricator revision to analyze and report on
    """

    def __init__(
        self,
        phabricator_id=None,
        phabricator_phid=None,
        diff_id=None,
        diff_phid=None,
        revision=None,
        diff=None,
        build_target_phid=None,
        head_changeset=None,
        base_changeset=None,
        head_repository=None,
        repository_try_name=None,
        base_repository=None,
        base_repository_conf=None,
        phabricator_repository=None,
        patch=None,
        url=None,
        repository_type="hg",
        path_prefix=None,
    ):
        super().__init__()

        # VCS of the repository holding the revision's content
        self.repository_type = repository_type

        # Identification
        self.phabricator_id = phabricator_id
        self.phabricator_phid = phabricator_phid
        self.diff_id = diff_id
        self.diff_phid = diff_phid
        self.build_target_phid = build_target_phid
        self.head_changeset = head_changeset
        self.base_changeset = base_changeset
        self.revision = revision
        self.diff = diff
        self.url = url

        # a try repo where the revision is stored
        self.head_repository = head_repository

        # the name of the try repo where the revision is stored
        self.repository_try_name = repository_try_name

        # the target repo where the patch may land
        self.base_repository = base_repository

        # the target repo configuration where the patch may land
        self.base_repository_conf = base_repository_conf

        # the phabricator repository payload for later identification
        self.phabricator_repository = phabricator_repository

        # Patch analysis
        self.patch = patch
        self.path_prefix = path_prefix

    def persistent_id(self):
        return self.phabricator_id

    @property
    def repository_slug(self):
        """Slug of the git repository holding that revision, used as local clone directory name"""
        from code_review_bot.git import build_repo_slug

        assert (
            self.repository_type == "git"
        ), "repository_slug is only available for git repositories"
        return build_repo_slug(self.base_repository)

    @property
    def namespaces(self):
        # Simplify repository names
        def repo_slug(url):
            if url.startswith("https://hg.mozilla.org/"):
                url = url[23:]
            else:
                # Strip the scheme from other (git) repository urls, as the
                # scheme separator is not a valid index namespace character
                url = urllib.parse.urlparse(url)._replace(scheme="").geturl()[2:]
            return url.replace("/", "_")

        out = []

        # Phabricator indexes
        if self.phabricator_id:
            out.append(f"phabricator.{self.phabricator_id}")
        if self.diff_id:
            out.append(f"phabricator.diff.{self.diff_id}")
        if self.phabricator_phid:
            out.append(f"phabricator.phabricator_phid.{self.phabricator_phid}")
        if self.diff_phid:
            out.append(f"phabricator.diffphid.{self.diff_phid}")

        # Phabricator revision indexes
        # Only head changeset is useful to uniquely identify the revision
        if self.head_repository and self.head_changeset:
            repo = repo_slug(self.head_repository)
            out.append(f"head_repo.{repo}.{self.head_changeset}")

        return out

    @property
    def from_autoland(self):
        return self.head_repository == REPO_AUTOLAND

    @property
    def from_mozilla_central(self):
        return self.head_repository == REPO_MOZILLA_CENTRAL

    def __repr__(self):
        if self.diff_phid:
            # Most revisions have a Diff from Phabricator
            return self.diff_phid or "Unidentified revision"
        elif self.head_changeset:
            # Autoland revisions have no diff
            return f"{self.head_changeset}@{self.head_repository}"
        else:
            # Fallback
            return "Unknown revision"

    def __str__(self):
        return f"Phabricator #{self.diff_id} - {self.diff_phid}"

    @staticmethod
    def from_try_decision_task(
        decision_task: dict, build_target_phid: str, phabricator: PhabricatorAPI
    ):
        """
        Load identifiers from Phabricator, using the remote task description
        """
        assert (
            build_target_phid is not None
        ), "Missing phabricator-build-target or phabricator-diff declaration"
        assert build_target_phid.startswith(
            "PHID-HMBT-"
        ), f"Build target PHID {build_target_phid} is invalid as it does not start with PHID-HMBT- prefix"

        # And get the diff from the phabricator api
        buildable = phabricator.find_target_buildable(build_target_phid)
        diff_phid = buildable["fields"]["objectPHID"]
        assert diff_phid.startswith("PHID-DIFF-")

        # Load diff details to get the diff revision
        # We also load the commits list in order to get the email of the author of the
        # patch for sending email if builds are failing.
        diffs = phabricator.search_diffs(
            diff_phid=diff_phid, attachments={"commits": True}
        )
        assert len(diffs) == 1, f"No diff available for {diff_phid}"
        diff = diffs[0]
        diff_id = diff["id"]
        phid = diff["revisionPHID"]

        revision = phabricator.load_revision(phid)

        # Load repository detailed information
        repos = phabricator.request(
            "diffusion.repository.search",
            constraints={"phids": [revision["fields"]["repositoryPHID"]]},
        )
        assert len(repos["data"]) == 1, "Repository not found on Phabricator"
        repository_conf = settings.find_repository(repos["data"][0]["fields"]["name"])

        # Load target patch from Phabricator for Try mode
        patch = phabricator.load_raw_diff(diff_id)

        # The parent decision task should exist
        assert decision_task is not None, "Missing parent decision task"
        logger.info("Found decision task", name=decision_task["metadata"]["name"])

        # Match the decision task environment to get the repository information
        decision_env = decision_task["payload"]["env"]
        head_repository = base_repository = head_changeset = base_changeset = (
            repository_try_name
        ) = None
        repository_type = "hg"
        for prefix in settings.decision_env_prefixes:
            head_repository_key = f"{prefix}_HEAD_REPOSITORY"
            base_repository_key = f"{prefix}_BASE_REPOSITORY"
            head_changeset_key = f"{prefix}_HEAD_REV"
            base_changeset_key = f"{prefix}_BASE_REV"
            if (
                head_repository_key not in decision_env
                or base_repository_key not in decision_env
                or head_changeset_key not in decision_env
                or base_changeset_key not in decision_env
            ):
                continue

            head_repository = decision_env[head_repository_key]
            base_repository = decision_env[base_repository_key]
            head_changeset = decision_env[head_changeset_key]
            base_changeset = decision_env[base_changeset_key]
            repository_type = decision_env.get(f"{prefix}_REPOSITORY_TYPE", "hg")
            repository_try_name = (
                urllib.parse.urlparse(head_repository)
                .path.rstrip("/")
                .rsplit("/", 1)[-1]
            )
            break

        # Check mercurial information were properly retrieved
        for attr in [
            head_repository,
            base_repository,
            head_changeset,
            base_changeset,
        ]:
            if attr is None:
                raise InvalidRepository("Missing mercurial information")

        # Build a revision without repositories as they are retrieved later
        # when analyzing the full task group
        return PhabricatorRevision(
            phabricator_id=revision["id"],
            phabricator_phid=phid,
            diff_id=diff_id,
            diff_phid=diff_phid,
            build_target_phid=build_target_phid,
            revision=revision,
            phabricator_repository=repos["data"][0],
            diff=diff,
            url="https://{}/D{}".format(phabricator.hostname, revision["id"]),
            patch=patch,
            head_changeset=head_changeset,
            base_changeset=base_changeset,
            head_repository=head_repository,
            repository_try_name=repository_try_name,
            base_repository=base_repository,
            repository_type=repository_type,
            path_prefix=repository_conf.path_prefix if repository_conf else None,
        )

    @staticmethod
    def from_decision_task(task: dict, phabricator: PhabricatorAPI):
        """
        Build a revision from a Mozilla decision task (e.g. from Autoland or Mozilla-central).
        No Phabricator reference nor diff is saved.
        """
        # Load repositories
        try:
            head_repository = task["payload"]["env"]["GECKO_HEAD_REPOSITORY"]
            base_repository = task["payload"]["env"]["GECKO_BASE_REPOSITORY"]
        except KeyError:
            name = task.get("metadata", {}).get("name")
            raise InvalidTrigger(
                f"Missing repository in task payload, task '{name}' probably not a build group"
            )

        # Check we support this repository
        if head_repository not in (
            REPO_AUTOLAND,
            REPO_MOZILLA_CENTRAL,
        ):
            raise InvalidRepository(f"Unsupported head repository {head_repository}")

        # Load mercurial changesets
        head_changeset = task["payload"]["env"]["GECKO_HEAD_REV"]
        base_changeset = task["payload"]["env"]["GECKO_BASE_REV"]

        return PhabricatorRevision(
            head_changeset=head_changeset,
            base_changeset=base_changeset,
            head_repository=head_repository,
            base_repository=base_repository,
        )

    @staticmethod
    def from_phabricator_trigger(
        build_target_phid: str, phabricator: PhabricatorAPI
    ) -> PhabricatorRevision | None:
        """
        Build a revision from a Harbormaster build target.
        Returns None when the revision is not public (the build cannot be loaded).
        """
        assert build_target_phid.startswith("PHID-HMBT-")

        # This is the very first call on Phabricator API for that build, so we need to retry
        # a few times as the revision may not be immediately public
        buildable = None
        tries = len(PHABRICATOR_POLL_DELAYS) + 1
        for i, delay in enumerate((*PHABRICATOR_POLL_DELAYS, None)):
            try:
                buildable = phabricator.find_target_buildable(build_target_phid)
                break
            except Exception as e:
                logger.info(
                    f"Failed to load Harbormaster build on try {i+1}/{tries}",
                    error=str(e),
                )
                if delay is not None:
                    time.sleep(delay)
        if buildable is None:
            logger.warning(
                "Failed to load Harbormaster build, no more tries left. "
                "The revision is probably not public, skipping it.",
                build_target_phid=build_target_phid,
            )
            sentry_sdk.metrics.count(
                "phabricator:harbormaster:no_access",
                1,
                attributes={
                    "build_target_phid": build_target_phid,
                },
            )
            return None

        diff_phid = buildable["fields"]["objectPHID"]
        assert diff_phid.startswith("PHID-DIFF-")

        # Load diff details to get the diff revision
        # We also load the commits list in order to get the email of the author of the
        # patch for sending email if builds are failing.
        diffs = phabricator.search_diffs(
            diff_phid=diff_phid, attachments={"commits": True}
        )
        assert len(diffs) == 1, f"No diff available for {diff_phid}"
        diff = diffs[0]
        logger.info("Found diff", id=diff["id"], phid=diff["phid"])
        revision_phid = diff["revisionPHID"]

        # Load revision details from Phabricator
        revision = phabricator.load_revision(revision_phid)
        logger.info("Found revision", id=revision["id"], phid=revision["phid"])

        # Lookup repository details and match with a known repo from configuration
        repo_phid = revision["fields"]["repositoryPHID"]
        repos = phabricator.request(
            "diffusion.repository.search", constraints={"phids": [repo_phid]}
        )
        assert (
            len(repos["data"]) == 1
        ), f"No repository found on Phabricator for {repo_phid}"
        phab_repo = repos["data"][0]
        repo_name = phab_repo["fields"]["name"]
        repository = settings.find_repository(repo_name)
        if repository is None:
            raise Exception(
                f"No repository found in configuration for {repo_name} - {repo_phid}"
            )
        logger.info("Found repository", name=repo_name, phid=repo_phid)

        # A Mercurial repository can route some of its revisions to a Git
        # repository while migrating (see git_rollout in the configuration)
        git_repository = settings.git_rollout_repository(
            repository, revision["fields"]["authorPHID"], revision["id"]
        )
        if git_repository is not None:
            repository = git_repository

        return PhabricatorRevision(
            phabricator_id=revision["id"],
            phabricator_phid=revision_phid,
            diff_id=diff["id"],
            diff_phid=diff["phid"],
            diff=diff,
            build_target_phid=build_target_phid,
            url="https://{}/D{}".format(phabricator.hostname, revision["id"]),
            revision=revision,
            base_changeset="default",
            base_repository=repository.url,
            base_repository_conf=repository,
            phabricator_repository=phab_repo,
            repository_try_name=repository.try_name,
            repository_type=repository.repo_type,
        )

    def load_file(self, path):
        """
        Load a file content at current revision from remote HGMO
        """
        # Check in hgmo cache first
        cache_path = os.path.join(settings.hgmo_cache, path)
        if Path(settings.hgmo_cache) not in Path(cache_path).resolve().parents:
            logger.info("Element is not valid for caching, skipping", path=path)
            return

        if os.path.exists(cache_path):
            with open(cache_path) as f:
                return f.read()

        # Retrieve remote file
        url = urllib.parse.urljoin(
            "https://hg.mozilla.org",
            f"{self.head_repository}/raw-file/{self.head_changeset}/{path}",
        )
        logger.info("Downloading HGMO file", url=url)

        try:
            response = requests.get(url, headers=GetAppUserAgent())
            response.raise_for_status()
        except requests.exceptions.HTTPError as e:
            if e.response.status_code == 404:
                logger.warning("Failed to download file", path=path)
                # Consider as empty content if the file is not found
                return None
            else:
                # When encountering another HTTP error, raise the issue
                raise e

        # Store in cache
        content = response.content.decode("utf-8")
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        with open(cache_path, "w") as f:
            f.write(content)

        return content

    @property
    def is_blacklisted(self):
        """Check if the revision author is in the black-list"""
        author = settings.user_blacklist.get(self.revision["fields"]["authorPHID"])
        if author is None:
            return False

        logger.info(
            "Phabricator revision from a blacklisted user", revision=self, author=author
        )
        return True

    @property
    def bugzilla_id(self):
        if self.revision is None:
            return None
        try:
            return int(self.revision["fields"].get("bugzilla.bug-id"))
        except (TypeError, ValueError):
            logger.info("No bugzilla id available for this revision")
            return None

    @property
    def title(self):
        if self.revision:
            return self.revision["fields"].get("title")
        if self.head_changeset is None:
            return None
        title = f"Changeset {self.head_changeset[:12]}"
        if self.head_repository:
            title += f" ({self.head_repository})"
        return title

    def as_dict(self):
        """
        Outputs a serializable representation of this revision
        """
        return {
            "diff_phid": self.diff_phid,
            "phid": self.phabricator_phid,
            "diff_id": self.diff_id,
            "id": self.phabricator_id,
            "url": self.url,
            "has_clang_files": self.has_clang_files,
            # Extra infos for frontend
            "title": self.title,
            "bugzilla_id": self.bugzilla_id,
            # Extra infos for backend
            "repository": self.head_repository,
            "target_repository": self.base_repository,
            "mercurial_revision": self.head_changeset,
            # New names that should be used instead of the old
            # repository, target_repository and mercurial_revision ones
            "head_repository": self.head_repository,
            "base_repository": self.base_repository,
            "head_changeset": self.head_changeset,
            "base_changeset": self.base_changeset,
        }

    def serialize(self):
        """
        Outputs a tuple of dicts for revision and diff sent to backend
        """
        revision = {
            "provider": "phabricator",
            "provider_id": self.phabricator_id,
            "title": self.title,
            "bugzilla_id": self.bugzilla_id,
            "base_repository": self.base_repository,
            "head_repository": self.head_repository,
            "base_changeset": self.base_changeset,
            "head_changeset": self.head_changeset,
        }
        diff = {
            "id": self.diff_id,
            "provider_id": self.diff_phid,
            "mercurial_hash": self.head_changeset,
            "repository": self.head_repository,
        }

        return revision, diff
