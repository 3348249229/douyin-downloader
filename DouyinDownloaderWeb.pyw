# -*- coding: utf-8 -*-
"""
抖音视频无水印下载器 —— Web 版启动器（.pyw 由 pythonw 运行，无控制台窗口）。
启动后在浏览器自动打开；手机与电脑同一 Wi-Fi 时，可访问电脑 IP:8000 使用。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import douyin_downloader  # noqa: E402

if __name__ == "__main__":
    try:
        douyin_downloader.serve_web(
            open_browser=True,
            log=lambda m: None,
            default_out=douyin_downloader.load_saved_dir() or douyin_downloader.DEFAULT_OUT,
        )
    except Exception as exc:  # noqa: BLE001
        import tkinter as tk
        from tkinter import messagebox

        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("抖音视频无水印下载器", "Web 版启动失败：%s" % exc)
            root.destroy()
        except Exception:  # noqa: BLE001
            pass
