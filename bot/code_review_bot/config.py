# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.


import atexit
import collections
import fnmatch
import importlib.metadata
import os
import shutil
import tempfile
from pathlib import Path

import structlog

from code_review_bot.analysis import AnalysisMode

REPO_MOZILLA_CENTRAL = "https://hg.mozilla.org/mozilla-central"
REPO_AUTOLAND = "https://hg.mozilla.org/integration/autoland"

# Delays (in seconds) between checks while waiting for a Phabricator build to be available.
# Short at first as builds usually become available quickly, for a total of ~2.5 minutes.
PHABRICATOR_POLL_DELAYS = (2, 3, 5, 10, 15, 25, 30, 30, 30)

logger = structlog.get_logger(__name__)

TaskCluster = collections.namedtuple(
    "TaskCluster", "results_dir, task_id, run_id, local"
)
RepositoryConf = collections.namedtuple(
    "RepositoryConf",
    "name, try_name, url, try_url, decision_env_prefix, ssh_user, repo_type, head_branch, git_rollout, path_prefix, tests_rollout",
    # repo_type is optional and defaults to Mercurial so existing repository
    # secrets keep working; set it to "git" to push to a Git remote instead.
    # head_branch is optional and only used by Git repositories: a branch
    # template rendered per build (e.g. "dev/code-review/D{revision_id}-{diff_id}"),
    # so each environment can pick its own branch naming pattern.
    # git_rollout is optional and only used by Mercurial repositories: a dict
    # with the name of a Git repository of the same list under "repository",
    # the Phabricator "usernames" whose revisions are routed to it and a
    # "percentage" (0-100) of the other revisions routed to it as well.
    # path_prefix is optional: path of the repository within the analyzed tree
    # (e.g. "comm/").
    defaults=("hg", None, None, None, None),
)


def GetAppUserAgent():
    return {"user-agent": f"code-review-bot/{settings.version}"}


