"""大模型接入层。

LM Studio 与智谱 GLM 都提供 OpenAI 兼容的 /chat/completions 接口，
因此用同一套客户端，只是 base_url / 鉴权 / 默认模型不同：

    LM Studio : http://127.0.0.1:1234/v1        （无需 Key）
    智谱 GLM  : https://open.bigmodel.cn/api/paas/v4   （Bearer Key）

只用标准库 urllib，避免给用户增加 pip 安装负担。
"""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable

from .config import safe_float, safe_int
from .rate import RateLimiter


class ProviderError(RuntimeError):
    """带用户可读说明的调用错误。"""


@dataclass
class ProviderSpec:
    kind: str
    base_url: str
    api_key: str
    model: str
    timeout: int = 180
    temperature: float = 0.3
    # ---- 调用速率（默认不限速；界面按配置传入，默认配置是免费额度档）----
    rate_rpm: int = 0               # 每分钟请求上限，0 = 不限
    min_interval: float = 0.0       # 两次请求的最小间隔（秒）
    max_retries: int = 3            # 429/超时/5xx 的自动重试次数
    retry_backoff: float = 3.0      # 重试退避基数（秒），第 n 次等 backoff*n


class OpenAICompatProvider:
    def __init__(self, spec: ProviderSpec) -> None:
        self.spec = spec
        self.base = (spec.base_url or "").rstrip("/")
        self.limiter = RateLimiter(spec.rate_rpm, spec.min_interval)
        # 由引擎注入，用于在限速等待/重试等待中响应用户的「停止」
        self.should_cancel: Callable[[], bool] | None = None

    @property
    def request_count(self) -> int:
        return self.limiter.requests

    # ---------- 内部 ----------
    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.spec.api_key:
            headers["Authorization"] = f"Bearer {self.spec.api_key}"
        return headers

    def _request(self, path: str, payload: dict | None, timeout: int | None = None) -> dict:
        if not self.base:
            raise ProviderError("未配置 Base URL。")
        url = self.base + path
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers=self._headers(), method="POST" if data else "GET"
        )
        cap = 16 * 1024 * 1024        # 单响应上限 16 MB：异常服务返回巨包时不把内存吃满
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.spec.timeout) as resp:
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > cap:
                        raise ProviderError(
                            f"响应体超过 {cap // (1024 * 1024)} MB 上限，已中止读取"
                        )
                    chunks.append(chunk)
                raw = b"".join(chunks).decode("utf-8", "replace")
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(_human_error(exc, self.spec)) from exc
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ProviderError(f"接口返回的不是合法 JSON：{raw[:200]}") from exc

    # ---------- 对外 ----------
    def list_models(self, timeout: int = 15) -> list[str]:
        data = self._request("/models", None, timeout=timeout)
        items = data.get("data") if isinstance(data, dict) else None
        models: list[str] = []
        for item in items or []:
            if isinstance(item, dict):
                mid = item.get("id") or item.get("model")
                if mid:
                    models.append(str(mid))
        return sorted(set(models))

    def chat(self, system: str, user: str, temperature: float | None = None) -> str:
        if not self.spec.model:
            raise ProviderError("未选择模型。")
        temp = self.spec.temperature if temperature is None else temperature
        payload = {
            "model": self.spec.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temp,
            "stream": False,
        }
        try:
            data = self._post("/chat/completions", payload)
        except ProviderError as exc:
            # 部分模型（思考型）不接受 temperature，去掉后重试一次
            if "HTTP 400" in str(exc):
                payload.pop("temperature", None)
                data = self._post("/chat/completions", payload)
            else:
                raise
        return _extract_content(data)

    # ---------- 限速 + 重试 ----------
    def _post(self, path: str, payload: dict) -> dict:
        """带限速与退避重试的 POST。

        限速在每次真正发请求前取令牌；遇到 429 / 5xx / 超时按次数退避，
        这样免费额度被限流时不会把整批词条判成失败。
        """
        attempt = 0
        while True:
            if not self.limiter.acquire(self.should_cancel):
                raise ProviderError("已停止（限速等待中取消）")
            attempt += 1
            try:
                return self._request(path, payload)
            except ProviderError as exc:
                if attempt > self.spec.max_retries or not _retryable(exc):
                    raise
                wait = max(0.0, float(self.spec.retry_backoff)) * attempt
                if _is_rate_limited(exc):
                    wait *= 2                            # 429 退避翻倍，别贴着限流窗口撞
                wait = min(wait, 120.0)
                self._sleep(wait)

    def _sleep(self, seconds: float) -> None:
        """分片 sleep，用户点停止时立刻醒来。"""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.should_cancel is not None and self.should_cancel():
                raise ProviderError("已停止（重试等待中取消）")
            time.sleep(min(0.2, max(0.0, end - time.monotonic())))


