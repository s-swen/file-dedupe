import hashlib
import os
import threading
from pathlib import Path

from deduplicator import (
    DuplicateGroup,
    FileDeduplicator,
    FileIssue,
    _ComparisonFailure,
)


def test_short_sample_windows_cover_file_without_overlap(tmp_path):
    path = tmp_path / "short.bin"
    path.write_bytes(b"ABCDE")

    digest, bytes_read = FileDeduplicator(sample_size=3)._sample_fingerprint(path, 5)

    assert digest == hashlib.sha256(b"ABCDE").hexdigest()
    assert bytes_read == 5


def test_long_sample_uses_both_file_boundaries(tmp_path):
    path = tmp_path / "long.bin"
    path.write_bytes(b"ABCDEFGHIJ")

    digest, bytes_read = FileDeduplicator(sample_size=3)._sample_fingerprint(path, 10)

    assert digest == hashlib.sha256(b"ABCHIJ").hexdigest()
    assert bytes_read == 6


def test_overlapping_roots_count_each_file_once_and_sort_groups(tmp_path):
    root = tmp_path / "root"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (root / "z.txt").write_bytes(b"same")
    (nested / "b.txt").write_bytes(b"same")
    (nested / "a.txt").write_bytes(b"same")

    report = FileDeduplicator().scan(iter([root, nested, root / "z.txt"]))

    assert report.files_considered == 3
    assert report.groups == (
        DuplicateGroup(
            canonical=str(nested / "a.txt"),
            duplicates=(str(nested / "b.txt"), str(root / "z.txt")),
            size=4,
        ),
    )


def test_digest_collisions_are_split_by_exact_content(tmp_path, monkeypatch):
    paths = [tmp_path / name for name in ("a", "b", "c", "d")]
    for path, data in zip(paths, (b"alpha", b"beta!", b"alpha", b"beta!")):
        path.write_bytes(data)

    monkeypatch.setattr(
        FileDeduplicator,
        "_full_digest",
        lambda self, path: ("forced-collision", path.stat().st_size),
    )

    report = FileDeduplicator().scan(paths)

    assert [(group.canonical, group.duplicates) for group in report.groups] == [
        (str(paths[0]), (str(paths[2]),)),
        (str(paths[1]), (str(paths[3]),)),
    ]


def test_comparison_failure_is_attributed_to_the_failing_path(tmp_path, monkeypatch):
    paths = [tmp_path / name for name in ("a", "b", "c")]
    for path in paths:
        path.write_bytes(b"identical")

    original = FileDeduplicator._same_bytes

    def fail_for_b(self, first, second):
        if second == paths[1]:
            raise _ComparisonFailure(paths[1], PermissionError("cannot read b"))
        return original(self, first, second)

    monkeypatch.setattr(FileDeduplicator, "_same_bytes", fail_for_b)

    report = FileDeduplicator().scan(paths)

    assert report.issues == (
        FileIssue(path=str(paths[1]), error="cannot read b"),
    )
    assert len(report.groups) == 1
    assert report.groups[0].canonical == str(paths[0])
    assert report.groups[0].duplicates == (str(paths[2]),)


def test_issue_order_is_independent_of_input_order(tmp_path):
    first = tmp_path / "z-missing"
    second = tmp_path / "a-missing"

    report = FileDeduplicator().scan([first, second])

    assert [issue.path for issue in report.issues] == sorted(
        (str(first), str(second))
    )


def test_failed_hash_does_not_remove_discovered_file_from_count(tmp_path, monkeypatch):
    first, second, third = (tmp_path / name for name in ("a", "b", "c"))
    for path in (first, second, third):
        path.write_bytes(b"same")

    original = FileDeduplicator._full_digest

    def fail_for_b(self, path):
        if path == second:
            raise PermissionError("hash denied")
        return original(self, path)

    monkeypatch.setattr(FileDeduplicator, "_full_digest", fail_for_b)

    report = FileDeduplicator().scan([first, second, third])

    assert report.files_considered == 3
    assert [issue.path for issue in report.issues] == [str(second)]
    assert len(report.groups) == 1
    assert report.groups[0].canonical == str(first)
    assert report.groups[0].duplicates == (str(third),)


def test_sample_hooks_reach_worker_limit(tmp_path, monkeypatch):
    paths = [tmp_path / str(index) for index in range(4)]
    for path in paths:
        path.write_bytes(b"same")

    barrier = threading.Barrier(4)

    def blocked_sample(self, path, size):
        barrier.wait(timeout=2)
        return "same-sample", size

    monkeypatch.setattr(FileDeduplicator, "_sample_fingerprint", blocked_sample)

    report = FileDeduplicator(max_workers=4).scan(paths)

    assert report.files_considered == 4
    assert not report.issues
    assert len(report.groups) == 1


def test_missing_symlink_and_fifo_are_issues_without_stopping_scan(tmp_path):
    good = tmp_path / "good"
    good.mkdir()
    (good / "a").write_bytes(b"same")
    (good / "b").write_bytes(b"same")

    missing = tmp_path / "missing"
    link = tmp_path / "link"
    link.symlink_to(good / "a")
    roots = [missing, link, good]

    fifo = tmp_path / "pipe"
    if hasattr(os, "mkfifo"):
        os.mkfifo(fifo)
        roots.append(fifo)

    report = FileDeduplicator().scan(roots)

    assert len(report.groups) == 1
    issue_paths = {issue.path for issue in report.issues}
    assert {str(missing), str(link)} <= issue_paths
    if hasattr(os, "mkfifo"):
        assert str(fifo) in issue_paths



def test_empty_one_pass_input_returns_empty_report():
    roots = iter(())

    report = FileDeduplicator().scan(roots)

    assert report.groups == ()
    assert report.issues == ()
    assert report.files_considered == 0
    assert report.bytes_hashed == 0
