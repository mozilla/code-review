# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from unittest import mock

import pytest
import rs_parsepatch

from code_review_bot.revisions import phabricator as phabricator_revisions
from code_review_bot.tasks.lint import MozLintIssue, MozLintTask


def test_phabricator(mock_config, mock_revision):
    """
    Test a phabricator revision
    """
    assert not hasattr(mock_revision, "mercurial")
    assert mock_revision.diff_id == 42
    assert mock_revision.diff_phid == "PHID-DIFF-test"
    assert mock_revision.url == "https://phabricator.test/D51"
    assert repr(mock_revision) == "PHID-DIFF-test"
    assert mock_revision.phabricator_id == 51

    # Patch is automatically loaded from Phabricator
    assert mock_revision.patch is not None
    assert isinstance(mock_revision.patch, str)
    assert len(mock_revision.patch.split("\n")) == 15
    patch = rs_parsepatch.get_diffs(mock_revision.patch)
    assert patch == [
        {
            "binary": False,
            "copied_from": None,
            "deleted": False,
            "filename": "test.txt",
            "lines": [(1, 1, b"Hello World"), (None, 2, b"Second line")],
            "modes": {},
            "new": False,
            "renamed_from": None,
        },
        {
            "binary": False,
            "copied_from": None,
            "deleted": False,
            "filename": "test.cpp",
            "lines": [(None, 1, b"Hello World")],
            "modes": {"new": 33188},
            "new": True,
            "renamed_from": None,
        },
    ]
    patch = rs_parsepatch.get_lines(mock_revision.patch)
    assert patch == [
        {
            "added_lines": [2],
            "binary": False,
            "copied_from": None,
            "deleted": False,
            "deleted_lines": [],
            "filename": "test.txt",
            "modes": {},
            "new": False,
            "renamed_from": None,
        },
        {
            "added_lines": [1],
            "binary": False,
            "copied_from": None,
            "deleted": False,
            "deleted_lines": [],
            "filename": "test.cpp",
            "modes": {"new": 33188},
            "new": True,
            "renamed_from": None,
        },
    ]


def test_autoland(mock_config, mock_revision_autoland):
    """
    Test a revision coming from a decision task (meaning autoland)
    """
    assert mock_revision_autoland.diff_id is None
    assert mock_revision_autoland.diff_phid is None
    assert mock_revision_autoland.url is None
    assert (
        mock_revision_autoland.head_repository
        == "https://hg.mozilla.org/integration/autoland"
    )
    assert mock_revision_autoland.head_changeset == "deadbeef123"
    assert (
        mock_revision_autoland.base_repository
        == "https://hg.mozilla.org/mozilla-unified"
    )
    assert mock_revision_autoland.base_changeset == "123deadbeef"

    assert (
        repr(mock_revision_autoland)
        == "deadbeef123@https://hg.mozilla.org/integration/autoland"
    )


def test_binary_file_content_is_ignored(mock_revision, tmp_path):
    binary_file = tmp_path / "artifact.webp"
    binary_file.write_bytes(b"RIFF\xac=\x00\x00WEBP")

    assert mock_revision.get_file_content(binary_file.name, tmp_path) is None


def test_clang_files(mock_revision):
    """
    Test clang files detection
    """
    assert mock_revision.files == []
    assert not mock_revision.has_clang_files

    mock_revision.files = ["test.cpp", "test.h"]
    assert mock_revision.has_clang_files

    mock_revision.files = ["test.py", "test.js"]
    assert not mock_revision.has_clang_files

    mock_revision.files = ["test.cpp", "test.js", "xxx.txt"]
    assert mock_revision.has_clang_files

    mock_revision.files = ["test.h", "test.js", "xxx.txt"]
    assert not mock_revision.has_clang_files

    assert mock_revision.has_clang_header_files


