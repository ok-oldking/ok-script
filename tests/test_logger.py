import logging
import logging.handlers
from unittest.mock import Mock

import pytest

import ok.util.logger as logger_module
from ok.util.logger import SafeFileHandler, config_logger


@pytest.mark.parametrize("use_exception_message", [False, True])
def test_logger_exception_preserves_original_traceback(caplog, use_exception_message):
    logger = logger_module.Logger.get_logger("ok.ui.qt.MainWindow")
    logger.logger = logging.getLogger("test.logger_exception")

    try:
        raise RuntimeError("schedule resolution failed")
    except RuntimeError as error:
        logger.exception(error if use_exception_message else "schedule task index sync failed in __init__")

    record = caplog.records[-1]
    assert record.levelno == logging.ERROR
    assert record.getMessage().startswith("MainWindow:")
    assert record.exc_info[0] is RuntimeError
    assert str(record.exc_info[1]) == "schedule resolution failed"
    assert "Traceback (most recent call last)" in caplog.text
    assert "RuntimeError: schedule resolution failed" in caplog.text


def test_logger_error_formats_passed_exception_outside_except_block(caplog):
    logger = logger_module.Logger.get_logger("ok.test")
    logger.logger = logging.getLogger("test.logger_error")

    try:
        raise ValueError("captured earlier")
    except ValueError as error:
        saved = error
    logger.error("later", saved)

    assert "ValueError: captured earlier" in caplog.text
    assert "NoneType: None" not in caplog.text


def test_logger_debug_skips_disabled_level(caplog):
    logger = logger_module.Logger.get_logger("ok.test")
    logger.logger = logging.getLogger("test.logger_debug_disabled")
    logger.logger.setLevel(logging.INFO)

    logger.debug("hidden")
    logger.info("shown")

    assert "hidden" not in caplog.text
    assert "test:shown" in caplog.text


def _restore_logger_state(monkeypatch):
    monkeypatch.setattr(logger_module._ok_logger, "handlers", list(logger_module._ok_logger.handlers))
    monkeypatch.setattr(logger_module._ok_logger, "level", logger_module._ok_logger.level)


def test_config_logger_routes_all_handlers_through_queue(tmp_path, monkeypatch):
    _restore_logger_state(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logger_module, "_should_skip_file_logging", lambda config: False)
    monkeypatch.setattr(logger_module, "CommunicateHandler", logging.NullHandler)
    try:
        config_logger({"debug": True}, name="queued")
        assert [type(h) for h in logger_module._ok_logger.handlers] == [logging.handlers.QueueHandler]

        logger_module.Logger.get_logger("ok.test").info("through the queue")
        logger_module.stop_logging()

        text = (tmp_path / "logs" / "queued.log").read_text(encoding="utf-8")
        assert "test:through the queue" in text
    finally:
        logger_module.stop_logging()
        if logger_module._file_handler is not None:
            logger_module._file_handler.close()
            logger_module._file_handler = None


def test_config_logger_skips_missing_console_streams(monkeypatch):
    _restore_logger_state(monkeypatch)
    monkeypatch.setattr(logger_module.sys, "stdout", None)
    monkeypatch.setattr(logger_module.sys, "stderr", None)
    monkeypatch.setattr(logger_module, "CommunicateHandler", logging.NullHandler)

    config_logger({"debug": False})

    assert not any(isinstance(h, logging.StreamHandler) for h in logger_module._ok_logger.handlers)


def test_config_logger_does_not_create_file_log_during_pytest(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    config_logger({"debug": False})

    assert not (tmp_path / "logs").exists()


def test_safe_file_handler_ignores_records_after_close(tmp_path, capsys):
    handler = SafeFileHandler(tmp_path / "test.log", when="midnight")
    handler.close()

    handler.emit(logging.makeLogRecord({"msg": "late shutdown message"}))

    assert capsys.readouterr().err == ""


def test_config_logger_detaches_queue_handler_before_stopping_listener(monkeypatch):
    queue_handler = Mock(spec=logging.Handler)
    listener = Mock()
    file_handler = Mock(spec=logging.Handler)
    logger_module._ok_logger.addHandler(queue_handler)
    logger_module._queue_handler = queue_handler
    logger_module._file_listener = listener
    logger_module._file_handler = file_handler

    monkeypatch.setattr(logger_module, "_should_skip_file_logging", lambda config: True)
    monkeypatch.setattr(logger_module, "CommunicateHandler", logging.NullHandler)

    def assert_queue_handler_was_detached():
        assert queue_handler not in logger_module._ok_logger.handlers

    listener.stop.side_effect = assert_queue_handler_was_detached

    config_logger({"debug": False})

    listener.stop.assert_called_once_with()
    queue_handler.close.assert_called_once_with()
    file_handler.close.assert_called_once_with()


def test_ui_log_failure_does_not_stop_file_listener(tmp_path, monkeypatch):
    from ok.core.events import communicate

    _restore_logger_state(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logger_module, "_should_skip_file_logging", lambda config: False)
    monkeypatch.setattr(logger_module.sys, "stdout", None)
    monkeypatch.setattr(logger_module.sys, "stderr", None)
    attempted = []

    def fail_ui(level, message):
        attempted.append(message)
        raise RuntimeError("private UI error detail")

    try:
        with communicate.log.subscribed(fail_ui):
            config_logger({"debug": False}, name="ui_failure")
            logger = logger_module.Logger.get_logger("ok.test")
            for i in range(50):
                logger.info(f"record {i:02d}")
            logger_module.stop_logging()

        text = (tmp_path / "logs" / "ui_failure.log").read_text(encoding="utf-8")
        assert len(attempted) == 50
        assert all(f"test:record {i:02d}" in text for i in range(50))
        assert text.count("UI log delivery failed (RuntimeError)") == 1
        assert "private UI error detail" not in text
    finally:
        logger_module.stop_logging()
        if logger_module._file_handler is not None:
            logger_module._file_handler.close()
            logger_module._file_handler = None


def test_ui_log_failure_with_file_logging_disabled(tmp_path, monkeypatch):
    from ok.core.events import communicate

    _restore_logger_state(monkeypatch)
    monkeypatch.chdir(tmp_path)

    def fail_ui(*args):
        raise RuntimeError("UI unavailable")

    with communicate.log.subscribed(fail_ui):
        config_logger({"debug": False, "disable_file_log": True})
        logger_module.Logger.get_logger("ok.test").info("must not raise")

    assert not (tmp_path / "logs").exists()
