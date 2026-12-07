"""Starter scaffold for the ArchiveSweep production deduplication pipeline."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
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


class FileDeduplicator:
    def __init__(self, max_workers: int = 4, sample_size: int = 4096):
        if max_workers < 1 or sample_size < 1:
            raise ValueError("limits must be positive")
        self.max_workers = max_workers
        self.sample_size = sample_size

    def _full_digest(self, path: Path) -> tuple[str, int]:
        """Return the file's full-content fingerprint and bytes read."""
        digest = hashlib.sha256()
        bytes_read = 0
        with open(path, "rb") as f:
            while chunk := f.read(CHUNK_SIZE):
                digest.update(chunk)
                bytes_read += len(chunk)
        return digest.hexdigest(), bytes_read

    def _sample_fingerprint(self, path: Path, size: int) -> tuple[str, int]:
        """Return a sample-based fingerprint and bytes read for a file."""
        if size >= 2 * self.sample_size:
            start_len = end_len = self.sample_size
        else:
            start_len = end_len = size // 2

        digest = hashlib.sha256()
        bytes_read = 0
        with open(path, "rb") as f:
            if start_len:
                data = f.read(start_len)
                digest.update(data)
                bytes_read += len(data)
            if end_len:
                f.seek(size - end_len)
                data = f.read(end_len)
                digest.update(data)
                bytes_read += len(data)
        return digest.hexdigest(), bytes_read

    def _same_bytes(self, a: Path, b: Path) -> bool:
        """Return True if both files have identical bytes, comparing in chunks."""
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                chunk_a = fa.read(CHUNK_SIZE)
                chunk_b = fb.read(CHUNK_SIZE)
                if chunk_a != chunk_b:
                    return False
                if not chunk_a:
                    return True

    def _split_bucket(
        self, paths: list[Path], same: Callable[[Path, Path], bool]
    ) -> list[list[Path]]:
        """Split files that share a digest into exact groups, one list per group."""
        groups: list[list[Path]] = []
        for path in paths:
            for group in groups:
                if same(group[0], path):
                    group.append(path)
                    break
            else:
                groups.append([path])
        return groups

    def scan(self, paths: Iterable[str | Path]) -> ScanReport:
        """Scan the supplied roots and return all duplicate groups and issues."""
        issues: dict[str, FileIssue] = {}
        by_size = self._group_by_size(paths, issues)
        files_considered = sum(len(files) for files in by_size.values())
        bytes_hashed = 0
        groups: list[DuplicateGroup] = []

        for size, files in by_size.items():
            if len(files) < 2:
                continue

            by_sample: dict[str, list[Path]] = {}
            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                futures = [pool.submit(self._sample_fingerprint, p, size) for p in files]
                for path, future in zip(files, futures):
                    try:
                        digest, n = future.result()
                    except OSError as exc:
                        issues[str(path)] = FileIssue(path=str(path), error=str(exc))
                        continue
                    bytes_hashed += n
                    by_sample.setdefault(digest, []).append(path)

            for sample_bucket in by_sample.values():
                if len(sample_bucket) < 2:
                    continue

                by_full: dict[str, list[Path]] = {}
                with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                    futures = [pool.submit(self._full_digest, p) for p in sample_bucket]
                    for path, future in zip(sample_bucket, futures):
                        try:
                            digest, n = future.result()
                        except OSError as exc:
                            issues[str(path)] = FileIssue(path=str(path), error=str(exc))
                            continue
                        bytes_hashed += n
                        by_full.setdefault(digest, []).append(path)

                for full_bucket in by_full.values():
                    if len(full_bucket) < 2:
                        continue
                    def safe_same(a: Path, b: Path) -> bool:
                        try:
                            return self._same_bytes(a, b)
                        except OSError as exc:
                            key = min(str(a), str(b))
                            issues[key] = FileIssue(path=key, error=str(exc))
                            return False

                    for exact in self._split_bucket(full_bucket, safe_same):
                        if len(exact) < 2:
                            continue
                        canonical = min(exact, key=str)
                        duplicates = tuple(
                            sorted(str(p) for p in exact if p != canonical)
                        )
                        groups.append(
                            DuplicateGroup(
                                canonical=str(canonical),
                                duplicates=duplicates,
                                size=size,
                            )
                        )

        return ScanReport(
            groups=tuple(groups),
            issues=tuple(issues.values()),
            files_considered=files_considered,
            bytes_hashed=bytes_hashed,
        )
    
    ##
    def _group_by_size(
        self, paths: Iterable[str | Path], issues: dict[str, FileIssue]
    ) -> dict[int, list[Path]]:
        """Map each regular file's size to the files discovered with that size."""
        by_size: dict[int, list[Path]] = {}
        for root in paths:
            root_path = Path(root)
            try:
                if not root_path.exists():
                    raise FileNotFoundError(f"no such path: {root_path}")
                if root_path.is_symlink():
                    raise OSError(f"symbolic link not followed: {root_path}")
                if root_path.is_file():
                    candidates = [root_path]
                elif root_path.is_dir():
                    candidates = root_path.rglob("*")
                else:
                    raise OSError(f"special file not supported: {root_path}")
                for path in candidates:
                    if path.is_symlink() or not path.is_file():
                        continue
                    by_size.setdefault(path.stat().st_size, []).append(path)
            except OSError as exc:
                issues[str(root_path)] = FileIssue(path=str(root_path), error=str(exc))
                continue
        return by_size
