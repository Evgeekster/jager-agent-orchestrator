from __future__ import annotations


class FakeNotifier:
    """Records sent texts; the first `fail_times` sends raise RuntimeError."""

    def __init__(self, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.sent: list[str] = []
        self.attempts = 0

    async def send(self, text: str) -> None:
        self.attempts += 1
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("fake notifier failure")
        self.sent.append(text)
