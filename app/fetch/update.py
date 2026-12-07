# Copyright 2016-2020 Christoph Reiter
# SPDX-License-Identifier: MIT

import asyncio
import sys
import time
import traceback
from copy import copy
from threading import Lock

from aiolimiter import AsyncLimiter

from .. import appconfig
from ..appconfig import UPDATE_INTERVAL, UPDATE_MIN_INTERVAL, UPDATE_MIN_RATE
from ..appstate import get_state, publish_state, use_state
from ..utils import logger
from .arch import update_arch_versions
from .buildstatus import update_build_status
from .cygwin import update_cygwin_versions
from .gentoo import update_gentoo_versions
from .source import update_source
from .sourceinfos import update_sourceinfos
from .cdx import update_cdx


_trigger_lock = Lock()
_update_trigger: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None
_update_pending = False


def queue_update() -> None:
    global _update_pending

    with _trigger_lock:
        if _update_trigger is not None and not _update_pending:
            loop, trigger = _update_trigger
            loop.call_soon_threadsafe(trigger.set)
            _update_pending = True


async def wait_for_update(trigger: asyncio.Event) -> None:
    global _update_pending

    await trigger.wait()
    with _trigger_lock:
        trigger.clear()
        _update_pending = False


async def trigger_loop() -> None:
    while True:
        logger.info(f"Sleeping for {UPDATE_INTERVAL}")
        await asyncio.sleep(UPDATE_INTERVAL)
        queue_update()


async def update_loop() -> None:
    global _update_pending, _update_trigger

    trigger = asyncio.Event()
    with _trigger_lock:
        _update_trigger = (asyncio.get_running_loop(), trigger)

    timer = asyncio.create_task(trigger_loop())
    try:
        await run_updates(trigger)
    finally:
        with _trigger_lock:
            _update_trigger = None
            _update_pending = False
        timer.cancel()
        await asyncio.gather(timer, return_exceptions=True)


async def run_updates(trigger: asyncio.Event) -> None:
    rate_limit = AsyncLimiter(UPDATE_MIN_RATE, UPDATE_MIN_INTERVAL)
    while True:
        async with rate_limit:
            logger.info("check for updates")
            t0 = time.monotonic()
            # Build the next snapshot privately. Fetchers replace whole sections
            # and leave the data shared with the previous snapshot untouched.
            state = copy(get_state())
            with use_state(state):
                awaitables = []
                if not appconfig.NO_EXTERN:
                    awaitables.extend(
                        [
                            update_cygwin_versions(),
                            update_gentoo_versions(),
                            update_arch_versions(),
                        ]
                    )
                awaitables.extend(
                    [
                        update_source(),
                        update_sourceinfos(),
                        update_build_status(),
                        update_cdx(),
                    ]
                )
                results = await asyncio.gather(*awaitables, return_exceptions=True)

            errors = [result for result in results if isinstance(result, BaseException)]
            for error in errors:
                traceback.print_exception(error, file=sys.stdout)
            if not errors:
                state.ready = True
                elapsed = time.monotonic() - t0
                logger.info(f"done in {elapsed:.1f}s")
            publish_state(state)

            logger.info("Waiting for next update")
        await wait_for_update(trigger)
        # XXX: it seems some updates don't propagate right away, so wait a bit
        await asyncio.sleep(5)
