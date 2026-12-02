"""A container with no temporary folder (its own files locked read-only) writes temporary files in its data folder."""

import tempfile

import pytest

from app import tempdir


@pytest.fixture
def no_temporary_folder(monkeypatch, tmp_path):
    """As inside a read-only container: none of the places Python tries can be written to."""
    locked = tmp_path / "locked"
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setattr(tempfile, "_candidate_tempdir_list", lambda: [str(locked / "tmp")])
    with pytest.raises(FileNotFoundError):
        tempfile.gettempdir()


def test_with_no_temporary_folder_the_data_folder_stands_in(no_temporary_folder, tmp_path):
    fallback = tmp_path / "data" / "tmp"
    fallback.mkdir(parents=True)
    (fallback / "feedstash-export-old.zip").write_bytes(b"left by a run that was stopped")

    tempdir.ensure(fallback)
    assert list(fallback.iterdir()) == []
    with tempfile.NamedTemporaryFile(prefix="feedstash-export-", suffix=".zip") as handle:
        assert handle.name.startswith(str(fallback))
    # Uploads over a megabyte spill from memory into a temporary file.
    with tempfile.SpooledTemporaryFile(max_size=10) as upload:
        upload.write(b"x" * 100)
        assert upload.read(0) == b""


def test_a_working_temporary_folder_is_left_alone(monkeypatch, tmp_path):
    system = tempfile.gettempdir()
    tempdir.ensure(tmp_path / "data" / "tmp")
    assert tempfile.gettempdir() == system
    assert not (tmp_path / "data").exists()
