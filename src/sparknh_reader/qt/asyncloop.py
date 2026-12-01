"""An asyncio loop on a thread of its own, for Qt windows."""

import asyncio
import concurrent.futures
import threading
from collections.abc import Coroutine


class AsyncLoop:
    """An asyncio loop in a background thread, so slow work (downloads, git and gh calls) never freezes a window."""

    def __init__(self, name: str = "sparknh-async") -> None:
        self.loop = asyncio.new_event_loop()  # a proactor loop on Windows: subprocesses work
        self.thread = threading.Thread(target=self.loop.run_forever, name=name, daemon=True)
        self.thread.start()
        self.stopping = False
        self.tasks: set[asyncio.Task] = set()  # what was submitted and still runs: what stop() cancels

    def submit(self, coro: Coroutine) -> concurrent.futures.Future:
        async def tracked() -> object:
            task = asyncio.current_task()
            self.tasks.add(task)
            try:
                return await coro
            finally:
                self.tasks.discard(task)

        return asyncio.run_coroutine_threadsafe(tracked(), self.loop)

    def stop(self) -> None:
        """Cancel what is still running (a fetch when the window closes), let it clean up, then stop.

        Only the submitted tasks are cancelled: their own tasks follow. Cancelling every task would also cancel
        asyncio's own, such as the one that connects a new process's pipes, and a git call starting then would
        wait for them for ever."""
        if self.stopping:  # the window was closed before
            return
        self.stopping = True

        async def shutdown() -> None:
            tasks = set(self.tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.wait(tasks, timeout=2.5)  # the rest is left behind rather than holding the exit
            self.loop.stop()

        asyncio.run_coroutine_threadsafe(shutdown(), self.loop)
        self.thread.join(timeout=3)  # git and gh processes killed before the app exits, not left behind
