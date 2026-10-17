#!/usr/bin/env python3
"""Daily Web Login 开机自启动管理（macOS LaunchAgent）。

命令行用法:
    python3 autostart.py install     # 安装并启用开机自启动
    python3 autostart.py uninstall   # 卸载开机自启动
    python3 autostart.py status      # 查看当前状态
    python3 autostart.py plist       # 打印将要写入的 plist 内容
    python3 autostart.py python      # 打印探测到的解释器路径（供 start.sh 复用）

设计要点（改代码前请先读）:

1. 项目位于外置卷（/Volumes/...），登录时该卷可能尚未挂载，此时
   launchd 既找不到 main.py，也无法在卷上创建日志文件，任务会直接失败。
   因此 plist 里 **不直接** 调用 main.py，而是调用一个放在本机磁盘上的
   launcher 脚本（~/Library/Application Support/DailyWebLogin/launch.sh），
   由它轮询等待项目目录出现后再 exec python。

2. launchd 的 StandardOutPath / StandardErrorPath 指向本机
   ~/Library/Logs/DailyWebLogin.launchd.log —— 卷未挂载时也能落盘，
   用于排查「启动阶段」的报错；程序自身的业务日志仍写在项目目录下。

3. KeepAlive 关闭：程序启动时会立即打开全部网址，若崩溃后自动重启会
   反复弹浏览器窗口。用户从菜单「退出」后也不应被拉起来。

4. 本模块只依赖标准库，可用任意 python3 执行（不需要 rumps 等依赖）。

5. 安装时会解析出「依赖完整的 python 解释器绝对路径」写进 launcher：
   登录时 launchd 不读 ~/.zshrc，PATH 里没有 Homebrew，必须写死绝对路径。

6. 「开启自启」= plist 落在 ~/Library/LaunchAgents/ 下，macOS 下次登录自动加载。
   随后的 `launchctl bootstrap` 只是让它立即生效（免去重新登录）。在沙箱 / 非
   GUI 审计会话中 bootstrap 会返回 `5: Input/output error`，这属于环境限制，
   不影响下次登录自启，因此 install() 对此只警告不报错。
"""

import argparse
import os
import plistlib
import shutil
import subprocess
import sys

# ── 常量 ─────────────────────────────────────────────────────────────────────

LABEL = "com.dailyweblogin"

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_LOG = os.path.join(PROJECT_DIR, "daily_web_login.log")

HOME = os.path.expanduser("~")
PLIST_PATH = os.path.join(HOME, "Library", "LaunchAgents", f"{LABEL}.plist")
LAUNCHER_DIR = os.path.join(HOME, "Library", "Application Support", "DailyWebLogin")
LAUNCHER_PATH = os.path.join(LAUNCHER_DIR, "launch.sh")
LAUNCHD_LOG = os.path.join(HOME, "Library", "Logs", "DailyWebLogin.launchd.log")

# 等待外置卷挂载的最长时间 / 轮询间隔（秒）
MOUNT_WAIT_SECONDS = 900
MOUNT_POLL_SECONDS = 5

# 运行 main.py 所需的第三方依赖（用于校验解释器是否可用）
REQUIRED_MODULES = ("rumps", "schedule", "requests", "dotenv", "bs4")

# 解释器候选，按优先级排列；可用环境变量 DAILY_WEB_LOGIN_PYTHON 覆盖
PYTHON_CANDIDATES = (
    os.environ.get("DAILY_WEB_LOGIN_PYTHON", ""),
    "/opt/homebrew/opt/python@3.11/libexec/bin/python3",  # Homebrew 3.11（当前在用）
    "/opt/homebrew/opt/python@3.12/libexec/bin/python3",
    "/opt/homebrew/opt/python@3.13/libexec/bin/python3",
    "/opt/homebrew/bin/python3",
    "/usr/local/bin/python3",
    shutil.which("python3") or "",
    "/usr/bin/python3",
)

PYTHON_CHECK_CMD = "import " + ", ".join(REQUIRED_MODULES)


# ── 解释器探测 ───────────────────────────────────────────────────────────────


