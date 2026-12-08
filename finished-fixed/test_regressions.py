import os
from pathlib import Path

import pytest

from deduplicator import FileDeduplicator


def test_bad_inputs_become_issues_and_do_not_stop_unrelated_files(tmp_path):
    """Missing paths, symlinks and special files become issues; duplicates still group."""
    good = tmp_path / "good"
    good.mkdir()
    (good / "a").write_bytes(b"same")
    (good / "b").write_bytes(b"same")

    missing = tmp_path / "missing"
    link = tmp_path / "link"
    link.symlink_to(good / "a")
    inputs = [missing, link, good]

    if hasattr(os, "mkfifo"):
        pipe = tmp_path / "pipe"
        os.mkfifo(pipe)
        inputs.append(pipe)

    report = FileDeduplicator().scan(inputs)

    assert len(report.groups) == 1
    assert report.groups[0].canonical == str(good / "a")
    assert report.groups[0].duplicates == (str(good / "b"),)

    issue_paths = {issue.path for issue in report.issues}
    assert str(missing) in issue_paths
    assert str(link) in issue_paths
    if hasattr(os, "mkfifo"):
        assert str(pipe) in issue_paths
    for issue in report.issues:
        assert issue.error


def test_discovery_error_becomes_issue_and_does_not_stop_other_roots(tmp_path, monkeypatch):
    """A directory whose discovery raises becomes an issue; other roots still group."""
    good = tmp_path / "good"
    good.mkdir()
    (good / "a").write_bytes(b"same")
    (good / "b").write_bytes(b"same")
    bad = tmp_path / "bad"
    bad.mkdir()

    original_rglob = Path.rglob

    def failing_rglob(self, pattern):
        if self == bad:
            raise PermissionError("denied by test")
        return original_rglob(self, pattern)

    monkeypatch.setattr(Path, "rglob", failing_rglob)

    report = FileDeduplicator().scan([bad, good])

    assert len(report.groups) == 1
    assert report.groups[0].canonical == str(good / "a")
    issues = {issue.path: issue.error for issue in report.issues}
    assert str(bad) in issues
    assert "denied by test" in issues[str(bad)]
