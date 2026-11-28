"""把「原模组 + 译文」组装成一个可以独立加载的整合模组。

思路
----
以前生成的「汉化补丁」只带 stringtable，必须和原模组一起加载、且排在后面，
因为 Arma 里同一个 prefix 只归属最后加载的那个 addon：补丁不带原资源，
原模组那边的模型/脚本就全找不到了。

这里换成另一种做法——**整包复制**：

1. 把原模组目录整个复制成 `@<名称>`（addons/ 下所有 pbo、keys、mod.cpp 等都带上）；
2. 对「有译文」的 pbo，原地重打包：条目一条不少地搬过去（连根 config.bin 一起），
   只把 stringtable 换成译文，prefix 与 pbo 文件名都保持原样；
3. 没有译文的 pbo 直接复制过去，不动；
4. 删掉 `.bisign` 签名（pbo 内容变了，旧签名必然对不上，
   留着反而会被引擎判定为「签名不匹配」而拒绝加载）。

这样产出的就是一个**完整的模组**：游戏里只勾它、把原模组取消勾选即可，
既不会缺文件，也不存在两个 addon 抢同一个 prefix 的问题。

代价：体积约等于原模组（本身就是要复制一份）；没有签名，
严格校验签名的多人服会拒绝加载，单机与允许 unsigned 的服务器正常。
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import pbo as pbomod

MARKER = "A3ModLocalizer"
SIG_EXTS = (".bisign", ".bisign2")
_CJK = re.compile(r"[\u4e00-\u9fff]")
_ORIG_RE = re.compile(r"<Original>(.*?)</Original>", re.S)


@dataclass
class CombinedResult:
    path: Path
    pbos: int = 0                 # 处理过的 pbo 数（含未翻译的）
    translated_pbos: int = 0      # 真正替换过内容的 pbo 数
    replaced: int = 0             # 替换的文本文件数
    loose: int = 0                # 替换的散装文本数
    dropped_sigs: int = 0
    total_bytes: int = 0
    cfg_verified: int = 0         # 根 config 字节比对通过的 pbo 数
    deps: list[str] = field(default_factory=list)   # 从 config.cpp 读到的 requiredAddons
    notes: list[str] = field(default_factory=list)


def _within(path: Path, root: Path) -> bool:
    """path 必须严格位于 root 之下（防止 `..` / 绝对路径越界写文件）。"""
    try:
        path.resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return False


def is_our_mod(mod_dir: str | Path) -> bool:
    """这个目录是不是本工具生成的（mod.cpp 里有标记），只有它能被安全覆盖。"""
    cpp = Path(mod_dir) / "mod.cpp"
    try:
        return cpp.is_file() and MARKER in cpp.read_text(
            encoding="utf-8-sig", errors="replace"
        )
    except OSError:
        return False


def _read_text_any(path: Path) -> tuple[str, str]:
    """按 utf-8-sig → latin-1 顺序读文本，返回 (内容, 编码)。"""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "latin-1"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace"), "latin-1"


def write_mod_cpp(path: Path, name: str, summary: str, *, keep: bool = True) -> None:
    """写 mod.cpp：已有就只改 name 再补一行说明，没有就新建一份。"""
    if keep and path.is_file():
        try:
            text, _enc = _read_text_any(path)
            # 用 lambda 传替换串：name 里带反斜杠时不会被 re 当成转义解析
            new = re.sub(
                r'(?mi)^\s*name\s*=\s*"[^"]*"\s*;',
                lambda _m: f'name = "{name}";',
                text,
                count=1,
            )
            if new != text or re.search(r'(?mi)^\s*name\s*=', text):
                if MARKER not in new:
                    new = new.rstrip() + f"\n// {MARKER}: {summary}\n"
                # 必须用 write_bytes：write_text 在 Windows 文本模式下会把读入的
                # CRLF 里的 \n 再转一次，产生 \r\r\n，破坏原 mod.cpp
                path.write_bytes(new.encode("utf-8-sig", errors="replace"))
                return
        except (OSError, re.error, UnicodeError):
            pass
    path.write_bytes(
        (
            f'name = "{name}";\n'
            'picture = "";\n'
            'logo = "";\n'
            'logoOver = "";\n'
            'tooltip = "";\n'
            f'author = "{MARKER}";\n'
            f'overview = "{summary}";\n'
            f"\n// {MARKER}: {summary}\n"
        ).encode("utf-8-sig", errors="replace")
    )


def _drop_signature(pbo_path: Path) -> int:
    """删掉某个 pbo 的签名文件（它的内容变了，旧签名必定校验失败）。

    签名文件名不一定就是 `x.pbo.bisign`，常见还有 `<pbo>.<key名>.bisign`
    （如 `core.pbo.antistasi.bisign`），所以按前缀匹配。
    """
    n = 0
    prefix = pbo_path.name.lower() + "."
    for f in pbo_path.parent.iterdir():
        if not f.is_file():
            continue
        low = f.name.lower()
        # 必须紧跟一个点：否则 a.pbo 会把 a.pbo2.*.bisign 也误删
        if not low.startswith(prefix):
            continue
        if not low.endswith(SIG_EXTS):
            continue
        try:
            f.unlink()
            n += 1
        except OSError:
            continue
    return n


def _dir_size(root: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                continue
    return total


def _config_fingerprints(f: pbomod.PBOFile) -> dict[str, tuple[int, str]]:
    """取根目录 config.bin / config.cpp 的 (长度, sha1)。

    这两个文件里放着 `CfgPatches` 的 `requiredAddons[]`，也就是这个 addon
    声明「我依赖谁」。它一变，模组之间的依赖关系就可能失效，
    所以打包前后必须逐字节比对。
    """
    out: dict[str, tuple[int, str]] = {}
    for name in ("config.bin", "config.cpp"):
        data = f.read_path(name)
        if data is None:
            continue
        out[name] = (len(data), hashlib.sha1(data).hexdigest())
    return out


_DEPS_RE = re.compile(r"requiredAddons\s*\[\s*\]\s*=\s*\{([^}]*)\}", re.S)
_DEP_NAME_RE = re.compile(r'"([^"\\]{2,64})"')


def _declared_deps(data: bytes) -> list[str]:
    """从文本形式的 config.cpp 里读 requiredAddons。

    config.bin 是二进制、本工具不解析，所以那种情况只做字节比对（同样可靠）。
    这里只认纯字符串常量；写成 `QUOTE(MACRO)` 之类宏的读不出来，直接跳过。
    """
    try:
        text = data.decode("utf-8-sig", errors="replace")
    except Exception:
        return []
    names: list[str] = []
    for block in _DEPS_RE.findall(text):
        for name in _DEP_NAME_RE.findall(block):
            name = name.strip()
            if name and name not in names:
                names.append(name)
    return names


def _clone_one(
    pbo_path: Path, repl: dict[str, bytes], log: Callable[[str], None]
) -> tuple[int, list[str], bool]:
    """把一个 pbo 原地重打包，返回 (替换条目数, 声明的依赖, 根 config 是否校验通过)。"""
    deps: list[str] = []
    with pbomod.PBOFile.load(pbo_path) as src:
        want = {pbomod.normalize_vpath(e.vpath).casefold() for e in src.entries}
        n_src = len(src.entries)
        has_root_cfg = any(
            "/" not in pbomod.normalize_vpath(e.vpath)
            and pbomod.normalize_vpath(e.vpath).lower() in ("config.bin", "config.cpp")
            for e in src.entries
        )
        before = _config_fingerprints(src)
        cc = src.read_path("config.cpp")
        if cc:
            deps = _declared_deps(cc)

    tmp = pbo_path.with_name(pbo_path.name + ".a3cn")
    try:
        res = pbomod.clone_pbo(pbo_path, tmp, repl)
        os.replace(tmp, pbo_path)          # mmap 已关闭，Windows 上才能替换
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass

    with pbomod.PBOFile.load(pbo_path) as f:
        got = {pbomod.normalize_vpath(e.vpath).casefold(): e for e in f.entries}
        miss = want - set(got)
        if miss:
            raise RuntimeError(
                f"{pbo_path.name} 重打包后少了 {len(miss)} 个条目：{sorted(miss)[:3]}"
            )
        if len(f.entries) != n_src:
            raise RuntimeError(
                f"{pbo_path.name} 条目数变了（{n_src} → {len(f.entries)}）"
            )
        if has_root_cfg and not any(
            "/" not in k and k in ("config.bin", "config.cpp") for k in got
        ):
            raise RuntimeError(f"{pbo_path.name} 丢了根 config，模组会加载失败")
        # 依赖的硬保证：根 config 必须与源文件逐字节相同
        after = _config_fingerprints(f)
        if before != after:
            raise RuntimeError(
                f"{pbo_path.name} 的根 config 被打包改动了，"
                f"依赖声明（requiredAddons）可能失效：\n"
                f"  打包前 {before}\n  打包后 {after}"
            )
        for low in repl:
            e = got.get(low)
            if e is None:
                raise RuntimeError(f"{pbo_path.name} 缺少译文文件 {low}")
            if f.read(e) != repl[low]:
                raise RuntimeError(f"{pbo_path.name} 的 {low} 内容与译文不一致")
    log(
        f"  {pbo_path.name}: {res.size / 1048576:.1f} MB，"
        f"搬 {res.copied} 个、换 {res.replaced} 个、prefix={res.prefix or '(按文件名)'}"
    )
    if before:
        mark = "，".join(f"{k} sha1 {v[1][:8]}" for k, v in before.items())
        log(
            f"    依赖不变：{mark}（与原模组逐字节一致）"
            + (f"，声明依赖 {', '.join(deps)}" if deps else "")
        )
    else:
        log("    ⚠ 这个 pbo 没有根 config，纯资源包，不涉及依赖声明")
    # 让用户能自证「中文真的写进去了」：数一遍 <Original> 里的中文字符
    total = cn = 0
    for data in repl.values():
        origs = _ORIG_RE.findall(data.decode("utf-8-sig", errors="replace"))
        total += len(origs)
        cn += sum(1 for s in origs if _CJK.search(s))
    if total:
        log(f"    其中 {cn}/{total} 条词条的 <Original> 已是中文")
        if cn == 0:
            log("    ⚠ 一条中文都没写进去：这批词条的译文是空的，请先翻译或手工填写")
    return res.replaced, deps, bool(before)



def build_combined_mod(
    src_dir: str | Path,
    out_root: str | Path,
    name: str,
    by_pbo: dict[str, dict[str, bytes]],
    loose: dict[str, bytes] | None = None,
    *,
    on_log: Callable[[str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> CombinedResult:
    """组装整合模组。

    `by_pbo`：源 pbo 绝对路径(casefold) -> {pbo 内路径(casefold): 新内容}
    `loose` ：模组目录内散装文本的相对路径(casefold) -> 新内容
    """
    log = on_log or (lambda _m: None)
    src_dir = Path(src_dir).resolve()
    out_root = Path(out_root)
    if not src_dir.is_dir():
        raise RuntimeError(f"找不到原模组目录：{src_dir}")
    if not by_pbo and not loose:
        raise RuntimeError("没有可写入的译文")

    # name 可能来自模组名或用户输入；无论调用方有没有清洗，这里都再挡一次
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", str(name)).strip("._-")[:60] or "Mod"
    dst = out_root / f"@{safe_name}"
    if not _within(dst, out_root) or dst.resolve() == Path(out_root).resolve():
        raise RuntimeError(f"非法的输出目录：{dst}")
    if dst.exists() and not dst.is_dir():
        raise RuntimeError(f"输出路径已存在且不是目录：{dst}")
    if dst.exists():
        # 只允许覆盖「本工具生成的」或「空目录」，避免误删用户自己的东西
        empty = not any(dst.iterdir())
        if is_our_mod(dst) or empty:
            log(f"覆盖已有目录：{dst}")
            shutil.rmtree(dst)
        else:
            raise RuntimeError(
                f"{dst} 已存在，而且不是本工具生成的目录。\n"
                "请换个名称，或先手动把它移走。"
            )

    log(f"复制原模组：{src_dir} → {dst}")
    shutil.copytree(src_dir, dst, copy_function=shutil.copy2)

    res = CombinedResult(path=dst)

    pbos = pbomod.iter_pbos(dst)
    log(f"发现 {len(pbos)} 个 pbo，开始按需替换文本")
    for p in pbos:
        if should_cancel and should_cancel():
            log("已取消，目录保留为半成品")
            return res
        rel = p.relative_to(dst)
        key = str((src_dir / rel).resolve()).casefold()
        repl = by_pbo.get(key)
        res.pbos += 1
        if not repl:
            continue
        res.translated_pbos += 1
        done, deps, cfg_ok = _clone_one(p, repl, log)
        res.replaced += done
        if cfg_ok:
            res.cfg_verified += 1
        for d in deps:
            if d not in res.deps:
                res.deps.append(d)
        res.dropped_sigs += _drop_signature(p)

    for rel, data in (loose or {}).items():
        raw = str(rel).replace("\\", "/")
        parts = [p for p in raw.split("/") if p not in ("", ".")]
        if (
            not parts
            or any(p == ".." for p in parts)
            or os.path.isabs(raw)
            or re.match(r"^[A-Za-z]:", raw)
        ):
            log(f"跳过越界的散装文本路径：{rel}")
            continue
        target = dst.joinpath(*parts)
        if not _within(target, dst):
            log(f"跳过越界的散装文本路径：{rel}")
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            res.loose += 1
        except OSError as exc:
            log(f"散装文本写入失败 {rel}：{exc}")

    if res.dropped_sigs:
        log(
            f"已删除 {res.dropped_sigs} 个 .bisign 签名"
            "（pbo 内容变了，旧签名必定校验失败）"
        )

    write_mod_cpp(
        dst / "mod.cpp",
        f"{name}",
        f"由 Arma 3 Mod 汉化工具生成的整合模组（原模组 + 简体中文），"
        f"替换 {res.replaced + res.loose} 个本地化文件。只加载本模组即可，"
        "请取消勾选原模组以免两个 addon 抢同一个 prefix。",
    )
    untouched = res.pbos - res.translated_pbos
    if res.cfg_verified:
        log(
            f"依赖声明原样保留：{res.cfg_verified} 个重打包的 PBO 根 config 与源文件逐字节一致"
            f"（CfgPatches / requiredAddons 没动），另有 {untouched} 个 PBO 是整体复制的"
        )
    elif untouched:
        log(f"依赖声明原样保留：{untouched} 个 PBO 都是整体复制的，config 未改动")
    if res.deps:
        log(
            f"  原模组声明的 requiredAddons：{', '.join(res.deps)}"
            "（本模组不包含它们，需要照常单独加载）"
        )
    res.total_bytes = _dir_size(dst)
    log(
        f"整合模组完成：{dst}，{res.pbos} 个 pbo（{res.translated_pbos} 个替换了文本），"
        f"合计 {res.total_bytes / 1048576:.1f} MB"
    )
    return res
