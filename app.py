"""Arma 3 Mod 汉化工具 —— 图形界面入口。

用法：
    项目内虚拟环境（推荐，先跑一次 setup_env.bat）：
        run.bat            或  .venv\\Scripts\\pythonw.exe app.py
    任意 Python 3.9+（带 tkinter）：
        python app.py

功能：
    1. 从 Steam 创意工坊或本地文件夹选模组，完整复制进工作区（只复制，不解析）
    2. 手动点「解包文本」提取 stringtable.xml，原模组目录不受任何影响
    3. 只补缺失的简体中文条目（增量），按单个文件翻译
    4. 调用 LM Studio（本地）或智谱 GLM（云端）批量翻译
    5. 术语表、占位符保护、断点缓存、人工校对
    6. 写回工作区，或打包成「整合模组」（原模组 + 译文，游戏只加载这一个）
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import sys
import threading
import traceback
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

BASE = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from core.config import (  # noqa: E402
    APP_VERSION,
    RATE_PROFILES,
    Config,
    PROVIDER_ORDER,
    data_file,
    log_file,
    safe_float,
    safe_int,
)
from core.engine import (  # noqa: E402
    RULES as BUILTIN_RULES,
    SYSTEM_PROMPT as SYSTEM_ROLE,
    TranslateEngine,
    TranslationCache,
    lint_zh,
)
from core.providers import OpenAICompatProvider, ProviderError, ProviderSpec  # noqa: E402
from core import pbo as pbomod  # noqa: E402
from core import packager  # noqa: E402
from core import workshop as wsmod  # noqa: E402
from core.stringtable import (  # noqa: E402
    Entry,
    STFile,
    all_entries,
    save_files,
    scan_directory,
)

FONT = ("Microsoft YaHei UI", 10)
FONT_BOLD = ("Microsoft YaHei UI", 10, "bold")
FONT_SM = ("Microsoft YaHei UI", 9)
MONO = ("Consolas", 9)

STATE_LABEL = {
    "new": "待译",
    "done": "已有",
    "translated": "完成",
    "failed": "失败",
}


def state_label(e: Entry) -> str:
    """表格状态列文字：自动补过占位符的标出来，提醒用户扫一眼。"""
    if e.state == "translated" and e.note:
        return "完成·补"
    return STATE_LABEL.get(e.state, "")
FILTERS = ["待翻译", "全部", "本轮完成", "失败", "已有中文"]

BG = "#f4f5f7"
CARD = "#ffffff"
ACCENT = "#2f6fed"


def _enable_dpi() -> None:
    """让界面在高 DPI（本机 125%）下保持清晰，而不是被系统拉伸糊掉。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)   # 系统级 DPI 感知
    except Exception:
        try:
            import ctypes

            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class App(tk.Tk):
    def __init__(self) -> None:
        _enable_dpi()
        super().__init__()
        self.cfg = Config()
        self.cache = TranslationCache()
        self.q: "queue.Queue[tuple]" = queue.Queue()

        self.files: list[STFile] = []
        self.entries: list[Entry] = []
        self.glossary: dict[str, str] = self._load_glossary()

        # 扫描根目录（普通目录 1 个；创意工坊解包后是多个模组工作区）
        self.scan_roots: list[Path] = []
        # 本次会话里可切换的模组工作目录（解包了多个模组时用下拉框切）
        self.mod_roots: list[Path] = []
        # 工作区里所有已保存的模组（含只复制未解包的），用于列表展示
        self.workspace_mods: list[wsmod.WorkspaceMod] = []
        # 当前模组工作目录：扫描、打开目录、文件列表都以它为根
        self.active_root: Path | None = None
        # 当前翻译文件（翻译按单个文件进行）
        self.active_file: STFile | None = None
        self.file_choices: list[STFile] = []
        self.work_root: Path = self._resolve_work_root()
        # 已复制到工作区、等待/已经解包的模组
        self.staged: wsmod.StagedMod | None = None
        # 当前模组是否已解出文本（False = 刚复制进来，还没解包）
        self.text_ready = False
        # 解包来源索引：落盘绝对路径(小写) -> {pbo, prefix, vpath}
        self.origins: dict[str, dict] = {}
        self.workshop_count = 0
        # 当前加载的模组名（用于标题栏/信息行显示）
        self.current_mods: list[str] = []
        # 打包进行中（用来禁止重入与中断工作线程）
        self._packing = False
        # 解包线程进行中：与扫描/翻译/打包一样，禁用会动到数据的按钮
        self._unpacking = False

        self.engine: TranslateEngine | None = None
        self.scanning = False
        self._scan_cancel = threading.Event()
        # 扫描轮次：切模组时旧扫描的迟到结果一律丢弃
        self._scan_gen = 0
        self._scan_after_pending = False
        self._after_ids: set[str] = set()

        self.stat_total = 0
        self.stat_pending = 0
        self.stat_done = 0
        self.stat_failed = 0

        self._build_style()
        self._build_ui()
        # 启动时就把工作区里所有历史模组列进下拉框，不依赖上次会话记录
        self._refresh_mod_roots()
        self._update_actions()
        self._restore_geometry()
        self._later(120, self._pump)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.log(f"就绪。当前提供商：{self.cfg.provider_label(self.cfg.provider_key)}")
        self.log("提示：点「创意工坊」可直接列出已订阅的模组，按名称选中即自动解包。")
        self.log("解包后会自动切到该模组的工作目录，再在「文件」里选一个 stringtable 翻译。")
        if not self._maybe_autoscan():
            self._maybe_restore()

    def _maybe_autoscan(self) -> bool:
        """支持 python app.py <目录> 直接启动并扫描。返回是否接管了启动。"""
        args = [a for a in sys.argv[1:] if not a.startswith("-")]
        if not args:
            return False
        path = Path(args[0])
        if not path.is_dir():
            return False
        resolved = str(path.resolve())
        self.cfg.set("last_dir", resolved)
        self.cfg.save()
        self.scan_roots = [Path(resolved)]
        self.mod_roots = [Path(resolved)]
        self.active_root = Path(resolved)
        self.workshop_count = 0
        self.current_mods = [Path(resolved).name]
        self._refresh_mod_roots(active=self.active_root)
        self.lbl_dir.configure(text=_short_path(resolved))
        self.text_ready = True
        self._later(250, self.start_scan)
        return True

    # ================================================================ 工作区 / 状态
    def _resolve_work_root(self) -> Path:
        """工作区根目录：设置里指定过就用它，否则用 %APPDATA% 下的默认位置。"""
        custom = str(self.cfg.get("work_root") or "").strip()
        if custom:
            try:
                p = Path(custom).expanduser()
                p.mkdir(parents=True, exist_ok=True)
                return p
            except OSError:
                pass          # 目录不可用就静默退回默认，启动不能因此失败
        return wsmod.default_work_root()

    def _update_actions(self) -> None:
        """按当前状态决定按钮可用性，避免出现点了没反应的按钮。

        扫描 / 翻译 / 打包进行中一律禁用相关操作，否则会出现「按钮亮着、
        点下去却在入口处静默 return」的假可用状态。
        """
        has_root = self.active_root is not None and Path(self.active_root).is_dir()
        busy = bool(
            self.scanning
            or self._packing
            or self._unpacking
            or (self.engine and self.engine.running)
        )
        ready = not busy
        try:
            self.btn_unpack.configure(
                state="normal" if (has_root and not self.text_ready and ready) else "disabled"
            )
            self.btn_save.configure(
                state="normal" if (self.files and ready) else "disabled"
            )
            self.btn_start.configure(
                state="normal" if (self.active_file is not None and ready) else "disabled"
            )
            self.btn_pack.configure(
                state="normal" if (self.files and ready) else "disabled"
            )
            self.cb_mod.configure(state="readonly" if ready else "disabled")
            self.cb_file.configure(state="readonly" if ready else "disabled")
        except tk.TclError:
            pass

    def _mod_from_root(self, root: Path) -> wsmod.WorkshopMod | None:
        """从工作区目录反推模组信息，解包时以工作区里的副本为源。"""
        root = Path(root)
        meta = wsmod.read_manifest(root) or {}
        appid = str(meta.get("appid") or root.name)
        name = str(meta.get("name") or "")
        if not name:
            try:
                stage_meta = json.loads((root / "_stage.json").read_text(encoding="utf-8"))
                name = str(stage_meta.get("name") or "")
            except Exception:
                name = ""
        src = root / wsmod.STAGED_DIR
        if not src.is_dir():
            src = root
        mod = wsmod.WorkshopMod(appid=appid, path=src, name=name or root.name)
        try:
            mod.pbo_count = len(pbomod.iter_pbos(src))
        except Exception:
            mod.pbo_count = 0
        return mod

    def unpack_staged(self) -> None:
        """把已经复制到工作区的模组解出 stringtable 文本。"""
        if self.scanning or self._packing or self._unpacking or (
            self.engine and self.engine.running
        ):
            messagebox.showinfo(
                "任务进行中", "请等当前任务结束后再解包。", parent=self
            )
            return
        root = Path(self.active_root) if self.active_root else None
        if root is None or not root.is_dir():
            messagebox.showinfo(
                "还没有选模组",
                "先用左上角「选择模组」把模组复制到工作区，再来解包。",
                parent=self,
            )
            return
        if self.text_ready and not messagebox.askyesno(
            "重新解包",
            "这个模组已经解包过了。\n\n"
            "重新解包会按工作区里的副本重新提取文本，"
            "已翻译但还没写回的部分会丢失。继续吗？",
            parent=self,
        ):
            return

        mod = self._mod_from_root(root)
        if mod is None or mod.pbo_count == 0:
            messagebox.showerror(
                "工作区里没有可解的内容",
                "工作区的 mod 副本里找不到 .pbo。\n"
                "请重新用「选择模组」把原模组复制进来。",
                parent=self,
            )
            return

        # 解包期间旧译文/旧文件列表必须清掉，否则按钮还能用旧数据写回或打包
        self._unpacking = True
        self.files = []
        self.entries = []
        self.active_file = None
        self.file_choices = []
        self.origins = {}
        self.cb_file.configure(values=[])
        self.var_file.set("")
        self.refill_tree()
        self._update_stats()
        self._update_actions()

        self._scan_cancel.clear()
        self.btn_mod.configure(state="disabled")
        self.btn_unpack.configure(state="disabled")
        self.pbar.configure(mode="indeterminate")
        self.pbar.start(12)
        self.lbl_tip.configure(text="正在解包…")
        self.log(f"开始解包：{mod.display_name}（{mod.pbo_count} 个 pbo）")
        threading.Thread(target=self._unpack_worker, args=(mod,), daemon=True).start()

    def _unpack_worker(self, mod: wsmod.WorkshopMod) -> None:
        try:
            res = wsmod.unpack_mod(
                mod,
                self.work_root,
                only_text=str(self.cfg.get("unpack_mode", "text")) != "full",
                on_log=lambda m: self.q.put(("log", m)),
                should_cancel=self._scan_cancel.is_set,
            )
            self.q.put(("unpack_done", res))
        except Exception:
            self.q.put(("unpack_error", traceback.format_exc()))

    def _on_unpack_done(self, res: wsmod.ModUnpack) -> None:
        """解包结束：有文本就扫描进入翻译，没有就明确告诉用户。"""
        self._unpacking = False
        self.pbar.stop()
        self.pbar.configure(mode="determinate", value=0)
        self.lbl_tip.configure(text="")
        self.btn_mod.configure(state="normal")

        if not res.ok:
            self.text_ready = False
            self._update_actions()
            messagebox.showinfo(
                "没有可翻译的文本",
                "解包完成，但没有找到 stringtable.xml / stringtable.csv。\n"
                "这个模组可能不含本地化文件，或 pbo 被加密/损坏（详见日志）。",
                parent=self,
            )
            return

        self.text_ready = True
        self._update_actions()
        self.log(f"解包完成：{res.text_files} 个文本文件，共 {len(res.pbos)} 个 pbo")
        self.start_scan()

    def _maybe_restore(self) -> None:
        """启动时恢复上次的模组，省得每次重选。"""
        if os.environ.get("A3CN_NO_RESTORE") == "1":
            return
        if not self.cfg.get("auto_restore", True):
            return
        roots = [Path(p) for p in (self.cfg.get("last_roots") or []) if p]
        roots = [p for p in roots if p.is_dir()]
        if not roots:
            # 没有上次会话记录也不清空列表：工作区模组已在启动时列好，等用户自行选择
            return
        self.mod_roots = roots
        saved_active = self.cfg.get("last_active_root") or ""
        self.active_root = next(
            (p for p in roots if saved_active and _same_path(p, saved_active)), roots[0]
        )
        self.active_file = None
        self.scan_roots = [self.active_root]
        self.workshop_count = safe_int(self.cfg.get("last_workshop_count", 0), 0)
        self.current_mods = [str(n) for n in (self.cfg.get("last_mods") or [])]
        self._refresh_mod_roots(active=self.active_root)

        meta = wsmod.read_manifest(self.active_root) or {}
        self.text_ready = safe_int(meta.get("text_files", 0), 0) > 0
        self.lbl_dir.configure(text=f"工作区：{_short_path(self.active_root)}")
        if self.text_ready:
            self.log("已恢复上次的模组，正在重新扫描…")
            self._later(300, self.start_scan)
        else:
            self.log("已恢复上次的模组（还没解包），点「解包文本」开始。")
            self._update_actions()

    # ================================================================ 样式 / 布局
    def _build_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", font=FONT, background=BG)
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=CARD)
        style.configure("TLabel", background=BG, foreground="#1f2328")
        style.configure("Muted.TLabel", background=BG, foreground="#6b7280")
        style.configure("TButton", padding=(10, 5))
        style.configure("Accent.TButton", background=ACCENT, foreground="#ffffff", padding=(14, 5))
        style.map(
            "Accent.TButton",
            background=[("active", "#1f5bd8"), ("disabled", "#a9c2f3")],
            foreground=[("disabled", "#f0f4fd")],
        )
        style.configure("Treeview", rowheight=26, background=CARD, fieldbackground=CARD, borderwidth=0)
        style.configure("Treeview.Heading", font=FONT_BOLD, padding=(6, 4))
        style.configure("TNotebook", background=BG)
        style.configure("TSpinbox", padding=3)

    def _build_ui(self) -> None:
        self.title(f"Arma 3 Mod 汉化工具  v{APP_VERSION}")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=1)

        # ---------- 第一行：按流程顺序排的操作 ----------
        bar = ttk.Frame(self, padding=(12, 10, 12, 4))
        bar.grid(row=0, column=0, sticky="ew")

        # 选模组 → 解包文本 → 翻译 → 保存写回 → 打包
        self.btn_mod = ttk.Menubutton(bar, text="选择模组", width=10)
        mod_menu = tk.Menu(self.btn_mod, tearoff=False)
        mod_menu.add_command(label="工作区模组列表…", command=self.open_mod_list)
        mod_menu.add_separator()
        mod_menu.add_command(label="从创意工坊选择…", command=self.open_workshop)
        mod_menu.add_command(label="选择本地模组文件夹…", command=self.choose_dir)
        mod_menu.add_separator()
        mod_menu.add_command(label="重新解包当前模组", command=self.unpack_staged)
        mod_menu.add_command(label="换成单个 PBO…", command=self.open_unpack)
        self.btn_mod["menu"] = mod_menu

        self.btn_unpack = ttk.Button(bar, text="解包文本", command=self.unpack_staged, width=9)
        self.btn_save = ttk.Button(bar, text="保存写回", command=self.save_back, width=9)
        self.btn_pack = ttk.Button(
            bar, text="打包汉化模组", command=self.pack_combined,
            style="Accent.TButton", width=13,
        )
        self.btn_start = ttk.Button(
            bar, text="▶ 开始翻译", command=self.start_translate, style="Accent.TButton", width=11
        )
        self.btn_stop = ttk.Button(bar, text="停止", command=self.stop_translate, width=6, state="disabled")

        for b in (self.btn_mod, self.btn_unpack, self.btn_save, self.btn_pack):
            b.pack(side="left", padx=(0, 6))
        for b in (self.btn_start, self.btn_stop):
            b.pack(side="right", padx=(6, 0))

        info = ttk.Frame(self, padding=(12, 0, 12, 4))
        info.grid(row=1, column=0, sticky="ew")
        ttk.Label(info, text="模组", style="Muted.TLabel").pack(side="left", padx=(0, 4))
        self.var_mod = tk.StringVar()
        self.cb_mod = ttk.Combobox(
            info, textvariable=self.var_mod, state="readonly", width=36, values=[]
        )
        self.cb_mod.pack(side="left")
        self.cb_mod.bind("<<ComboboxSelected>>", self._on_mod_change)
        self.btn_mod_list = ttk.Button(
            info, text="模组列表…", command=self.open_mod_list, width=10
        )
        self.btn_mod_list.pack(side="left", padx=(6, 0))
        self.lbl_dir = ttk.Label(info, text="尚未选择模组", style="Muted.TLabel")
        self.lbl_dir.pack(side="left", padx=(10, 0))

        self.lbl_model = ttk.Label(info, text="", foreground="#0b7a3b")
        self.btn_set = ttk.Menubutton(info, text="设置", width=6)
        set_menu = tk.Menu(self.btn_set, tearoff=False)
        set_menu.add_command(label="软件设置…", command=self.open_app_settings)
        set_menu.add_command(label="翻译设置…", command=self.open_settings)
        set_menu.add_command(label="术语表…", command=self.open_glossary)
        self.btn_set["menu"] = set_menu
        self.btn_open_work = ttk.Button(
            info, text="打开工作区", command=self.open_work_root, width=10
        )
        self.btn_set.pack(side="right", padx=(6, 0))
        self.btn_open_work.pack(side="right", padx=(6, 0))
        self.lbl_model.pack(side="right", padx=(0, 12))
        self._refresh_model_label()

        # ---------- 第三行：文件选择 + 筛选 + 进度统计 ----------
        filebar = ttk.Frame(self, padding=(12, 0, 12, 6))
        filebar.grid(row=2, column=0, sticky="ew")

        ttk.Label(filebar, text="文件", style="Muted.TLabel").pack(side="left", padx=(0, 4))
        self.var_file = tk.StringVar()
        self.cb_file = ttk.Combobox(
            filebar, textvariable=self.var_file, state="readonly", width=34, values=[]
        )
        self.cb_file.pack(side="left")
        self.cb_file.bind("<<ComboboxSelected>>", self._on_file_change)
        ttk.Button(
            filebar, text="文件列表…", command=self.open_file_picker, width=10
        ).pack(side="left", padx=(6, 0))

        # 右侧：进度 + 统计 + 状态提示
        self.lbl_tip = ttk.Label(filebar, text="", style="Muted.TLabel")
        self.lbl_tip.pack(side="right")
        self.lbl_stat = ttk.Label(filebar, text="共 0 条", style="Muted.TLabel")
        self.lbl_stat.pack(side="right", padx=10)
        self.pbar = ttk.Progressbar(filebar, mode="determinate", length=170, maximum=100)
        self.pbar.pack(side="right", padx=(0, 10))

        self.lbl_file = ttk.Label(filebar, text="尚未选择文件", style="Muted.TLabel")
        self.lbl_file.pack(side="left", padx=(10, 0))

        ttk.Label(filebar, text="筛选", style="Muted.TLabel").pack(side="left", padx=(14, 4))
        self.filter_var = tk.StringVar(value=FILTERS[0])
        self.cb_filter = ttk.Combobox(
            filebar, textvariable=self.filter_var, values=FILTERS, state="readonly", width=9
        )
        self.cb_filter.pack(side="left")
        self.cb_filter.bind("<<ComboboxSelected>>", lambda _e: self.refill_tree())

        paned = ttk.PanedWindow(self, orient="vertical")
        paned.grid(row=3, column=0, sticky="nsew", padx=12, pady=(0, 8))

        table_wrap = ttk.Frame(paned, style="Card.TFrame")
        self.tree = ttk.Treeview(
            table_wrap,
            columns=("no", "key", "src", "zh", "state"),
            show="headings",
            selectmode="browse",
        )
        for col, text, width, anchor in (
            ("no", "#", 50, "center"),
            ("key", "Key", 200, "w"),
            ("src", "原文", 465, "w"),
            ("zh", "中文", 465, "w"),
            ("state", "状态", 72, "center"),
        ):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor=anchor, stretch=(col in ("src", "zh")))
        vsb = ttk.Scrollbar(table_wrap, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(table_wrap, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        table_wrap.rowconfigure(0, weight=1)
        table_wrap.columnconfigure(0, weight=1)
        self.tree.tag_configure("failed", background="#fff1f0")
        self.tree.tag_configure("translated", background="#f2fbf5")
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        paned.add(table_wrap, weight=5)

        log_wrap = ttk.Frame(paned, style="Card.TFrame")
        self.log_text = tk.Text(
            log_wrap, height=5, wrap="word", font=MONO, bg=CARD, fg="#333",
            relief="flat", state="disabled", padx=8, pady=6,
        )
        log_sb = ttk.Scrollbar(log_wrap, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_sb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_sb.pack(side="right", fill="y")
        paned.add(log_wrap, weight=1)

    # ================================================================ 复位 / 关闭

    def _restore_geometry(self) -> None:
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        win = self.cfg.get("window", {}) or {}
        if not isinstance(win, dict):
            win = {}
        w = min(safe_int(win.get("w", 1400), 1400), sw - 40)
        h = min(safe_int(win.get("h", 880), 880), sh - 60)
        # 保存过位置就沿用，否则居中；窗口跑出屏幕时自动拉回来
        x = safe_int(win.get("x", -1), -1)
        y = safe_int(win.get("y", -1), -1)
        if x < 0 or y < 0 or x > sw - 200 or y > sh - 150:
            x, y = (sw - w) // 2, max(20, (sh - h) // 2 - 20)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(1100, 680)

    # ================================================================ 日志 / 状态
    def log(self, msg: str) -> None:
        self.q.put(("log", msg))

    def _append_log(self, msg: str) -> None:
        # 界面日志同时落文件，事后还能查到是哪条、为什么失败
        root = logging.getLogger()
        if root.handlers:
            lvl = logging.WARNING if ("失败" in msg or "占位符" in msg) else logging.INFO
            root.log(lvl, "%s", msg)
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{_now()}] {msg}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _scope_entries(self) -> list[Entry]:
        """当前翻译范围内的词条：只算选中的那个文件。"""
        if self.active_file is None:
            return []
        return list(self.active_file.entries)

    def _update_stats(self) -> None:
        scope = self._scope_entries()
        self.stat_total = len(scope)
        self.stat_pending = sum(1 for e in scope if e.state == "new")
        self.stat_done = sum(1 for e in scope if e.state == "translated")
        self.stat_failed = sum(1 for e in scope if e.state == "failed")
        existing = sum(1 for e in scope if e.state == "done")
        patched = sum(1 for e in scope if e.note)
        extra = f" ｜ 需核对 {patched}" if patched else ""
        # 漏翻体检：翻译过程中每来一条进度都算一遍太贵，只在空闲时扫
        if not getattr(self.engine, "running", False):
            gaps = sum(
                1
                for e in scope
                if e.state in ("translated", "done") and lint_zh(e.zh or "")
            )
            if gaps:
                extra += f" ｜ 漏翻 {gaps}"
        self.lbl_stat.configure(
            text=(
                f"共 {self.stat_total} 条 ｜ 待译 {self.stat_pending} ｜ "
                f"本轮完成 {self.stat_done} ｜ 失败 {self.stat_failed} ｜ 已有 {existing}{extra}"
            )
        )
        self._refresh_file_hint()

    def _refresh_model_label(self) -> None:
        key = self.cfg.provider_key
        conf = self.cfg.provider_conf(key)
        model = conf.get("model") or "(未选择模型)"
        rpm = safe_int(self.cfg.get("rate_rpm", 15), 15)
        rate = f"{rpm} 次/分" if rpm > 0 else "不限速"
        self.lbl_model.configure(text=f"{self.cfg.provider_label(key)} ｜ {model} ｜ {rate}")

    # ================================================================ 目录 / 扫描
    def choose_dir(self) -> None:
        """选择本地模组文件夹 → 复制到工作区（这一步不解析文本）。"""
        init = self.cfg.get("last_dir") or ""
        path = filedialog.askdirectory(
            title="选择模组文件夹（里面应有 addons/*.pbo）", initialdir=init or None
        )
        if not path:
            return
        folder = Path(path)
        if not folder.is_dir():
            return

        # 别把工作区自己再复制一遍
        try:
            work = self.work_root.resolve()
            here = folder.resolve()
            if here == work or work in here.parents:
                messagebox.showinfo(
                    "换个文件夹",
                    "选中的是工作区自己的目录。\n请选择模组原本所在的文件夹。",
                    parent=self,
                )
                return
        except OSError:
            pass

        self.cfg.set("last_dir", path)
        self.cfg.save()

        mod = wsmod.WorkshopMod(
            appid=wsmod.local_appid(folder.name), path=folder, name=folder.name
        )
        try:
            mod.pbo_count = len(pbomod.iter_pbos(folder))
        except Exception:
            mod.pbo_count = 0

        n_files, n_bytes = wsmod.dir_stats(folder)
        gb = n_bytes / (1024 ** 3)
        if gb >= 1.5 and not messagebox.askyesno(
            "这个文件夹比较大",
            f"{folder.name}\n共 {n_files} 个文件，约 {gb:.1f} GB。\n\n"
            "要把它完整复制进工作区，可能要几分钟。继续吗？",
            parent=self,
        ):
            return
        self._begin_stage(mod, "本地模组")

    def _begin_stage(self, mod: wsmod.WorkshopMod, hint: str) -> None:
        """把模组复制进工作区（后台线程，带进度）。"""
        self._scan_cancel.clear()
        self.btn_mod.configure(state="disabled")
        self.btn_unpack.configure(state="disabled")
        self.pbar.configure(mode="indeterminate")
        self.pbar.start(12)
        self.lbl_tip.configure(text="正在复制到工作区…")
        self.log(f"{hint}：开始把 {mod.display_name} 复制到工作区…")
        threading.Thread(target=self._stage_worker, args=(mod, hint), daemon=True).start()

    def _stage_worker(self, mod: wsmod.WorkshopMod, hint: str) -> None:
        try:
            staged = wsmod.stage_mod(
                mod,
                self.work_root,
                on_log=lambda m: self.q.put(("log", m)),
                on_progress=lambda done, total, _fn: self.q.put(
                    ("stage_progress", done, total)
                ),
                should_cancel=self._scan_cancel.is_set,
            )
            self.q.put(("stage_done", staged, hint))
        except Exception:
            self.q.put(("stage_error", traceback.format_exc()))

    def _on_staged(self, staged: wsmod.StagedMod, hint: str) -> None:
        """复制完成：把工作区目录设为当前模组，但不扫描、不解包。"""
        self.pbar.stop()
        self.pbar.configure(mode="determinate", value=0)
        self.lbl_tip.configure(text="")
        self.btn_mod.configure(state="normal")

        if not staged.ok:
            messagebox.showerror(
                "复制失败",
                "工作区里没有生成模组副本。\n请检查磁盘空间或换一个目录后重试。",
                parent=self,
            )
            return

        if self.scanning:
            self._scan_cancel.set()

        self.staged = staged
        self.active_root = Path(staged.target)
        self.active_file = None
        self.files = []
        self.entries = []
        self.origins = {}
        self.text_ready = False
        self.scan_roots = [self.active_root]
        self.workshop_count = 1 if hint == "创意工坊" else 0
        self.current_mods = [staged.mod.display_name]

        self._refresh_mod_roots(active=self.active_root)
        self.cb_file.configure(values=[])
        self.var_file.set("")
        self.refill_tree()
        self._update_stats()
        self.title(f"Arma 3 Mod 汉化工具  v{APP_VERSION} — {staged.mod.display_name}")
        self.lbl_dir.configure(text=f"工作区：{_short_path(self.active_root)}")
        self._remember_session()
        self._update_actions()

        self.log(
            f"{hint}：{staged.mod.display_name} 已放入工作区"
            f"（{staged.files} 个文件，{staged.size_text}）"
        )
        self.log(f"工作区：{staged.staged_dir}")
        self.log("下一步点「解包文本」提取 stringtable，然后才能开始翻译。")

        messagebox.showinfo(
            "已放入工作区",
            f"{staged.mod.display_name}\n\n"
            f"已复制到：\n{staged.staged_dir}\n\n"
            "点「解包文本」提取文本，之后才能翻译。\n"
            "点「打开工作区」可在资源管理器里查看这个文件夹。",
            parent=self,
        )

    def open_work_root(self) -> None:
        """打开当前模组的工作目录；未指定时打开总工作区。"""
        root = Path(self.active_root) if self.active_root else self.work_root
        try:
            root.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(root))  # noqa: S606
            else:
                import subprocess

                subprocess.Popen(["xdg-open", str(root)])
        except Exception as exc:
            messagebox.showerror("打开失败", f"{root}\n{exc}")

    # ---------- 模组切换 ----------
    def _refresh_mod_roots(self, active: Path | None = None) -> None:
        """重建可切换的模组列表：工作区里所有已保存模组 + 本次会话手动打开的目录。

        关键点是「全量」：每次导入新模组都重新扫描工作区，而不是把列表替换成
        刚导入的那一个，这样之前放进去的模组始终留在列表里可以随时切回。
        """
        mods = wsmod.list_workspace_mods(self.work_root)
        self.workspace_mods = mods
        ws_paths = [m.path for m in mods]
        seen = {_norm_path(p) for p in ws_paths}
        extras: list[Path] = []

        candidates: list[Path] = []
        if active is not None:
            candidates.append(Path(active))
        candidates.extend(Path(p) for p in self.mod_roots if p)
        if self.active_root:
            candidates.append(Path(self.active_root))

        keep_under = active if active is not None else self.active_root
        for p in candidates:
            if not p.is_dir():
                continue
            key = _norm_path(p)
            if key in seen:
                continue
            # 工作区内部但缺清单的目录不算模组；当前正在用的目录例外保留
            if _is_under(p, self.work_root) and not _same_path(p, keep_under or ""):
                continue
            seen.add(key)
            extras.append(p)

        self.mod_roots = ws_paths + extras
        if active is not None:
            self.active_root = Path(active)
        self._fill_mod_combo()

    def _mod_label(self, p: Path) -> str:
        """下拉框显示名：模组名称 [ID]；外部目录没有清单时退回目录名。"""
        info = wsmod.read_workspace_mod(Path(p))
        if info is not None:
            return info.label
        return Path(p).name

    def _fill_mod_combo(self) -> None:
        labels = [self._mod_label(p) for p in self.mod_roots]
        self.cb_mod.configure(values=labels)
        idx = -1
        if self.active_root is not None:
            for i, p in enumerate(self.mod_roots):
                if _same_path(p, self.active_root):
                    idx = i
                    break
        if 0 <= idx < len(labels):
            self.var_mod.set(labels[idx])
            self.cb_mod.current(idx)
        else:
            # 没有载入任何模组时显示空，避免「列表里有但没真正打开」的误导
            self.var_mod.set("")
            self.cb_mod.set("")

    def open_mod_list(self) -> None:
        """打开工作区模组列表，从里面挑一个切换过去。"""
        WorkspaceDialog(self)

    def _on_mod_change(self, _event=None) -> None:
        idx = self.cb_mod.current()
        if not (0 <= idx < len(self.mod_roots)):
            return
        self._activate_mod(self.mod_roots[idx])

    def _activate_mod(self, target: Path, *, allow_same: bool = False) -> bool:
        """把界面切到某个已保存的模组（下拉框与列表对话框共用）。"""
        target = Path(target)
        if not target.is_dir():
            messagebox.showerror("目录不存在", f"模组目录已被移动或删除：\n{target}")
            self._refresh_mod_roots()
            return False
        if (
            self.engine and self.engine.running
        ) or self._packing or self._unpacking:
            messagebox.showinfo(
                "任务进行中", "请先等当前翻译 / 解包 / 打包结束，再切换模组。", parent=self
            )
            self._fill_mod_combo()
            return False
        if not allow_same and self.active_root and _same_path(target, self.active_root):
            self._fill_mod_combo()
            self._update_actions()
            return True

        self.active_root = target
        self.active_file = None
        self.scan_roots = [self.active_root]
        self.current_mods = [self._mod_label(self.active_root)]
        self.lbl_dir.configure(text=f"工作区：{_short_path(self.active_root)}")
        self.title(f"Arma 3 Mod 汉化工具  v{APP_VERSION} — {self._mod_label(self.active_root)}")
        self._fill_mod_combo()
        self._remember_session()

        info = wsmod.read_workspace_mod(self.active_root)
        # 外部目录没有清单，本来就是直接扫描的普通文件夹，不能当成「待解包」
        self.text_ready = True if info is None else info.text_ready

        if not self.text_ready:
            # 只是放进工作区、还没解包：清空列表，等用户点「解包文本」
            self.files = []
            self.entries = []
            self.origins = {}
            self.cb_file.configure(values=[])
            self.var_file.set("")
            self.refill_tree()
            self._update_stats()
            self._update_actions()
            self.log(f"切换到 {self._mod_label(target)}（尚未解包，点「解包文本」开始）")
            return True

        self.log(f"切换到模组工作目录：{self._mod_label(target)}  [{target}]")
        self._update_actions()
        if self.scanning:
            # 正在扫描别的目录：先叫停，等它退出后再扫新目录
            self._scan_cancel.set()
            self._scan_after_idle()
        else:
            self.start_scan()
        return True

    def _scan_after_idle(self, tries: int = 0) -> None:
        """等当前扫描退出后再开新扫描（切换模组/目录时用）。

        只保留一个等待循环：连续切换两次模组时，不能排出两个循环重复扫描。
        """
        if tries == 0 and self._scan_after_pending:
            return
        if self.scanning and tries < 60:
            self._scan_after_pending = True
            self._later(100, lambda: self._scan_after_idle(tries + 1))
            return
        self._scan_after_pending = False
        if self.scanning:
            self.log("上一轮扫描仍未退出，已跳过本次扫描；可重新选择模组再试。")
            self._update_actions()
            return
        self.start_scan()

    # ---------- 文件选择 ----------
    def _rel_path(self, f: STFile) -> str:
        """文件相对当前模组目录的路径，显示在文件下拉框里。"""
        p = Path(f.path)
        for base in (self.active_root, self.work_root):
            if not base:
                continue
            try:
                return p.resolve().relative_to(Path(base).resolve()).as_posix()
            except (ValueError, OSError):
                continue
        return p.name

    def _pending_of(self, f: STFile) -> int:
        return sum(1 for e in f.entries if e.state == "new")

    def _file_label(self, f: STFile) -> str:
        return f"{self._rel_path(f)}   （{len(f.entries)} 条 / 待译 {self._pending_of(f)}）"

    def _refresh_files(self) -> None:
        """扫描完成后刷新文件下拉框，并自动选一个文件。"""
        self.file_choices = sorted(self.files, key=lambda f: self._rel_path(f).lower())
        self.cb_file.configure(values=[self._file_label(f) for f in self.file_choices])

        if self.active_file is not None and all(self.active_file is not f for f in self.file_choices):
            self.active_file = None

        if self.active_file is None and self.file_choices:
            # 优先选还有待译内容的文件，全译完了就选第一个
            preferred = self.cfg.get("last_file") or ""
            pick = next(
                (f for f in self.file_choices if preferred and self._rel_path(f) == preferred),
                None,
            )
            if pick is None:
                pick = next((f for f in self.file_choices if self._pending_of(f) > 0), None)
            self.active_file = pick or self.file_choices[0]

        if self.active_file is not None:
            self.var_file.set(self._file_label(self.active_file))
        else:
            self.var_file.set("")
        self._refresh_file_hint()

    def _on_file_change(self, _event=None) -> None:
        idx = self.cb_file.current()
        if not (0 <= idx < len(self.file_choices)):
            return
        self.active_file = self.file_choices[idx]
        self.cfg.set("last_file", self._rel_path(self.active_file))
        self.refill_tree()
        self._update_stats()

    def _refresh_file_hint(self) -> None:
        if self.active_file is None:
            self.lbl_file.configure(text="未选文件" if self.files else "")
            return
        total = len(self.active_file.entries)
        pending = self._pending_of(self.active_file)
        name = Path(self.active_file.path).name
        self.lbl_file.configure(text=f"{name} ｜ {total} 条，待译 {pending}")

    def open_file_picker(self) -> None:
        if self.engine and self.engine.running:
            messagebox.showinfo("翻译进行中", "请等当前翻译结束或点停止，再切换文件。")
            return
        if not self.files:
            messagebox.showinfo("提示", "请先解包或扫描出 stringtable 文件。")
            return
        FilePickerDialog(self)

    def _refresh_origins(self) -> None:
        """按当前模组目录加载解包清单，建立「文件 → 源 PBO」索引。"""
        self.origins = {}
        for root in self._scan_targets():
            try:
                self.origins.update(wsmod.manifest_origin_map(Path(root)))
            except Exception:
                continue

    def _scan_targets(self) -> list[Path]:
        """只扫描当前模组工作目录（切换模组时换根，不混在一起）。"""
        if self.active_root and Path(self.active_root).is_dir():
            return [Path(self.active_root)]
        return [Path(p) for p in self.scan_roots if Path(p).is_dir()]

    def start_scan(self) -> None:
        if self.scanning:
            return
        roots = self._scan_targets()
        if not roots:
            last = self.cfg.get("last_dir") or ""
            if last and Path(last).is_dir():
                root = Path(last)
                self.scan_roots = [root]
                self.mod_roots = [root]
                self.active_root = root
                self._refresh_mod_roots(active=root)
                roots = [root]
            else:
                self.choose_dir()
                return
        self._refresh_origins()
        self.scanning = True
        self._scan_gen += 1
        gen = self._scan_gen
        self._scan_cancel.clear()
        self.btn_mod.configure(state="disabled")
        self.pbar.configure(mode="indeterminate")
        self.pbar.start(12)
        self.log(f"开始扫描：{roots[0]}")
        threading.Thread(target=self._scan_worker, args=(roots, gen), daemon=True).start()

    def _scan_worker(self, roots: list[Path], gen: int) -> None:
        try:
            files: list[STFile] = []
            errors: list[tuple[str, str]] = []
            cancelled = False
            for root in roots:
                if self._scan_cancel.is_set():
                    cancelled = True
                    break
                got, errs = scan_directory(
                    root,
                    on_progress=lambda n: self.q.put(("scan_progress", n)),
                    should_cancel=self._scan_cancel.is_set,
                    # 工作区里的 mod/ 是原模组副本，含原始散装 xml，扫进来会和 _loose 重复
                    exclude_dirs={wsmod.STAGED_DIR},
                )
                files.extend(got)
                errors.extend(errs)
                if self._scan_cancel.is_set():
                    cancelled = True
                    break
            # 被取消时绝不能发 scan_done：那批文件是半截的，界面会当成完整结果
            if cancelled:
                self.q.put(("scan_cancelled", gen))
            else:
                self.q.put(("scan_done", files, errors, str(roots[0]) if roots else "", gen))
        except Exception:
            self.q.put(("scan_error", traceback.format_exc(), gen))

    def _on_scan_done(
        self, files: list[STFile], errors: list[tuple[str, str]],
        root: str = "", gen: int | None = None,
    ) -> None:
        # 切换模组后旧扫描才结束：连按钮状态都不能动，更不能灌数据
        if gen is not None and gen != self._scan_gen:
            self.log(f"忽略过期扫描结果（第 {gen} 轮）：{root}")
            return
        self.scanning = False
        self.btn_mod.configure(state="normal")
        self.pbar.stop()
        self.pbar.configure(mode="determinate", value=0)

        # 扫描期间切换了模组 / 工作区被清空：这批结果已经过期，直接丢掉
        if self.active_root is None or (root and not _same_path(root, self.active_root)):
            self.log(f"忽略过期扫描结果：{root}")
            self._update_actions()
            return

        self.files = files
        self.entries = all_entries(files)
        for i, e in enumerate(self.entries):
            e.uid = i
        # 把解包来源挂到文件上，打包时才知道该写回哪个 pbo 的哪个路径
        if self.origins:
            for f in files:
                f.origin = self.origins.get(str(f.path.resolve()).casefold())

        # 选文件 → 只显示/只翻译这一个文件
        self._refresh_files()
        self.refill_tree()
        self._update_stats()

        if files:
            self.text_ready = True
        self._update_actions()

        if self.active_root is not None:
            label = self._mod_label(Path(self.active_root))
            if self.workshop_count or _is_under(self.active_root, self.work_root):
                self.lbl_dir.configure(text=f"工作目录：{_short_path(self.active_root)}")
                self.title(f"Arma 3 Mod 汉化工具  v{APP_VERSION} — {label}")
            else:
                self.lbl_dir.configure(text=_short_path(self.active_root))
        elif self.workshop_count:
            self.lbl_dir.configure(text=f"创意工坊：{self.workshop_count} 个模组")
        else:
            self.lbl_dir.configure(text="")

        keys = sum(1 for e in self.entries if e.state == "new")
        self.log(f"扫描完成：{len(files)} 个 stringtable，{len(self.entries)} 条词条，待译 {keys} 条")
        if self.active_file is not None:
            self.log(
                f"当前文件：{self._rel_path(self.active_file)}"
                f"（{len(self.active_file.entries)} 条，待译 {self._pending_of(self.active_file)} 条）"
            )
        repaired = sum(1 for f in files if getattr(f, "repaired", False))
        if repaired:
            self.log(f"{repaired} 个 stringtable 不是严格 XML（如 &lt;t&gt; 转了但 </t> 没转），已宽松修复后读取。")
        if errors:
            self.log(f"有 {len(errors)} 个文件解析失败（已跳过），例如：{errors[0][0]}")
        if not files:
            self.log("未找到 stringtable.xml。若模组是 .pbo，请点「创意工坊」或「解包 PBO」。")

    # ================================================================ 表格
    def _match(self, e: Entry) -> bool:
        f = self.filter_var.get()
        if f == "全部":
            return True
        if f == "待翻译":
            return e.state == "new"
        if f == "本轮完成":
            return e.state == "translated"
        if f == "失败":
            return e.state == "failed"
        if f == "已有中文":
            return e.state == "done"
        return True

    def refill_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        rows = [e for e in self._scope_entries() if self._match(e)]
        self._insert_chunk(rows, 0)

    def _insert_chunk(self, rows: list[Entry], start: int) -> None:
        end = min(start + 300, len(rows))
        for i in range(start, end):
            e = rows[i]
            self.tree.insert(
                "", "end", iid=f"e{e.uid}",
                values=(e.uid + 1, e.key, _one_line(e.src), _one_line(e.zh), state_label(e)),
                tags=(e.state,),
            )
        if end < len(rows):
            self._later(1, lambda: self._insert_chunk(rows, end))

    def _update_row(self, e: Entry) -> None:
        iid = f"e{e.uid}"
        if not self.tree.exists(iid):
            return
        # 状态变化后若不再符合当前筛选，直接从列表移除（例如"待翻译"视图下已译完）
        if not self._match(e):
            self.tree.delete(iid)
            return
        self.tree.set(iid, "zh", _one_line(e.zh))
        self.tree.set(iid, "state", state_label(e))
        self.tree.item(iid, tags=(e.state,))

    def _on_tree_double_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid or not iid.startswith("e"):
            return
        try:
            uid = int(iid[1:])
        except ValueError:
            return
        if 0 <= uid < len(self.entries):
            EditDialog(self, self.entries[uid])

    # ================================================================ 翻译
    def start_translate(self) -> None:
        if self.engine and self.engine.running:
            return
        if not self.entries:
            messagebox.showinfo(
                "还没有可翻译的内容",
                "先点「选择模组」挑一个模组，再点「解包文本」提取 stringtable。",
            )
            return
        # 翻译按单个文件进行：没有选中文件时先让用户选
        if self.active_file is None:
            if messagebox.askyesno(
                "先选择文件",
                "翻译按单个文件进行。\n现在打开文件列表，选一个 stringtable 再翻译吗？",
            ):
                self.open_file_picker()
            return

        conf = self.cfg.provider_conf()
        if not conf.get("base_url"):
            messagebox.showwarning("缺少配置", "请先在「翻译设置」里填写 Base URL。")
            return
        if not conf.get("model"):
            messagebox.showwarning("缺少配置", "请先在「翻译设置」里选择模型。")
            return

        skip_existing = bool(self.cfg.get("skip_existing", True))
        tasks: list[tuple[int, str]] = []
        gaps = 0
        for e in self.active_file.entries:
            if e.state == "done" and skip_existing:
                # 「已有中文」不再等于「不用管」：整段英文没译的自动捡回来重译
                if not lint_zh(e.zh or ""):
                    continue
                gaps += 1
            tasks.append((e.uid, e.src))
        if not tasks:
            messagebox.showinfo(
                "提示",
                f"文件 {self._rel_path(self.active_file)} 没有需要翻译的条目。\n"
                "若要整体重译，请在设置里关闭「跳过已有中文」。",
            )
            return
        if gaps:
            self.log(f"发现 {gaps} 条译文里夹着整段英文，本轮一并重译")

        rpm = safe_int(self.cfg.get("rate_rpm", 15), 15)
        provider = OpenAICompatProvider(
            ProviderSpec(
                kind=self.cfg.provider_key,
                base_url=str(conf.get("base_url", "")),
                api_key=str(conf.get("api_key", "")),
                model=str(conf.get("model", "")),
                timeout=safe_int(self.cfg.get("timeout", 180), 180),
                temperature=safe_float(self.cfg.get("temperature", 0.3), 0.3),
                rate_rpm=rpm,
                min_interval=safe_float(self.cfg.get("rate_min_interval", 0.0), 0.0),
                max_retries=safe_int(self.cfg.get("retry_max", 3), 3),
                retry_backoff=safe_float(self.cfg.get("retry_backoff", 3.0), 3.0),
            )
        )

        self.engine = TranslateEngine(
            provider,
            batch_size=safe_int(self.cfg.get("batch_size", 8), 8),
            concurrency=safe_int(self.cfg.get("concurrency", 1), 1),
            glossary=self.glossary,
            extra_rules=str(self.cfg.get("extra_rules", "") or ""),
            on_result=lambda i, zh, cached: self.q.put(("tr_result", i, zh, cached)),
            on_error=lambda i, m: self.q.put(("tr_error", i, m)),
            on_progress=lambda d, t: self.q.put(("tr_progress", d, t)),
            on_log=lambda m: self.q.put(("log", m)),
            on_finished=lambda st: self.q.put(("tr_done", st)),
            cache=self.cache,
        )
        self.pbar.configure(mode="determinate", maximum=max(1, len(tasks)), value=0)
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.btn_mod.configure(state="disabled")
        self.cb_mod.configure(state="disabled")
        self.cb_file.configure(state="disabled")
        self.log(
            f"任务：{self._rel_path(self.active_file)}，{len(tasks)} 条，"
            f"模型 {provider.spec.model}，限速 {provider.limiter.description}"
        )
        try:
            self.engine.start(tasks)
        except Exception as exc:
            self.log(f"启动失败：{exc}")
            self._reset_buttons()

    def stop_translate(self) -> None:
        if self.engine and self.engine.running:
            self.engine.cancel()
            self.btn_stop.configure(state="disabled")

    def _reset_buttons(self) -> None:
        self.btn_stop.configure(state="disabled")
        self.btn_mod.configure(state="normal")
        self.cb_mod.configure(state="readonly")
        self.cb_file.configure(state="readonly")
        self._update_actions()

    # ================================================================ 保存 / 导出
    def save_back(self, quiet: bool = False) -> bool:
        """写回译文。quiet=True 用于「退出时保存」：不再二次确认，返回是否全部成功。"""
        dirty = [f for f in self.files if f.dirty]
        if not dirty:
            if not quiet:
                messagebox.showinfo("提示", "没有需要写回的内容。\n（翻译完成或手工修改后才会标记为待写入）")
            return False
        n = sum(1 for e in self.entries if e.touched)
        if not quiet and not messagebox.askyesno(
            "确认写回",
            f"将把 {n} 条译文写入 {len(dirty)} 个 stringtable.xml。\n"
            f"{'原文件会先备份为 .bak' if self.cfg.get('backup', True) else '未开启备份，原文件将被直接覆盖！'}",
        ):
            return False
        saved, backups, errors = save_files(dirty, backup=bool(self.cfg.get("backup", True)))
        self.log(f"写回完成：{saved} 个文件")
        for b in backups[:5]:
            self.log(f"  备份：{b}")
        if len(backups) > 5:
            self.log(f"  …共 {len(backups)} 个备份")
        in_workspace = any(getattr(f, "origin", None) for f in dirty)
        if errors:
            for path, msg in errors[:5]:
                self.log(f"  失败：{path} → {msg}")
            if not quiet:
                messagebox.showerror("部分文件写入失败", f"{len(errors)} 个文件写入失败，详见日志。")
            return False
        if not quiet:
            if in_workspace:
                messagebox.showinfo(
                    "已写入工作区",
                    f"已写入 {saved} 个文件（创意工坊模组的解包副本）。\n\n"
                    "要让改动在游戏里生效，还需点「打包汉化模组」生成独立模组。",
                )
            else:
                messagebox.showinfo("完成", f"已写入 {saved} 个文件。\n建议重启游戏验证显示效果。")
        return True

    def open_workshop(self) -> None:
        WorkshopDialog(self)

    def open_unpack(self) -> None:
        """手动解包：选一个 .pbo，或取消后改选整个目录。"""
        path = filedialog.askopenfilename(
            title="选择 .pbo 文件（点「取消」可改为选择整个目录）",
            filetypes=[("PBO 文件", "*.pbo"), ("所有文件", "*.*")],
        )
        if path:
            folder = Path(path).parent
            label = Path(path).stem
        else:
            d = filedialog.askdirectory(title="选择包含 .pbo 的目录（模组根目录）")
            if not d:
                return
            folder = Path(d)
            label = Path(d).name
        self.log(f"开始解包：{folder}")
        self.btn_mod.configure(state="disabled")
        threading.Thread(
            target=self._unpack_folder_worker, args=(folder, label), daemon=True
        ).start()

    def _unpack_folder_worker(self, folder: Path, label: str) -> None:
        try:
            res = wsmod.unpack_folder(
                folder,
                self.work_root,
                label=label,
                on_log=lambda m: self.q.put(("log", m)),
            )
            self.q.put(("ws_done", [res], "解包"))
        except Exception:
            self.q.put(("ws_error", traceback.format_exc()))

    def _on_workshop_ready(self, results: list, hint: str) -> None:
        """解包完成：把工作区作为扫描根目录。"""
        self.btn_mod.configure(state="normal")
        ok = [r for r in results if getattr(r, "ok", False)]
        failed = [r for r in results if not getattr(r, "ok", False)]
        for r in failed:
            self.log(f"跳过：{r.mod.display_name}（没有可解的文本）")
        if not ok:
            messagebox.showinfo(
                "没有可翻译的文本",
                "解包完成，但没有找到 stringtable.xml / stringtable.csv。\n"
                "该模组可能不含本地化文件，或 pbo 被加密/损坏（详见日志）。",
            )
            return
        self.text_ready = True
        self._update_actions()
        # 解包完成：切到本次解出的模组，但列表仍是工作区全量（历史模组不丢）
        self.active_root = Path(ok[0].target)
        self.active_file = None
        self.scan_roots = [self.active_root]
        self.workshop_count = len(ok) if hint == "创意工坊" else 0
        total_text = sum(r.text_files for r in ok)
        self.current_mods = [r.mod.display_name for r in ok]
        self._refresh_mod_roots(active=self.active_root)
        self._remember_session()
        self.log(f"{hint}：{len(ok)} 个模组已就绪，共解出 {total_text} 个文本文件")
        self.log(f"工作目录已切换：{self.active_root}")
        if len(ok) > 1:
            self.log(f"本次解包了 {len(ok)} 个模组，用顶部「模组」下拉框切换。")
        if self.scanning:
            self._scan_cancel.set()
            self._scan_after_idle()
        else:
            self.start_scan()

    def _remember_session(self) -> None:
        """记住这次加载的模组，下次启动可以直接接着翻。"""
        roots = [str(Path(p)) for p in self.mod_roots]
        if not roots and self.active_root is not None:
            roots = [str(Path(self.active_root))]
        self.cfg.set("last_roots", roots)
        self.cfg.set("last_mods", list(self.current_mods))
        self.cfg.set("last_workshop_count", self.workshop_count)
        if self.active_root is not None:
            self.cfg.set("last_active_root", str(Path(self.active_root)))
        self.cfg.save()

    # ================================================================ 打包
    def pack_combined(self) -> None:
        """把原模组整包复制成 @xxx 并就地替换译文，产出可独立加载的整合模组。"""
        if getattr(self, "_packing", False):
            return
        mats = self._pack_materials()
        if mats is None:
            return
        src_dir, by_pbo, loose = mats

        # 默认名优先用模组显示名（清单里的 name），没有再用目录名
        label = ""
        if self.active_root is not None:
            label = str((wsmod.read_manifest(Path(self.active_root)) or {}).get("name") or "")
        raw = label.strip() or src_dir.name
        default = re.sub(r"[^A-Za-z0-9]+", "_", raw).strip("_")[:40] or "Mod"
        # 纯中文名会被压成同一个默认名，追加短哈希避免不同模组互相覆盖
        if any(ord(c) > 127 for c in raw):
            default = f"{default}_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:6]}"
        if not default.lower().startswith("a3cn"):
            default = f"A3CN_{default}"
        name = simpledialog.askstring(
            "打包整合模组",
            "模组名称（将生成 @<名称> 目录；游戏里只加载它，原模组取消勾选）：",
            initialvalue=default,
            parent=self,
        )
        if not name:
            return
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", name.strip()).strip("._-") or default
        if not name.lower().startswith("a3cn"):
            name = f"A3CN_{name}"
        out = filedialog.askdirectory(
            title="选择输出目录（会在此生成 @目录）",
            initialdir=str(self.cfg.get("pack_out") or "") or None,
        )
        if not out:
            return

        n_files = sum(len(v) for v in by_pbo.values()) + len(loose)
        if not messagebox.askyesno(
            "确认打包",
            f"将把整个原模组复制到：\n{Path(out) / f'@{name}'}\n\n"
            f"替换 {n_files} 个文本文件，其余文件（模型/脚本/战役任务）原样复制。\n"
            f"原模组约 {_dir_size(src_dir) / 1048576:.0f} MB，"
            "需要大致相同的磁盘空间与等待时间。\n\n继续吗？",
            parent=self,
        ):
            return

        self._packing = True
        self.btn_pack.configure(state="disabled")
        self.pbar.configure(mode="indeterminate")
        self.pbar.start(12)
        self.lbl_tip.configure(text="正在组装整合模组…")
        self.log(f"开始打包整合模组：{src_dir} → @{name}")

        def work() -> None:
            try:
                r = packager.build_combined_mod(
                    src_dir, Path(out), name, by_pbo, loose,
                    on_log=lambda m: self.q.put(("pack_log", m)),
                    should_cancel=lambda: not self._packing,
                )
                self.q.put(("pack_done", r))
            except Exception as exc:                  # 打包失败不能炸线程
                self.q.put(("pack_error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=work, daemon=True).start()

    def _pack_materials(
        self,
    ) -> tuple[Path, dict[str, dict[str, bytes]], dict[str, bytes]] | None:
        """收集译文：{源 pbo 绝对路径(cf): {pbo 内路径(cf): 内容}} + 散装文本。"""
        by_pbo: dict[str, dict[str, bytes]] = {}
        loose: dict[str, bytes] = {}
        for f in self.files:
            if not any((e.zh or "").strip() for e in f.entries):
                continue
            # localize=True：译文同时写进 Original/English，任何游戏语言下都显示中文
            data = f.render(localize=True)
            origin = getattr(f, "origin", None) or {}
            pbo = str(origin.get("pbo") or "").strip()
            if pbo:
                vpath = pbomod.normalize_vpath(origin.get("vpath") or Path(f.path).name)
                if not vpath:
                    continue
                key = str(Path(pbo).resolve()).casefold()
                by_pbo.setdefault(key, {})[vpath.casefold()] = data
            else:
                # 清单里记了散装文本的模组内相对路径时优先用它，
                # 比从落盘路径反推可靠（避免 _loose/ 前缀或层级猜错）
                rel = str(origin.get("rel") or "").strip() or self._loose_rel(f.path)
                if rel:
                    loose[rel.casefold()] = data

        if not by_pbo and not loose:
            messagebox.showinfo(
                "没有可打包的内容",
                "当前没有任何已翻译的词条。\n\n"
                "先翻译（或手工填写）一些条目，再来打包。",
                parent=self,
            )
            return None

        src_dir: Path | None = None
        if self.active_root is not None:
            src_dir = wsmod.manifest_source(Path(self.active_root))
        if src_dir is None:      # 没走清单（手工解包）时，从 pbo 路径反推模组根
            for key in by_pbo:
                p = Path(key)
                if p.is_file():
                    src_dir = (
                        p.parent.parent if p.parent.name.lower() == "addons" else p.parent
                    )
                    break
        if src_dir is None or not Path(src_dir).is_dir():
            messagebox.showerror(
                "找不到原模组目录",
                "定位不到原模组的根目录，没法整包复制成独立模组。\n\n"
                "打包需要「原模组 + 译文」两份东西：请用「选择模组」重新把原模组"
                "放进工作区（工作区里的 mod 副本就是打包底本），再点「解包文本」，"
                "然后回来打包。",
                parent=self,
            )
            return None
        return Path(src_dir), by_pbo, loose

    def _loose_rel(self, path: Path) -> str | None:
        """散装文本（没打进 pbo 的）在模组目录里的相对路径。"""
        root = self.active_root
        if root is None:
            return None
        try:
            rel = Path(path).resolve().relative_to(Path(root).resolve())
        except (ValueError, OSError):
            return None
        parts = rel.parts
        if parts and parts[0] == "_loose" and len(parts) > 1:
            return "/".join(parts[1:])
        if len(parts) == 1:      # 直接放在工作区根下的
            return parts[0]
        return None

    # ================================================================ 设置 / 对话框
    def open_settings(self) -> None:
        SettingsDialog(self)

    def open_app_settings(self) -> None:
        AppSettingsDialog(self)

    def open_glossary(self) -> None:
        GlossaryDialog(self)

    def _load_glossary(self) -> dict[str, str]:
        try:
            raw = json.loads(data_file("glossary.json").read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): str(v) for k, v in raw.items()}
        except Exception:
            pass
        return {}

    def save_glossary(self) -> None:
        try:
            data_file("glossary.json").write_text(
                json.dumps(self.glossary, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            self.log(f"术语表保存失败：{exc}")

    # ================================================================ 消息泵
    def _later(self, ms: int, fn) -> None:
        """统一登记 after 回调；关闭窗口时一次性全部取消。"""
        try:
            self._after_ids.add(self.after(ms, fn))
        except tk.TclError:
            pass  # 窗口已销毁

    def _pump(self) -> None:
        # 逐条隔离异常：一条消息处理失败不能连累同批里的 tr_done / pack_done，
        # 否则按钮会永远停在 disabled。
        for _ in range(400):
            try:
                msg = self.q.get_nowait()
            except queue.Empty:
                break
            except Exception:
                break
            try:
                self._handle(msg)
            except Exception:
                try:
                    self._append_log(f"界面处理异常：{traceback.format_exc(limit=2)}")
                except tk.TclError:
                    pass
        self._later(100, self._pump)

    def _handle(self, msg: tuple) -> None:
        kind = msg[0]

        if kind == "log":
            self._append_log(msg[1])

        elif kind == "scan_progress":
            self.lbl_tip.configure(text=f"已解析 {msg[1]} 个文件…")

        elif kind == "scan_done":
            self._on_scan_done(
                msg[1], msg[2],
                msg[3] if len(msg) > 3 else "",
                msg[4] if len(msg) > 4 else None,
            )
            self.lbl_tip.configure(text="")

        elif kind == "scan_cancelled":
            gen = msg[1] if len(msg) > 1 else None
            if gen is None or gen == self._scan_gen:
                self.scanning = False
                self.btn_mod.configure(state="normal")
                self.pbar.stop()
                self.pbar.configure(mode="determinate", value=0)
                self._update_actions()

        elif kind == "scan_error":
            gen = msg[2] if len(msg) > 2 else None
            if gen is not None and gen != self._scan_gen:
                return
            self.scanning = False
            self.btn_mod.configure(state="normal")
            self.pbar.stop()
            self.pbar.configure(mode="determinate", value=0)
            self.log(f"扫描失败：{msg[1]}")
            messagebox.showerror("扫描失败", msg[1][:800])
            self._update_actions()

        elif kind == "stage_progress":
            self.lbl_tip.configure(text=f"复制中 {msg[1]}/{msg[2]} 个文件…")

        elif kind == "stage_done":
            self._on_staged(msg[1], msg[2])

        elif kind == "staged_one":
            self._on_staged(msg[1], msg[2])

        elif kind == "stage_error":
            self.pbar.stop()
            self.pbar.configure(mode="determinate", value=0)
            self.lbl_tip.configure(text="")
            self.btn_mod.configure(state="normal")
            self._update_actions()
            self.log(f"复制到工作区失败：{msg[1]}")
            messagebox.showerror("复制失败", msg[1][:800], parent=self)

        elif kind == "unpack_done":
            self._on_unpack_done(msg[1])

        elif kind == "unpack_error":
            self._unpacking = False
            self.pbar.stop()
            self.pbar.configure(mode="determinate", value=0)
            self.lbl_tip.configure(text="")
            self.btn_mod.configure(state="normal")
            self._update_actions()
            self.log(f"解包失败：{msg[1]}")
            messagebox.showerror("解包失败", msg[1][:800], parent=self)

        elif kind == "tr_result":
            _, uid, zh, cached = msg
            if 0 <= uid < len(self.entries):
                e = self.entries[uid]
                e.zh = zh
                e.state = "translated"
                e.error = ""
                # 占位符是引擎自动补齐的？记下说明，表格里标出来让用户核对
                note = ""
                if self.engine is not None:
                    note = self.engine.autofixed.pop(uid, "")
                if note:
                    e.note = note
                elif not cached:
                    e.note = ""   # 重新翻过的才清标记；命中缓存时保留上次的提醒
                e.file.set_translation(e, zh)
                self._update_row(e)

        elif kind == "tr_error":
            _, uid, err = msg
            extra = ""
            if 0 <= uid < len(self.entries):
                e = self.entries[uid]
                e.state = "failed"
                e.error = err
                # 模型给的原文译文留作草稿，方便双击后手工补占位符（不写回文件）
                draft = ""
                if self.engine is not None:
                    draft = self.engine.drafts.get(uid, "")
                if draft:
                    e.zh = draft
                    extra = "（模型草稿已填进译文列，双击补占位符即可保存）"
                self._update_row(e)
            self._append_log(f"失败 #{uid}: {err}{extra}")

        elif kind == "tr_progress":
            _, done, total = msg
            self.pbar.configure(maximum=max(1, total), value=done)
            self.lbl_tip.configure(text=f"{done}/{total}")
            self._update_stats()

        elif kind == "tr_done":
            st = msg[1]
            self.pbar.configure(value=st.total)
            self._reset_buttons()
            self._refresh_files()      # 刷新每个文件的待译条数
            self._update_stats()
            self.lbl_tip.configure(text="")
            self.log(
                f"翻译结束：成功 {st.done - st.failed} 条，失败 {st.failed} 条，"
                f"缓存命中 {st.cached} 条，跳过 {st.skipped} 条。"
            )
            if getattr(st, "relint", 0):
                self.log(f"其中 {st.relint} 条被判漏翻，已重译并通过复核。")
            if st.failed:
                self.log("失败条目可在「筛选 → 失败」中查看，双击可手工填写，或降低并发后重试。")

        elif kind == "pack_log":
            self._append_log(msg[1])

        elif kind == "pack_done":
            r = msg[1]
            self._finish_pack()
            self.log(
                f"整合模组已生成：{r.path}（{r.total_bytes / 1048576:.1f} MB，"
                f"{r.pbos} 个 pbo / 替换 {r.replaced + r.loose} 个文本）"
            )
            messagebox.showinfo(
                "打包完成",
                f"已生成汉化模组：\n{r.path}\n\n"
                f"{r.pbos} 个 pbo（其中 {r.translated_pbos} 个替换了文本），"
                f"共 {r.replaced + r.loose} 个本地化文件，"
                f"合计 {r.total_bytes / 1048576:.1f} MB。\n\n"
                "译文已同时写进 <Original> 和 <English>，"
                "所以不管游戏语言设成什么都显示中文，不用改语言设置。\n\n"
                "依赖关系没动：每个 pbo 的根 config 都与原模组逐字节一致，"
                "CfgPatches / requiredAddons 原样保留 —— "
                "它依赖的其它模组照常单独加载即可，本模组不含它们。\n\n"
                "接下来：\n"
                "1) 关掉游戏与启动器；\n"
                f"2) 启动器里「添加本地模组」，目录选上面这个 @ 文件夹本身"
                f"（不要再套一层同名文件夹）；\n"
                "3) **把原来的模组取消勾选**（两个都开会让它们的 addon 抢同一个 "
                "prefix，反而出错）；\n"
                "4) 进游戏验证文本。\n\n"
                "注意：整合模组里的 pbo 重新打过包，原来的 .bisign 签名已删除。"
                "单机与允许 unsigned 的服务器没问题；"
                "严格校验签名的多人服会拒载（这是无法绕开的限制）。",
                parent=self,
            )

        elif kind == "pack_error":
            self._finish_pack()
            self.log(f"打包失败：{msg[1]}")
            messagebox.showerror("打包失败", msg[1][:800], parent=self)

        elif kind.startswith("ws_"):
            self._handle_workshop(msg)

    def _finish_pack(self) -> None:
        self._packing = False
        try:
            self.pbar.stop()
            self.pbar.configure(mode="determinate", value=0)
            self.lbl_tip.configure(text="")
        except tk.TclError:
            pass
        self._update_actions()

    # ================================================================ 创意工坊消息
    def _handle_workshop(self, msg: tuple) -> None:
        kind = msg[0]
        if kind == "ws_progress":
            _, done, total, text = msg
            self.pbar.configure(mode="determinate", maximum=max(1, total), value=done)
            self.lbl_tip.configure(text=text)
        elif kind == "ws_done":
            _, results, hint = msg
            self.pbar.stop()
            self.pbar.configure(mode="determinate", value=0)
            self.lbl_tip.configure(text="")
            self._on_workshop_ready(results, hint)
        elif kind == "ws_error":
            self.pbar.stop()
            self.pbar.configure(mode="determinate", value=0)
            self.lbl_tip.configure(text="")
            self.btn_mod.configure(state="normal")
            self.log(f"解包失败：{msg[1]}")
            messagebox.showerror("解包失败", msg[1][:800])

    # ================================================================ 关闭
    def _on_close(self) -> None:
        if self.engine and self.engine.running:
            if not messagebox.askyesno("翻译进行中", "翻译尚未结束，确定退出吗？"):
                return
            self.engine.cancel()
        if any(f.dirty for f in self.files):
            r = messagebox.askyesnocancel("未保存", "有译文尚未写回文件，是否保存后退出？")
            if r is None:
                return
            if r:
                # quiet=True：用户已经在上面确认过了，不再弹第二次「确认写回」；
                # 写回失败时也不能默默退出，必须再问一次。
                if not self.save_back(quiet=True):
                    if not messagebox.askyesno(
                        "写回失败", "有译文未能写入文件，确定仍要退出吗？\n（建议选「否」，先在日志里查看原因）"
                    ):
                        return
        try:
            self.cfg.set("window", {
                "w": self.winfo_width(),
                "h": self.winfo_height(),
                "x": self.winfo_x(),
                "y": self.winfo_y(),
            })
            self.cfg.save()
            self.cache.save()
            self.save_glossary()
        finally:
            # 取消全部已登记的 after 回调（轮询、延迟扫描、分批插入表格等），
            # 避免窗口销毁后 Tk 报「invalid command name ...」
            for iid in list(getattr(self, "_after_ids", ())):
                try:
                    self.after_cancel(iid)
                except (tk.TclError, ValueError):
                    pass
            self.destroy()


# ==================================================================== 编辑对话框
class EditDialog(tk.Toplevel):
    def __init__(self, app: App, entry: Entry) -> None:
        super().__init__(app)
        self.app = app
        self.entry = entry
        self.title(f"编辑译文 — {entry.key or '(无 ID)'}")
        self.transient(app)
        self.resizable(True, True)
        self.minsize(760, 460)

        wrap = ttk.Frame(self, padding=12)
        wrap.pack(fill="both", expand=True)

        # 按钮先占住底部：之前固定 760x420，内容一多按钮就被压成几个像素，
        # 看起来像"没有保存功能"
        btns = ttk.Frame(wrap)
        btns.pack(side="bottom", fill="x", pady=(10, 0))
        ttk.Button(btns, text="保存", command=self._save).pack(side="right")
        ttk.Button(btns, text="取消", command=self.destroy).pack(side="right", padx=6)
        ttk.Button(btns, text="清空", command=lambda: (self.zh.delete("1.0", "end"))).pack(side="left")
        ttk.Label(
            wrap,
            text="保存只改内存，回主界面点「保存写回」才会写入文件（Ctrl+Enter 也能保存）",
            style="Muted.TLabel",
        ).pack(side="bottom", fill="x", pady=(0, 2))

        if entry.error:
            tk.Label(
                wrap,
                text=f"上次自动翻译失败：{entry.error}\n"
                     "照着原文把占位符（%1、<br/>、[F3] 这类）补回去就能保存。",
                fg="#a8392b", bg="#fdf0ee", anchor="w", justify="left",
                padx=8, pady=6, font=FONT, wraplength=700,
            ).pack(fill="x", pady=(0, 8))
        elif entry.note:
            tk.Label(
                wrap,
                text=f"程序复核时标了这一条：{entry.note}\n"
                     "对照原文改一下，点「保存」即可。",
                fg="#8a5a00", bg="#fff8e6", anchor="w", justify="left",
                padx=8, pady=6, font=FONT, wraplength=700,
            ).pack(fill="x", pady=(0, 8))

        ttk.Label(wrap, text="原文", font=FONT_BOLD).pack(anchor="w")
        src = tk.Text(wrap, height=5, wrap="word", font=FONT, bg="#f7f8fa", relief="flat")
        src.pack(fill="x", pady=(4, 10))
        src.insert("1.0", entry.src)
        src.configure(state="disabled")

        ttk.Label(wrap, text="中文译文（可编辑）", font=FONT_BOLD).pack(anchor="w")
        self.zh = tk.Text(wrap, height=8, wrap="word", font=FONT, relief="solid", borderwidth=1)
        self.zh.pack(fill="both", expand=True, pady=(4, 10))
        self.zh.insert("1.0", entry.zh)

        self.zh.focus_set()
        self.bind("<Escape>", lambda _e: self.destroy())
        self.bind("<Control-Return>", lambda _e: self._save())

        # 尺寸按内容自适应，并留出屏幕边距
        self.update_idletasks()
        w = max(780, min(self.winfo_reqwidth(), self.winfo_screenwidth() - 80))
        h = max(470, min(self.winfo_reqheight(), self.winfo_screenheight() - 120))
        self.geometry(f"{w}x{h}")
        center_on(app, self, w, h)
        self.grab_set()

    def _save(self) -> None:
        text = self.zh.get("1.0", "end").strip()
        e = self.entry
        e.zh = text
        e.state = "translated" if text else "new"
        e.error = ""
        e.note = ""
        e.file.set_translation(e, text)
        self.app._update_row(e)
        self.app._update_stats()
        self.app.log(f"手工修改：{e.key} → {text[:40]}")
        self.destroy()


# ==================================================================== 文件选择
class FilePickerDialog(tk.Toplevel):
    """在当前模组工作目录里挑一个 stringtable 文件来翻译（单个文件）。

    翻译按文件进行：选中哪个文件，主界面就只显示、只翻译那个文件的词条，
    避免一次把整个模组的几千条全塞给模型，也方便一条一条校对。
    """

    def __init__(self, app: App) -> None:
        super().__init__(app)
        self.app = app
        self.title("选择要翻译的文件")
        self.transient(app)
        self.minsize(800, 480)

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)

        root_label = str(app.active_root) if app.active_root else str(app.work_root)
        ttk.Label(
            body, text=f"工作目录：{root_label}", style="Muted.TLabel"
        ).pack(anchor="w")
        ttk.Label(
            body,
            text="每次翻译一个文件。双击行＝选中并开始翻译；也可以先选中、改完筛选再回主界面点「开始翻译」。",
            style="Muted.TLabel", wraplength=760, justify="left",
        ).pack(anchor="w", pady=(2, 8))

        table = ttk.Frame(body)
        table.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(
            table, columns=("file", "keys", "pending", "done", "from"),
            show="headings", selectmode="browse",
        )
        for col, text, width, anchor in (
            ("file", "文件（相对工作目录）", 420, "w"),
            ("keys", "词条", 60, "center"),
            ("pending", "待译", 60, "center"),
            ("done", "已有中文", 80, "center"),
            ("from", "来源 PBO", 170, "w"),
        ):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor=anchor, stretch=(col in ("file", "from")))
        sb = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("current", background="#eaf1fe")
        self.tree.bind("<Double-1>", lambda _e: self._pick(translate=True))

        total_keys = sum(len(f.entries) for f in app.file_choices)
        total_pending = sum(app._pending_of(f) for f in app.file_choices)
        self.lbl_info = ttk.Label(
            body,
            text=f"共 {len(app.file_choices)} 个文件，{total_keys} 条词条，待译 {total_pending} 条",
            style="Muted.TLabel",
        )
        self.lbl_info.pack(anchor="w", pady=(8, 0))

        foot = ttk.Frame(body)
        foot.pack(fill="x", pady=(10, 0))
        ttk.Button(foot, text="取消", command=self.destroy, width=8).pack(side="right")
        ttk.Button(
            foot, text="选中并翻译", command=lambda: self._pick(True),
            style="Accent.TButton", width=12,
        ).pack(side="right", padx=6)
        ttk.Button(foot, text="只切换（不翻译）", command=lambda: self._pick(False), width=16).pack(
            side="right", padx=6
        )

        self._fill()
        center_on(app, self, 880, 540)
        self.grab_set()

    def _fill(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for i, f in enumerate(self.app.file_choices):
            origin = getattr(f, "origin", None) or {}
            pbo = Path(origin.get("pbo", "")).name if origin else ""
            tags = ("current",) if f is self.app.active_file else ()
            self.tree.insert(
                "", "end", iid=f"f{i}",
                values=(
                    self.app._rel_path(f),
                    len(f.entries),
                    self.app._pending_of(f),
                    sum(1 for e in f.entries if e.state == "done"),
                    pbo,
                ),
                tags=tags,
            )
        if self.app.active_file is not None:
            for i, f in enumerate(self.app.file_choices):
                if f is self.app.active_file:
                    self.tree.selection_set(f"f{i}")
                    self.tree.focus(f"f{i}")
                    self.tree.see(f"f{i}")
                    break

    def _pick(self, translate: bool) -> None:
        if self.app.engine and self.app.engine.running:
            messagebox.showinfo("翻译进行中", "请等当前翻译结束后再切换文件。", parent=self)
            return
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("提示", "先点一行选中一个文件。", parent=self)
            return
        try:
            idx = int(sel[0][1:])
        except ValueError:
            return
        if not (0 <= idx < len(self.app.file_choices)):
            return
        self.app.active_file = self.app.file_choices[idx]
        self.app.cfg.set("last_file", self.app._rel_path(self.app.active_file))
        self.app.cfg.save()
        self.app.refill_tree()
        self.app._update_stats()
        self.app.log(f"当前文件：{self.app._rel_path(self.app.active_file)}")
        self.destroy()
        if translate:
            self.app.start_translate()


# ==================================================================== 工作区模组列表
class WorkspaceDialog(tk.Toplevel):
    """列出工作区里所有已保存的模组，双击或点按钮即可切换当前模组。

    列表同时给出模组名称与 ID 编码；刚复制进来还没解包的也照样在列表里，
    不会因为又导入了一个新模组就被挤掉。
    """

    def __init__(self, app: App) -> None:
        super().__init__(app)
        self.app = app
        self._rows: dict[str, Path] = {}
        self.title("工作区模组列表")
        self.transient(app)
        self.minsize(880, 440)

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)

        top = ttk.Frame(body)
        top.pack(fill="x")
        ttk.Label(top, text="工作区", style="Muted.TLabel").pack(side="left")
        ttk.Label(top, text=_short_path(app.work_root, 60), style="Muted.TLabel").pack(
            side="left", padx=6
        )
        ttk.Button(top, text="刷新", command=self._reload, width=8).pack(side="right")

        table = ttk.Frame(body)
        table.pack(fill="both", expand=True, pady=(8, 6))
        self.tree = ttk.Treeview(
            table,
            columns=("name", "id", "state", "text", "size", "time"),
            show="headings", selectmode="browse",
        )
        for col, text, width, anchor in (
            ("name", "模组名称", 300, "w"),
            ("id", "ID 编码", 160, "w"),
            ("state", "状态", 120, "center"),
            ("text", "文本文件", 80, "e"),
            ("size", "大小", 90, "e"),
            ("time", "放入 / 解包时间", 150, "w"),
        ):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor=anchor, stretch=(col == "name"))
        sb = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("current", font=FONT_BOLD, foreground="#0b57d0")
        self.tree.tag_configure("dim", foreground="#a8adb5")
        self.tree.bind("<Double-1>", lambda _e: self._switch())
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        ttk.Label(
            body,
            text="双击一行即可切换过去；「待解包」的模组切过去后点主界面的「解包文本」。"
                 "列表里始终保留工作区中所有已放入的模组，不需要重新选择。",
            style="Muted.TLabel", wraplength=850, justify="left",
        ).pack(anchor="w", pady=(0, 6))

        foot = ttk.Frame(body)
        foot.pack(fill="x")
        self.lbl_status = ttk.Label(foot, text="", style="Muted.TLabel")
        self.lbl_status.pack(side="left")
        ttk.Button(foot, text="关闭", command=self._close, width=8).pack(side="right")
        self.btn_switch = ttk.Button(
            foot, text="切换到此模组", command=self._switch,
            style="Accent.TButton", width=13, state="disabled",
        )
        self.btn_switch.pack(side="right", padx=6)
        ttk.Button(foot, text="打开所在文件夹", command=self._open_folder, width=14).pack(
            side="right", padx=6
        )

        self.protocol("WM_DELETE_WINDOW", self._close)
        self._reload()
        center_on(app, self, 940, 520)
        self.grab_set()

    def _reload(self) -> None:
        # 先同步主界面的全量列表，外部手动打开的目录也能一起显示
        self.app._refresh_mod_roots()
        self.tree.delete(*self.tree.get_children())
        self._rows.clear()

        rows: list[tuple[str, str, str, str, str, str, Path, tuple]] = []
        for info in wsmod.list_workspace_mods(self.app.work_root):
            current = _same_path(info.path, self.app.active_root)
            rows.append((
                info.display_name, info.id_text,
                f"● 当前·{info.state_text}" if current else info.state_text,
                str(info.text_files) if info.text_ready else "—",
                info.size_text, info.time_text,
                info.path, ("current",) if current else (),
            ))
        # 会话里手动打开的、不在工作区内的普通目录
        for p in self.app.mod_roots:
            if _is_under(p, self.app.work_root):
                continue
            current = _same_path(p, self.app.active_root)
            rows.append((
                Path(p).name, "本地目录", "● 当前·外部目录" if current else "外部目录",
                "—", "—", "—", Path(p), ("current",) if current else (),
            ))

        for i, (name, mid, state, text, size, tm, path, tags) in enumerate(rows):
            iid = f"m{i}"
            self._rows[iid] = path
            self.tree.insert("", "end", iid=iid,
                             values=(name, mid, state, text, size, tm), tags=tags)

        self.lbl_status.configure(
            text=f"共 {len(rows)} 个模组；当前："
                 + (self.app._mod_label(self.app.active_root) if self.app.active_root else "未载入")
        )
        self._on_select()

    def _selected_path(self) -> Path | None:
        sel = self.tree.selection()
        if not sel:
            return None
        return self._rows.get(sel[0])

    def _on_select(self, _event=None) -> None:
        self.btn_switch.configure(
            state="normal" if self._selected_path() is not None else "disabled"
        )

    def _switch(self) -> None:
        target = self._selected_path()
        if target is None:
            messagebox.showinfo("提示", "先在列表里点选一个模组。", parent=self)
            return
        if self.app._activate_mod(target, allow_same=True):
            self._close()

    def _open_folder(self) -> None:
        target = self._selected_path()
        if target is None:
            messagebox.showinfo("提示", "先在列表里点选一个模组。", parent=self)
            return
        if not Path(target).is_dir():
            messagebox.showerror("打开失败", f"目录不存在：\n{target}", parent=self)
            return
        try:
            if sys.platform == "win32":
                os.startfile(str(target))  # noqa: S606
            else:
                import subprocess

                subprocess.Popen(["xdg-open", str(target)])
        except Exception as exc:
            messagebox.showerror("打开失败", f"{target}\n{exc}", parent=self)

    def _close(self) -> None:
        self.grab_release()
        self.destroy()


# ==================================================================== 创意工坊
class WorkshopDialog(tk.Toplevel):
    """列出 Steam 创意工坊里的 Arma 3 模组，选中一个复制进工作区。"""

    def __init__(self, app: App) -> None:
        super().__init__(app)
        self.app = app
        self.q: "queue.Queue[tuple]" = queue.Queue()
        self.mods: list[wsmod.WorkshopMod] = []
        self.busy = False
        self._cancel = threading.Event()

        self.title("创意工坊模组（Steam / Arma 3）")
        self.transient(app)
        self.minsize(900, 560)

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)

        top = ttk.Frame(body)
        top.pack(fill="x")
        ttk.Label(top, text="搜索").pack(side="left")
        self.var_search = tk.StringVar()
        ttk.Entry(top, textvariable=self.var_search, width=26).pack(side="left", padx=6)
        self.var_search.trace_add("write", lambda *_: self._refill())
        ttk.Button(top, text="重新扫描", command=self._reload, width=9).pack(side="left", padx=(0, 6))
        self.var_invalid = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            top, text="显示无效条目", variable=self.var_invalid, command=self._refill
        ).pack(side="left", padx=(2, 0))
        self.lbl_info = ttk.Label(top, text="正在查找 Steam 库…", style="Muted.TLabel")
        self.lbl_info.pack(side="right")

        table = ttk.Frame(body)
        table.pack(fill="both", expand=True, pady=(8, 6))
        self.tree = ttk.Treeview(
            table, columns=("name", "text", "pbo", "size", "id"),
            show="headings", selectmode="browse",
        )
        for col, text, width, anchor in (
            ("name", "模组名称", 420, "w"),
            ("text", "可翻译内容", 150, "w"),
            ("pbo", "PBO", 52, "center"),
            ("size", "大小", 84, "e"),
            ("id", "创意工坊 ID", 110, "w"),
        ):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor=anchor, stretch=(col == "name"))
        sb = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("dim", foreground="#a8adb5")
        self.tree.bind("<<TreeviewSelect>>", self._on_select_row)
        self.tree.bind("<Double-1>", self._on_double_click)

        hint = ttk.Label(
            body,
            text="点一行选中要汉化的模组，再点「放入工作区」。"
                 "这一步只把模组文件夹复制进工作区，不解包、不翻译；"
                 "复制完可以在主界面点「解包文本」继续。",
            style="Muted.TLabel", wraplength=840, justify="left",
        )
        hint.pack(anchor="w", pady=(0, 6))

        foot = ttk.Frame(body)
        foot.pack(fill="x")
        self.pbar = ttk.Progressbar(foot, mode="determinate", length=200, maximum=100)
        self.pbar.pack(side="left")
        self.lbl_status = ttk.Label(foot, text="", style="Muted.TLabel")
        self.lbl_status.pack(side="left", padx=10)

        ttk.Button(foot, text="取消", command=self._close, width=8).pack(side="right")
        self.btn_go = ttk.Button(
            foot, text="放入工作区", command=self._start,
            style="Accent.TButton", width=13,
        )
        self.btn_go.pack(side="right", padx=6)

        self.protocol("WM_DELETE_WINDOW", self._close)
        self._reload()
        self._pump_id = self.after(120, self._pump)
        center_on(app, self, 940, 620)
        self.grab_set()

    # ---------- 列表 ----------
    def _reload(self) -> None:
        if self.busy:
            return
        self._cancel.set()
        self._cancel = threading.Event()
        self.lbl_info.configure(text="正在查找 Steam 库…")
        self.tree.delete(*self.tree.get_children())
        self.mods = []
        threading.Thread(target=self._load_worker, daemon=True).start()

    def _load_worker(self) -> None:
        try:
            dirs = wsmod.workshop_dirs()
            if not dirs:
                self.q.put(("list", [], "没有找到创意工坊目录。请确认 Steam 已安装 Arma 3 且订阅过模组。"))
                return
            mods = wsmod.list_mods(
                dirs, on_progress=lambda i, n: self.q.put(("load", i, n))
            )
            self.q.put(("list", mods, ""))
        except Exception:
            self.q.put(("list", [], traceback.format_exc(limit=2)))

    def _probe_worker(self, mods: list) -> None:
        """后台探测每个模组有几个可翻译的 stringtable.xml。"""
        for i, mod in enumerate(mods, 1):
            if self._cancel.is_set():
                return
            self.q.put(("probing", mod.appid, i, len(mods)))
            try:
                wsmod.probe_mod_texts(mod, should_cancel=self._cancel.is_set)
            except Exception as exc:
                mod.probe_error = str(exc)
            self.q.put(("probe", mod.appid))
        self.q.put(("probed",))
        self.q.put(("refill",))

    def _row_values(self, m) -> tuple:
        return (m.display_name, m.text_summary, m.pbo_count, m.size_text, m.appid)

    def _visible(self) -> list:
        needle = self.var_search.get().strip().lower()
        show_invalid = bool(self.var_invalid.get())
        out = []
        for m in self.mods:
            if m.stub and not show_invalid:
                continue
            if needle and needle not in m.display_name.lower() and needle not in m.appid:
                continue
            out.append(m)
        return out

    def _refill(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for m in self._visible():
            self.tree.insert(
                "", "end", iid=f"m{m.appid}",
                values=self._row_values(m),
                tags=() if m.selectable else ("dim",),
            )
        self._update_info()

    def _update_info(self) -> None:
        usable = sum(1 for m in self.mods if m.selectable)
        probing = sum(1 for m in self.mods if not m.probed and not m.stub)
        hidden = sum(1 for m in self.mods if m.stub) if not self.var_invalid.get() else 0
        text = f"共 {len(self.mods)} 个模组，{usable} 个可汉化"
        if hidden:
            text += f"，{hidden} 个内容缺失已隐藏"
        if probing:
            text += f"（正在检测 {probing} 个…）"
        self.lbl_info.configure(text=text)

    def _mod_by_iid(self, iid: str):
        if not iid.startswith("m"):
            return None
        return next((m for m in self.mods if f"m{m.appid}" == iid), None)

    def _on_select_row(self, _event=None) -> None:
        if self.busy:
            return
        mod = self._mod_by_iid(self.tree.focus())
        if mod is None:
            return
        if not mod.selectable:
            self.lbl_status.configure(text=mod.status_reason)
        else:
            self.lbl_status.configure(text=f"已选中：{mod.display_name}")

    def _on_double_click(self, event) -> None:
        """双击 = 选中并直接放入工作区。"""
        if self.busy:
            return
        mod = self._mod_by_iid(self.tree.identify_row(event.y))
        if mod is None:
            return
        if not mod.selectable:
            self.lbl_status.configure(text=mod.status_reason)
            return
        self.tree.selection_set(f"m{mod.appid}")
        self.tree.focus(f"m{mod.appid}")
        self._start()

    # ---------- 复制到工作区 ----------
    def _start(self) -> None:
        if self.busy:
            return
        mod = self._mod_by_iid(self.tree.focus())
        if mod is None:
            messagebox.showinfo("提示", "先点一行选中要汉化的模组。", parent=self)
            return
        if not mod.selectable:
            messagebox.showinfo("这个模组不能汉化", mod.status_reason, parent=self)
            return
        self.busy = True
        self.btn_go.configure(state="disabled")
        self.lbl_status.configure(text=f"正在复制 {mod.display_name} …")
        self.pbar.configure(maximum=100, value=0)
        threading.Thread(target=self._stage_worker, args=(mod,), daemon=True).start()

    def _stage_worker(self, mod) -> None:
        try:
            self.q.put(("log", f"复制 {mod.display_name} 到工作区…"))
            st = wsmod.stage_mod(
                mod,
                self.app.work_root,
                on_log=lambda m: self.q.put(("log", m)),
                on_progress=lambda done, total, _fn: self.q.put(("stage", done, total)),
                should_cancel=self._cancel.is_set,
            )
            self.q.put(("done", st))
        except Exception:
            self.q.put(("error", traceback.format_exc()))

    # ---------- 消息泵 ----------
    def _pump(self) -> None:
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "load":
                    self.lbl_info.configure(text=f"正在读取模组信息 {msg[1]}/{msg[2]}…")
                elif kind == "list":
                    mods, err = msg[1], msg[2]
                    self.mods = mods
                    self._refill()
                    if err:
                        self.lbl_status.configure(text=err)
                    elif not mods:
                        self.lbl_status.configure(text="没有找到创意工坊模组")
                    elif mods:
                        self.lbl_status.configure(text="正在检测每个模组的可翻译内容…")
                        threading.Thread(
                            target=self._probe_worker, args=(mods,), daemon=True
                        ).start()
                elif kind == "probing":
                    self.lbl_status.configure(text=f"检测可翻译内容 {msg[2]}/{msg[3]}…")
                elif kind == "probe":
                    mod = next((m for m in self.mods if m.appid == msg[1]), None)
                    if mod is not None and self.tree.exists(f"m{mod.appid}"):
                        self.tree.item(f"m{mod.appid}", values=self._row_values(mod),
                                       tags=() if mod.selectable else ("dim",))
                        if mod.probe_error:
                            self.app.log(f"{mod.display_name}：{mod.probe_error}")
                elif kind == "probed":
                    self.lbl_status.configure(
                        text="检测完成：点一行选中模组，再点「放入工作区」"
                    )
                elif kind == "refill":
                    self._refill()
                elif kind == "log":
                    self.app.log(msg[1])
                elif kind == "stage":
                    _, done, total = msg
                    pct = int(done * 100 / total) if total else 0
                    self.pbar.configure(value=pct)
                    self.lbl_status.configure(text=f"复制中 {done}/{total} 个文件…")
                elif kind == "done":
                    st = msg[1]
                    self.busy = False
                    self.btn_go.configure(state="normal")
                    self.pbar.configure(value=100)
                    if not getattr(st, "ok", False):
                        self.lbl_status.configure(text="复制失败，详见日志")
                        messagebox.showerror(
                            "复制失败",
                            "工作区里没有生成模组副本。\n请检查磁盘空间后重试。",
                            parent=self,
                        )
                        continue
                    self.lbl_status.configure(
                        text=f"完成：{st.files} 个文件，{st.size_text}"
                    )
                    self.app.q.put(("staged_one", st, "创意工坊"))
                    self.destroy()
                elif kind == "error":
                    self.busy = False
                    self.btn_go.configure(state="normal")
                    self.app.log(f"创意工坊复制异常：{msg[1]}")
                    messagebox.showerror("复制失败", msg[1][:800], parent=self)
        except queue.Empty:
            pass
        except Exception:
            # 任何一条消息处理失败都必须继续排下一轮，否则 busy 会永久卡住
            self.app.log(f"创意工坊界面处理异常：{traceback.format_exc(limit=2)}")
        try:
            if self.winfo_exists():
                self._pump_id = self.after(120, self._pump)
        except tk.TclError:
            pass

    def _close(self) -> None:
        if self.busy and not messagebox.askyesno("仍在解包", "正在解包，确定关闭窗口？", parent=self):
            return
        self._cancel.set()
        try:
            self.after_cancel(self._pump_id)
        except Exception:
            pass
        self.destroy()


# ==================================================================== 软件设置
class AppSettingsDialog(tk.Toplevel):
    """软件设置：工作区、解包方式、启动行为、打包输出、维护。"""

    def __init__(self, app: App) -> None:
        super().__init__(app)
        self.app = app
        self.cfg = app.cfg
        self.title("软件设置")
        self.transient(app)
        self.resizable(True, False)

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)

        # ---------- 工作区 ----------
        ttk.Label(body, text="工作区", font=FONT_BOLD).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 4)
        )
        ttk.Label(body, text="目录", style="Muted.TLabel").grid(
            row=1, column=0, sticky="w", pady=4
        )
        self.var_work = tk.StringVar(value=str(app.work_root))
        ttk.Entry(body, textvariable=self.var_work, width=56).grid(
            row=1, column=1, sticky="we", padx=8, pady=4
        )
        wbox = ttk.Frame(body)
        wbox.grid(row=1, column=2, sticky="e")
        ttk.Button(wbox, text="浏览…", command=self._pick_work, width=7).pack(side="left")
        ttk.Button(
            wbox, text="打开", width=6,
            command=lambda: self._open(self.var_work.get()),
        ).pack(side="left", padx=(4, 0))
        ttk.Label(
            body,
            text="模组会先完整复制到这里再解包。改到其他盘可以避免占满系统盘。",
            style="Muted.TLabel",
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(0, 12))

        # ---------- 解包 ----------
        ttk.Label(body, text="解包", font=FONT_BOLD).grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(0, 4)
        )
        self.var_mode = tk.StringVar(
            value="full" if str(self.cfg.get("unpack_mode", "text")) == "full" else "text"
        )
        ttk.Radiobutton(
            body, text="只提取文本（快，推荐）", value="text", variable=self.var_mode
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Radiobutton(
            body, text="完整解包（含贴图、脚本等全部资源，占空间）",
            value="full", variable=self.var_mode,
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Label(
            body,
            text="翻译只需要文本。只有想手工改其他资源时才选完整解包。",
            style="Muted.TLabel",
        ).grid(row=6, column=0, columnspan=3, sticky="w", pady=(0, 10))

        # ---------- 启动 ----------
        self.var_restore = tk.BooleanVar(value=bool(self.cfg.get("auto_restore", True)))
        ttk.Checkbutton(
            body, text="启动时自动恢复上次的模组", variable=self.var_restore
        ).grid(row=7, column=0, columnspan=3, sticky="w", pady=(0, 12))

        # ---------- 打包输出 ----------
        ttk.Label(body, text="打包输出", font=FONT_BOLD).grid(
            row=8, column=0, columnspan=3, sticky="w", pady=(0, 4)
        )
        ttk.Label(body, text="默认目录", style="Muted.TLabel").grid(
            row=9, column=0, sticky="w", pady=4
        )
        self.var_out = tk.StringVar(value=str(self.cfg.get("pack_out") or ""))
        ttk.Entry(body, textvariable=self.var_out, width=56).grid(
            row=9, column=1, sticky="we", padx=8, pady=4
        )
        obox = ttk.Frame(body)
        obox.grid(row=9, column=2, sticky="e")
        ttk.Button(obox, text="浏览…", command=self._pick_out, width=7).pack(side="left")
        ttk.Button(
            obox, text="清空", command=lambda: self.var_out.set(""), width=6
        ).pack(side="left", padx=(4, 0))
        ttk.Label(
            body, text="作为打包时的默认起始目录；每次打包仍会让你确认输出位置。",
            style="Muted.TLabel"
        ).grid(row=10, column=0, columnspan=3, sticky="w", pady=(0, 12))

        # ---------- 维护 ----------
        ttk.Label(body, text="维护", font=FONT_BOLD).grid(
            row=11, column=0, columnspan=3, sticky="w", pady=(0, 4)
        )
        mbox = ttk.Frame(body)
        mbox.grid(row=12, column=0, columnspan=3, sticky="w")
        ttk.Button(
            mbox, text="打开配置目录", command=self._open_cfg_dir, width=13
        ).pack(side="left")
        ttk.Button(mbox, text="打开日志", command=self._open_log, width=9).pack(
            side="left", padx=6
        )
        ttk.Button(
            mbox, text="清空翻译缓存", command=self._clear_cache, width=13
        ).pack(side="left")
        self.lbl_msg = ttk.Label(body, text="", style="Muted.TLabel")
        self.lbl_msg.grid(row=13, column=0, columnspan=3, sticky="w", pady=(8, 0))

        # ---------- 底部 ----------
        foot = ttk.Frame(body)
        foot.grid(row=14, column=0, columnspan=3, sticky="ew", pady=(14, 0))
        ttk.Label(foot, text=f"版本 {APP_VERSION}", style="Muted.TLabel").pack(side="left")
        ttk.Button(
            foot, text="保存", command=self._save, style="Accent.TButton", width=8
        ).pack(side="right")
        ttk.Button(foot, text="取消", command=self.destroy, width=8).pack(
            side="right", padx=6
        )

        self.protocol("WM_DELETE_WINDOW", self.destroy)
        center_on(app, self, 680, 590)
        self.grab_set()

    # ---------- 选择 / 打开 ----------
    def _pick_work(self) -> None:
        d = filedialog.askdirectory(
            title="选择工作区目录", initialdir=self.var_work.get() or None
        )
        if d:
            self.var_work.set(d)

    def _pick_out(self) -> None:
        d = filedialog.askdirectory(
            title="选择打包输出目录", initialdir=self.var_out.get() or None
        )
        if d:
            self.var_out.set(d)

    def _open(self, path: str) -> None:
        raw = (path or "").strip()
        p = Path(raw).expanduser() if raw else self.app.work_root
        try:
            p.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(p))  # noqa: S606
            else:
                import subprocess

                subprocess.Popen(["xdg-open", str(p)])
        except Exception as exc:
            messagebox.showerror("打开失败", f"{p}\n{exc}", parent=self)

    def _open_cfg_dir(self) -> None:
        self._open(str(data_file("config.json").parent))

    def _open_log(self) -> None:
        p = log_file()
        if not p.is_file():
            self.lbl_msg.configure(text="还没有生成日志（程序正常运行时也可能没有）")
            return
        try:
            if sys.platform == "win32":
                os.startfile(str(p))  # noqa: S606
            else:
                self._open(str(p.parent))
        except Exception as exc:
            messagebox.showerror("打开失败", f"{p}\n{exc}", parent=self)

    def _clear_cache(self) -> None:
        if not messagebox.askyesno(
            "清空翻译缓存",
            "缓存记录的是「原文 → 译文」的历史结果。\n"
            "清空后同样的句子会重新调用模型翻译（会再消耗额度）。\n\n"
            "不影响已经写回文件的译文。确定清空吗？",
            parent=self,
        ):
            return
        try:
            p = data_file("cache.json")
            if p.is_file():
                p.unlink()
            self.app.cache = TranslationCache()
            self.lbl_msg.configure(text="翻译缓存已清空")
        except Exception as exc:
            messagebox.showerror("清空失败", str(exc), parent=self)

    # ---------- 保存 ----------
    def _save(self) -> None:
        work = self.var_work.get().strip()
        if work:
            try:
                Path(work).expanduser().mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                messagebox.showerror("工作区不可用", f"{work}\n{exc}", parent=self)
                return

        self.cfg.set("work_root", work)
        self.cfg.set("unpack_mode", self.var_mode.get())
        self.cfg.set("auto_restore", bool(self.var_restore.get()))
        self.cfg.set("pack_out", self.var_out.get().strip())

        new_work = self.app._resolve_work_root()
        changing = str(new_work) != str(self.app.work_root)
        if changing and (
            self.app.scanning
            or self.app._packing
            or (self.app.engine and self.app.engine.running)
        ):
            messagebox.showwarning(
                "任务进行中",
                "扫描 / 翻译 / 打包还没结束，此时切换工作区会丢掉结果。\n"
                "请等当前任务结束后再改。",
                parent=self,
            )
            return
        if not self.cfg.save():
            if not messagebox.askyesno(
                "配置保存失败",
                "设置没能写入配置文件（磁盘满或目录只读）。\n"
                "继续的话本次改动只在当前会话有效，重启后会丢失。仍要继续吗？",
                parent=self,
            ):
                return

        if changing:
            self.app.work_root = new_work
            self.app.log(f"工作区已切换到：{new_work}")
            # 旧工作区里的一切状态都要清干净，不能只清 files/entries，
            # 否则残留的 active_file / file_choices / scan_roots 会让按钮
            # 在空界面上仍然可点，且旧扫描结果会被当成新工作区的数据。
            self.app.active_root = None
            self.app.staged = None
            self.app.files = []
            self.app.entries = []
            self.app.active_file = None
            self.app.file_choices = []
            self.app.origins = {}
            self.app.scan_roots = []
            self.app.scanning = False
            self.app._scan_cancel.set()
            self.app.text_ready = False
            self.app.workshop_count = 0
            self.app.current_mods = []
            self.app.cb_file.configure(values=[])
            self.app.var_file.set("")
            self.app.lbl_dir.configure(text="尚未选择模组")
            self.app.refill_tree()
            self.app._update_stats()
            self.app.cfg.set("last_roots", [])
            self.app.cfg.set("last_active_root", "")
            self.app.cfg.set("last_mods", [])
            self.app.cfg.save()
            # 新工作区里已有的模组照样列出来，不必重新导入
            self.app._refresh_mod_roots()
            self.app._update_actions()
            messagebox.showinfo(
                "工作区已更改",
                "工作区目录已切换。\n\n"
                "新工作区里已有的模组会列在「模组列表…」里，可直接选择；"
                "也可以点「选择模组」导入新的。",
                parent=self.app,
            )
        else:
            self.app._update_actions()
        self.destroy()


# ==================================================================== 设置对话框
class SettingsDialog(tk.Toplevel):
    def __init__(self, app: App) -> None:
        super().__init__(app)
        self.app = app
        self.cfg = app.cfg
        self.title("翻译设置")
        self.transient(app)
        self.resizable(False, False)
        self.q: "queue.Queue[tuple]" = queue.Queue()
        self._testing = False

        self.var_kind = tk.StringVar()
        self.var_url = tk.StringVar()
        self.var_key = tk.StringVar()
        self.var_model = tk.StringVar()
        self.var_batch = tk.IntVar(value=safe_int(self.cfg.get("batch_size", 8), 8))
        self.var_conc = tk.IntVar(value=safe_int(self.cfg.get("concurrency", 1), 1))
        self.var_timeout = tk.IntVar(value=safe_int(self.cfg.get("timeout", 180), 180))
        self.var_temp = tk.StringVar(value=str(self.cfg.get("temperature", 0.3)))
        # 调用速率
        self.var_rpm = tk.IntVar(value=safe_int(self.cfg.get("rate_rpm", 15), 15))
        self.var_min_interval = tk.StringVar(
            value=str(self.cfg.get("rate_min_interval", 0.0) or 0.0)
        )
        self.var_retry = tk.IntVar(value=safe_int(self.cfg.get("retry_max", 3), 3))
        self.var_backoff = tk.StringVar(value=str(self.cfg.get("retry_backoff", 3.0)))
        self.var_profile = tk.StringVar()
        self.var_skip = tk.BooleanVar(value=bool(self.cfg.get("skip_existing", True)))
        self.var_backup = tk.BooleanVar(value=bool(self.cfg.get("backup", True)))

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)

        # 提供商
        row = 0
        ttk.Label(body, text="提供商", font=FONT_BOLD).grid(row=row, column=0, sticky="w", pady=(0, 4))
        labels = [self.cfg.provider_label(k) for k in PROVIDER_ORDER]
        self._kind_labels = dict(zip(labels, PROVIDER_ORDER))
        self.cb_kind = ttk.Combobox(body, values=labels, state="readonly", width=28)
        self.cb_kind.grid(row=row, column=1, sticky="w", pady=(0, 4))
        self.cb_kind.set(self.cfg.provider_label(self.cfg.provider_key))
        self.cb_kind.bind("<<ComboboxSelected>>", self._on_kind_change)

        row += 1
        ttk.Label(body, text="Base URL").grid(row=row, column=0, sticky="w", pady=3)
        ttk.Entry(body, textvariable=self.var_url, width=46).grid(row=row, column=1, columnspan=2, sticky="we", pady=3)

        row += 1
        ttk.Label(body, text="API Key").grid(row=row, column=0, sticky="w", pady=3)
        self.ent_key = ttk.Entry(body, textvariable=self.var_key, width=46, show="•")
        self.ent_key.grid(row=row, column=1, sticky="we", pady=3)
        self.var_show = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            body, text="显示", variable=self.var_show,
            command=lambda: self.ent_key.configure(show="" if self.var_show.get() else "•"),
        ).grid(row=row, column=2, sticky="w", padx=6)

        row += 1
        ttk.Label(body, text="模型").grid(row=row, column=0, sticky="w", pady=3)
        self.cb_model = ttk.Combobox(body, textvariable=self.var_model, width=36)
        self.cb_model.grid(row=row, column=1, sticky="we", pady=3)
        self.btn_fetch = ttk.Button(body, text="拉取列表", command=self._fetch_models, width=9)
        self.btn_fetch.grid(row=row, column=2, sticky="w", padx=6)

        row += 1
        ttk.Label(body, text="", style="Muted.TLabel").grid(row=row, column=0)
        self.lbl_hint = ttk.Label(body, text="", style="Muted.TLabel", wraplength=420, justify="left")
        self.lbl_hint.grid(row=row, column=1, columnspan=2, sticky="w")

        row += 1
        ttk.Separator(body, orient="horizontal").grid(
            row=row, column=0, columnspan=3, sticky="we", pady=10
        )

        row += 1
        grid = ttk.Frame(body)
        grid.grid(row=row, column=0, columnspan=3, sticky="we")
        ttk.Label(grid, text="每批条数").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Spinbox(grid, from_=1, to=60, increment=1, textvariable=self.var_batch, width=6).grid(row=0, column=1, sticky="w")
        ttk.Label(grid, text="并发").grid(row=0, column=2, sticky="w", padx=(18, 6))
        ttk.Spinbox(grid, from_=1, to=8, textvariable=self.var_conc, width=6).grid(row=0, column=3, sticky="w")
        ttk.Label(grid, text="超时(秒)").grid(row=0, column=4, sticky="w", padx=(18, 6))
        ttk.Spinbox(grid, from_=30, to=600, increment=30, textvariable=self.var_timeout, width=7).grid(row=0, column=5, sticky="w")
        ttk.Label(grid, text="温度").grid(row=0, column=6, sticky="w", padx=(18, 6))
        ttk.Entry(grid, textvariable=self.var_temp, width=6).grid(row=0, column=7, sticky="w")

        # ---------- 调用速率 ----------
        row += 1
        rate = ttk.Labelframe(body, text=" 调用速率（默认按免费额度保守限速）", padding=(10, 8))
        rate.grid(row=row, column=0, columnspan=3, sticky="we", pady=(12, 0))

        top = ttk.Frame(rate)
        top.pack(fill="x")
        ttk.Label(top, text="预设").pack(side="left")
        self._profile_labels = {v["label"]: k for k, v in RATE_PROFILES.items()}
        labels = [v["label"] for v in RATE_PROFILES.values()] + ["自定义"]
        self.cb_profile = ttk.Combobox(
            top, textvariable=self.var_profile, values=labels, state="readonly", width=22
        )
        self.cb_profile.pack(side="left", padx=(6, 14))
        self.cb_profile.bind("<<ComboboxSelected>>", self._on_profile_change)

        ttk.Label(top, text="每分钟请求").pack(side="left")
        ttk.Spinbox(
            top, from_=0, to=600, increment=5, textvariable=self.var_rpm, width=6,
            command=self._update_rate_hint,
        ).pack(side="left", padx=(6, 4))
        ttk.Label(top, text="次（0 = 不限速）").pack(side="left")
        self.lbl_rate = ttk.Label(top, text="", style="Muted.TLabel")
        self.lbl_rate.pack(side="left", padx=(10, 0))

        sub = ttk.Frame(rate)
        sub.pack(fill="x", pady=(8, 0))
        ttk.Label(sub, text="失败重试").pack(side="left")
        ttk.Spinbox(sub, from_=0, to=10, textvariable=self.var_retry, width=5).pack(side="left", padx=(6, 4))
        ttk.Label(sub, text="次").pack(side="left")
        ttk.Label(sub, text="退避基数").pack(side="left", padx=(18, 0))
        ttk.Spinbox(
            sub, from_=0.5, to=30, increment=0.5, textvariable=self.var_backoff, width=6
        ).pack(side="left", padx=(6, 4))
        ttk.Label(sub, text="秒（第 n 次重试等 基数×n）").pack(side="left")

        sub2 = ttk.Frame(rate)
        sub2.pack(fill="x", pady=(8, 0))
        ttk.Label(sub2, text="最小间隔").pack(side="left")
        ttk.Spinbox(
            sub2, from_=0, to=120, increment=0.5, textvariable=self.var_min_interval, width=6,
            command=self._update_rate_hint,
        ).pack(side="left", padx=(6, 4))
        ttk.Label(sub2, text="秒（0 = 只按每分钟请求自动换算；填了就取两者较大值）").pack(side="left")

        self.lbl_profile_note = ttk.Label(
            rate, text="", style="Muted.TLabel", wraplength=580, justify="left"
        )
        self.lbl_profile_note.pack(anchor="w", pady=(6, 0))

        row += 1
        opts = ttk.Frame(body)
        opts.grid(row=row, column=0, columnspan=3, sticky="we", pady=(10, 0))
        ttk.Checkbutton(
            opts, text="跳过已有译文（漏翻的仍会重译）", variable=self.var_skip
        ).pack(side="left")
        ttk.Checkbutton(opts, text="写回前备份 .bak", variable=self.var_backup).pack(side="left", padx=16)

        # ---------- 附加翻译要求 ----------
        row += 1
        ttk.Separator(body, orient="horizontal").grid(
            row=row, column=0, columnspan=3, sticky="we", pady=(12, 8)
        )

        row += 1
        head = ttk.Frame(body)
        head.grid(row=row, column=0, columnspan=3, sticky="we")
        ttk.Label(head, text="附加翻译要求", font=FONT_BOLD).pack(side="left")
        ttk.Label(
            head, text="（可留空；与内置规则冲突时以这里为准）", style="Muted.TLabel"
        ).pack(side="left", padx=(6, 0))
        ttk.Button(head, text="查看内置规则", command=self._show_builtin_rules, width=12).pack(side="right")
        ttk.Button(
            head, text="清空", width=6,
            command=lambda: self.txt_rules.delete("1.0", "end"),
        ).pack(side="right", padx=6)

        row += 1
        box = ttk.Frame(body)
        box.grid(row=row, column=0, columnspan=3, sticky="we", pady=(4, 0))
        self.txt_rules = tk.Text(
            box, height=6, width=62, wrap="word", font=FONT_SM,
            relief="solid", borderwidth=1, undo=True,
        )
        self.txt_rules.pack(side="left", fill="both", expand=True)
        sb_rules = ttk.Scrollbar(box, orient="vertical", command=self.txt_rules.yview)
        self.txt_rules.configure(yscrollcommand=sb_rules.set)
        sb_rules.pack(side="right", fill="y")
        self.txt_rules.insert("1.0", str(self.cfg.get("extra_rules", "") or ""))

        row += 1
        ttk.Label(
            body,
            text="内置规则已覆盖：不译代码/脚本/类名/标识符/占位符、编制与军衔译法、缩写约定、长度与标点限制。\n"
                 "这里只写想额外强调的，例如「Squad 一律译作小队」「所有英文缩写首次出现时用括号注明中文」。",
            style="Muted.TLabel", wraplength=580, justify="left",
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(4, 0))

        row += 1
        self.lbl_test = ttk.Label(body, text="", wraplength=520, justify="left")
        self.lbl_test.grid(row=row, column=0, columnspan=3, sticky="w", pady=(10, 0))

        row += 1
        foot = ttk.Frame(body)
        foot.grid(row=row, column=0, columnspan=3, sticky="we", pady=(12, 0))
        ttk.Button(foot, text="测试连接", command=self._test).pack(side="left")
        ttk.Button(foot, text="保存", command=self._save, style="Accent.TButton").pack(side="right")
        ttk.Button(foot, text="取消", command=self.destroy).pack(side="right", padx=6)

        self._load_provider(self.cfg.provider_key)
        self.var_rpm.trace_add("write", lambda *_: self._update_rate_hint())
        self.var_min_interval.trace_add("write", lambda *_: self._update_rate_hint())
        self._init_profile()
        self.after(120, self._pump)
        center_on(app, self)
        self.grab_set()

    # ---------- 提供商切换 ----------
    def _current_kind(self) -> str:
        return self._kind_labels.get(self.cb_kind.get(), self.cfg.provider_key)

    def _store_current(self) -> None:
        kind = getattr(self, "_active_kind", self.cfg.provider_key)
        conf = self.cfg.provider_conf(kind)
        conf["base_url"] = self.var_url.get().strip()
        conf["api_key"] = self.var_key.get().strip()
        conf["model"] = self.var_model.get().strip()

    def _load_provider(self, kind: str) -> None:
        self._active_kind = kind
        conf = self.cfg.provider_conf(kind)
        self.var_url.set(conf.get("base_url", ""))
        self.var_key.set(conf.get("api_key", ""))
        self.var_model.set(conf.get("model", ""))
        self.cb_kind.set(self.cfg.provider_label(kind))
        hints = {
            "lmstudio": "先在 LM Studio 中加载模型并启动 Local Server（默认端口 1234），无需 API Key。",
            "zhipu": "在 open.bigmodel.cn 创建 API Key；glm-4-flash 免费且速度快，质量要求高可换 glm-4-plus。",
            "custom": "填写任意 OpenAI 兼容服务的地址（以 /v1 结尾），如 DeepSeek、硅基流动、one-api 中转。",
        }
        self.lbl_hint.configure(text=hints.get(kind, ""))
        self.lbl_test.configure(text="")

    def _on_kind_change(self, _event=None) -> None:
        self._store_current()
        self._load_provider(self._current_kind())

    # ---------- 速率预设 ----------
    def _init_profile(self) -> None:
        key = str(self.cfg.get("rate_profile", "free") or "free")
        if key in RATE_PROFILES:
            self.var_profile.set(RATE_PROFILES[key]["label"])
            self.lbl_profile_note.configure(text=RATE_PROFILES[key]["note"])
        else:
            self.var_profile.set("自定义")
            self.lbl_profile_note.configure(
                text="自定义：每分钟请求数决定两次调用的最小间隔，0 表示不限速。"
            )
        self._update_rate_hint()

    def _update_rate_hint(self) -> None:
        try:
            rpm = int(self.var_rpm.get())
        except (tk.TclError, ValueError):
            rpm = 0
        try:
            gap = max(0.0, float(self.var_min_interval.get() or 0))
        except (tk.TclError, ValueError):
            gap = 0.0
        auto = 60.0 / rpm if rpm > 0 else 0.0
        effective = max(auto, gap)
        if effective <= 0:
            text = "不限速"
        elif effective < 0.15:
            text = "≈ 0.1 秒一次（过快）"
        else:
            text = f"≈ {effective:.1f} 秒一次"
        self.lbl_rate.configure(text=text)

    def _on_profile_change(self, _event=None) -> None:
        key = self._profile_labels.get(self.var_profile.get())
        if not key:                      # 自定义：不动用户填的值
            self.lbl_profile_note.configure(
                text="自定义：每分钟请求数决定两次调用的最小间隔，0 表示不限速。"
            )
            return
        p = RATE_PROFILES[key]
        self.var_rpm.set(p["rpm"])
        self.var_min_interval.set("0")
        self.var_conc.set(p["concurrency"])
        self.var_batch.set(p["batch_size"])
        self.var_retry.set(p["retry_max"])
        self.var_backoff.set(str(p["retry_backoff"]))
        self.lbl_profile_note.configure(text=p["note"])
        self._update_rate_hint()

    def _match_profile(self) -> str:
        try:
            rpm = int(self.var_rpm.get())
            conc = int(self.var_conc.get())
            batch = int(self.var_batch.get())
            gap = float(self.var_min_interval.get() or 0)
        except (tk.TclError, ValueError):
            return "custom"
        if gap > 0:
            return "custom"
        for key, p in RATE_PROFILES.items():
            if (rpm, conc, batch) == (p["rpm"], p["concurrency"], p["batch_size"]):
                return key
        return "custom"

    # ---------- 拉取模型 / 测试 ----------
    def _spec(self) -> ProviderSpec:
        return ProviderSpec(
            kind=self._current_kind(),
            base_url=self.var_url.get().strip(),
            api_key=self.var_key.get().strip(),
            model=self.var_model.get().strip(),
            timeout=max(30, _var_int(self.var_timeout, 180)),
            temperature=_var_float(self.var_temp, 0.3),
        )

    def _fetch_models(self) -> None:
        if self._testing:
            return
        self._testing = True
        self.btn_fetch.configure(state="disabled", text="…")
        spec = self._spec()

        def work() -> None:
            try:
                models = OpenAICompatProvider(spec).list_models()
                self.q.put(("models", models, ""))
            except ProviderError as exc:
                self.q.put(("models", [], str(exc)))
            except Exception as exc:
                self.q.put(("models", [], f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=work, daemon=True).start()

    def _test(self) -> None:
        if self._testing:
            return
        self._testing = True
        self.lbl_test.configure(text="正在测试…", foreground="#666")
        spec = self._spec()

        def work() -> None:
            try:
                out = OpenAICompatProvider(spec).chat(
                    "你是测试助手，只回答一个词。", "回答：OK", temperature=0
                )
                self.q.put(("test", True, (out or "")[:60]))
            except ProviderError as exc:
                self.q.put(("test", False, str(exc)))
            except Exception as exc:
                self.q.put(("test", False, f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=work, daemon=True).start()

    def _pump(self) -> None:
        try:
            while True:
                msg = self.q.get_nowait()
                if msg[0] == "models":
                    models, err = msg[1], msg[2]
                    self._testing = False
                    self.btn_fetch.configure(state="normal", text="拉取列表")
                    if models:
                        self.cb_model.configure(values=models)
                        if not self.var_model.get():
                            self.var_model.set(models[0])
                        self.lbl_test.configure(
                            text=f"找到 {len(models)} 个模型：{', '.join(models[:6])}"
                            + ("…" if len(models) > 6 else ""),
                            foreground="#0b7a3b",
                        )
                    else:
                        self.lbl_test.configure(text=f"拉取失败：{err}", foreground="#b42318")
                elif msg[0] == "test":
                    ok, info = msg[1], msg[2]
                    self._testing = False
                    if ok:
                        self.lbl_test.configure(text=f"连接成功，模型回复：{info}", foreground="#0b7a3b")
                    else:
                        self.lbl_test.configure(text=f"连接失败：{info}", foreground="#b42318")
        except queue.Empty:
            pass
        except Exception:
            try:
                self.lbl_test.configure(
                    text="界面刷新出错（详见日志），可重试拉取/测试",
                    foreground="#b42318",
                )
            except tk.TclError:
                pass
        try:
            if self.winfo_exists():
                self.after(150, self._pump)
        except tk.TclError:
            pass

    # ---------- 保存 ----------
    def _save(self) -> None:
        self._store_current()
        self.cfg.set("provider", self._current_kind())
        # Spinbox 允许手工键入，IntVar.get() 遇到非数字会抛 TclError；
        # 全部走 _var_int/_var_float，任何一项都不该让「保存」直接崩掉。
        self.cfg.set("batch_size", max(1, _var_int(self.var_batch, 8)))
        self.cfg.set("concurrency", max(1, _var_int(self.var_conc, 1)))
        self.cfg.set("timeout", max(30, _var_int(self.var_timeout, 180)))
        self.cfg.set("temperature", max(0.0, min(1.5, _var_float(self.var_temp, 0.3))))
        # 调用速率
        rpm = max(0, _var_int(self.var_rpm, 15))
        retry = max(0, _var_int(self.var_retry, 3))
        backoff = max(0.5, min(30.0, _var_float(self.var_backoff, 3.0)))
        min_interval = max(0.0, min(120.0, _var_float(self.var_min_interval, 0.0)))
        self.cfg.set("rate_rpm", rpm)
        self.cfg.set("rate_min_interval", min_interval)
        self.cfg.set("retry_max", retry)
        self.cfg.set("retry_backoff", backoff)
        self.cfg.set("rate_profile", self._match_profile())
        self.cfg.set("skip_existing", bool(self.var_skip.get()))
        self.cfg.set("backup", bool(self.var_backup.get()))
        rules = self.txt_rules.get("1.0", "end").strip()
        self.cfg.set("extra_rules", rules)
        if not self.cfg.save():
            messagebox.showwarning(
                "配置未保存",
                "设置已生效于当前会话，但没能写入配置文件（磁盘满或目录只读）。\n"
                "重启程序后这些设置会丢失。",
                parent=self,
            )
        self.app._refresh_model_label()
        rate = f"{rpm} 次/分（≈{60.0 / rpm:.1f}s 一次）" if rpm > 0 else "不限速"
        self.app.log(
            f"设置已保存：{self.cfg.provider_label(self.cfg.provider_key)} ｜ {self.var_model.get()}"
            f" ｜ 限速 {rate}，并发 {self.cfg.get('concurrency')}，每批 {self.cfg.get('batch_size')} 条"
        )
        if rules:
            self.app.log(f"附加翻译要求：{len(rules)} 字（已随请求发送，优先级高于内置规则）")
        self.destroy()

    def _show_builtin_rules(self) -> None:
        """只读展示内置角色与规则，方便用户知道哪些不用重复写。"""
        win = tk.Toplevel(self)
        win.title("内置角色与翻译规则")
        win.transient(self)
        body = ttk.Frame(win, padding=12)
        body.pack(fill="both", expand=True)

        foot = ttk.Frame(body)
        foot.pack(side="bottom", fill="x", pady=(8, 0))
        ttk.Label(
            foot, text="这些都是内置的，改了会随程序更新覆盖；想加要求请写在「附加翻译要求」里。",
            style="Muted.TLabel",
        ).pack(side="left")
        ttk.Button(foot, text="关闭", command=win.destroy, width=8).pack(side="right")

        box = ttk.Frame(body)
        box.pack(side="top", fill="both", expand=True)
        txt = tk.Text(box, width=78, height=26, wrap="word", font=FONT_SM,
                      relief="solid", borderwidth=1)
        txt.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(box, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        txt.insert("1.0", f"【系统角色】\n{SYSTEM_ROLE}\n\n{BUILTIN_RULES}")
        txt.configure(state="disabled")

        center_on(self, win, 770, 630)
        win.grab_set()


# ==================================================================== 术语表
class GlossaryDialog(tk.Toplevel):
    def __init__(self, app: App) -> None:
        super().__init__(app)
        self.app = app
        self.title("术语表（原文 → 标准译名）")
        self.transient(app)
        self.minsize(560, 420)

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)

        ttk.Label(
            body,
            text=(
                "命中的术语会在提示词里强制指定译名，用来统一人名、地名、装备名。\n"
                "程序已内置一批（地名保留英文、军衔与编制统一中文、AAF/CSAT/FIA 保留英文）；"
                "这里加的条目会覆盖同名的内置项。"
            ),
            style="Muted.TLabel", wraplength=620, justify="left",
        ).pack(anchor="w", pady=(0, 8))

        table = ttk.Frame(body)
        table.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(table, columns=("src", "dst"), show="headings", selectmode="browse")
        self.tree.heading("src", text="原文")
        self.tree.heading("dst", text="标准译名")
        self.tree.column("src", width=250, stretch=True)
        self.tree.column("dst", width=250, stretch=True)
        sb = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        form = ttk.Frame(body)
        form.pack(fill="x", pady=(10, 0))
        ttk.Label(form, text="原文").pack(side="left")
        self.ent_src = ttk.Entry(form, width=16)
        self.ent_src.pack(side="left", padx=(4, 10))
        ttk.Label(form, text="译名").pack(side="left")
        self.ent_dst = ttk.Entry(form, width=16)
        self.ent_dst.pack(side="left", padx=(4, 10))
        ttk.Button(form, text="添加/更新", command=self._upsert, width=9).pack(side="left")
        ttk.Button(form, text="删除", command=self._delete, width=6).pack(side="left", padx=6)

        foot = ttk.Frame(body)
        foot.pack(fill="x", pady=(10, 0))
        ttk.Button(foot, text="导入 JSON", command=self._import).pack(side="left")
        ttk.Button(foot, text="导出 JSON", command=self._export).pack(side="left", padx=6)
        ttk.Button(foot, text="关闭", command=self._close, style="Accent.TButton").pack(side="right")

        self._reload()
        center_on(app, self, 700, 470)
        self.grab_set()

    def _reload(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for src, dst in sorted(self.app.glossary.items(), key=lambda kv: kv[0].lower()):
            self.tree.insert("", "end", values=(src, dst))

    def _on_select(self, _e=None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        vals = self.tree.item(sel[0], "values")
        if len(vals) >= 2:
            self.ent_src.delete(0, "end")
            self.ent_src.insert(0, vals[0])
            self.ent_dst.delete(0, "end")
            self.ent_dst.insert(0, vals[1])

    def _upsert(self) -> None:
        src = self.ent_src.get().strip()
        dst = self.ent_dst.get().strip()
        if not src:
            return
        self.app.glossary[src] = dst
        self.app.save_glossary()
        self._reload()

    def _delete(self) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        src = self.tree.item(sel[0], "values")[0]
        self.app.glossary.pop(src, None)
        self.app.save_glossary()
        self._reload()

    def _import(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("JSON", "*.json")])
        if not path:
            return
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.app.glossary.update({str(k): str(v) for k, v in raw.items()})
            elif isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and item.get("src"):
                        self.app.glossary[str(item["src"])] = str(item.get("dst", ""))
            self.app.save_glossary()
            self._reload()
            self.app.log(f"术语表已导入：{path}")
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc))

    def _export(self) -> None:
        path = filedialog.asksaveasfilename(
            defaultextension=".json", filetypes=[("JSON", "*.json")],
            initialfile="glossary.json",
        )
        if not path:
            return
        try:
            Path(path).write_text(
                json.dumps(self.app.glossary, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self.app.log(f"术语表已导出：{path}")
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc))

    def _close(self) -> None:
        self.app.save_glossary()
        self.destroy()


# ==================================================================== 工具函数
def _one_line(text: str, limit: int = 140) -> str:
    if not text:
        return ""
    s = text.replace("\r", " ").replace("\n", " ⏎ ").replace("\t", " ")
    s = re.sub(r"\s{2,}", " ", s)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _short_path(path, limit: int = 44) -> str:
    """路径太长时保留头尾（尾部信息更有用），中间省略。"""
    s = str(path)
    if len(s) <= limit:
        return s
    tail = limit - 12
    return f"{s[:10]}…{s[-tail:]}"


def _var_int(var, default: int = 0) -> int:
    """读 tk.IntVar；用户手输非数字时 get() 抛的是 TclError，不是 ValueError。"""
    try:
        return int(var.get())
    except (tk.TclError, ValueError, TypeError):
        return default


def _var_float(var, default: float = 0.0) -> float:
    try:
        return float(var.get())
    except (tk.TclError, ValueError, TypeError):
        return default


def _norm_path(path) -> str:
    """路径统一化，用于比较两个 Path 是否指向同一个目录。"""
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except (OSError, ValueError):
        return os.path.normcase(str(path))


def _same_path(a, b) -> bool:
    return bool(a) and bool(b) and _norm_path(a) == _norm_path(b)


def _is_under(path, root) -> bool:
    """path 是否位于 root 之下（含自身）。"""
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return False


def _dir_size(root: Path) -> int:
    """目录里所有文件的字节数（只读元数据，不读内容）。"""
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                continue
    return total


def center_on(parent: tk.Misc, dlg: tk.Toplevel, width: int | None = None, height: int | None = None) -> None:
    """把对话框居中到主窗口。"""
    dlg.update_idletasks()
    w = width or dlg.winfo_reqwidth()
    h = height or dlg.winfo_reqheight()
    px, py = parent.winfo_rootx(), parent.winfo_rooty()
    pw, ph = parent.winfo_width(), parent.winfo_height()
    x = max(0, px + (pw - w) // 2)
    y = max(0, py + (ph - h) // 3)
    dlg.geometry(f"{w}x{h}+{x}+{y}")


def _now() -> str:
    import datetime

    return datetime.datetime.now().strftime("%H:%M:%S")


def _out(text: str = "") -> None:
    """往控制台写一行；pythonw（无控制台）下 sys.stdout 为 None，静默跳过。"""
    stream = sys.stdout
    if stream is None:
        return
    try:
        stream.write(text + "\n")
        stream.flush()
    except (OSError, ValueError, AttributeError):
        pass


def main() -> None:
    args = sys.argv[1:]
    if "--version" in args or "-V" in args:
        _out(f"Arma 3 Mod 汉化工具 v{APP_VERSION}")
        _out(f"Python {sys.version.split()[0]} · {sys.executable}")
        return
    if "--help" in args or "-h" in args:
        _out(
            "Arma 3 Mod 汉化工具\n\n"
            "用法：\n"
            "  run.bat                     无控制台启动（推荐，自动用项目内 .venv）\n"
            "  run.bat --debug            带控制台启动，方便看报错\n"
            "  run.bat <模组目录>          启动并直接扫描该目录\n"
            "  setup_env.bat              创建/修复 .venv\n"
            "  tools\\test.bat             跑全部自检\n\n"
            "日志：%APPDATA%\\A3ModLocalizer\\logs\\app.log"
        )
        return
    if sys.version_info < (3, 9):
        raise SystemExit("需要 Python 3.9 或更高版本")

    _setup_logging()
    try:
        app = App()
        app.mainloop()
    except Exception:
        tb = traceback.format_exc()
        _write_crash(tb)
        try:
            messagebox.showerror(
                "程序出错",
                "启动失败，详细信息已写入日志：\n"
                f"{log_file()}\n\n{tb.strip().splitlines()[-1][:300]}",
            )
        except Exception:
            _out(tb)


def _setup_logging() -> None:
    """把运行日志写到文件，无控制台启动（pythonw）时也能事后排查。"""
    try:
        import logging
        from logging.handlers import RotatingFileHandler

        path = log_file()
        handler = RotatingFileHandler(path, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        for h in list(root.handlers):
            root.removeHandler(h)
        root.addHandler(handler)
        logging.info("=" * 60)
        logging.info("启动 v%s | Python %s | %s", APP_VERSION, sys.version.split()[0], sys.executable)
    except Exception:
        pass


def _write_crash(tb: str) -> None:
    try:
        import logging

        logging.error("未捕获异常：\n%s", tb)
    except Exception:
        pass
    try:
        log_file().with_name("crash.log").write_text(tb, encoding="utf-8")
    except Exception:
        pass


if __name__ == "__main__":
    main()
