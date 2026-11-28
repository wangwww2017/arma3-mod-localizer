"""stringtable.xml 的扫描、解析与回写。

Arma 3 的本地化文件结构：

    <Project name="...">
      <Package name="...">
        <Key ID="STR_XXX">
          <Original>English</Original>
          <English>English</English>
          <Chinese>中文</Chinese>
        </Key>
      </Package>
    </Project>

本模块只做三件事：找出来、读出来、写回去。写回前自动备份为 *.bak
（只在首次生成，保留最原始版本，便于整批回退）。
"""
from __future__ import annotations

import copy
import os
import re
import shutil
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

TARGET_TAG = "Chinese"
SOURCE_TAGS = ("Original", "English")


def _is_key(el: ET.Element) -> bool:
    return isinstance(el.tag, str) and el.tag.lower() == "key"


def _xml_parser() -> ET.XMLParser:
    """保留注释的解析器。

    默认 TreeBuilder 会丢掉 ``<!-- ... -->``，一旦整树重序列化，
    原作者写在 stringtable 里的注释就永久消失了。
    """
    try:
        return ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    except TypeError:                       # Python < 3.8 不支持该参数
        return ET.XMLParser()

# 扫描时跳过的目录名（小写比较）
SKIP_DIRS = {
    ".git", ".svn", ".idea", ".vscode", "__pycache__",
    "node_modules", "$recycle.bin", "system volume information",
}

BOM_UTF8 = b"\xef\xbb\xbf"


@dataclass
class Entry:
    """一条待翻译词条。"""

    file: "STFile"
    key: str
    src: str
    zh: str
    el: ET.Element
    state: str = "new"  # new / done / failed / translated
    touched: bool = False
    uid: int = -1
    error: str = ""  # 失败原因（占位符缺失/模型未返回等），供界面显示
    note: str = ""   # 自动补齐等提醒，译文可用但建议核对

    @property
    def location(self) -> str:
        return str(self.file.path)


