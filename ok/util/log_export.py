"""Build the diagnostics zip offered by "Export Logs".

The archive holds only recent files (``max_age_seconds``) and stays under a
compressed size budget (``max_bytes``). Logs come first, newest first; then
screenshots, newest first. Images are stored as they are: PNG and JPEG are
already compressed, so deflating them costs time and saves nothing. A log too
large for the remaining budget is cut to its newest lines.
"""

import os
import time
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_MAX_AGE_SECONDS = 24 * 60 * 60
COMPRESS_LEVEL = 6
# Never read more than this much of one log; the tail is what matters.
MAX_LOG_READ_BYTES = 200 * 1024 * 1024
# Bytes kept back for the manifest that is written last.
MANIFEST_RESERVE = 16 * 1024
STORED_SUFFIXES = {'.png', '.jpg', '.jpeg', '.webp', '.bmp', '.gif', '.zip', '.7z', '.mp4'}
MANIFEST_NAME = 'export_info.txt'


@dataclass
class ExportResult:
    path: Path
    included: list = field(default_factory=list)
    truncated: list = field(default_factory=list)
    skipped_too_large: list = field(default_factory=list)
    skipped_old: int = 0
    size: int = 0


def _entry_overhead(arcname: str) -> int:
    # Local header (30) + central directory record (46), each with the name,
    # plus room for a data descriptor and extra fields.
    return 30 + 46 + 2 * len(arcname.encode('utf-8')) + 64


def _deflated_size(data: bytes) -> int:
    compressor = zlib.compressobj(COMPRESS_LEVEL, zlib.DEFLATED, -15)
    return len(compressor.compress(data)) + len(compressor.flush())


def _recent_files(folders, cutoff: float, result: ExportResult):
    """(mtime, path, arcname) of files under ``folders`` modified after ``cutoff``, newest first."""

    files, seen = [], set()
    for folder, arc_root in folders:
        folder = Path(folder)
        if not folder.is_dir():
            continue
        for path in folder.rglob('*'):
            try:
                if not path.is_file():
                    continue
                resolved = path.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                result.skipped_old += 1
                continue
            arcname = (Path(arc_root) / path.relative_to(folder)).as_posix()
            files.append((mtime, path, arcname))
    files.sort(key=lambda item: item[0], reverse=True)
    return files


def _read_tail(path: Path, limit: int):
    """The last ``limit`` bytes of ``path``, starting at a line, and whether it was cut."""

    with path.open('rb') as file:
        file.seek(0, os.SEEK_END)
        size = file.tell()
        start = max(0, size - limit)
        file.seek(start)
        data = file.read(size - start)
    if start > 0:
        newline = data.find(b'\n')
        data = data[newline + 1:] if newline >= 0 else data
    return data, start > 0


def _fit_text(data: bytes, budget: int):
    """``data``, or its newest lines, deflating to at most ``budget`` bytes; ``None`` if nothing fits."""

    cut = False
    for _attempt in range(8):
        compressed = _deflated_size(data)
        if compressed <= budget:
            return data, cut
        keep = int(len(data) * budget / compressed * 0.9)
        if keep <= 0:
            return None, cut
        data = data[-keep:]
        newline = data.find(b'\n')
        if 0 <= newline < len(data) - 1:
            data = data[newline + 1:]
        cut = True
    return None, cut


def build_log_archive(zip_path, log_folders, image_folders, max_bytes: int = DEFAULT_MAX_BYTES,
                      max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS, now: float = None,
                      info_lines=()) -> ExportResult:
    """Write the recent logs and images to ``zip_path`` within ``max_bytes``.

    ``log_folders`` and ``image_folders`` are ``(folder, name_in_archive)`` pairs.
    """

    zip_path = Path(zip_path)
    now = time.time() if now is None else now
    cutoff = now - max_age_seconds
    result = ExportResult(zip_path)
    budget = max_bytes - MANIFEST_RESERVE - 22  # 22: end of central directory record
    used = 0

    zip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = zip_path.with_name(zip_path.name + '.part')
    try:
        with zipfile.ZipFile(tmp_path, 'w', zipfile.ZIP_DEFLATED, compresslevel=COMPRESS_LEVEL) as archive:
            for _mtime, path, arcname in _recent_files(log_folders, cutoff, result):
                remaining = budget - used - _entry_overhead(arcname)
                if remaining <= 0:
                    result.skipped_too_large.append(arcname)
                    continue
                try:
                    data, cut = _read_tail(path, MAX_LOG_READ_BYTES)
                except OSError:
                    continue
                data, fit_cut = _fit_text(data, remaining)
                if data is None:
                    result.skipped_too_large.append(arcname)
                    continue
                info = zipfile.ZipInfo.from_file(path, arcname)
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, data, compresslevel=COMPRESS_LEVEL)
                used += info.compress_size + _entry_overhead(arcname)
                result.included.append(arcname)
                if cut or fit_cut:
                    result.truncated.append(arcname)

            for _mtime, path, arcname in _recent_files(image_folders, cutoff, result):
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                stored = path.suffix.lower() in STORED_SUFFIXES
                # Deflated size is unknown before writing; the file size bounds it.
                cost = size + _entry_overhead(arcname)
                if used + cost > budget:
                    result.skipped_too_large.append(arcname)
                    continue
                try:
                    archive.write(path, arcname,
                                  compress_type=zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED)
                except OSError:
                    continue
                used += archive.getinfo(arcname).compress_size + _entry_overhead(arcname)
                result.included.append(arcname)

            manifest = [
                *info_lines,
                f'exported: {time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))}',
                f'window: files modified in the last {max_age_seconds / 3600:g} hours',
                f'size limit: {max_bytes} bytes',
                f'included: {len(result.included)}',
                f'older files left out: {result.skipped_old}',
                f'left out for size: {len(result.skipped_too_large)}',
            ]
            if result.truncated:
                manifest.append('cut to newest lines: ' + ', '.join(result.truncated))
            manifest_data = ('\n'.join(manifest) + '\n').encode('utf-8')
            if len(manifest_data) > MANIFEST_RESERVE - 512:
                manifest_data = manifest_data[:MANIFEST_RESERVE - 512]
            archive.writestr(MANIFEST_NAME, manifest_data)
        os.replace(tmp_path, zip_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    result.size = zip_path.stat().st_size
    return result
