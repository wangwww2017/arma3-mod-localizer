"""Steam 创意工坊（Arma 3, appid 107410）模组发现与解包。

创意工坊模组下载后落在：

    <Steam 库>/steamapps/workshop/content/107410/<publishedid>/
        meta.cpp          模组元信息（name / publishedid）
        addons/*.pbo      真正的资源都在 PBO 里
        keys/ userconfig/ ...

要翻译就得先把 pbo 里的 stringtable 拿出来。为了不污染创意工坊目录
（Steam 校验会覆盖、也可能没有写权限），本模块统一在用户工作区里操作：

    %APPDATA%\\A3ModLocalizer\\workshop\\<publishedid>\\
        mod\\                           原模组副本（stage_mod 整体复制，只复制不解析）
        001_<pbo 名>\\stringtable.xml   点「解包文本」后从 mod\\ 里解出来
        _meta.json                      解包清单，打包整合模组时按它回填路径与 prefix

复制（stage_mod）与解包（unpack_mod）是分开的两步：用户先选模组、把它放进工作区，
确认无误后再显式解包。这样退订创意工坊、Steam 校验覆盖都不再影响已就位的模组。

清单（_meta.json）记录了「PBO 内部路径 → 落盘路径」和该 PBO 的 prefix，
这样重新打包时能把文件放回原来的虚拟路径、并继承原 addon 的 prefix，
从而在加载顺序靠后时覆盖原模组的文本。清单里的 source 指向工作区副本（mod\\），
因此打包不再依赖原始创意工坊目录。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from . import pbo as pbomod
from .config import data_file

ARMA3_APPID = "107410"
MANIFEST_NAME = "_meta.json"
# 工作区里「原模组副本」的目录名。复制到工作区后，解包、打包都以这份副本为准，
# 与 Steam 创意工坊目录彻底解耦（退订、Steam 校验覆盖都不再影响已就位的模组）。
STAGED_DIR = "mod"

_VDF_PATH_RE = re.compile(r'"path"\s+"([^"]+)"')
_META_NAME_RE = re.compile(r'^\s*name\s*=\s*"([^"]*)"', re.MULTILINE)
_META_ID_RE = re.compile(r'^\s*publishedid\s*=\s*(\d+)', re.MULTILINE)
_META_TS_RE = re.compile(r'^\s*timestamp\s*=\s*(\d+)', re.MULTILINE)


# ---------------------------------------------------------------- 路径发现


def default_work_root() -> Path:
    p = data_file("workshop")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _steam_from_registry() -> list[Path]:
    out: list[Path] = []
    try:
        import winreg  # noqa: PLC0415  (仅 Windows)
    except ImportError:
        return out
    targets = [
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
    ]
    for hive, sub, value in targets:
        try:
            with winreg.OpenKey(hive, sub) as key:
                raw, _ = winreg.QueryValueEx(key, value)
            if raw:
                out.append(Path(str(raw)))
        except OSError:
            continue
    return out


def _vdf_libraries(steam_root: Path) -> list[Path]:
    """解析 libraryfolders.vdf，拿到其它磁盘上的 Steam 库。"""
    vdf = steam_root / "steamapps" / "libraryfolders.vdf"
    if not vdf.is_file():
        return []
    try:
        text = vdf.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out: list[Path] = []
    for m in _VDF_PATH_RE.finditer(text):
        p = Path(m.group(1).replace("\\\\", "\\"))
        if p.is_dir():
            out.append(p)
    return out


def steam_libraries() -> list[Path]:
    """所有可能含 steamapps 的 Steam 库根目录（去重、保持顺序）。"""
    seeds: list[Path] = []
    seeds += _steam_from_registry()
    for guess in (
        r"C:\Program Files (x86)\Steam",
        r"C:\Program Files\Steam",
        r"D:\Steam",
        r"D:\SteamLibrary",
        r"E:\Steam",
        r"E:\SteamLibrary",
        r"F:\Steam",
        r"F:\SteamLibrary",
    ):
        seeds.append(Path(guess))

    out: list[Path] = []
    seen: set[str] = set()

    def add(p: Path) -> None:
        try:
            key = str(p.resolve()).casefold()
        except OSError:
            return
        if key in seen:
            return
        if (p / "steamapps").is_dir():
            seen.add(key)
            out.append(p)

    for p in seeds:
        if p.is_dir():
            add(p)
            for lib in _vdf_libraries(p):
                add(lib)
    return out


def workshop_dirs() -> list[Path]:
    """Arma 3 创意工坊内容目录（可能不止一个磁盘）。"""
    out: list[Path] = []
    for lib in steam_libraries():
        d = lib / "steamapps" / "workshop" / "content" / ARMA3_APPID
        if d.is_dir():
            out.append(d)
    return out


def arma3_install_dirs() -> list[Path]:
    out: list[Path] = []
    for lib in steam_libraries():
        d = lib / "steamapps" / "common" / "Arma 3"
        if d.is_dir():
            out.append(d)
    return out


# ---------------------------------------------------------------- 模组


@dataclass
class WorkshopMod:
    appid: str
    path: Path
    name: str = ""
    timestamp: int = 0
    size_bytes: int = 0
    pbo_count: int = 0
    loose_text: int = 0
    loose_xml: int = 0
    loose_csv: int = 0
    error: str = ""
    # Steam 有目录但没下内容（只剩 legacy.bin），这类条目要单独标出来
    stub: bool = False
    stub_reason: str = ""
    # 可翻译内容探测结果；-1 表示还没探测
    xml_files: int = -1
    csv_files: int = -1
    bin_files: int = -1
    probe_error: str = ""

    @property
    def display_name(self) -> str:
        return self.name or f"(未命名模组 {self.appid})"

    @property
    def usable(self) -> bool:
        """有 pbo 或散装文本才值得解包。"""
        return (self.pbo_count > 0 or self.loose_text > 0) and not self.error and not self.stub

    @property
    def probed(self) -> bool:
        return self.xml_files >= 0

    @property
    def translatable(self) -> bool:
        """是否存在本工具能翻译的 stringtable.xml。"""
        return self.xml_files > 0

    @property
    def selectable(self) -> bool:
        """探测完成且确实有 XML 文本，才允许勾选解包。"""
        if not self.usable:
            return False
        return self.translatable if self.probed else True

    @property
    def text_summary(self) -> str:
        """给列表用的一句话说明。"""
        if self.stub:
            return "内容缺失"
        if self.error:
            return "读取失败"
        if not self.probed:
            return "检测中…"
        if self.xml_files > 0:
            extra = f" + {self.csv_files} CSV" if self.csv_files > 0 else ""
            return f"{self.xml_files} 个 XML{extra}"
        if self.csv_files > 0:
            return "仅 CSV（旧格式）"
        if self.bin_files > 0:
            return "仅 stringtable.bin"
        return "无文本"

    @property
    def status_reason(self) -> str:
        """不可选时给用户看的原因。"""
        if self.stub:
            return self.stub_reason or "Steam 未下载完整（目录里只有 legacy.bin）"
        if self.error:
            return f"读取失败：{self.error}"
        if not self.probed:
            return "正在检测可翻译内容…"
        if self.xml_files == 0:
            if self.bin_files > 0 and self.csv_files == 0:
                return "该模组的文本打包成 stringtable.bin（二进制），本工具暂不支持"
            if self.csv_files > 0:
                return "该模组只有 stringtable.csv（旧格式），本工具暂不支持"
            return "该模组没有 stringtable 文本，无需翻译"
        return ""

    @property
    def size_text(self) -> str:
        n = float(self.size_bytes)
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024 or unit == "GB":
                return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
            n /= 1024
        return f"{n:.1f} GB"


def parse_meta_cpp(text: str) -> dict[str, str]:
    """从 meta.cpp 里抠出 name / publishedid / timestamp。"""
    out: dict[str, str] = {}
    m = _META_NAME_RE.search(text)
    if m:
        out["name"] = m.group(1)
    m = _META_ID_RE.search(text)
    if m:
        out["publishedid"] = m.group(1)
    m = _META_TS_RE.search(text)
    if m:
        out["timestamp"] = m.group(1)
    return out


def _read_meta(path: Path) -> dict[str, str]:
    """先读 meta.cpp，缺失时退回 mod.cpp（部分模组只写后者）。"""
    for name in ("meta.cpp", "Meta.cpp", "META.CPP", "mod.cpp", "Mod.cpp"):
        f = path / name
        if f.is_file():
            try:
                meta = parse_meta_cpp(f.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            if meta.get("name"):
                return meta
    return {}


def scan_mod(path: Path, with_size: bool = True) -> WorkshopMod:
    """读一个创意工坊模组目录的元信息（只走目录，秒级）。"""
    mod = WorkshopMod(appid=path.name, path=path)
    meta = _read_meta(path)
    mod.name = meta.get("name", "")
    mod.timestamp = int(meta.get("timestamp", 0) or 0)
    file_count = 0
    try:
        for dirpath, _dirnames, filenames in os.walk(path):
            for fn in filenames:
                file_count += 1
                low = fn.lower()
                if low.endswith(".pbo"):
                    mod.pbo_count += 1
                elif low.endswith(".xml"):
                    mod.loose_text += 1
                    mod.loose_xml += 1
                elif low.endswith(".csv"):
                    mod.loose_text += 1
                    mod.loose_csv += 1
                if with_size:
                    try:
                        mod.size_bytes += os.path.getsize(os.path.join(dirpath, fn))
                    except OSError:
                        pass
    except OSError as exc:
        mod.error = str(exc)

    # 订阅了但内容没下下来的条目：Steam 只留一个 *_legacy.bin 占位
    if not mod.error and mod.pbo_count == 0 and mod.loose_text == 0 and file_count > 0:
        mod.stub = True
        mod.stub_reason = (
            "Steam 未下载完整（目录里只有占位文件），"
            "请在启动器里重新订阅/校验该模组"
        )
    return mod


def probe_mod_texts(
    mod: WorkshopMod,
    should_cancel: Callable[[], bool] | None = None,
    source: Path | None = None,
) -> WorkshopMod:
    """只读 pbo 头部，统计能翻译的 stringtable 文件数量。

    不读取文件内容，所以对几十个 pbo 的模组也是百毫秒级。
    结果直接写回 mod（xml_files / csv_files / bin_files）。

    ``source`` 可指定探测底本：模组已复制进工作区时应传 ``<target>/mod``
    副本。否则创意工坊源目录被更新、或复制不完整时，列表里显示的数量
    会和 ``unpack_mod()`` 实际解出的数量对不上。
    """
    if mod.stub or mod.error:
        mod.xml_files, mod.csv_files, mod.bin_files = 0, 0, 0
        return mod

    root = Path(source) if source else Path(mod.path)
    if source:
        loose = _loose_texts(root)
        xml = sum(1 for r in loose if r.lower().endswith(".xml"))
        csv = sum(1 for r in loose if r.lower().endswith(".csv"))
    else:
        xml, csv = mod.loose_xml, mod.loose_csv
    binary = 0
    for p in pbomod.iter_pbos(root):
        if should_cancel and should_cancel():
            break
        try:
            with pbomod.PBOFile.load(p) as f:
                for entry in f.entries:
                    low = entry.vpath.lower()
                    base = low.rsplit("/", 1)[-1]
                    if base.endswith("stringtable.bin"):
                        binary += 1
                    elif pbomod.is_text_candidate(entry.vpath):
                        if low.endswith(".csv"):
                            csv += 1
                        else:
                            xml += 1
        except Exception as exc:                 # 加密/损坏的 pbo 不影响整体列表
            mod.probe_error = f"{p.name}: {exc}"
    mod.xml_files, mod.csv_files, mod.bin_files = xml, csv, binary
    return mod


def list_mods(
    dirs: Iterable[Path] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> list[WorkshopMod]:
    """列出所有创意工坊模组（按名称排序）。"""
    roots = list(dirs) if dirs else workshop_dirs()
    items: list[Path] = []
    for root in roots:
        try:
            for child in sorted(root.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    items.append(child)
        except OSError:
            continue
    out: list[WorkshopMod] = []
    for i, path in enumerate(items, 1):
        if should_cancel and should_cancel():
            break
        out.append(scan_mod(path))
        if on_progress:
            on_progress(i, len(items))
    out.sort(key=lambda m: (m.name.lower() or m.appid))
    return out


# ---------------------------------------------------------------- 解包


@dataclass
class PBOInfo:
    """清单里的一条 PBO 记录。"""

    pbo: str                    # 源 pbo 绝对路径
    prefix: str = ""
    dir: str = ""               # 解包到工作区的子目录名
    files: dict[str, str] = field(default_factory=dict)   # 内部路径 -> 相对路径
    compressed: bool = False
    errors: list[str] = field(default_factory=list)

    @property
    def stem(self) -> str:
        return Path(self.pbo).stem


@dataclass
class ModUnpack:
    mod: WorkshopMod
    target: Path
    pbos: list[PBOInfo] = field(default_factory=list)
    loose: list[str] = field(default_factory=list)
    text_files: int = 0
    xml_files: int = 0
    csv_files: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)
    cached: bool = False
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return bool(self.pbos or self.loose)

    def origin_map(self) -> dict[str, dict]:
        """落盘绝对路径（小写） -> 归属信息，供打包时定位。

        PBO 内文件给出 pbo/prefix/vpath；散装文本给出 rel（模组内相对路径）
        并标 ``loose=True``，这样打包时不必再从落盘路径反推。
        """
        out: dict[str, dict] = {}
        for info in self.pbos:
            for vpath, rel in info.files.items():
                abs_path = str((self.target / info.dir / rel).resolve())
                out[abs_path.casefold()] = {
                    "pbo": info.pbo,
                    "prefix": info.prefix,
                    "vpath": vpath,
                }
        for rel in self.loose:
            abs_path = str((self.target / "_loose" / rel).resolve())
            out[abs_path.casefold()] = {
                "pbo": "",
                "prefix": "",
                "vpath": rel,
                "rel": rel,
                "loose": True,
            }
        return out


@dataclass
class StagedMod:
    """把一个模组文件夹整体复制到工作区的结果。"""

    mod: WorkshopMod
    target: Path            # 工作区里的模组根：<work_root>/<slug>
    staged_dir: Path        # <target>/mod，原模组副本
    files: int = 0
    bytes: int = 0
    seconds: float = 0.0
    reused: bool = False    # 已存在且源未变化，直接复用

    @property
    def ok(self) -> bool:
        return has_staged(self.target)

    @property
    def size_text(self) -> str:
        n = float(self.bytes)
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024 or unit == "GB":
                return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
            n /= 1024
        return f"{n:.1f} GB"


def _as_int(value, default: int = 0) -> int:
    """清单/配置里的数值字段可能被手改成非数字，读的时候一律兜底。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_slug(value: str, fallback: str = "mod") -> str:
    """把任意字符串压成安全的**单层**目录名片段，杜绝 `..` / 绝对路径 / 盘符。"""
    s = str(value or "").strip().replace("\\", "/").split("/")[-1]
    slug = re.sub(r"[^A-Za-z0-9_.-]", "_", s).strip("._-")[:60]
    return slug or fallback


