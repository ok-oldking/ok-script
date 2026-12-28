import argparse
import atexit
import inspect
import logging
import os
import queue
import re
import sys
import traceback
from logging.handlers import TimedRotatingFileHandler, QueueHandler, QueueListener
from typing import Optional

from ok.util.file import ensure_dir_for_file, get_relative_path

# _ok_log_formatter = logging.Formatter('%(asctime)s %(levelname)s %(threadName)s %(message)s')
_ok_log_formatter = logging.Formatter(
    '%(asctime)s %(levelname)s %(threadName)s %(filename)s:%(lineno)d %(funcName)s %(message)s'
)
_ok_logger = logging.getLogger("ok")
_OK_STDOUT_HANDLER = "_ok_stdout_handler"
_file_listener = None
_file_handler = None
_queue_handler = None


def _ensure_default_console_logger():
    if _ok_logger.handlers:
        return
    if sys.stdout is None:
        # pythonw.exe: no console. NullHandler also keeps logging's
        # last-resort handler from trying to write to a missing stderr.
        _ok_logger.addHandler(logging.NullHandler())
        _ok_logger.setLevel(logging.DEBUG)
        return
    stdout_handler = logging.StreamHandler(sys.stdout)
    setattr(stdout_handler, _OK_STDOUT_HANDLER, True)
    stdout_handler.setFormatter(_ok_log_formatter)
    stdout_handler.setLevel(logging.DEBUG)
    _ok_logger.addHandler(stdout_handler)
    _ok_logger.setLevel(logging.DEBUG)


class Logger:
    def __init__(self, name: str):
        _ensure_default_console_logger()
        self.logger = _ok_logger
        self.name = name.split('.')[-1]

    def debug(self, message):
        # Skip building the prefixed message when DEBUG is off.
        if self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(f"{self.name}:{message}")

    def info(self, message):
        if self.logger.isEnabledFor(logging.INFO):
            self.logger.info(f"{self.name}:{message}")

    def warning(self, message):
        self.logger.warning(f"{self.name}:{message}", stacklevel=2)

    def error(self, message, exception: Optional[Exception] = None):
        stack_trace_str = self.exception_to_str(exception)
        self.logger.error(f"{self.name}:{message} {stack_trace_str}", stacklevel=2)

    def exception(self, message, *args, **kwargs):
        self.logger.exception(f"{self.name}:{message}", *args, **kwargs)

    def critical(self, message):
        self.logger.critical(f"{self.name}:{message}", stacklevel=2)

    @staticmethod
    def call_stack() -> str:
        stack = ""
        for frame_info in inspect.stack():
            frame = frame_info.frame
            stack += (f"  File: {frame.f_code.co_filename}, "
                      f"Line: {frame.f_lineno}, "
                      f"Function: {frame.f_code.co_name}\n")
        return stack

    @staticmethod
    def get_logger(name: str):
        return Logger(name)

    @staticmethod
    def exception_to_str(exception: Exception) -> str:
        stack_trace_str = ""
        if exception is not None:
            try:
                # Format the exception that was passed in, not whatever
                # sys.exc_info() holds; outside an except block that is None.
                if isinstance(exception, BaseException):
                    stack_trace_str = ''.join(traceback.format_exception(
                        type(exception), exception, exception.__traceback__))
                else:
                    stack_trace_str = traceback.format_exc()
            except Exception as e:
                stack_trace_str = f"Error formatting exception: {str(e)}"
        return stack_trace_str


class _PrefixAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        return f"{self.extra['name']}:{msg}", kwargs


def get_std_logger(name: str) -> logging.LoggerAdapter:
    """Return a standard-library logger writing to ok's handlers.

    Unlike :class:`Logger`, it accepts printf-style arguments
    (``log.info("%s", value)``), which third-party libraries such as pyappify use.
    """
    _ensure_default_console_logger()
    return _PrefixAdapter(_ok_logger, {'name': name.split('.')[-1]})


def _log_exception_handler(exc_type, exc_value, exc_traceback):
    if _ok_logger is not None:
        tb_lines = traceback.format_exception(exc_type, exc_value, exc_traceback)
        tb_text = ''.join(tb_lines)
        _ok_logger.error(f"Uncaught exception: {tb_text}")


sys.excepthook = _log_exception_handler


class InfoFilter(logging.Filter):
    def filter(self, record):
        return record.levelno < logging.ERROR


