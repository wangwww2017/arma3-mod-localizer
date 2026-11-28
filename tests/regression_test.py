"""收尾回归测试：覆盖 v0.4.11 修掉的边界缺陷。

运行：
    python tests/regression_test.py

只用标准库 + 临时目录，不联网、不开 GUI、不碰用户真实工作区。
每条都对应一个曾经会真实发生的故障，防止以后改代码时被回退掉。
"""
from __future__ import annotations

import json
import os
import shutil
import struct
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
os.environ["A3CN_APPDATA"] = tempfile.mkdtemp(prefix="a3cn_reg_cfg_")

from core import pbo as pb  # noqa: E402
from core import packager as pk  # noqa: E402
from core import providers as pv  # noqa: E402
from core import workshop as ws  # noqa: E402
from core.config import Config, safe_int  # noqa: E402
from core.pbo import _decompress_entry, lzss_compress  # noqa: E402
from core.stringtable import STFile  # noqa: E402
from core import engine as eng  # noqa: E402

ok = 0
fail = 0
tmp = Path(tempfile.mkdtemp(prefix="a3cn_reg_"))


def check(name: str, cond: bool, extra: str = "") -> None:
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK]   {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name} {extra}")


XML = b"""<?xml version="1.0" encoding="utf-8"?>
<Project name="T"><Package name="p">
<Key ID="STR_A"><Original>Hello</Original><English>Hello</English></Key>
</Package></Project>"""


def _mk_mod(path: Path, *, content: bytes = b"AAAA") -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "addons").mkdir(exist_ok=True)
    (path / "addons" / "a.pbo").write_bytes(content)
    (path / "meta.cpp").write_text('name = "T";\npublishedid = 1;\n', encoding="utf-8")


