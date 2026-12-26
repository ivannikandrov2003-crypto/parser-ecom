"""Веб-приложение для чтения и обновления новостной ленты."""

import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from psycopg import Error

from config import ADMIN_PASSWORD, LOG_LEVEL

from .routes import router

logging.basicConfig(level=LOG_LEVEL)
logger = logging.getLogger(__name__)

if ADMIN_PASSWORD:
    from .admin import admin_app


app = FastAPI(title="Новости e-commerce")
app.mount("/static", StaticFiles(directory=Path(__file__).resolve().parents[1] / "frontend" / "static"), name="static")
app.include_router(router)
if ADMIN_PASSWORD:
    app.mount("/admin", admin_app, name="admin")


@app.exception_handler(Error)
async def database_failure(request: Request, error: Error) -> JSONResponse:
    logger.error("Ошибка PostgreSQL при запросе %s", request.url.path, exc_info=error)
    return JSONResponse({"detail": "Хранилище новостей недоступно"}, status_code=503)


if ADMIN_PASSWORD:
    admin_app.add_exception_handler(Error, database_failure)
