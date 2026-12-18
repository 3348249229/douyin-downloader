# 抖音视频无水印下载器

粘贴抖音分享链接，一键解析并保存**无水印**视频（MP4）与图文（含动态图视频）。

**Windows + Android 双端可用**：桌面图形界面、命令行、Web 版（手机浏览器可访问）、
Android APK、Termux。纯 Python 标准库实现，**零第三方依赖**。

## 功能

- 支持 `v.douyin.com` 短链接、`douyin.com/video/…`、`douyin.com/note/…`、
  `iesdouyin.com/share/video/…` 等常见分享格式，可整段粘贴分享文案
- **视频**：无水印 MP4（`play_addr` 无水印直链优先）
- **图文（多图）**：无水印图片全部保存，按序号存入 `昵称_ID/` 文件夹
- **动态图文（live photo）**：每张图附带的动态视频一并保存（`NN.mp4` 与图片同序号）
- **批量**：一次粘贴多个链接逐个下载
- 下载前校验文件头（MP4 `ftyp` / 图片魔数），临时文件写完后原子替换，避免半截文件
- 优先解析移动分享页数据（`_ROUTER_DATA`），详情 API 作回退，更快更稳
- 保存目录自动记忆（`config.json`）；抖音限流自动退避重试并给出明确提示
- **现代化界面**：桌面 GUI 与 Web 版均已重设计——深色/浅色主题、实时日志、
  结果卡片、视频/图片在线预览、一键下载到本机；Web 版断线自动重连并回放日志

## 快速开始

| 平台 | 方式 | 命令 / 入口 |
| --- | --- | --- |
| Windows | 桌面 GUI | 双击 `DouyinDownloader.pyw` 或 `run.bat` |
| Windows / 手机 | Web 版 | 双击 `DouyinDownloaderWeb.pyw`，手机浏览器访问 `http://电脑IP:8000/` |
| Windows / Linux | 命令行 | `python douyin_downloader.py "分享链接" [--out 目录]` |
| Android | APK | 安装 `DouyinDownloader-v1.1.apk` |
| Android | Termux | `bash start_termux.sh` |

详细用法见 **[docs/使用说明.md](docs/使用说明.md)**。

## 项目结构

```
douyin-downloader/
├── douyin_downloader.py        # 核心程序（解析/下载/GUI/Web/CLI，单文件纯标准库）
├── DouyinDownloader.pyw        # Windows 桌面 GUI 启动器
├── DouyinDownloaderWeb.pyw     # Windows Web 版启动器
├── run.bat                     # 桌面版启动器（无窗口，Python 缺失时提示）
├── DouyinDownloader-v1.1.apk   # 已构建的 Android APK
├── start_termux.sh             # Android Termux 启动脚本
├── android-app/                # Android APK 工程（Chaquopy + WebView）
├── tests/test_parser.py        # 35 项单元/集成测试（Mock，不联网）
├── docs/                       # 项目文档（使用说明 / 构建指南 / 工作原理）
└── .github/workflows/build-apk.yml  # 云端自动构建 APK
```

## 文档

- **[docs/使用说明.md](docs/使用说明.md)** —— 各平台详细使用方式与常见问题
- **[docs/构建指南.md](docs/构建指南.md)** —— 运行测试、本地/云端重新构建 APK
- **[docs/工作原理.md](docs/工作原理.md)** —— 架构、解析流程、无水印原理、目录说明

## 环境要求

- Windows / macOS / Linux / Android（Termux）
- Python 3.8+（Windows 安装时勾选默认选项即可；Android APK 无需任何环境）

## 免责声明

本工具仅供个人学习、研究使用。请遵守抖音平台规则及相关法律法规，
尊重原作者版权，下载内容请勿用于商业用途或二次传播。
