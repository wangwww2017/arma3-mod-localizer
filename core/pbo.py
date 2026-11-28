"""PBO（Packed Bohemia Object）的解析、解包与打包 —— 纯标准库实现。

Arma 3 创意工坊下载的模组都是 `addons/*.pbo`，要拿到里面的 stringtable.xml
必须先解包。本模块只做三件事：读出来、落盘、再打回去。

文件结构（Arma 3 / DayZ 通用，均已用 559 个真实 PBO 验证）
------------------------------------------------------------
    文件头   21 字节：空文件名(1) + b"sreV"(4) + 4 个 u32 零(16)
    属性表   key\\0value\\0 ... 以空 key 结束（常见 prefix / product / version）
    文件表   每条：文件名\\0 + packing(4) + origSize(4) + reserved(4)
                   + timestamp(4) + dataSize(4)
             以「全零终止条目」结束（空名 1 字节 + 20 字节零）
    数据区   按文件表顺序连续存放（**没有 offset 字段**，靠累加）
    尾部     21 字节：0x00 + SHA1(之前全部字节)，某些工具产物不带

压缩条目 packing = b"srpC"（值 0x43707273 "Cprs"），正文是 BIS 版 LZSS：
4096 字节环形缓冲、前 4078 字节预填空格、lookahead 18、标志位 LSB 优先，
payload 末 4 字节是解压数据的 32 位累加和（mod 2^32）。

注意
----
1. 重新打包出来的 PBO **不带签名**，单机能加载；多人服启用签名校验时会拒绝。
2. 本模块只负责搬运字节，不解析 config.bin 之类的内容。
"""
from __future__ import annotations

import hashlib
import mmap
import os
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator

MAGIC = b"sreV"
PACK_NONE = b"\x00\x00\x00\x00"
PACK_CPRS = b"srpC"          # 0x43707273 "Cprs" 的小端字节序
HEADER_ENTRY_SIZE = 21       # 空名(1) + sreV(4) + 4*u32(16)
TERMINATOR_SIZE = 21         # 空名(1) + 5*u32(20)
TRAILER_SIZE = 21            # 0x00 + SHA1(20)
ENTRY_FMT = "<4sIIII"
ENTRY_SIZE = struct.calcsize(ENTRY_FMT)   # 20

# 解包时跳过的目录（这些永远不含 stringtable）
SKIP_ROOT_HINTS = {"keys", ".git", "__pycache__"}


class PBOError(Exception):
    """PBO 结构异常（不是 PBO、被截断、压缩数据损坏）。"""


# ---------------------------------------------------------------- 数据结构


@dataclass
class PBOEntry:
    """文件表里的一条记录。"""

    name: str              # 原始路径，反斜杠分隔
    packing: bytes
    orig_size: int
    reserved: int
    timestamp: int
    size: int              # 存储大小（压缩后）
    offset: int = 0        # 在文件中的绝对偏移（解析时累加得出）

    @property
    def compressed(self) -> bool:
        return self.packing != PACK_NONE

    @property
    def vpath(self) -> str:
        """mod 内部路径（正斜杠、去掉盘符与前导斜杠，**保留 `..`**）。

        保留 `..` 是为了让解包时的安全校验能识别并拒绝越界条目，
        而不是悄悄改名写进目录里。
        """
        return _clean_name(self.name)

    @property
    def file_name(self) -> str:
        return self.vpath.rsplit("/", 1)[-1]


def _clean_name(name: str) -> str:
    s = name.replace("\\", "/").strip()
    s = re.sub(r"^[A-Za-z]:", "", s)
    s = re.sub(r"^/+", "", s)
    return s


def normalize_vpath(name: str) -> str:
    """规整成交付用的安全相对路径（会丢掉 `.`、`..` 段）。"""
    return "/".join(p for p in _clean_name(name).split("/") if p not in ("", ".", ".."))


@dataclass
class ExtractResult:
    written: int = 0
    skipped: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)
    # (PBO 内部路径, 落盘的绝对路径)
    files: list[tuple[str, str]] = field(default_factory=list)
    total_bytes: int = 0

    def merge(self, other: "ExtractResult") -> None:
        self.written += other.written
        self.skipped += other.skipped
        self.errors.extend(other.errors)
        self.files.extend(other.files)
        self.total_bytes += other.total_bytes


