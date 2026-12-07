# Copyright 2016-2020 Christoph Reiter
# SPDX-License-Identifier: MIT

import os
import argparse
import asyncio
from collections.abc import Generator
from contextlib import contextmanager, nullcontext, suppress
from functools import partial
from threading import Thread

from granian import Granian
from granian.constants import Interfaces
from granian.server import MPServer, MTServer
from starlette.types import ASGIApp


def load_app(args: argparse.Namespace) -> ASGIApp:
    from app import appconfig, asgi_app, logger

    if args.cache:
        base = os.path.dirname(os.path.realpath(__file__))
        cache_dir = os.path.join(base, ".app.cache")
        logger.info(f"Using cache: {repr(cache_dir)}")
        appconfig.CACHE_DIR = cache_dir

    if args.no_extern:
        logger.info("Not using external repos")
        appconfig.NO_EXTERN = True

    return asgi_app


@contextmanager
def dedicated_updater(server: MPServer | MTServer) -> Generator[None]:
    from app.fetch.update import update_loop

    with asyncio.Runner() as runner:
        loop = runner.get_loop()
        task = loop.create_task(update_loop())

        def run_updater() -> None:
            with suppress(asyncio.CancelledError):
                loop.run_until_complete(task)

        updater = Thread(target=run_updater, name="updater")
        server.on_startup(updater.start)
        try:
            yield
        finally:
            if updater.ident is not None:
                loop.call_soon_threadsafe(task.cancel)
                updater.join()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("-c", "--cache", action="store_true", help="use local repo cache")
    parser.add_argument(
        "-n", "--no-extern", action="store_true", help="only use MSYS2 data, no external repos"
    )
    parser.add_argument("--host", default="127.0.0.1", help="bind address")
    parser.add_argument("-p", "--port", type=int, default=8160, help="port number")
    args = parser.parse_args()

    threaded = Granian is MTServer
    server = Granian(
        "app:asgi_app",
        address=args.host,
        port=args.port,
        workers=int(os.environ.get("GRANIAN_WORKERS", "4")) if threaded else 1,
        # The dedicated updater shares state with threads in the same process.
        interface=Interfaces.ASGINL if threaded else Interfaces.ASGI,
        log_access=True,
    )
    updater = (
        dedicated_updater(server)
        if threaded and not os.environ.get("NO_UPDATE_THREAD")
        else nullcontext()
    )
    with updater:
        server.serve(target_loader=partial(load_app, args), wrap_loader=False)


if __name__ == "__main__":
    main()
