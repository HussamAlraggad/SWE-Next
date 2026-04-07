import logging
import os
from pathlib import Path
from rich.logging import RichHandler
from logging import Logger, INFO, WARNING, ERROR, CRITICAL, DEBUG


# Create a function to set up the logger.
def setup_logging(name="r2e", level=logging.WARNING, log_file=None, console=True):
    # Create a logger with the name provided.
    logger = logging.getLogger(name)

    # if logger.hasHandlers():
    #     return logger

    # Clear existing handlers instead of skipping
    logger.handlers.clear()

    logger.setLevel(level)
    logger.propagate = False

    if console:
        # Create a RichHandler for colored console output with default formatting.
        rich_handler = RichHandler(rich_tracebacks=True)
        rich_handler.setLevel(level)
        logger.addHandler(rich_handler)

    # Optionally, set up a file handler to log to a file if a filename is provided.
    if log_file:
        log_path = Path(log_file)
        if not log_path.is_absolute():
            root = os.getenv("R2EGYM_LOG_ROOT")
            if root:
                log_path = Path(root) / log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_path)
        file_handler.setLevel(level)
        file_formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(filename)s:%(lineno)d  %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        file_handler.setFormatter(file_formatter)
        logger.addHandler(file_handler)

    return logger