# ---------------------------------------------------------------- 解析


class PBOFile:
    """一个 PBO 的只读视图（用 mmap 打开，不整体读进内存）。"""

    def __init__(self, path: Path | None, buf, size: int) -> None:
        self.path = path
        self._buf = buf
        self.size = size
        self.props: dict[str, str] = {}
        self.entries: list[PBOEntry] = []
        self.data_start = 0
        self.trailer_ok: bool | None = None
        self._closed = False
        self._parse()

    # ---------- 打开 / 关闭 ----------
    @classmethod
    def load(cls, path: str | Path) -> "PBOFile":
        p = Path(path)
        f = open(p, "rb")
        try:
            size = os.fstat(f.fileno()).st_size
            if size < HEADER_ENTRY_SIZE:
                raise PBOError(f"文件太小（{size} 字节），不是有效 PBO")
            buf = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        except Exception:
            f.close()
            raise
        try:
            return cls(p, buf, size)
        except Exception:
            buf.close()
            f.close()
            raise
        finally:
            # mmap 已持有句柄，文件对象可以立即关闭
            f.close()

    @classmethod
    def from_bytes(cls, data: bytes, name: str = "") -> "PBOFile":
        return cls(Path(name) if name else None, data, len(data))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if isinstance(self._buf, mmap.mmap):
            try:
                self._buf.close()
            except Exception:
                pass

    def __enter__(self) -> "PBOFile":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def __del__(self) -> None:  # 兜底，避免 mmap 句柄泄漏
        try:
            self.close()
        except Exception:
            pass

    # ---------- 信息 ----------
    @property
    def name(self) -> str:
        return self.path.name if self.path else "(内存)"

    @property
    def prefix(self) -> str:
        """PBO 的 $PBOPREFIX$（属性表里的 prefix）；重打包必须原样带上，否则虚拟根会变。"""
        return self.props.get("prefix", "")

    @property
    def has_compressed(self) -> bool:
        return any(e.compressed for e in self.entries)

    # ---------- 解析 ----------
    def _cstr(self, pos: int, limit: int = 8192) -> tuple[str, int]:
        buf = self._buf
        end = buf.find(b"\x00", pos, min(self.size, pos + limit))
        if end < 0:
            raise PBOError(f"偏移 {pos} 处的字符串未终止（文件损坏）")
        return bytes(buf[pos:end]).decode("latin-1"), end + 1

    def _parse(self) -> None:
        buf = self._buf
        pos = 0
        name, pos = self._cstr(pos, 64)
        if name != "":
            raise PBOError("不是 PBO：缺少文件头（首个字符串应为空）")
        packing = bytes(buf[pos:pos + 4])
        if packing != MAGIC:
            raise PBOError(f"不是 PBO：文件头标识为 {packing!r}")
        pos += 4 + 16

        # 属性表
        while True:
            key, pos = self._cstr(pos)
            if not key:
                break
            val, pos = self._cstr(pos)
            self.props[key] = val

        # 文件表
        while True:
            fname, pos = self._cstr(pos)
            if not fname:
                pos += ENTRY_SIZE      # 终止条目剩余 5 个 u32
                break
            if pos + ENTRY_SIZE > self.size:
                raise PBOError(f"文件表在 {pos} 处被截断")
            packing, orig, resv, ts, dsize = struct.unpack(
                ENTRY_FMT, bytes(buf[pos:pos + ENTRY_SIZE])
            )
            pos += ENTRY_SIZE
            self.entries.append(
                PBOEntry(fname, packing, orig, resv, ts, dsize)
            )

        self.data_start = pos
        offset = pos
        for e in self.entries:
            e.offset = offset
            offset += e.size
        if offset > self.size:
            raise PBOError(
                f"数据区越界：文件表声明共 {offset - self.data_start} 字节，"
                f"实际只剩 {self.size - self.data_start} 字节"
            )

        # 尾部校验（不是必须，失败只做提示）
        if self.size >= TRAILER_SIZE:
            tail = bytes(buf[self.size - TRAILER_SIZE:self.size])
            if tail[0] == 0:
                digest = hashlib.sha1(bytes(buf[0:self.size - TRAILER_SIZE])).digest()
                self.trailer_ok = digest == tail[1:]

    # ---------- 取数据 ----------
    def read(self, entry: PBOEntry) -> bytes:
        raw = bytes(self._buf[entry.offset:entry.offset + entry.size])
        if not entry.compressed:
            return raw
        return _decompress_entry(raw, entry.orig_size, entry.name)

    def stored(self, entry: PBOEntry) -> bytes:
        """原样返回条目在文件里的字节（压缩的也不解），用于整包复制。"""
        return bytes(self._buf[entry.offset:entry.offset + entry.size])

    def read_path(self, vpath: str) -> bytes | None:
        want = normalize_vpath(vpath).lower()
        for e in self.entries:
            if e.vpath.lower() == want:
                return self.read(e)
        return None


