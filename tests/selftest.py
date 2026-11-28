"""离线自检：不联网、不启动界面，验证核心逻辑是否正常。

运行：
    python tests/selftest.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

# 测试放在 tests/ 下，项目根目录是上一层
tests_dir = Path(__file__).resolve().parent
BASE = tests_dir.parent
sys.path.insert(0, str(BASE))

from core import stringtable as st  # noqa: E402
from core.engine import (  # noqa: E402
    DEFAULT_GLOSSARY,
    RULES,
    TranslationCache,
    build_user_prompt,
    has_translatable_text,
    lint_zh,
    parse_items,
    protect,
    restore,
    restore_ex,
    rules_signature,
    space_latin,
)

SAMPLE = """<?xml version="1.0" encoding="utf-8"?>
<Project name="TestMod">
    <Package name="TestMod">
        <Key ID="STR_A">
            <Original>Reload your weapon</Original>
            <English>Reload your weapon</English>
        </Key>
        <Key ID="STR_B">
            <Original>Switch to %1 and press [F3]</Original>
            <English>Switch to %1 and press [F3]</English>
            <Chinese>已有译文</Chinese>
        </Key>
        <Key ID="STR_C">
            <Original>Break&lt;br/&gt;line with {{token}} and $var</Original>
            <English>Break&lt;br/&gt;line with {{token}} and $var</English>
        </Key>
        <Key ID="STR_D">
            <Original>M4A1 carbine, 5.56 mm</Original>
            <English>M4A1 carbine, 5.56 mm</English>
        </Key>
    </Package>
