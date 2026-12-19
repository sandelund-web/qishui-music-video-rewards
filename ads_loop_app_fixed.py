# -*- coding: utf-8 -*-
"""汽水音乐 看视频领奖励 v1.3 修复版

相对原 v1.0 的修复：
1. adb 路径失效时自动探测本机真实 adb，并回写 config.ini；
2. 前台检测不再依赖 Windows 上不存在的 grep，改为直接解析 dumpsys 输出；
3. 启动前做自检（adb 存在 / 设备在线 / 应用在前台），失败给出明确原因；
4. 任何异常退出都会打印原因并等待回车，控制台不再一闪而过；
5. 支持 --check 只做诊断，不操作手机；
6. 用 Windows 系统 OCR 读取弹窗文案：只有「再看1个视频」时领取才真正到账一天；
   天数直接取文案中的「今日/明日/第N日免费听」，到目标天数（默认 30 天）自动停止。
"""
import configparser
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

from PIL import Image

APP_NAME = "汽水音乐看视频领奖励"
VERSION = "1.4-fix"

CONFIG_NAME = "config.ini"
LOG_NAME = "ads_loop.log"
IMG_NAME = "ads_loop_cur.png"

DEFAULTS = {
    "adb_path": r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe",
    "serial": "192.168.1.100:5555",
    "package": "com.luna.music",
    "ad_wait": "40",
    "popup_check_interval": "2",
    "popup_max_checks": "7",
    "foreground_checks": "3",
    "wait_app_seconds": "60",
    "claim_x": "940",
    "claim_y": "110",
    "popup_x": "540",
    "popup_y": "1200",
    "live_close_x": "1018",
    "live_close_y": "138",
    "target_days": "30",
}

SECTION_MAP = {
    "adb_path": "adb",
    "serial": "adb",
    "package": "adb",
    "ad_wait": "timing",
    "popup_check_interval": "timing",
    "popup_max_checks": "timing",
    "foreground_checks": "timing",
    "wait_app_seconds": "timing",
    "claim_x": "click",
    "claim_y": "click",
    "popup_x": "click",
    "popup_y": "click",
    "live_close_x": "click",
    "live_close_y": "click",
    "target_days": "goal",
}

