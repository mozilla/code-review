# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

import asyncio
import base64
import os
import re
import subprocess
import tempfile
import threading
from functools import lru_cache
from urllib.parse import urlparse

import structlog
from git import Repo
from git.exc import GitCommandError
from libmozdata.phabricator import PhabricatorPatch
from simple_github import AppAuth, AppInstallationAuth

from code_review_bot.vcs import BaseRepository, BaseWorker

logger = structlog.getLogger(__name__)

# Default author for commits without explicit Phabricator author data, and the
# committer for all bot-created commits. Matches the Mercurial worker.
DEFAULT_AUTHOR_NAME = "code review bot"
DEFAULT_AUTHOR_EMAIL = "release-mgmt-analysis@mozilla.com"

# Matches a trailing "Weekday Mon DD HH:MM:SS YYYY +ZZZZ" timestamp that some
# Phabricator/Mercurial raw diffs append to the ---/+++ header lines. `git apply`
# would treat it as part of the filename, so it is stripped before applying.
DIFF_HEADER_TIMESTAMP = re.compile(
    r"[ \t]+\w{3}\s+\w{3}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\s+\d{4}\s+[+-]\d{4}\s*$"
)

# Number of paths or object ids handed to one git command
OBJECTS_CHUNK = 500


def build_repo_slug(repo_url):
    """
    Build a slug from a github repository url
    mozilla-firefox/firefox would become mozilla-firefox_firefox
    This method copies the automatic slug creation in backend's RepositoryGetOrCreateField serializer field.
    """
    parts = urlparse(repo_url)
    assert parts.netloc == "github.com", "Only github repositories are supported"

    path = parts.path.lstrip("/")
    if path.endswith(".git"):
        path = path[:-4]

    return path.replace("/", "_")


def ensure_remote(repo, name, url):
    """Return the remote `name` of `repo` pointing at `url`, creating or
    updating it as needed."""
    try:
        remote = repo.remotes[name]
    except IndexError:
        return repo.create_remote(name, url)
    if remote.url != url:
        logger.info("Update remote url", remote=name, url=url)
        remote.set_url(url)
    return remote


def chunks(items):
    for start in range(0, len(items), OBJECTS_CHUNK):
        yield items[start : start + OBJECTS_CHUNK]


def tree_blobs(repo, revision, paths):
    """Object ids of the files among `paths` in `revision`. A directory is
    left out (listing it would bring its whole content), so are the paths
    that cannot be part of a tree."""
    candidates = [
        path for path in paths if path and not path.startswith("/") and ".." not in path
    ]
    wanted = set(candidates)
    blobs = []
    for chunk in chunks(candidates):
        out = repo.git.ls_tree("-r", "-z", revision, "--", *chunk)
        for entry in out.split("\0"):
            if not entry:
                continue
            info, _, path = entry.partition("\t")
            _, type_, oid = info.split()
            if type_ == "blob" and path in wanted:
                blobs.append(oid)
    return blobs


def missing_objects(repo, oids):
    """The object ids among `oids` that a partial clone has not fetched yet,
    found without fetching them."""
    missing = []
    for chunk in chunks(oids):
        out = repo.git.rev_list("--objects", "--missing=print", "--no-walk", *chunk)
        missing.extend(line[1:] for line in out.splitlines() if line.startswith("?"))
    return missing


def prefetch_blobs(repo, remote, revision, paths):
    """Fetch in one round trip the contents of the files `paths` of
    `revision` that a blob-less clone has not got: Git would fetch them one by
    one when they are first read, which takes minutes for a few hundred files.
    Best effort, a failure leaves that lazy fetch in charge."""
    try:
        missing = missing_objects(repo, tree_blobs(repo, revision, paths))
        if not missing:
            return 0
        logger.info("Fetch file contents", remote=remote, blobs=len(missing))
        # The command Git runs itself to fetch promised objects
        for chunk in chunks(missing):
            repo.git(c="fetch.negotiationAlgorithm=noop").fetch(
                "--no-tags",
                "--no-write-fetch-head",
                "--recurse-submodules=no",
                "--filter=blob:none",
                remote,
                *chunk,
            )
        return len(missing)
    except GitCommandError as e:
        logger.warning("Failed to fetch file contents ahead", error=str(e))
        return 0