def mod_target(mod: WorkshopMod, work_root: Path | None = None) -> Path:
    """模组在工作区里对应的根目录（appid 必须落在工作区内）。"""
    root = Path(work_root) if work_root else default_work_root()
    target = root / _safe_slug(mod.appid)
    if not _is_safe_target(target, root):
        raise RuntimeError(f"非法模组 ID：{mod.appid!r}")
    return target


def staged_dir(target: Path) -> Path:
    return Path(target) / STAGED_DIR


def has_staged(target: Path) -> bool:
    d = staged_dir(target)
    try:
        return d.is_dir() and any(d.iterdir())
    except OSError:
        return False


def dir_fingerprint(path: Path) -> tuple[int, int, str]:
    """(文件数, 总字节, 内容指纹)。

    指纹包含每个文件的相对路径、大小与纳秒级 mtime。只比「文件数 + 总字节」
    会漏掉 Steam 更新后大小不变的 PBO（文本替换很常见），必须带上 mtime_ns。
    """
    files = 0
    total = 0
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames.sort()
        for fn in sorted(filenames):
            full = Path(dirpath, fn)
            try:
                st = full.stat()
                rel = full.relative_to(path).as_posix()
            except (OSError, ValueError):
                continue
            h.update(rel.encode("utf-8", "surrogatepass"))
            h.update(b"\0")
            h.update(f"{st.st_size}:{st.st_mtime_ns}".encode("ascii"))
            h.update(b"\0")
            total += st.st_size
            files += 1
    return files, total, h.hexdigest()