def _python_works(path):
    """解释器存在且能导入全部依赖才算可用。"""
    if not path or not os.path.isfile(path):
        return False
    try:
        r = subprocess.run(
            [path, "-c", PYTHON_CHECK_CMD],
            capture_output=True, text=True, timeout=30,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def find_python():
    """返回第一个依赖完整的 python 解释器绝对路径。

    注意：只做 abspath、不做 realpath —— realpath 会把 Homebrew 的
    /opt/homebrew/opt/python@3.11/... 解析成带具体补丁号的 Cellar 路径
    （如 .../Cellar/python@3.11/3.11.15_1/...），一旦 brew 升级补丁版本，
    该路径会被删掉，launcher 就再也起不来了。opt/ 下的软链是稳定的。
    """
    seen = set()
    for path in PYTHON_CANDIDATES:
        path = os.path.abspath(path) if path else ""
        if not path or path in seen:
            continue
        seen.add(path)
        if _python_works(path):
            return path
    raise RuntimeError(
        "找不到可用的 python3 解释器（需要能 import "
        + ", ".join(REQUIRED_MODULES)
        + "）。\n请先执行: pip install -r requirements.txt\n"
        "或指定解释器: DAILY_WEB_LOGIN_PYTHON=/path/to/python3 python3 autostart.py install"
    )


# ── 文件内容生成 ─────────────────────────────────────────────────────────────


def render_launcher(python_bin):
    """生成放在本机磁盘上的 launchd 启动包装脚本。

    脚本必须放在本机磁盘（而非外置卷）——否则卷未挂载时连它自己都读不到。
    """
    return f"""#!/bin/bash
# Daily Web Login - launchd 启动包装脚本
# 由 autostart.py install 自动生成，请勿手动修改（改动会在下次安装时被覆盖）。
#
# 为什么需要它：
#   项目在外置卷 {PROJECT_DIR}
#   登录时卷可能尚未挂载，直接让 launchd 执行 main.py 会因文件不存在而失败。
#   这里先轮询等待项目文件出现（最多 {MOUNT_WAIT_SECONDS} 秒），再 exec 启动程序。

PROJECT_DIR={_sh(PROJECT_DIR)}
PYTHON_BIN={_sh(python_bin)}
MAIN_PY="$PROJECT_DIR/main.py"
WAIT_SECONDS={MOUNT_WAIT_SECONDS}
INTERVAL={MOUNT_POLL_SECONDS}

ts() {{ date '+%Y-%m-%d %H:%M:%S'; }}

# 注意：变量一律写成 ${{VAR}} 花括号形式。bash 在 $VAR 紧跟多字节字符
# （如中文逗号「，」）时会把它当变量名的一部分，导致展开为空/输出乱码。
waited=0
while [ ! -f "$MAIN_PY" ]; do
    if [ "$waited" -ge "$WAIT_SECONDS" ]; then
        echo "[$(ts)] 等待 ${{WAIT_SECONDS}}s 后仍未找到 ${{MAIN_PY}}，放弃启动（卷是否已挂载？）" >&2
        exit 1
    fi
    if [ "$waited" -eq 0 ]; then
        echo "[$(ts)] 等待项目目录挂载: ${{PROJECT_DIR}}"
    fi
    sleep "$INTERVAL"
    waited=$((waited + INTERVAL))
done

echo "[$(ts)] 启动 Daily Web Login (python: ${{PYTHON_BIN}})"
cd "$PROJECT_DIR" || exit 1
exec "$PYTHON_BIN" "$MAIN_PY"
"""


def render_plist(python_bin):
    """生成 LaunchAgent plist 字典（调用本机 launcher，而非卷上的 main.py）。"""
    return {
        "Label": LABEL,
        "ProgramArguments": ["/bin/bash", LAUNCHER_PATH],
        # 不要设置 WorkingDirectory 为项目目录：卷未挂载时 launchd 会启动失败
        "RunAtLoad": True,          # 登录 / 加载时启动
        "KeepAlive": False,         # 退出或崩溃后不自动拉起（避免反复弹浏览器）
        "ThrottleInterval": 30,
        "LimitLoadToSessionType": "Aqua",   # 需要图形会话（菜单栏 / 通知）
        "StandardOutPath": LAUNCHD_LOG,     # 放在本机磁盘，卷未挂载也能写
        "StandardErrorPath": LAUNCHD_LOG,
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "en_US.UTF-8",
        },
        "ProcessType": "Interactive",
    }


def _sh(s):
    """单引号安全包裹 shell 字符串。"""
    return "'" + str(s).replace("'", "'\\''") + "'"


def plist_xml(python_bin):
    return plistlib.dumps(render_plist(python_bin), sort_keys=False).decode("utf-8")


# ── launchctl 封装 ───────────────────────────────────────────────────────────


def _launchctl(*args):
    try:
        return subprocess.run(
            ["/bin/launchctl", *args], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))


def _domain():
    return f"gui/{os.getuid()}"


def is_installed():
    """plist 是否已存在（= 已启用开机自启动）。"""
    return os.path.isfile(PLIST_PATH)


def is_loaded():
    """任务是否已被 launchd 加载。"""
    return _launchctl("print", f"{_domain()}/{LABEL}").returncode == 0


def is_running():
    """任务当前是否处于运行状态（解析 launchctl print 的 state 行）。"""
    r = _launchctl("print", f"{_domain()}/{LABEL}")
    if r.returncode != 0:
        return False
    for line in r.stdout.splitlines():
        line = line.strip()
        if line.startswith("state ="):
            return "running" in line
    return False


# ── install / uninstall ──────────────────────────────────────────────────────