class GitFiles:
    """
    Files of one revision read from a local repository through a single
    `git cat-file --batch` process, with no working tree: a file is read
    when an issue needs it and kept for the next one, a path that is not a
    file of the revision reads as None. The blobs a partial clone lacks are
    fetched by Git on the way.
    """

    def __init__(self, repo_dir, revision):
        self.repo_dir = str(repo_dir)
        self.revision = revision
        self._process = None
        self._lock = threading.Lock()
        self._contents = {}

    def read(self, path):
        """Content of the file as bytes, None for a missing path or a directory"""
        if path not in self._contents:
            content = None
            # A path out of the tree ends the git process, a newline would
            # be read as a second request
            if (
                path
                and not path.startswith("/")
                and ".." not in path.split("/")
                and "\n" not in path
            ):
                with self._lock:
                    content = self._request(path)
            self._contents[path] = content
        return self._contents[path]

    def _request(self, path):
        if self._process is None:
            self._process = subprocess.Popen(
                ["git", "cat-file", "--batch"],
                cwd=self.repo_dir,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
        try:
            self._process.stdin.write(f"{self.revision}:{path}\n".encode())
            self._process.stdin.flush()
            header = self._process.stdout.readline()
        except (BrokenPipeError, ValueError) as e:
            logger.warning("Failed to read file from git", path=path, error=str(e))
            self.close()
            return None
        if not header or header.endswith(b" missing\n"):
            return None
        # "<oid> <type> <size>", then the object followed by a newline
        _, type_, size = header.split()
        content = self._process.stdout.read(int(size) + 1)[:-1]
        return content if type_ == b"blob" else None

    def read_text(self, path):
        """Content of the file decoded as UTF-8, with replacement characters
        where it is not valid UTF-8, so hashes of UTF-8 files are unchanged
        and no file crashes the hashing"""
        content = self.read(path)
        if content is None:
            return None
        return content.decode("utf-8", errors="replace")

    def exists(self, path):
        return self.read(path) is not None

    def close(self):
        if self._process is not None:
            try:
                self._process.stdin.close()
            except OSError:
                pass
            self._process.wait()
            self._process = None


@lru_cache(maxsize=None)
def git_files(repo_dir, revision):
    """The reader of the files of `revision` in the repository at `repo_dir`,
    one per revision for the run so every issue shares its git process"""
    return GitFiles(repo_dir, revision)


def git_clone(base_repository, head_repository, revision, destination, paths=None):
    """
    Make the files of a pushed commit readable under destination/<base slug>
    through `GitFiles`, like `cat_files` extracts them for Mercurial: issue
    hashes and file existence checks read them from there, nothing is checked
    out.

    The commit is fetched by SHA from the head repository with depth 1: there
    is no need for the history, and a later force push on the same branch (the
    other analysis mode of the diff, a re-fired build) leaves it unreachable
    from any ref while GitHub still serves it by SHA, as a Mercurial try head
    stays addressable by hash. The fetch leaves the file contents out: those
    of `paths` (the files the issues point at) are fetched in one round trip,
    any other file when it is first read, so a 10 GB repository costs seconds.
    An existing repository is reused.
    """
    base_slug = build_repo_slug(base_repository)
    head_slug = build_repo_slug(head_repository)

    path = destination / base_slug
    if path.exists() and (path / ".git").is_dir():
        logger.info("Use existing repo", path=path)
        repo = Repo(path)
        # Drop the working tree a previous run may have left: no file is read
        # from it
        repo.git.read_tree("--empty")
        repo.git.clean("-fdxq")
    else:
        logger.info("Init git repository", path=path)
        repo = Repo.init(path)

    ensure_remote(repo, "origin", base_repository)
    head = ensure_remote(repo, head_slug, head_repository)

    logger.info("Fetch remote head", url=head.url, revision=revision)
    repo.git.fetch("--depth=1", "--filter=blob:none", head_slug, revision)
    # Nothing below needs HEAD, the files are read as <revision>:<path>; HEAD
    # is still detached on the commit so the cache directory names the
    # analysed revision (git log, git show) when a worker is inspected, for
    # the cost of one ref update
    repo.git.update_ref("--no-deref", "HEAD", revision)

    if paths:
        prefetch_blobs(repo, head_slug, revision, sorted(set(paths)))

    return repo


class GitRepository(BaseRepository):
    """
    A Git repository with credentials to push a patch stack to a remote
    (e.g. a GitHub "try" repository).

    Notable differences from the Mercurial implementation:
    - the base revision is already a Git hash, so there is no Lando ``git2hg`` lookup;
    - one repository holds many branches, so the branch the patches apply on
      is part of the configuration (``default_revision``) instead of a default;
    - pushes are authenticated over HTTPS with a short-lived GitHub App
      installation token generated at push time and sent as an HTTP header.
    """

    def __init__(self, config, cache_root):
        super().__init__(config, cache_root)

        # Branch template pushed to the remote try repository, rendered per
        # build so two analyses never push the same branch, not even two
        # diffs of one revision. Supported placeholders: {revision_id}, {diff_id}
        self.head_branch = (
            config.get("head_branch") or "code-review/D{revision_id}-{diff_id}"
        )
        self.push_branch = None

        # GitHub App credentials used to generate short-lived push tokens
        self.github_app_id = config.get("github_app_id")
        self.github_app_privkey = config.get("github_app_privkey")
        self._github_token = None

        # Hash of the commit the current build's patches are applied on,
        # recorded by apply_build() and handed to the decision task
        self.base_commit = None

    @property
    def repo(self):
        """Lazily open the local Git repository."""
        if self._repo is None:
            logger.info(f"Git open {self.dir}")
            self._repo = Repo(self.dir)
        return self._repo

    @property
    def default_revision(self):
        """Tip of the branch the patches apply on, as last fetched from origin
        so it follows upstream across builds."""
        return f"origin/{self.branch}"

    @default_revision.setter
    def default_revision(self, branch):
        # The branch the revision was submitted to: with every branch in one
        # repository, no default is safe
        if not branch:
            raise ValueError(
                f"Repository {self.name} needs the branch the patches apply on"
            )
        self.branch = branch

    def github_token(self):
        """Short-lived GitHub App installation token for the try repository.

        Generated on first use and cached for the run (a bot run is well within
        the one hour validity of installation tokens).
        """
        if self._github_token is None:
            assert (
                self.github_app_id and self.github_app_privkey
            ), "Missing GitHub App credentials"
            self._github_token = asyncio.run(self._generate_github_token())
        return self._github_token

    async def _generate_github_token(self):
        parts = urlparse(self.try_url)
        assert (
            parts.netloc == "github.com"
        ), "GitHub App tokens only support github.com repositories"
        path = parts.path.strip("/").removesuffix(".git")
        owner, _, repo = path.partition("/")
        auth = AppInstallationAuth(
            AppAuth(self.github_app_id, self.github_app_privkey),
            owner,
            repositories=[repo],
        )
        try:
            return await auth.get_token()
        finally:
            await auth.close()

    def push_environment(self, url):
        """Environment variables authenticating Git commands on an HTTPS url.

        The installation token travels as an Authorization header, configured
        through the environment like actions/checkout does, so it never shows
        up on a command line nor in the error messages built from one.
        Other urls (e.g. local paths in the test suite) need no credentials.
        """
        parts = urlparse(url)
        if parts.scheme not in ("http", "https"):
            return {}
        credentials = base64.b64encode(
            f"x-access-token:{self.github_token()}".encode()
        ).decode()
        return {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{parts.scheme}://{parts.netloc}/.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {credentials}",
        }

    def clone(self):
        # Read operations use the plain url: the repositories are public, only
        # pushes need authentication
        logger.info(
            "Checking out git repository",
            repo=self.url,
            branch=self.branch,
            dir=self.dir,
        )
        if os.path.isdir(os.path.join(self.dir, ".git")):
            self._repo = Repo(self.dir)
            self.repo.remotes.origin.fetch()
        else:
            # Start on the target branch: beta, release or ESR diverge a lot
            # from the remote's default branch. Only that branch is cloned,
            # without the file contents of its history (a blob-less partial
            # clone) nor a working tree: the patches apply on the index and
            # only the contents of the files they touch are fetched, so a
            # Firefox clone costs about 0.9 GB instead of 5 GB while short
            # hashes and ancestry still resolve locally, which keeps the
            # pushes down to the new commits.
            self._repo = Repo.clone_from(
                self.url,
                self.dir,
                branch=self.branch,
                single_branch=True,
                filter="blob:none",
                no_checkout=True,
            )
        with self.repo.config_writer() as writer:
            # Negotiate the commits in common with the try repository instead
            # of trusting its advertised refs alone: the try repository is a
            # fork of upstream and holds the base revision, so the push carries
            # the new commits only, never the base revision's tree. Set on a
            # reused clone too, which may predate this setting.
            writer.set_value("push", "negotiate", "true")
        logger.info("Checkout finished")

    def has_revision(self, revision):
        """Check whether a revision exists in the local Git repository.

        The clone is a partial one, so Git would otherwise fetch a missing
        full hash from origin before answering: a stack's parent commits
        usually only exist on the author's machine, and each failed fetch
        against GitHub takes about a minute on a full history.
        """
        if not revision:
            return False
        try:
            with self.repo.git.custom_environment(GIT_NO_LAZY_FETCH="1"):
                self.repo.git.cat_file("-e", f"{revision}^{{commit}}")
            return True
        except GitCommandError:
            return False

    def base_attempts(self, build, needed_stack: list[PhabricatorPatch]) -> list[tuple]:
        """Return the bases to try the stack on, best first, as tuples of the
        revision to apply on, the base revision to record on the build and
        whether that base is missing.

        Unlike Mercurial, the base revisions are Git hashes already, so there
        is no Lando ``git2hg`` conversion: the candidates of
        ``base_candidates`` that exist locally are tried in that order, and
        the default revision stands in, recorded as a missing base, when the
        stack applies on none of them, e.g. when only part of a rebased stack
        was re-submitted. The default revision comes first instead when the
        bottom patch's base is the author's copy of a parent that landed
        since (``parent_landed_since``): the public parent predates that
        parent, so the stack could apply there and be analysed without its
        changes. The issues may then be positioned at the wrong lines.
        """
        if self.use_latest_revision:
            return [(self.default_revision, self.default_revision, False)]
        bottom = needed_stack[0]
        attempts = [
            (revision, revision, False)
            for revision in self.base_candidates(needed_stack)
            if self.has_revision(revision)
        ]
        tip = self.repo.commit(self.default_revision).hexsha
        if any(self.repo.commit(revision).hexsha == tip for revision, _, _ in attempts):
            # The default revision is one of the candidates already
            return attempts
        fallback = (self.default_revision, bottom.base_revision, True)
        if not attempts or self.parent_landed_since(build, bottom):
            logger.warning(
                "Missing base revision from Phabricator",
                revision=bottom.base_revision,
                fallback=self.default_revision,
            )
            return [fallback, *attempts]
        return [*attempts, fallback]

    def parent_landed_since(self, build, patch) -> bool:
        """Whether the base revision of a patch is missing locally while
        patches below it in the stack of the build are merged upstream: the
        base is then the author's copy of a parent that landed after they
        last rebased, and only the default revision has its changes"""
        if self.has_revision(patch.base_revision):
            return False
        return any(parent.merged for parent in build.stack[: build.stack.index(patch)])

    def update_index(self, revision, reload=False):
        """Detach HEAD at a revision and load its tree in the index, unless
        it is there already (`reload` loads it again).

        No file is written: the patches apply on the index and the commits
        are built from it, so the working tree stays empty whatever the size
        of the repository. HEAD is detached so the patches committed on top
        stay throwaway drafts and never advance a branch.
        """
        commit = self.repo.commit(revision).hexsha
        if (
            not reload
            and self.repo.head.is_detached
            and self.repo.head.commit.hexsha == commit
        ):
            return
        logger.info(f"Updating repo to revision {revision}")
        self.repo.git.update_ref("--no-deref", "HEAD", commit)
        self.repo.git.read_tree(commit)

    def commit_index(self, message, author_name, author_email):
        """Commit the index on top of HEAD and move HEAD to the new commit,
        with the plumbing commands as they need no working tree. Return the
        new commit hash."""
        env = {
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": DEFAULT_AUTHOR_NAME,
            "GIT_COMMITTER_EMAIL": DEFAULT_AUTHOR_EMAIL,
        }
        with self.repo.git.custom_environment(**env):
            # The index refers to file contents the partial clone has not
            # fetched: without --missing-ok, write-tree would fetch them one
            # by one for every directory the patch touches to check they exist
            tree = self.repo.git.write_tree("--missing-ok")
            commit = self.repo.git.commit_tree(tree, "-p", "HEAD", "-m", message)
        self.repo.git.update_ref("--no-deref", "HEAD", commit)
        return commit

    def prefetch_patched_files(self, patch_path, revision):
        """Fetch in one go the contents of the files a patch changes, which
        `git apply` needs to apply its hunks and would otherwise fetch one by
        one. Best effort: `git apply` reports a bad patch itself."""
        try:
            numstat = self.repo.git.apply("--numstat", "-z", patch_path)
        except GitCommandError:
            return
        paths = [entry.split("\t", 2)[2] for entry in numstat.split("\0") if entry]
        prefetch_blobs(self.repo, "origin", revision, paths)

    def apply_build(self, build):
        """Apply the stack of a build on the first base of ``base_attempts``
        it applies on, record that base on the build and return the last
        commit"""
        needed_stack = self.select_stack(build)
        if not needed_stack:
            logger.info("All the patches are already applied")
            base = parent = self.default_revision
        else:
            attempts = self.base_attempts(build, needed_stack)
            # The best base is reported when the stack applies on none of them
            base, build.base_revision, build.missing_base_revision = attempts[0]
            build.actual_base_revision = base
            for index, (base, recorded, missing) in enumerate(attempts):
                logger.info("Applying patches on base revision", revision=base)
                try:
                    parent = self.apply_patches(needed_stack, base)
                except GitCommandError as e:
                    if index == len(attempts) - 1:
                        raise
                    logger.info(
                        "Patches do not apply on base revision, trying the next one",
                        revision=base,
                        error=str(e),
                    )
                    continue
                build.base_revision = recorded
                build.missing_base_revision = missing
                build.actual_base_revision = base
                break

        # Resolved to a hash so the try_task_config.json can carry it even when
        # the base is a symbolic revision such as origin/main
        self.base_commit = self.repo.commit(base).hexsha
        return parent

    @staticmethod
    def get_author(commit):
        """Build a ``(name, email)`` tuple from Phabricator commit data."""
        author = commit.get("author") if commit else None
        if author is None:
            return DEFAULT_AUTHOR_NAME, DEFAULT_AUTHOR_EMAIL
        if author.get("name") and author.get("email"):
            return author["name"], author["email"]
        # Fall back to parsing the raw "Name <email>" representation
        raw = author.get("raw", "") or ""
        match = re.match(r"^(?P<name>.*?)\s*<(?P<email>.*)>\s*$", raw)
        if match:
            return match.group("name"), match.group("email")
        return (raw or DEFAULT_AUTHOR_NAME), DEFAULT_AUTHOR_EMAIL

    @staticmethod
    def normalize_patch(patch: str) -> str:
        """Strip trailing timestamps from ---/+++ header lines.

        Some Phabricator/Mercurial raw diffs append a "Weekday Mon DD ..." timestamp
        to the header filenames; ``git apply`` would treat it as part of the filename.

        Only a newline ends a line here: a carriage return or a form feed inside
        a hunk is part of the patched file and must reach ``git apply`` as is.
        """
        lines = patch.split("\n")
        for index, line in enumerate(lines):
            if line.startswith("--- ") or line.startswith("+++ "):
                lines[index] = DIFF_HEADER_TIMESTAMP.sub("", line)
        normalized = "\n".join(lines)
        return normalized if normalized.endswith("\n") else normalized + "\n"

    def apply_patch(self, patch, message, commit, parent):
        """Apply a single unified diff on the index on top of `parent`,
        commit it and return the new commit hash."""
        name, email = self.get_author(commit)
        self.update_index(parent)

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".diff", delete=False
        ) as patch_file:
            patch_file.write(self.normalize_patch(patch.patch))
            patch_path = patch_file.name

        try:
            self.prefetch_patched_files(patch_path, parent)
            self.repo.git.apply("--cached", patch_path)
            return self.commit_index(message, name, email)
        finally:
            os.unlink(patch_path)

    def commit_try_task_config(self, path, message, parent):
        """Commit the try_task_config.json file as the bot on top of `parent`
        and return the new commit hash"""
        self.update_index(parent)
        self.repo.git.add(path)
        return self.commit_index(message, DEFAULT_AUTHOR_NAME, DEFAULT_AUTHOR_EMAIL)

    def render_push_branch(self, build):
        """Render the head_branch template for a specific build."""
        try:
            return self.head_branch.format(
                revision_id=build.revision_id, diff_id=build.diff_id
            )
        except (AttributeError, IndexError, KeyError) as e:
            raise Exception(
                f"Invalid head_branch template {self.head_branch!r}: {e}"
            ) from e

    def add_try_commit(self, build, extra_parameters, parent):
        # Rendered before the try commit so a bad template fails ahead of any
        # remote interaction
        self.push_branch = self.render_push_branch(build)

        # GitHub reports no base for a push that creates the branch and the
        # previous tip for a force push, so the decision task could not tell
        # what the stack changed. Record the real base the same way `mach try`
        # does; the decision task applies these parameters before computing
        # files_changed and the taskgraph diff base.
        assert self.base_commit, "add_try_commit() called before apply_build()"
        parameters = dict(extra_parameters)
        parameters["base_rev"] = self.base_commit
        return super().add_try_commit(build, parameters, parent)

    def push_to_try(self, revision):
        """Push a commit to the remote try repository."""
        branch = self.push_branch or self.head_branch
        logger.info("Pushing patches to try", rev=revision, branch=branch)
        with self.repo.git.custom_environment(**self.push_environment(self.try_url)):
            self.repo.git.push(
                self.try_url, f"{revision}:refs/heads/{branch}", force=True
            )
        return revision

    def revision_id(self, revision):
        """Extract the revision identifier from a push_to_try result"""
        return revision

    def clean(self):
        """Reset the local clone to a pristine state.

        Mirrors the Mercurial ``clean()`` (revert + strip outgoing drafts +
        pull): a reused clone can hold the patch commits and ``try_task_config``
        commit from a previous build, so we refresh from the remote, load the
        tip of the target branch in the index and drop the untracked files.
        """
        logger.info("Cleaning git checkout")

        # Refresh from the remote (mirrors hg pull)
        self.repo.remotes.origin.fetch()

        # Return to the pristine tip of the branch, dropping any previously
        # applied commits and whatever a failed build left in the index
        target = self.default_revision
        if not self.has_revision(target):
            raise Exception(f"Branch {self.branch} is not on origin")
        self.update_index(target, reload=True)

        # Only the try_task_config.json of a previous build is on disk
        self.repo.git.clean("-fdxq")


class GitWorker(BaseWorker):
    """
    Git worker maintaining several local clones.

    Mirrors the Mercurial worker, without the treestatus wait: Git has no
    "try" tree to gate on, so failed pushes are simply retried with backoff.
    """

    VCS_ERROR = GitCommandError
    VCS_NAME = "Git"
    FAILURE_MODE = "fail:git"
    REPOSITORY_CLASS = GitRepository

    ELIGIBLE_RETRY_ERRORS = [
        error.lower()
        for error in [
            "could not read from remote repository",
            "connection closed by remote host",
            "connection timed out",
            "early eof",
            "rpc failed",
            "the remote end hung up unexpectedly",
            "ssh_exchange_identification",
        ]
    ]

    def format_error(self, error):
        """Extract a readable error log from a Git exception"""
        return error.stderr or str(error)
