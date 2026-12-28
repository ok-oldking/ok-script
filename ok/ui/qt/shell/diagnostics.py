"""Log, folder and OCR helpers offered from the connection popover."""

import os
import threading
import time
from pathlib import Path

from PySide6.QtCore import QCoreApplication

from ok.util.explorer import open_explorer_folder, reveal_in_explorer
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)


def _tr(text: str) -> str:
    # Strings keep their original translation context until i18n is regenerated.
    return QCoreApplication.translate("StartTab", text)


def open_install_folder() -> None:
    open_explorer_folder(os.getcwd())


def open_screenshot_folder() -> None:
    from ok import og
    screenshot = getattr(og.ok, 'screenshot', None)
    folder = getattr(screenshot, 'screenshot_folder', None)
    if folder is None:
        folder = Path.cwd() / "screenshots"
        logger.info(f'screenshot folder was not initialized; using fallback={str(folder)!r}')
    open_explorer_folder(folder)


def open_log_folder() -> None:
    open_explorer_folder(Path.cwd() / "logs")


_export_lock = threading.Lock()


def _export_sources():
    """(log folders, image folders) as ``(folder, name_in_archive)`` pairs."""

    from ok import og
    logs = [(Path.cwd() / "logs", "logs")]
    screenshot = getattr(og.ok, 'screenshot', None)
    folders = [getattr(screenshot, 'screenshot_folder', None) or Path.cwd() / "screenshots"]
    click_folder = getattr(screenshot, 'click_screenshot_folder', None)
    if click_folder:
        folders.append(click_folder)
    images = []
    for folder in folders:
        name = Path(folder).name or "screenshots"
        if any(existing == name for _folder, existing in images):
            name = f"{name}_{len(images)}"
        images.append((Path(folder), name))
    return logs, images


def _export_logs(zip_path: Path, log_folders, image_folders, info_lines) -> None:
    from ok import og
    from ok.ui.qt.util.Alert import alert_error
    from ok.util.log_export import build_log_archive
    try:
        started = time.perf_counter()
        result = build_log_archive(zip_path, log_folders, image_folders, info_lines=info_lines)
        logger.info(f'export_logs {zip_path} size={result.size} files={len(result.included)} '
                    f'left_out_for_size={len(result.skipped_too_large)} truncated={result.truncated} '
                    f'took={time.perf_counter() - started:.2f}s')
        reveal_in_explorer(zip_path)
    except Exception as e:
        logger.error('export_logs exception', e)
        alert_error(f"{og.app.tr('Export failed')}: {e}", tray=True)
    finally:
        _export_lock.release()


def export_logs() -> None:
    """Zip the last day of logs and screenshots, at most 20 MB, into Downloads.

    The work runs off the GUI thread; a second click while it runs is ignored.
    """

    from ok import og
    from ok.util.file import get_downloads_folder, sanitize_filename
    if not _export_lock.acquire(blocking=False):
        logger.info('export_logs already running')
        return
    try:
        app_name = sanitize_filename(str(og.config.get('gui_title') or 'ok-script'))
        stamp = time.strftime('%Y%m%d-%H%M%S')
        zip_path = Path(get_downloads_folder()) / f"{app_name}-log-{stamp}.zip"
        log_folders, image_folders = _export_sources()
        info_lines = [f"app: {og.config.get('gui_title')} {og.config.get('version', '')}".rstrip()]
        threading.Thread(target=_export_logs, args=(zip_path, log_folders, image_folders, info_lines),
                         name="ExportLogs", daemon=True).start()
    except Exception:
        _export_lock.release()
        raise


def _ocr_log() -> None:
    from ok import og
    from ok.ui.qt.util.Alert import alert_error, alert_info
    try:
        if og.executor.paused:
            alert_error(_tr("Please Start First"))
            return
        result = og.executor.get_all_tasks()[0].ocr(log=True, screenshot=True)
        alert_info(_tr(f"OCR success (Logged): {result}"))
        folder = og.ok.screenshot.screenshot_folder
        if folder:
            folder_abs = os.path.abspath(folder)
            if result:
                with open(os.path.join(folder_abs, 'ocr_result.txt'), 'w', encoding='utf-8') as f:
                    for box in result:
                        f.write(f"{box.name}, {box}, {box.confidence}\n")
            open_explorer_folder(folder_abs)
    except Exception as e:
        logger.error('debug ocr_log exception', e)


def ocr_log() -> None:
    threading.Thread(target=_ocr_log, name="OcrLog", daemon=True).start()


def screenshot_folder():
    from ok import og
    screenshot = getattr(og.ok, 'screenshot', None)
    return getattr(screenshot, 'screenshot_folder', None)


def capture(processor=None):
    """Save the current frame, with task boxes, and return the original's path or ``None``."""

    from ok import og
    from ok.core.screenshot import screenshot_file_stem
    from ok.device.capture import CAPTURE_BUSY_WAIT
    from ok.ui.qt.util.Alert import alert_error
    capture_method = og.device_manager.capture_method
    if capture_method is None:
        alert_error(QCoreApplication.translate('DebugTab', 'No Capture Available or Selected'))
        return None
    logger.info(f'capture with {capture_method}')
    try:
        frame = capture_method.get_frame(busy_wait=CAPTURE_BUSY_WAIT)
        if frame is None:
            alert_error(QCoreApplication.translate('DebugTab', 'Capture returned None'))
            return None
        screenshot = og.ok.screenshot
        return screenshot.generate_screen_shot(frame, screenshot.ui_dict, screenshot.screenshot_folder,
                                               screenshot_file_stem(type(capture_method).__name__), True, None,
                                               processor=processor)
    except Exception as e:
        logger.error('capture failed', e)
        alert_error(str(e))
        return None


def capture_screenshot(done=None) -> None:
    """Save a screenshot off the GUI thread; capturing can wait for a running task.

    ``done`` gets the saved file's path, or ``None``.
    """

    from ok import og

    processor = og.config.get('screenshot_processor')

    def run():
        path = None
        try:
            path = capture(processor=processor)
        finally:
            if done is not None:
                done(path)

    threading.Thread(target=run, name="Screenshot", daemon=True).start()