</Project>
"""

BOM = b"\xef\xbb\xbf"
ok = 0
fail = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK]   {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name} {extra}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="a3cn_"))
    mod = tmp / "@TestMod" / "addons" / "test_mod"
    mod.mkdir(parents=True)
    xml_path = mod / "stringtable.xml"
    xml_path.write_bytes(BOM + SAMPLE.encode("utf-8"))

    print("\n[1] 扫描与解析")
    files, errors = st.scan_directory(tmp)
    check("找到 1 个 stringtable", len(files) == 1, str(errors))
    entries = st.all_entries(files)
    check("解析出 4 条词条", len(entries) == 4, f"实际 {len(entries)}")
    states = {e.key: e.state for e in entries}
    check("已有中文被识别为 done", states.get("STR_B") == "done", str(states))
    check("缺失中文为 new", states.get("STR_A") == "new")
    check("实体 &lt;br/&gt; 已还原为标签", "<br/>" in entries[2].src, entries[2].src)
    check("BOM 被正确识别", files[0].bom is True)

    print("\n[2] 占位符保护")
    masked, mapping = protect("Switch to %1 and press [F3], {0} / {{tok}} / $var")
    check("生成 5 个占位符", len(mapping) == 5, f"{mapping}")
    check("掩码文本不含原始 %1", "%1" not in masked, masked)
    check("完整还原", restore(masked, mapping) == "Switch to %1 and press [F3], {0} / {{tok}} / $var")
    check("模型吃掉占位符 -> None", restore("切换到并按下", mapping) is None)
    check("模型改写占位符 -> None", restore(masked.replace("<ph0>", "<ph9>"), mapping) is None)

    print("\n[2b] 占位符校验的容错（真实模型常见写法）")
    # 模型经常"看得懂"标记，直接把 <ph0> 换回 %1 写出来；这不算错
    m2, mp2 = protect("Magazine: %1 rounds")
    fixed, why = restore_ex("弹匣：%1 发", mp2)
    check("模型写回原始 %1 也算通过", fixed == "弹匣：%1 发", f"{fixed} {why}")
    check("保留 <ph0> 同样通过", restore("<ph0> 发", mp2) == "%1 发")
    check("大写 <PH0> 容错", restore("<PH0> 发", mp2) == "%1 发")
    check("全角 ＜ph0＞ 容错", restore("＜ph0＞ 发", mp2) == "%1 发")
    check("HTML 转义 &lt;ph0&gt; 容错", restore("&lt;ph0&gt; 发", mp2) == "%1 发")
    check("占位符重复被判失败", restore("%1 发 %1 发", mp2) is None)
    bad, reason2 = restore_ex("弹匣：发", mp2)
    check("缺占位符给出原因", bad is None and "%1" in reason2, reason2)

    m3, mp3 = protect("[ACE] Reload")
    check("方括号标记译成中文不误杀", restore("[王牌] 装填", mp3) == "[王牌] 装填")
    check("方括号标记保留原文", restore("[ACE] 装填", mp3) == "[ACE] 装填")
    check("方括号被删仍判失败", restore("装填", mp3) is None)

    m4, mp4 = protect("Line 1<br/>Line 2")
    check("br 标签写回原文通过", restore("第一行<br/>第二行", mp4) == "第一行<br/>第二行")
    check("br 标签丢失判失败", restore("第一行第二行", mp4) is None)

    m5, mp5 = protect("Value: %1%")
    check("百分号紧跟占位符不误判", restore("数值：%1%（百分比）", mp5) == "数值：%1%（百分比）", str(mp5))

    print("\n[2c] 占位符自动补齐")
    from core.engine import autofix  # noqa: PLC0415

    m6, mp6 = protect("Magazine: %1 rounds")
    fixed6, note6 = autofix("Magazine: %1 rounds", "弹匣：发", mp6)
    check("缺的补到句尾", fixed6 == "弹匣：发 %1", f"{fixed6} {note6}")
    check("补齐说明写明补了什么", "补上 %1" in note6, note6)

    m7, mp7 = protect("%1 rounds remaining")
    fixed7, _ = autofix("%1 rounds remaining", "剩余发", mp7)
    check("原文以占位符开头则补到句首", fixed7 == "%1 剩余发", str(fixed7))

    m8, mp8 = protect("[ACE] Reload")
    fixed8, _ = autofix("[ACE] Reload", "装填", mp8)
    check("方括号前缀补回句首", fixed8 == "[ACE] 装填", str(fixed8))

    m9, mp9 = protect("Magazine: %1 rounds")
    fixed9, note9 = autofix("Magazine: %1 rounds", "弹匣：%1 发 %1 发", mp9)
    check("多写的占位符被删掉", fixed9 == "弹匣：%1 发 发", f"{fixed9} {note9}")
    check("删除说明写明删了什么", "删掉多余" in note9, note9)

    m10, mp10 = protect("Damage %1 to %2")
    fixed10, _ = autofix("Damage %1 to %2", "伤害 到", mp10)
    check("多个占位符按顺序补齐", fixed10 == "伤害 到 %1 %2", str(fixed10))

    for src, bad in [
        ("Magazine: %1 rounds", "弹匣：发"),
        ("[ACE] Press [F3]", "按 打开"),
        ("Line 1<br/>Line 2", "第一行第二行"),
    ]:
        _, mp = protect(src)
        got, _ = autofix(src, bad, mp)
        check(f"补齐后能过校验：{src[:18]}", restore(got or "", mp) is not None, str(got))

    print("\n[3] 模型输出解析")
    cases = [
        ('[{"id":1,"zh":"重新装填"}]', 1),
        ('```json\n[{"id":1,"zh":"甲"},{"id":2,"zh":"乙"}]\n```', 2),
        ('好的，结果如下：\n[{"id":1,"zh":"甲"},]', 1),  # 尾逗号
        ('[{"id":1,"zh":"甲"}] 以上。', 1),
    ]
    for raw, expect in cases:
        try:
            got = parse_items(raw)
            check(f"解析 {raw[:28]!r}", len(got) == expect, f"得到 {len(got)}")
        except Exception as exc:
            check(f"解析 {raw[:28]!r}", False, f"异常 {exc}")
    try:
        parse_items("完全不是 JSON")
        check("非法输出应抛异常", False)
    except ValueError:
        check("非法输出应抛异常", True)

    print("\n[4] 写回与备份")
    files[0].set_translation(entries[0], "重新装填你的武器")
    files[0].set_translation(entries[3], "M4A1 卡宾枪，5.56 毫米")
    check("标记 dirty", files[0].dirty is True)
    saved, backups, errs = st.save_files(files)
    check("写入 1 个文件", saved == 1, str(errs))
    check("生成了 .bak 备份", (xml_path.parent / "stringtable.xml.bak").exists())
    check("备份返回路径", len(backups) == 1)

    reloaded, _ = st.scan_directory(tmp)
    entries2 = st.all_entries(reloaded)
    by_key = {e.key: e for e in entries2}
    check("译文已落盘", by_key["STR_A"].zh == "重新装填你的武器", by_key["STR_A"].zh)
    check("原有中文未被破坏", by_key["STR_B"].zh == "已有译文")
    check("BOM 保留", reloaded[0].bom is True)
    check("重复保存不再 dirty", reloaded[0].dirty is False)

    print("\n[5] 硬汉化渲染（Original/English 一起换）")
    xml2 = tmp / "loc"
    xml2.mkdir()
    (xml2 / "stringtable.xml").write_text(SAMPLE, encoding="utf-8")
    f_loc, _ = st.scan_directory(xml2)
    fl = f_loc[0]
    for e in fl.entries:
        fl.set_translation(e, f"中:{e.key}")
    plain2 = fl.render()
    loc2 = fl.render(localize=True)
    pl = plain2.decode("utf-8-sig")
    lc = loc2.decode("utf-8-sig")
    check("普通渲染仍是英文原文", "<Original>Reload your weapon</Original>" in pl)
    check("硬汉化 Original 换中文", "<Original>中:STR_A</Original>" in lc, lc[:200])
    check("硬汉化 English 换中文", "<English>中:STR_A</English>" in lc, lc[:200])
    check("硬汉化不残留英文", "Reload your weapon" not in lc)
    check("渲染不污染内存树（先 localize 再普通）",
          "<Original>Reload your weapon</Original>" in fl.render().decode("utf-8-sig"))
    check("localize 幂等", fl.render(localize=True) == loc2)
    check("其它语言标签保留", "<Chinese>中:STR_B</Chinese>" in lc)
    check("所有 key 都在", all(f'ID="{k}"' in lc for k in ("STR_A", "STR_B", "STR_C", "STR_D")))
    check("含占位符的文本也照换", "<Original>中:STR_C</Original>" in lc)

    # 只有 Original、没有 English 的情况
    xml3 = tmp / "loc2"
    xml3.mkdir()
    (xml3 / "stringtable.xml").write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n<Project name="P"><Package name="P">'
        '<Key ID="STR_X"><Original>Only original</Original>'
        '<Spanish>Solo original</Spanish></Key></Package></Project>',
        encoding="utf-8",
    )
    fx, _ = st.scan_directory(xml3)
    for e in fx[0].entries:
        fx[0].set_translation(e, "唯一原文")
    lx = fx[0].render(localize=True).decode("utf-8-sig")
    check("没有 English 时改 Original", "<Original>唯一原文</Original>" in lx, lx[:200])
    check("原作者其它语言不被动", "<Spanish>Solo original</Spanish>" in lx, lx[:200])
    check("没有中文节点时补 Chinese", "<Chinese>唯一原文</Chinese>" in lx, lx[:200])

    # 只翻了一半：没译的 key 必须保持英文
    for e in f_loc[0].entries:
        if e.key == "STR_D":
            e.zh = ""
    half = f_loc[0].render(localize=True).decode("utf-8-sig")
    check("未翻译的 key 保持英文", "<Original>M4A1 carbine, 5.56 mm</Original>" in half, half[-300:])

    print("\n[6] 文本过滤")
    check("纯数字不翻译", has_translatable_text("12345") is False)
    check("正常文本翻译", has_translatable_text("Hello soldier") is True)

    print("\n[7] 提示词与附加要求")
    p0 = build_user_prompt([{"id": 1, "src": "Reload"}], [("APC", "装甲运兵车")])
    check("内置规则含「不译代码」", "代码与脚本" in p0, p0[:40])
    check("内置规则含受保护标记", "<ph0>" in p0)
    check("术语表写在规则前面", p0.find("APC => 装甲运兵车") < p0.find("【角色与总要求】"))
    check("没有附加要求时不出现补充段", "补充要求" not in p0)

    extra = "Squad 一律译作小队"
    p1 = build_user_prompt([{"id": 1, "src": "Reload"}], [], extra)
    check("附加要求写进提示词", extra in p1)
    check("附加要求单独成段", "【补充要求（优先级最高" in p1)
    check("附加要求排在内置规则之后", p1.find(extra) > p1.find("【绝对原样保留"))

    check("空附加要求指纹仍非空（内置规则版本参与）",
          rules_signature("") != "" and rules_signature("") == rules_signature("   "))
    check("不同规则指纹不同", rules_signature("甲") != rules_signature("乙"))
    check("规则参与缓存键",
          TranslationCache.key_for("m", "s", rules_signature("甲"))
          != TranslationCache.key_for("m", "s"))
    check("改规则=换缓存（不再复用旧规则译文）",
          TranslationCache.key_for("m", "s", rules_signature("")) != TranslationCache.key_for("m", "s"))
    check("内置规则含专名政策", "保留英文原拼写" in RULES and "禁止音译" in RULES)
    check("内置规则含番号要译", "第111步兵师" in RULES)

    print("\n[7b] 专名保留与漏翻检测")
    # 该抓的：整段英文留在译文里
    check("整段英文没译会被抓到",
          lint_zh("NATO 111th Infantry Division在 Altis 北部发起新的行动。") != "")
    check("编制没译会被抓到",
          lint_zh("他们想让我领导一个新的 Arrow Team 单位。") != "")
    check("地名通名没译会被抓到",
          lint_zh("FIA 小队在 Altis Airport 附近伏击。") != "")
    check("整句英文没译会被抓到",
          lint_zh("Enemy forces are approaching from the north.") != "")
    # 不该抓的：专名、原型、标签、代号
    check("译好的句子放行",
          lint_zh("北约第111步兵师在 Altis 北部发起新的行动。") == "")
    check("地名保留英文不算漏翻",
          lint_zh("Ryan 和剩余的 FIA 部队向被摧毁的 Frini 城发起攻击。") == "")
    check("人名与公司名不误杀",
          lint_zh("由 AI Elevan Labs（Ryan 和 Co.）以及 Jorge 制作的声音。") == "")
    check("武器型号不误杀", lint_zh("M4A1 步枪配 5.56 mm 弹药。") == "")
    check("行动代号保留英文不误杀", lint_zh("Operation Broken Arrow 已启动。") == "")
    check("呼号不误杀", lint_zh("Bravo 2-3，这里是 Actual。") == "")
    check("键位不误杀", lint_zh("按 Shift + W 前进。") == "")
    check("引擎标签不被当成英文", lint_zh("<font color='#ff6666'>注意</font>") == "")
    check("中文方括号不误杀", lint_zh("[王牌] 已就位。") == "")

    check("中英之间补空格", space_latin("列兵Ryan遭遇伏击。") == "列兵 Ryan 遭遇伏击。")
    check("型号与中文补空格", space_latin("M4A1步枪") == "M4A1 步枪")
    check("中文后面的英文也补空格", space_latin("由FIA提供") == "由 FIA 提供")
    check("避免音译数字番号加空格", space_latin("第111步兵师") == "第111步兵师")
    check("已有空格不重复加", space_latin("在 Altis 北部") == "在 Altis 北部")
    check("空格修正是幂等的", all(
        space_latin(space_latin(t)) == space_latin(t)
        for t in ("列兵Ryan", "M4A1步枪", "由FIA提供", "在 Altis 北部", "<a>注意</a>敌人")
    ))

    check("内置术语表把地名映射到自身", DEFAULT_GLOSSARY.get("Frini") == "Frini")
    check("内置术语表统一军衔", DEFAULT_GLOSSARY.get("Corporal") == "下士")
    check("内置术语表统一编制", DEFAULT_GLOSSARY.get("Division") == "师")
    check("内置术语表把 NATO 译中文", DEFAULT_GLOSSARY.get("NATO") == "北约")
    check("内置术语表保留阵营缩写", DEFAULT_GLOSSARY.get("FIA") == "FIA")

    print("\n[8] 调用限速器")
    import threading  # noqa: PLC0415
    import time  # noqa: PLC0415

    from core.rate import RateLimiter  # noqa: PLC0415

    r0 = RateLimiter(0)
    check("rpm=0 表示不限速", r0.limited is False)
    check("不限速立即放行", r0.acquire() is True)
    r1 = RateLimiter(60)
    check("60 次/分 → 1 秒间隔", abs(r1.interval - 1.0) < 1e-6, str(r1.interval))
    check("描述含每分钟次数", "60 次/分" in r1.description, r1.description)
    r2 = RateLimiter(600, min_interval=2.5)
    check("手填最小间隔取较大值", abs(r2.interval - 2.5) < 1e-6, str(r2.interval))
    r3 = RateLimiter(6)                       # 10 秒一次
    r3.acquire()
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    t0 = time.time()
    got = r3.acquire(stop.is_set)
    check("限速等待可被取消", got is False and time.time() - t0 < 2.0, f"{got}")

    print(f"\n结果：{ok} 通过，{fail} 失败")
    print(f"临时目录：{tmp}")
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