class Settings:
    def __init__(self):
        self.config = {
            "cpp_extensions": frozenset([".c", ".cpp", ".cc", ".cxx", ".m", ".mm"]),
            "cpp_header_extensions": frozenset([".h", ".hh", ".hpp", ".hxx"]),
            "java_extensions": frozenset([".java"]),
            "idl_extensions": frozenset([".idl"]),
            "js_extensions": frozenset([".js", ".jsm"]),
        }
        self.app_channel = None
        self.taskcluster = None
        self.try_group_id = None
        self.generic_group_id = None
        self.phabricator_build_target = None
        self.analysis_mode = None
        self.repositories = []
        self.decision_env_prefixes = []

        # Max number of issues published to the backend at a time during the ingestion of a revision
        self.bulk_issue_chunks = 100

        # Number of concurrent requests made to the code review backend
        self.backend_parallel_requests = 8

        # Number of concurrent requests made to Taskcluster
        self.taskcluster_parallel_requests = 8

        # Cache to store file-by-file from HGMO Rest API
        self.hgmo_cache = tempfile.mkdtemp(suffix="hgmo")

        # Files extracted from the local mercurial repository
        self.mercurial_files = tempfile.mkdtemp(suffix="mercurial-files")

        # Cache to store whole repositories
        self.mercurial_cache = None
        self.git_cache = None
        # Repository URLs for which the fallback checkout path has been logged
        self.mercurial_cache_fallback_logged = set()

        # SSH Key used to push on try
        self.ssh_key = None

        # GitHub App credentials used to push on Git try repositories
        self.github = {}

        # List of users that should trigger a new analysis
        # Indexed by their Phabricator ID
        self.user_blacklist = {}

        # Users whose revisions are routed to a Git repository during a rollout
        # Indexed by repository name, then by their Phabricator ID
        self.git_rollout_users = {}

        self.tests_rollout_users = {}

        # Always cleanup at the end of the execution
        atexit.register(self.cleanup)
        # caching the versions of the app
        self.version = importlib.metadata.version("code-review-bot")

    def setup(
        self,
        app_channel,
        allowed_paths,
        repositories,
        ssh_key=None,
        mercurial_cache=None,
        git_cache=None,
        backend_parallel_requests=None,
        taskcluster_parallel_requests=None,
        github=None,
    ):
        # Detect source from env
        # publication mode for builds & tests (we're looking at an entire
        # task group)
        if "TRY_TASK_GROUP_ID" in os.environ:
            self.try_group_id = os.environ["TRY_TASK_GROUP_ID"]
            mode = os.environ.get("ANALYSIS_MODE")
            if mode is None:
                raise Exception("ANALYSIS_MODE must be set in the env!")
            try:
                self.analysis_mode = AnalysisMode[mode]
            except KeyError:
                raise Exception(f"Invalid ANALYSIS_MODE: {mode}")
        # ingestion mode for production branches
        elif "GENERIC_TASK_GROUP_ID" in os.environ:
            self.generic_group_id = os.environ["GENERIC_TASK_GROUP_ID"]
        # analysis mode; we're kicking off a new run from a phabricator diff
        # update
        elif "PHABRICATOR_BUILD_TARGET" in os.environ:
            # Setup trigger mode using Phabricator information
            self.phabricator_build_target = os.environ["PHABRICATOR_BUILD_TARGET"]
            assert self.phabricator_build_target.startswith(
                "PHID-HMBT"
            ), f"Not a phabrication build target PHID: {self.phabricator_build_target}"
            mode = os.environ.get("ANALYSIS_MODE")
            if mode is None:
                raise Exception("ANALYSIS_MODE must be set in the env!")
            try:
                self.analysis_mode = AnalysisMode[mode]
            except KeyError:
                raise Exception(f"Invalid ANALYSIS_MODE: {mode}")
        else:
            raise Exception("Only TRY mode is supported")

        self.app_channel = app_channel

        # Save Taskcluster ID for logging
        if "TASK_ID" in os.environ and "RUN_ID" in os.environ:
            self.taskcluster = TaskCluster(
                "/tmp/results", os.environ["TASK_ID"], os.environ["RUN_ID"], False
            )
        else:
            self.taskcluster = TaskCluster(
                tempfile.mkdtemp(), "local instance", 0, True
            )

        if not os.path.isdir(self.taskcluster.results_dir):
            os.makedirs(self.taskcluster.results_dir)

        if "BULK_ISSUE_CHUNKS" in os.environ:
            self.bulk_issue_chunks = int(os.environ["BULK_ISSUE_CHUNKS"])

        if backend_parallel_requests is not None:
            self.backend_parallel_requests = int(backend_parallel_requests)
            assert self.backend_parallel_requests > 0, "Invalid parallel requests"

        if taskcluster_parallel_requests is not None:
            self.taskcluster_parallel_requests = int(taskcluster_parallel_requests)
            assert self.taskcluster_parallel_requests > 0, "Invalid parallel requests"

        # Save allowed paths
        assert isinstance(allowed_paths, list)
        assert all(map(lambda p: isinstance(p, str), allowed_paths))
        self.allowed_paths = allowed_paths

        # Build available repositories from secret
        def build_conf(nb, repo):
            assert isinstance(
                repo, dict
            ), "Repository configuration #{nb+1} is not a dict"
            data = {}
            for key in RepositoryConf._fields:
                if key in repo:
                    data[key] = repo[key]
                elif key in RepositoryConf._field_defaults:
                    # Optional field, fall back to its default (e.g. repo_type)
                    data[key] = RepositoryConf._field_defaults[key]
                else:
                    raise AssertionError(
                        f"Missing key {key} in repository configuration #{nb+1}"
                    )
            prefix = data["path_prefix"]
            if prefix is not None:
                assert isinstance(prefix, str) and prefix.strip(
                    "/"
                ), f"path_prefix of repository {data['name']} must be a directory"
                data["path_prefix"] = prefix.strip("/") + "/"
            return RepositoryConf(**data)

        self.repositories = [build_conf(i, repo) for i, repo in enumerate(repositories)]
        assert self.repositories, "No repositories available"
        self.git_rollout_users = {}

        # A rollout must point to a Git repository of the same list
        known_repos = {repo.name: repo for repo in self.repositories}
        for repo in self.repositories:
            self.validate_rollout(repo, "git_rollout")
            rollout = repo.git_rollout
            if rollout is None:
                continue
            assert (
                repo.repo_type == "hg"
            ), f"git_rollout of repository {repo.name} only applies to Mercurial"
            target = known_repos.get(rollout.get("repository"))
            assert (
                target is not None and target.repo_type == "git"
            ), f"git_rollout of repository {repo.name} must name a known Git repository"

        self.tests_rollout_users = {}
        for repo in self.repositories:
            self.validate_rollout(repo, "tests_rollout")

        # Save prefixes for decision environment variables
        self.decision_env_prefixes = [
            repo.decision_env_prefix for repo in self.repositories
        ]

        # Store mercurial cache path
        if mercurial_cache is not None:
            self.mercurial_cache = Path(mercurial_cache)
            assert (
                self.mercurial_cache.exists()
            ), f"Mercurial cache does not exist {self.mercurial_cache}"
            logger.info("Using mercurial cache", path=self.mercurial_cache)

            # Save ssh key when mercurial cache is enabled
            self.ssh_key = ssh_key

        # Store github cache path
        if git_cache is not None:
            self.git_cache = Path(git_cache)
            assert (
                self.git_cache.exists()
            ), f"Github cache does not exist {self.git_cache}"
            logger.info("Using Github cache", path=self.mercurial_cache)
        else:
            # Fallback to mercurial cache to ease migration on production systems
            self.git_cache = self.mercurial_cache

        self.github = github or {}

    def load_user_blacklist(self, usernames, phabricator_api):
        """
        Load all black listed users from Phabricator API
        """
        self.user_blacklist = {
            user["phid"]: user["fields"]["username"]
            for user in phabricator_api.search_users(
                constraints={"usernames": usernames}
            )
        }
        logger.info("Blacklisted users", names=self.user_blacklist.values())

    @staticmethod
    def validate_rollout(repo, field):
        rollout = getattr(repo, field)
        if rollout is None:
            return
        assert isinstance(
            rollout, dict
        ), f"{field} of repository {repo.name} is not a dict"
        usernames = rollout.get("usernames", [])
        assert isinstance(usernames, list) and all(
            isinstance(username, str) for username in usernames
        ), f"{field} usernames of repository {repo.name} must be a list of strings"
        percentage = rollout.get("percentage", 0)
        assert (
            isinstance(percentage, int) and 0 <= percentage <= 100
        ), f"{field} percentage of repository {repo.name} must be between 0 and 100"

    def load_rollout_users(self, phabricator_api, field, message):
        users = {}
        for repo in self.repositories:
            usernames = (getattr(repo, field) or {}).get("usernames")
            if not usernames:
                continue
            users[repo.name] = {
                user["phid"]: user["fields"]["username"]
                for user in phabricator_api.search_users(
                    constraints={"usernames": usernames}
                )
            }
            logger.info(message, repository=repo.name, names=users[repo.name].values())
        return users

    @staticmethod
    def rollout_reason(rollout, users, author_phid, revision_id):
        if not rollout:
            return None
        if author_phid in users:
            return "author"
        percentage = rollout.get("percentage", 0)
        if int(revision_id) * percentage % 100 < percentage:
            return "percentage"
        return None

    def load_git_rollout_users(self, phabricator_api):
        """
        Load the users routed to a Git repository by a rollout from Phabricator API
        """
        self.git_rollout_users = self.load_rollout_users(
            phabricator_api, "git_rollout", "Users routed to Git"
        )

    def find_repository(self, name):
        """The configured repository with that name, None when unknown"""
        return next((repo for repo in self.repositories if repo.name == name), None)

    def load_tests_rollout_users(self, phabricator_api):
        self.tests_rollout_users = self.load_rollout_users(
            phabricator_api, "tests_rollout", "Users running tests"
        )

    def tests_enabled(self, repository, author_phid, revision_id):
        reason = self.rollout_reason(
            repository.tests_rollout,
            self.tests_rollout_users.get(repository.name, {}),
            author_phid,
            revision_id,
        )
        if reason is None:
            return False
        logger.info(
            "Running tests on the revision",
            repository=repository.name,
            revision=revision_id,
            reason=reason,
        )
        return True

    def git_rollout_repository(self, repository, author_phid, revision_id):
        """
        Get the Git repository a revision is routed to by the rollout of its
        Mercurial repository, or None to keep using that repository.
        Users listed in the rollout always go to Git, then the percentage is
        applied on the revision id so a revision keeps its backend across diffs.
        """
        rollout = repository.git_rollout
        reason = self.rollout_reason(
            rollout,
            self.git_rollout_users.get(repository.name, {}),
            author_phid,
            revision_id,
        )
        if reason is None:
            return None
        target = self.find_repository(rollout["repository"])
        logger.info(
            "Routing revision to the Git repository",
            repository=target.name,
            revision=revision_id,
            reason=reason,
        )
        return target

    def __getattr__(self, key):
        if key not in self.config:
            raise AttributeError
        return self.config[key]

    @property
    def on_production(self):
        """
        Are we running on production ?
        """
        return self.app_channel == "production" and self.taskcluster.local is False

    def mercurial_cache_checkout(self, repository_url: str | None) -> Path | None:
        """
        When local mercurial cache is enabled, path to the checkout of a repository.
        Configured repositories use the same directory as the analysis task
        (named after the repository), so the working copy is shared between
        analysis and publication tasks running on the same worker.
        """
        if self.mercurial_cache is None:
            return None

        if repository_url:
            for repository in self.repositories:
                if repository.url.rstrip("/") == repository_url.rstrip("/"):
                    return self.mercurial_cache / repository.name

        # Log only once per URL, as this is called for every issue
        if repository_url not in self.mercurial_cache_fallback_logged:
            self.mercurial_cache_fallback_logged.add(repository_url)
            logger.warning(
                "Repository is not configured, not sharing its checkout with the analysis task",
                url=repository_url,
            )

        return self.mercurial_cache / "checkout"

    @property
    def mercurial_cache_files(self):
        """
        When local mercurial cache is enabled, path to the files extracted from the
        repository (only those needed to build the issues hashes)
        This is a temporary directory, as the cache is persisted across tasks
        """
        if self.mercurial_cache is None:
            return
        return Path(self.mercurial_files)

    @property
    def mercurial_cache_sharebase(self):
        """
        When local mercurial cache is enabled, path to the shared folder for robust checkout
        """
        if self.mercurial_cache is None:
            return
        return self.mercurial_cache / "shared"

    def is_allowed_path(self, path):
        """
        Is this path allowed for reporting ?
        """
        return any([fnmatch.fnmatch(path, rule) for rule in self.allowed_paths])

    def cleanup(self):
        shutil.rmtree(self.hgmo_cache)
        shutil.rmtree(self.mercurial_files)

    @property
    def taskcluster_url(self):
        """
        Build the current taskcluster task url
        """
        if self.taskcluster is None or self.taskcluster.local:
            return

        return f"https://firefox-ci-tc.services.mozilla.com/tasks/{self.taskcluster.task_id}"


# Shared instance
settings = Settings()
