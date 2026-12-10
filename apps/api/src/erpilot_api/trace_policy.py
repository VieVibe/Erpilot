"""Trace content and file retention for the API host."""

import asyncio
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

_LOG = logging.getLogger(__name__)
_DAY_SECONDS = 24 * 60 * 60
_API_TRACE_NAME = re.compile(r"api-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}(?:[.]intent)?[.]jsonl")


@dataclass(frozen=True, slots=True)
class TracePolicy:
    include_content: bool
    retention_days: int

    @classmethod
    def from_env(cls, *, full_trace: bool) -> "TracePolicy":
        default_mode = "full" if full_trace else "metadata"
        mode = os.getenv("ERPILOT_TRACE_MODE", default_mode).strip().lower()
        if mode not in {"metadata", "full"}:
            raise ValueError("ERPILOT_TRACE_MODE must be metadata or full")
        try:
            days = int(os.getenv("ERPILOT_TRACE_RETENTION_DAYS", "30"))
        except ValueError:
            raise ValueError("ERPILOT_TRACE_RETENTION_DAYS must be a positive integer") from None
        if days < 1:
            raise ValueError("ERPILOT_TRACE_RETENTION_DAYS must be a positive integer")
        return cls(include_content=mode == "full", retention_days=days)

    def expire(self, directory: Path) -> None:
        cutoff = int(time.time()) - self.retention_days * _DAY_SECONDS
        for path in directory.glob("api-*.jsonl"):
            if not _API_TRACE_NAME.fullmatch(path.name):
                continue
            try:
                if not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except OSError as exc:
                _LOG.warning("trace_expiry_failed error_type=%s", type(exc).__name__)

    @asynccontextmanager
    async def retention(self, directory: Path):
        await asyncio.to_thread(self.expire, directory)

        async def expire_daily():
            while True:
                await asyncio.sleep(_DAY_SECONDS)
                await asyncio.to_thread(self.expire, directory)

        task = asyncio.create_task(expire_daily())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
