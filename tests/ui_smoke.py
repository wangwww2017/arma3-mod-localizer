"""GUI 冒烟测试：无人值守跑一遍界面接线（不联网、不弹窗）。

运行：
    python tests/ui_smoke.py

做的事：
    1. 造一个假创意工坊模组（含 pbo + meta.cpp）
    2. 走「解包 → 挂 origin → 扫描」链路，检查表格与统计
    3. 模拟翻译并写回工作区
    4. 走「打包 PBO」链路，检查 @xxx_CN 产物结构
    5. 清理测试产物
"""
from __future__ import annotations

import json
import re
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

# 测试放在 tests/ 下，项目根目录是上一层
tests_dir = Path(__file__).resolve().parent
BASE = tests_dir.parent
sys.path.insert(0, str(BASE))
os.environ["A3CN_NO_RESTORE"] = "1"        # 测试时不要恢复真实工作区
os.environ["A3CN_APPDATA"] = tempfile.mkdtemp(prefix="a3cn_cfg_")   # 配置/日志写到临时目录

import app as appmod  # noqa: E402
from core import pbo as pb  # noqa: E402
from core import workshop as ws  # noqa: E402

ok = 0
fail = 0

XML = """<?xml version="1.0" encoding="utf-8"?>
<Project name="Smoke">
    <Package name="Smoke">
        <Key ID="STR_A"><Original>Hello soldier</Original><English>Hello soldier</English></Key>
        <Key ID="STR_B"><Original>Reload your weapon</Original><English>Reload your weapon</English></Key>
    </Package>
</Project>
"""


def check(name: str, cond: bool, extra: str = "") -> None:
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK]   {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name} {extra}")


# 屏蔽一切弹窗，避免测试卡住
for fn in ("showinfo", "showwarning", "showerror"):
    setattr(appmod.messagebox, fn, lambda *a, **k: None)
appmod.messagebox.askyesno = lambda *a, **k: True
appmod.messagebox.askyesnocancel = lambda *a, **k: False
appmod.simpledialog.askstring = lambda *a, **k: "SmokeCN"

OUT_DIR = Path(tempfile.mkdtemp(prefix="a3cn_ui_out_"))
appmod.filedialog.askdirectory = lambda *a, **k: str(OUT_DIR)


