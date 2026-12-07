
# ArchiveSweep: collision-safe file deduplication

## Background

ArchiveSweep is the deduplication stage of a production archive-ingestion service. It recursively scans files and directories, eliminates unnecessary I/O through size and sample-based filtering, and must still identify files with exactly equal contents in the presence of hash collisions and filesystem failures.

## Task

Implement a file deduplication pipeline that supports **recursive file discovery, size- and sample-based filtering, streaming full hashing, and byte-for-byte content verification**. The system must produce deterministic duplicate groups according to the defined path rules, isolate failures across processing stages, and run sampling and full hashing concurrently while controlling worker usage and memory.

## What This Problem Tests

- **Recursive file scanning** and path handling
- Multi-stage deduplication using **file size and sampling**
- **SHA-256 hashing** and collision handling
- **Streaming file I/O** with bounded memory
- **Byte-for-byte comparison** for exact content verification
- **Concurrency** and worker-limit control
- **Failure isolation** for filesystem errors
- **Accurate statistics and error accounting**
- Handling filesystem edge cases such as symbolic links and hard links
- **Core language features and standard library APIs** for file I/O and data-structure design

---

## Next step

This page is a short overview. The full problem statement — detailed requirements, which files to edit, and how to run the tests — is in [README.md](./README.md). Read it before you start.
