"""One isolated coding process, independent of the foreground QQ tool lifetime."""
import asyncio
import contextvars
from dataclasses import dataclass
import time

from qunling.qq_recall import protect, query_keys
from qunling.site_files import SiteError


@dataclass
class Job:
    owner: tuple
    created: float
    phase: str = "queued"
    task: asyncio.Task | None = None

    def cancelled(self):
        return bool(self.task and self.task.cancelling())


class SiteJobs:
    def __init__(self, notify):
        self.notify = notify
        self.active = {}
        self.slot = asyncio.Lock()

    def status(self, owner, *, own=False):
        job = self.active.get(owner[:-1])
        if not job or own and job.owner != owner:
            return None
        return {"phase": job.phase, "seconds": int(time.monotonic() - job.created)}

    def submit(self, owner, query, references, run, *, on_failure=None):
        # Owner is the Host's (instance, workspace, generation, bot, group, member).
        key = owner[:-1]
        if key in self.active:
            raise SiteError("本群的网站正在后台编程，请等现有任务完成。本次没有重复提交。", 409, reason="busy")
        if len(self.active) >= 8:
            raise SiteError("网站编程队列已满，本次没有提交。", 503, reason="busy")
        job = Job(owner, time.monotonic())
        self.active[key] = job
        # Do not inherit a foreground DB transaction, tool timeout or recall guard.
        job.task = asyncio.create_task(self._execute(job, query, references, run, on_failure),
                                       name="group-site-code", context=contextvars.Context())

        def finished(task):
            if self.active.get(key) is job:
                self.active.pop(key)
            if not task.cancelled():
                task.exception()

        job.task.add_done_callback(finished)
        return job

    async def _execute(self, job, query, references, run, on_failure):
        keys = query_keys(query) | {("group", str(query.launcher_id), mid) for mid in references}
        with protect(query.adapter, keys):
            async with self.slot:
                job.phase = "running"
                try:
                    message = await run(job)
                except SiteError as error:
                    message = "这次网页没能提交。" + str(error)
                    if on_failure and not job.cancelled():
                        await asyncio.to_thread(on_failure, message)
                except Exception:
                    message = "网站编程未完成，未确认发布。请先查看当前网站版本。"
            job.phase = "notifying"
            # Never announce completion before the original acceptance response.
            foreground = getattr(query, "_qq_task", None)
            if foreground is not None:
                await foreground.done.wait()
            if not job.cancelled():
                await self.notify(query, message)

    def cancel(self, owner):
        job = self.active.get(owner[:-1])
        if not job or job.owner != owner or job.phase == "notifying":
            return False
        return job.task.cancel()

    async def close(self):
        tasks = [job.task for job in self.active.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