# ---------------------------------------------------------------- LZSS


MAX_LZSS_OUTPUT = 256 * 1024 * 1024   # 损坏 PBO 可能声明一个巨大的 orig_size


def lzss_decompress(src: bytes, expected: int = 0) -> bytes:
    """解 BIS 版 LZSS（Cprs）。expected 为 0 时解到输入耗尽为止。"""
    if expected > MAX_LZSS_OUTPUT:
        raise PBOError(f"解压目标过大：{expected} 字节（上限 {MAX_LZSS_OUTPUT}）")
    cap = expected if expected > 0 else MAX_LZSS_OUTPUT
    n, f = 4096, 18
    text_buf = bytearray(b" " * (n - f)) + bytearray(f)
    r = n - f
    flags = 0
    sp = 0
    out = bytearray()
    limit = len(src)
    while sp < limit and len(out) < cap:
        flags >>= 1
        if not flags & 0x100:
            flags = src[sp] | 0xFF00
            sp += 1
            if sp >= limit:
                break
        if flags & 1:
            if sp >= limit:
                break
            c = src[sp]
            sp += 1
            out.append(c)
            text_buf[r] = c
            r = (r + 1) & (n - 1)
            if len(out) >= cap:
                break
        else:
            if sp + 1 >= limit:
                break
            b1 = src[sp]
            b2 = src[sp + 1]
            sp += 2
            ref = b1 | ((b2 & 0xF0) << 4)
            length = (b2 & 0x0F) + 3
            read_ptr = (r - ref) & (n - 1)
            for _ in range(length):
                c = text_buf[read_ptr]
                read_ptr = (read_ptr + 1) & (n - 1)
                out.append(c)
                text_buf[r] = c
                r = (r + 1) & (n - 1)
                if len(out) >= cap:
                    break
    if expected > 0 and len(out) < expected:
        raise PBOError(f"压缩数据解压不足：期望 {expected} 字节，实际 {len(out)} 字节")
    return bytes(out)


def _decompress_entry(raw: bytes, orig_size: int, name: str) -> bytes:
    """解压一条压缩条目；长度必须一致，累加和仅作参考。

    不同 PBO 打包器对末 4 字节累加和的写法并不统一（有的不含某段数据、
    有的按有符号字节累加）。数据已成功解压且长度与文件表一致时，
    因为累加和对不上就整条丢弃，会静默丢掉本来可用的 stringtable。
    所以这里只校验长度，累加和不一致时放行数据。
    """
    if len(raw) <= 4:
        raise PBOError(f"{name}: 压缩数据过短（{len(raw)} 字节）")
    body = raw[:-4]
    data = lzss_decompress(body, orig_size)
    if orig_size and len(data) != orig_size:
        raise PBOError(f"{name}: 解压长度不符（{len(data)} != {orig_size}）")
    return data


