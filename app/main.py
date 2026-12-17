"""Web application for reading and refreshing the news feed."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from psycopg import Error

from config import ADMIN_PASSWORD, LOG_LEVEL

from .web.routes import router

logging.basicConfig(level=LOG_LEVEL)
logger = logging.getLogger(__name__)

if ADMIN_PASSWORD:
    from .web.admin import admin_app, configure_admin


@asynccontextmanager
async def lifespan(_app):
    if ADMIN_PASSWORD:
        await configure_admin()
    yield


app = FastAPI(title="Новости e-commerce", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "web" / "static"), name="static")
app.include_router(router)
if ADMIN_PASSWORD:
    app.mount("/admin", admin_app, name="admin")


@app.exception_handler(Error)
async def database_failure(request: Request, error: Error) -> JSONResponse:
    logger.error("PostgreSQL error while handling %s", request.url.path, exc_info=error)
    return JSONResponse({"detail": "Хранилище новостей недоступно"}, status_code=503)


if ADMIN_PASSWORD:
    admin_app.add_exception_handler(Error, database_failure)
