"""Forked from cognee/infrastructure/utils/run_async.py (Apache 2.0)"""

import asyncio
import contextvars
import inspect
from collections.abc import Callable
from concurrent.futures import Executor
from functools import partial
from typing import Any, TypeVar

T = TypeVar("T")


async def run_async(
    func: Callable[..., T],
    *args: Any,
    loop: asyncio.AbstractEventLoop | None = None,
    executor: Executor | None = None,
    **kwargs: Any,
) -> T:
    if loop is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = asyncio.get_event_loop()

    if "loop" in inspect.signature(func).parameters:
        pfunc = partial(func, *args, loop=loop, **kwargs)
    else:
        pfunc = partial(func, *args, **kwargs)

    # Propagate contextvars into the executor thread: S3 scope attribution and other
    # per-request contexts must survive the boto3 offload. Changes made inside the
    # thread remain local to that copied context.
    ctx = contextvars.copy_context()
    return await loop.run_in_executor(executor, ctx.run, pfunc)