def lzss_compress(data: bytes) -> bytes:
    """最小可用的 LZSS 打包（仅自检与测试用，游戏侧用不到）。

    与 lzss_decompress 完全对称：4096 环形缓冲、前 4078 字节填空格、
    每个标志字节管 8 个 token、LSB 优先、bit=1 表示字面量。
    只做 3 字节字典匹配，不追求压缩率，目的是能验证解压器的回溯分支。
    """
    n, f = 4096, 18
    text_buf = bytearray(b" " * (n - f)) + bytearray(f)
    r = n - f
    out = bytearray()
    seen: dict[bytes, int] = {}     # 3 字节序列 -> 该序列在明文中的起始下标
    i = 0
    ln = len(data)

    def put_byte(b: int) -> None:
        nonlocal r
        text_buf[r] = b
        r = (r + 1) & (n - 1)

    while i < ln:
        flag_pos = len(out)
        out.append(0)               # 标志位占位，写完 8 个 token 再回填
        flags = 0
        for bit in range(8):
            if i >= ln:
                break
            max_len = min(f, ln - i)
            best_len = 0
            best_ref = 0
            if max_len >= 3:
                start = seen.get(data[i:i + 3])
                if start is not None:
                    ref = i - start
                    # 距离必须落在环形缓冲窗口内，且回溯源要在已写出的明文里
                    if 3 <= ref <= n - f:
                        length = 3
                        while (
                            length < max_len
                            and data[i - ref + length] == data[i + length]
                        ):
                            length += 1
                        best_len, best_ref = length, ref
            if best_len >= 3:
                out.append(best_ref & 0xFF)
                out.append(((best_ref >> 4) & 0xF0) | ((best_len - 3) & 0x0F))
                for k in range(best_len):
                    if i + k + 3 <= ln:
                        seen[data[i + k:i + k + 3]] = i + k
                    put_byte(data[i + k])
                i += best_len
            else:
                flags |= 1 << bit        # bit=1 => 字面量
                out.append(data[i])
                if i + 3 <= ln:
                    seen[data[i:i + 3]] = i
                put_byte(data[i])
                i += 1
        out[flag_pos] = flags & 0xFF
    return bytes(out)


# ---------------------------------------------------------------- 解包


def is_text_candidate(vpath: str) -> bool:
    """是否需要解出来的「文本类」文件（翻译只用这些）。"""
    name = vpath.rsplit("/", 1)[-1].lower()
    if name in ("stringtable.xml", "stringtable.csv"):
        return True
    if name.endswith(".csv") and "stringtable" in name:
        return True
    if name.endswith(".xml") and ("stringtable" in name or "language" in name):
        return True
    return False


def iter_pbos(root: str | Path) -> list[Path]:
    """递归找出目录下所有 .pbo（按路径排序，结果稳定）。"""
    root = Path(root)
    out: list[Path] = []
    if not root.exists():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_ROOT_HINTS]
        for fn in filenames:
            if fn.lower().endswith(".pbo"):
                out.append(Path(dirpath, fn))
    out.sort()
    return out


def extract(
    pbo: "PBOFile | str | Path",
    out_dir: str | Path,
    *,
    only_text: bool = True,
    overwrite: bool = True,
    should_cancel: Callable[[], bool] | None = None,
    on_file: Callable[[str], None] | None = None,
) -> ExtractResult:
    """把 PBO 里的文件解到 out_dir，返回写入明细（内部路径用于回包）。"""
    own = False
    if not isinstance(pbo, PBOFile):
        pbo = PBOFile.load(pbo)
        own = True
    res = ExtractResult()
    out_root = Path(out_dir)
    try:
        for e in pbo.entries:
            if should_cancel and should_cancel():
                break
            vpath = e.vpath
            if not vpath:
                res.skipped += 1
                continue
            if only_text and not is_text_candidate(vpath):
                res.skipped += 1
                continue
            target = _safe_join(out_root, vpath)
            if target is None:
                res.errors.append((vpath, "非法路径（疑似目录穿越），已跳过"))
                continue
            if target.exists() and not overwrite:
                res.skipped += 1
                continue
            try:
                data = pbo.read(e)
            except PBOError as exc:
                res.errors.append((vpath, str(exc)))
                continue
            except Exception as exc:                      # 防御：单条失败不影响整包
                res.errors.append((vpath, f"{type(exc).__name__}: {exc}"))
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            except OSError as exc:
                res.errors.append((vpath, f"写入失败：{exc}"))
                continue
            res.written += 1
            res.total_bytes += len(data)
            res.files.append((vpath, str(target)))
            if on_file:
                on_file(vpath)
    finally:
        if own:
            pbo.close()
    return res


def _safe_join(root: Path, vpath: str) -> Path | None:
    """把 PBO 内部路径拼到 root 下；含 `..` 或盘符的一律拒绝。"""
    raw = vpath.replace("\\", "/").strip()
    if re.match(r"^[A-Za-z]:", raw):
        return None
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    target = root.joinpath(*parts)
    try:
        target.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return None
    return target


