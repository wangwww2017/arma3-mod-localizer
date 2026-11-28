"""翻译引擎：提示词构建、占位符保护、批量并发、失败重试、断点缓存。

设计要点
--------
1. **占位符保护**：把 %1 / <br/> / [tag] / {{token}} / $var 等替换成 <phN>，
   模型只看到稳定的 XML 标签，输出后再还原并校验次数，避免占位符被吃掉。
2. **批量 + 并发**：一次请求多条，降低 token 消耗与延迟；worker 数可调。
3. **失败降级**：批次失败自动重试 → 剩余条目拆成单条兜底 → 仍失败则标记，
   不会拖累整批。
4. **断点缓存**：按 (模型, 原文) 哈希缓存，重复扫描或中断续跑都不重复花钱。
"""
from __future__ import annotations

import hashlib
import json
import queue
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from .config import data_file
from .providers import OpenAICompatProvider

# ---------------------------------------------------------------- 提示词

SYSTEM_PROMPT = (
    "你是资深军事模拟游戏本地化专家，长年为《武装突袭3》(Arma 3)、《DayZ》"
    "这类波西米亚互动引擎游戏的模组做简体中文本地化，熟悉北约与解放军军语、"
    "班组战术、武器装备型号和任务简报的写法。"
    "你的任务是把模组里的界面、任务与提示文本译成简体中文。"
    "你只输出 JSON 数组，不写任何解释，不用 Markdown 代码块，不加前后缀。"
)

# 规则版本：规则一改，旧缓存就必须作废，否则新规则永远不生效
RULES_VERSION = "2026-11-28-r4"

RULES = """【角色与总要求】
- 把每条文本当成玩家在游戏里会看到的界面文字来译：术语准确、语气克制、简洁直接，不写成解说。
- **整句必须译成中文。** 除下面第 1~3 组列出的保留对象外，译文里不得留下连续两个以上的英文单词，
  更不得把原文的英文短语整段搬进译文。
  反例：NATO 111th Infantry Division initiates a new operation in the North of Altis
  错译：NATO 111th Infantry Division在Altis北部发起新的行动
  正确：北约第111步兵师在 Altis 北部发起新的行动
- 不确定的军事缩写优先保留英文原缩写（SOP、ROE、HVT），不要臆造中文全称。

【绝对原样保留，一律不翻译、不改写、不调整顺序】
1. 代码与脚本：SQF 语句（如 hint "x";、player sideChat …）、类名/宏/函数名
   （#include、#define、fnc_xxx、BIS_fnc_xxx）、变量（_this、_x、_unit）、运算符与括号结构。
2. 受保护标记与格式占位符：<ph0> 这类标记、%1/%s/{0}、<br/>、[STR_xxx]、\\n。
3. 文件与链接：路径（\\addons\\data\\x.paa）、扩展名、URL、邮箱、Steam ID。
4. 命名标识：全大写下划线名（STR_、ACE_medical_）、以 _ 开头的名字。

【专有名词：保留英文原拼写，不音译、不意译、不改大小写】
5. 地名与地形：岛屿、城镇、村庄、机场、港口、山丘、道路、基地的**专名部分**原样保留。
   Altis、Stratis、Malden、Tanoa、Kavala、Pyrgos、Sofia、Frini、Telos、Oreokastro、
   Agios Dionysios、Kore、Neochori —— 一律写英文原拼写，**禁止音译**
   （不许写「弗里尼」「卡瓦拉」「索菲亚」）。
   地名后面的通名照译：Altis Airport → Altis 机场，Kavala Harbour → Kavala 港，
   the city of Frini → Frini 城（不要写「Frini 城市」）。
6. 人名与呼号：Ryan、Miller、Jorge、Athan、Bravo 2-3、1-1-Alpha、Reaper、Actual、Overlord。
   句中出现、首字母大写的词基本都是专名（人名/地名/代号），一律保留英文原拼写；
   拿不准的时候保留英文比音译成汉字安全。
7. 行动代号、计划代号、绰号：Operation Arrowhead、Broken Arrow、Red Harvest。
8. 武器、载具、装备型号：M4A1、AK-74M、Mk18、MX、Katiba、BTR-80、UH-60M、C-130J、
   T-72、RPG-7、Mk6、Zubr。
9. 口径与弹种：5.56 mm、7.62×39 mm、40 mm、.50 cal、12.7 mm。
10. 波西米亚引擎的虚构阵营与组织缩写：AAF、CSAT、FIA、CTRG、IDAP、Syndikat、LDF。
    （NATO 译「北约」，UN 译「联合国」，这两个有通行中文名，按第 12 条办。）
11. 品牌、平台、产品名：Steam、Arma 3、Arma 3 Apex、ELEVAN Labs。

【必须译成中文（即使看着像专名也要译）】
12. 编制与番号：Fireteam 火力组、Squad 班、Platoon 排、Company 连、Battalion 营、
    Regiment 团、Brigade 旅、Division 师、Corps 军、Special Forces 特种部队。
    **带序号的番号要整体译**：111th Infantry Division → 第111步兵师，
    1st Battalion → 第1营，3rd Special Forces Group → 第3特种部队大队。
    NATO → 北约，UN → 联合国。
13. 军衔与职务：Private 列兵、Corporal 下士、Sergeant 中士、Lieutenant 少尉、
    Captain 上尉、Major 少校、Colonel 上校、General 将军；Squad Leader 班长、
    Commander 指挥官、Operator 特战队员。
14. 普通名词、动词、形容词一律译：airport 机场、ambush 伏击、assault 突击、
    outpost 前哨、beachhead 滩头阵地、casualty 伤亡、extraction 撤离、hostile 敌对目标。
15. 常用缩写：APC 装甲运兵车、IFV 步兵战车、MBT 主战坦克、AT 反坦克、AA 防空、
    CAS 近距空中支援、FOB 前沿作战基地、HVT 高价值目标、LZ 着陆区、EVAC 撤离、
    NVG 夜视仪、IED 简易爆炸装置、CQB 室内近战、ROE 交战规则、SOP 标准作业程序。

【写法与格式】
16. 中文与保留的英文之间留一个半角空格：在 Altis 北部、由 FIA 提供、M4A1 步枪；
    英文与中文标点之间不留空格。
17. 同一个专名在全篇写法必须一致；原文若把地名写成了中文音译，按第 5 条改回英文原拼写。
18. 译文不超过原文的 1.6 倍；按钮/菜单/HUD 条目尽量不超过 12 字。
19. 保持原有换行与分段；原文没有句末标点就不要加，原文有感叹号、问号要保留语气。
20. 不添加原文没有的信息：不解释、不加注、不补主语、不写「（意为…）」。
21. 原文已是中文的原样返回；纯数字、纯符号、纯型号的条目返回空字符串 ""。
22. 同一原文在多个条目出现时给出相同译文，保持一致。"""


