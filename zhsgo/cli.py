"""命令行入口。

参数名沿用原项目（`-c/-v/-u/-p/-s/-t/-l/-f/-ai`），老用户不用重新学；
新增的几个都跟风控有关：
    --no-relay   关掉验证码中继（只想看它多久会被拦时有用）
    --dry-run    打印生效配置与自检结果，不连网站
    --budget     显示今日配额与本次运行的风控统计
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Any, List, Optional

from . import __version__
from .app import App
from .config import Config
from .errors import AuthError, BudgetExhausted, CaptchaRequired, RiskLocked, ZhsError
from .logger import get as log
from .notify import Notifier
from .runner import AiCourseRunner, StudyRunner
from .util import stderr_safe


# ---------------------------------------------------------------------- 二维码

def _enable_windows_vt() -> bool:
    """在 Windows 控制台（含旧版 PowerShell 5.1）开启 ANSI 虚拟终端序列支持。

    若宿主机是非常老的 Windows Server 控制台且完全不支持 VT 模式，返回 False，
    调用方应跳过 ANSI 转义渲染以避免满屏乱码。
    """
    if sys.platform != "win32":
        return os.environ.get("TERM", "") != "dumb"
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            enable_vt = 0x0004  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
            if mode.value & enable_vt:
                return True
            return bool(kernel32.SetConsoleMode(handle, mode.value | enable_vt))
        return bool(os.environ.get("WT_SESSION") or os.environ.get("TERM"))
    except Exception:
        return False


def _extract_qr_matrix(img: Any) -> List[List[bool]]:
    """从二维码灰度图中精确提取模块布尔矩阵（True=深色模块），避免任意缩放失真。"""
    from PIL import Image

    gray = img.convert("L")
    w, h = gray.size
    px = gray.load()

    x0, y0, x1, y1 = w, h, -1, -1
    for y in range(h):
        for x in range(w):
            if px[x, y] < 128:
                if x < x0:
                    x0 = x
                if y < y0:
                    y0 = y
                if x > x1:
                    x1 = x
                if y > y1:
                    y1 = y

    if x1 <= x0 or y1 <= y0:
        small = gray.resize((33, 33), Image.Resampling.NEAREST)
        spx = small.load()
        return [[spx[x, y] < 128 for x in range(33)] for y in range(33)]

    span_w = x1 - x0 + 1
    span_h = y1 - y0 + 1

    # 左上角定位图案顶边固定为连续 7 个深色模块，可据此反推精确模块像素宽度
    probe_y = min(y1, y0 + max(1, span_h // 100))
    start_x = x0
    while start_x <= x1 and px[start_x, probe_y] >= 128:
        start_x += 1
    run = 0
    cx = start_x
    while cx <= x1 and px[cx, probe_y] < 128:
        run += 1
        cx += 1

    modules = 0
    if run >= 7:
        step_est = run / 7.0
        est = int(round(span_w / step_est))
        # 标准二维码边长满足 4 * version + 17 (21..177)
        nearest_std = min(range(21, 65, 4), key=lambda m: abs(m - est))
        if abs(nearest_std - est) <= 2:
            modules = nearest_std

    if modules < 21 or modules > 61:
        modules = 33

    step_x = span_w / float(modules)
    step_y = span_h / float(modules)
    matrix: List[List[bool]] = []
    for r in range(modules):
        sy = min(h - 1, max(0, int(y0 + (r + 0.5) * step_y)))
        row: List[bool] = []
        for c in range(modules):
            sx = min(w - 1, max(0, int(x0 + (c + 0.5) * step_x)))
            row.append(px[sx, sy] < 128)
        matrix.append(row)
    return matrix


def open_qr_image(path: str) -> bool:
    """调用系统默认的看图工具打开二维码图片（兼容 Windows Server / macOS / Linux）。"""
    if not path:
        return False
    abs_path = os.path.abspath(path)
    if not os.path.isfile(abs_path):
        return False

    if sys.platform == "win32":
        # 1) 首选：Windows Shell 默认关联程序（即系统默认看图工具）
        try:
            os.startfile(abs_path)  # type: ignore[attr-defined]
            log().info(f"已调用系统默认看图工具打开二维码图片：{abs_path}")
            return True
        except Exception as first_err:
            log().debug(f"os.startfile 打开二维码失败，尝试系统内置查看器兜底: {first_err}")

        # 2) Windows Server 常见兜底：部分服务器未注册 .png 默认打开方式，
        #    依次尝试经典 Windows 照片查看器 (shimgvw.dll)、画图 (mspaint) 与默认浏览器
        sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
        shimgvw = os.path.join(sys_root, "System32", "shimgvw.dll")
        rundll32 = os.path.join(sys_root, "System32", "rundll32.exe")
        if os.path.isfile(shimgvw) and os.path.isfile(rundll32):
            try:
                subprocess.Popen(
                    [rundll32, f"{shimgvw},ImageView_Fullscreen", abs_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                log().info(f"已调用 Windows 照片查看器打开二维码图片：{abs_path}")
                return True
            except Exception:
                pass

        mspaint = shutil.which("mspaint") or os.path.join(sys_root, "System32", "mspaint.exe")
        if mspaint and os.path.isfile(mspaint):
            try:
                subprocess.Popen(
                    [mspaint, abs_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                log().info(f"已调用系统画图工具打开二维码图片：{abs_path}")
                return True
            except Exception:
                pass

        try:
            if webbrowser.open(Path(abs_path).as_uri()):
                log().info(f"已调用默认浏览器打开二维码图片：{abs_path}")
                return True
        except Exception:
            pass
        return False

    if sys.platform == "darwin":
        try:
            subprocess.Popen(
                ["open", abs_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            log().info(f"已调用系统默认看图工具打开二维码图片：{abs_path}")
            return True
        except Exception:
            return False

    if sys.platform.startswith("linux"):
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return False
        opener = shutil.which("xdg-open") or shutil.which("gio")
        if opener:
            cmd = [opener, "open", abs_path] if os.path.basename(opener) == "gio" else [opener, abs_path]
            try:
                subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                log().info(f"已调用系统默认看图工具打开二维码图片：{abs_path}")
                return True
            except Exception:
                return False

    return False


def save_and_render_qr(
    image_bytes: bytes,
    target_dir: str,
    in_terminal: bool = True,
    open_viewer: bool = True,
) -> str:
    """保存二维码 PNG，按需在终端渲染，并调用系统默认看图工具直接向用户展示。"""
    target_dir = target_dir or "."
    path = os.path.abspath(os.path.join(target_dir, "login_qr.png"))
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(image_bytes)
    except Exception as e:
        log().warning(f"保存二维码图片失败: {e}")
        path = ""

    if in_terminal:
        try:
            render_terminal_qr(image_bytes)
        except Exception as e:
            log().warning(f"终端二维码渲染失败（将直接打开图片供扫码）: {e}")

    opened = False
    if open_viewer and path:
        opened = open_qr_image(path)

    if path:
        viewer_tip = (
            "已自动调用系统看图工具弹出二维码窗口，请直接扫码！"
            if opened
            else "当前环境未能自动弹出看图窗口，请手动打开上方路径图片扫码。"
        )
        print(
            f"\n二维码已保存：{path}\n"
            f"{viewer_tip}\n"
            f"请用手机「知到」App 扫码，并在手机上确认登录。\n"
        )
    return path


def render_terminal_qr(image_bytes: bytes) -> bool:
    """在终端渲染二维码。

    兼容旧版 Windows PowerShell：
      1. 主动开启虚拟终端 ANSI 序列，若终端完全不支持则跳过以避免输出乱码；
      2. 使用纯 ASCII 双空格配 ANSI 背景色替代 Unicode 半块字符（▀/▄），
         彻底规避中文 Windows 控制台点阵/新宋体下 ▀ 被渲染成双宽导致二维码错位的问题。
    """
    if not _enable_windows_vt():
        log().info("当前终端不支持 ANSI 二维码渲染，请使用自动弹出的看图工具扫码")
        return False

    from PIL import Image

    img = Image.open(io.BytesIO(image_bytes))
    matrix = _extract_qr_matrix(img)
    n = len(matrix)
    white = "\033[47m  "
    black = "\033[40m  "
    reset = "\033[0m"

    border_row = white * (n + 2) + reset
    lines = [border_row]
    for row in matrix:
        cells = [white]
        for dark in row:
            cells.append(black if dark else white)
        cells.append(white)
        cells.append(reset)
        lines.append("".join(cells))
    lines.append(border_row)
    print("\n".join(lines))
    return True


# ---------------------------------------------------------------------- 参数

def install_browser() -> int:
    """下载 playwright 内置 chromium。

    打包成 exe 后既没有 pip 也没有 playwright 命令行，只能走它内部的
    driver 安装器。正常情况用不到 —— relay 默认优先用系统自带的 Edge。
    """
    print("=" * 68)
    print("下载 playwright 内置 chromium")
    print("提示：Windows 自带的 Edge 已经能直接用，通常不需要这一步。")
    print("     只有 Edge 不可用（被卸载或损坏）时才需要装 chromium。")
    print("=" * 68)
    try:
        from playwright._impl._driver import compute_driver_executable, get_driver_env
    except Exception as e:
        print(f"[!] 无法调用 playwright 安装器: {e}")
        print("    源码运行请直接执行：python -m playwright install chromium")
        return 1

    try:
        import subprocess

        spec = compute_driver_executable()
        if isinstance(spec, (tuple, list)):
            node, cli = spec
        else:
            node, cli = None, spec
        cmd = ([str(cli), "install", "chromium"] if node is None
               else [str(node), str(cli), "install", "chromium"])
        print(f"执行: {' '.join(cmd)}")
        rc = subprocess.call(cmd, env=get_driver_env())
        print("下载完成" if rc == 0 else f"[!] 安装器退出码 {rc}")
        return rc
    except Exception as e:
        print(f"[!] 下载失败: {e}")
        return 1


def selfcheck() -> int:
    """逐项检查打包是否完整 —— 打包版出问题时先跑这个。"""
    from .paths import is_frozen, runtime_label, variant

    v = variant()
    print("=" * 68)
    print(f"组件自检 · {runtime_label()} · variant={v}")
    print("=" * 68)

    checks = [
        ("yaml", "配置解析"),
        ("loguru", "日志"),
        ("requests", "网络请求"),
        ("Crypto.Cipher.AES", "请求加密"),
        ("PIL.Image", "图片处理"),
    ]
    if v != "lite":
        checks += [
            ("playwright", "浏览器中继"),
            ("playwright._impl._driver", "中继驱动"),
            ("ddddocr", "验证码识别"),
            ("cv2", "图像处理"),
            ("onnxruntime", "OCR 推理引擎"),
        ]

    ok = True
    for mod, desc in checks:
        try:
            __import__(mod)
            print(f"  [ok]  {desc:<14} {mod}")
        except Exception as e:
            print(f"  [!!]  {desc:<14} {mod}  →  {e}")
            ok = False

    # 浏览器内核：打包版靠系统 Edge 才能开箱即用
    print("-" * 68)
    browsers = _detect_browsers()
    if browsers:
        for line in browsers:
            print(f"  [ok]  系统浏览器     {line}")
    else:
        print("  [!!]  系统浏览器     没找到 Edge / Chrome")

    if v != "lite":
        try:
            from playwright._impl._driver import compute_driver_executable  # noqa: F401
            print("  [ok]  playwright 驱动可调用")
        except Exception as e:
            print(f"  [!!]  playwright 驱动不可用 → {e}")

    print("=" * 68)
    print("自检通过" if ok else "自检发现问题（见上方 [!!] 行）")
    return 0 if ok else 1


def _detect_browsers() -> List[str]:
    candidates = {
        "msedge": [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ],
        "chrome": [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ],
    }
    found: List[str] = []
    for name, paths in candidates.items():
        for p in paths:
            if os.path.exists(p):
                found.append(f"{name} → {p}")
                break
    if not found:
        import shutil as _sh
        for exe in ("msedge", "chrome", "chromium"):
            p = _sh.which(exe)
            if p:
                found.append(f"{exe} → {p}")
    return found


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="zhsgo",
        description="智慧树自动学习工具（内置人机验证中继）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python main.py -c 1919                 刷校内课 1919\n"
            "  python main.py -c <racId>              刷共享课\n"
            "  python main.py -f                      拉取课程清单到 courses.json\n"
            "  python main.py -ai 114514 4444         刷 AI 课程\n"
            "  python main.py --dry-run               只做自检，不连网站\n"
        ),
    )
    p.add_argument("--config", default=None, help="配置文件路径（默认 ./config.yaml）")
    p.add_argument("-c", "--course", nargs="+", help="课程 ID（多个）")
    p.add_argument("-v", "--videos", nargs="+", help="视频 ID（多个，需配合 -c）")
    p.add_argument("-u", "--username", help="账号")
    p.add_argument("-p", "--password", help="密码（会留在命令历史里，慎用）")
    p.add_argument("-q", "--qrlogin", action="store_true", help="强制使用二维码登录")
    p.add_argument("--no-open-qr", action="store_true", help="扫码登录时不自动弹出系统看图工具")
    p.add_argument("-s", "--speed", type=float, help="播放速度（会被夹到前端上限）")
    p.add_argument("-t", "--threshold", type=float, help="完成判定阈值，默认 0.99")
    p.add_argument("-l", "--limit", type=float, help="单门课时限（分钟）")
    p.add_argument("-a", "--all", action="store_true",
                   help="一口气刷完模式：解除单日时长与会话次数限制")
    p.add_argument("--no-rest", action="store_true",
                   help="关闭跨会话强制休息（配合 --all 全程连续刷课）")
    p.add_argument("-f", "--fetch", action="store_true", help="拉取课程清单")
    p.add_argument("-ai", "--aicourse", nargs=2, metavar=("COURSE_ID", "CLASS_ID"),
                   help="刷 AI 课程")
    p.add_argument("--no-exam", action="store_true", help="AI 课程只刷视频不做题")
    p.add_argument("--no-relay", action="store_true", help="关闭验证码中继")
    p.add_argument("--install-browser", action="store_true",
                   help="下载 playwright 内置 chromium（一般用不到，系统 Edge 可直接用）")
    p.add_argument("--selfcheck", action="store_true",
                   help="检查各组件是否完好（打包版出问题时先跑这个）")
    p.add_argument("--dry-run", action="store_true", help="只打印配置与自检，不连网站")
    p.add_argument("--budget", action="store_true", help="显示配额与风控统计后退出")
    p.add_argument("-d", "--debug", action="store_true", help="调试日志")
    p.add_argument("--json", action="store_true", help="清单以 JSON 输出")
    p.add_argument("--version", action="version", version=f"zhsgo {__version__}")
    return p


def apply_cli_overrides(cfg: Config, args: argparse.Namespace) -> None:
    if args.username:
        cfg.auth.username = args.username
    if args.password:
        cfg.auth.password = args.password
    if args.qrlogin:
        cfg.auth.use_qr = True
    if getattr(args, "no_open_qr", False):
        cfg.auth.open_qr_image = False
    if args.speed is not None:
        cfg.study.speed = args.speed
    if args.threshold is not None:
        cfg.study.end_threshold = args.threshold
    if args.limit is not None:
        cfg.budget.per_course_minutes = args.limit
    if getattr(args, "all", False):
        cfg.budget.daily_minutes = 0.0
        cfg.budget.daily_sessions = 0
        cfg.budget.session_minutes = (95.0, 150.0)
        cfg.budget.rest_minutes = (0.0, 0.0) if getattr(args, "no_rest", False) else (10.0, 25.0)
    elif getattr(args, "no_rest", False):
        cfg.budget.rest_minutes = (0.0, 0.0)
    if args.no_relay:
        cfg.relay.enabled = False
    if args.no_exam:
        cfg.ai.skip_exam = True
    if args.debug:
        cfg.log.level = "DEBUG"


# ---------------------------------------------------------------------- 主流程

def print_config(cfg: Config, problems: List[str], mode: str = "") -> None:
    from .paths import variant

    if not cfg.relay.enabled:
        relay_line = "关闭"
    elif variant() == "lite":
        relay_line = "开启（精简版：验证码需手动滑）"
    elif cfg.relay.headless:
        relay_line = "开启（无头浏览器）"
    else:
        relay_line = "开启（有头浏览器，可自动识别）"

    lines = [
        "=" * 72,
        f"zhsgo {__version__}" + (f"  [{mode}]" if mode else ""),
        "-" * 72,
        f"  配置文件      {cfg.config_path or '(内置默认)'}",
        f"  状态文件      {cfg.state_file}",
        f"  代理          {cfg.proxies or '（直连）'}",
        f"  指纹          {cfg.fingerprint.describe() if hasattr(cfg.fingerprint, 'describe') else cfg.fingerprint}",
        f"  播放速度上限  {cfg.pacer.max_speed}x  (默认 {cfg.pacer.default_speed}x)",
        f"  上报间隔      {cfg.pacer.report_interval[0]:.0f}~{cfg.pacer.report_interval[1]:.0f}s "
        f"σ={cfg.pacer.report_sigma}",
        f"  微暂停        {cfg.pacer.pause_chance * 100:.2f}%/s，时长 "
        f"{cfg.pacer.pause_seconds[0]:.0f}~{cfg.pacer.pause_seconds[1]:.0f}s",
        f"  时间戳        {'真实毫秒+抖动' if cfg.pacer.real_millisecond_ts else '秒级（*000，风险高）'}",
        f"  会话纪律      单次 {cfg.budget.session_minutes[0]:.0f}~{cfg.budget.session_minutes[1]:.0f} 分钟，"
        f"休息 {cfg.budget.rest_minutes[0]:.0f}~{cfg.budget.rest_minutes[1]:.0f} 分钟",
        f"  单日上限      "
        + (f"{cfg.budget.daily_minutes:.0f} 分钟 / {cfg.budget.daily_sessions or '∞'} 次会话"
           if cfg.budget.daily_minutes > 0 else "不限时（一口气刷完模式）"),
        f"  验证码中继    {relay_line}",
        f"  AI 作答       {'开启，后端=' + cfg.ai.backend if cfg.ai.enabled else '关闭'}",
        "=" * 72,
    ]
    for line in lines:
        print(line)
    if problems:
        print("\n配置自检发现问题：")
        for item in problems:
            print(f"  [!] {item}")
        print()
    else:
        print("配置自检通过\n")


def _run(argv: List[str]) -> int:
    stderr_safe()

    from .paths import app_root, is_frozen, runtime_label

    if is_frozen():
        # 打包后双击启动时 cwd 可能是 system32 或无权限目录，
        # 必须切到 exe 所在目录，配置文件才好找
        try:
            os.chdir(app_root())
        except Exception:
            pass

    args = build_parser().parse_args(argv)

    if args.install_browser:
        return install_browser()

    if args.selfcheck:
        return selfcheck()

    cfg = Config.load(args.config)
    apply_cli_overrides(cfg, args)
    problems = cfg.validate()
    print_config(cfg, problems, runtime_label())

    if args.dry_run:
        print("dry-run 结束（没有连接任何服务）")
        return 0

    app: Optional[App] = None
    try:
        with App(cfg) as app:
            if args.budget and not args.course and not args.aicourse and not args.fetch:
                log().info(app.budget.report())
                log().info("节拍分布：\n" + app.pacer.histogram())
                log().info("请求间隔样本：" + json.dumps(app.http.pacing_report(), ensure_ascii=False))
                return 0

            if not args.qrlogin and not app.passport.uuid and app.cookie_expired_on_load:
                app.notify_cookie_expired(app.cookie_expired_on_load)

            qr_dir = os.path.dirname(os.path.abspath(cfg.state_file)) if cfg.state_file else "."
            app.login(
                on_qr=lambda img: save_and_render_qr(
                    img,
                    qr_dir,
                    in_terminal=cfg.auth.qr_in_terminal,
                    open_viewer=cfg.auth.open_qr_image,
                ),
                force=bool(args.qrlogin),
                qr=bool(args.qrlogin),
            )

            try:
                if args.fetch:
                    courses = StudyRunner(app).list_courses()
                    path = os.path.join(cfg.base_dir, "courses.json")
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(courses, f, indent=2, ensure_ascii=False)
                    log().info(f"课程清单已写入 {path}（{len(courses)} 门）")
                    if args.json:
                        print(json.dumps(courses, indent=2, ensure_ascii=False))
                    return 0

                if args.aicourse:
                    course_id, class_id = args.aicourse
                    AiCourseRunner(app).run(_maybe_int(course_id), _maybe_int(class_id))
                    return 0

                runner = StudyRunner(app)

                if args.course:
                    for cid in args.course:
                        runner.run_course(cid, video_ids=args.videos or None)
                    return 0

                log().info("未指定课程，自动处理全部课程")
                runner.run_all()
                return 0
            except AuthError as auth_err:
                app.clear_auth()
                app.notify_cookie_expired(str(auth_err))
                raise

    except BudgetExhausted as e:
        log().warning(f"配额用尽，正常收工: {e}")
        return 0
    except CaptchaRequired as e:
        log().error(f"人机验证未能自动通过，需要人工介入: {e}")
        return 3
    except RiskLocked as e:
        log().error(f"风控锁定，建议今天先停手: {e}")
        return 4
    except AuthError as e:
        if not args.qrlogin:
            if app is not None:
                app.notify_cookie_expired(str(e))
            else:
                Notifier(cfg.notify, proxies=cfg.proxies).notify_cookie_expired(str(e))
        log().error(f"登录问题: {e}")
        return 2
    except KeyboardInterrupt:
        log().warning("用户中断")
        return 130
    except ZhsError as e:
        log().error(f"运行失败: {e}")
        return 1


def _maybe_int(value: str) -> Any:
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def main(argv: Optional[List[str]] = None) -> int:
    from .paths import is_frozen

    raw = list(sys.argv[1:] if argv is None else argv)
    code = _run(raw)

    # 双击运行时控制台窗口会随进程退出立刻关闭 —— 出错的话用户根本
    # 没机会看到原因。带参数调用（脚本、CI）时不阻塞。
    if not raw and is_frozen():
        try:
            input("\n（按回车键关闭窗口）")
        except Exception:
            pass
    return code


if __name__ == "__main__":
    raise SystemExit(main())
