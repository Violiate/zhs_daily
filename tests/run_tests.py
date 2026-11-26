#!/usr/bin/env python3
"""零依赖自测：不联网、不登录，验证每个模块的核心行为。

    python tests/run_tests.py

用假时钟把 300 秒的视频循环在毫秒内跑完，从而能真正断言节拍逻辑，
而不是靠肉眼看代码猜。
"""
from __future__ import annotations

import io
import json
import os
import random
import sys
import traceback
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from zhsgo.ai.client import Answerer  # noqa: E402
from zhsgo.clock import FakeClock  # noqa: E402
from zhsgo.config import Config  # noqa: E402
from zhsgo.crypto import AI_KEY, EXAM_KEY, HOME_KEY, QA_KEY, VIDEO_KEY, AesCbc, get_ev, hike_sign, rev_ev  # noqa: E402
from zhsgo.errors import AuthError, BudgetExhausted, CaptchaRequired  # noqa: E402
from zhsgo.logger import setup as setup_logging  # noqa: E402
from zhsgo.net.fingerprint import Fingerprint, sec_ch_ua  # noqa: E402
from zhsgo.risk import Budget, Guard, Pacer, WatchPoint  # noqa: E402
from zhsgo.risk.budget import BudgetConfig  # noqa: E402
from zhsgo.risk.guard import GuardConfig  # noqa: E402
from zhsgo.risk.pacer import PacerConfig  # noqa: E402
from zhsgo.runner.study import StudyRunner, ZhidaoContext  # noqa: E402
from zhsgo.util import AttrDict  # noqa: E402