@dataclass
class STFile:
    path: Path
    root: ET.Element
    bom: bool = False
    dirty: bool = False
    entries: list[Entry] = field(default_factory=list)
    # 来自 PBO 解包时的归属信息：{pbo: 源 pbo 路径, prefix: pbo prefix, vpath: pbo 内路径}
    origin: dict | None = None
    # 是否经过「宽松修复」才解析成功（原文件不是严格 XML）
    repaired: bool = False
    # 原始 XML 声明：写回时原样保留，不硬编码覆盖 standalone 等属性
    decl: str = '<?xml version="1.0" encoding="utf-8"?>'

    # ---------- 读 ----------
    @classmethod
    def load(cls, path: Path) -> "STFile":
        raw = path.read_bytes()
        bom = raw.startswith(BOM_UTF8)
        repaired = False
        m = re.match(rb"^\s*(<\?xml[^>]*\?>)", raw)
        decl = (
            m.group(1).decode("utf-8", "replace")
            if m
            else '<?xml version="1.0" encoding="utf-8"?>'
        )
        try:
            root = ET.parse(str(path), parser=_xml_parser()).getroot()
        except ET.ParseError:
            # 不少 mod 的 stringtable 不是严格 XML：`&lt;t&gt;` 转了但 `</t>` 没转、
            # 或文本里有裸 &。Arma 自带解析器能容忍，这里做一次修复再试。
            text = raw.decode("utf-8-sig", errors="replace")
            text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text, count=1)
            root = ET.fromstring(_repair_xml(text), parser=_xml_parser())
            repaired = True

        f = cls(path=path, root=root, bom=bom, repaired=repaired, decl=decl)
        f._collect()
        return f

    def _collect(self) -> None:
        for el in self.root.iter():
            if not isinstance(el.tag, str) or el.tag.lower() != "key":
                continue
            key = el.get("ID") or el.get("id") or el.get("Id") or ""
            src = _text_of(el, SOURCE_TAGS)
            if not src.strip():
                continue
            # 只把简体节点视为"已有译文"，繁中不算
            zh = _text_of(el, (TARGET_TAG,))
            self.entries.append(
                Entry(
                    file=self,
                    key=key,
                    src=src,
                    zh=zh,
                    el=el,
                    state="done" if zh.strip() else "new",
                )
            )

    # ---------- 写 ----------
    def set_translation(self, entry: Entry, text: str) -> None:
        node = None
        for child in entry.el:
            if isinstance(child.tag, str) and child.tag.lower() == TARGET_TAG.lower():
                node = child
                break
        if node is None:
            siblings = [c for c in entry.el]
            node = ET.SubElement(entry.el, TARGET_TAG)
            # 沿用同级节点的收尾空白，新节点不会挤成一行
            if siblings:
                node.tail = siblings[-1].tail
        # 清空已有子元素：否则 <Chinese>old<br/>tail</Chinese> 写回后会残留
        # 旧子元素及其 tail，读出来变成「新译文tail」，读写不对称
        for sub in list(node):
            node.remove(sub)
        node.text = text
        entry.zh = text
        entry.touched = True
        self.dirty = True

    def render(self, localize: bool = False) -> bytes:
        """把整棵 XML 渲染成字节（打包用：必须保留全部 key）。

        `localize=True` 做「硬汉化」：把译文同时写进 `<Original>` 和 `<English>`。

        为什么不能只写 `<Chinese>`：游戏读哪个标签取决于**当前语言代号**——
        `Chinese` 是繁體中文，`Chinesesimp` 才是简体中文，而实测某些 2.22 版本
        引擎直接报 `Unsupported language: Chinesesimp` 并回退到 Original。
        把译文写进 Original/English，任何语言设置下（包括回退）显示的都是中文，
        这是汉化 Mod 的通行做法。

        只在打包时用，工作区文件仍用 `localize=False` 写回，
        这样英文原文还在，以后可以重新翻译。
        """
        root = self.root
        if localize:
            root = copy.deepcopy(self.root)
            # deepcopy 保持遍历顺序，按顺序把原 Key 元素对到副本上
            src_keys = [el for el in self.root.iter() if _is_key(el)]
            dst_keys = [el for el in root.iter() if _is_key(el)]
            pairs = {id(a): b for a, b in zip(src_keys, dst_keys)}
            for e in self.entries:
                zh = (e.zh or "").strip()
                if not zh:
                    continue
                el = pairs.get(id(e.el))
                if el is None:
                    continue
                wrote = False
                for tag in ("Original", "English", TARGET_TAG, "Chinesesimp"):
                    for child in el:
                        if isinstance(child.tag, str) and child.tag.lower() == tag.lower():
                            child.text = zh
                            wrote = True
                if not wrote:      # 极端情况：既没 Original 也没 English
                    ET.SubElement(el, TARGET_TAG).text = zh

        # 不调用 ET.indent()：它会重排整棵树的空白，把原作者排好的缩进
        # 全改成 4 空格。保留每个节点原有的 text/tail，才能做到
        # 「只改译文、其余字节不动」。
        body = ET.tostring(root, encoding="unicode")
        data = (self.decl + "\n" + body + "\n").encode("utf-8")
        if self.bom:
            data = BOM_UTF8 + data
        return data

    def save(self, backup: bool = True) -> str | None:
        """写回文件，返回备份路径（若生成）。"""
        if not self.dirty:
            return None

        bak_path = None
        if backup:
            bak_path = self.path.with_name(self.path.name + ".bak")
            if not bak_path.exists():
                try:
                    shutil.copy2(self.path, bak_path)
                except OSError:
                    bak_path = None

        data = self.render()

        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, self.path)
        self.dirty = False
        return str(bak_path) if bak_path else None


# ---------------------------------------------------------------- 宽松修复

_ENTITY_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")
_TAG_RE = re.compile(r"<(/?)([A-Za-z_][\w:.\-]*)([^<>]*?)(/?)>")
_VOID_TAGS = {"br", "hr", "img", "input", "meta", "link"}


def _repair_xml(text: str) -> str:
    """把「Arma 能读但 ElementTree 读不了」的 stringtable 修成合法 XML。

    处理两类常见问题：
    1. 文本里有裸 `&`（写成 `&` 而不是 `&amp;`）；
    2. 转义了开标签却漏了闭标签，例如 `&lt;t size='1.85'&gt;文本</t>`。
    """
    text = _ENTITY_RE.sub("&amp;", text)
    return _balance_tags(text)