def install():
    """安装并启用开机自启动，返回 (ok, message)。

    关键点：只要 plist 落在 ~/Library/LaunchAgents/ 下，macOS 在**下次登录时
    就会自动加载**它 —— 这一步本身就完成了「开机自启动」。
    随后的 launchctl bootstrap 只是为了「立即生效、不用重新登录」，
    属于 best-effort：在受限环境（沙箱、非 GUI 审计会话）里会返回
    `Bootstrap failed: 5: Input/output error`，此时不影响下次登录自启。
    """
    python_bin = find_python()

    # 1. 写 launcher（本机磁盘）
    os.makedirs(LAUNCHER_DIR, exist_ok=True)
    with open(LAUNCHER_PATH, "w", encoding="utf-8") as f:
        f.write(render_launcher(python_bin))
    os.chmod(LAUNCHER_PATH, 0o755)

    # 2. 写 plist（放好即等于开启下次登录自启）
    os.makedirs(os.path.dirname(PLIST_PATH), exist_ok=True)
    with open(PLIST_PATH, "wb") as f:
        plistlib.dump(render_plist(python_bin), f, sort_keys=False)
    os.chmod(PLIST_PATH, 0o644)

    # 3. best-effort：立即加载，省去重新登录
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    _launchctl("enable", f"{_domain()}/{LABEL}")
    r = _launchctl("bootstrap", _domain(), PLIST_PATH)
    loaded = is_loaded()

    lines = [
        "开机自启动已启用（下次登录 macOS 自动启动）",
        f"  python   : {python_bin}",
        f"  plist    : {PLIST_PATH}",
        f"  launcher : {LAUNCHER_PATH}",
        f"  启动日志 : {LAUNCHD_LOG}",
    ]
    if loaded:
        lines.append("  ✓ 已立即加载并启动，无需重新登录")
    else:
        lines += [
            "  ⚠️ 未能立即加载（当前环境不允许写入 launchd 域，属正常现象）",
            "     下次登录后会自动生效；若想现在就生效，请在「终端」执行：",
            f"     launchctl bootstrap gui/{os.getuid()} {PLIST_PATH}",
        ]
    if r.returncode != 0 and r.stderr.strip():
        lines.append(f"     (launchctl: {r.stderr.strip().splitlines()[0]})")
    return True, "\n".join(lines)


def uninstall():
    """卸载开机自启动，返回 (ok, message)。

    ok 以「plist 是否已删除」为准 —— 删除 plist 即已关闭下次登录自启；
    bootout 失败只表示当前进程没能立刻停掉任务，不影响结果。
    """
    r = _launchctl("bootout", f"{_domain()}/{LABEL}")

    if not os.path.isfile(PLIST_PATH):
        msg = "开机自启动已关闭（plist 不存在，无需删除）"
        if is_loaded():
            msg += f"\n⚠️ 任务仍处于加载状态，可执行: launchctl bootout gui/{os.getuid()}/{LABEL}"
        return True, msg

    try:
        os.remove(PLIST_PATH)
    except OSError as e:
        return False, f"删除 plist 失败: {e}\nplist: {PLIST_PATH}"

    msg = "开机自启动已关闭（下次登录不再自动启动）"
    if is_loaded():
        msg += (
            "\n⚠️ 当前任务仍被 launchd 加载（本次未成功停止），"
            "它不会影响下次登录的自启开关。如需立刻停掉：\n"
            f"  launchctl bootout gui/{os.getuid()}/{LABEL}"
        )
    elif r.returncode != 0 and r.stderr.strip():
        msg += f"\n  (launchctl: {r.stderr.strip().splitlines()[0]})"
    return True, msg


def status():
    """返回状态信息字符串。"""
    lines = [
        f"Label        : {LABEL}",
        f"项目目录     : {PROJECT_DIR}",
        f"plist        : {PLIST_PATH}",
        f"  ├ 已安装   : {'是' if is_installed() else '否'}",
        f"  └ 已加载   : {'是' if is_loaded() else '否'}"
        + ("（运行中）" if is_running() else ""),
        f"launcher     : {LAUNCHER_PATH}",
        f"  └ 存在     : {'是' if os.path.isfile(LAUNCHER_PATH) else '否'}",
        f"launchd 日志 : {LAUNCHD_LOG}",
        f"业务日志     : {PROJECT_LOG}",
    ]
    try:
        lines.append(f"解释器       : {find_python()}")
    except RuntimeError as e:
        lines.append(f"解释器       : ⚠️ {e}")
    return "\n".join(lines)


# ── CLI ──────────────────────────────────────────────────────────────────────


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="autostart.py",
        description="Daily Web Login 开机自启动管理（macOS LaunchAgent）",
    )
    parser.add_argument(
        "action",
        choices=["install", "uninstall", "status", "plist", "python"],
        help="install=启用并立即加载 / uninstall=关闭 / status=查看状态 / "
             "plist=打印 plist 内容 / python=打印探测到的解释器路径",
    )
    args = parser.parse_args(argv)

    try:
        if args.action == "install":
            ok, msg = install()
            print(msg)
            return 0 if ok else 1
        if args.action == "uninstall":
            ok, msg = uninstall()
            print(msg)
            return 0 if ok else 1
        if args.action == "status":
            print(status())
            return 0
        if args.action == "plist":
            print(plist_xml(find_python()))
            return 0
        if args.action == "python":
            # 供 start.sh 复用：只输出路径，不输出其他内容
            print(find_python())
            return 0
    except RuntimeError as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