def _force_utf8() -> None:
    """Windows 上 stdout 可能是 cp1252，打印中文会 UnicodeEncodeError。

    本地开发机通常是 UTF-8 所以看不出来，但 GitHub Actions 的
    windows-latest 就是 cp1252 —— 这个函数是那次 CI 失败的产物。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


_force_utf8()
# 测试期间禁用落盘日志，避免污染生产环境的 logs/zhsgo_*.log 与 risk_*.log
setup_logging(log_dir=None, to_console=False)

RESULTS: List[tuple[bool, str]] = []


def check(cond: bool, msg: str) -> None:
    RESULTS.append((bool(cond), msg))
    print(("  [ok]  " if cond else "  [!!]  ") + msg)


def section(title: str) -> None:
    print(f"\n== {title} ==")


# ============================================================== crypto

def test_crypto() -> None:
    section("crypto")
    for name, key in (("HOME", HOME_KEY), ("VIDEO", VIDEO_KEY), ("QA", QA_KEY),
                      ("AI", AI_KEY), ("EXAM", EXAM_KEY)):
        c = AesCbc(key)
        for text in ("", "a", "x" * 15, "x" * 16, "中文测试" * 33, '{"a":1}'):
            check(c.decrypt(c.encrypt(text)) == text, f"{name} AES 往返：len={len(text)}")
            break
        plain = json.dumps({"courseId": "1839576198548688896", "classId": 4239, "t": 1729175218000})
        check(c.decrypt(c.encrypt(plain)) == plain, f"{name} AES 往返：真实报文")

    payload = [1919, 42, 300, 1700000000000, "abc123def456"]
    ev = get_ev(payload)
    check(rev_ev(ev) == ";".join(map(str, payload)), f"ev 编解码往返: {ev[:24]}…")
    check(get_ev([1, 2, 3]) == get_ev([1, 2, 3]), "ev 编码确定性")
    check(get_ev([1, 2, 3], key="zhihuishu") != get_ev([1, 2, 3]), "换密钥输出不同")

    p = {"uuid": "abc123", "courseId": "1919", "fileId": "42", "studyTotalTime": "30",
         "startDate": "1700000000000", "endDate": "1700000030000",
         "endWatchTime": "30", "startWatchTime": "0"}
    s1, s2 = hike_sign(p), hike_sign(dict(p))
    check(s1 == s2 and len(s1) == 32, f"hike 签名确定性: {s1}")
    changed = dict(p, fileId="43")
    check(hike_sign(changed) != s1, "改任一字段签名随之变化")
    check(hike_sign({"uuid": "a"}) == hike_sign({"uuid": "a"}), "缺字段时按空串补齐")


# ============================================================== fingerprint

def test_fingerprint() -> None:
    section("fingerprint")
    for major in (100, 101, 116, 120, 128, 131):
        fp = Fingerprint(chrome_major=major, platform="Windows")
        ua, ch = fp.user_agent, fp.sec_ch_ua
        check(f"Chrome/{major}." in ua and f'"{major}"' in ch,
              f"Chrome {major}: UA 与 Client Hints 版本一致")
    fp = Fingerprint(chrome_major=126, platform="macOS")
    h = fp.headers("form")
    check(h["Accept-Language"].startswith("zh-CN"), "Accept-Language 是 zh-CN")
    check("Content-Type" in h, "表单请求带 Content-Type")
    check(h["sec-ch-ua-platform"] == '"macOS"', "platform 与 UA 一致")
    h2 = fp.apply_referer(dict(h), "https://studyservice-api.zhihuishu.com/x", "POST")
    check(h2["Referer"] == "https://studyh5.zhihuishu.com/", f"共享课 Referer: {h2['Referer']}")
    check(h2["Origin"] == "https://studyh5.zhihuishu.com", "POST 带 Origin")
    h3 = fp.apply_referer(dict(h), "https://hike-teaching.zhihuishu.com/x", "GET")
    check("Origin" not in h3, "GET 不带 Origin")
    check(sec_ch_ua(120).startswith('"Not_A Brand"'), "Chrome>=120 品牌串正确")


# ============================================================== pacer

def test_pacer() -> None:
    section("pacer")
    clock = FakeClock()
    p = Pacer(PacerConfig(), clock)

    speeds = [p.speed(444) for _ in range(500)]
    check(max(speeds) <= 1.5 + 1e-9, f"444x 被夹到 {max(speeds):.4f}x")
    check(min(speeds) >= 1.0, "速度不会低于 1.0x")
    check(len(set(round(s, 6) for s in speeds)) > 400, "速度带真实播放器抖动")
    check(p.clamp_warning(444) is not None, "超高倍速会产生告警")
    check(p.clamp_warning(1.2) is None, "合法倍速不告警")

    gaps = [p.next_report_interval() for _ in range(4000)]
    check(len(set(round(g, 4) for g in gaps)) > 3500, "上报间隔是连续随机值")
    mean = sum(gaps) / len(gaps)
    check(20 < mean < 90, f"上报间隔均值合理 ({mean:.1f}s)")
    check(max(gaps) > 60, f"存在'人离开'的长间隔 ({max(gaps):.0f}s)")

    ts = [p.ts_ms() for _ in range(400)]
    ms = [t % 1000 for t in ts]
    zero_ratio = sum(1 for m in ms if m == 0) / len(ms)
    check(zero_ratio < 0.2,
          f"毫秒位为 0 的比例 {zero_ratio * 100:.1f}%（原实现恒为 100%）")
    check(len(set(ms)) > 100, f"毫秒位是分散的（{len(set(ms))} 个不同值）")
    check(all(ts[i] < ts[i + 1] for i in range(len(ts) - 1)), "时间戳严格单调递增")
    check(len(set(ts)) == len(ts), "时间戳无重复")

    pauses = [p.roll_pause() for _ in range(200000)]
    hits = [x for x in pauses if x > 0]
    rate = len(hits) / len(pauses)
    check(0.001 < rate < 0.006, f"微暂停触发率 {rate * 100:.2f}%/s")
    check(len(set(hits)) > 30, f"暂停时长随机（{len(set(hits))} 种）")

    # 关掉整形后应退化成原行为（用于对照）
    p2 = Pacer(PacerConfig(enabled=False), clock)
    check(p2.next_report_interval() == 30.0, "enabled=false 时退回固定 30s（对照）")
    check(p2.ts_ms() % 1000 == 0, "enabled=false 时时间戳 *000（对照）")


# ============================================================== watchpoint

def test_watchpoint() -> None:
    section("watchpoint")
    wp = WatchPoint(interval=2, init=0)
    wp.add(10)
    b1 = wp.take()
    check(b1.startswith("0,1,"), f"首批带起点: {b1}")
    wp.add(22)
    b2 = wp.take()
    check(not b2.startswith("0,1,"), f"后续批次不再回头重报 0,1: {b2}")
    v1 = [int(x) for x in b1.split(",")]
    v2 = [int(x) for x in b2.split(",")]
    check(v1 == sorted(v1) and v2 == sorted(v2), "批次内单调递增")
    check(v2[0] >= v1[-1], f"跨批次单调推进 {v1[-1]} → {v2[0]}")

    wp.add(40)
    b3 = wp.take()
    v3 = [int(x) for x in b3.split(",")]
    check(v3[0] >= v2[-1], "第三批继续向前")

    # 对照：原实现在每次 reset 后都会重新塞 [0,1]
    old = [0, 1]
    for _ in range(3):
        old = [0, 1] + [int(t // 5 + 2) for t in range(3, 31, 2)]
    check(old[:2] == [0, 1], "原实现每批都以 0,1 开头（对照）")

    check(WatchPoint.encode(0) == 2 and WatchPoint.encode(5) == 3, "gen(t)=t//5+2 与前端一致")


# ============================================================== budget

def test_budget() -> None:
    section("budget")
    clock = FakeClock()
    state: Dict[str, Any] = {}
    cfg = BudgetConfig(state_file="", session_minutes=(60, 60), rest_minutes=(10, 10),
                       daily_minutes=200, daily_sessions=2)
    b = Budget(cfg, clock, state)

    check(b.before_video("c1") == 0.0, "首次调用直接开始")
    check(b.q["sessions"] == 1, "会话计数 +1")
    b.tick(1800, "c1")
    clock.advance(3600)          # 真实时钟靠 sleep 推进，这里手动推
    check(abs(b.daily_seconds() - 1800) < 1e-6, "tick 累加正确")
    check(abs(b.before_video("c1") - 600) < 1e-6, "满 60 分钟后返回 600s 休息")
    check(b.q.get("session_started") is None, "休息后会话计时清零")

    b.tick(300, "c1")
    b.before_video("c1")
    check(b.q["sessions"] == 2, "第二次会话计数")
    raised = None
    try:
        b.q["sessions"] = 2
        b._session_started = None
        b.before_video("c1")
    except BudgetExhausted as e:
        raised = e
    check(raised is not None, f"超过单日会话数抛 BudgetExhausted: {raised}")

    # 单课时限
    b2 = Budget(BudgetConfig(state_file="", per_course_minutes=30, daily_minutes=1000,
                             daily_sessions=99), clock, {})
    b2.before_video("c9")
    b2.tick(1900, "c9")
    hit = None
    try:
        b2.before_video("c9")
    except BudgetExhausted as e:
        hit = e
    check(hit is not None, f"单课时限生效: {hit}")

    # 跨天重置
    state3: Dict[str, Any] = {"budget": {"date": "2000-01-01", "seconds": 99999.0, "sessions": 9}}
    b3 = Budget(BudgetConfig(state_file=""), clock, state3)
    check(b3.daily_seconds() == 0.0, "跨天自动清零")
    check(b3.q["date"] != "2000-01-01", "配额日期已更新")


# ============================================================== guard

class FakeRelay:
    def __init__(self, succeed: bool = True, times: int = 1):
        self.succeed = succeed
        self.times = times
        self.calls = 0

    def unlock(self, http, rac_id):
        self.calls += 1
        return self.succeed and self.calls <= self.times


class FakeResp(AttrDict):
    pass


def test_guard() -> None:
    section("guard")
    clock = FakeClock()

    # 1) 一次过检就恢复
    relay = FakeRelay(True, 1)
    g = Guard(GuardConfig(retry_after_unlock=3), relay, clock)
    state = {"n": 0}

    def retry():
        state["n"] += 1
        return FakeResp({"code": 0, "message": "OK"}, default=None)

    def first():
        return FakeResp({"code": -12, "message": "captcha"}, default=None)

    ret = g.call(first, retry, context="上报进度", ok_code=0)
    check(ret.code == 0, "过检后恢复成功")
    check(relay.calls == 1, f"中继调用 1 次（实际 {relay.calls}）")
    check(g.stats.recovered == 1, "统计里记录为已恢复")
    check(clock.total_slept >= 3.0, f"过检后有等待让风控生效 ({clock.total_slept:.1f}s)")

    # 2) 一直返回 -12 → 抛 CaptchaRequired
    relay2 = FakeRelay(True, 99)
    g2 = Guard(GuardConfig(retry_after_unlock=2), relay2, clock)
    err = None
    try:
        g2.call(first, first, context="x", ok_code=0)
    except CaptchaRequired as e:
        err = e
    check(err is not None, f"始终 -12 时抛 CaptchaRequired: {err}")
    check(g2.stats.failed == 1, "统计里记录为失败")

    # 3) 中继本身失败 → 立即停止重试
    relay3 = FakeRelay(False, 0)
    g3 = Guard(GuardConfig(retry_after_unlock=5), relay3, clock)
    err3 = None
    try:
        g3.call(first, first, context="y", ok_code=0)
    except CaptchaRequired:
        err3 = True
    check(err3 and relay3.calls == 1, "中继失败时只试 1 次就放弃")

    # 4) 非 -12 的错误码原样返回，不触发中继
    relay4 = FakeRelay(True, 99)
    g4 = Guard(GuardConfig(), relay4, clock)
    other = FakeResp({"code": 1001, "message": "业务错误"}, default=None)
    out = g4.call(lambda: other, retry, context="z", ok_code=0)
    check(out.code == 1001 and relay4.calls == 0, "非风控错误码不唤中继")

    # 5) 触发次数上限
    relay5 = FakeRelay(True, 999)
    g5 = Guard(GuardConfig(max_captcha_events=2, retry_after_unlock=1), relay5, clock)
    from zhsgo.errors import RiskLocked
    locked = None
    for _ in range(4):
        try:
            g5.call(first, first, context="loop", ok_code=0)
        except (CaptchaRequired, RiskLocked) as e:
            locked = e
            if isinstance(e, RiskLocked):
                break
    check(isinstance(locked, RiskLocked), f"超过触发上限后抛 RiskLocked: {type(locked).__name__}")


# ============================================================== 学习循环

class FakeHttp:
    def __init__(self, clock):
        self.clock = clock
        self.cookies = _FakeJar()

    def get(self, *a, **k):
        return AttrDict({}, default=None)

    def raw_get(self, url, *a, **k):
        return _FakeResp()

    def post(self, *a, **k):
        return AttrDict({}, default=None)


class _FakeJar(dict):
    def copy(self):
        return _FakeJar(self)


class _FakeResp:
    text = "#EXTM3U\n#EXTINF:10,\nseg1.ts\n"


class FakeZhidao:
    """记录每次上报的虚拟时刻、进度和 watching point。"""

    def __init__(self, clock):
        self.clock = clock
        self.reports: List[Dict[str, Any]] = []
        self.quiz_subs: List[Any] = []

    def learning_token(self, note):
        return "dG9rZW4="

    def prelearning_note(self, *a, **k):
        return AttrDict({}, default=None)

    def pointer_info(self, *a, **k):
        return AttrDict({"questionPoint": None}, default=None)

    def three_dim_ware(self, *a, **k):
        return AttrDict({}, default=None)

    def report_progress(self, rac, video, course, played, last_submit, wp, token, initial=False):
        self.reports.append({
            "at": self.clock.now(), "played": played, "delta": played - last_submit,
            "wp": wp, "initial": initial,
        })
        return AttrDict({}, default=None)

    def popup_exam(self, *a, **k):
        return AttrDict({"lessonTestQuestionUseInterfaceDtos": []}, default=None)

    def save_popup_answer(self, *a, **k):
        self.quiz_subs.append(a)
        return AttrDict({}, default=None)


class FakeHike:
    def __init__(self, clock, total=120):
        self.clock = clock
        self.saves: List[Dict[str, Any]] = []
        self.total = total

    def view_file(self, course_id, file_id):
        return AttrDict({"dataId": "d1", "totalTime": self.total, "name": "f"}, default=None)

    def save_record(self, course_id, file_id, played, prev, start):
        self.saves.append({"at": self.clock.now(), "played": played,
                           "delta": played - prev, "start": start})
        return played


@dataclass
class FakeApp:
    cfg: Config
    clock: FakeClock
    pacer: Pacer
    budget: Budget
    zhidao: Any
    hike: Any
    http: Any
    guard: Any


def make_app(clock: FakeClock, **overrides) -> FakeApp:
    raw = {
        "state_file": "",
        "pacer": {"report_interval": [22, 47]},
        "budget": {"enabled": True, "state_file": "", "session_minutes": [999, 999],
                   "rest_minutes": [0, 0], "daily_minutes": 10000, "daily_sessions": 99},
        "study": {"tree_view": False, "progress_view": False, "initial_report": False,
                  "prime_video": False, "quiz_delay": [1, 1], "inter_video_rest": [0, 0]},
        "relay": {"enabled": False},
    }
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(raw.get(k), dict):
            raw[k].update(v)
        else:
            raw[k] = v
    cfg = Config.from_dict(raw, HERE)
    pacer = Pacer(cfg.pacer, clock)
    budget = Budget(cfg.budget, clock, {})
    return FakeApp(cfg=cfg, clock=clock, pacer=pacer, budget=budget,
                   zhidao=FakeZhidao(clock), hike=FakeHike(clock), http=FakeHttp(clock),
                   guard=Guard(GuardConfig(), None, clock))


def make_video(vid="v1", secs=300.0, played=0.0, state=0) -> AttrDict:
    return AttrDict({
        "videoId": vid, "id": 11, "lessonId": 22, "chapterId": 33,
        "name": f"视频{vid}", "videoSec": secs, "studyTotalTime": played,
        "watchState": state,
    }, default=None)


def test_study_loop() -> None:
    section("学习循环（共享课）")
    clock = FakeClock()
    app = make_app(clock)
    runner = StudyRunner(app)
    ctx = ZhidaoContext(
        rac_id="rc1",
        course=AttrDict({"recruitId": 7, "courseInfo": {"courseId": 99}}, default=None),
        chapters=AttrDict({}, default=None), videos={}, course_id=99, recruit_id=7,
    )
    video = make_video(secs=300.0)
    runner.run_zhidao_video(ctx, video)

    reports = app.zhidao.reports
    check( len(reports) >= 4, f"300 秒视频产生 {len(reports)} 次上报")
    check(reports[-1]["initial"] is True, "完成收尾上报走 saveDatabaseIntervalTimeV2 落库")
    check(all(r["initial"] is False for r in reports[:-1]), "播放中途周期上报走 saveCacheIntervalTimeV2")
    gaps = [round(reports[i + 1]["at"] - reports[i]["at"], 2) for i in range(len(reports) - 1)]
    check(len(set(gaps)) >= max(2, len(gaps) - 1), f"上报间隔互不相同: {gaps}")
    check(all(g >= 2.0 for g in gaps), f"最短间隔 {min(gaps)}s")
    check(all(abs(g - 30.0) > 0.01 for g in gaps), "没有任何一次恰好落在 30.0s（对照原实现）")
    check(all(not r["wp"].startswith("0,1") for r in reports[1:]), "除首批外观看点不回头")

    # 进度一致性：ΣplayTimes 应等于最终播放进度
    total_delta = sum(r["delta"] for r in reports)
    check(abs(total_delta - video["studyTotalTime"]) < 2.0,
          f"ΣplayTimes({total_delta:.1f}) ≈ 最终进度({video['studyTotalTime']:.1f})")

    check(video["watchState"] == 1, "完成后标记 watchState=1")
    elapsed = clock.total_slept
    # end_time = 300 * 0.91 = 273；1.25x 走完约需 218s，加上暂停与视频间休息
    check(190 < elapsed < 500, f"273s 目标进度用了 {elapsed:.0f}s 虚拟时间")


def test_study_loop_pause_reports() -> None:
    section("学习循环（暂停行为）")
    clock = FakeClock()
    app = make_app(clock, pacer={"pause_chance": 0.0, "pause_seconds": [100, 100]})

    # 第 5 次判定时触发一次 100 秒暂停，其余不暂停 —— 确定性验证
    calls = {"n": 0}

    def roll():
        calls["n"] += 1
        return 100.0 if calls["n"] == 5 else 0.0

    app.pacer.roll_pause = roll

    runner = StudyRunner(app)
    ctx = ZhidaoContext(rac_id="rc2",
                        course=AttrDict({"recruitId": 7, "courseInfo": {"courseId": 99}}, default=None),
                        chapters=AttrDict({}, default=None), videos={}, course_id=99, recruit_id=7)
    video = make_video("v2", secs=400.0)
    runner.run_zhidao_video(ctx, video)

    reports = app.zhidao.reports
    check(calls["n"] >= 1, f"暂停判定被调用 {calls['n']} 次")
    gaps = [round(reports[i + 1]["at"] - reports[i]["at"], 2) for i in range(len(reports) - 1)]

    # 暂停期间 played 不再推进 → 会出现连续两次上报进度完全相同
    frozen = [i for i in range(len(reports) - 1)
              if abs(reports[i + 1]["played"] - reports[i]["played"]) < 1e-6]
    check(len(frozen) >= 1,
          f"暂停期间仍按节拍上报（进度冻结的相邻上报 {len(frozen)} 对）")
    check(all(bool(r["wp"]) for r in reports), "暂停期间上报的 ewssw 观看点绝不为空串")

    check(len(reports) >= 4, f"暂停没有打断整体节拍（共 {len(reports)} 次上报）")
    check(all(abs(g - 30.0) > 0.01 for g in gaps), "没有固定 30s 间隔")


def test_hike_loop() -> None:
    section("学习循环（校内课）")
    from zhsgo.runner.study import HikeContext

    clock = FakeClock()
    app = make_app(clock)
    runner = StudyRunner(app)
    app.hike.menu_tree = lambda cid: []
    ctx = HikeContext(course_id="1919", root=[])
    runner.run_hike_video(ctx, "f1", 0.0)

    saves = app.hike.saves
    check(len(saves) >= 2, f"120 秒视频产生 {len(saves)} 次上报")
    gaps = [round(saves[i + 1]["at"] - saves[i]["at"], 2) for i in range(len(saves) - 1)]
    if gaps:
        check(len(set(gaps)) >= max(1, len(gaps) - 1), f"间隔互不相同: {gaps}")
        check(all(abs(g - 30.0) > 0.01 for g in gaps), "没有固定 30s 间隔")
    check(saves[-1]["played"] >= 120 * 0.91 - 1, f"到达完成阈值 ({saves[-1]['played']:.0f})")
    # 服务端返回原地不动时循环也必须能退出（原实现 `played = ret` 会死循环）
    check(clock.total_slept < 700, f"循环正常退出（{clock.total_slept:.0f}s 虚拟时间）")


def test_budget_interrupts_loop() -> None:
    section("配额在循环中生效")
    clock = FakeClock()
    app = make_app(clock, budget={"daily_minutes": 0.05, "state_file": ""})
    runner = StudyRunner(app)
    ctx = ZhidaoContext(rac_id="rc3",
                        course=AttrDict({"recruitId": 7, "courseInfo": {"courseId": 99}}, default=None),
                        chapters=AttrDict({}, default=None), videos={}, course_id=99, recruit_id=7)
    hit = None
    try:
        runner.run_zhidao_video(ctx, make_video("v3", secs=600.0))
    except BudgetExhausted as e:
        hit = e
    check(hit is not None, f"单日上限在循环内触发并冒泡: {hit}")


# ============================================================== 答案解析

def test_answer_parsing() -> None:
    section("答案解析")
    text = (
        "根据教材第三章……\n\n"
        "```answer\n"
        '[{"id": 652308395, "content": "<p>选项A</p>"}]\n'
        "```\n\n"
        "依据：……"
    )
    ids = Answerer.parse(text)
    check(ids == [652308395], f"标准 answer 块解析: {ids}")

    multi = '```answer\n[{"id": 1, "content": "a"}, {"id": 2, "content": "b"}]\n```'
    check(Answerer.parse(multi) == [1, 2], "多选解析")

    single_quoted = "```answer\n[{'id': 7, 'content': 'a'}]\n```"
    check(Answerer.parse(single_quoted) == [7], "单引号 fallback（ast.literal_eval）")

    for bad in ("没有代码块", "```answer\n不是列表\n```", "```answer\n[1,2]\n```"):
        ok = False
        try:
            Answerer.parse(bad)
        except Exception:
            ok = True
        check(ok, f"非法输入被拒绝: {bad[:18]!r}")

    # 无后端时回退随机，不抛异常
    a = Answerer(None)
    res = a.answer(1, "q", [{"id": 1, "content": "x"}, {"id": 2, "content": "y"}])
    check(res.source == "random" and len(res.ids) == 1, f"无后端时随机作答: {res.source}")
    single = a.answer(1, "q", [{"id": 9, "content": "唯一"}])
    check(single.source == "single-option" and single.ids == [9], "单选项直接命中")


# ============================================================== 配置

def test_config() -> None:
    section("配置")
    cfg = Config.from_dict({
        "state_file": "./state/s.json",
        "pacer": {"report_interval": [25, 60], "max_speed": 1.4},
        "budget": {"daily_minutes": 200},
        "ai": {"enabled": True, "backend": "openai",
               "openai": {"api_key": "sk-x", "model": "m"},
               "context": {"course_name": "测试课"}},
        "unknown_key_should_be_ignored": 123,
    }, HERE)
    check(cfg.pacer.report_interval == (25.0, 60.0), f"tuple 字段转换: {cfg.pacer.report_interval}")
    check(cfg.pacer.max_speed == 1.4, "顶层字段覆盖")
    check(cfg.budget.daily_minutes == 200 and cfg.study.end_threshold == 0.91,
          "未覆盖的字段保留默认值")
    check(cfg.ai.openai.api_key == "sk-x" and cfg.ai.openai.model == "m",
          "嵌套 dataclass 解析")
    check(cfg.ai.context.course_name == "测试课", "AnswerContext 解析")
    check(os.path.isabs(cfg.state_file), f"相对路径已绝对化: {cfg.state_file}")

    bad = Config.from_dict({"pacer": {"max_speed": 8}, "budget": {"daily_minutes": 1000},
                            "pacer_typo": {}}, HERE)
    problems = bad.validate()
    check(any("1.5x" in p for p in problems), f"检出超速配置: {problems}")

    example = os.path.join(HERE, "config.example.yaml")
    if os.path.isfile(example):
        cfg2 = Config.load(example)
        check(cfg2.pacer.max_speed <= 1.5, "示例配置通过速度自检")
        errs = [p for p in cfg2.validate() if "未安装" not in p]
        check(not errs, f"示例配置无硬性问题: {errs}")


# ============================================================== 智慧树扫码登录


def test_zhihuishu_qr_login() -> None:
    section("智慧树二维码登录")
    import base64
    import threading
    from urllib.parse import quote_plus
    from requests.cookies import RequestsCookieJar
    from zhsgo.api.passport import Passport
    from zhsgo.errors import Stopped

    class FakeHttp:
        def __init__(self, responses):
            self.cookies = RequestsCookieJar()
            self.qr_response = responses[0] if responses else AttrDict({}, default=None)
            self.responses = list(responses[1:])
            self.calls = []

        def get(self, url, params=None, **kwargs):
            self.calls.append((url, params, kwargs))
            if url.endswith("getLoginQrInfo"):
                return self.responses.pop(0)
            if url.endswith("getLoginQrImg"):
                return self.qr_response
            return AttrDict({}, default=None)

    encoded = base64.urlsafe_b64encode(b"qr-image").decode().rstrip("=")
    uid = "qr-test-uid"
    jar = RequestsCookieJar()
    jar.set("CASLOGC", quote_plus(json.dumps({"uuid": uid})))

    http = FakeHttp([
        AttrDict({"data": {"qrToken": "token-1", "img": f"data:image/png;base64,{encoded}"}}),
        AttrDict({"result": {"status": -1}}),
        AttrDict({"result": {"status": 1, "oncePassword": "once-1"}}),
    ])
    http.cookies = jar
    clock = FakeClock()
    shown = []
    passport = Passport(http, clock)
    result = passport.login_qr(shown.append, timeout=5, poll=0)
    check(shown == [b"qr-image"], "智慧树二维码支持 envelope/Data URI/Base64")
    check(result.get("CASLOGC") is not None and passport.uuid == uid,
          "扫码成功后接管 CASLOGC 并解析 uuid")
    nav = [c for c in http.calls if "passport.zhihuishu.com/login" in c[0]]
    check(nav and all(c[2].get("expect_json") is False for c in nav),
          "智慧树登录页按 HTML 导航响应处理")

    cancel = threading.Event()
    cancel.set()
    cancelled = Passport(FakeHttp([]), FakeClock())
    stopped = None
    try:
        cancelled.login_qr(cancel_event=cancel)
    except Stopped:
        stopped = True
    check(stopped is True, "二维码登录支持在首个请求前取消")

    bad = Passport(FakeHttp([
        AttrDict({"qrToken": "token-2", "img": "not base64"}),
    ]), FakeClock())
    invalid = None
    try:
        bad.login_qr()
    except Exception as e:
        invalid = e
    check(type(invalid).__name__ == "AuthError", "非法二维码 Base64 返回 AuthError")



def test_zhidao_cross_site_login() -> None:
    section("共享课跨站登录")
    from zhsgo.api.zhidao import ZhidaoApi

    class FakeHttp:
        def __init__(self):
            self.calls = []

        def get(self, url, params=None, **kwargs):
            self.calls.append((url, params, kwargs))
            return AttrDict({}, default=None)

    http = FakeHttp()
    api = ZhidaoApi(http, Guard(GuardConfig(), None, FakeClock()),
                    Pacer(PacerConfig(), FakeClock()), lambda: "uuid-x")
    api.cross_site_login("1919")

    check(len(http.calls) == 1, "跨站登录只发一次请求")
    url, params, kwargs = http.calls[0]
    check("studyservice-api.zhihuishu.com/login/gologin" in url, "指向 study 服务跨站登录端点")
    check(kwargs.get("expect_json") is False,
          "gologin 落地页是 HTML，不按 JSON 解析（回归：响应不是 JSON）")
    check("recruitAndCourseId=1919" in (params or {}).get("fromurl", ""), "fromurl 带课程 ID")


def test_audit_regressions() -> None:
    section("风控与隐藏 Bug 回归测试")
    import struct
    import tempfile
    from daily import RunLock
    from zhsgo.relay.captcha import CaptchaSolver

    # 1) 超前 Chrome 版本号自动修正
    fp = Fingerprint.from_dict({"chrome_major": 156, "platform": "Windows"})
    check(fp.chrome_major == 130, f"Chrome 156 超前版本号被修正为 {fp.chrome_major}")

    cfg_fp = Config.from_dict({"fingerprint": {"chrome_major": 156, "platform": "Windows"}}, HERE)
    check(cfg_fp.fingerprint.chrome_major == 130, "Config 加载时自动修正 Chrome 156")

    # 2) Budget 在接近每日上限（剩余 <=15 分钟）时不触发长时跨会话休息
    clock = FakeClock()
    b_daily = Budget(
        BudgetConfig(state_file="", session_minutes=(24, 28), rest_minutes=(20, 55),
                     daily_minutes=26, daily_sessions=2),
        clock, {},
    )
    check(b_daily.before_video("c1") == 0.0, "每日 26 分钟模式首次进入不休息")
    b_daily.tick(25.8 * 60.0, "c1")
    clock.advance(32 * 60.0)  # 墙钟过了 32 分钟，超过 session_minutes [24, 28]，但每日目标只剩 0.2 分钟
    check(b_daily.before_video("c1") == 0.0, "剩余每日额度不足 15 分钟时不触发 40 分钟强制休息")

    # 3) watchState != 1 但 played >= end_time 的半截视频必须继续推进并落库完课
    app = make_app(clock)
    runner = StudyRunner(app)
    ctx = ZhidaoContext(
        rac_id="rc_near_end",
        course=AttrDict({"recruitId": 7, "courseInfo": {"courseId": 99}}, default=None),
        chapters=AttrDict({}, default=None), videos={}, course_id=99, recruit_id=7,
    )
    near_done = make_video("v_near", secs=300.0, played=285.0, state=2)
    runner.run_zhidao_video(ctx, near_done)
    check(near_done["watchState"] == 1 and near_done["studyTotalTime"] >= 300.0,
          f"95%+ 未完课视频补齐至 {near_done['studyTotalTime']:.0f}s 并落库")
    check(len(app.zhidao.reports) >= 1 and app.zhidao.reports[-1]["initial"] is True,
          "半截视频补完后发送 DB 持久化上报")

    # 4) list_courses 遇到 AuthError (如 HTTP 401) 必须抛出而非静默返回空列表
    def _raise_401():
        raise AuthError("HTTP 401")

    app.zhidao.share_course_list = _raise_401
    auth_raised = False
    try:
        runner.list_courses()
    except AuthError:
        auth_raised = True
    check(auth_raised, "list_courses 遇到 HTTP 401/AuthError 时立即向上抛出")

    # 5) RunLock 自动清理已退出的死进程锁文件
    with tempfile.TemporaryDirectory() as tmpdir:
        lock_path = os.path.join(tmpdir, "daily.lock")
        with open(lock_path, "w", encoding="utf-8") as f:
            f.write("99999999 2026-11-04T09:00:00+08:00\n")
        acquired = False
        with RunLock(path=lock_path, stale_seconds=10800):
            acquired = True
        check(acquired and not os.path.exists(lock_path), "RunLock 自动回收死进程残留锁文件")

    # 6) CaptchaSolver._png_width 从 PNG IHDR 解析真实像素宽度
    fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 560, 280) + b"\x00" * 12
    check(CaptchaSolver._png_width(fake_png) == 560.0, "PNG IHDR 像素宽度解析正确 (适配高分屏 DPR)")

    # 7) 一口气刷完模式 (--all / daily_minutes=0, daily_sessions=0) 不触发单日配额中断
    from daily import apply_args, build_parser
    cfg_all = Config.from_dict({}, HERE)
    args_all = build_parser().parse_args(["--all", "--no-rest", "--speed", "1.25"])
    apply_args(cfg_all, args_all)
    check(cfg_all.budget.daily_minutes == 0.0 and cfg_all.budget.daily_sessions == 0,
          "--all 模式自动解除单日分钟数与会话次数限制")
    check(cfg_all.budget.rest_minutes == (0.0, 0.0) and cfg_all.study.speed == 1.25,
          "--all --no-rest --speed 1.25 参数生效")
    b_unlimited = Budget(cfg_all.budget, clock, {})
    for _ in range(5):
        b_unlimited.before_video("c_all")
        b_unlimited.tick(3600.0, "c_all")
        clock.advance(3600.0)
    check(b_unlimited.daily_seconds() >= 18000.0,
          f"一口气刷完模式连续推进 {b_unlimited.daily_seconds() / 60:.0f} 分钟不抛 BudgetExhausted")


def test_cookie_expired_push_and_qr_viewer() -> None:
    section("Cookie 失效推送与系统看图工具弹码")
    import tempfile
    from unittest.mock import patch
    from PIL import Image, ImageDraw
    from urllib.parse import quote_plus
    import daily
    from zhsgo.app import App
    from zhsgo.cli import _extract_qr_matrix, open_qr_image, render_terminal_qr, save_and_render_qr
    from zhsgo.config import NotifyConfig
    from zhsgo.net.client import HttpClient
    from zhsgo.notify import Notifier

    # 1) Notifier 各渠道适配与 Cookie 失效推送
    posted: List[tuple[str, dict]] = []

    class _MockHttpResp:
        status_code = 200
        text = '{"code":0,"errcode":0,"ok":true}'

        @staticmethod
        def json():
            return {"code": 0, "errcode": 0, "ok": True}

    def _fake_post(url: str, **kw):
        posted.append((url, kw))
        return _MockHttpResp()

    ncfg = NotifyConfig(
        enabled=True,
        on_cookie_expired=True,
        serverchan_key="sctp9527tABCDEF",
        pushplus_token="pp-token",
        bark_url="https://api.day.app/MyBarkKey",
        dingtalk_webhook="https://oapi.dingtalk.com/robot/send?access_token=xxx",
        dingtalk_secret="SEC123456",
        wecom_webhook="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=yyy",
        feishu_webhook="https://open.feishu.cn/open-apis/bot/v2/hook/zzz",
        telegram_bot_token="123:ABC",
        telegram_chat_id="888",
        local_beep=False,
    )
    notifier = Notifier(ncfg)
    with patch("zhsgo.notify.requests.post", side_effect=_fake_post):
        ok = notifier.notify_cookie_expired("HTTP 401 Forbidden")
    check(ok is True and len(posted) == 7, f"7 类推送渠道全部成功触发（实际 {len(posted)}）")
    check(posted[0][0].startswith("https://9527.push.ft07.com/send/sctp9527tABCDEF.send"),
          f"Server酱³ URL 自动适配: {posted[0][0]}")
    check(Notifier._serverchan_url("SCT12345") == "https://sctapi.ftqq.com/SCT12345.send",
          "Server酱 Turbo URL 保持兼容")
    check(posted[2][0] == "https://api.day.app/push" and posted[2][1]["json"]["device_key"] == "MyBarkKey",
          "Bark URL 自动转换为 POST /push JSON")
    check("timestamp=" in posted[3][0] and "sign=" in posted[3][0],
          "钉钉加签密钥自动生成 timestamp 与 HMAC-SHA256 sign")

    # on_cookie_expired=False 时抑制失效推送
    posted.clear()
    ncfg_off = NotifyConfig(enabled=True, on_cookie_expired=False, serverchan_key="SCT1", local_beep=False)
    with patch("zhsgo.notify.requests.post", side_effect=_fake_post):
        check(Notifier(ncfg_off).notify_cookie_expired("401") is False and not posted,
              "on_cookie_expired=False 时可关闭 Cookie 失效推送")

    # 2) HttpClient._finish 在非 JSON 导航（如 cross_site_login）重定向到登录页时抛 AuthError
    hc = HttpClient(Fingerprint(chrome_major=130, platform="Windows"), FakeClock())

    class _RedirectLoginResp:
        status_code = 200
        url = "https://passport.zhihuishu.com/login?service=https://studyh5.zhihuishu.com"
        text = "<html>login</html>"

    redir_auth = False
    try:
        hc._finish(_RedirectLoginResp(), "https://studyservice-api.zhihuishu.com/login/gologin", expect_json=False)
    except AuthError:
        redir_auth = True
    check(redir_auth, "跨站导航重定向至 passport 登录页时立即判定 AuthError")

    # 访问登录页本身不应误判
    ok_login_page = hc._finish(_RedirectLoginResp(), "https://passport.zhihuishu.com/login", expect_json=False)
    check(ok_login_page.get("_text") == "<html>login</html>", "直接访问登录页本身不误抛 AuthError")

    # 3) StudyRunner.run_all 与 Guard.recover 绝不吞掉 AuthError
    clock = FakeClock()
    fapp = make_app(clock)
    srunner = StudyRunner(fapp)
    srunner.list_courses = lambda: [{"type": "zhidao", "name": "测试课", "id": "rac_expired"}]
    srunner.run_course = lambda *a, **k: (_ for _ in ()).throw(AuthError("播放中途 Cookie 失效"))
    propagated = False
    try:
        srunner.run_all()
    except AuthError:
        propagated = True
    check(propagated, "StudyRunner.run_all 遇到课程内 AuthError 时立即向上冒泡而非吞掉")

    g_auth = Guard(GuardConfig(retry_after_unlock=2), FakeRelay(True, 2), clock)
    guard_propagated = False
    try:
        g_auth.recover(lambda: (_ for _ in ()).throw(AuthError("401")), context="上报")
    except AuthError:
        guard_propagated = True
    check(guard_propagated, "Guard.recover 重试遇到 AuthError 时立即向上抛出")

    # 4) daily.run 在无人值守模式下遇到过期 Cookie：清理死 Cookie + 发送唯一一次推送 + 退出码 2
    with tempfile.TemporaryDirectory() as tmpdir:
        state_path = os.path.join(tmpdir, "state", "state.json")
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        stale_cookie = {
            "name": "CASLOGC",
            "value": quote_plus(json.dumps({"uuid": "stale-uid"})),
            "domain": ".zhihuishu.com",
            "path": "/",
            "expires": None,
            "secure": False,
            "rest": {},
            "version": 0,
            "comment": None,
            "comment_url": None,
            "rfc2109": False,
            "discard": True,
        }
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump({"cookies": [stale_cookie]}, f)
        cfg_path = os.path.join(tmpdir, "config.yaml")
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write(
                f'state_file: "{state_path.replace(os.sep, "/")}"\n'
                "relay:\n  enabled: false\n"
                "notify:\n  enabled: true\n  serverchan_key: SCT_TEST_KEY\n  local_beep: false\n"
                "log:\n  dir: \"\"\n"
            )

        posted.clear()
        old_lock, old_status, old_hist, old_need = (
            daily.LOCK_FILE, daily.STATUS_FILE, daily.HISTORY_FILE, daily.NEED_LOGIN
        )
        daily.LOCK_FILE = os.path.join(tmpdir, "state", "daily.lock")
        daily.STATUS_FILE = os.path.join(tmpdir, "state", "daily_status.json")
        daily.HISTORY_FILE = os.path.join(tmpdir, "state", "daily_history.jsonl")
        daily.NEED_LOGIN = os.path.join(tmpdir, "state", "NEED_LOGIN")
        try:
            with patch("zhsgo.notify.requests.post", side_effect=_fake_post), \
                 patch.object(StudyRunner, "run_all", side_effect=AuthError("HTTP 401 Forbidden")):
                rc = daily.main(["--config", cfg_path, "--unattended"])
            check(rc == 2, f"Cookie 失效时 daily.py 返回退出码 2（实际 {rc}）")
            check(len(posted) == 1 and "Cookie 已失效" in posted[0][1]["data"]["title"],
                  f"Cookie 失效时准确发送 1 次推送通知（实际 {len(posted)} 次）")
            saved_state = json.loads(open(state_path, "r", encoding="utf-8").read())
            check(saved_state.get("cookies") == [], "失效 Cookie 已从 state.json 清理")
            check(os.path.isfile(daily.NEED_LOGIN), "已生成 state/NEED_LOGIN 标记文件")

            # 手动 --login 超时不应误报“Cookie 已失效”推送
            posted.clear()
            with patch("zhsgo.notify.requests.post", side_effect=_fake_post), \
                 patch.object(App, "login", side_effect=AuthError("等待扫码超时（180s）")):
                rc_login = daily.main(["--config", cfg_path, "--login"])
            check(rc_login == 2 and len(posted) == 0,
                  "手动 --login 扫码超时不误发 Cookie 失效告警")
        finally:
            daily.LOCK_FILE, daily.STATUS_FILE, daily.HISTORY_FILE, daily.NEED_LOGIN = (
                old_lock, old_status, old_hist, old_need
            )

    # 5) 二维码展示：自动调用系统默认看图工具 + Windows Server 兜底 + 旧版 PS 终端兼容
    qr_img = Image.new("RGB", (238, 238), "white")
    draw = ImageDraw.Draw(qr_img)
    # 画一个标准 7x7 模块（每模块 7px = 49px）左上定位框，总跨度 29*7 = 203px
    ox, oy = 14, 14
    draw.rectangle([ox, oy, ox + 48, oy + 48], fill="black")
    draw.rectangle([ox + 7, oy + 7, ox + 41, oy + 41], fill="white")
    draw.rectangle([ox + 14, oy + 14, ox + 34, oy + 34], fill="black")
    draw.rectangle([ox + 196, oy + 196, ox + 202, oy + 202], fill="black")
    buf = io.BytesIO()
    qr_img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    mat = _extract_qr_matrix(qr_img)
    check(len(mat) == 29 and all(mat[0][:7]), f"精确反推 29x29 二维码模块矩阵（实际 {len(mat)}x{len(mat)}）")

    with tempfile.TemporaryDirectory() as tmpdir:
        started_files: List[str] = []
        with patch.object(sys, "platform", "win32"), \
             patch("os.startfile", side_effect=lambda p: started_files.append(p), create=True), \
             patch("zhsgo.cli._enable_windows_vt", return_value=True):
            out_buf = io.StringIO()
            with patch("sys.stdout", out_buf):
                qr_path = save_and_render_qr(png_bytes, tmpdir, in_terminal=True, open_viewer=True)
            rendered = out_buf.getvalue()
        check(os.path.isfile(qr_path) and started_files == [os.path.abspath(qr_path)],
              "save_and_render_qr 自动调用系统默认看图工具打开二维码 PNG")
        check("▀" not in rendered and "▄" not in rendered and "\033[40m  " in rendered,
              "终端二维码采用纯 ASCII 空格背景色块，避免旧版中文 PS 半块字符双宽错位")

        # 模拟旧版 Windows Server 终端不支持 VT + 未关联默认 .png 查看器（os.startfile 报错）时的兜底
        popen_cmds: List[Any] = []
        with patch.object(sys, "platform", "win32"), \
             patch("os.startfile", side_effect=OSError("WinError 1155"), create=True), \
             patch("os.path.isfile", return_value=True), \
             patch("subprocess.Popen", side_effect=lambda cmd, **kw: popen_cmds.append(cmd)), \
             patch("zhsgo.cli._enable_windows_vt", return_value=False):
            out_buf2 = io.StringIO()
            with patch("sys.stdout", out_buf2):
                check(render_terminal_qr(png_bytes) is False, "不支持 VT 的旧版终端自动跳过 ANSI 渲染")
            check("\033[" not in out_buf2.getvalue(), "旧版终端不输出任何 ANSI 乱码序列")
            check(open_qr_image(qr_path) is True and len(popen_cmds) == 1,
                  f"os.startfile 失败时自动回退系统内置照片查看器: {popen_cmds[0][0]}")


def main() -> int:
    tests = [
        test_config, test_crypto, test_fingerprint, test_pacer, test_watchpoint,
        test_budget, test_guard, test_study_loop, test_study_loop_pause_reports,
        test_hike_loop, test_budget_interrupts_loop, test_answer_parsing,
        test_zhihuishu_qr_login, test_zhidao_cross_site_login,
        test_audit_regressions, test_cookie_expired_push_and_qr_viewer,
    ]
    for i, fn in enumerate(tests):
        # 节拍本身是随机的，但测试必须可复现 —— 每个用例用独立种子，
        # 既能固定结果，又不会让不同用例吃到同一段随机序列
        random.seed(20240101 + i * 7919)
        try:
            fn()
        except Exception:
            print(f"\n!! {fn.__name__} 抛异常:")
            traceback.print_exc()
            RESULTS.append((False, f"{fn.__name__} 崩溃"))

    passed = sum(1 for ok, _ in RESULTS if ok)
    failed = [(ok, m) for ok, m in RESULTS if not ok]
    print("\n" + "=" * 60)
    print(f"通过 {passed}/{len(RESULTS)}")
    if failed:
        print("失败项：")
        for _, m in failed:
            print(f"  - {m}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