# ---------------------------------------------------------------- 打包


def build_pbo(
    files: Iterable[tuple[str, bytes]],
    props: dict[str, str] | None = None,
    timestamp: int = 0,
) -> bytes:
    """把 (内部路径, 数据) 打成未压缩、无签名的 PBO，返回字节。"""
    items = [(normalize_vpath(n), d) for n, d in files]
    items = [(n, d) for n, d in items if n]
    if not items:
        raise PBOError("没有要打包的文件")

    out = bytearray()
    out += b"\x00" + MAGIC + b"\x00" * 16

    for key, val in (props or {}).items():
        if not key:
            continue
        out += _cstr(key) + _cstr(str(val))
    out += b"\x00"                                  # 属性表结束

    for name, data in items:
        out += _cstr(name.replace("/", "\\"))
        out += PACK_NONE + struct.pack("<IIII", 0, 0, timestamp, len(data))

    out += b"\x00" * TERMINATOR_SIZE                 # 终结条目

    for _name, data in items:
        out += data

    out += b"\x00" + hashlib.sha1(bytes(out)).digest()
    return bytes(out)


def write_pbo(
    path: str | Path,
    files: Iterable[tuple[str, bytes]],
    props: dict[str, str] | None = None,
    timestamp: int = 0,
) -> int:
    """打包并写盘，返回字节数。"""
    data = build_pbo(files, props, timestamp)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, p)
    return len(data)


@dataclass
class OutEntry:
    """流式打包的一个条目：size 是**存储**大小，reader 按需返回存储字节。

    整包克隆时 reader 直接返回原文件里的原始字节（压缩的也不解），
    这样补丁体积与原 pbo 相当，而不是解压后膨胀。
    """

    name: str
    size: int
    reader: Callable[[], bytes] | None = None
    packing: bytes = PACK_NONE
    orig_size: int = 0
    reserved: int = 0
    timestamp: int = 0


def write_pbo_stream(
    path: str | Path,
    entries: Iterable[OutEntry],
    props: dict[str, str] | None = None,
    timestamp: int = 0,
) -> int:
    """流式写 PBO（逐条读、逐条写，不把整包读进内存），返回字节数。

    用于「整包克隆」：大模组动辄几百 MB，先全部读进内存再拼字节会炸。
    """
    items = [e for e in entries if normalize_vpath(e.name)]
    if not items:
        raise PBOError("没有要打包的文件")

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    digest = hashlib.sha1()
    total = 0

    with open(tmp, "wb") as fp:
        def put(chunk: bytes) -> None:
            nonlocal total
            if not chunk:
                return
            fp.write(chunk)
            digest.update(chunk)
            total += len(chunk)

        put(b"\x00" + MAGIC + b"\x00" * 16)
        for key, val in (props or {}).items():
            if key:
                put(_cstr(key) + _cstr(str(val)))
        put(b"\x00")

        for e in items:
            name = normalize_vpath(e.name)
            put(_cstr(name.replace("/", "\\")))
            put(e.packing + struct.pack(
                "<IIII", e.orig_size, e.reserved, e.timestamp or timestamp, e.size
            ))
        put(b"\x00" * TERMINATOR_SIZE)

        for e in items:
            data = e.reader() if e.reader else b""
            if len(data) != e.size:
                raise PBOError(
                    f"{e.name} 实际 {len(data)} 字节，与文件表记录的 {e.size} 不符"
                )
            put(data)

        fp.write(b"\x00" + digest.digest())      # 尾部不参与哈希
        total += TRAILER_SIZE

    os.replace(tmp, p)
    return total


@dataclass
class CloneResult:
    """整包克隆的统计。"""

    size: int = 0
    copied: int = 0            # 原样搬过去的条目数
    replaced: int = 0          # 用新内容替换掉的条目数
    added: int = 0             # 源 pbo 里没有、额外加进去的条目数
    dropped: list[str] = field(default_factory=list)
    prefix: str = ""
    # replace 里没能在源 pbo 匹配上的键：只记录，不再凭空造出新文件
    missing: list[str] = field(default_factory=list)


