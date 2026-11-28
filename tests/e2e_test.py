"""端到端联调：用本地 mock 服务模拟 LM Studio / 智谱 的 OpenAI 兼容接口。

它验证的是真实链路：扫描 → 组批 → 并发请求 → JSON 解析 → 占位符还原
→ 写回文件，而不是只测单个函数。

运行：
    python tests/e2e_test.py
不需要联网，也不需要真实模型。
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# 测试放在 tests/ 下，项目根目录是上一层
tests_dir = Path(__file__).resolve().parent
BASE = tests_dir.parent
sys.path.insert(0, str(BASE))

from core import stringtable as st  # noqa: E402
from core.engine import TranslateEngine, TranslationCache  # noqa: E402
from core.providers import OpenAICompatProvider, ProviderSpec  # noqa: E402
from core.rate import RateLimiter  # noqa: E402

SAMPLE = """<?xml version="1.0" encoding="utf-8"?>
<Project name="E2E">
    <Package name="E2E">
        <Key ID="STR_1"><Original>Reload your weapon</Original><English>Reload your weapon</English></Key>
        <Key ID="STR_2"><Original>Switch to %1 and press [F3]</Original><English>Switch to %1 and press [F3]</English></Key>
        <Key ID="STR_3"><Original>M4A1 carbine, 5.56 mm</Original><English>M4A1 carbine, 5.56 mm</English></Key>
        <Key ID="STR_4"><Original>Break&lt;br/&gt;line {0}</Original><English>Break&lt;br/&gt;line {0}</English></Key>
        <Key ID="STR_5"><Original>Enemy APC spotted</Original><English>Enemy APC spotted</English></Key>
        <Key ID="STR_6"><Original>12345</Original><English>12345</English></Key>
        <Key ID="STR_7"><Original>Already translated</Original><English>Already translated</English><Chinese>已有</Chinese></Key>
    </Package>
