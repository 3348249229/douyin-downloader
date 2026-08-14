# -*- coding: utf-8 -*-
"""
抖音视频无水印下载器 —— 双击启动器（.pyw 由 pythonw 运行，无控制台窗口）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import douyin_downloader  # noqa: E402

if __name__ == "__main__":
    try:
        douyin_downloader.run_gui()
    except Exception as exc:  # noqa: BLE001
        import tkinter as tk
        from tkinter import messagebox

        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("抖音视频无水印下载器", "启动失败：%s" % exc)
            root.destroy()
        except Exception:  # noqa: BLE001
            pass