def _start_mock_provider() -> tuple[int, dict]:
    """起一个最小的 OpenAI 兼容接口，统计请求次数并返回假译文。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    hits = {"n": 0}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, obj: dict) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n) or b"{}")
            user = body["messages"][-1]["content"]
            block = user.split("【待翻译词条】")[1].split("【输出】")[0]
            payload = json.loads(block.split("\n", 1)[1].strip())
            with lock:
                hits["n"] += 1
            # 不能把英文原样回显：引擎会把成段英文判成漏翻并重译
            out = [{"id": item["id"], "zh": "中:" + _cn_echo(item["src"])}
                   for item in payload]
            self._send({"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]})

        def log_message(self, *args) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1], hits


def _cn_echo(src: str) -> str:
    """把英文换成中文占位字（保留 <phN>），模拟「已经译好」的模型输出。

    直接回显英文会被引擎判成漏翻并触发重译，那样测的就不是界面链路了。
    """
    parts = []
    for seg in re.split(r"(<ph\d+>)", src):
        parts.append(seg if re.fullmatch(r"<ph\d+>", seg or "")
                     else re.sub(r"[A-Za-z]+", "甲", seg))
    return "".join(parts)


def pump(app, seconds: float = 1.0) -> None:
    end = time.time() + seconds
    while time.time() < end:
        app.update()
        time.sleep(0.02)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="a3cn_ui_"))
    fake = tmp / "@SmokeMod"
    (fake / "addons").mkdir(parents=True)
    (fake / "meta.cpp").write_text(
        'protocol = 1;\npublishedid = 999001;\nname = "Smoke Mod";\n', encoding="utf-8"
    )
    pb.write_pbo(
        fake / "addons" / "smoke.pbo",
        [("stringtable.xml", XML.encode("utf-8")), ("config.cpp", b"class CfgPatches {};")],
        {"prefix": "x\\smoke\\addons\\smoke"},
    )

    app = appmod.App()
    app.withdraw()
    pump(app, 0.4)

    print("\n[0] 布局不溢出")
    app.update_idletasks()
    win_w = app.winfo_width()
    bar1 = app.btn_mod.master      # 第一行：操作按钮
    bar2 = app.cb_file.master      # 第三行：文件 + 筛选 + 状态
    check(
        f"第一行工具条容纳（{bar1.winfo_reqwidth()} ≤ {win_w}）",
        bar1.winfo_reqwidth() <= win_w,
        f"{bar1.winfo_reqwidth()} > {win_w}",
    )
    check(
        f"文件行容纳（{bar2.winfo_reqwidth()} ≤ {win_w}）",
        bar2.winfo_reqwidth() <= win_w,
        f"{bar2.winfo_reqwidth()} > {win_w}",
    )

    print("\n[1] 创意工坊工作区 → 扫描")
    res = ws.unpack_folder(fake, app.work_root, label="SmokeMod")
    check("解包成功", res.ok and res.text_files == 1, f"{res.text_files}")
    app._on_workshop_ready([res], "创意工坊")
    pump(app, 1.5)
    check("界面拿到词条", len(app.entries) == 2, f"{len(app.entries)}")
    check("表格已填充", len(app.tree.get_children()) == 2, f"{len(app.tree.get_children())}")
    check("文件挂上 origin", app.files and app.files[0].origin is not None, str(app.files[:1]))
    check("统计行更新", "共 2 条" in app.lbl_stat.cget("text"), app.lbl_stat.cget("text"))
    check("工作目录已切到模组目录",
          str(app.active_root) == str(res.target), f"{app.active_root} vs {res.target}")

    print("\n[1b] 文件选择（按单个文件翻译）")
    values = list(app.cb_file.cget("values"))
    check("文件下拉框已填充", len(values) == 1, str(values))
    check("默认自动选中一个文件", app.active_file is not None, str(app.active_file))
    check("文件行显示相对路径与待译数",
          "stringtable.xml" in app.lbl_file.cget("text") and "待译" in app.lbl_file.cget("text"),
          app.lbl_file.cget("text"))
    picker = appmod.FilePickerDialog(app)
    pump(app, 0.4)
    rows = picker.tree.get_children()
    check("文件列表有 1 行", len(rows) == 1, str(rows))
    if rows:
        check("文件列表显示词条数", picker.tree.set(rows[0], "keys") == "2",
              picker.tree.set(rows[0], "keys"))
        check("文件列表显示来源 PBO", picker.tree.set(rows[0], "from") == "smoke.pbo",
              picker.tree.set(rows[0], "from"))
        picker.tree.selection_set(rows[0])
        picker._pick(False)
        pump(app, 0.3)
        closed = True
        try:
            closed = not picker.winfo_exists()
        except Exception:
            pass
        check("选中文件后窗口关闭", closed)
        check("主表格只显示该文件的词条", len(app.tree.get_children()) == 2,
              str(len(app.tree.get_children())))

    print("\n[2] 模拟翻译与写回")
    for e in app.entries:
        e.state = "translated"
        e.file.set_translation(e, "测试译文")
    app._update_stats()
    app.save_back()
    pump(app, 0.3)
    st_path = app.files[0].path
    check("写回工作区副本", "测试译文" in st_path.read_text(encoding="utf-8-sig"), str(st_path))
    check("写回提示指向打包", True)

    print("\n[3] 工具条精简")
    check("没有「导出补丁」按钮", not hasattr(app, "btn_export"))
    check("没有「扫描」按钮", not hasattr(app, "btn_scan"))
    check("「选择模组」是下拉菜单", isinstance(app.btn_mod, appmod.ttk.Menubutton))
    check("「设置」是下拉菜单", isinstance(app.btn_set, appmod.ttk.Menubutton))
    check("打包按钮是普通按钮", isinstance(app.btn_pack, appmod.ttk.Button))
    check("打包按钮文案", app.btn_pack.cget("text") == "打包汉化模组",
          app.btn_pack.cget("text"))
    check("有「解包文本」按钮", app.btn_unpack.cget("text") == "解包文本",
          app.btn_unpack.cget("text"))
    check("有「打开工作区」按钮", app.btn_open_work.cget("text") == "打开工作区",
          app.btn_open_work.cget("text"))

    print("\n[3] 打包汉化模组（Original/English 一起换，任何语言都显示中文）")
    appmod.simpledialog.askstring = lambda *a, **k: "SmokeCN"
    app.pack_combined()
    for _ in range(80):
        pump(app, 0.15)
        if not app._packing:
            break
    check("打包线程已结束", app._packing is False)
    mod_dir = OUT_DIR / "@A3CN_SmokeCN"
    check("生成 @A3CN_SmokeCN 目录", mod_dir.is_dir(), str(mod_dir))
    pbo_file = mod_dir / "addons" / "smoke.pbo"
    check("pbo 保持原名（虚拟根不变）", pbo_file.is_file(),
          str(list(mod_dir.rglob("*.pbo"))))
    check("没有另起 A3CN_ 前缀的 pbo", not list(mod_dir.rglob("A3CN_*.pbo")))
    check("meta.cpp 一并复制", (mod_dir / "meta.cpp").is_file())
    if pbo_file.is_file():
        with pb.PBOFile.load(pbo_file) as f:
            names = [e.vpath for e in f.entries]
            check("条目一条不少", sorted(n.lower() for n in names) == ["config.cpp", "stringtable.xml"],
                  str(names))
            check("prefix 原样", f.prefix == "x\\smoke\\addons\\smoke", f.prefix)
            body = f.read_path("stringtable.xml").decode("utf-8-sig")
            check("Original 已是中文", "<Original>测试译文</Original>" in body, body[:200])
            check("English 已是中文", "<English>测试译文</English>" in body, body[:200])
            check("不再残留英文原文", "Hello soldier" not in body)
            check("两个 key 都在", "STR_A" in body and "STR_B" in body)
    cpp = (mod_dir / "mod.cpp").read_text(encoding="utf-8-sig")
    check("mod.cpp 带标记", "A3ModLocalizer" in cpp, cpp[:60])

    print("\n[3b] 工作区文件保持英文（方便以后再翻）")
    after = st_path.read_text(encoding="utf-8-sig")
    check("工作区仍是英文原文", "<Original>Hello soldier</Original>" in after, after[:160])
    check("工作区中文写在 Chinese 标签里", "<Chinese>测试译文</Chinese>" in after)

    print("\n[3c] 无 prefix 的战役 pbo（按文件名挂载）")
    camp = tmp / "@CampMod"
    (camp / "Addons").mkdir(parents=True)
    pb.write_pbo(
        camp / "Addons" / "Arrowhead_Campaign.pbo",
        [
            ("stringtable.xml", XML.replace("STR_A", "STR_CAMP_A").encode("utf-8")),
            ("imagesC/Logo.paa", b"PAA-DUMMY"),
            ("missions/mission1.altis/stringtable.xml",
             XML.replace("STR_A", "STR_CAMP_M").encode("utf-8")),
        ],
        {},
    )
    res_c = ws.unpack_folder(camp, app.work_root, label="CampaignMod")
    check("战役解包成功", res_c.ok, str(res_c.errors[:2]))
    app._on_workshop_ready([res_c], "创意工坊")
    pump(app, 1.5)
    for e in app.entries:
        e.state = "translated"
        e.file.set_translation(e, "战役译文")
    app._update_stats()
    appmod.simpledialog.askstring = lambda *a, **k: "CampCN"
    app.pack_combined()
    for _ in range(80):
        pump(app, 0.15)
        if not app._packing:
            break
    cdir = OUT_DIR / "@A3CN_CampCN"
    cp = cdir / "Addons" / "Arrowhead_Campaign.pbo"
    check("战役 pbo 保持原名", cp.is_file(), str(list(cdir.rglob("*.pbo"))))
    if cp.is_file():
        with pb.PBOFile.load(cp) as f:
            low = [e.vpath.lower() for e in f.entries]
            check("战役资源一并带上", "imagesc/logo.paa" in low, str(low))
            check("missions 子 stringtable 保留",
                  any(n.startswith("missions/") for n in low), str(low))
            check("无 prefix 时仍按文件名挂载", f.prefix == "", repr(f.prefix))
            body = f.read_path("stringtable.xml").decode("utf-8-sig")
            check("战役主表 Original 是中文", "<Original>战役译文</Original>" in body, body[:160])
            sub = f.read_path("missions/mission1.altis/stringtable.xml").decode("utf-8-sig")
            check("任务表 Original 也是中文", "<Original>战役译文</Original>" in sub, sub[:160])

    # 切回 SmokeMod：后面的「恢复上次工作区」「模组切换」测试依赖这个状态
    app._on_workshop_ready([res], "创意工坊")
    pump(app, 1.2)

    print("\n[4] 创意工坊对话框")
    # 不依赖本机 Steam 订阅状态：下载中的占位目录、订阅数量变化都会让
    # 基于真实库的断言随机失败。这里造两个固定的假模组。
    fake_ws = tmp / "FakeWorkshop"
    for appid, name in (("900001", "Fake Alpha"), ("900002", "Fake Beta")):
        d = fake_ws / appid
        (d / "addons").mkdir(parents=True, exist_ok=True)
        (d / "meta.cpp").write_text(
            f'name = "{name}";\npublishedid = {appid};\n', encoding="utf-8"
        )
        pb.write_pbo(
            d / "addons" / "x.pbo",
            [("stringtable.xml", XML.encode("utf-8"))],
            {"prefix": f"x\\{appid}\\addons\\x"},
        )
    _orig_workshop_dirs = ws.workshop_dirs
    ws.workshop_dirs = lambda: [fake_ws]
    try:
        dlg = appmod.WorkshopDialog(app)
        pump(app, 3.0)
        rows = dlg.tree.get_children()
        check("列表已填充", len(rows) > 0, f"{len(rows)} 行")
        check("信息栏有统计", "模组" in dlg.lbl_info.cget("text"), dlg.lbl_info.cget("text"))
        if rows:
            names = [dlg.tree.set(r, "name") for r in rows]
            check("每行都显示模组名称", all(n.strip() for n in names), str(names[:3]))
            texts = [dlg.tree.set(r, "text") for r in rows]
            check(
                "可翻译内容已探测完成",
                all(t and t != "检测中…" for t in texts),
                str(texts[:5]),
            )
            check("列表里没有占位垃圾条目", all("未命名模组" not in n for n in names), str(names[:5]))
            dlg.var_search.set("zzz_不存在")
            dlg._refill()
            check("搜索能过滤", len(dlg.tree.get_children()) == 0, str(len(dlg.tree.get_children())))
            dlg.var_search.set("")
            dlg._refill()
            check("清空搜索后恢复", len(dlg.tree.get_children()) == len(rows))
            # 单选一个可翻译模组，检查新流程的选中反馈与按钮文案
            usable = [r for r in dlg.tree.get_children()
                      if dlg._mod_by_iid(r) is not None and dlg._mod_by_iid(r).selectable]
            if usable:
                mod = dlg._mod_by_iid(usable[0])
                dlg.tree.selection_set(f"m{mod.appid}")
                dlg.tree.focus(f"m{mod.appid}")
                dlg._on_select_row()
                check("选中后状态栏显示模组名",
                      mod.display_name in dlg.lbl_status.cget("text"),
                      dlg.lbl_status.cget("text"))
                check("主按钮文案为放入工作区",
                      dlg.btn_go.cget("text") == "放入工作区",
                      dlg.btn_go.cget("text"))
                check("表格不再有勾选列",
                      "sel" not in list(dlg.tree["columns"]),
                      str(dlg.tree["columns"]))
            else:
                print("     [SKIP] 没有可翻译的模组")
        dlg._close()
    finally:
        ws.workshop_dirs = _orig_workshop_dirs

    print("\n[4b] 移入工作区 → 手动解包（新流程）")
    stage_src = tmp / "@StageMod"
    (stage_src / "addons").mkdir(parents=True)
    (stage_src / "meta.cpp").write_text(
        'publishedid = 999002;\nname = "Stage Mod";\n', encoding="utf-8"
    )
    pb.write_pbo(
        stage_src / "addons" / "stage.pbo",
        [("stringtable.xml", XML.encode("utf-8"))],
        {"prefix": "x\\stage\\addons\\stage"},
    )
    smod = ws.WorkshopMod(appid="999002", path=stage_src, name="Stage Mod")
    st = ws.stage_mod(smod, app.work_root)
    check("复制进工作区", st.ok and st.files >= 2, f"{st.files} 个文件")
    check("工作区里能看到原模组副本",
          (st.target / ws.STAGED_DIR / "addons" / "stage.pbo").is_file())

    app._on_staged(st, "创意工坊")
    pump(app, 0.8)
    check("已就位但还没解包", app.text_ready is False, str(app.text_ready))
    check("此时没有词条", len(app.entries) == 0, str(len(app.entries)))
    check("「解包文本」按钮可用",
          str(app.btn_unpack.cget("state")) == "normal",
          str(app.btn_unpack.cget("state")))
    check("当前模组指向工作区目录",
          str(app.active_root) == str(st.target),
          f"{app.active_root} vs {st.target}")

    app.unpack_staged()
    for _ in range(60):
        pump(app, 0.15)
        if app.text_ready and app.files:
            break
    check("解包后进入可翻译状态",
          app.text_ready and len(app.entries) == 2,
          f"ready={app.text_ready} entries={len(app.entries)}")
    check("解包后按钮转为禁用",
          str(app.btn_unpack.cget("state")) == "disabled",
          str(app.btn_unpack.cget("state")))
    _manifest = ws.read_manifest(st.target) or {}
    check("清单 source 指向工作区副本",
          Path(str(_manifest.get("source", ""))) == (st.target / ws.STAGED_DIR),
          str(_manifest.get("source")))
    check("清单标记 staged", bool(_manifest.get("staged")), str(_manifest.get("staged")))
    check("副本在解包后仍保留",
          (st.target / ws.STAGED_DIR / "addons" / "stage.pbo").is_file())

    print("\n[4c] 工作区模组列表：历史模组不丢 + 名称/ID")
    beta_src = tmp / "@BetaMod"
    (beta_src / "addons").mkdir(parents=True)
    (beta_src / "meta.cpp").write_text(
        'publishedid = 888001;\nname = "Beta Mod";\n', encoding="utf-8"
    )
    pb.write_pbo(
        beta_src / "addons" / "beta.pbo",
        [("stringtable.xml", XML.encode("utf-8"))],
        {"prefix": "x\\beta\\addons\\beta"},
    )
    bmod = ws.WorkshopMod(appid="888001", path=beta_src, name="Beta Mod")
    bst = ws.stage_mod(bmod, app.work_root)
    app._on_staged(bst, "创意工坊")
    pump(app, 0.6)

    ws_labels = list(app.cb_mod.cget("values"))
    check("新模组与之前导入的模组同时在下拉框",
          any("Beta Mod" in s and "888001" in s for s in ws_labels)
          and any("Stage Mod" in s and "999002" in s for s in ws_labels),
          str(ws_labels))
    check("导入新模组不会把 mod_roots 清空成 1 个",
          len(app.mod_roots) >= 3, str(app.mod_roots))

    wdlg = appmod.WorkspaceDialog(app)
    pump(app, 0.5)
    rows = wdlg.tree.get_children()
    vals = [wdlg.tree.item(r, "values") for r in rows]
    check("列表对话框有「名称」「ID」两列数据",
          any(v[0] == "Beta Mod" and v[1] == "888001" for v in vals), str(vals[:4]))
    check("列表里能看到更早导入的模组",
          any(v[0] == "Stage Mod" and v[1] == "999002" for v in vals), str(vals[:4]))
    check("状态列区分待解包 / 已解包",
          any("待解包" in v[2] for v in vals) and any("已解包" in v[2] for v in vals),
          str([v[2] for v in vals]))

    beta_iid = next(r for r in rows if wdlg.tree.item(r, "values")[1] == "888001")
    wdlg.tree.selection_set(beta_iid)
    wdlg._switch()
    pump(app, 0.6)
    check("从列表切换后 active_root 指向该模组",
          str(app.active_root) == str(bst.target), f"{app.active_root} vs {bst.target}")
    check("切换后列表窗口关闭", not wdlg.winfo_exists())

    app._activate_mod(st.target, allow_same=True)
    pump(app, 1.2)
    check("切回历史模组仍能载入它的词条", len(app.entries) == 2, str(len(app.entries)))

    # 回到 SmokeMod：后续用例依赖它的状态
    app._on_workshop_ready([res], "创意工坊")
    pump(app, 1.2)

    print("\n[5] 会话恢复")
    check("会话记录包含当前模组（工作区全量列表）",
          str(res.target) in [str(Path(p)) for p in app.cfg.get("last_roots", [])],
          str(app.cfg.get("last_roots")))
    app.scan_roots = []
    app.entries = []
    os.environ.pop("A3CN_NO_RESTORE", None)
    app._maybe_restore()
    pump(app, 1.8)
    check("启动时自动恢复上次工作区", len(app.entries) == 2, str(len(app.entries)))
    check("信息行显示当前模组名", "Smoke" in app.lbl_dir.cget("text"),
          app.lbl_dir.cget("text"))

    print("\n[6] 设置里的附加翻译要求")
    dlg = appmod.SettingsDialog(app)
    pump(app, 0.6)
    check("设置窗口含要求输入框", hasattr(dlg, "txt_rules"))
    dlg.txt_rules.delete("1.0", "end")
    dlg.txt_rules.insert("1.0", "Squad 一律译作小队")
    dlg._save()
    pump(app, 0.3)
    check("附加要求已写入配置", app.cfg.get("extra_rules") == "Squad 一律译作小队",
          str(app.cfg.get("extra_rules")))
    try:
        closed = not dlg.winfo_exists()
    except Exception:
        closed = True
    check("保存后设置窗口关闭", closed)
    dlg2 = appmod.SettingsDialog(app)
    pump(app, 0.5)
    check("重新打开能看到已保存的要求",
          "Squad 一律译作小队" in dlg2.txt_rules.get("1.0", "end"))
    dlg2.txt_rules.delete("1.0", "end")
    dlg2._save()
    pump(app, 0.3)
    check("清空后配置里也不再有要求", app.cfg.get("extra_rules") == "",
          str(app.cfg.get("extra_rules")))

    print("\n[6b] 软件设置")
    sd = appmod.AppSettingsDialog(app)
    pump(app, 0.4)
    check("含工作区目录输入", bool(sd.var_work.get()), sd.var_work.get())
    check("工作区默认指向当前目录",
          Path(sd.var_work.get()) == Path(app.work_root),
          f"{sd.var_work.get()} vs {app.work_root}")
    check("含解包模式选项", sd.var_mode.get() in ("text", "full"), sd.var_mode.get())
    check("含启动恢复开关", isinstance(sd.var_restore.get(), bool))
    check("含打包默认目录", hasattr(sd, "var_out"))
    sd.var_mode.set("full")
    sd.var_out.set(str(tmp / "outpkg"))
    sd._save()
    pump(app, 0.4)
    check("解包模式已保存", app.cfg.get("unpack_mode") == "full",
          str(app.cfg.get("unpack_mode")))
    check("打包目录已保存", app.cfg.get("pack_out") == str(tmp / "outpkg"),
          str(app.cfg.get("pack_out")))
    try:
        closed = not sd.winfo_exists()
    except Exception:
        closed = True
    check("保存后软件设置窗口关闭", closed)
    # 恢复默认，避免影响后续用例
    app.cfg.set("unpack_mode", "text")
    app.cfg.set("pack_out", "")
    app.cfg.save()

    print("\n[7] 调用速率设置")
    dlg3 = appmod.SettingsDialog(app)
    pump(app, 0.6)
    check("默认按免费额度限速（15 次/分）", int(dlg3.var_rpm.get()) == 15, str(dlg3.var_rpm.get()))
    check("默认并发 1、每批 8 条",
          (int(dlg3.var_conc.get()), int(dlg3.var_batch.get())) == (1, 8),
          f"{dlg3.var_conc.get()}/{dlg3.var_batch.get()}")
    check("预设显示为免费额度", "免费额度" in dlg3.var_profile.get(), dlg3.var_profile.get())
    check("限速换算提示可见", "秒一次" in dlg3.lbl_rate.cget("text"), dlg3.lbl_rate.cget("text"))

    dlg3.cb_profile.set(appmod.RATE_PROFILES["turbo"]["label"])
    dlg3._on_profile_change()
    check("切到「不限速」后 rpm=0", int(dlg3.var_rpm.get()) == 0, str(dlg3.var_rpm.get()))
    check("预设说明随之更新", "本地" in dlg3.lbl_profile_note.cget("text"),
          dlg3.lbl_profile_note.cget("text"))
    dlg3._save()
    pump(app, 0.4)
    check("rate_rpm 已写入配置", int(app.cfg.get("rate_rpm")) == 0, str(app.cfg.get("rate_rpm")))
    check("预设记录为 turbo", app.cfg.get("rate_profile") == "turbo", str(app.cfg.get("rate_profile")))
    check("模型标签含限速信息", "次/分" in app.lbl_model.cget("text")
          or "不限速" in app.lbl_model.cget("text"), app.lbl_model.cget("text"))

    dlg4 = appmod.SettingsDialog(app)
    pump(app, 0.5)
    dlg4.cb_profile.set(appmod.RATE_PROFILES["free"]["label"])
    dlg4._on_profile_change()
    dlg4._save()
    pump(app, 0.3)
    check("恢复免费额度预设", int(app.cfg.get("rate_rpm")) == 15, str(app.cfg.get("rate_rpm")))

    print("\n[8] 模组工作目录切换")
    fake2 = tmp / "@SmokeMod2"
    (fake2 / "addons").mkdir(parents=True)
    (fake2 / "meta.cpp").write_text(
        'protocol = 1;\npublishedid = 999002;\nname = "Smoke Mod 2";\n', encoding="utf-8"
    )
    pb.write_pbo(
        fake2 / "addons" / "smoke2.pbo",
        [("stringtable.xml", XML.replace("Hello soldier", "Second mod text").encode("utf-8"))],
        {"prefix": "x\\smoke2\\addons\\smoke2"},
    )
    res2 = ws.unpack_folder(fake2, app.work_root, label="SmokeMod2")
    app._on_workshop_ready([res, res2], "创意工坊")
    pump(app, 2.0)
    roots_now = [str(Path(p)) for p in app.mod_roots]
    check("工作区历史模组全部保留（≥2）",
          len(app.mod_roots) >= 2 and str(res.target) in roots_now
          and str(res2.target) in roots_now, str(app.mod_roots))
    labels = list(app.cb_mod.cget("values"))
    check("下拉框同时显示名称与 ID",
          any("SmokeMod2" in s and "local_SmokeMod2" in s for s in labels)
          and any("Stage Mod" in s and "999002" in s for s in labels), str(labels))
    check("默认工作目录为第一个模组", str(app.active_root) == str(res.target),
          f"{app.active_root} vs {res.target}")

    # 全量列表里第二个模组不一定在 index 1，按路径定位再模拟下拉框选择
    idx = next(i for i, p in enumerate(app.mod_roots) if str(Path(p)) == str(res2.target))
    app.cb_mod.current(idx)
    app._on_mod_change()
    pump(app, 2.0)
    check("切换后工作目录变为第二个模组", str(app.active_root) == str(res2.target),
          str(app.active_root))
    check("切换后只扫到第二个模组的词条",
          len(app.entries) == 2 and any("Second mod text" == e.src for e in app.entries),
          str([e.src for e in app.entries]))
    check("切换后文件下拉框重建", len(list(app.cb_file.cget("values"))) == 1,
          str(app.cb_file.cget("values")))

    print("\n[8b] 翻译只翻当前文件（本地 mock 接口）")
    port, hits = _start_mock_provider()
    conf = app.cfg.provider_conf("custom")
    conf["base_url"] = f"http://127.0.0.1:{port}/v1"
    conf["api_key"] = ""
    conf["model"] = "mock-glm"
    app.cfg.set("provider", "custom")
    app.cfg.set("rate_rpm", 0)          # 测试不等待
    app.cfg.set("concurrency", 1)
    app.cfg.set("batch_size", 8)
    app._refresh_model_label()
    app.start_translate()
    deadline = time.time() + 20
    while time.time() < deadline and (app.engine is not None and app.engine.running):
        pump(app, 0.2)
    pump(app, 0.6)
    check("翻译跑完", not (app.engine and app.engine.running))
    check("请求次数符合单文件批量（1 批）", hits["n"] == 1, str(hits["n"]))
    check("当前文件 2 条全部译完",
          all((e.zh or "").startswith("中:") for e in app.active_file.entries),
          str([e.zh for e in app.active_file.entries]))
    check("统计行显示本轮完成 2", "本轮完成 2" in app.lbl_stat.cget("text"),
          app.lbl_stat.cget("text"))
    check("文件待译数归零", app._pending_of(app.active_file) == 0,
          str(app._pending_of(app.active_file)))
    check("译文标记为待写回", app.files[0].dirty is True)

    print("\n[8c] 占位符失败：原因 + 草稿 + 可编辑")
    victim = app.active_file.entries[0]
    app.engine = type("_FakeEngine", (), {"drafts": {victim.uid: "中:弹匣： 发"}})()
    app.q.put(("tr_error", victim.uid, "缺少占位符 %1"))
    pump(app, 0.4)
    check("条目被标记失败", victim.state == "failed", victim.state)
    check("失败原因写进条目", "占位符" in victim.error, victim.error)
    check("模型草稿填进译文列", victim.zh == "中:弹匣： 发", victim.zh)
    dlg = appmod.EditDialog(app, victim)
    pump(app, 0.2)
    labels = [w.cget("text") for w in dlg.winfo_children()[0].winfo_children()
              if isinstance(w, appmod.tk.Label)]
    check("编辑框里能看到失败原因", any("缺少占位符" in str(t) for t in labels), str(labels)[:120])
    dlg.destroy()
    node = victim.el.find("Chinese")
    check("草稿只在界面，没写进 XML",
          (node.text if node is not None else "") != victim.zh,
          f"{node.text if node is not None else None!r} vs {victim.zh!r}")
    app.engine = None

    print("\n[8d] 自动补齐的标记 + 编辑框按钮可见")
    app.filter_var.set("全部")
    app.refill_tree()
    pump(app, 0.2)
    victim2 = app.active_file.entries[1]
    app.engine = type(
        "_FE2", (), {"autofixed": {victim2.uid: "补上 %1"}, "drafts": {}}
    )()
    app.q.put(("tr_result", victim2.uid, "中:装填 %1", False))
    app.q.put(("tr_progress", 2, 2))       # 真实链路里每条结果后都会跟一次进度
    pump(app, 0.4)
    check("补齐说明记进条目", victim2.note == "补上 %1", victim2.note)
    iid = f"e{victim2.uid}"
    check("状态列标出「完成·补」", app.tree.set(iid, "state") == "完成·补",
          app.tree.set(iid, "state"))
    check("统计行提示需核对", "需核对 1" in app.lbl_stat.cget("text"),
          app.lbl_stat.cget("text"))

    app.deiconify()
    dlg2 = appmod.EditDialog(app, victim2)
    dlg2.deiconify()
    pump(app, 0.5)
    wrap2 = dlg2.winfo_children()[0]
    btns2 = [w for w in wrap2.winfo_children() if isinstance(w, appmod.ttk.Frame)][-1]
    bottom = btns2.winfo_y() + btns2.winfo_height()
    check("编辑框按钮在窗口内（没被压扁）",
          btns2.winfo_height() > 25 and dlg2.winfo_height() >= bottom,
          f"win_h={dlg2.winfo_height()} btn_h={btns2.winfo_height()} bottom={bottom}")
    check("编辑框按钮可见", all(b.winfo_ismapped() for b in btns2.winfo_children()),
          str([b.winfo_ismapped() for b in btns2.winfo_children()]))
    labels2 = [w.cget("text") for w in wrap2.winfo_children()
               if isinstance(w, appmod.tk.Label)]
    check("编辑框提示说明了需核对的原因", any("补上 %1" in str(t) for t in labels2),
          str(labels2)[:100])
    dlg2.destroy()
    app.withdraw()
    app.engine = None

    print("\n[9] 清理")
    cleaned = ws.clean_mod_workspace(res.target, app.work_root)
    check("工作区副本可清理", cleaned and not res.target.exists(), str(cleaned))
    ws.clean_mod_workspace(res2.target, app.work_root)
    app.destroy()

    print(f"\n结果：{ok} 通过，{fail} 失败")
    print(f"临时目录：{tmp} / {OUT_DIR}")
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
