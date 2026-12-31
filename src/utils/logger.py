"""
Logging utility for the Self-Healing System.
Provides consistent logging across all components.
"""

import logging
from copy import copy
import os
import sys
import collections
import threading
from pathlib import Path
from datetime import datetime
from typing import Optional
from config import get_config

# Force unbuffered output globally
os.environ["PYTHONUNBUFFERED"] = "1"


# Always log to a file as well, so we never lose webhook logs
_LOG_DIR = get_config().logs_path
_LOG_DIR.mkdir(parents=True, exist_ok=True)
_APP_LOG_FILE = _LOG_DIR / "app.log"

# Thread-safe buffer for real-time WebSocket log broadcasting
_ws_log_buffer: collections.deque = collections.deque(maxlen=500)
_ws_log_lock = threading.Lock()


class WebSocketLogHandler(logging.Handler):
    """Logging handler that pushes formatted records to an in-memory buffer
    for real-time broadcasting to dashboard WebSocket clients."""

    def emit(self, record):
        try:
            entry = {
                "timestamp": self.format_time(record),
                "logger": record.name,
                "level": record.levelname,
                "message": record.getMessage(),
            }
            with _ws_log_lock:
                _ws_log_buffer.append(entry)
        except Exception:
            pass

    @staticmethod
    def format_time(record):
        return datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")


def get_ws_log_buffer():
    """Return the global WebSocket log buffer (deque) and its lock."""
    return _ws_log_buffer, _ws_log_lock


def setup_logger(
    name: str,
    log_file: Optional[Path] = None,
    level: int = logging.INFO,
    console_output: bool = True,
) -> logging.Logger:
    """
    Set up a logger with file and/or console output.
    
    Args:
        name: Logger name
        log_file: Optional path to log file
        level: Logging level
        console_output: Whether to output to console
        
    Returns:
        Configured logger instance
    """
    logger = logging.getLogger(name)
    logger.setLevel(level)
    for existing in logger.handlers[:]:
        logger.removeHandler(existing)
        try:
            existing.close()
        except Exception:
            pass
    # Create formatter
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(name)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )
    
    # Console handler
    if console_output:
        console_handler = FlushingStreamHandler()
        console_handler.setLevel(level)
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)
    
    # File handler (always add app-wide log)
    file_handler = logging.FileHandler(_APP_LOG_FILE, encoding="utf-8")
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    # WebSocket broadcast handler (real-time dashboard)
    ws_handler = WebSocketLogHandler()
    ws_handler.setLevel(level)
    logger.addHandler(ws_handler)

    # Additional file handler
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    
    return logger


def get_logger(name: str) -> logging.Logger:
    """Get an existing logger by name."""
    return logging.getLogger(name)


class FlushingStreamHandler(logging.StreamHandler):
    """StreamHandler that writes to stderr and flushes after every record.
    stderr is unbuffered on most platforms, avoiding lost logs on Windows."""
    def __init__(self):
        super().__init__(sys.stderr)

    def emit(self, record):
        super().emit(record)
        self.flush()


class ColoredFormatter(logging.Formatter):
    """Custom formatter with color support for console output."""
    
    COLORS = {
        "DEBUG": "\033[36m",     # Cyan
        "INFO": "\033[32m",      # Green
        "WARNING": "\033[33m",   # Yellow
        "ERROR": "\033[31m",     # Red
        "CRITICAL": "\033[35m",  # Magenta
        "RESET": "\033[0m",
    }
    
    def format(self, record: logging.LogRecord) -> str:
        # Keep terminal styling out of the file and dashboard handlers.
        record = copy(record)
        color = self.COLORS.get(record.levelname, self.COLORS["RESET"])
        reset = self.COLORS["RESET"]
        record.levelname = f"{color}{record.levelname}{reset}"
        return super().format(record)


def setup_colored_logger(name: str, level: int = logging.INFO) -> logging.Logger:
    """Set up a logger with colored console output + file logging."""
    logger = logging.getLogger(name)
    logger.setLevel(level)
    for existing in logger.handlers[:]:
        logger.removeHandler(existing)
        try:
            existing.close()
        except Exception:
            pass

    from observability import JsonFormatter, json_logging_enabled
    if json_logging_enabled():
        console_formatter = JsonFormatter()
        file_formatter = JsonFormatter()
    else:
        console_formatter = ColoredFormatter(
            fmt="%(asctime)s | %(name)s | %(levelname)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"
        )
        file_formatter = logging.Formatter(
            fmt="%(asctime)s | %(name)s | %(levelname)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"
        )
    
    handler = FlushingStreamHandler()
    handler.setFormatter(console_formatter)
    logger.addHandler(handler)
    
    # Always log to file as well
    file_handler = logging.FileHandler(_APP_LOG_FILE, encoding="utf-8")
    file_handler.setLevel(level)
    file_handler.setFormatter(file_formatter)
    logger.addHandler(file_handler)

    # WebSocket broadcast handler (real-time dashboard)
    ws_handler = WebSocketLogHandler()
    ws_handler.setLevel(level)
    logger.addHandler(ws_handler)
    
    return logger