# 内置术语表：只给「必须统一」的硬骨头，用户自己的术语表优先（同名直接覆盖）。
# 地名映射到自身 = 强制保留英文原拼写，避免模型自作主张音译成「弗里尼」。
# 只在请求里出现时才随提示词发出，不占额外 token。
DEFAULT_GLOSSARY: dict[str, str] = {
    # --- 地名：保留英文（映射到自身） ---
    "Altis": "Altis", "Stratis": "Stratis", "Malden": "Malden", "Tanoa": "Tanoa",
    "Livonia": "Livonia", "Enoch": "Enoch", "Everon": "Everon", "Weferlingen": "Weferlingen",
    "Kavala": "Kavala", "Pyrgos": "Pyrgos", "Sofia": "Sofia", "Athira": "Athira",
    "Neochori": "Neochori", "Telos": "Telos", "Oreokastro": "Oreokastro", "Frini": "Frini",
    "Kalithea": "Kalithea", "Zaros": "Zaros", "Chalkeia": "Chalkeia", "Kore": "Kore",
    "Panochori": "Panochori", "Molos": "Molos", "Gravia": "Gravia", "Dorida": "Dorida",
    "Abdera": "Abdera", "Syrta": "Syrta", "Nifi": "Nifi", "Ioannina": "Ioannina",
    "Agios Dionysios": "Agios Dionysios", "Agia Marina": "Agia Marina",
    # --- 阵营缩写：保留英文 ---
    "AAF": "AAF", "CSAT": "CSAT", "FIA": "FIA", "CTRG": "CTRG", "IDAP": "IDAP",
    # --- 编制与军衔：必须统一成中文 ---
    "Fireteam": "火力组", "Squad": "班", "Platoon": "排", "Company": "连",
    "Battalion": "营", "Regiment": "团", "Brigade": "旅", "Division": "师",
    "NATO": "北约",
    "Private": "列兵", "Corporal": "下士", "Sergeant": "中士", "Lieutenant": "少尉",
    "Captain": "上尉", "Major": "少校", "Colonel": "上校", "General": "将军",
}


def rules_signature(extra_rules: str = "") -> str:
    """规则指纹，用于区分不同规则下的译文缓存。

    内置规则也算进指纹：改了 RULES（例如新增专名政策）就必须另算一份缓存，
    否则旧译文会被原样复用，新规则等于没改。RULES_VERSION 变更即整体失效。
    """
    text = (extra_rules or "").strip()
    h = hashlib.sha1()
    h.update(RULES_VERSION.encode("utf-8"))
    if text:
        h.update(b"\x00")
        h.update(text.encode("utf-8"))
    return h.hexdigest()[:10]


def _term_hit(term: str, text: str) -> bool:
    """术语是否命中原文。

    纯 ASCII 术语按词边界匹配（Squad 不会命中 Squadron、Company 不会命中 companion）；
    含中文的术语按子串匹配（中文没有词边界）。
    """
    if not term or not text:
        return False
    if term.isascii():
        pat = rf"(?<![A-Za-z0-9_]){re.escape(term)}(?![A-Za-z0-9_])"
        return re.search(pat, text, re.IGNORECASE) is not None
    return term in text


def build_user_prompt(
    payload: list[dict],
    glossary_hits: list[tuple[str, str]],
    extra_rules: str = "",
) -> str:
    lines: list[str] = []
    if glossary_hits:
        lines.append("【术语表（原文 => 标准译名，命中时必须采用）】")
        for src, dst in glossary_hits:
            lines.append(f"{src} => {dst}")
        lines.append("")
    lines.append(RULES)
    extra = (extra_rules or "").strip()
    if extra:
        lines.append("")
        lines.append("【补充要求（优先级最高，与上面冲突时以此为准）】")
        lines.append(extra)
    lines.append("")
    lines.append("【待翻译词条】（JSON 数组，id 必须原样回传）")
    lines.append(json.dumps(payload, ensure_ascii=False))
    lines.append("")
    lines.append('【输出】严格输出 JSON 数组，形如 [{"id":1,"zh":"译文"}]，条数必须与输入一致。')
    return "\n".join(lines)