def dir_stats(path: Path) -> tuple[int, int]:
    """(文件数, 总字节)。轻量统计，创意工坊列表探测会频繁调用，别做哈希。

    复用判断请用 dir_fingerprint（只在 stage_mod 里调用一次）。
    """
    files = 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for fn in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                continue
            files += 1
    return files, total


# ---------------------------------------------------------------- 工作区模组清单


@dataclass
class WorkspaceMod:
    """工作区里一个已保存的模组（无论是否已解包），用于列表展示与切换。"""

    path: Path
    appid: str = ""
    name: str = ""
    text_files: int = 0
    files: int = 0
    bytes: int = 0
    staged_at: int = 0
    unpacked_at: int = 0
    staged: bool = False       # 有 mod\\ 原模组副本
    manifest: bool = False    # 有 _meta.json 解包清单

    @property
    def display_name(self) -> str:
        return self.name or f"(未命名模组 {self.id_text})"

    @property
    def id_text(self) -> str:
        return self.appid or self.path.name

    @property
    def label(self) -> str:
        """下拉框/标题里的统一格式：名称 [ID]。"""
        return f"{self.display_name} [{self.id_text}]"

    @property
    def text_ready(self) -> bool:
        return self.text_files > 0

    @property
    def state_text(self) -> str:
        if self.text_ready:
            return "已解包"
        return "待解包" if self.staged else "历史工作区"

    @property
    def size_text(self) -> str:
        if not self.bytes:
            return "—"
        n = float(self.bytes)
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024 or unit == "GB":
                return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
            n /= 1024
        return f"{n:.1f} GB"

    @property
    def time_text(self) -> str:
        ts = self.unpacked_at or self.staged_at
        if not ts:
            return "—"
        try:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
        except (OSError, OverflowError, ValueError):
            return "—"

    @property
    def sort_key(self) -> int:
        return self.unpacked_at or self.staged_at


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def read_workspace_mod(target: Path) -> WorkspaceMod | None:
    """读单个工作区模组目录；不是模组目录（无清单）时返回 None。

    兼容两代工作区：新结构有 _stage.json + mod\\，旧结构只有 _meta.json。
    """
    target = Path(target)
    stage = _read_json(target / "_stage.json") or {}
    meta = read_manifest(target) or {}
    if not stage and not meta:
        return None
    appid = str(meta.get("appid") or stage.get("appid") or target.name)
    name = str(meta.get("name") or stage.get("name") or target.name)
    return WorkspaceMod(
        path=target,
        appid=appid,
        name=name,
        text_files=_as_int(meta.get("text_files", 0)),
        files=_as_int(stage.get("files", 0)),
        bytes=_as_int(stage.get("bytes", 0)),
        staged_at=_as_int(stage.get("staged_at", 0)),
        unpacked_at=_as_int(meta.get("unpacked_at", 0)),
        staged=has_staged(target) or bool(stage),
        manifest=bool(meta),
    )


