#!/bin/bash
# 后台启动 Daily Web Login，关闭终端后仍继续运行
DIR="$(cd "$(dirname "$0")" && pwd)"

# 解释器探测交给 autostart.py：它按优先级找出「依赖完整」的 python 绝对路径，
# 不依赖 PATH。直接 `command -v python3` 可能拿到缺 rumps 的解释器
# （系统 /usr/bin/python3 3.9 缺 bs4；某些环境 PATH 里的 python3 缺 rumps）。
# autostart.py 只用标准库，用任意 python3 都能跑。
BOOTSTRAP_PYTHON="$(command -v python3 || echo /usr/bin/python3)"
PYTHON="$("$BOOTSTRAP_PYTHON" "$DIR/autostart.py" python 2>/dev/null)"
if [ -z "$PYTHON" ]; then
    echo "错误: 找不到依赖完整的 python3（需能 import rumps/schedule/requests/dotenv/bs4）" >&2
    echo "      请先执行: pip install -r $DIR/requirements.txt" >&2
    echo "      或指定解释器: DAILY_WEB_LOGIN_PYTHON=/path/to/python3 $0" >&2
    exit 1
fi

# 杀掉已运行的旧实例（避免 rumps 菜单栏项冲突）
# 按完整路径匹配，避免误杀其他目录下同名的 main.py
# 注：若已开启开机自启动，被 kill 的是 launchd 拉起的实例；
#     由于 plist 里 KeepAlive=false，launchd 不会把它再拉起来，
#     开机自启动开关本身不受影响（下次登录照常启动）。
pkill -f "$DIR/main.py" 2>/dev/null
sleep 1

# 不使用 nohup（nohup 的 stdin 重定向会阻断 rumps 的 Cocoa WindowServer 连接），
# 改用 disown 方式让进程脱离当前 shell
# stderr 追加到日志文件，方便排查启动失败
"$PYTHON" "$DIR/main.py" >> "$DIR/daily_web_login.log" 2>&1 &
PID=$!
disown $PID

# 等待 1 秒后检查进程是否存活
sleep 1
if ! kill -0 $PID 2>/dev/null; then
    echo "⚠️  进程启动后立即退出 (PID: $PID)，请检查日志:" >&2
    echo "    tail -20 $DIR/daily_web_login.log" >&2
    exit 1
fi

echo "Daily Web Login 已在后台启动 (PID: $PID)"
echo "解释器: $PYTHON"
echo "菜单栏会出现 🌐 图标，可通过菜单退出"