# ---------------------------------------------------------------- 占位符

# 结构性占位符：参与严格校验，数量一个不能多、一个不能少
_STRUCT_PATTERNS = [
    r"\{\{[^{}\n]{1,60}\}\}",                                  # {{token}}
    r"\{[A-Za-z0-9_]{1,24}\}",                                 # {0} {name}
    r"%\d{1,2}(?!\d)",                                         # Arma 的 %1 %2 %3
    r"%[-+ 0-9.#']{0,6}[0-9]{0,3}[sdifxeEgG]",                 # printf: %s %d %.2f
    r"</?[A-Za-z][\w:.-]{0,24}(?:\s[^<>\n]{0,120})?/?>",       # <br/> <font color="x">
    r"\$[A-Za-z_][\w.]*",                                      # $var
    r"\\[ntr]",                                                # \n
    r"&\w{2,8};",                                              # &nbsp;
    r"https?://[^\s\"'<>]+",                                   # URL
]
# 方括号标记 [F3] [ACE]：中文译文里本来就可能出现方括号（如「[王牌]」），
# 内容不能比原文少，但不去比较内容，否则「[ACE] Reload」→「[王牌] 装填」会被误杀
_BRACKET_PATTERN = r"\[[^\[\]\n]{1,80}\]"

_STRUCT_RE = re.compile("|".join(f"(?:{p})" for p in _STRUCT_PATTERNS), re.IGNORECASE)
_BRACKET_RE = re.compile(_BRACKET_PATTERN)
_PH_RE = re.compile(
    "|".join(f"(?:{p})" for p in _STRUCT_PATTERNS + [_BRACKET_PATTERN]), re.IGNORECASE
)
# 容忍 <PH0> / < ph0 > / ＜ph0＞ / &lt;ph0&gt; 这些变形，统一成 <phN>
_TOKEN_RE = re.compile(r"<\s*ph\s*(\d{1,3})\s*>", re.IGNORECASE)


def _norm_tokens(text: str) -> str:
    """把模型输出里各种 token 变形归一成 <phN>。"""
    t = text.replace("\uff1c", "<").replace("\uff1e", ">")          # ＜ ＞
    t = re.sub(r"&lt;\s*ph\s*(\d{1,3})\s*&gt;", r"<ph\1>", t, flags=re.IGNORECASE)
    return _TOKEN_RE.sub(lambda m: f"<ph{m.group(1)}>", t)


def _multiset_diff(a: list[str], b: list[str]) -> list[str]:
    """a 有而 b 没有的部分（按计数算）。"""
    left = list(b)
    out: list[str] = []
    for x in a:
        if x in left:
            left.remove(x)
        else:
            out.append(x)
    return out


def protect(text: str) -> tuple[str, dict[str, str]]:
    """把受保护片段替换为 <phN>，返回 (掩码文本, token->原文映射)。"""
    mapping: dict[str, str] = {}
    out: list[str] = []
    last = 0
    for m in _PH_RE.finditer(text):
        out.append(text[last:m.start()])
        token = f"<ph{len(mapping)}>"
        mapping[token] = m.group(0)
        out.append(token)
        last = m.end()
    out.append(text[last:])
    return "".join(out), mapping


def restore_ex(text: str, mapping: dict[str, str]) -> tuple[str | None, str]:
    """还原占位符，返回 (译文, 失败原因)；成功时原因为空串。

    两种写法都接受：
      1. 模型保留 <ph0> 标记 —— 按映射还原；
      2. 模型自己把 <ph0> 换回 %1 / <br/> 写出来 —— 只要数量对得上，同样算通过。
    只校验「结构性占位符」的多重集，方括号类只要求数量不减少。
    """
    if not mapping:
        return text, ""

    norm = _norm_tokens(text)
    for token, original in mapping.items():
        if norm.count(token) > 1:
            return None, f"占位符重复：{original}"

    out = _TOKEN_RE.sub(lambda m: mapping.get(f"<ph{m.group(1)}>", m.group(0)), norm)
    if _TOKEN_RE.search(out):  # 出现了原文没有的编号
        return None, "出现多余的占位符编号"

    # 原文的结构性占位符：方括号里也可能藏着（如 [%1ml]），要一并算进来
    src = sorted(_STRUCT_RE.findall(" ".join(mapping.values())))
    got = sorted(_STRUCT_RE.findall(out))
    if src != got:
        missing = _multiset_diff(src, got)
        if missing:
            return None, "缺少占位符 " + "、".join(dict.fromkeys(missing))
        extra = _multiset_diff(got, src)
        return None, "多出占位符 " + "、".join(dict.fromkeys(extra))

    need_br = len(_BRACKET_RE.findall("".join(mapping.values())))
    if len(_BRACKET_RE.findall(out)) < need_br:
        return None, "方括号标记被删掉（[F3]、[ACE] 这类要原样保留）"
    return out, ""