def list_workspace_mods(work_root: Path | None = None) -> list[WorkspaceMod]:
    """列出工作区里所有已保存的模组，最近操作的排前面。

    只读 JSON 清单，不遍历 PBO、不做 IO 密集扫描，界面刷新可以随便调。
    """
    root = Path(work_root) if work_root else default_work_root()
    out: list[WorkspaceMod] = []
    try:
        children = list(root.iterdir())
    except OSError:
        return out
    for child in children:
        if child.name.startswith("."):
            continue
        try:
            if not child.is_dir():
                continue
            info = read_workspace_mod(child)
        except OSError:
            continue
        if info is not None:
            out.append(info)
    out.sort(key=lambda m: (m.sort_key, m.path.name.casefold()), reverse=True)
    return out


def stage_mod(
    mod: WorkshopMod,
    work_root: Path | None = None,
    *,
    force: bool = False,
    should_cancel: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
    on_log: Callable[[str], None] | None = None,
) -> StagedMod:
    """把整个模组文件夹复制到工作区，作为后续解包与打包的底本。

    只复制、不解析。复制完成后用户能直接在工作区里看到并打开它。
    """
    log = on_log or (lambda _m: None)
    root = Path(work_root) if work_root else default_work_root()
    target = mod_target(mod, root)
    staged = staged_dir(target)
    result = StagedMod(mod=mod, target=target, staged_dir=staged)
    started = time.time()

    src = Path(mod.path)
    if not src.is_dir():
        raise RuntimeError(f"模组目录不存在：{src}")

    src_files, src_bytes, src_fp = dir_fingerprint(src)
    result.files = src_files
    result.bytes = src_bytes

    # 已有副本且源没变 → 复用，避免重复拷几个 G。
    # 只比「文件数 + 总字节」不够：Steam 更新 PBO 时大小常常不变。
    marker = target / "_stage.json"
    if not force and staged.is_dir() and marker.is_file():
        try:
            old = json.loads(marker.read_text(encoding="utf-8"))
        except Exception:
            old = None
        if (
            isinstance(old, dict)
            and old.get("source") == str(src)
            and not old.get("incomplete")
            and _as_int(old.get("files", -1), -1) == src_files
            and _as_int(old.get("bytes", -1), -1) == src_bytes
            and old.get("fingerprint") == src_fp
        ):
            result.reused = True
            result.seconds = time.time() - started
            log(f"复用工作区已有副本：{mod.display_name}（{src_files} 个文件）")
            return result

    # 无条件校验：即使目标还不存在，也必须先确认它落在工作区内
    if not _is_safe_target(staged, root):
        raise RuntimeError(f"拒绝写入非工作区目录：{staged}")
    if staged.exists():
        shutil.rmtree(staged, ignore_errors=True)
    staged.mkdir(parents=True, exist_ok=True)

    done = 0
    cancelled = False
    copy_errors = 0
    staged_resolved = staged.resolve()
    for dirpath, dirnames, filenames in os.walk(src):
        if should_cancel and should_cancel():
            cancelled = True
            break
        # 用户若选了包含工作区的上级目录（如整个盘符 / APPDATA），
        # 不能把刚创建的副本目录再当成源递归拷一遍。
        if Path(dirpath).resolve() == staged_resolved:
            dirnames[:] = []
            continue
        dirnames[:] = [
            d for d in dirnames
            if (Path(dirpath) / d).resolve() != staged_resolved
        ]
        out_dir = staged / Path(dirpath).relative_to(src)
        out_dir.mkdir(parents=True, exist_ok=True)
        for fn in filenames:
            if should_cancel and should_cancel():
                cancelled = True
                break
            s = Path(dirpath, fn)
            try:
                shutil.copy2(s, out_dir / fn)
            except OSError as exc:
                copy_errors += 1
                log(f"复制失败 {s.name}：{exc}")
            done += 1
            if on_progress and (done % 16 == 0 or done == src_files):
                on_progress(done, src_files, fn)
        if cancelled:
            break

    if cancelled:
        if _is_safe_target(staged, root):
            shutil.rmtree(staged, ignore_errors=True)
        raise RuntimeError("已取消复制")

    result.seconds = time.time() - started
    marker.write_text(
        json.dumps(
            {
                "appid": mod.appid,
                "source": str(src),
                "name": mod.name,
                "files": src_files,
                "bytes": src_bytes,
                "fingerprint": src_fp,
                "copy_errors": copy_errors,
                "incomplete": bool(copy_errors),
                "staged_at": int(time.time()),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    log(
        f"已复制到工作区：{mod.display_name} → {staged}"
        f"（{src_files} 个文件，{result.size_text}，{result.seconds:.1f}s）"
    )
    if copy_errors:
        log(f"警告：{copy_errors} 个文件复制失败，副本不完整；下次会重新复制，请检查磁盘/占用后重试。")
    return result


def manifest_path(target: Path) -> Path:
    return target / MANIFEST_NAME


def _pbo_signature(pbos: list[Path]) -> list[list]:
    sig: list[list] = []
    for p in pbos:
        try:
            st = p.stat()
        except OSError:
            continue
        sig.append([str(p), st.st_size, st.st_mtime_ns])
    return sig


def _manifest_files_exist(target: Path, cached: dict) -> bool:
    """缓存命中前确认清单里记录的文本文件确实还在（用户可能手动删过）。"""
    try:
        for p in cached.get("pbos", []):
            base = target / str(p.get("dir", ""))
            for rel in (p.get("files") or {}).values():
                if not (base / str(rel)).is_file():
                    return False
        for rel in cached.get("loose", []):
            if not (target / "_loose" / str(rel)).is_file():
                return False
    except (TypeError, ValueError, OSError):
        return False
    return True


def unpack_mod(
    mod: WorkshopMod,
    work_root: Path | None = None,
    *,
    only_text: bool = True,
    force: bool = False,
    should_cancel: Callable[[], bool] | None = None,
    on_log: Callable[[str], None] | None = None,
) -> ModUnpack:
    """把一个创意工坊模组解包到工作区（默认只解文本，秒级完成）。"""
    root = Path(work_root) if work_root else default_work_root()
    target = mod_target(mod, root)
    log = on_log or (lambda _m: None)
    result = ModUnpack(mod=mod, target=target)
    started = time.time()

    # 有工作区副本就以副本为准：退订创意工坊、Steam 校验覆盖都不再影响已就位的模组
    src_root = staged_dir(target) if has_staged(target) else Path(mod.path)

    pbos = pbomod.iter_pbos(src_root)
    sig = _pbo_signature(pbos)

    # 命中缓存直接返回（pbo 未变化时才复用）
    if not force:
        cached = read_manifest(target)
        if (
            cached
            and cached.get("mode") == ("text" if only_text else "full")
            and cached.get("signature") == sig
            and not cached.get("incomplete")
            and _manifest_files_exist(target, cached)
        ):
            result.pbos = [PBOInfo(**{k: v for k, v in p.items() if k in PBOInfo.__annotations__})
                           for p in cached.get("pbos", [])]
            result.loose = list(cached.get("loose", []))
            result.text_files = _as_int(cached.get("text_files", 0))
            all_vp = [v for p in result.pbos for v in p.files]
            result.csv_files = sum(1 for v in all_vp if v.lower().endswith(".csv"))
            result.xml_files = len(all_vp) - result.csv_files
            result.cached = True
            result.seconds = time.time() - started
            log(f"复用已解包内容：{mod.display_name}（{result.text_files} 个文本文件）")
            return result

    # 重建：清掉上次解包的产物，但必须保留工作区里的原模组副本，
    # 否则「先复制再解包」时会把刚拷进来的 mod/ 一起删掉。
    # 安全校验无条件执行，不能只在目录已存在时才做。
    if not _is_safe_target(target, root):
        raise RuntimeError(f"拒绝清理非工作区目录：{target}")
    if target.exists():
        keep = {STAGED_DIR, "_stage.json"}
        for child in target.iterdir():
            if child.name in keep:
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass
    target.mkdir(parents=True, exist_ok=True)

    cancelled = False
    for idx, pbo_path in enumerate(pbos, 1):
        if should_cancel and should_cancel():
            cancelled = True
            break
        sub = f"{idx:03d}_{pbo_path.stem}"
        info = PBOInfo(pbo=str(pbo_path), dir=sub)
        try:
            with pbomod.PBOFile.load(pbo_path) as f:
                info.prefix = f.prefix
                info.compressed = f.has_compressed
                res = pbomod.extract(
                    f, target / sub, only_text=only_text,
                    should_cancel=should_cancel, overwrite=True,
                )
        except Exception as exc:                     # 单个 pbo 坏了不影响其它
            info.errors.append(f"{type(exc).__name__}: {exc}")
            result.errors.append((str(pbo_path), str(exc)))
            log(f"解包失败 {pbo_path.name}：{exc}")
            result.pbos.append(info)
            continue

        for vpath, disk in res.files:
            rel = Path(disk).relative_to(target / sub).as_posix()
            info.files[vpath] = rel
            if vpath.lower().endswith(".csv"):
                result.csv_files += 1
            else:
                result.xml_files += 1
        for vpath, err in res.errors:
            info.errors.append(f"{vpath}: {err}")
            result.errors.append((f"{pbo_path.name}!{vpath}", err))
        if info.files:
            result.pbos.append(info)
        else:
            # 没有文本文件就不留空目录
            shutil.rmtree(target / sub, ignore_errors=True)
        result.text_files += len(info.files)

    # 模组自带的散装文本（没打进 pbo 的情况）
    for rel in _loose_texts(src_root):
        src = src_root / rel
        dst = target / "_loose" / rel
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            result.loose.append(rel)
            result.text_files += 1
        except OSError as exc:
            result.errors.append((str(src), str(exc)))

    result.seconds = time.time() - started
    # 取消或某个 PBO 解包失败时，清单标记为 incomplete，避免下次缓存命中
    # 把残缺结果永久当成「已解包完成」复用。
    incomplete = cancelled or bool(result.errors)
    write_manifest(
        result, sig, only_text=only_text, source=src_root, incomplete=incomplete
    )
    log(
        f"解包完成：{mod.display_name} → {result.text_files} 个文本文件"
        f"（{len(result.pbos)} 个 pbo，{result.seconds:.1f}s）"
    )
    if incomplete:
        log("警告：本次解包不完整（取消或有 PBO 失败），下次会重新解包，不会复用残缺结果。")
    if result.csv_files and not result.xml_files:
        log(
            f"提示：{mod.display_name} 只有 stringtable.csv（旧格式），"
            "本工具目前仅支持 stringtable.xml，无法翻译该模组。"
        )
    # 把实际解出的数量同步回 mod：界面上「可翻译 N 个文件」必须以
    # 工作区副本的真实结果为准，而不是复制前的探测值。
    mod.xml_files = result.xml_files
    mod.csv_files = result.csv_files
    mod.bin_files = 0
    return result


def _loose_texts(mod_path: Path) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(mod_path):
        dirnames[:] = [d for d in dirnames if d.lower() not in ("keys", "userconfig")]
        for fn in filenames:
            low = fn.lower()
            if not (low.endswith(".xml") or low.endswith(".csv")):
                continue
            full = Path(dirpath, fn).relative_to(mod_path)
            if pbomod.is_text_candidate(full.as_posix()):
                out.append(full.as_posix())
    return out


def _is_safe_target(target: Path, root: Path) -> bool:
    try:
        target.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return False
    return target.resolve() != root.resolve()


def write_manifest(
    unpack: ModUnpack,
    signature: list[list],
    only_text: bool = True,
    source: Path | None = None,
    incomplete: bool = False,
) -> None:
    """写解包清单。source 是「打包时要整包复制的模组根目录」，
    有工作区副本时指向副本，从而与创意工坊目录解耦。"""
    src = Path(source) if source else Path(unpack.mod.path)
    data = {
        "appid": unpack.mod.appid,
        "name": unpack.mod.name,
        "source": str(src),
        "staged": has_staged(unpack.target),
        "mode": "text" if only_text else "full",
        "unpacked_at": int(time.time()),
        "incomplete": bool(incomplete),
        "text_files": unpack.text_files,
        "signature": signature,
        "pbos": [
            {
                "pbo": p.pbo,
                "prefix": p.prefix,
                "dir": p.dir,
                "files": p.files,
                "compressed": p.compressed,
                "errors": p.errors,
            }
            for p in unpack.pbos
        ],
        "loose": unpack.loose,
    }
    tmp = manifest_path(unpack.target).with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, manifest_path(unpack.target))


def read_manifest(target: Path) -> dict | None:
    try:
        raw = json.loads(manifest_path(target).read_text(encoding="utf-8"))
    except Exception:
        return None
    return raw if isinstance(raw, dict) else None


def manifest_source(target: Path) -> Path | None:
    """清单里记录的源模组根目录（打包整合模组时要整包复制它）。"""
    data = read_manifest(target)
    src = str((data or {}).get("source") or "").strip()
    if not src:
        return None
    p = Path(src)
    return p if p.is_dir() else None


def manifest_origin_map(target: Path) -> dict[str, dict]:
    """读取清单并生成 origin 映射（不重新解包）。"""
    data = read_manifest(target)
    if not data:
        return {}
    out: dict[str, dict] = {}
    for p in data.get("pbos", []):
        for vpath, rel in (p.get("files") or {}).items():
            abs_path = str((target / p.get("dir", "") / rel).resolve())
            out[abs_path.casefold()] = {
                "pbo": p.get("pbo", ""),
                "prefix": p.get("prefix", ""),
                "vpath": vpath,
            }
    for rel in data.get("loose", []) or []:
        abs_path = str((target / "_loose" / str(rel)).resolve())
        out[abs_path.casefold()] = {
            "pbo": "",
            "prefix": "",
            "vpath": str(rel),
            "rel": str(rel),
            "loose": True,
        }
    return out


def local_appid(name: str) -> str:
    """本地模组在工作区里的目录名（避免和创意工坊纯数字 id 混淆）。

    纯中文名 / 带空格的名字若只做 ASCII 化会全部塌缩成 `local_mod`，
    第二次导入会覆盖前一个模组的副本与译文。这里对「发生过字符替换或截断」
    的名字追加名称哈希，保证不同模组一定落到不同目录；纯 ASCII 简单名
    保持原格式，兼容已有工作区。
    """
    raw = str(name or "")
    slug = re.sub(r"[^A-Za-z0-9_.-]", "_", raw).strip("_")[:40]
    if not slug or slug != raw or any(ord(c) > 127 for c in raw):
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
        return f"local_{slug or 'mod'}_{digest}"
    return f"local_{slug}"


def unpack_folder(
    folder: str | Path,
    work_root: Path | None = None,
    *,
    label: str | None = None,
    only_text: bool = True,
    force: bool = False,
    on_log: Callable[[str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> ModUnpack:
    """把任意目录（自解压的模组、手工下载的 mod）当成模组解包。

    与创意工坊走同一条流水线，只是 id 用 `local_<名字>`，方便工作区区分。
    """
    folder = Path(folder)
    mod = WorkshopMod(
        appid=local_appid(label or folder.name),
        path=folder,
        name=label or folder.name,
    )
    mod.pbo_count = len(pbomod.iter_pbos(folder))
    return unpack_mod(
        mod, work_root,
        only_text=only_text, force=force,
        on_log=on_log, should_cancel=should_cancel,
    )


def clean_mod_workspace(target: Path, work_root: Path | None = None) -> bool:
    """删除某个模组的工作区副本（仅限工作区内部）。"""
    root = Path(work_root) if work_root else default_work_root()
    if not target.exists() or not _is_safe_target(target, root):
        return False
    shutil.rmtree(target, ignore_errors=True)
    return not target.exists()