class SafeFileHandler(TimedRotatingFileHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.namer = self._rotation_filename

    def _rotation_filename(self, default_name):
        dir_name, file_name = os.path.split(default_name)
        base_name = os.path.basename(self.baseFilename)
        prefix = base_name + '.'
        if base_name.endswith('.log') and file_name.startswith(prefix):
            suffix = file_name[len(prefix):]
            stem = base_name[:-4]
            return os.path.join(dir_name, f'{stem}.{suffix}.log')
        return default_name

    def emit(self, record):
        # QueueListener can still deliver records while logging is shutting down.
        # A closed handler cannot write them, and reporting that expected state via
        # handleError() produces a traceback for every queued record.
        if self.stream is None or self.stream.closed:
            return
        try:
            super().emit(record)
        except Exception:
            self.handleError(record)

    def getFilesToDelete(self):
        if self.backupCount <= 0:
            return []

        dir_name, base_name = os.path.split(self.baseFilename)
        if not base_name.endswith('.log'):
            return super().getFilesToDelete()

        stem = base_name[:-4]
        date_pattern = self.extMatch.pattern
        new_pattern = re.compile(rf'^{re.escape(stem)}\.({date_pattern})\.log$')
        legacy_pattern = re.compile(rf'^{re.escape(base_name)}\.({date_pattern})$')
        result = []

        for file_name in os.listdir(dir_name):
            new_match = new_pattern.fullmatch(file_name)
            legacy_match = legacy_pattern.fullmatch(file_name)
            if new_match or legacy_match:
                file_path = os.path.join(dir_name, file_name)
                result.append((os.path.getmtime(file_path), os.path.getctime(file_path), file_path))

        if len(result) <= self.backupCount:
            return []

        result.sort()
        return [path for _, _, path in result[:len(result) - self.backupCount]]


class CommunicateHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        from ok.core.events import communicate
        self.communicate = communicate
        self.failure_handler = None
        self._reported_failure = False

    def emit(self, record):
        try:
            log_message = self.format(record)
            self.communicate.log.emit(record.levelno, log_message)
        except Exception as error:
            # This observer must not stop the queue, or break synchronous
            # logging when file logging is disabled.
            if self._reported_failure:
                return
            self._reported_failure = True
            if self.failure_handler is not None:
                notice = logging.LogRecord(
                    "ok", logging.WARNING, __file__, 0,
                    "UI log delivery failed (%s); file logging remains active",
                    (type(error).__name__,), None,
                )
                # Do not re-enter the logger or include the original record.
                try:
                    self.failure_handler.handle(notice)
                except Exception:
                    pass


def config_logger(config=None, name='ok-script'):
    global _file_listener, _file_handler, _queue_handler

    # Stop new records entering the old queue before draining and closing its
    # listener. Other application threads may continue logging during this call.
    stop_logging()
    if _file_handler is not None:
        _file_handler.close()
        _file_handler = None

    # add_help=False: -h means --headless (ok.util.process), argparse's -h/--help would exit here.
    parser = argparse.ArgumentParser(description='Process some parameters.', add_help=False)
    parser.add_argument('--parent_pid', type=int, help='Parent process ID', default=0)
    args, _ = parser.parse_known_args()

    if not config:
        config = {'debug': True}
    if config.get('debug'):
        _ok_logger.setLevel(logging.DEBUG)
    else:
        _ok_logger.setLevel(logging.INFO)

    sinks = []
    existing_stdout_handler = _get_stdout_handler()
    _ok_logger.handlers = []

    # Under pythonw.exe sys.stdout and sys.stderr are None. A StreamHandler
    # for them fails and swallows an exception on every record, so skip them.
    if args.parent_pid == 0 and sys.stdout is not None:
        stdout_handler = existing_stdout_handler or logging.StreamHandler(sys.stdout)
        setattr(stdout_handler, _OK_STDOUT_HANDLER, True)
        stdout_handler.setFormatter(_ok_log_formatter)
        stdout_handler.filters = []
        stdout_handler.addFilter(InfoFilter())
        if config.get('debug'):
            stdout_handler.setLevel(logging.DEBUG)
        else:
            stdout_handler.setLevel(logging.INFO)
        sinks.append(stdout_handler)

    if sys.stderr is not None:
        stderr_handler = logging.StreamHandler(sys.stderr)
        stderr_handler.setFormatter(_ok_log_formatter)
        stderr_handler.setLevel(logging.ERROR)
        sinks.append(stderr_handler)

    communicate_handler = CommunicateHandler()
    communicate_handler.setFormatter(_ok_log_formatter)
    sinks.append(communicate_handler)
    logging.getLogger().handlers = []

    if _should_skip_file_logging(config):
        for handler in sinks:
            _ok_logger.addHandler(handler)
        return

    logger_file = get_relative_path(os.path.join('logs', name + '.log'))
    ensure_dir_for_file(logger_file)

    _file_handler = SafeFileHandler(logger_file, when="midnight", interval=1,
                                    backupCount=7, encoding='utf-8')
    _file_handler.setFormatter(_ok_log_formatter)
    _file_handler.setLevel(logging.DEBUG)
    communicate_handler.failure_handler = _file_handler
    sinks.insert(0, _file_handler)

    # The thread that logs only enqueues; formatting and console, file and
    # signal output all happen on the listener thread. Console writes on
    # Windows are slow enough to stall capture and task loops.
    log_queue = queue.SimpleQueue()
    _file_listener = QueueListener(log_queue, *sinks, respect_handler_level=True)
    _file_listener.start()
    queue_handler = QueueHandler(log_queue)
    _ok_logger.addHandler(queue_handler)
    _queue_handler = queue_handler


def stop_logging():
    """Write out queued records and stop the listener thread. Safe to call twice."""

    global _file_listener, _queue_handler
    if _queue_handler is not None:
        _ok_logger.removeHandler(_queue_handler)
        _queue_handler.close()
        _queue_handler = None
    if _file_listener is not None:
        try:
            _file_listener.stop()
        except Exception:
            pass
        _file_listener = None


# The listener thread is a daemon; without this, records still queued when
# the interpreter exits (often the last error before a crash) are lost.
atexit.register(stop_logging)


def _should_skip_file_logging(config):
    if config and config.get('disable_file_log'):
        return True
    return os.environ.get("OK_DISABLE_FILE_LOG") == "1" or "pytest" in sys.modules


def _get_stdout_handler():
    for handler in _ok_logger.handlers:
        if getattr(handler, _OK_STDOUT_HANDLER, False):
            return handler
    return None
