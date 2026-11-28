"""调用速率控制。

免费额度（例如智谱 GLM 的 free 档、各家送的试用额度）通常按「每分钟请求数」
限制，并发太高或短时间连发就会吃 429。这里用一个跨线程共享的节流器把发出去
的请求间隔开，避免触发限流：

    limiter = RateLimiter(rpm=15)      # 每分钟最多 15 次 → 约 4 秒一次
    limiter.acquire()                  # 阻塞到允许发下一次

rpm=0 表示不限速（本地 LM Studio 这类自己承担算力的场景）。

所有等待都按 0.2 秒分片，方便用户点「停止」时立刻退出，而不是卡满整段间隔。
"""
from __future__ import annotations

import threading
import time
from typing import Callable

_SLICE = 0.2


class RateLimiter:
    """按每分钟请求数节流，跨线程共享同一个实例。"""

    def __init__(self, rpm: int = 0, min_interval: float = 0.0) -> None:
        try:
            rpm = max(0, int(rpm))
        except (TypeError, ValueError):
            rpm = 0
        try:
            min_interval = max(0.0, float(min_interval))
        except (TypeError, ValueError):
            min_interval = 0.0

        self.rpm = rpm
        # rpm 换算成请求间隔；和手填的最小间隔取较大值
        self.interval = max(60.0 / rpm if rpm > 0 else 0.0, min_interval)
        self._lock = threading.Lock()
        self._next_at = 0.0
        self.requests = 0        # 实际发出的请求数
        self.waited = 0.0        # 累计等待秒数

    # ---------- 查询 ----------
    @property
    def limited(self) -> bool:
        return self.interval > 0

    @property
    def description(self) -> str:
        if not self.limited:
            return "不限速"
        return f"{self.rpm} 次/分（约 {self.interval:.1f} 秒一次）"

    # ---------- 取令牌 ----------
    def acquire(self, should_cancel: Callable[[], bool] | None = None) -> bool:
        """阻塞到可以发下一次请求；被取消时返回 False。"""
        if not self.limited:
            with self._lock:
                self.requests += 1
            return True

        while True:
            with self._lock:
                now = time.monotonic()
                wait = self._next_at - now
                if wait <= 0:
                    self._next_at = now + self.interval
                    self.requests += 1
                    return True
            if should_cancel is not None and should_cancel():
                return False
            step = min(wait, _SLICE)
            time.sleep(step)
            with self._lock:
                self.waited += step
