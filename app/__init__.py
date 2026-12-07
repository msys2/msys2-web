# Copyright 2016-2020 Christoph Reiter
# SPDX-License-Identifier: MIT

import os
import asyncio
from contextlib import asynccontextmanager, suppress
from collections.abc import AsyncGenerator

from fastapi import FastAPI, Request
from granian.utils.proxies import wrap_asgi_with_proxy_headers
from starlette.types import Scope, Receive, Send

from .appstate import get_state, use_state
from .web import webapp, check_is_ready
from .api import api
from .utils import logger
from .fetch.update import update_loop


# https://github.com/tiangolo/fastapi/issues/1480
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    if os.environ.get("NO_UPDATE_THREAD"):
        yield
        return

    task = asyncio.create_task(update_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(openapi_url=None, lifespan=lifespan)
webapp.mount("/api", api, name="api")
app.mount("/", webapp)


# https://github.com/tiangolo/fastapi/issues/1472
if not os.environ.get("NO_MIDDLEWARE"):
    app.middleware("http")(check_is_ready)


@webapp.exception_handler(Exception)
async def webapp_exception_handler(request: Request, exc: Exception) -> None:
    import traceback

    logger.error("".join(traceback.format_tb(exc.__traceback__)))
    raise exc


@api.exception_handler(Exception)
async def api_exception_handler(request: Request, exc: Exception) -> None:
    import traceback

    logger.error("".join(traceback.format_tb(exc.__traceback__)))
    raise exc


async def serve_app(scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] == "http":
        with use_state(get_state()):
            await app(scope, receive, send)
    else:
        await app(scope, receive, send)


asgi_app = wrap_asgi_with_proxy_headers(
    serve_app, trusted_hosts=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1")
)
