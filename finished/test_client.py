from deduplicator import FileDeduplicator


def test_finds_a_basic_duplicate_group(tmp_path):
    """Equal contents produce a group with the smallest path as canonical."""
    first_path, second_path, third_path = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    first_path.write_bytes(b"same")
    second_path.write_bytes(b"same")
    third_path.write_bytes(b"different")
    report = FileDeduplicator().scan([third_path, second_path, first_path])
    assert len(report.groups) == 1
    assert report.groups[0].canonical == str(first_path)
    assert report.groups[0].duplicates == (str(second_path),)


def test_unique_sizes_are_not_duplicates(tmp_path):
    """Files of different sizes do not form duplicate groups."""
    first_path, second_path = tmp_path / "a", tmp_path / "b"
    first_path.write_bytes(b"a")
    second_path.write_bytes(b"bb")
    assert FileDeduplicator().scan([first_path, second_path]).groups == ()


def test_invalid_configuration():
    """Worker and sample limits must be positive."""
    for workers, sample in [(0, 1), (1, 0)]:
        try:
            FileDeduplicator(workers, sample)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid configuration was accepted")
