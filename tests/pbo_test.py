"""PBO / 创意工坊 回归自检：不联网、不启动界面。

运行：
    python tests/pbo_test.py

覆盖：
    1. 打包 → 解析 → 校验（属性表、文件表、SHA1 尾、大小往返）
    2. LZSS（Cprs）压缩/解压往返，含压缩条目的读取
    3. 解包：文本过滤、目录穿越防护、内部路径还原
    4. 创意工坊：Steam 库发现、meta.cpp 解析、真实模组枚举
    5. 工作区闭环：解包 → 清单 → 挂 origin → 校验 clone_pbo 保留 prefix
    6. 真实 PBO 回归（本机装了 Arma 3 时抽样 5 个）
"""
from __future__ import annotations

import struct
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

# 测试放在 tests/ 下，项目根目录是上一层
tests_dir = Path(__file__).resolve().parent
BASE = tests_dir.parent
sys.path.insert(0, str(BASE))

from core import pbo as pb  # noqa: E402
from core import packager  # noqa: E402
from core import stringtable as st  # noqa: E402
from core import workshop as ws  # noqa: E402

ok = 0
fail = 0

SAMPLE_XML = """<?xml version="1.0" encoding="utf-8"?>
<Project name="FakeMod">
    <Package name="FakeMod">
        <Key ID="STR_HELLO">
            <Original>Hello soldier</Original>
            <English>Hello soldier</English>
        </Key>
        <Key ID="STR_RELOAD">
            <Original>Reload %1</Original>
            <English>Reload %1</English>
            <Chinese>重新装填 %1</Chinese>
        </Key>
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


def build_compressed_pbo(files: list[tuple[str, bytes]], props: dict[str, str]) -> bytes:
    """手工拼一个「条目带 Cprs 压缩」的 PBO，用来验证读路径。"""
    out = bytearray()
    out += b"\x00" + pb.MAGIC + b"\x00" * 16
    for k, v in props.items():
        out += pb._cstr(k) + pb._cstr(v)
    out += b"\x00"

    payloads: list[bytes] = []
    for name, data in files:
        comp = pb.lzss_compress(data) + struct.pack("<I", sum(data) & 0xFFFFFFFF)
        payloads.append(comp)
        out += pb._cstr(name.replace("/", "\\"))
        out += pb.PACK_CPRS + struct.pack("<IIII", len(data), 0, 1680000000, len(comp))
    out += b"\x00" * pb.TERMINATOR_SIZE
    for p in payloads:
        out += p
    out += b"\x00" + __import__("hashlib").sha1(bytes(out)).digest()
    return bytes(out)


def build_raw_pbo(pairs: list[tuple[str, bytes]], props: dict[str, str] | None = None) -> bytes:
    """不做路径规整，原样写入文件名（模拟恶意/异常 PBO）。"""
    import hashlib

    out = bytearray()
    out += b"\x00" + pb.MAGIC + b"\x00" * 16
    for k, v in (props or {}).items():
        out += pb._cstr(k) + pb._cstr(v)
    out += b"\x00"
    for name, data in pairs:
        out += pb._cstr(name)
        out += pb.PACK_NONE + struct.pack("<IIII", 0, 0, 0, len(data))
    out += b"\x00" * pb.TERMINATOR_SIZE
    for _n, data in pairs:
        out += data
    out += b"\x00" + hashlib.sha1(bytes(out)).digest()
    return bytes(out)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="a3cn_pbo_"))

    # ---------------------------------------------------------------- 1
    print("\n[1] 打包与解析往返")
    files = [
        ("stringtable.xml", SAMPLE_XML.encode("utf-8")),
        ("addons\\sub\\readme.txt", b"hello pbo"),
        ("config.cpp", b"class CfgPatches {};"),
    ]
    props = {"prefix": "x\\fake\\addons\\main", "product": "Arma 3", "version": "1"}
    data = pb.build_pbo(files, props, timestamp=1700000000)
    p = tmp / "roundtrip.pbo"
    p.write_bytes(data)

    with pb.PBOFile.load(p) as f:
        check("条目数量正确", len(f.entries) == 3, str([e.vpath for e in f.entries]))
        check("属性表读取正确", f.props == props, str(f.props))
        check("路径统一为正斜杠", f.entries[1].vpath == "addons/sub/readme.txt", f.entries[1].vpath)
        check("SHA1 尾部可校验", f.trailer_ok is True, str(f.trailer_ok))
        check("内容逐字节一致", f.read_path("stringtable.xml") == files[0][1])
        check("时间戳写入正确", f.entries[0].timestamp == 1700000000, str(f.entries[0].timestamp))
        check("未压缩条目不标记压缩", f.has_compressed is False)
        check("数据区不越界", f.data_start + sum(e.size for e in f.entries) <= f.size)

    # ---------------------------------------------------------------- 2
    print("\n[2] LZSS（Cprs）")
    samples = [
        b"",
        b"a",
        b"abcabcabcabc",
        b"x" * 500,
        bytes(range(256)) * 8,
        SAMPLE_XML.encode("utf-8") * 5,
        data[:4000],
    ]
    all_ok = True
    for s in samples:
        comp = pb.lzss_compress(s)
        try:
            back = pb.lzss_decompress(comp, len(s))
        except Exception as exc:
            all_ok = False
            print(f"     解压异常 len={len(s)}: {exc}")
            break
        if back != s:
            all_ok = False
            print(f"     往返不一致 len={len(s)}")
            break
    check(f"{len(samples)} 组样本压缩往返一致", all_ok)

    cfiles = [("stringtable.xml", SAMPLE_XML.encode("utf-8")), ("big.txt", b"A" * 900)]
    cp = tmp / "compressed.pbo"
    cp.write_bytes(build_compressed_pbo(cfiles, {"prefix": "z\\cn\\addons\\test"}))
    with pb.PBOFile.load(cp) as f:
        check("能识别压缩条目", f.has_compressed is True)
        check("压缩条目解出原文", f.read_path("stringtable.xml") == cfiles[0][1])
        check("长文压缩条目解出原文", f.read_path("big.txt") == cfiles[1][1])
        check("压缩包 SHA1 正确", f.trailer_ok is True, str(f.trailer_ok))

    # ---------------------------------------------------------------- 3
    print("\n[3] 解包与安全")
    check("stringtable.xml 属于文本", pb.is_text_candidate("stringtable.xml"))
    check("Stringtable.csv 属于文本", pb.is_text_candidate("Missions/m1.Altis/Stringtable.csv"))
    check("stringtable 命名变体属于文本", pb.is_text_candidate("addons/a/stringtable_extra.csv"))
    check("paa 不属于文本", not pb.is_text_candidate("data/env_co.paa"))

    out3 = tmp / "extract"
    with pb.PBOFile.load(p) as f:
        res = pb.extract(f, out3, only_text=True)
    check("只解出 1 个文本文件", res.written == 1, f"written={res.written}")
    check("落盘路径正确", (out3 / "stringtable.xml").is_file())
    check("返回 PBO 内部路径", res.files[0][0] == "stringtable.xml", str(res.files[:1]))

    evil = build_raw_pbo([("..\\..\\evil.txt", b"boom"), ("ok.txt", b"fine")])
    p_evil = tmp / "evil.pbo"
    p_evil.write_bytes(evil)
    out3b = tmp / "extract_evil"
    with pb.PBOFile.load(p_evil) as f:
        res2 = pb.extract(f, out3b, only_text=False)
    check("目录穿越条目被拦下", any("非法路径" in e[1] for e in res2.errors), str(res2.errors))
    check("越界文件没写到上级目录", not (tmp / "evil.txt").exists())
    check("正常条目仍然解出", (out3b / "ok.txt").is_file())

    # ---------------------------------------------------------------- 4
    print("\n[4] 创意工坊发现")
    meta = ws.parse_meta_cpp('protocol = 1;\npublishedid = 1484031225;\nname = "Wiki的战役";\ntimestamp = 42;')
    check("解析 publishedid", meta.get("publishedid") == "1484031225", str(meta))
    check("解析中文模组名", meta.get("name") == "Wiki的战役", str(meta))
    check("解析 timestamp", meta.get("timestamp") == "42")

    libs = ws.steam_libraries()
    wdirs = ws.workshop_dirs()
    print(f"     Steam 库：{[str(x) for x in libs] or '未找到'}")
    print(f"     工坊目录：{[str(x) for x in wdirs] or '未找到'}")
    if wdirs:
        mods = ws.list_mods(wdirs[:1])
        check("枚举到创意工坊模组", len(mods) > 0, f"{len(mods)} 个")
        usable = [m for m in mods if m.usable]
        check("至少一个模组含 pbo", len(usable) > 0, f"{len(usable)} 个可用")
        if usable:
            print(f"     示例：{usable[0].display_name}（{usable[0].pbo_count} 个 pbo）")
    else:
        print("     [SKIP] 本机没有创意工坊目录，跳过真实枚举")

    # ---------------------------------------------------------------- 5
    print("\n[5] 工作区闭环（解包 → 清单 → 打包补丁）")
    fake = tmp / "@FakeMod"
    (fake / "addons").mkdir(parents=True)
    (fake / "meta.cpp").write_text(
        'protocol = 1;\npublishedid = 123456;\nname = "Fake Mod";\n', encoding="utf-8"
    )
    src_pbo = fake / "addons" / "fakemain.pbo"
    pb.write_pbo(
        src_pbo,
        [
            ("stringtable.xml", SAMPLE_XML.encode("utf-8")),
            ("config.cpp", b"class CfgPatches { class fakemain {}; };"),
            ("data\\tex.paa", b"\x00" * 64),
        ],
        {"prefix": "x\\fake\\addons\\fakemain"},
        timestamp=1700000000,
    )

    work = tmp / "work"
    res = ws.unpack_folder(fake, work, label="FakeMod")
    check("模组被识别（有 pbo）", res.ok is True)
    check("只解出文本文件", res.text_files == 1, str(res.text_files))
    check("生成解包清单", ws.manifest_path(res.target).is_file())

    st_path = res.target / res.pbos[0].dir / "stringtable.xml"
    check("stringtable 已落地", st_path.is_file(), str(st_path))

    origins = ws.manifest_origin_map(res.target)
    key = str(st_path.resolve()).casefold()
    check("清单记录了 origin", key in origins, f"{len(origins)} 条")
    origin = origins.get(key, {})
    check("origin 带上源 pbo", origin.get("pbo", "").endswith("fakemain.pbo"), str(origin))
    check("origin 继承 prefix", origin.get("prefix") == "x\\fake\\addons\\fakemain", str(origin))
    check("origin 记录 pbo 内路径", origin.get("vpath") == "stringtable.xml", str(origin))

    # 模拟「翻译 + 打包补丁」：整文件重新渲染，保证不丢 key
    files5, _errs = st.scan_directory(res.target)
    check("工作区可被扫描", len(files5) == 1, str(len(files5)))
    f5 = files5[0]
    f5.origin = origin
    for e in f5.entries:
        if e.state == "new":
            f5.set_translation(e, "你好，士兵")
    rendered = f5.render()
    patched = ET.fromstring(rendered.decode("utf-8-sig").split("?>", 1)[1])
    keys = [k.get("ID") for k in patched.iter("Key")]
    check("补丁保留全部 key", len(keys) == 2, str(keys))

    patch_path = tmp / "patch.pbo"
    pb.write_pbo(patch_path, [(f5.origin["vpath"], rendered)], {"prefix": f5.origin["prefix"]})
    with pb.PBOFile.load(patch_path) as f:
        check("补丁只有一个条目", len(f.entries) == 1, str([e.vpath for e in f.entries]))
        check("补丁内路径与原 pbo 一致", f.entries[0].vpath == "stringtable.xml", f.entries[0].vpath)
        check("补丁继承 prefix", f.prefix == "x\\fake\\addons\\fakemain", f.prefix)
        check("补丁不含 config.cpp", all(e.vpath != "config.cpp" for e in f.entries))
        body = f.read_path("stringtable.xml").decode("utf-8-sig")
        check("补丁内含译文", "你好，士兵" in body and "重新装填" in body)

    # 二次解包应命中缓存
    again = ws.unpack_folder(fake, work, label="FakeMod")
    check("pbo 未变时复用缓存", again.cached is True, str(again.cached))

    # ---------------------------------------------------------------- 5b
    print("\n[5b] 流式整包克隆（补丁必须带上原模组全部文件）")
    clone = tmp / "clone.pbo"
    cfg_bytes = b'class CfgPatches { class A3CN_fakemain {}; };'
    with pb.PBOFile.load(src_pbo) as src:
        ents: list[pb.OutEntry] = []
        for e in src.entries:
            vp = pb.normalize_vpath(e.vpath)
            if "/" not in vp and vp.lower() in ("config.cpp", "config.bin"):
                continue                     # 根 config 留给原 pbo
            if vp.lower() == "stringtable.xml":
                ents.append(pb.OutEntry(name=vp, size=len(rendered),
                                        reader=lambda d=rendered: d))
            else:
                ents.append(pb.OutEntry(
                    name=vp, size=e.size,
                    reader=lambda en=e, s=src: s.stored(en),
                    packing=e.packing, orig_size=e.orig_size, timestamp=e.timestamp,
                ))
        ents.append(pb.OutEntry(name="config.cpp", size=len(cfg_bytes),
                                reader=lambda d=cfg_bytes: d))
        written = pb.write_pbo_stream(clone, ents, {"prefix": "x\\fake\\addons\\fakemain"})

    with pb.PBOFile.load(clone) as f:
        names = sorted(e.vpath for e in f.entries)
        check("克隆带全部资源 + 自带 config",
              names == ["config.cpp", "data/tex.paa", "stringtable.xml"], str(names))
        check("克隆保留 prefix", f.prefix == "x\\fake\\addons\\fakemain", f.prefix)
        check("资源字节原样复制", f.read_path("data/tex.paa") == b"\x00" * 64)
        check("文本已替换为译文", "你好，士兵" in f.read_path("stringtable.xml").decode("utf-8-sig"))
    check("返回值等于文件大小", written == clone.stat().st_size,
          f"{written} vs {clone.stat().st_size}")

    try:
        pb.write_pbo_stream(
            tmp / "bad.pbo", [pb.OutEntry(name="a.txt", size=10, reader=lambda: b"abc")]
        )
        check("大小不符会被拦下", False, "没抛异常")
    except pb.PBOError:
        check("大小不符会被拦下", True)

    # ---------------------------------------------------------------- 5c
    print("\n[5c] 整合模组（原模组 + 译文 → 一个可独立加载的 mod）")
    clamp = tmp / "clone_full.pbo"
    src2 = tmp / "cloneproto.pbo"
    pb.write_pbo(
        src2,
        [
            ("stringtable.xml", SAMPLE_XML.encode("utf-8")),
            ("config.bin", b"\x00CFGBIN\x01\x02"),
            ("data\\tex.paa", b"\x00" * 64),
            ("sub\\config.cpp", b"class CfgPatches { class subaddon {}; };"),
        ],
        {"prefix": "x\\fake\\addons\\fakemain", "product": "FakeMod", "version": "1.0"},
    )
    r2 = pb.clone_pbo(src2, clamp, {"stringtable.xml": rendered})
    with pb.PBOFile.load(clamp) as f:
        names = sorted(e.vpath for e in f.entries)
        check("整包克隆保留根 config.bin", "config.bin" in names, str(names))
        check("整包克隆保留子目录 config", "sub/config.cpp" in names, str(names))
        check("整包克隆条目数与源一致", len(f.entries) == 4, str(len(f.entries)))
        check("根 config 字节原样", f.read_path("config.bin") == b"\x00CFGBIN\x01\x02")
        check("其余条目字节原样", f.read_path("data/tex.paa") == b"\x00" * 64)
        check("文本已替换", "你好，士兵" in f.read_path("stringtable.xml").decode("utf-8-sig"))
        check("属性表整套保留", f.props.get("product") == "FakeMod", str(f.props))
    check("clone_pbo 统计正确", (r2.copied, r2.replaced, r2.added) == (3, 1, 0),
          f"{r2.copied}/{r2.replaced}/{r2.added}")

    dropped = tmp / "clone_nocfg.pbo"
    pb.clone_pbo(src2, dropped, {}, drop_root_config=True)
    with pb.PBOFile.load(dropped) as f:
        names = [e.vpath for e in f.entries]
        check("drop_root_config 只丢根 config",
              "config.bin" not in names and "sub/config.cpp" in names, str(names))

    # ---- 5d 组装整个模组 ----
    print("\n[5d] 组装整合模组目录（含签名清理 / mod.cpp / 重复打包）")
    srcmod = tmp / "@SrcMod"
    (srcmod / "addons").mkdir(parents=True)
    (srcmod / "keys").mkdir()
    pb.write_pbo(
        srcmod / "addons" / "main.pbo",
        [
            ("stringtable.xml", SAMPLE_XML.encode("utf-8")),
            ("config.cpp",
             b'class CfgPatches {\n'
             b'    class srcmain {\n'
             b'        units[] = {};\n'
             b'        requiredVersion = 2.00;\n'
             b'        requiredAddons[] = {"A3_Data_FAKE", "depmod_core"};\n'
             b'    };\n'
             b'};\n'
             b'#include "sub\\defines.hpp"\n'),
            ("data\\tex.paa", b"\x7f" * 32),
            ("sub\\defines.hpp", b"#define X 1\n"),
        ],
        {"prefix": "x\\src\\addons\\main"},
    )
    (srcmod / "addons" / "main.pbo.akey.bisign").write_bytes(b"SIG")
    (srcmod / "addons" / "main.pbo.bisign").write_bytes(b"SIG2")
    pb.write_pbo(
        srcmod / "addons" / "plain.pbo",
        [("data\\big.bin", b"\x01" * 128)],
        {"prefix": "x\\src\\addons\\plain"},
    )
    (srcmod / "addons" / "plain.pbo.akey.bisign").write_bytes(b"SIG3")
    (srcmod / "keys" / "akey.bikey").write_bytes(b"BIKEY")
    (srcmod / "mod.cpp").write_text(
        'name = "Src Mod";\nauthor = "原某";\npicture = "logo.paa";\n', encoding="utf-8-sig"
    )

    by_pbo = {
        str((srcmod / "addons" / "main.pbo").resolve()).casefold():
            {"stringtable.xml": rendered}
    }
    out_root = tmp / "out"
    out_root.mkdir()
    rr = packager.build_combined_mod(
        srcmod, out_root, "A3CN_Src", by_pbo, {"loose.xml": b"<Project/>"},
    )
    dst = out_root / "@A3CN_Src"
    check("生成 @ 目录", rr.path == dst and dst.is_dir(), str(rr.path))
    check("统计：2 个 pbo / 1 个替换", (rr.pbos, rr.translated_pbos, rr.replaced) == (2, 1, 1),
          f"{rr.pbos}/{rr.translated_pbos}/{rr.replaced}")
    check("散装文本写入", (dst / "loose.xml").read_bytes() == b"<Project/>")
    with pb.PBOFile.load(dst / "addons" / "main.pbo") as f:
        check("整合后仍带根 config", f.read_path("config.cpp") is not None)
        check("整合后文本是译文",
              "你好，士兵" in f.read_path("stringtable.xml").decode("utf-8-sig"))
        check("整合后 prefix 不变", f.prefix == "x\\src\\addons\\main", f.prefix)

    # 依赖声明必须一字不改：另一个模组靠 CfgPatches 名 + requiredAddons 找它
    with pb.PBOFile.load(srcmod / "addons" / "main.pbo") as a, \
            pb.PBOFile.load(dst / "addons" / "main.pbo") as b:
        check("根 config.cpp 逐字节一致（依赖声明不变）",
              a.read_path("config.cpp") == b.read_path("config.cpp"))
        check("CfgPatches 类名仍在",
              b"class srcmain" in b.read_path("config.cpp"))
        check("requiredAddons 内容原样",
              b'{"A3_Data_FAKE", "depmod_core"}' in b.read_path("config.cpp"))
        check("#include 引用的文件也带过来了",
              b.read_path("sub/defines.hpp") is not None)
    check("统计到根 config 校验", rr.cfg_verified == 1, str(rr.cfg_verified))
    check("读出原模组声明的依赖",
          rr.deps == ["A3_Data_FAKE", "depmod_core"], str(rr.deps))

    with pb.PBOFile.load(dst / "addons" / "plain.pbo") as f:
        check("未翻译的 pbo 原样复制", f.read_path("data/big.bin") == b"\x01" * 128)
    check("改了内容的 pbo 删除签名",
          not (dst / "addons" / "main.pbo.akey.bisign").exists()
          and not (dst / "addons" / "main.pbo.bisign").exists())
    check("未改动的 pbo 保留签名", (dst / "addons" / "plain.pbo.akey.bisign").is_file())
    check("keys/bikey 保留", (dst / "keys" / "akey.bikey").is_file())
    cpp = (dst / "mod.cpp").read_text(encoding="utf-8-sig")
    check("mod.cpp 改名并带标记", 'name = "A3CN_Src"' in cpp and "A3ModLocalizer" in cpp, cpp[:80])
    check("mod.cpp 其它字段原样保留",
          'author = "原某"' in cpp and 'picture = "logo.paa"' in cpp, cpp[:120])
    check("识别为本工具产物", packager.is_our_mod(dst) is True)

    again_mod = packager.build_combined_mod(srcmod, out_root, "A3CN_Src", by_pbo)
    check("重复打包覆盖自己的目录", again_mod.replaced == 1)

    foreign = out_root / "@NotMine"
    foreign.mkdir()
    (foreign / "mod.cpp").write_text('name = "Someone else";\n', encoding="utf-8-sig")
    try:
        packager.build_combined_mod(srcmod, out_root, "NotMine", by_pbo)
        check("拒绝覆盖别人的目录", False, "没抛异常")
    except RuntimeError:
        check("拒绝覆盖别人的目录", True)

    # 万一有人（或以后的代码）把 config 也塞进待写入内容：必须当场失败，
    # 否则依赖声明被改掉，别的模组就找不到这个 addon 了
    bad = {
        str((srcmod / "addons" / "main.pbo").resolve()).casefold():
            {"config.cpp": b'class CfgPatches { class srcmain { requiredAddons[] = {}; }; };'}
    }
    try:
        packager.build_combined_mod(srcmod, out_root, "A3CN_BadCfg", bad)
        check("改动根 config 一律拒绝", False, "没抛异常")
    except RuntimeError as exc:
        check("改动根 config 一律拒绝", "根 config" in str(exc), str(exc)[:100])

    # ---------------------------------------------------------------- 6
    print("\n[6] 创意工坊列表：名称 / 探测 / 占位条目")
    wsroot = tmp / "ws_content"
    good = wsroot / "111"
    (good / "addons").mkdir(parents=True)
    (good / "meta.cpp").write_text(
        'protocol = 1;\npublishedid = 111;\nname = "Antistasi 测试";\n', encoding="utf-8"
    )
    pb.write_pbo(
        good / "addons" / "main.pbo",
        [("stringtable.xml", b"<Project name='x'><Package name='p'><Key ID='A'>"
                              b"<Original>Hi</Original></Key></Package></Project>")],
        {"prefix": "x\\a\\addons\\main"},
    )
    stub = wsroot / "222"
    stub.mkdir(parents=True)
    (stub / "999_legacy.bin").write_bytes(b"\x00" * 64)
    binonly = wsroot / "333"
    (binonly / "addons").mkdir(parents=True)
    (binonly / "meta.cpp").write_text('name = "只有 bin 的模组";\n', encoding="utf-8")
    pb.write_pbo(binonly / "addons" / "b.pbo", [("stringtable.bin", b"\x00\x01\x02")], {})

    found = {m.appid: m for m in ws.list_mods([wsroot])}
    check("列出 3 个条目", len(found) == 3, str(sorted(found)))
    check("读到 meta.cpp 里的名称", found["111"].name == "Antistasi 测试", found["111"].name)
    check("名称缺失时有兜底显示", "222" in found["222"].display_name, found["222"].display_name)
    check("占位条目被识别", found["222"].stub is True, str(found["222"].stub_reason))
    check("占位条目不可选", found["222"].selectable is False)
    for m in found.values():
        ws.probe_mod_texts(m)
    check("可翻译模组探测到 XML", found["111"].xml_files == 1, str(found["111"].xml_files))
    check("可翻译模组可选", found["111"].selectable is True)
    check("只有 bin 的模组判为不可翻译", found["333"].bin_files == 1 and not found["333"].translatable,
          f"bin={found['333'].bin_files} xml={found['333'].xml_files}")
    check("不可翻译时给出原因", "stringtable.bin" in found["333"].status_reason,
          found["333"].status_reason)
    check("列表文案说明可翻译内容", "XML" in found["111"].text_summary, found["111"].text_summary)

    # ---------------------------------------------------------------- 7
    print("\n[7] 真实 PBO 回归")
    a3dirs = ws.arma3_install_dirs()
    if not a3dirs:
        print("     [SKIP] 本机没有 Arma 3 安装目录")
    else:
        import random

        pool = pb.iter_pbos(a3dirs[0])
        random.seed(11)
        picked = random.sample(pool, min(5, len(pool)))
        for path in picked:
            try:
                with pb.PBOFile.load(path) as f:
                    total = sum(e.size for e in f.entries)
                    okdata = f.data_start + total <= f.size
                    text = [e for e in f.entries if pb.is_text_candidate(e.vpath)]
                    sample_ok = True
                    for e in text[:2]:
                        blob = f.read(e)
                        if blob and e.vpath.lower().endswith(".xml"):
                            try:
                                ET.fromstring(blob.decode("utf-8-sig", errors="replace").split("?>", 1)[-1])
                            except Exception:
                                sample_ok = False
                check(
                    f"{path.name}：{len(f.entries)} 条目 / 数据区{'正常' if okdata else '越界'}",
                    okdata and sample_ok,
                )
            except Exception as exc:
                check(f"{path.name} 解析", False, f"{type(exc).__name__}: {exc}")

    print(f"\n结果：{ok} 通过，{fail} 失败")
    print(f"临时目录：{tmp}")
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