def restore(text: str, mapping: dict[str, str]) -> str | None:
    """还原占位符；数量或内容不一致返回 None（判定为该条失败）。"""
    fixed, _ = restore_ex(text, mapping)
    return fixed


def autofix(src: str, text: str, mapping: dict[str, str]) -> tuple[str | None, str]:
    """尽力把模型漏掉/多写的占位符补正，返回 (修好的译文, 做了什么)。

    只在重试仍然失败时兜底用：
      - 多出来的占位符直接删掉；
      - 缺的按原文位置补（原文以它开头就补到句首，否则补到句尾）。
    补出来的位置可能不理想，所以调用方要把「做了什么」显示给用户核对。
    """
    if not mapping or not (text or "").strip():
        return None, ""

    norm = _norm_tokens(text)
    out = _TOKEN_RE.sub(lambda m: mapping.get(f"<ph{m.group(1)}>", m.group(0)), norm)
    if _TOKEN_RE.search(out):          # 越界编号，直接抹掉
        out = _TOKEN_RE.sub("", out)

    src_strict = sorted(_STRUCT_RE.findall(" ".join(mapping.values())))
    notes: list[str] = []

    # 1) 多写的占位符：删掉（每个值只保留原文需要的次数）
    if len(_STRUCT_RE.findall(out)) > len(src_strict):
        pool = list(src_strict)
        dropped: list[str] = []

        def _keep(m: re.Match) -> str:  # type: ignore[type-arg]
            val = m.group(0)
            if val in pool:
                pool.remove(val)
                return val
            dropped.append(val)
            return ""

        out = _STRUCT_RE.sub(_keep, out)
        out = re.sub(r"[ \t]{2,}", " ", out).strip()
        if dropped:
            notes.append("删掉多余的 " + "、".join(dict.fromkeys(dropped)))

    # 2) 漏掉的占位符：补回去
    for missing in _multiset_diff(src_strict, _STRUCT_RE.findall(out)):
        if src.lstrip().startswith(missing):
            out = f"{missing}{out}" if missing.endswith(">") else f"{missing} {out}"
        else:
            out = f"{out}{missing}" if missing.startswith("<") else f"{out} {missing}"
        out = out.strip()
        notes.append(f"补上 {missing}")

    # 3) 方括号标记被删：按原文补回
    src_br = _BRACKET_RE.findall(" ".join(mapping.values()))
    lack = len(src_br) - len(_BRACKET_RE.findall(out))
    for br in src_br[: max(0, lack)]:
        if src.lstrip().startswith(br):
            out = f"{br} {out}".strip()
        else:
            out = f"{out} {br}".strip()
        notes.append(f"补上 {br}")

    fixed, _why = restore_ex(out, mapping)
    if fixed is None:
        return None, ""
    return fixed, "；".join(notes)


def _tags_only(why: str) -> bool:
    """失败原因里缺/多的占位符是不是只有 <tag> 这类格式标记。

    GLM 这类模型看到 "<ph0>你已被发现！<ph1>" 会当成没用的标签直接删掉。
    这类丢失按原文位置补回是确定正确的（开头/结尾各一个），
    不值得为它再花两次请求重试。
    """
    head, _, rest = why.partition(" ")
    if head not in ("缺少占位符", "多出占位符") or not rest:
        return False
    items = [x for x in rest.split("、") if x]
    return bool(items) and all(x.startswith("<") and x.endswith(">") for x in items)


# 任意 Unicode 文字（含俄文、日文假名、韩文、汉字），不含数字、标点与空白
_TEXT_CHAR_RE = re.compile(r"[^\W\d_]", re.UNICODE)
# 抹掉引擎标签、占位符、实体与 URL，剩下的才算「真正要翻译的文字」
_TEXT_STRIP_RE = re.compile(
    r"<[^<>\n]{0,200}>"
    r"|%\{?\d{1,2}\}?"
    r"|\{[A-Za-z0-9_]{1,24}\}"
    r"|&\w{2,8};"
    r"|https?://[^\s\"'<>]+"
)


def has_translatable_text(src: str) -> bool:
    """原文里是否还有需要翻译的文字。

    旧实现只认「连续两个 ASCII 字母」，俄文/日文原文、以及 ``M4A1``
    这种字母被数字隔开的条目会被误判成非文本而静默跳过。
    纯数字、纯符号、只有标签/占位符的条目仍返回 False。
    """
    cleaned = _TEXT_STRIP_RE.sub(" ", src or "")
    return bool(_TEXT_CHAR_RE.search(cleaned))