def _is_rate_limited(exc: ProviderError) -> bool:
    return "429" in str(exc)


def _retryable(exc: ProviderError) -> bool:
    """哪些错误值得重试：限流、服务端故障、网络/超时。"""
    text = str(exc)
    if "429" in text or "HTTP 5" in text:
        return True
    if "超时" in text or "无法连接" in text:
        return True
    return False


def _extract_content(data: dict) -> str:
    choices = data.get("choices") if isinstance(data, dict) else None
    if not choices:
        err = data.get("error") if isinstance(data, dict) else None
        if err:
            raise ProviderError(f"接口返回错误：{err}")
        raise ProviderError(f"接口返回空结果：{json.dumps(data, ensure_ascii=False)[:200]}")

    first = choices[0] if isinstance(choices, list) and choices else None
    if not isinstance(first, dict):
        raise ProviderError("接口返回的 choices[0] 不是对象")
    message = first.get("message") or {}
    if not isinstance(message, dict):
        message = {}
    content = message.get("content")
    if isinstance(content, list):  # 兼容分段返回
        content = "".join(
            str(seg.get("text", "")) for seg in content if isinstance(seg, dict)
        )
    if not content:
        # 少数模型只返回 reasoning_content
        content = message.get("reasoning_content") or ""
    return str(content).strip()


def _human_error(exc: Exception, spec: ProviderSpec) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:400]
        except Exception:
            pass
        if code == 401:
            return "认证失败（HTTP 401）：API Key 无效或未填写。"
        if code == 403:
            return "无权限（HTTP 403）：请检查 Key 的模型权限或账户状态。"
        if code == 404:
            return (
                "接口不存在（HTTP 404）：请检查 Base URL。"
                f"当前为 {spec.base_url}"
            )
        if code == 429:
            return "请求过于频繁或额度不足（HTTP 429）：请降低并发或检查账户余额。"
        if code >= 500:
            return f"服务端错误（HTTP {code}）：建议稍后重试。{detail}"
        return f"HTTP {code}：{detail}"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", exc)
        return (
            f"无法连接 {spec.base_url}：{reason}。"
            "若使用 LM Studio，请先在 LM Studio 中启动 Local Server。"
        )
    if isinstance(exc, (socket.timeout, TimeoutError)) or "timed out" in str(exc).lower():
        return f"请求超时（{spec.timeout}s）：模型响应较慢或网络不通，可在设置中调高超时。"
    return f"{type(exc).__name__}: {exc}"


def make_provider(cfg) -> OpenAICompatProvider:
    key = cfg.provider_key
    conf = cfg.provider_conf(key)
    spec = ProviderSpec(
        kind=key,
        base_url=str(conf.get("base_url", "")),
        api_key=str(conf.get("api_key", "")),
        model=str(conf.get("model", "")),
        timeout=safe_int(cfg.get("timeout", 180), 180),
        temperature=safe_float(cfg.get("temperature", 0.3), 0.3),
        rate_rpm=safe_int(cfg.get("rate_rpm", 15), 15),
        min_interval=safe_float(cfg.get("rate_min_interval", 0.0), 0.0),
        max_retries=safe_int(cfg.get("retry_max", 3), 3),
        retry_backoff=safe_float(cfg.get("retry_backoff", 3.0), 3.0),
    )
    return OpenAICompatProvider(spec)