def _balance_tags(text: str) -> str:
    out: list[str] = []
    stack: list[str] = []
    pos = 0
    for m in _TAG_RE.finditer(text):
        out.append(text[pos:m.start()])
        closing, name, _attrs, selfclose = m.groups()
        low = name.lower()
        if selfclose or low in _VOID_TAGS:
            out.append(m.group(0))
        elif not closing:
            stack.append(name)
            out.append(m.group(0))
        elif stack and stack[-1].lower() == low:
            stack.pop()
            out.append(m.group(0))
        elif low in [s.lower() for s in stack]:
            # 关闭的是更外层的标签：先补齐中间未闭合的
            while stack and stack[-1].lower() != low:
                out.append(f"</{stack.pop()}>")
            if stack and stack[-1].lower() == low:
                stack.pop()
            out.append(m.group(0))
        else:
            # 没有对应开标签的孤立闭标签，转成文字
            out.append(f"&lt;/{name}&gt;")
        pos = m.end()
    out.append(text[pos:])
    while stack:
        out.append(f"</{stack.pop()}>")
    return "".join(out)


def _text_of(el: ET.Element, tags: tuple[str, ...]) -> str:
    lowered = {t.lower(): t for t in tags}
    found: dict[str, str] = {}
    for child in el:
        if not isinstance(child.tag, str):
            continue
        tag = child.tag.lower()
        if tag in lowered:
            txt = "".join(child.itertext())
            if tag not in found:
                found[tag] = txt
    for t in tags:
        txt = found.get(t.lower(), "")
        if txt.strip():
            return txt
    return ""


# ---------------------------------------------------------------- 扫描


def scan_directory(
    root: str | Path,
    on_progress: Callable[[int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    deep: bool = False,
    exclude_dirs: Iterable[str] = (),
) -> tuple[list[STFile], list[tuple[str, str]]]:
    """递归扫描目录，返回 (解析成功的文件列表, 错误列表)。

    deep=False 时只处理文件名含 "stringtable" 的 .xml；
    deep=True 时额外检查其他 .xml 文件内容是否含 <Key 节点。

    exclude_dirs 用于跳过工作区里的原模组副本（它含原始散装 xml，
    与解包出来的 _loose 内容重复，扫进来会出现重复词条）。
    """
    root = Path(root)
    files: list[STFile] = []
    errors: list[tuple[str, str]] = []
    seen = 0
    skip = set(SKIP_DIRS) | {d.lower() for d in exclude_dirs}

    for dirpath, dirnames, filenames in os.walk(root):
        if should_cancel and should_cancel():
            break
        dirnames[:] = [
            d for d in dirnames
            if d.lower() not in skip and not d.startswith(".")
        ]
        for fn in filenames:
            if should_cancel and should_cancel():
                break
            low = fn.lower()
            if not low.endswith(".xml"):
                continue
            if "stringtable" not in low:
                if not deep:
                    continue
                try:
                    if b"<Key" not in Path(dirpath, fn).read_bytes()[:8192]:
                        continue
                except OSError:
                    continue
            path = Path(dirpath, fn)
            try:
                st = STFile.load(path)
            except Exception as exc:  # 单个文件失败不影响整批
                errors.append((str(path), f"{type(exc).__name__}: {exc}"))
                continue
            if st.entries:
                files.append(st)
            seen += 1
            if on_progress and seen % 20 == 0:
                on_progress(seen)

    if on_progress:
        on_progress(seen)
    return files, errors


def all_entries(files: list[STFile]) -> list[Entry]:
    out: list[Entry] = []
    for f in files:
        out.extend(f.entries)
    return out


def save_files(files: list[STFile], backup: bool = True) -> tuple[int, list[str], list[tuple[str, str]]]:
    """批量回写，返回 (写入文件数, 备份路径列表, 错误列表)。"""
    saved = 0
    backups: list[str] = []
    errors: list[tuple[str, str]] = []
    for f in files:
        if not f.dirty:
            continue
        try:
            bak = f.save(backup=backup)
            if bak:
                backups.append(bak)
            saved += 1
        except Exception as exc:
            errors.append((str(f.path), f"{type(exc).__name__}: {exc}"))
    return saved, backups, errors


