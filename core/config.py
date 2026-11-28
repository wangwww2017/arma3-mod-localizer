"""配置与持久化路径管理。

配置存放在 %APPDATA%\\A3ModLocalizer\\config.json，避免污染程序目录，
打包成 exe 后（只读目录）也能正常工作。
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

APP_NAME = "A3ModLocalizer"
APP_VERSION = "0.4.12"

# 速率预设：默认用「免费额度」，按各家免费档的保守值限流，
# 宁可慢一点也不要动不动吃 429。用户可在设置里改成 balanced / turbo 或手填。
RATE_PROFILES: dict[str, dict] = {
    "free": {
        "label": "免费额度（最省，默认）",
        "rpm": 15,
        "concurrency": 1,
        "batch_size": 8,
        "retry_max": 3,
        "retry_backoff": 3.0,
        "note": "按免费档保守限流：每分钟约 15 次请求、单线程、每批 8 条。",
    },
    "balanced": {
        "label": "平衡（付费/小额额度）",
        "rpm": 60,
        "concurrency": 2,
        "batch_size": 16,
        "retry_max": 3,
        "retry_backoff": 2.0,
        "note": "每分钟约 60 次、2 线程，适合有余额的付费 Key。",
    },
    "turbo": {
        "label": "不限速（本地模型）",
        "rpm": 0,
        "concurrency": 3,
        "batch_size": 30,
        "retry_max": 2,
        "retry_backoff": 1.0,
        "note": "LM Studio 等本地推理可拉到最快，云端请勿使用。",
    },
}

DEFAULTS: dict[str, Any] = {
    "provider": "lmstudio",
    "providers": {
        "lmstudio": {
            "label": "LM Studio（本地）",
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key": "",
            "model": "",
        },
        "zhipu": {
            "label": "智谱 GLM（云端）",
            "base_url": "https://open.bigmodel.cn/api/paas/v4",
            "api_key": "",
            "model": "glm-4-flash",
        },
        "custom": {
            "label": "自定义 OpenAI 兼容",
            "base_url": "",
            "api_key": "",
            "model": "",
        },
    },
    # 调用速率（默认取 free 预设）
    "rate_profile": "free",
    "rate_rpm": 15,
    "rate_min_interval": 0.0,
    "retry_max": 3,
    "retry_backoff": 3.0,
    "batch_size": 8,
    "concurrency": 1,
    "timeout": 180,
    "temperature": 0.3,
    "skip_existing": True,
    "backup": True,
    "extra_rules": "",
    # ---- 软件设置 ----
    "work_root": "",          # 空 = 用 %APPDATA%\A3ModLocalizer\workshop
    "unpack_mode": "text",    # text=只提取文本；full=完整解包
    "auto_restore": True,     # 启动时恢复上次的模组
    "pack_out": "",           # 打包默认输出目录，空 = 每次询问
    "last_dir": "",
    "last_roots": [],
    "last_mods": [],
    "last_workshop_count": 0,
    "window": {"w": 1400, "h": 880},
}


PROVIDER_ORDER = ["lmstudio", "zhipu", "custom"]


def safe_int(value: Any, default: int = 0) -> int:
    """配置/清单里的数值可能被手改成字符串或 None，转换失败就退回默认值。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def app_dir() -> Path:
    # A3CN_APPDATA 供测试/便携使用，避免污染真实配置
    base = os.environ.get("A3CN_APPDATA") or os.environ.get("APPDATA") or str(Path.home())
    p = Path(base) / APP_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


def data_file(name: str) -> Path:
    return app_dir() / name


def log_file() -> Path:
    """启动与崩溃日志（%APPDATA%\\A3ModLocalizer\\logs\\app.log）。"""
    d = app_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d / "app.log"


def _deep_merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    def __init__(self) -> None:
        self.path = data_file("config.json")
        self.data: dict[str, Any] = copy.deepcopy(DEFAULTS)
        self.load()

    # ---------- 基础读写 ----------
    def load(self) -> None:
        try:
            # utf-8-sig：用户手工编辑时若存成带 BOM 的 UTF-8，也能正常读回
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                self.data = _deep_merge(DEFAULTS, raw)
        except FileNotFoundError:
            pass
        except Exception:
            # 配置损坏时退回默认值，不阻塞启动
            self.data = copy.deepcopy(DEFAULTS)

    def save(self) -> bool:
        """返回是否真的写盘成功；调用方要在失败时给用户提示。"""
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(self.path)
            return True
        except Exception:
            return False

    # ---------- 便捷访问 ----------
    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value

    @property
    def provider_key(self) -> str:
        k = self.data.get("provider") or "lmstudio"
        if k not in self.data.get("providers", {}):
            return "lmstudio"
        return k

    def provider_conf(self, key: str | None = None) -> dict:
        key = key or self.provider_key
        return self.data.setdefault("providers", {}).setdefault(
            key, {"label": key, "base_url": "", "api_key": "", "model": ""}
        )

    def provider_label(self, key: str) -> str:
        return self.provider_conf(key).get("label") or key
