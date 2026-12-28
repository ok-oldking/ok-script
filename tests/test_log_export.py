import os
import random
import zipfile

from ok.util.log_export import MANIFEST_NAME, build_log_archive

NOW = 1_800_000_000.0
DAY = 24 * 60 * 60


def _write(path, data, age_seconds):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    mtime = NOW - age_seconds
    os.utime(path, (mtime, mtime))
    return path


def _noise(size, seed):
    return random.Random(seed).randbytes(size)


def test_only_files_from_the_last_day_are_included(tmp_path):
    logs, shots = tmp_path / "logs", tmp_path / "screenshots"
    _write(logs / "ok-script.log", b"2026-12-06 10:00:00,000 INFO x\n", 60)
    _write(logs / "ok-script.2026-12-01.log", b"old\n", 5 * DAY)
    _write(shots / "new.png", _noise(1000, 1), 3600)
    _write(shots / "sub" / "old.png", _noise(1000, 2), 2 * DAY)

    result = build_log_archive(tmp_path / "out.zip", [(logs, "logs")], [(shots, "screenshots")], now=NOW)

    with zipfile.ZipFile(result.path) as archive:
        names = set(archive.namelist())
        assert archive.getinfo("screenshots/new.png").compress_type == zipfile.ZIP_STORED
        assert archive.getinfo("logs/ok-script.log").compress_type == zipfile.ZIP_DEFLATED
    assert names == {"logs/ok-script.log", "screenshots/new.png", MANIFEST_NAME}
    assert result.skipped_old == 2


def test_archive_stays_under_size_limit_and_prefers_newest(tmp_path):
    logs, shots = tmp_path / "logs", tmp_path / "screenshots"
    _write(logs / "ok-script.log", b"line\n" * 1000, 10)
    for index in range(10):
        # 300 KB of incompressible data each; index 0 is the newest.
        _write(shots / f"shot{index}.png", _noise(300 * 1024, index), 100 + index)

    limit = 1024 * 1024
    result = build_log_archive(tmp_path / "out.zip", [(logs, "logs")], [(shots, "screenshots")],
                               max_bytes=limit, now=NOW)

    assert result.size <= limit
    with zipfile.ZipFile(result.path) as archive:
        names = archive.namelist()
    assert "logs/ok-script.log" in names
    assert "screenshots/shot0.png" in names
    assert "screenshots/shot9.png" not in names
    assert result.skipped_too_large


def test_large_log_is_cut_to_newest_lines(tmp_path):
    logs = tmp_path / "logs"
    lines = [f"{i:08d} {_noise(40, i).hex()}\n".encode() for i in range(40000)]
    _write(logs / "ok-script.log", b"".join(lines), 10)

    limit = 256 * 1024
    result = build_log_archive(tmp_path / "out.zip", [(logs, "logs")], [], max_bytes=limit, now=NOW)

    assert result.size <= limit
    assert result.truncated == ["logs/ok-script.log"]
    with zipfile.ZipFile(result.path) as archive:
        text = archive.read("logs/ok-script.log")
    assert text.endswith(lines[-1])
    assert text.startswith(b"0")  # starts at a whole line
    assert not (tmp_path / "out.zip.part").exists()