def test_analyze_patch(mock_revision):
    from code_review_bot import Issue

    class MyIssue(Issue):
        def __init__(self, path, line):
            self.path = path
            self.line = line
            self.nb_lines = 1

        def as_dict():
            return {}

        def as_markdown():
            return ""

        def as_text():
            return ""

        def validates():
            return True

        def as_phabricator_issue():
            return {}

    issue_in_new_file = MyIssue("new.txt", 1)
    issue_in_existing_file_touched_line = MyIssue("modified.txt", 3)
    issue_in_existing_file_not_changed_line = MyIssue("modified.txt", 1)
    issue_in_existing_file_added_line = MyIssue("added.txt", 4)
    issue_in_not_changed_file = MyIssue("notexisting.txt", 1)
    issue_full_file = MyIssue("new.txt", None)

    mock_revision.patch = """
diff --git a/new.txt b/new.txt
new file mode 100644
index 00000000..83db48f8
--- /dev/null
+++ b/new.txt
@@ -0,0 +1,3 @@
+line1
+line2
+line3
diff --git a/modified.txt b/modified.txt
index 84275f99..cbc9b72a 100644
--- a/modified.txt
+++ b/modified.txt
@@ -1,4 +1,4 @@
 line1
 line2
-line3
+line7
 line4
diff --git a/added.txt b/added.txt
index 83db48f8..84275f99 100644
--- a/added.txt
+++ b/added.txt
@@ -1,3 +1,4 @@
 line1
 line2
 line3
+line4
diff --git a/removed.txt b/removed.txt
deleted file mode 100644
index 83db48f8..00000000
--- a/removed.txt
+++ /dev/null
@@ -1,2 +0,0 @@
-line1
-line2
"""

    mock_revision.analyze_patch()
    assert mock_revision.deleted_files == {"removed.txt"}
    assert "new.txt" in mock_revision.lines
    assert mock_revision.lines["new.txt"] == {1, 2, 3}
    assert "modified.txt" in mock_revision.lines
    assert mock_revision.lines["modified.txt"] == {3}
    assert "added.txt" in mock_revision.lines
    assert mock_revision.lines["added.txt"] == {4}
    assert "new.txt" in mock_revision.files
    assert "modified.txt" in mock_revision.files
    assert "added.txt" in mock_revision.files

    assert mock_revision.has_file("new.txt")
    assert mock_revision.has_file("modified.txt")
    assert mock_revision.has_file("added.txt")
    assert not mock_revision.has_file("notexisting.txt")

    assert mock_revision.contains(issue_in_new_file)
    assert mock_revision.contains(issue_in_existing_file_touched_line)
    assert not mock_revision.contains(issue_in_existing_file_not_changed_line)
    assert mock_revision.contains(issue_in_existing_file_added_line)
    assert not mock_revision.contains(issue_in_not_changed_file)
    assert mock_revision.contains(issue_full_file)


def test_bugzilla_id(mock_revision):
    """Test the bugzilla id parsing from phabricator data"""

    # Default value from mock
    assert mock_revision.bugzilla_id == 1234567

    # Update phabricator data on revision
    mock_revision.revision["fields"]["bugzilla.bug-id"] = "456789"
    assert mock_revision.bugzilla_id == 456789

    # On bad data fallback gracefully
    mock_revision.revision["fields"]["bugzilla.bug-id"] = "notaBZid"
    assert mock_revision.bugzilla_id is None

    # On missing data fallback gracefully
    del mock_revision.revision["fields"]["bugzilla.bug-id"]
    assert mock_revision.bugzilla_id is None


def test_revision_before_after(mock_config, mock_revision, mock_taskcluster_config):
    """
    Ensure before/after feature is always run on specific revisions
    """
    mock_taskcluster_config.secrets["BEFORE_AFTER_RATIO"] = 0.5
    mock_revision.phabricator_id = 51
    assert mock_revision.before_after_feature is True
    mock_revision.phabricator_id = 42
    assert mock_revision.before_after_feature is False


