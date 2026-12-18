# -*- coding: utf-8 -*-
"""Android 入口：启动内置 Web 服务（纯标准库），由 MainActivity 调用。"""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import douyin_downloader  # noqa: E402


def start(save_dir):
    """在后台线程启动 Web 服务（127.0.0.1），返回实际端口。"""
    holder = {}

    def run():
        try:
            douyin_downloader.serve_web(
                host="127.0.0.1",
                port=8000,
                default_out=save_dir,
                log=print,
                open_browser=False,
                port_holder=holder,
            )
        except Exception as exc:  # noqa: BLE001
            print("serve_web FAILED:", repr(exc))
            import traceback
            traceback.print_exc()
            holder["error"] = repr(exc)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    # 等待端口就绪（最多 10 秒）
    for _ in range(200):
        if "port" in holder or "error" in holder:
            break
        time.sleep(0.05)
    if "error" in holder:
        raise RuntimeError("内置服务启动失败：%s" % holder["error"])
    if "port" not in holder:
        raise RuntimeError("内置服务启动超时")
    return holder["port"]
