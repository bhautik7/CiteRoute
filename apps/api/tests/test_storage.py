from pathlib import Path

import pytest

from app.storage import LocalObjectStore, ObjectNotFound

KEY = "owner/" + "a" * 64 + ".txt"


def test_local_store_put_uses_unique_temp_file_per_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalObjectStore(tmp_path)
    sources: list[str] = []
    real_replace = Path.replace

    def spy(self: Path, target: str | Path) -> Path:
        sources.append(self.name)
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", spy)
    store.put(KEY, b"one")
    store.put(KEY, b"two")

    assert len(sources) == 2
    assert sources[0] != sources[1]
    assert all(name.endswith(".tmp") for name in sources)
    assert store.get(KEY) == b"two"
    assert [p.name for p in (tmp_path / "owner").iterdir()] == ["a" * 64 + ".txt"]


def test_local_store_cleans_temp_file_on_failed_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = LocalObjectStore(tmp_path)

    def boom(self: Path, target: str | Path) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", boom)
    with pytest.raises(OSError):
        store.put(KEY, b"data")
    assert list((tmp_path / "owner").iterdir()) == []
    with pytest.raises(ObjectNotFound):
        store.get(KEY)


def test_local_store_rejects_path_like_keys(tmp_path: Path) -> None:
    store = LocalObjectStore(tmp_path)
    for key in ["../etc/passwd", "owner/../../x", "/abs", "owner/notahash.txt"]:
        with pytest.raises(ValueError):
            store.put(key, b"x")
