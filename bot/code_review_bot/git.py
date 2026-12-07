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
from contextlib import contextmanager
from functools import lru_cache
from typing import NamedTuple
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

# The trailer Lando and moz-phab add to the commit message of a revision
REVISION_TRAILER = re.compile(
    r"^(Differential Revision: \S+/D\d+)[ \t]*$", re.MULTILINE
)

# How far back to look for the commit a merged parent landed as, without a
# revision to search from
LANDED_PARENT_SEARCH_DAYS = 30

# Whether a merged parent is in a base revision: found by its landed commit,
# found by its tree, or not found by its tree (it may be, in a file changed
# again since)
PARENT_PRESENT = "present"
PARENT_MISSING = "missing"
PARENT_UNCERTAIN = "uncertain"


class BaseAttempt(NamedTuple):
    """A base revision to apply a stack on, with the merged parents to apply
    back on it first, and whether it is ahead of the tree of the author, so
    that issues may be positioned at the wrong lines"""

    name: str
    base: str
    restore: list[PhabricatorPatch]
    rebased: bool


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


def bre_escape(text):
    """Escape text to match literally in a POSIX basic regular expression,
    the syntax of `git log --grep`"""
    return re.sub(r"([.*\[\]^$\\])", r"\\\1", text)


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
        """Check whether a revision exists in the local Git repository."""
        if not revision:
            return False
        try:
            self.repo.git.cat_file("-e", f"{revision}^{{commit}}")
            return True
        except GitCommandError:
            return False

    def base_attempts(self, build, needed_stack) -> list[BaseAttempt]:
        """The base revisions to try the stack on, in order.

        Unlike Mercurial, the base revision is already a Git hash, so there is
        no Lando ``git2hg`` conversion. A base revision missing locally (e.g. a
        commit only in the author's tree, like their copy of a parent revision
        landed since) falls back to:

        1. the first public parent of the diff, with the merged parents it
           lacks applied back: the tree of the author;
        2. the same with only the parents known to have landed after it, when
           some were uncertain: they may have been wrongly found missing;
        3. the commit its closest merged parent landed as, ahead of the tree
           of the author by the commits landed before it;
        4. the default revision, ahead by every commit landed since.
        """
        if self.use_latest_revision:
            return [BaseAttempt("default revision", self.default_revision, [], False)]
        patch = needed_stack[0]
        if self.has_revision(patch.base_revision):
            return [BaseAttempt("base revision", patch.base_revision, [], False)]

        attempts = []
        first_public_parent = self.find_first_public_parent(patch)
        if first_public_parent:
            restore, missing = self.merged_parents_to_restore(
                build, patch, first_public_parent
            )
            attempts.append(
                BaseAttempt("first public parent", first_public_parent, restore, False)
            )
            if missing != restore:
                attempts.append(
                    BaseAttempt(
                        "first public parent with the parents known to be missing",
                        first_public_parent,
                        missing,
                        False,
                    )
                )
        landed = self.find_landed_parent(build, patch)
        if landed:
            attempts.append(BaseAttempt("landed parent", landed, [], True))
        attempts.append(
            BaseAttempt("default revision", self.default_revision, [], True)
        )
        return attempts

    def find_first_public_parent(self, patch):
        """The first public parent of a patch, when available locally"""
        if self.has_revision(patch.first_public_parent):
            return patch.first_public_parent
        return None

    @staticmethod
    def merged_parents(build, patch):
        """The patches below a patch in the stack of a build.

        Only used when the base revision of the patch is missing: the search
        for a known base revision went through them, so they are all merged.
        """
        return build.stack[: build.stack.index(patch)]

    @staticmethod
    def revision_trailer(patch):
        """The ``Differential Revision`` trailer moz-phab adds to the commit
        of a diff, which Lando keeps on the commit it lands"""
        if not patch.commits:
            return None
        trailers = REVISION_TRAILER.findall(patch.commits[0].get("message") or "")
        return trailers[-1] if trailers else None

    def find_landed_commit(self, trailer, since=None, until=None):
        """The most recent commit landed with a ``Differential Revision``
        trailer (in case it was backed out and landed again), after `since`,
        or up to `until` (the default revision) in the last
        LANDED_PARENT_SEARCH_DAYS days"""
        args = ["--format=%H", "--max-count=1", f"--grep=^{bre_escape(trailer)}$"]
        if since:
            args.append(f"{since}..{self.default_revision}")
        else:
            args += [
                f"--since={LANDED_PARENT_SEARCH_DAYS} days ago",
                until or self.default_revision,
            ]
        return self.repo.git.log(*args).strip() or None

    def find_landed_parent(self, build, patch):
        """The commit the closest merged parent of a patch landed as, looked
        for after the first public parent the stack was based on"""
        parents = self.merged_parents(build, patch)
        trailer = self.revision_trailer(parents[-1]) if parents else None
        if not trailer:
            return None
        landed = self.find_landed_commit(trailer, self.find_first_public_parent(patch))
        if not landed:
            logger.info("Merged parent not found upstream", trailer=trailer)
        return landed

    def merged_parent_state(self, patch, base):
        """Whether a patch merged upstream is in a base revision.

        Decided by its landed commit when it carries a ``Differential
        Revision`` trailer: missing when it landed after the base, present
        when it landed before. Otherwise (no trailer, landed without it, or
        before the search window), by the tree of the base: present when the
        patch applies in reverse on it, else uncertain, as it also fails when
        a file it touches changed again since: the full file contexts
        moz-phab uploads make ``git apply`` match whole files.
        """
        trailer = self.revision_trailer(patch)
        if trailer and self.find_landed_commit(trailer, since=base):
            return PARENT_MISSING
        if trailer and self.find_landed_commit(trailer, until=base):
            return PARENT_PRESENT
        if self.is_patch_applied(patch, base):
            return PARENT_PRESENT
        return PARENT_UNCERTAIN

    def merged_parents_to_restore(self, build, patch, base):
        """The merged parents of a patch to apply back on a base revision:
        the ones it may lack, and the ones it is known to lack.

        The first public parent can predate the parents of the stack that
        landed since the author based their patches on them: those are skipped
        as merged upstream, so without them the patches could fail to apply,
        or apply but be tested without the code they depend on. Applied back
        from their diff, they rebuild the tree of the author.
        """
        restore, missing = [], []
        # Parents land in order: the first one found in the base revision
        # shows the ones below it are there too
        for parent in reversed(self.merged_parents(build, patch)):
            state = self.merged_parent_state(parent, base)
            if state == PARENT_PRESENT:
                break
            restore.insert(0, parent)
            if state == PARENT_MISSING:
                missing.insert(0, parent)
        return restore, missing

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
        """Apply the stack of a build on the first base revision it applies
        on (see ``base_attempts``), and record that base on the build"""
        needed_stack = self.select_stack(build)
        if not needed_stack:
            logger.info("All the patches are already applied")
            self.base_commit = self.repo.commit(self.default_revision).hexsha
            return self.default_revision

        submitted = needed_stack[0].base_revision
        attempts = self.base_attempts(build, needed_stack)
        for index, attempt in enumerate(attempts):
            # Recorded before applying, so a stack that applies nowhere is
            # reported with the last base tried
            build.base_revision = submitted if attempt.rebased else attempt.base
            build.missing_base_revision = attempt.rebased
            build.actual_base_revision = attempt.base
            if attempt.base == self.default_revision and attempt.rebased:
                logger.warning(
                    "Missing base revision from Phabricator",
                    revision=submitted,
                    fallback=self.default_revision,
                )
            logger.info(
                f"Applying patches on the {attempt.name}",
                revision=attempt.base,
                restored=[patch.phid for patch in attempt.restore],
            )
            try:
                # Restored merged parents count as base: they are tested on
                # their own revisions, and the decision task only needs the
                # changes of the stack
                base = self.apply_patches(attempt.restore, attempt.base)
                parent = self.apply_patches(needed_stack, base)
                break
            except GitCommandError as e:
                if index == len(attempts) - 1:
                    raise
                # e.g. the parents were changed while landing
                logger.info(
                    f"Patches do not apply on the {attempt.name}, trying the next base",
                    error=str(e),
                )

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
        """
        lines = []
        for line in patch.splitlines():
            if line.startswith("--- ") or line.startswith("+++ "):
                line = DIFF_HEADER_TIMESTAMP.sub("", line)
            lines.append(line)
        return "\n".join(lines) + "\n"

    @contextmanager
    def patch_file(self, patch):
        """Write a patch, normalized for `git apply`, to a temporary file and
        yield its path"""
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".diff", delete=False
        ) as patch_file:
            patch_file.write(self.normalize_patch(patch.patch))
            patch_path = patch_file.name
        try:
            yield patch_path
        finally:
            os.unlink(patch_path)

    def apply_patch(self, patch, message, commit, parent):
        """Apply a single unified diff on the index on top of `parent`,
        commit it and return the new commit hash."""
        name, email = self.get_author(commit)
        self.update_index(parent)

        with self.patch_file(patch) as patch_path:
            self.prefetch_patched_files(patch_path, parent)
            self.repo.git.apply("--cached", patch_path)
            return self.commit_index(message, name, email)

    def is_patch_applied(self, patch, revision):
        """Whether the changes of a patch are in a revision, i.e. the patch
        applies in reverse on it"""
        if not patch.patch or not patch.patch.strip():
            return True
        self.update_index(revision)
        with self.patch_file(patch) as patch_path:
            self.prefetch_patched_files(patch_path, revision)
            try:
                self.repo.git.apply("--cached", "--check", "--reverse", patch_path)
                return True
            except GitCommandError:
                return False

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
