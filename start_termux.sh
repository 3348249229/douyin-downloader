#!/data/data/com.termux/files/usr/bin/bash
# ============================================================
# 抖音视频无水印下载器 —— 安卓 Termux 启动脚本
# 用法：把整个 douyin-downloader 文件夹放到手机，然后：
#   1. 安装 Termux（推荐 F-Droid 版）
#   2. 在 Termux 中执行：  bash start_termux.sh
#   3. 按提示允许存储权限（termux-setup-storage）
#   4. 用手机浏览器打开 http://127.0.0.1:8000/
# 文件默认保存到 ~/storage/downloads（手机下载目录），
# 也可在网页里手动填写其他保存目录。
# ============================================================
set -e
cd "$(dirname "$0")"

if ! command -v python >/dev/null 2>&1; then
    echo "[安装] 未检测到 Python，正在安装（首次约需几分钟）..."
    pkg update -y
    pkg install -y python
fi

# 申请存储权限（弹窗中点允许），使 /sdcard 可写
termux-setup-storage || true

echo ""
echo "======================================================="
echo " 启动 Web 版：请在手机浏览器打开  http://127.0.0.1:8000/"
echo " 保存目录默认：~/storage/downloads （手机下载目录）"
echo " 按 Ctrl+C 停止"
echo "======================================================="
echo ""

exec python douyin_downloader.py --web --host 0.0.0.0 --port 8000 --out "$HOME/storage/downloads"