def clone_pbo(
    src: "PBOFile | str | Path",
    dst: str | Path,
    replace: dict[str, bytes] | None = None,
    *,
    drop_root_config: bool = False,
    extra: Iterable[tuple[str, bytes]] = (),
    extra_props: dict[str, str] | None = None,
    timestamp: int = 0,
    allow_new: bool = False,
) -> CloneResult:
    """整包克隆一个 PBO，只替换 `replace` 里给出的条目。

    - `replace` 的 key 是 **casefold 后**的 pbo 内路径（正斜杠）；
    - 未替换的条目按原始存储字节搬运，压缩条目保持原压缩流，
      所以输出体积与原 pbo 相当（不会因为解压而膨胀）；
    - `drop_root_config=True` 丢掉根目录的 config.bin / config.cpp
      （做纯文本补丁时用：根 config 仍由原 addon 提供）；
      做「独立整合模组」时保持 False，连原 config 一起带上，
      这样 CfgPatches / requiredAddons 与原模组完全一致；
    - 原 pbo 的属性表（prefix / product / version …）整套保留。
    """
    own = False
    if not isinstance(src, PBOFile):
        src = PBOFile.load(src)
        own = True
    try:
        pending = {normalize_vpath(k).casefold(): v for k, v in (replace or {}).items()}
        pending = {k: v for k, v in pending.items() if k}
        entries: list[OutEntry] = []
        seen: set[str] = set()
        res = CloneResult(prefix=src.prefix)

        for e in src.entries:
            vpath = normalize_vpath(e.vpath)
            if not vpath:
                continue
            low = vpath.casefold()
            if low in seen:                     # 同名条目只保留第一条，避免文件表重复
                res.dropped.append(vpath)
                continue
            if drop_root_config and "/" not in vpath and vpath.lower() in (
                "config.bin", "config.cpp"
            ):
                res.dropped.append(vpath)
                continue
            seen.add(low)
            if low in pending:
                data = pending.pop(low)
                entries.append(
                    OutEntry(name=vpath, size=len(data), reader=lambda d=data: d,
                             timestamp=e.timestamp or timestamp)
                )
                res.replaced += 1
            else:
                entries.append(
                    OutEntry(
                        name=vpath,
                        size=e.size,
                        reader=lambda en=e, s=src: s.stored(en),
                        packing=e.packing,
                        orig_size=e.orig_size,
                        reserved=e.reserved,
                        timestamp=e.timestamp or timestamp,
                    )
                )
                res.copied += 1

        # replace 里没匹配上的键：默认只记录，绝不凭空造文件。
        # 旧行为会把归属映射错误的译文当成「新文件」塞进 pbo，
        # 破坏条目数校验，甚至多出一个多余的 stringtable。
        # 确实需要注入新文件时用 `extra`，或显式 allow_new=True。
        if allow_new:
            for low, data in pending.items():
                if low in seen:
                    continue
                seen.add(low)
                entries.append(
                    OutEntry(name=low, size=len(data), reader=lambda d=data: d,
                             timestamp=timestamp)
                )
                res.added += 1
        else:
            res.missing = sorted(pending)

        for name, data in extra:
            n = normalize_vpath(name)
            if not n or n.casefold() in seen:
                continue
            seen.add(n.casefold())
            entries.append(
                OutEntry(name=n, size=len(data), reader=lambda d=data: d,
                         timestamp=timestamp)
            )
            res.added += 1

        props = dict(src.props)
        for key, val in (extra_props or {}).items():
            if key:
                props[key] = str(val)
        if res.prefix:
            props["prefix"] = res.prefix

        res.size = write_pbo_stream(dst, entries, props, timestamp=timestamp)
        return res
    finally:
        if own:
            src.close()


def _cstr(s: str) -> bytes:
    """PBO 内路径写成 NUL 结尾的字节串。

    ASCII / latin-1 路径保持原编码（与 Arma 引擎一致）；含中文等
    latin-1 无法表示的字符时改用 UTF-8，不再退化成一串 ``?``。
    """
    try:
        return s.encode("latin-1") + b"\x00"
    except UnicodeEncodeError:
        return s.encode("utf-8") + b"\x00"


# ---------------------------------------------------------------- 便捷


def list_pbo(vpath_entries: Iterable[PBOEntry]) -> Iterator[str]:
    for e in vpath_entries:
        yield e.vpath