@pytest.mark.parametrize(
    "secrets, search_build, search_build_target, expected",
    [
        (
            {"BUILD_TEST_PLAN_PHID": "PHID-HMCP-buildtest"},
            {"return_value": [{"phid": "PHID-HMBD-1"}]},
            {
                "return_value": [
                    {"id": 1, "phid": "PHID-HMBT-old"},
                    {"id": 3, "phid": "PHID-HMBT-new"},
                    {"id": 2, "phid": "PHID-HMBT-middle"},
                ]
            },
            "PHID-HMBT-new",
        ),
        (
            {},
            {"return_value": [{"phid": "PHID-HMBD-1"}]},
            {"return_value": [{"id": 1, "phid": "PHID-HMBT-x"}]},
            "Cannot find build/test build target",
        ),
        (
            {"BUILD_TEST_PLAN_PHID": "PHID-HMCP-buildtest"},
            {"return_value": []},
            {"return_value": []},
            None,
        ),
        (
            {"BUILD_TEST_PLAN_PHID": "PHID-HMCP-buildtest"},
            {"side_effect": Exception("conduit error")},
            {"return_value": []},
            "conduit error",
        ),
        (
            {"BUILD_TEST_PLAN_PHID": "PHID-HMCP-buildtest"},
            {"return_value": [{"phid": "PHID-HMBD-1"}]},
            {"return_value": []},
            "No build/test build target found",
        ),
    ],
)
def test_find_build_test_target(
    mock_taskcluster_config, secrets, search_build, search_build_target, expected
):
    mock_taskcluster_config.secrets = secrets
    phabricator = mock.Mock()
    phabricator.find_target_buildable.return_value = {
        "phid": "PHID-HMBB-test",
        "fields": {"objectPHID": "PHID-DIFF-test"},
    }
    phabricator.search_build = mock.Mock(**search_build)
    phabricator.search_build_target = mock.Mock(**search_build_target)

    if expected is None or expected.startswith("PHID-"):
        assert (
            phabricator_revisions.find_build_test_target(phabricator, "PHID-HMBT-lint")
            == expected
        )
    else:
        with pytest.raises(Exception, match=expected):
            phabricator_revisions.find_build_test_target(phabricator, "PHID-HMBT-lint")

    if secrets:
        phabricator.find_target_buildable.assert_called_once_with("PHID-HMBT-lint")
        phabricator.search_build.assert_called_once_with(
            buildable_phid="PHID-HMBB-test", plans=["PHID-HMCP-buildtest"]
        )
    else:
        phabricator.find_target_buildable.assert_not_called()
        phabricator.search_build.assert_not_called()

    if secrets and search_build.get("return_value"):
        phabricator.search_build_target.assert_called_once_with(
            build_phid="PHID-HMBD-1"
        )
    else:
        phabricator.search_build_target.assert_not_called()


def test_path_prefix_lookup(
    mock_config, mock_phabricator, mock_decision_task, monkeypatch
):
    from code_review_bot.revisions import Revision

    with mock_phabricator as api:
        revision = Revision.from_try_decision_task(
            mock_decision_task, "PHID-HMBT-test", api
        )
        assert revision.path_prefix is None

        monkeypatch.setattr(
            mock_config,
            "repositories",
            [repo._replace(path_prefix="comm/") for repo in mock_config.repositories],
        )
        revision = Revision.from_try_decision_task(
            mock_decision_task, "PHID-HMBT-test", api
        )
        assert revision.path_prefix == "comm/"


def test_relocate_issues(mock_revision, mock_task):
    mock_revision.analyze_patch()

    def _issue(path):
        return MozLintIssue(
            mock_task(MozLintTask, "source-test-mozlint-test-manifest"),
            path,
            0,
            "warning",
            2,
            "test-manifest",
            "Dummy test",
            "dummy rule",
            mock_revision,
        )

    in_patch = _issue("comm/test.txt")
    outside_patch = _issue("comm/other.txt")
    tree_file = _issue("test.txt")
    issues = [in_patch, tree_file, outside_patch]

    assert mock_revision.relocate_issues(issues) == issues
    assert tree_file.path == "test.txt"

    mock_revision.path_prefix = "comm/"
    assert mock_revision.relocate_issues(issues) == [in_patch, outside_patch]
    assert in_patch.path == "test.txt"
    assert in_patch.in_patch
    assert outside_patch.path == "other.txt"
    assert not outside_patch.in_patch
