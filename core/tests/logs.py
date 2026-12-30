"""Everything the configured loggers write while a block runs."""
import logging
from contextlib import contextmanager


class _Collector(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.setFormatter(logging.Formatter('%(name)s: %(message)s'))
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))


@contextmanager
def captured_logs():
    """The lines (with tracebacks) of every logger, at the levels the project
    sets: assertLogs() follows one logger and lowers its level."""
    collector = _Collector()
    loggers = [logging.getLogger()] + [
        logger for logger in list(logging.root.manager.loggerDict.values())
        if isinstance(logger, logging.Logger) and not logger.propagate
    ]
    for logger in loggers:
        logger.addHandler(collector)
    try:
        yield collector.lines
    finally:
        for logger in loggers:
            logger.removeHandler(collector)
