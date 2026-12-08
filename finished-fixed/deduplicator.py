"""Collision-safe, bounded-memory file deduplication."""

from __future__ import annotations

import hashlib
import os
import stat
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

CHUNK_SIZE = 64 * 1024


@dataclass(frozen=True)
class DuplicateGroup:
    canonical: str
    duplicates: tuple[str, ...]
    size: int


@dataclass(frozen=True)
class FileIssue:
    path: str
    error: str


@dataclass(frozen=True)
class ScanReport:
    groups: tuple[DuplicateGroup, ...]
    issues: tuple[FileIssue, ...]
    files_considered: int
    bytes_hashed: int


class _ComparisonFailure(Exception):
    """Carry the path responsible for a failed verification read."""

    def __init__(self, path: Path, error: OSError):
        self.path = path
        self.error = error
        super().__init__(str(error))


class FileDeduplicator:
    def __init__(self, max_workers: int = 4, sample_size: int = 4096):
        if max_workers < 1 or sample_size < 1:
            raise ValueError("limits must be positive")
        self.max_workers = max_workers
        self.sample_size = sample_size

    def _full_digest(self, path: Path) -> tuple[str, int]:
        """Return the SHA-256 digest and bytes read using bounded memory."""
        digest = hashlib.sha256()
        bytes_read = 0

        with path.open("rb") as file:
            while chunk := file.read(CHUNK_SIZE):
                digest.update(chunk)
                bytes_read += len(chunk)

        return digest.hexdigest(), bytes_read

    def _sample_fingerprint(self, path: Path, size: int) -> tuple[str, int]:
        """Hash disjoint windows from the start and end of a file."""
        start_size = min(self.sample_size, size)
        end_size = min(self.sample_size, size - start_size)

        digest = hashlib.sha256()
        bytes_read = 0

        with path.open("rb") as file:
            if start_size:
                start = file.read(start_size)
                digest.update(start)
                bytes_read += len(start)

            if end_size:
                file.seek(size - end_size)
                end = file.read(end_size)
                digest.update(end)
                bytes_read += len(end)

        return digest.hexdigest(), bytes_read

    def _same_bytes(self, first: Path, second: Path) -> bool:
        """Compare two files byte-for-byte without loading either into memory."""

        def open_file(path: Path):
            try:
                return path.open("rb")
            except OSError as exc:
                raise _ComparisonFailure(path, exc) from exc

        with open_file(first) as left, open_file(second) as right:
            while True:
                try:
                    left_chunk = left.read(CHUNK_SIZE)
                except OSError as exc:
                    raise _ComparisonFailure(first, exc) from exc

                try:
                    right_chunk = right.read(CHUNK_SIZE)
                except OSError as exc:
                    raise _ComparisonFailure(second, exc) from exc

                if left_chunk != right_chunk:
                    return False
                if not left_chunk:
                    return True

    def _group_by_size(
        self, paths: Iterable[str | Path], issues: dict[str, FileIssue]
    ) -> dict[int, list[Path]]:
        """Discover each path once, without following links, and group files by size."""
        by_size: dict[int, list[Path]] = {}
        visited: set[str] = set()

        def record_issue(path: Path, error: OSError) -> None:
            key = str(path)
            issues[key] = FileIssue(path=key, error=str(error))

        def visit(path: Path, metadata: os.stat_result | None = None) -> None:
            # An explicit stack avoids recursion limits on deeply nested trees.
            pending = [(path, metadata)]

            while pending:
                current, current_metadata = pending.pop()
                identity = str(current)
                if identity in visited:
                    continue
                visited.add(identity)

                try:
                    info = (
                        current_metadata
                        if current_metadata is not None
                        else current.lstat()
                    )
                except OSError as exc:
                    record_issue(current, exc)
                    continue

                if stat.S_ISLNK(info.st_mode):
                    record_issue(current, OSError("symbolic link not followed"))
                elif stat.S_ISREG(info.st_mode):
                    by_size.setdefault(info.st_size, []).append(current)
                elif stat.S_ISDIR(info.st_mode):
                    children: list[
                        tuple[Path, os.stat_result | None, OSError | None]
                    ] = []
                    try:
                        with os.scandir(current) as entries:
                            for entry in entries:
                                child = Path(entry.path)
                                try:
                                    child_info = entry.stat(follow_symlinks=False)
                                except OSError as exc:
                                    children.append((child, None, exc))
                                else:
                                    children.append((child, child_info, None))
                    except OSError as exc:
                        # Keep entries already discovered if iteration later fails.
                        record_issue(current, exc)

                    for child, child_info, child_error in sorted(
                        children, key=lambda item: str(item[0]), reverse=True
                    ):
                        child_identity = str(child)
                        if child_identity in visited:
                            continue
                        if child_error is not None:
                            visited.add(child_identity)
                            record_issue(child, child_error)
                        else:
                            pending.append((child, child_info))
                else:
                    record_issue(current, OSError("special file is not supported"))

        for root in paths:
            visit(Path(root))

        return by_size

    def _run_stage(
        self,
        paths: list[Path],
        hook: Callable[[Path], tuple[str, int]],
        issues: dict[str, FileIssue],
    ) -> tuple[dict[str, list[Path]], int]:
        """Run one hashing stage concurrently and account only completed hooks."""
        buckets: dict[str, list[Path]] = {}
        bytes_hashed = 0

        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            futures = {executor.submit(hook, path): path for path in paths}
            for future in as_completed(futures):
                path = futures[future]
                try:
                    digest, bytes_read = future.result()
                except OSError as exc:
                    key = str(path)
                    issues[key] = FileIssue(path=key, error=str(exc))
                    continue

                bytes_hashed += bytes_read
                buckets.setdefault(digest, []).append(path)

        return buckets, bytes_hashed

    def _split_bucket(
        self,
        paths: list[Path],
        same: Callable[[Path, Path], bool],
        on_error: Callable[[Path, OSError], None],
    ) -> list[list[Path]]:
        """Partition a digest bucket into exact-content groups."""
        groups: list[list[Path]] = []
        pending = deque(sorted(paths, key=str))

        while pending:
            path = pending.popleft()
            placed = False
            failed = False

            for group in groups:
                try:
                    matches = same(group[0], path)
                except _ComparisonFailure as failure:
                    on_error(failure.path, failure.error)

                    if failure.path == path:
                        failed = True
                        break

                    # The representative failed. Re-check its former peers
                    # rather than trusting a group whose anchor disappeared.
                    pending.extendleft(reversed([*group[1:], path]))
                    groups.remove(group)
                    placed = True
                    break

                if matches:
                    group.append(path)
                    placed = True
                    break

            if not placed and not failed:
                groups.append([path])

        return groups

    def scan(self, paths: Iterable[str | Path]) -> ScanReport:
        """Scan file and directory roots and return deterministic duplicate groups."""
        issues: dict[str, FileIssue] = {}
        by_size = self._group_by_size(paths, issues)
        files_considered = sum(map(len, by_size.values()))
        bytes_hashed = 0
        duplicate_groups: list[DuplicateGroup] = []

        for size, same_size_files in by_size.items():
            if len(same_size_files) < 2:
                continue

            sample_buckets, sample_bytes = self._run_stage(
                same_size_files,
                lambda path: self._sample_fingerprint(path, size),
                issues,
            )
            bytes_hashed += sample_bytes

            for sample_candidates in sample_buckets.values():
                if len(sample_candidates) < 2:
                    continue

                digest_buckets, full_hash_bytes = self._run_stage(
                    sample_candidates, self._full_digest, issues
                )
                bytes_hashed += full_hash_bytes

                for digest_candidates in digest_buckets.values():
                    if len(digest_candidates) < 2:
                        continue

                    def record_comparison_issue(path: Path, error: OSError) -> None:
                        key = str(path)
                        issues[key] = FileIssue(path=key, error=str(error))

                    exact_groups = self._split_bucket(
                        digest_candidates,
                        self._same_bytes,
                        record_comparison_issue,
                    )

                    for exact_group in exact_groups:
                        if len(exact_group) < 2:
                            continue

                        members = sorted(map(str, exact_group))
                        duplicate_groups.append(
                            DuplicateGroup(
                                canonical=members[0],
                                duplicates=tuple(members[1:]),
                                size=size,
                            )
                        )

        return ScanReport(
            groups=tuple(sorted(duplicate_groups, key=lambda group: group.canonical)),
            issues=tuple(sorted(issues.values(), key=lambda issue: (issue.path, issue.error))),
            files_considered=files_considered,
            bytes_hashed=bytes_hashed,
        )