def main() -> int:
    print("\n[1] 本地模组 ID：中文名不再互相覆盖")
    ids = {ws.local_appid(n) for n in ("中文模组", "我的 模组", "测试模组A", "测试模组B")}
    check("4 个中文/混合名生成 4 个不同 ID", len(ids) == 4, str(ids))
    check("纯 ASCII 简单名保持旧格式", ws.local_appid("SimpleMod") == "local_SimpleMod")
    check("ID 只含安全字符", all(ws._safe_slug(i) == i for i in ids))

    print("\n[2] 工作区路径：拒绝越界的 appid")
    root = tmp / "work"
    root.mkdir(parents=True)
    evil = ws.WorkshopMod(appid="../../evil", path=tmp, name="evil")
    t = ws.mod_target(evil, root)
    check("越界 appid 被压成工作区内目录", ws._is_safe_target(t, root), str(t))
    abs_mod = ws.WorkshopMod(appid="C:\\Windows\\Temp", path=tmp, name="abs")
    t2 = ws.mod_target(abs_mod, root)
    check("绝对盘符也被限制在工作区内", ws._is_safe_target(t2, root), str(t2))

    print("\n[3] 内容指纹：等大小的内容变更必须被检出")
    src = tmp / "src_fingerprint"
    _mk_mod(src)
    f1, b1, fp1 = ws.dir_fingerprint(src)
    (src / "addons" / "a.pbo").write_bytes(b"BBBB")   # 同样 4 字节
    f2, b2, fp2 = ws.dir_fingerprint(src)
    check("文件数与字节数相同", (f1, b1) == (f2, b2), f"{f1},{b1} vs {f2},{b2}")
    check("指纹发生变化", fp1 != fp2)
    check("dir_stats 仍是轻量二元组", len(ws.dir_stats(src)) == 2)

    print("\n[4] stage_mod：源变化后重新复制，不再复用过期副本")
    m = ws.WorkshopMod(appid="111111", path=src, name="T")
    r1 = ws.stage_mod(m, root)
    r2 = ws.stage_mod(m, root)
    check("源未变时复用", r1.ok and r2.reused, f"ok={r1.ok} reused={r2.reused}")
    (src / "addons" / "a.pbo").write_bytes(b"CCCC")
    r3 = ws.stage_mod(m, root)
    check("源变化后不复用", not r3.reused)
    check("副本内容已更新",
          (r3.staged_dir / "addons" / "a.pbo").read_bytes() == b"CCCC")
    marker = json.loads((r3.target / "_stage.json").read_text(encoding="utf-8"))
    check("标记含指纹且未标 incomplete", bool(marker.get("fingerprint")) and not marker.get("incomplete"))

    print("\n[5] stage_mod：复制失败不能留下可复用的残缺副本")
    bad_src = tmp / "src_bad"
    _mk_mod(bad_src)
    bad_mod = ws.WorkshopMod(appid="222222", path=bad_src, name="Bad")
    real_copy = shutil.copy2

    def flaky_copy(a, b, *args, **kwargs):
        if str(a).endswith("a.pbo"):
            raise OSError("模拟磁盘错误")
        return real_copy(a, b, *args, **kwargs)

    shutil.copy2 = flaky_copy
    try:
        ws.stage_mod(bad_mod, root, force=True)
    finally:
        shutil.copy2 = real_copy
    bad_marker = json.loads(
        (ws.mod_target(bad_mod, root) / "_stage.json").read_text(encoding="utf-8")
    )
    check("复制失败被记进标记", bad_marker.get("copy_errors", 0) > 0, str(bad_marker))
    check("残缺副本标记 incomplete", bool(bad_marker.get("incomplete")))
    again = ws.stage_mod(bad_mod, root)
    check("下次不会复用残缺副本", not again.reused)

    print("\n[6] unpack_mod：取消/失败的结果不会被缓存当成完整结果复用")
    pbo_src = tmp / "src_pbo"
    pbo_src.mkdir(parents=True)
    (pbo_src / "addons").mkdir()
    pb.write_pbo(
        pbo_src / "addons" / "x.pbo",
        [("stringtable.xml", XML)],
        {"prefix": "x\\addons\\x"},
    )
    umod = ws.WorkshopMod(appid="333333", path=pbo_src, name="PboMod")
    ws.stage_mod(umod, root)
    normal = ws.unpack_mod(umod, root, force=True)
    mf = json.loads((normal.target / "_meta.json").read_text(encoding="utf-8"))
    check("正常解包未标 incomplete", not mf.get("incomplete"), str(mf.get("incomplete")))
    check("正常解包命中缓存", ws.unpack_mod(umod, root).cached)

    cancelled = ws.unpack_mod(
        umod, root, force=True, should_cancel=lambda: True
    )
    mf2 = json.loads((cancelled.target / "_meta.json").read_text(encoding="utf-8"))
    check("取消后清单标 incomplete", bool(mf2.get("incomplete")))
    check("取消后的结果不会被复用", not ws.unpack_mod(umod, root).cached)

    # 删掉一个已解出的文本，缓存不能再说「复用成功」
    ws.unpack_mod(umod, root, force=True)
    texts = list((normal.target).rglob("stringtable.xml"))
    check("确实解出了文本文件", bool(texts), str(texts))
    if texts:
        texts[0].unlink()
        check("清单与落盘不一致时不复用", not ws.unpack_mod(umod, root).cached)

    print("\n[7] PBO：累加和不一致但长度正确的数据不再被丢弃")
    data = b"Hello Arma 3 stringtable!"
    body = lzss_compress(data)
    raw = body + struct.pack("<I", 0xDEADBEEF)   # 故意写错累加和
    try:
        out = _decompress_entry(raw, len(data), "x.xml")
        check("错误累加和仍返回解压数据", out == data, repr(out[:30]))
    except Exception as exc:
        check("错误累加和仍返回解压数据", False, f"{type(exc).__name__}: {exc}")

    print("\n[8] mod.cpp：不再出现 \\r\\r\\n，name 含反斜杠不崩")
    cpp = tmp / "mod.cpp"
    cpp.write_bytes(b'name = "Old";\r\ntooltip = "Cafe";\r\n')
    pk.write_mod_cpp(cpp, r"New\Name", "summary")
    raw_cpp = cpp.read_bytes()
    check("没有双倍回车", b"\r\r\n" not in raw_cpp, repr(raw_cpp))
    check("name 已替换", b"New\\Name" in raw_cpp, repr(raw_cpp[:60]))

    print("\n[9] 签名清理：a.pbo 不误删 a.pbo2 的签名")
    sigdir = tmp / "sigs"
    sigdir.mkdir()
    (sigdir / "a.pbo").write_bytes(b"x")
    (sigdir / "a.pbo.A3CN.bisign").write_bytes(b"x")
    (sigdir / "a.pbo2.A3CN.bisign").write_bytes(b"x")
    n = pk._drop_signature(sigdir / "a.pbo")
    check("只删自己的签名", n == 1, str(n))
    check("a.pbo2 的签名仍在", (sigdir / "a.pbo2.A3CN.bisign").is_file())

    print("\n[10] 打包：输出名与散装路径不能越界")
    out_root = tmp / "out"
    out_root.mkdir()
    mod_src = tmp / "packsrc"
    mod_src.mkdir()
    (mod_src / "readme.txt").write_text("x", encoding="utf-8")
    res = pk.build_combined_mod(
        mod_src, out_root, "../../evil", {}, {"../escape.txt": b"x"}
    )
    check("输出目录仍在工作区内", ws._is_safe_target(res.path, out_root), str(res.path))
    check("越界散装路径被跳过", res.loose == 0, str(res.loose))
    check("工作区外没有生成文件", not (tmp / "escape.txt").exists())

    print("\n[11] 配置：BOM / 类型异常不导致启动失败")
    cfg_dir = Path(os.environ["A3CN_APPDATA"]) / "A3ModLocalizer"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_bytes(
        b"\xef\xbb\xbf" + json.dumps({"batch_size": "8", "rate_rpm": "abc"}).encode("utf-8")
    )
    cfg = Config()
    check("带 BOM 的配置能读回", cfg.get("batch_size") == "8", str(cfg.get("batch_size")))
    check("safe_int 对非法值兜底", safe_int(cfg.get("rate_rpm"), 15) == 15)

    print("\n[12] stringtable：写译文会清掉残留子元素")
    st_path = tmp / "st.xml"
    st_path.write_bytes(
        b'<Project name="T"><Package name="p"><Key ID="STR_A">'
        b'<Original>Hello</Original><Chinese>old<br/>tail</Chinese>'
        b'</Key></Package></Project>'
    )
    st = STFile.load(st_path)
    check("确实解析出条目", len(st.entries) == 1, str(len(st.entries)))
    if st.entries:
        st.set_translation(st.entries[0], "新译文")
        rendered = st.render()
        check("译文已写入", "新译文".encode("utf-8") in rendered)
        check("旧子元素已清除", b"<br" not in rendered, repr(rendered[:200]))

    print("\n[13] providers：非标准 choices 不会抛 AttributeError")
    try:
        pv._extract_content({"choices": ["oops"]})
        check("choices[0] 非对象时抛 ProviderError", False, "没有抛异常")
    except pv.ProviderError:
        check("choices[0] 非对象时抛 ProviderError", True)
    except Exception as exc:
        check("choices[0] 非对象时抛 ProviderError", False, f"{type(exc).__name__}: {exc}")

    print("\n[14] stringtable：写回保留注释、原声明与原缩进")
    pretty = (
        '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
        '<Project name="T">\n'
        '  <!-- 作者备注：勿删 -->\n'
        '  <Package name="p">\n'
        '    <Key ID="STR_A"><Original>Hello</Original></Key>\n'
        '  </Package>\n'
        '</Project>\n'
    )
    p14 = tmp / "pretty.xml"
    p14.write_text(pretty, encoding="utf-8")
    f14 = STFile.load(p14)
    check("保真用例解析出条目", len(f14.entries) == 1, str(len(f14.entries)))
    if f14.entries:
        f14.set_translation(f14.entries[0], "你好")
        out14 = f14.render().decode("utf-8")
        check("XML 注释未丢失", "作者备注：勿删" in out14, repr(out14[:220]))
        check("原 XML 声明（standalone）保留", 'standalone="yes"' in out14)
        check("原 2 空格缩进未被重排", "  <!--" in out14 and "    <Key" in out14,
              repr(out14[:220]))
        check("译文仍正确写入", "<Chinese>你好</Chinese>" in out14)
        check("普通渲染不硬改 Original", "<Original>Hello</Original>" in out14)

    print("\n[15] pbo：replace 未匹配键不再造文件；中文路径不退化成 ?")
    src15 = tmp / "c15_src.pbo"
    pb.write_pbo(src15, [("stringtable.xml", XML), ("config.bin", b"CFG")],
                 {"prefix": "x"})
    dst15 = tmp / "c15_dst.pbo"
    r15 = pb.clone_pbo(src15, dst15,
                       {"stringtable.xml": b"NEW", "ghost/nope.xml": b"BAD"})
    with pb.PBOFile.load(dst15) as f15:
        names15 = sorted(e.vpath for e in f15.entries)
    check("未匹配键没有变成新文件", "ghost/nope.xml" not in names15, str(names15))
    check("条目数与源一致", len(names15) == 2, str(names15))
    check("未匹配键记进 missing", r15.missing == ["ghost/nope.xml"], str(r15.missing))
    check("匹配项仍被替换", r15.replaced == 1, str(r15.replaced))
    r15b = pb.clone_pbo(src15, tmp / "c15_dst2.pbo",
                        {"ghost/nope.xml": b"BAD"}, allow_new=True)
    check("allow_new=True 保留旧注入能力", r15b.added == 1, str(r15b.added))
    check("中文路径按 UTF-8 不再变 ?",
          b"?" not in pb._cstr("中文路径")
          and "中文路径".encode("utf-8") in pb._cstr("中文路径"))
    check("ASCII 路径仍是 latin-1 字节", pb._cstr("abc") == b"abc\x00")

    print("\n[16] engine：非 ASCII 原文与型号不再被误跳过")
    htt = eng.has_translatable_text
    check("纯数字仍跳过", htt("12345") is False)
    check("纯占位符/标签跳过", htt("%1 <ph0> {name}") is False)
    check("俄文原文需翻译", htt("Привет, солдат") is True)
    check("日文原文需翻译", htt("こんにちは") is True)
    check("韩文原文需翻译", htt("안녕하세요") is True)
    check("M4A1 不再被跳过", htt("M4A1") is True)
    check("英文正常识别", htt("Hello soldier") is True)
    check("纯 URL 不算可翻译文字", htt("https://example.com/a") is False)

    print("\n[17] engine：空译文不白耗重试；停止后统计闭合")
    class FakeSpec:
        model = "fake"

    class FakeProvider:
        def __init__(self, payload: str):
            self.payload = payload
            self.calls = 0
            self.spec = FakeSpec()

        def chat(self, system, user, temperature=None):
            self.calls += 1
            return self.payload

    empty_reply = json.dumps(
        [{"id": 0, "zh": ""}, {"id": 1, "zh": ""}], ensure_ascii=False
    )
    e17 = eng.TranslateEngine(FakeProvider(empty_reply))
    out17, why17 = e17._call([(0, "12345"), (1, "Hello soldier")])
    check("纯符号空译文按原文保留", out17.get(0) == "12345", str(out17))
    check("有文字却返回空串记明确原因", why17.get(1) == "模型返回空译文", str(why17))
    e17b = eng.TranslateEngine(FakeProvider(empty_reply))
    e17b.stats.total, e17b.stats.done = 5, 2
    e17b._cancel.set()
    e17b._supervise()
    check("停止后 done 补齐到 total", e17b.stats.done == 5, str(e17b.stats))
    check("停止数单独记录", e17b.stats.cancelled == 3, str(e17b.stats))
    e17c = eng.TranslateEngine(FakeProvider(empty_reply))
    e17c.stats.total, e17c.stats.done = 5, 3
    e17c._supervise()
    check("正常结束不误记取消", e17c.stats.done == 3 and e17c.stats.cancelled == 0)

    print("\n[18] workshop：散装文本归属映射与探测底本")
    t18 = tmp / "ws18"
    (t18 / "_loose").mkdir(parents=True)
    (t18 / "_loose" / "stringtable.xml").write_bytes(XML)
    (t18 / "_meta.json").write_text(
        json.dumps({"pbos": [], "loose": ["stringtable.xml"]}), encoding="utf-8"
    )
    m18 = ws.manifest_origin_map(t18)
    k18 = str((t18 / "_loose" / "stringtable.xml").resolve()).casefold()
    check("散装文本有归属映射", k18 in m18, str(m18))
    check("映射标 loose 且不走 PBO 分支",
          m18.get(k18, {}).get("loose") is True and m18.get(k18, {}).get("pbo") == "")
    check("映射带模组内相对路径", m18.get(k18, {}).get("rel") == "stringtable.xml")
    src18, copy18 = tmp / "probe_src" / "@M", tmp / "probe_copy" / "@M"
    for d18, n18 in ((src18, 1), (copy18, 2)):
        (d18 / "addons").mkdir(parents=True, exist_ok=True)
        for i18 in range(n18):
            pb.write_pbo(d18 / "addons" / f"p{i18}.pbo",
                         [("stringtable.xml", XML)], {"prefix": "x"})
    mod18 = ws.WorkshopMod(appid="123", path=src18, name="M")
    ws.probe_mod_texts(mod18)
    n_src18 = mod18.xml_files
    ws.probe_mod_texts(mod18, source=copy18)
    check("默认探测创意工坊源", n_src18 == 1, str(n_src18))
    check("指定 source 后探测副本", mod18.xml_files == 2, str(mod18.xml_files))

    print("\n[19] providers：超大响应不会无上限读入内存")
    from unittest import mock

    spec19 = pv.ProviderSpec(kind="openai", base_url="http://127.0.0.1:1",
                             api_key="", model="m", timeout=5)
    prov19 = pv.OpenAICompatProvider(spec19)

    class ChunkResp:
        def __init__(self, chunks):
            self.chunks = list(chunks)
            self.i = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            if self.i >= len(self.chunks):
                return b""
            c = self.chunks[self.i]
            self.i += 1
            return c

    good = b'{"choices":[{"message":{"content":"ok"}}]}'
    with mock.patch.object(pv.urllib.request, "urlopen",
                           return_value=ChunkResp([good])):
        got19 = prov19._request("/chat/completions", {})
    check("正常响应仍能解析",
          got19["choices"][0]["message"]["content"] == "ok")
    with mock.patch.object(pv.urllib.request, "urlopen",
                           return_value=ChunkResp([b"x" * 65536] * 300)):
        try:
            prov19._request("/chat/completions", {})
            check("超过 16MB 响应被中止", False, "没有抛异常")
        except pv.ProviderError as exc:
            check("超过 16MB 响应被中止", "上限" in str(exc), str(exc))
        except Exception as exc:
            check("超过 16MB 响应被中止", False, f"{type(exc).__name__}: {exc}")

    print(f"\n结果：{ok} 通过，{fail} 失败")
    print(f"临时目录：{tmp}")
    shutil.rmtree(tmp, ignore_errors=True)
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
