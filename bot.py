"""Compatibility entry point for manual news collection."""

import asyncio
import logging

from app.pipeline.collection import run_once
from config import LOG_LEVEL

def main():
    logging.basicConfig(level=LOG_LEVEL)
    asyncio.run(run_once(force=True))


if __name__ == "__main__":
    main()