</Project>
"""

state = {"requests": 0, "bad": 0, "sizes": [], "last_user": "", "last_system": ""}
_lock = threading.Lock()

CUSTOM_RULES = "Squad 一律译作小队；所有英文缩写首次出现时用括号注明中文。"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, obj: dict, code: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            self._send({"data": [{"id": "mock-glm"}, {"id": "mock-other"}]})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n) or b"{}")
        msgs = body.get("messages", [])
        user = msgs[-1]["content"]
        with _lock:
            state["last_user"] = user
            state["last_system"] = msgs[0]["content"] if msgs else ""

        # 第一次请求故意返回不可解析内容，验证引擎的重试与降级
        with _lock:
            state["requests"] += 1
            trigger_bad = state["bad"] == 0
            if trigger_bad:
                state["bad"] = 1
        if trigger_bad:
            self._send({"choices": [{"message": {"content": "抱歉，我无法完成这个任务。"}}]})
            return

        block = user.split("【待翻译词条】")[1].split("【输出】")[0]
        payload = json.loads(block.split("\n", 1)[1].strip())
        state["sizes"].append(len(payload))

        out = [{"id": item["id"], "zh": _cn_echo(item["src"])} for item in payload]
        self._send({"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]})

    def log_message(self, *args) -> None:
        pass


ok = 0
fail = 0


def _start_flaky_server() -> dict:
    """前两次返回 429，第三次成功，用于验证限流退避。"""
    info = {"hits": 0, "port": 0}
    lock = threading.Lock()

    class FlakyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, obj: dict, code: int = 200) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(n)
            with lock:
                info["hits"] += 1
                hit = info["hits"]
            if hit <= 2:
                self._send({"error": {"message": "rate limit exceeded"}}, 429)
                return
            self._send({"choices": [{"message": {"content": "OK"}}]})

        def log_message(self, *args) -> None:
            pass

    srv2 = ThreadingHTTPServer(("127.0.0.1", 0), FlakyHandler)
    info["port"] = srv2.server_address[1]
    threading.Thread(target=srv2.serve_forever, daemon=True).start()
    return info


def _cn_echo(src: str, prefix: str = "中:") -> str:
    """把英文换成中文占位字，模拟「已经译好」的模型。

    直接把英文原样回显会被引擎判成漏翻（那是真实行为），
    所以测试用的模型输出必须没有成段英文；<phN> 占位符原样保留，
    后面的用例还要靠它验证还原。
    """
    out: list[str] = []
    for seg in re.split(r"(<ph\d+>)", src):
        if re.fullmatch(r"<ph\d+>", seg or ""):
            out.append(seg)
        else:
            out.append(re.sub(r"[A-Za-z]+", "甲", seg))
    return prefix + "".join(out)


def check(name: str, cond: bool, extra: str = "") -> None:
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK]   {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name} {extra}")


def main() -> int:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"mock 服务已启动：http://127.0.0.1:{port}/v1")

    tmp = Path(tempfile.mkdtemp(prefix="a3cn_e2e_"))
    addon = tmp / "@E2E" / "addons" / "e2e_mod"
    addon.mkdir(parents=True)
    (addon / "stringtable.xml").write_bytes(b"\xef\xbb\xbf" + SAMPLE.encode("utf-8"))

    files, _ = st.scan_directory(tmp)
    entries = st.all_entries(files)
    for i, e in enumerate(entries):
        e.uid = i
    print(f"\n[1] 扫描：{len(entries)} 条词条")

    provider = OpenAICompatProvider(
        ProviderSpec(kind="custom", base_url=f"http://127.0.0.1:{port}/v1",
                     api_key="", model="mock-glm", timeout=20)
    )
    models = provider.list_models()
    check("模型列表可拉取", models == ["mock-glm", "mock-other"], str(models))

    results: dict[int, str] = {}
    cached_hits: list[int] = []
    errors: list[tuple[int, str]] = []
    finished = threading.Event()
    progress: list[tuple[int, int]] = []

    engine = TranslateEngine(
        provider,
        batch_size=3,
        concurrency=2,
        glossary={"APC": "装甲运兵车"},
        extra_rules=CUSTOM_RULES,
        on_result=lambda i, zh, c: (results.__setitem__(i, zh), cached_hits.append(i) if c else None),
        on_error=lambda i, m: errors.append((i, m)),
        on_progress=lambda d, t: progress.append((d, t)),
        on_log=lambda m: print(f"       · {m}"),
        on_finished=lambda st_: finished.set(),
        cache=TranslationCache(tmp / "cache.json"),
    )

    tasks = [(e.uid, e.src) for e in entries if e.state == "new"]
    print(f"\n[2] 翻译：{len(tasks)} 条待译（含 1 条纯数字应被跳过）")
    engine.start(tasks)

    if not finished.wait(40):
        check("引擎在 40s 内结束", False)
    else:
        check("引擎正常结束", True)

    print("\n[3] 结果校验")
    check("无失败条目", len(errors) == 0, str(errors[:2]))
    check("实际请求数 > 1（并发生效）", state["requests"] > 1, str(state["requests"]))
    check("坏输出触发过重试", state["bad"] == 1)

    key_map = {e.key: results.get(e.uid, "") for e in entries}
    check("STR_1 已翻译", key_map["STR_1"].startswith("中:"), key_map["STR_1"])
    check("STR_2 占位符完整还原",
          "%1" in key_map["STR_2"] and "[F3]" in key_map["STR_2"], key_map["STR_2"])
    check("STR_4 标签与 {0} 完整还原",
          "<br/>" in key_map["STR_4"] and "{0}" in key_map["STR_4"], key_map["STR_4"])
    check("STR_6 纯数字被跳过", "STR_6" not in [k for k, v in key_map.items() if v], "")
    check("STR_7 已有中文未参与", "STR_7" not in [k for k, v in key_map.items() if v])

    print("\n[3b] 提示词内容")
    check("系统角色为军事本地化专家",
          "军事模拟游戏本地化专家" in state["last_system"], state["last_system"][:40])
    check("内置规则含「不译代码」条款",
          "代码与脚本" in state["last_user"] and "绝对原样保留" in state["last_user"])
    check("内置规则含术语约定",
          "APC 装甲运兵车" in state["last_user"] and "Squad 班" in state["last_user"])
    check("自定义要求已写进请求", CUSTOM_RULES in state["last_user"])
    check("自定义要求排在内置规则之后",
          state["last_user"].find(CUSTOM_RULES) > state["last_user"].find("【绝对原样保留"))

    print("\n[3c] 模型把占位符换回原文写回")
    # 真实模型经常"看得懂" <ph0>，直接写回 %1。以前这种会被判成校验失败并反复重试。
    calls = {"n": 0}

    class _WriteBackProvider:
        class spec:  # noqa: N801
            model = "fake-writeback"

        def chat(self, system: str, user: str) -> str:
            calls["n"] += 1
            block = user.split("【待翻译词条】")[1].split("【输出】")[0]
            payload = json.loads(block.split("\n", 1)[1].strip())
            out = []
            for it in payload:
                zh = _cn_echo(it["src"], "译:").replace("<ph0>", "%1").replace("<ph1>", "[F3]")
                out.append({"id": it["id"], "zh": zh})
            return json.dumps(out, ensure_ascii=False)

    wb_results: dict[int, str] = {}
    wb_errors: list[tuple[int, str]] = []
    wb_done = threading.Event()
    engine_wb = TranslateEngine(
        _WriteBackProvider(), batch_size=4, concurrency=1,
        on_result=lambda i, zh, c: wb_results.__setitem__(i, zh),
        on_error=lambda i, m: wb_errors.append((i, m)),
        on_finished=lambda st_: wb_done.set(),
        cache=TranslationCache(tmp / "cache_wb.json"),
    )
    engine_wb.start([(0, "Switch to %1 and press [F3]")])
    wb_done.wait(10)
    check("写回原始占位符不判失败",
          not wb_errors and "%1" in wb_results.get(0, "") and "[F3]" in wb_results.get(0, ""),
          f"{wb_errors} {wb_results}")
    check("没有因占位符反复重发", calls["n"] == 1, str(calls["n"]))

    print("\n[3c2] 模型删掉格式标签 → 就地补回，不再重试")
    tag_calls = {"n": 0}

    class _TagStripper:
        class spec:  # noqa: N801
            model = "fake-tag"

        def chat(self, system: str, user: str) -> str:
            tag_calls["n"] += 1
            block = user.split("【待翻译词条】")[1].split("【输出】")[0]
            payload = json.loads(block.split("\n", 1)[1].strip())
            # GLM 遇到 <ph0>…<ph1> 这种包裹标记，常把它们当垃圾标签删掉
            out = [{"id": it["id"], "zh": "已被发现！"} for it in payload]
            return json.dumps(out, ensure_ascii=False)

    tag_results: dict[int, str] = {}
    tag_done = threading.Event()
    engine_tag = TranslateEngine(
        _TagStripper(), batch_size=1, concurrency=1,
        on_result=lambda i, zh, c: tag_results.__setitem__(i, zh),
        on_finished=lambda st_: tag_done.set(),
        cache=TranslationCache(tmp / "cache_tag.json"),
    )
    engine_tag.start([(0, "<t color='#FFFFFF' size='2'>You have been detected!</t>")])
    tag_done.wait(10)
    check("标签被删也能拿到合格译文",
          tag_results.get(0, "").startswith("<t color") and "</t>" in tag_results.get(0, ""),
          tag_results.get(0, ""))
    check("只发了 1 次请求（不重试）", tag_calls["n"] == 1, str(tag_calls["n"]))
    check("补回动作记进备注", "补上" in engine_tag.autofixed.get(0, ""),
          str(engine_tag.autofixed))

    print("\n[3d] 模型连续丢掉占位符 → 自动补齐")
    af_results: dict[int, str] = {}
    af_errors: list[tuple[int, str]] = []
    af_done = threading.Event()

    class _DropProvider:
        class spec:  # noqa: N801
            model = "fake-drop"

        def chat(self, system: str, user: str) -> str:
            block = user.split("【待翻译词条】")[1].split("【输出】")[0]
            payload = json.loads(block.split("\n", 1)[1].strip())
            # 故意把 <ph0> 吃掉，模拟小模型漏占位符
            out = [{"id": it["id"], "zh": _cn_echo(it["src"], "译:").replace("<ph0>", "").strip()}
                   for it in payload]
            return json.dumps(out, ensure_ascii=False)

    engine_af = TranslateEngine(
        _DropProvider(), batch_size=1, concurrency=1,
        on_result=lambda i, zh, c: af_results.__setitem__(i, zh),
        on_error=lambda i, m: af_errors.append((i, m)),
        on_finished=lambda st_: af_done.set(),
        cache=TranslationCache(tmp / "cache_af.json"),
    )
    engine_af.start([(0, "Switch to %1")])
    af_done.wait(15)
    check("漏占位符不再判失败", not af_errors, str(af_errors))
    check("自动补回的译文含 %1", "%1" in af_results.get(0, ""), af_results.get(0, ""))
    check("补齐说明可读", "补上 %1" in engine_af.autofixed.get(0, ""),
          str(engine_af.autofixed))

    print("\n[4] 落盘校验")
    for e in entries:
        if e.uid in results:
            files[0].set_translation(e, results[e.uid])
    saved, backups, errs = st.save_files(files)
    check("写回 1 个文件", saved == 1, str(errs))
    reloaded, _ = st.scan_directory(tmp)
    again = {e.key: e.zh for e in st.all_entries(reloaded)}
    check("落盘后 STR_1 正确", again.get("STR_1", "").startswith("中:"), again.get("STR_1", ""))
    check("落盘后 STR_2 保留 %1", "%1" in again.get("STR_2", ""), again.get("STR_2", ""))
    check("落盘后原中文未被覆盖", again.get("STR_7") == "已有", again.get("STR_7", ""))

    print("\n[5] 缓存复用")
    engine2_done = threading.Event()
    hits: list[int] = []
    engine2 = TranslateEngine(
        provider, batch_size=3, concurrency=2, extra_rules=CUSTOM_RULES,
        on_result=lambda i, zh, c: hits.append(i) if c else None,
        on_finished=lambda st_: engine2_done.set(),
        cache=TranslationCache(tmp / "cache.json"),
    )
    engine2.start([(e.uid, e.src) for e in entries if e.state == "new"])
    engine2_done.wait(15)
    check("同规则二次运行全部命中缓存", len(hits) == len(tasks) - 1, f"{len(hits)} vs {len(tasks) - 1}")

    print("\n[6] 改规则后缓存不复用")
    done3 = threading.Event()
    hits3: list[int] = []
    engine3 = TranslateEngine(
        provider, batch_size=3, concurrency=1, extra_rules="Squad 一律译作班",
        on_result=lambda i, zh, c: hits3.append(i) if c else None,
        on_finished=lambda st_: done3.set(),
        cache=TranslationCache(tmp / "cache.json"),
    )
    engine3.start([tasks[0]])
    done3.wait(15)
    check("规则变了就不复用旧译文", len(hits3) == 0, str(hits3))

    print("\n[6b] 漏翻（整段英文没译）自动重译")
    gap_calls: list[str] = []

    class _UntranslatedProvider:
        class spec:  # noqa: N801
            model = "fake-lint"

        def chat(self, system: str, user: str) -> str:
            block = user.split("【待翻译词条】")[1].split("【输出】")[0]
            payload = json.loads(block.split("\n", 1)[1].strip())
            gap_calls.append(user)
            if len(gap_calls) == 1:
                # 第一次把原文英文整句照抄，模拟"漏翻"
                out = [{"id": it["id"], "zh": it["src"]} for it in payload]
            else:
                out = [{"id": it["id"], "zh": _cn_echo(it["src"], "")} for it in payload]
            return json.dumps(out, ensure_ascii=False)

    gap_done = threading.Event()
    gap_results: dict[int, str] = {}
    gap_stats: dict[str, int] = {}

    def _gap_done(st_: object) -> None:
        gap_stats["relint"] = getattr(st_, "relint", 0)
        gap_done.set()

    engine_gap = TranslateEngine(
        _UntranslatedProvider(), batch_size=1, concurrency=1,
        on_result=lambda i, zh, c: gap_results.__setitem__(i, zh),
        on_finished=_gap_done,
        cache=TranslationCache(tmp / "cache_gap.json"),
    )
    engine_gap.start([(0, "Enemy forces are approaching from the north.")])
    gap_done.wait(15)
    check("漏翻的条目被重译成中文", "甲" in gap_results.get(0, ""), gap_results.get(0, ""))
    check("补译请求里带了「漏翻」提示",
          any("被判为漏翻" in u for u in gap_calls), str(len(gap_calls)))
    check("统计记下漏翻重译条数", gap_stats.get("relint") == 1, str(gap_stats))

    print("\n[7] 429 限流自动退避")
    srv.shutdown()
    flaky = _start_flaky_server()
    p2 = OpenAICompatProvider(
        ProviderSpec(kind="custom", base_url=f"http://127.0.0.1:{flaky['port']}/v1",
                     api_key="", model="mock-glm", timeout=10,
                     rate_rpm=0, max_retries=3, retry_backoff=0.1)
    )
    t0 = time.time()
    try:
        out = p2.chat("sys", "user")
        got_ok = out == "OK"
        err = ""
    except Exception as exc:                        # noqa: BLE001
        got_ok, err = False, str(exc)
    spent = time.time() - t0
    check("429 后重试成功", got_ok, err)
    check("确实发出了 3 次请求（2 次 429 + 1 次成功）", flaky["hits"] == 3, str(flaky["hits"]))
    check("退避有等待但不漫长", 0.05 <= spent <= 3.0, f"{spent:.2f}s")

    print("\n[8] 每分钟请求数限速")
    lim = RateLimiter(rpm=120)                       # 0.5 秒一次
    t0 = time.time()
    for _ in range(3):
        lim.acquire()
    spent = time.time() - t0
    check("3 次请求约按 0.5s 间隔发出", 0.9 <= spent <= 1.8, f"{spent:.2f}s")
    check("请求计数正确", lim.requests == 3, str(lim.requests))

    print(f"\n结果：{ok} 通过，{fail} 失败")
    print(f"临时目录：{tmp}")
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