CONFIG_COMMENTS = {
    "adb_path": "adb.exe 完整路径（失效时程序会自动重新探测）",
    "serial": "手机 IP:5555 或 USB 序列号",
    "package": "应用包名",
    "ad_wait": "广告播放等待秒数",
    "popup_check_interval": "弹窗检测间隔秒",
    "popup_max_checks": "每轮最多检测弹窗次数",
    "foreground_checks": "离开前台连续次数，达到才停止",
    "wait_app_seconds": "启动时等待应用进入前台的最长秒数",
    "claim_x": "右上角领取成功 X",
    "claim_y": "右上角领取成功 Y",
    "popup_x": "弹窗领取奖励 X",
    "popup_y": "弹窗领取奖励 Y",
    "live_close_x": "误入直播间时右上角 X",
    "live_close_y": "误入直播间时右上角 Y",
    "target_days": "领取到第几天免费畅听后自动停止",
}

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def setup_console():
    """Windows 控制台切换 UTF-8，避免中文乱码。"""
    try:
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def get_base_dir():
    """打包后取 exe 所在目录，开发时取脚本所在目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = get_base_dir()
CONFIG_PATH = os.path.join(BASE_DIR, CONFIG_NAME)
LOG_PATH = os.path.join(BASE_DIR, LOG_NAME)
STATE_PATH = os.path.join(BASE_DIR, "claimed_days.json")
IMG_PATH = os.path.join(tempfile.gettempdir(), IMG_NAME)


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_days():
    """读取累计已领取天数；状态文件与 exe 同目录，重启后继续累计。"""
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return max(0, int(data.get("days", 0)))
    except Exception:
        return 0


def save_days(days):
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump({"days": days, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("保存天数状态失败：%s" % e, flush=True)


def _render_config(values):
    lines = [
        "; 汽水音乐看视频领奖励 配置文件",
        "; 修改后保存，下次启动 exe 时生效",
        "",
    ]
    last_section = None
    for key in DEFAULTS:
        section = SECTION_MAP[key]
        if section != last_section:
            lines.append("[%s]" % section)
            last_section = section
        lines.append(
            "%s = %s    ; %s" % (key, values[key], CONFIG_COMMENTS[key])
        )
        if key in ("package", "wait_app_seconds", "live_close_y"):
            lines.append("")
    return "\n".join(lines)


def ensure_config():
    """配置不存在时生成，存在但缺字段时补齐，并保留用户已有值。"""
    parser = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    loaded = {}
    if os.path.exists(CONFIG_PATH):
        for enc in ("utf-8-sig", "gbk"):
            try:
                parser.read(CONFIG_PATH, encoding=enc)
                break
            except Exception:
                continue
        for section in parser.sections():
            for key, value in parser.items(section):
                loaded[key] = value.strip().strip("\"'")

    values = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in loaded and loaded[key] != "":
            values[key] = loaded[key]

    text = _render_config(values)
    if not os.path.exists(CONFIG_PATH) or open(CONFIG_PATH, "r", encoding="utf-8-sig", errors="replace").read() != text:
        with open(CONFIG_PATH, "w", encoding="utf-8-sig") as f:
            f.write(text)
    return values


def _candidate_adbs(configured):
    candidates = [configured]
    candidates.append(os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Android\Sdk\platform-tools\adb.exe"))
    candidates.append(os.path.join(os.environ.get("ANDROID_HOME", ""), r"platform-tools\adb.exe"))
    candidates.append(os.path.join(os.environ.get("ANDROID_SDK_ROOT", ""), r"platform-tools\adb.exe"))
    candidates.append(r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe")
    candidates.append(r"C:\android-sdk\platform-tools\adb.exe")
    candidates.append(r"D:\android-sdk\platform-tools\adb.exe")
    try:
        which = shutil.which("adb")
        if which:
            candidates.append(which)
    except Exception:
        pass
    result = []
    for path in candidates:
        if path and os.path.isfile(path) and path not in result:
            result.append(path)
    return result


def resolve_adb(configured):
    """配置里的 adb 不存在时，自动寻找本机可用的 adb 并回写配置。"""
    if configured and os.path.isfile(configured):
        return configured
    found = _candidate_adbs(configured)
    if not found:
        return configured
    actual = found[0]
    print("配置中的 adb 不存在，已自动改用：%s" % actual, flush=True)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8-sig", errors="replace") as f:
            text = f.read()
        replacement = "adb_path = %s    ; adb.exe 完整路径（失效时程序会自动重新探测）" % actual
        text = re.sub(r"(?m)^\s*adb_path\s*=.*$", lambda _m: replacement, text)
        with open(CONFIG_PATH, "w", encoding="utf-8-sig") as f:
            f.write(text)
    except Exception as e:
        print("回写 adb 路径失败（不影响本次运行）：%s" % e, flush=True)
    return actual


def load_config():
    values = ensure_config()
    values["adb_path"] = resolve_adb(values["adb_path"])
    return values


def make_client(adb_path, serial):
    """统一 adb 调用入口：不使用 shell 管道，避免依赖 grep/findstr。"""
    def call(args, timeout=30, raw=False):
        cmd = [adb_path]
        if not raw:
            cmd += ["-s", serial]
        cmd += list(args)
        try:
            p = subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout,
                creationflags=CREATE_NO_WINDOW,
            )
            out = (p.stdout or b"") + (p.stderr or b"")
            return out.decode("utf-8", "ignore")
        except Exception as e:
            return "ERR:%s" % e

    return call


def device_state(call, serial):
    return call(["get-state"], timeout=10).strip()


def ensure_device(call, serial):
    state = device_state(call, serial)
    if "device" in state and "error" not in state.lower():
        return state
    if ":" in serial:
        call(["connect", serial], timeout=15, raw=True)
        state = device_state(call, serial)
    if "device" not in state or "error" in state.lower():
        raise RuntimeError(
            "adb 设备 %s 未连接（当前状态：%s）。请确认手机已开启无线调试/USB 调试并重新授权。" % (serial, state or "无响应")
        )
    return state


def make_is_foreground(call, pkg):
    def is_foreground():
        out = call(["shell", "dumpsys", "window"], timeout=20)
        if "ERR:" in out[:64]:
            return False
        focused = [line for line in out.splitlines() if "mCurrentFocus" in line]
        if focused:
            return any(pkg in line for line in focused)
        return pkg in out
    return is_foreground


def make_foreground_stable(is_foreground, checks):
    def foreground_stable():
        leaves = 0
        while True:
            if is_foreground():
                if leaves > 0:
                    log("检测到弹窗干扰已恢复汽水音乐，继续循环")
                return True
            leaves += 1
            if leaves >= checks:
                return False
            time.sleep(3)
    return foreground_stable


LIVE_MARKERS = ("LivePlayerActivity", "luna.biz.live", "live.plugin")


def current_focus(call):
    out = call(["shell", "dumpsys", "window"], timeout=20)
    if "ERR:" in out[:64]:
        return ""
    for line in out.splitlines():
        if "mCurrentFocus" in line:
            return line
    return ""


def is_live_room(call):
    focus = current_focus(call)
    return any(marker in focus for marker in LIVE_MARKERS)


def escape_live_room(call, close_xy):
    """误入直播间时点右上角 X 退出；失败再用返回键兜底。"""
    if not is_live_room(call):
        return False
    log("检测到误入直播间，点击右上角 X 退出 (%d,%d)" % (close_xy[0], close_xy[1]))
    for attempt in range(3):
        call(["shell", "input", "tap", str(close_xy[0]), str(close_xy[1])])
        time.sleep(2)
        if not is_live_room(call):
            log("已退出直播间，继续循环")
            return True
        log("仍在直播间，第 %d 次重试" % (attempt + 2))
    call(["shell", "input", "keyevent", "4"])
    time.sleep(2)
    if is_live_room(call):
        log("仍无法退出直播间，请手动关闭；程序继续尝试")
    else:
        log("已通过返回键退出直播间，继续循环")
    return not is_live_room(call)


def make_snap(call):
    def snap(path):
        try:
            cmd = [call.adb_path, "-s", call.serial, "exec-out", "screencap", "-p"]
            p = subprocess.run(
                cmd,
                capture_output=True,
                timeout=30,
                creationflags=CREATE_NO_WINDOW,
            )
            if p.returncode == 0 and len(p.stdout or b"") > 1000:
                with open(path, "wb") as f:
                    f.write(p.stdout)
                return True
        except Exception:
            pass
        return False
    return snap


def popup_visible(img):
    """检测领取奖励按钮：y 1100-1300 区域绿色或红色像素密集。"""
    green = red = total = 0
    for y in range(1100, 1300, 4):
        for x in range(350, 730, 4):
            try:
                r, g, b = img.getpixel((x, y))[:3]
            except Exception:
                continue
            total += 1
            if g > 110 and g > r + 25 and g > b + 25:
                green += 1
            elif r > 130 and r > g + 40 and r > b + 40:
                red += 1
    gr = green / total if total else 0
    rr = red / total if total else 0
    return (gr > 0.2 or rr > 0.2), max(gr, rr)


def ocr_text(path):
    """调用 Windows 系统 OCR 读取弹窗文字（无需联网、无需额外安装包）。"""
    try:
        from winrt.windows.storage.streams import InMemoryRandomAccessStream, DataWriter
        from winrt.windows.graphics.imaging import BitmapDecoder
        from winrt.windows.media.ocr import OcrEngine

        data = open(path, "rb").read()
        stream = InMemoryRandomAccessStream()
        writer = DataWriter(stream)
        writer.write_bytes(data)
        writer.store_async().get()
        stream.seek(0)
        decoder = BitmapDecoder.create_async(stream).get()
        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            return ""
        result = engine.recognize_async(decoder.get_software_bitmap_async().get()).get()
        return "\n".join(line.text for line in result.lines)
    except Exception as e:
        print("OCR 识别失败：%s" % e, flush=True)
        return ""


def parse_reward_text(text):
    """从弹窗文字中解析：还需看几个视频、当前奖励对应第几天。"""
    clean = re.sub(r"\s+", "", text)
    need = None
    m = re.search(r"再看(\d+)个视频", clean)
    if m:
        need = int(m.group(1))
    day = None
    if "今日免费听" in clean:
        day = 1
    elif "明日免费听" in clean:
        day = 2
    else:
        m = re.search(r"第(\d+)日免费听", clean)
        if m:
            day = int(m.group(1))
    return need, day


def wait_foreground(is_foreground, seconds, serial, pkg):
    """启动后等待应用进入前台，而不是直接退出。"""
    if is_foreground():
        return True
    log("手机当前前台不是 %s，等待中（最长 %s 秒）..." % (pkg, seconds))
    deadline = time.time() + max(0, int(seconds))
    while time.time() < deadline:
        time.sleep(2)
        if is_foreground():
            log("已检测到 %s 在前台，开始循环" % pkg)
            return True
    raise RuntimeError(
        "等待超时：手机前台始终不是 %s。请先在手机上打开汽水音乐并停在视频页，然后再启动本程序。" % pkg
    )


def main():
    if "--ocr" in sys.argv:
        idx = sys.argv.index("--ocr")
        if idx + 1 < len(sys.argv):
            text = ocr_text(sys.argv[idx + 1])
            print(text)
            print("解析结果(还需视频数, 第几天):", parse_reward_text(text))
        return

    values = load_config()
    check_only = "--check" in sys.argv

    adb_path = values["adb_path"]
    serial = values["serial"]
    pkg = values["package"]
    ad_wait = int(values["ad_wait"])
    claim_xy = (int(values["claim_x"]), int(values["claim_y"]))
    popup_xy = (int(values["popup_x"]), int(values["popup_y"]))
    live_close_xy = (int(values["live_close_x"]), int(values["live_close_y"]))
    check_interval = int(values["popup_check_interval"])
    max_checks = int(values["popup_max_checks"])
    fg_checks = int(values["foreground_checks"])
    wait_seconds = int(values["wait_app_seconds"])
    target_days = max(1, int(values["target_days"]))

    if "--reset-days" in sys.argv:
        save_days(0)
        print("已重置累计天数为 0", flush=True)
        if check_only:
            return

    claimed_days = load_days()

    if check_only:
        print("配置校验（不操作手机）：")
        for k, v in values.items():
            print("  %s = %s" % (k, v))
        print("日志文件: %s" % LOG_PATH)

    if not os.path.isfile(adb_path):
        raise RuntimeError("找不到 adb.exe：%s。请在 config.ini 中修正 adb_path。" % adb_path)

    call = make_client(adb_path, serial)
    call.adb_path = adb_path
    call.serial = serial
    is_foreground = make_is_foreground(call, pkg)
    foreground_stable = make_foreground_stable(is_foreground, fg_checks)
    snap = make_snap(call)

    state = ensure_device(call, serial)
    if check_only:
        print("adb 状态: %s / %s" % (serial, state))
        print("前台是否 %s: %s" % (pkg, is_foreground()))
        print("是否误入直播间: %s" % is_live_room(call))
        print("已获取免费畅听: %d 天 / 目标 %d 天" % (claimed_days, target_days))
        return

    log("=" * 56)
    log("%s v%s 启动" % (APP_NAME, VERSION))
    log("adb=%s serial=%s" % (adb_path, serial))
    log("ad_wait=%ds claim=%s popup=%s" % (ad_wait, claim_xy, popup_xy))
    log("直播间退出按钮: %s" % (live_close_xy,))
    log("已获取免费畅听: %d 天 / 目标 %d 天" % (claimed_days, target_days))
    log("按 Ctrl+C 或关闭窗口退出；全部配置见同目录 config.ini")

    if claimed_days >= target_days:
        log("已达到目标 %d 天，无需继续领取，程序停止" % target_days)
        return

    wait_foreground(is_foreground, wait_seconds, serial, pkg)
    escape_live_room(call, live_close_xy)

    cycle = 0
    while True:
        escape_live_room(call, live_close_xy)
        if not foreground_stable():
            log("前台不再是汽水音乐，停止循环")
            return
        time.sleep(ad_wait)
        escape_live_room(call, live_close_xy)
        if not foreground_stable():
            log("前台不再是汽水音乐，停止循环")
            return

        log("点击领取成功 (%d,%d)" % claim_xy)
        call(["shell", "input", "tap", str(claim_xy[0]), str(claim_xy[1])])
        time.sleep(3)

        pop_clicked = False
        for _ in range(max_checks):
            escape_live_room(call, live_close_xy)
            if not foreground_stable():
                break
            if snap(IMG_PATH):
                try:
                    pimg = Image.open(IMG_PATH).convert("RGB")
                    pv, pr = popup_visible(pimg)
                    if pv:
                        cycle += 1
                        text = ocr_text(IMG_PATH)
                        need, day = parse_reward_text(text)
                        brief = " / ".join(x.strip() for x in text.splitlines() if x.strip())
                        log("cycle=%d 弹窗文案：%s" % (cycle, brief or "识别失败"))
                        call(["shell", "input", "tap", str(popup_xy[0]), str(popup_xy[1])])
                        pop_clicked = True
                        if day is None or need is None:
                            log("未能识别奖励文案，本次不计数")
                        elif need > 1:
                            label = {1: "今日", 2: "明日"}.get(day, "第%d日" % day)
                            log("还需再看 %d 个视频才能领取「%s免费听」，本次未到账" % (need, label))
                        elif claimed_days > 0 and day > claimed_days + 3:
                            log("识别到第 %d 日与当前 %d 天差距过大，疑似误识别，本次不计数" % (day, claimed_days))
                        else:
                            if day > claimed_days:
                                claimed_days = day
                                save_days(claimed_days)
                            log("已获取 %d 天免费畅听（目标 %d 天，还差 %d 天）" % (
                                claimed_days, target_days, max(0, target_days - claimed_days)))
                            if claimed_days >= target_days:
                                log("已领取满 %d 天免费畅听，任务完成，程序停止" % target_days)
                                return
                        break
                except Exception:
                    pimg = None
            time.sleep(check_interval)
        if not pop_clicked:
            log("本轮未检测到弹窗(可能广告未结束)，继续下一轮")


if __name__ == "__main__":
    setup_console()
    code = 0
    try:
        main()
    except KeyboardInterrupt:
        print("\n用户中断，停止循环", flush=True)
    except Exception as exc:
        code = 1
        message = "程序异常: %s" % exc
        print(message, flush=True)
        try:
            log(message)
        except Exception:
            pass
    finally:
        if "--no-pause" not in sys.argv:
            try:
                input("按回车键退出...")
            except (EOFError, KeyboardInterrupt):
                pass
    sys.exit(code)
