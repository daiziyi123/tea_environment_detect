"""Local rotating logs for the single receiver process."""
import logging
from logging.handlers import RotatingFileHandler


def configure_logging(directory):
    pattern = "%(asctime)s %(name)s %(levelname)s %(message)s"
    formatter = logging.Formatter(pattern)
    logging.basicConfig(level=logging.INFO, format=pattern)
    if directory is None:
        return
    directory.mkdir(parents=True, exist_ok=True)

    def handler(filename, level):
        output = RotatingFileHandler(directory / filename, maxBytes=5 * 1024 * 1024, backupCount=5,
                                     encoding="utf-8", delay=True)
        output.setLevel(level)
        output.setFormatter(formatter)
        return output

    for category, filename in {"tcp": "tcp_server", "telemetry": "telemetry", "gps": "gps",
                               "database": "database", "api": "api"}.items():
        logging.getLogger("tea." + category).addHandler(handler(filename + ".log", logging.INFO))
    logging.getLogger().addHandler(handler("error.log", logging.ERROR))
