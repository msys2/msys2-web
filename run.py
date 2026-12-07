# Copyright 2016-2020 Christoph Reiter
# SPDX-License-Identifier: MIT

import os
import argparse
from functools import partial

from granian import Granian
from granian.constants import Interfaces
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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("-c", "--cache", action="store_true", help="use local repo cache")
    parser.add_argument(
        "-n", "--no-extern", action="store_true", help="only use MSYS2 data, no external repos"
    )
    parser.add_argument("-p", "--port", type=int, default=8160, help="port number")
    args = parser.parse_args()

    Granian(
        "app:asgi_app",
        address="127.0.0.1",
        port=args.port,
        interface=Interfaces.ASGI,
        log_access=True,
    ).serve(target_loader=partial(load_app, args), wrap_loader=False)


if __name__ == "__main__":
    main()
