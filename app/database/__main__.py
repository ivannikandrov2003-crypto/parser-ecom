"""Применение миграций PostgreSQL."""

import logging

from config import LOG_LEVEL

from . import migrate

logging.basicConfig(level=LOG_LEVEL)
migrate()
