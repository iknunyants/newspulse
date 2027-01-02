"""Tracks repeated failures and tells the admin when something breaks or recovers."""
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class _Check:
    failures: int = 0
    detail: str = ""
    alerted: bool = False
    warning: bool = False  # needs attention, but still works


class HealthMonitor:
    """Counts consecutive failures per check.

    State lives in memory: after a restart, ongoing problems are reported once more.
    """

    def __init__(self) -> None:
        self._checks: dict[str, _Check] = {}
        self._pending: dict[str, str] = {}  # check name -> message line

    def ok(self, name: str) -> None:
        check = self._checks.pop(name, None)
        if check is None:
            return
        self._pending.pop(name, None)
        if check.alerted:
            self._pending[name] = f"✅ {name}: {'fine' if check.warning else 'working'} again"

    def fail(self, name: str, detail: str = "", threshold: int = 1) -> None:
        """Record a failure; an alert is due after threshold failures in a row."""
        check = self._checks.setdefault(name, _Check())
        check.failures += 1
        check.detail = detail
        if check.failures >= threshold and not check.alerted:
            times = f" ({check.failures} times in a row)" if check.failures > 1 else ""
            self._pending[name] = f"⚠️ {name}: failing{times}" + (f"\n{detail}" if detail else "")

    def warn(self, name: str, text: str) -> None:
        """Report something that will fail if nobody acts. Repeated only after an ok()."""
        check = self._checks.setdefault(name, _Check(warning=True))
        if not check.alerted:
            self._pending[name] = f"⚠️ {name}: {text}"

    async def flush(self, send: Callable[[str], Awaitable[bool]]) -> None:
        """Send due alerts as one message; they stay due if sending fails."""
        if not self._pending:
            return
        text = "\n\n".join(self._pending.values())
        logger.warning("Health: %s", text)
        if not await send(text):
            return
        for name in self._pending:
            if name in self._checks:
                self._checks[name].alerted = True
        self._pending.clear()