# ---------------------------------------------------------------- 漏翻检测

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# 译文里连续的英文片段（不能跨中文，所以只会命中「整段英文」）
_EN_RUN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’\-]*(?:[ \t]+[A-Za-z0-9][A-Za-z0-9'’\-]*)*")
# 检测前先抹掉标签与占位符，<font color="#ff6666"> 这种会被当成英文片段
_LINT_STRIP_RE = re.compile(
    r"<[^<>\n]{0,200}>"                                        # HTML / 引擎标签
    r"|%\{?\d{1,2}\}?"                                         # %1 %{1}
    r"|\{[A-Za-z0-9_]{1,24}\}"                                 # {0} {name}
    r"|&\w{2,8};"                                              # &nbsp;
    r"|https?://[^\s\"'<>]+",                                  # URL
)

# 这些词出现在译文里，说明整段英文没译。
# 刻意**不包含**地名、呼号、型号、阵营缩写（Altis / Bravo / M4A1 / AAF），
# 它们本来就该保留英文；也不含 Operation（行动代号按规则保留英文）。
_MUST_CN = frozenset("""
the a an of and or in on at to from with without for by as is are was were be been being
has have had do does did will would can could should must may might
this that these those it its you your we our they their him his her he she
not no all any some more most other another each every both few many much such own same
than then when where while if but so because before after during until again also only
very too just now here there up down out off into onto about across through between
around near against along behind beyond above below
infantry division battalion regiment brigade platoon squad company corps artillery armor
marine marines soldier soldiers commander sergeant corporal lieutenant captain major
colonel general private officer officers team teams unit units
enemy enemies hostile hostiles target targets objective objectives mission missions
attack assault ambush defend defense defence capture destroy secure rescue extract
extraction evacuate retreat advance patrol convoy checkpoint outpost base
village town city road bridge hill forest airfield airport harbour harbor port
weapon weapons rifle pistol ammo ammunition magazine grenade launcher missile
vehicle vehicles truck helicopter chopper tank boat plane jet drone radar radio
supply supplies equipment gear medical wounded injured casualty casualties
civilian civilians hostage hostages intel intelligence report reports
contact copy roger wait hold move take make need want know think see look find
keep stay leave come help call send fire shoot reload cover watch check clear
first last next new old good bad big small long short fast slow left right
north south east west day night time hour minute today tomorrow yesterday
dead alive kill killed die died hit miss
""".split())


def _is_acronym(word: str) -> bool:
    """全大写的短词按缩写处理（AT、NO、IN 这类不是漏翻）。"""
    return 2 <= len(word) <= 5 and word.isalpha() and word.isupper()


def lint_zh(zh: str) -> str:
    """检查译文里有没有整段没译的英文。返回原因；空串表示通过。

    只认「该译却没译」的实词与虚词：the/of/and、军衔、编制、常见动词名词。
    地名、呼号、行动代号、武器型号、阵营缩写都不在表里，不会被误杀；
    全大写短词按缩写放过（AT Depot 里的 AT 是反坦克，不是介词）。
    """
    text = _LINT_STRIP_RE.sub(" ", zh or "")
    for m in _EN_RUN_RE.finditer(text):
        run = m.group(0).strip()
        words = [w.strip("'’-") for w in run.split()]
        words = [w for w in words if w]
        if not words:
            continue
        hit = next(
            (w for w in words if w.lower() in _MUST_CN and not _is_acronym(w)), ""
        )
        if hit:
            return f"「{run}」里的 {hit.lower()} 没译"
        if len(words) >= 4 and any(c.isalpha() for c in run):
            return f"「{run}」像整段英文没译"
    return ""


# 中文与拉丁字母之间补半角空格：模型（尤其小模型）几乎不会自觉加，
# 与其在提示词里反复求它，不如在这里确定性处理。
_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
_LATIN_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.'’\-]*[A-Za-z0-9]|[A-Za-z0-9]")


def _pad_latin(m: "re.Match[str]") -> str:
    token = m.group(0)
    # 纯数字不加空格：「第111步兵师」保持原样
    if not any(c.isalpha() for c in token):
        return token
    text, s, e = m.string, m.start(), m.end()
    left = " " if s > 0 and _CJK_CHAR.match(text[s - 1]) else ""
    right = " " if e < len(text) and _CJK_CHAR.match(text[e]) else ""
    return f"{left}{token}{right}"


def space_latin(text: str) -> str:
    """在中文与英文（含型号里的数字，如 M4A1 步枪）之间补一个半角空格，幂等。

    纯数字不处理，也不合并原有空格——菜单里靠连续空格对齐的内容不能被改。
    """
    if not text:
        return text
    return _LATIN_TOKEN.sub(_pad_latin, text)


def _brief(text: str, limit: int = 60) -> str:
    """日志里用的单行摘要。"""
    s = re.sub(r"\s+", " ", (text or "").replace("\r", " ").replace("\n", " ⏎ "))
    return s if len(s) <= limit else s[: limit - 1] + "…"


# ---------------------------------------------------------------- JSON 解析


def _strip_fence(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    return text


def _fix_json(text: str) -> str:
    text = re.sub(r",\s*([\]}])", r"\1", text)
    return text.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")


def parse_items(raw: str) -> list[dict]:
    """从模型输出里尽量榨出 JSON 数组。"""
    if not raw or not raw.strip():
        raise ValueError("模型返回空文本")
    text = _strip_fence(raw)

    start, end = text.find("["), text.rfind("]")
    if start != -1 and end > start:
        candidates = [text[start:end + 1], _fix_json(text[start:end + 1])]
        for cand in candidates:
            try:
                data = json.loads(cand)
            except Exception:
                continue
            if isinstance(data, list):
                return [d for d in data if isinstance(d, dict)]

    # 兜底：逐行抓 {"id":..,"zh":".."}
    pairs: list[dict] = []
    for m in re.finditer(r"\{[^{}]*\}", text):
        try:
            obj = json.loads(_fix_json(m.group(0)))
        except Exception:
            continue
        if isinstance(obj, dict) and ("id" in obj or "ID" in obj):
            pairs.append(obj)
    if pairs:
        return pairs
    raise ValueError(f"无法解析模型输出：{text[:160]}")


# ---------------------------------------------------------------- 缓存


class TranslationCache:
    """按 (模型, 原文) 哈希缓存译文，支持跨会话续跑。"""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or data_file("cache.json")
        self.data: dict[str, str] = {}
        self._lock = threading.Lock()
        self._pending = 0
        self._last_save = time.time()
        self.load()

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.data = {str(k): str(v) for k, v in raw.items()}
        except Exception:
            self.data = {}

    def get(self, key: str) -> str | None:
        with self._lock:
            return self.data.get(key)

    def put(self, key: str, value: str) -> None:
        with self._lock:
            if self.data.get(key) == value:
                return
            self.data[key] = value
            self._pending += 1
            need_save = self._pending >= 20 or (time.time() - self._last_save) > 5
        if need_save:
            self.save()

    def save(self) -> None:
        with self._lock:
            snapshot = dict(self.data)
            self._pending = 0
            self._last_save = time.time()
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        except Exception:
            pass

    @staticmethod
    def key_for(model: str, src: str, rules_sig: str = "") -> str:
        """缓存键：模型 + 原文 + 规则指纹。

        规则（含内置规则版本）会影响译文措辞，一变就必须另算一份，
        否则会复用旧规则下的结果。rules_sig 为空时退化成「模型+原文」，
        只为兼容外部直接调用；引擎自己永远带指纹。
        """
        h = hashlib.sha1()
        h.update((model or "unknown").encode("utf-8"))
        h.update(b"\x00")
        h.update(src.encode("utf-8"))
        if rules_sig:
            h.update(b"\x00")
            h.update(rules_sig.encode("utf-8"))
        return h.hexdigest()[:24]


# ---------------------------------------------------------------- 引擎


@dataclass
class EngineStats:
    total: int = 0
    done: int = 0
    failed: int = 0
    cached: int = 0
    skipped: int = 0
    relint: int = 0     # 判定漏翻后重译并修好的条数
    cancelled: int = 0  # 用户停止后未处理的条目数（不计入失败）


# 漏翻失败的原因前缀：_single 靠它决定要不要带「补译」提示重发
LINT_TAG = "漏翻："
LINT_HINT = (
    "上一轮有词条被判为漏翻。请把英文原句完整译成中文，"
    "只保留地名、人名、呼号、行动代号、武器型号、阵营缩写的英文原拼写，"
    "其余一律译成中文，绝不要把原文的英文短语整段抄进译文。"
)


class TranslateEngine:
    def __init__(
        self,
        provider: OpenAICompatProvider,
        *,
        batch_size: int = 20,
        concurrency: int = 2,
        glossary: dict[str, str] | None = None,
        extra_rules: str = "",
        on_result: Callable[[int, str, bool], None] | None = None,
        on_error: Callable[[int, str], None] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        on_log: Callable[[str], None] | None = None,
        on_finished: Callable[[EngineStats], None] | None = None,
        cache: TranslationCache | None = None,
    ) -> None:
        self.provider = provider
        self.batch_size = max(1, int(batch_size))
        self.concurrency = max(1, int(concurrency))
        # 内置术语表打底，用户自建的覆盖同名字段
        self.glossary = {**DEFAULT_GLOSSARY, **(glossary or {})}
        self.extra_rules = (extra_rules or "").strip()
        self.rules_sig = rules_signature(self.extra_rules)
        self.on_result = on_result or (lambda *a: None)
        self.on_error = on_error or (lambda *a: None)
        self.on_progress = on_progress or (lambda *a: None)
        self.on_log = on_log or (lambda *a: None)
        self.on_finished = on_finished or (lambda *a: None)
        self.cache = cache or TranslationCache()
        self.model = provider.spec.model

        self.stats = EngineStats()
        # 占位符校验没过的条目：把模型原样译文留一份，界面上可以直接改
        self.drafts: dict[int, str] = {}
        # 自动补齐过占位符的条目：id -> 补了什么（界面上提示用户核对）
        self.autofixed: dict[int, str] = {}
        self._q: "queue.Queue[list[tuple[int, str]]]" = queue.Queue()
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._running = False

    # ---------- 对外 ----------
    @property
    def running(self) -> bool:
        return self._running

    def cancel(self) -> None:
        self._cancel.set()
        self.on_log("已请求停止：等待当前批次完成…")

    def start(self, tasks: Iterable[tuple[int, str]]) -> None:
        if self._running:
            raise RuntimeError("引擎已在运行")
        self._cancel.clear()
        self.stats = EngineStats()
        self._running = True
        # 让 provider 在限速/重试等待中也能感知「停止」
        try:
            self.provider.should_cancel = self._cancel.is_set
        except AttributeError:
            pass

        pending: list[tuple[int, str]] = []
        for idx, src in tasks:
            if self._cancel.is_set():
                break
            if not has_translatable_text(src):
                self.stats.skipped += 1
                self.stats.total += 1
                self.stats.done += 1
                continue
            self.stats.total += 1
            cached = self.cache.get(TranslationCache.key_for(self.model, src, self.rules_sig))
            if cached and not lint_zh(cached):
                self.stats.cached += 1
                self.stats.done += 1
                # 缓存里可能存着早期版本没加空格的结果，出口统一修一遍
                self.on_result(idx, space_latin(cached), True)
                continue
            pending.append((idx, src))

        if self.stats.cached:
            self.on_log(f"命中缓存 {self.stats.cached} 条，跳过 {self.stats.skipped} 条非文本条目")
        if not pending:
            self.on_log("没有需要翻译的条目。")
            self._running = False
            self.on_finished(self.stats)
            return

        batches = [
            pending[i:i + self.batch_size] for i in range(0, len(pending), self.batch_size)
        ]
        for b in batches:
            self._q.put(b)

        workers = min(self.concurrency, len(batches))
        self.on_log(
            f"开始翻译：{len(pending)} 条 / {len(batches)} 批，"
            f"批大小 {self.batch_size}，并发 {workers}，模型 {self.model or '(未选)'}"
        )
        limiter = getattr(self.provider, "limiter", None)
        if limiter is not None and limiter.limited:
            self.on_log(f"限速：{limiter.description}（免费额度默认设置，可在「翻译设置 → 调用速率」修改）")
        if self.extra_rules:
            self.on_log(f"已附加自定义翻译要求（{len(self.extra_rules)} 字），与内置规则冲突时以它为准")
        self._threads = [
            threading.Thread(target=self._worker, name=f"tr-{i}", daemon=True)
            for i in range(workers)
        ]
        for t in self._threads:
            t.start()
        threading.Thread(target=self._supervise, daemon=True).start()

    # ---------- 内部 ----------
    def _supervise(self) -> None:
        for t in self._threads:
            t.join()
        self.cache.save()
        # 用户停止后，队列里剩余的批次不会再走 _succeed/_fail；
        # 旧逻辑让 done < total 却照样回调 on_finished，进度条卡在半截。
        # 这里把差额记为 cancelled 并补齐进度，不逐条刷失败日志。
        with self._lock:
            left = self.stats.total - self.stats.done
            if self._cancel.is_set() and left > 0:
                self.stats.cancelled = left
                self.stats.done = self.stats.total
        if self.stats.cancelled:
            self.on_log(f"已停止，{self.stats.cancelled} 条未处理（不计入失败）")
            self.on_progress(self.stats.done, self.stats.total)
        self._running = False
        limiter = getattr(self.provider, "limiter", None)
        if limiter is not None and limiter.limited and limiter.requests:
            self.on_log(
                f"本次共发出 {limiter.requests} 次请求，限速等待累计 {limiter.waited:.0f} 秒"
            )
        self.on_finished(self.stats)

    def _worker(self) -> None:
        while not self._cancel.is_set():
            try:
                batch = self._q.get(timeout=0.3)
            except queue.Empty:
                break
            try:
                self._process(batch)
            except Exception as exc:  # 防御：worker 不应因单批异常退出
                for idx, _ in batch:
                    self._fail(idx, str(exc))
            finally:
                self._q.task_done()

    def _process(self, batch: list[tuple[int, str]]) -> None:
        remaining = list(batch)
        # 占位符不合格的条目：整批重发没意义（其他条已经成功），单独兜底
        deferred: list[tuple[int, str]] = []
        reasons: dict[int, str] = {}
        linted: set[int] = set()      # 被判漏翻、正在补译的条目
        last_err = ""
        for attempt in range(1, 4):
            if not remaining or self._cancel.is_set():
                break
            hint = LINT_HINT if linted else ""
            try:
                got, why = self._call(remaining, hint=hint)
            except Exception as exc:
                last_err = str(exc)
                self.on_log(f"第 {attempt}/3 次批次失败（{len(remaining)} 条）：{last_err}")
                time.sleep(min(6.0, 1.2 * attempt))
                continue

            src_map = dict(remaining)
            for idx, zh in got.items():
                src = src_map.get(idx, "")
                if src:
                    self.cache.put(TranslationCache.key_for(self.model, src, self.rules_sig), zh)
                if idx in linted:
                    linted.discard(idx)
                    with self._lock:
                        self.stats.relint += 1
                self._succeed(idx, zh)
                reasons.pop(idx, None)

            pending = [(i, s) for i, s in remaining if i not in got]
            reasons.update(why)
            # 漏翻的整批带提示重发更省；占位符不合格的留到后面单条兜底
            lint_bad = {i for i, r in why.items() if r.startswith(LINT_TAG)}
            linted |= lint_bad
            deferred.extend([(i, s) for i, s in pending if i in why and i not in lint_bad])
            remaining = [(i, s) for i, s in pending if i not in why or i in lint_bad]
            if not remaining:
                break
            if got:
                self.on_log(f"批次部分成功：{len(got)} 条，剩余 {len(remaining)} 条重试")

        if not self._cancel.is_set():
            for idx, src in remaining + deferred:
                if self._cancel.is_set():
                    break
                self._single(idx, src, reasons.get(idx) or last_err)

    def _single(self, idx: int, src: str, last_err: str) -> None:
        err = last_err
        for _ in range(2):
            if self._cancel.is_set():
                return
            hint = LINT_HINT if err.startswith(LINT_TAG) else ""
            try:
                got, why = self._call([(idx, src)], hint=hint)
            except Exception as exc:
                err = str(exc)
                time.sleep(1.0)
                continue
            if idx in got:
                self.cache.put(TranslationCache.key_for(self.model, src, self.rules_sig), got[idx])
                if hint:
                    with self._lock:
                        self.stats.relint += 1
                self._succeed(idx, got[idx])
                return
            err = why.get(idx) or "模型未返回该条目"
            time.sleep(0.5)

        # 重试仍不合格：漏翻的宁可留半成品（大部分已译），占位符的试着自动补齐
        draft = self.drafts.get(idx, "")
        if err.startswith(LINT_TAG) and draft:
            self.autofixed[idx] = (
                f"漏翻没改干净（{err[len(LINT_TAG):]}），建议手工核对"
            )
            # 不写缓存：这类结果不达标，别被当成标准译法复用
            self._succeed(idx, draft)
            self.on_log(f"漏翻保留草稿 #{idx}：{self.autofixed[idx]}｜原文：{_brief(src)}")
            return
        if draft and self._autofix(idx, src, draft):
            return
        self._fail(idx, err or "翻译失败")

    def _autofix(self, idx: int, src: str, draft: str) -> bool:
        """兜底：把模型漏掉的占位符补回去，成功返回 True。"""
        masked, mapping = protect(src)
        fixed, note = autofix(src, draft, mapping)
        if fixed is None:
            return False
        self.autofixed[idx] = note or "已自动补齐占位符"
        # 特意不写缓存：补齐只是权宜结果，位置可能不对，不该被当成标准译法复用
        self._succeed(idx, fixed)
        self.on_log(f"已自动补齐 #{idx}：{self.autofixed[idx]}｜原文：{_brief(src)}")
        return True

    def _call(
        self, batch: list[tuple[int, str]], hint: str = ""
    ) -> tuple[dict[int, str], dict[int, str]]:
        """返回 (成功的 id->译文, 失败的 id->原因)。

        hint 只对这一次请求生效（补译提示），不会写进配置。
        """
        payload: list[dict] = []
        maps: dict[int, dict[str, str]] = {}
        srcs: dict[int, str] = {}
        for idx, src in batch:
            masked, mapping = protect(src)
            payload.append({"id": idx, "src": masked})
            maps[idx] = mapping
            srcs[idx] = src

        hits = self._pick_glossary(payload)
        rules = self.extra_rules
        if hint:
            rules = f"{rules}\n{hint}".strip() if rules else hint
        prompt = build_user_prompt(payload, hits, rules)
        raw = self.provider.chat(SYSTEM_PROMPT, prompt)
        items = parse_items(raw)

        out: dict[int, str] = {}
        reasons: dict[int, str] = {}
        for obj in items:
            raw_id = obj.get("id", obj.get("ID"))
            try:
                i = int(str(raw_id).strip())
            except (TypeError, ValueError):
                continue
            zh = obj.get("zh") or obj.get("translation") or obj.get("target") or ""
            zh = str(zh).strip()
            if i not in maps:
                continue
            if not zh:
                # 提示词允许模型对「纯数字 / 纯符号」返回空串，表示原样保留。
                # 旧逻辑把它静默丢掉，条目会一路重试到单条兜底，白耗 5 次请求。
                if not has_translatable_text(srcs[i]):
                    out[i] = space_latin(srcs[i])
                    continue
                reasons[i] = "模型返回空译文"
                self.on_log(f"空译文 #{i}：原文：{_brief(srcs[i])}")
                continue
            fixed, why = restore_ex(zh, maps[i])
            if fixed is None:
                # 只有格式标签丢失时，按原文位置补回是确定的，不重试直接收
                if _tags_only(why):
                    patch, note = autofix(srcs[i], zh, maps[i])
                    if patch is not None and not lint_zh(patch):
                        self.autofixed[i] = note or "已补回格式标记"
                        out[i] = space_latin(patch)
                        self.on_log(f"格式标记被模型删掉，已补回 #{i}：{note}")
                        continue
                reasons[i] = why
                self.drafts[i] = zh
                self.on_log(f"占位符校验未通过 #{i}：{why}｜原文：{_brief(srcs[i])}")
                continue
            gap = lint_zh(fixed)
            if gap:
                reasons[i] = LINT_TAG + gap
                self.drafts[i] = fixed
                self.on_log(f"漏翻 #{i}：{gap}｜原文：{_brief(srcs[i])}")
                continue
            out[i] = space_latin(fixed)
        return out, reasons

    def _pick_glossary(self, payload: list[dict]) -> list[tuple[str, str]]:
        """挑出本批里真正命中的术语，最多 40 条，没命中的不发（省 token）。"""
        if not self.glossary:
            return []
        items = [(k, v) for k, v in self.glossary.items() if k.strip() and v.strip()]
        if not items:
            return []
        text = "\n".join(str(p.get("src", "")) for p in payload)
        hits = [(k, v) for k, v in items if _term_hit(k, text)]
        if len(hits) > 40:
            # 超量时优先长词（更具体），避免一堆短词把名额占满
            hits.sort(key=lambda kv: -len(kv[0]))
            hits = hits[:40]
        return hits

    def _succeed(self, idx: int, zh: str) -> None:
        # 所有译文出口都过一遍中英空格修正
        zh = space_latin(zh)
        with self._lock:
            self.stats.done += 1
            done = self.stats.done
        self.on_result(idx, zh, False)
        self.on_progress(done, self.stats.total)

    def _fail(self, idx: int, msg: str) -> None:
        with self._lock:
            self.stats.failed += 1
            self.stats.done += 1
            done = self.stats.done
        self.on_error(idx, msg)
        self.on_progress(done, self.stats.total)
