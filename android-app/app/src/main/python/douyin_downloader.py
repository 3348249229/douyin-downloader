#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抖音视频无水印下载器
====================
粘贴抖音分享链接（如 "8.43 abc:/ 复制打开抖音... https://v.douyin.com/xxxx/"），
自动解析真实视频地址并保存无水印 MP4 文件。

用法：
    python douyin_downloader.py "分享链接或整段分享文本" [--out 保存目录]
    python douyin_downloader.py --gui          # 打开图形界面
    python douyin_downloader.py                # 无参数时默认打开图形界面

原理：
    1. 跟随 v.douyin.com 短链跳转，提取视频 ID；
    2. 访问 m.douyin.com 分享页获取 ttwid 访问凭证；
    3. 调用 web 详情 API 拿到作品数据，从 play_addr（无水印）提取视频直链；
       download_addr 在现行接口中带水印（watermark=1），仅作最后兜底；
    4. 按优先级逐个尝试下载，校验 MP4 文件头后落盘。

仅依赖 Python 标准库（urllib + tkinter），无需 pip 安装任何第三方包。
"""

import argparse
import collections
import html
import http.cookiejar
import json
import os
import queue
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 控制台输出容错：保留系统原生编码，仅将无法编码的字符替换为 ?，
# 避免昵称含 emoji 等字符时在 GBK 控制台触发 UnicodeEncodeError。
for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(errors="replace")
        except Exception:
            pass

APP_NAME = "抖音视频无水印下载器"
APP_VERSION = "1.1"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(BASE_DIR, "downloads")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")


# --------------------------------------------------------------------------
# 配置持久化（记忆保存目录等）
# --------------------------------------------------------------------------

def load_config():
    """读取本地配置，返回 dict；文件缺失/损坏时返回空 dict。"""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_config(cfg):
    """保存配置到本地（先写临时文件再替换，避免写一半损坏）；失败静默忽略。"""
    tmp = CONFIG_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_FILE)
    except Exception:  # noqa: BLE001
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def remember_save_dir(path):
    """只更新 save_dir 字段，保留配置中的其它键。"""
    path = (path or "").strip()
    if not path:
        return
    cfg = load_config()
    cfg["save_dir"] = path
    save_config(cfg)


def load_saved_dir():
    """读取上次使用的保存目录；目录不存在时返回空串。"""
    saved = (load_config().get("save_dir") or "").strip()
    return saved if saved and os.path.isdir(saved) else ""

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1"
)

URL_RE = re.compile(r"https?://[^\s\"'<>，。；、【】（）()\[\]{}]+", re.IGNORECASE)
URL_TRAILING = ".,;:!?)]}>"
VIDEO_ID_RES = [
    re.compile(r"/share/video/(\d+)"),
    re.compile(r"/share/note/(\d+)"),
    re.compile(r"/video/(\d+)"),
    re.compile(r"/note/(\d+)"),
    re.compile(r"[?&](?:modal_id|aweme_id|vid|item_id)=(\d{15,})"),
]
AWEME_ID_RES = [
    re.compile(r'"aweme_id"\s*:\s*"?(\d{15,})'),
    re.compile(r'"itemId"\s*:\s*"?(\d{15,})'),
]
RENDER_DATA_RE = re.compile(
    r'<script id="RENDER_DATA" type="application/json">(.*?)</script>', re.S
)
ROUTER_DATA_RE = re.compile(
    r"<script[^>]*>([^<]*window\._ROUTER_DATA\s*=\s*)(.*?)</script>", re.S
)
# 占位模板：mime_type 紧跟问号、无真实签名；DASH 流地址不是单文件 MP4，均跳过
TEMPLATE_URL_RE = re.compile(r"/aweme/v1/play(?:wm)?/\?mime_type=")
DASH_URL_RE = re.compile(r"/aweme/v1/play/dash/")
# 人机验证页特征（注意：正常分享页 JS 里也会出现 captcha 资源名，不能仅凭 "captcha" 判断）
ANTIBOT_MARKERS = (
    "请完成下列验证",
    "拖动滑块",
    "验证码中间页",
    "captcha-verify-container",
    "captcha_container",
    "verify-bar",
    "secsdk-captcha",
    "访问验证",
)
FILTER_REASON_MESSAGES = {
    "SYSTEM_ITEM_NOT_EXIST": "作品不存在或已被删除",
    "author_level_ban": "作品因作者原因不可见（可能被限制或设为私密）",
    "status_audit_self_see": "作品仅作者自己可见（审核中或已设为私密）",
    "status_deleted": "作品已被删除",
    "status_self_see": "作品已设为私密",
}


# --------------------------------------------------------------------------
# 网络层
# --------------------------------------------------------------------------

def make_opener(ua=DESKTOP_UA, cookiejar=None):
    """创建带 Cookie 管理和默认浏览器请求头的 opener。可传入共享 cookiejar。"""
    cj = cookiejar if cookiejar is not None else http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [
        ("User-Agent", ua),
        (
            "Accept",
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8",
        ),
        ("Accept-Language", "zh-CN,zh;q=0.9,en;q=0.8"),
    ]
    return opener


def http_get(opener, url, referer=None, timeout=30):
    headers = {}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    return opener.open(req, timeout=timeout)


def _close_resp(resp):
    """尽力关闭响应；兼容测试中的简易 FakeResp（无 close 方法）。"""
    close = getattr(resp, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------
# 链接解析
# --------------------------------------------------------------------------

def extract_urls(text):
    """从分享文本中提取所有 http(s) 链接，去掉尾部标点，去重保序。"""
    urls = []
    for raw in URL_RE.findall(text or ""):
        u = raw.rstrip(URL_TRAILING)
        if u and u not in urls:
            urls.append(u)
    return urls


def resolve_share_url(opener, url):
    """跟随短链跳转，返回 (最终地址, 页面内容)。"""
    resp = http_get(opener, url)
    try:
        final_url = resp.geturl()
        body = resp.read().decode("utf-8", "ignore")
    finally:
        _close_resp(resp)
    return final_url, body


def find_video_id(final_url, body=""):
    """从最终地址或页面内容中提取视频 ID。"""
    for rx in VIDEO_ID_RES:
        m = rx.search(final_url or "")
        if m:
            return m.group(1)
    for rx in AWEME_ID_RES:
        m = rx.search(body or "")
        if m:
            return m.group(1)
    m = re.search(r"/(\d{15,})", final_url or "")
    if m:
        return m.group(1)
    return None


def fetch_mobile_page(opener, video_id, log=lambda m: None, retries=2):
    """
    访问 m.douyin.com 分享页：响应会下发 ttwid 凭证，页面含 _ROUTER_DATA。
    抖音限流时可能 403/验证页，做有限次退避重试。
    """
    url = "https://m.douyin.com/share/video/%s" % video_id
    for attempt in range(1, retries + 1):
        resp = None
        try:
            resp = http_get(opener, url, referer="https://m.douyin.com/", timeout=20)
            return resp.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as exc:
            log("  分享页请求 %s（第 %d/%d 次）" % (exc.code, attempt, retries))
        except Exception as exc:  # noqa: BLE001
            log("  分享页请求异常：%s（第 %d/%d 次）" % (exc, attempt, retries))
        finally:
            if resp is not None:
                _close_resp(resp)
        if attempt < retries:
            time.sleep(2 * attempt)
    return ""


def fetch_detail_api(opener, video_id, log=lambda m: None, retries=3):
    """
    调用 web 详情 API 获取作品 JSON。抖音限流会间歇返回 403/反爬壳，
    做有限次退避重试。返回 dict 或 None。
    """
    url = (
        "https://www.douyin.com/aweme/v1/web/aweme/detail/"
        "?aweme_id=%s&aid=6383&device_platform=webapp&channel=channel_pc_web"
        "&pc_client_type=1&version_code=190500&version_name=19.5.0"
        "&cookie_enabled=true&screen_width=1920&screen_height=1080"
        "&browser_language=zh-CN&browser_platform=Win32&browser_name=Chrome"
        "&browser_version=124.0.0.0&browser_online=true&engine_name=Blink"
        "&engine_version=124.0.0.0&os_name=Windows&os_version=10&platform=PC"
        % video_id
    )
    for attempt in range(1, retries + 1):
        resp = None
        try:
            resp = http_get(opener, url, referer="https://www.douyin.com/", timeout=20)
            body = resp.read()
            if body.lstrip().startswith(b"<"):
                log("  API 返回反爬页面（第 %d/%d 次）" % (attempt, retries))
            else:
                try:
                    data = json.loads(body.decode("utf-8", "ignore"))
                    return data if isinstance(data, dict) else None
                except Exception:  # noqa: BLE001
                    log("  API 返回非 JSON（第 %d/%d 次）" % (attempt, retries))
        except urllib.error.HTTPError as exc:
            log("  API 请求 %s（第 %d/%d 次）" % (exc.code, attempt, retries))
        except Exception as exc:  # noqa: BLE001
            log("  API 请求异常：%s（第 %d/%d 次）" % (exc, attempt, retries))
        finally:
            if resp is not None:
                _close_resp(resp)
        if attempt < retries:
            time.sleep(2 * attempt)
    return None


# --------------------------------------------------------------------------
# 页面/接口数据解析
# --------------------------------------------------------------------------

def parse_render_data(html_text):
    """解析分享页 <script id="RENDER_DATA"> 中的 URL 编码 JSON。"""
    m = RENDER_DATA_RE.search(html_text or "")
    if not m:
        return None
    raw = html.unescape(m.group(1)).strip()
    try:
        return json.loads(urllib.parse.unquote(raw))
    except Exception:
        try:
            return json.loads(raw)
        except Exception:
            return None


def parse_router_data(html_text):
    """解析页面中的 window._ROUTER_DATA JSON。"""
    m = ROUTER_DATA_RE.search(html_text or "")
    if not m:
        return None
    raw = m.group(2).strip().rstrip(";").strip()
    try:
        return json.loads(raw)
    except Exception:
        return None


def collect_video_urls(data):
    """
    递归遍历 JSON：
      - play_addr 的 url_list（现行接口中为无水印版本，优先）
      - download_addr 的 url_list（现行接口中带 watermark=1，有水印，兜底）
    返回 (urls_play, urls_download, uri, nickname)。
    """
    urls_play, urls_download = [], []
    uri, nickname = None, None

    def collect(addr, target):
        nonlocal uri
        if not isinstance(addr, dict):
            return
        lst = addr.get("url_list")
        if isinstance(lst, list):
            for u in lst:
                if isinstance(u, str) and u.strip():
                    target.append(u.strip())
        if not uri and isinstance(addr.get("uri"), str):
            uri = addr["uri"]

    def walk(o):
        nonlocal nickname
        if isinstance(o, dict):
            if "play_addr" in o:
                collect(o["play_addr"], urls_play)
            if "download_addr" in o:
                collect(o["download_addr"], urls_download)
            if not nickname and isinstance(o.get("author"), dict):
                nick = o["author"].get("nickname")
                if isinstance(nick, str):
                    nickname = nick
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    return urls_play, urls_download, uri, nickname


def normalize_candidates(urls_play, urls_download, uri):
    """
    生成按优先级排列的候选地址（越靠前越优先，均为无水印优先）：
      1. play_addr 直链（CDN / 签名 play 地址）
      2. 由 uri 构造的 play 无水印地址
      3. download_addr（现行接口带水印，仅兜底）
      4. snssdk 无水印地址（最后兜底）
    """
    cands = []

    def add(u):
        u = (u or "").strip()
        if not u or TEMPLATE_URL_RE.search(u) or DASH_URL_RE.search(u):
            return
        u2 = u.replace("playwm", "play")
        if u2 not in cands:
            cands.append(u2)
        if u != u2 and u not in cands:
            cands.append(u)

    for u in urls_play:
        add(u)
    if uri:
        fb = "https://www.douyin.com/aweme/v1/play/?video_id=%s&ratio=720p&line=0" % uri
        if fb not in cands:
            cands.append(fb)
    for u in urls_download:
        add(u)
    if uri:
        fb = "https://aweme.snssdk.com/aweme/v1/play/?video_id=%s&ratio=720p&line=0" % uri
        if fb not in cands:
            cands.append(fb)
    return cands


def meta_video_url(html_text):
    """从 og:video 元标签提取直链（页面回退时的补充）。"""
    for m in re.finditer(r"<meta[^>]+>", html_text or "", re.I):
        tag = m.group(0)
        if "og:video" in tag.lower():
            cm = re.search(r'content=["\']([^"\']+)', tag, re.I)
            if cm:
                return cm.group(1)
    return None


def collect_note_images(data):
    """
    递归查找图文作品的 images 数组，返回每张图的展示地址（无水印）。
    动态图文（live photo）的每张图还附带 video（动态视频），一并提取。
    返回：[{"url_list": [图地址...], "video": {"play_addr": {"url_list": [动态视频地址...]}}}, ...]
    仅取 url_list（展示图模板），download_url_list 为带水印模板，不采用。
    """
    found = []

    def clean_urls(lst):
        out = []
        for u in lst or []:
            if not isinstance(u, str):
                continue
            u = u.strip()
            if not u or TEMPLATE_URL_RE.search(u) or DASH_URL_RE.search(u):
                continue
            if u not in out:
                out.append(u)
        return out

    def walk(o):
        if found:
            return
        if isinstance(o, dict):
            imgs = o.get("images")
            if (isinstance(imgs, list) and imgs
                    and isinstance(imgs[0], dict) and "url_list" in imgs[0]):
                for im in imgs:
                    if not isinstance(im, dict):
                        continue
                    entry = {}
                    ul = clean_urls(im.get("url_list")) or clean_urls(im.get("download_url_list"))
                    if ul:
                        entry["url_list"] = ul
                    v = im.get("video")
                    if isinstance(v, dict):
                        pa = v.get("play_addr") or {}
                        vul = clean_urls(pa.get("url_list") if isinstance(pa, dict) else None)
                        if vul:
                            entry["video"] = {"play_addr": {"url_list": vul}}
                    if entry.get("url_list"):
                        found.append(entry)
                return  # 取到第一组 images 即停止
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    return found


def looks_like_antibot(html_text):
    """判断页面是否为人机验证/拦截页（正常分享页 JS 里也会出现 captcha 字样，需按特征标记判断）。"""
    text = html_text or ""
    if not text:
        return False
    low = text.lower()
    return any(marker.lower() in low for marker in ANTIBOT_MARKERS)


def page_filter_reason(parsed):
    """从页面数据中提取作品过滤原因（作品不存在/私密/审核中），返回可读提示或 None。"""
    reason = None

    def walk(o):
        nonlocal reason
        if reason is not None:
            return
        if isinstance(o, dict):
            fl = o.get("filter_list")
            if isinstance(fl, list):
                for item in fl:
                    if isinstance(item, dict) and isinstance(item.get("filter_reason"), str):
                        reason = item["filter_reason"]
                        return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(parsed)
    if not reason:
        return None
    msg = FILTER_REASON_MESSAGES.get(reason)
    if msg:
        return msg
    return "作品不可见（%s）" % reason


def page_has_data_script(html_text):
    """页面是否包含 _ROUTER_DATA / RENDER_DATA 脚本块。"""
    return parse_router_data(html_text) is not None or parse_render_data(html_text) is not None


def parse_page_data(html_text):
    """从页面中解析 _ROUTER_DATA / RENDER_DATA，返回非空 dict 或 None。"""
    parsed = parse_router_data(html_text)
    if parsed is None:
        parsed = parse_render_data(html_text)
    return parsed if parsed else None


# --------------------------------------------------------------------------
# 下载
# --------------------------------------------------------------------------

def guess_ext(url):
    """根据 URL 猜测图片扩展名，默认 .jpg。"""
    m = re.search(r"\.(jpe?g|png|webp|gif|avif|heic)(?:\?|$)", url or "", re.I)
    if m:
        ext = m.group(1).lower()
        return ".jpg" if ext == "jpeg" else "." + ext
    return ".jpg"


def sniff_image_ext(head):
    """按文件头魔数识别图片类型，返回扩展名；不是图片返回 None。"""
    if head[:2] == b"\xff\xd8":
        return ".jpg"
    if head[:4] == b"\x89PNG":
        return ".png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[:4] == b"GIF8":
        return ".gif"
    if head[:4] == b"\x00\x00\x01\x00":
        return ".ico"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"avif", b"avis"):
            return ".avif"
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return ".heic"
    return None


def _part_path(dest_path):
    return dest_path + ".part"


def _remove_quietly(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def download_image(opener, url, dest_path, referer="https://www.douyin.com/"):
    """下载图片到 dest_path，校验图片魔数并按实际格式修正扩展名；失败抛异常。
    返回实际保存的路径（扩展名可能与 dest_path 不同）。"""
    req = urllib.request.Request(url, headers={"Referer": referer})
    resp = opener.open(req, timeout=60)
    part = _part_path(dest_path)
    try:
        head = resp.read(16)
        if not head:
            raise RuntimeError("响应为空")
        real_ext = sniff_image_ext(head)
        if head[:1] == b"<" or not real_ext:
            raise RuntimeError("返回的不是图片文件（可能是验证页/防盗链/链接失效）")
        # 以实际文件头为准修正扩展名（例如 URL 无扩展名但内容为 webp）
        dest_path = os.path.splitext(dest_path)[0] + real_ext
        part = _part_path(dest_path)
        with open(part, "wb") as f:
            f.write(head)
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
        os.replace(part, dest_path)
        return dest_path
    except Exception:
        _remove_quietly(part)
        raise
    finally:
        _close_resp(resp)


def download_video(opener, url, dest_path, referer="https://www.douyin.com/", progress=None):
    """下载视频到 dest_path，校验是否为 MP4；失败抛异常。
    先写入 .part 临时文件，成功后原子替换，避免中断留下半截文件。
    progress(downloaded_bytes, total_bytes) 可选回调，约每 1MB 触发一次。"""
    req = urllib.request.Request(url, headers={"Referer": referer})
    resp = opener.open(req, timeout=60)
    part = _part_path(dest_path)
    try:
        head = resp.read(16)
        if not head:
            raise RuntimeError("响应为空")
        content_type = (resp.headers.get("Content-Type") or "").lower()
        is_video = b"ftyp" in head[:16] or "video" in content_type or "mp4" in content_type
        if head[:1] in (b"<", b"{", b"[") or not is_video:
            raise RuntimeError("返回的不是视频文件（可能是验证页/防盗链/链接失效）")
        total = 0
        try:
            total = int(resp.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            total = 0
        downloaded = len(head)
        last_report = 0
        with open(part, "wb") as f:
            f.write(head)
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                if progress and downloaded - last_report >= (1 << 20):
                    last_report = downloaded
                    progress(downloaded, total)
        if total and downloaded < total:
            raise RuntimeError("下载不完整（%d/%d 字节）" % (downloaded, total))
        os.replace(part, dest_path)
        if progress:
            progress(downloaded, total or downloaded)
        return dest_path
    except Exception:
        _remove_quietly(part)
        raise
    finally:
        _close_resp(resp)


# --------------------------------------------------------------------------
# 核心流程
# --------------------------------------------------------------------------

_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    "%s%d" % (p, i) for p in ("COM", "LPT") for i in range(1, 10)
}


def sanitize(name):
    name = re.sub(r"[\x00-\x1f\x7f]+", "", name or "")
    name = re.sub(r'[\\/:*?"<>|]+', "_", name).strip(" .")
    name = name[:80].strip(" .")
    if not name:
        return "douyin"
    if name.upper().split(".")[0] in _WIN_RESERVED:
        name = "_" + name
    return name


# 单个视频最多尝试下载的候选地址数（前几个通常就是无水印直链，足够）
MAX_ATTEMPTS = 6


def save_note(detail, images, video_id, out_dir, opener, log=print):
    """
    保存图文作品：在 out_dir 下创建 昵称_ID 文件夹，按顺序保存每张图片。
    每张图片的多个候选地址会依次尝试；动态图文（live photo）附带的动态视频
    一并保存为 NN.mp4。
    返回 {'video_id','kind':'note','path':文件夹,'count':图片数,
          'video_count':动态视频数,'files':[...],'nickname':昵称}。
    """
    nickname = (detail.get("author") or {}).get("nickname") if isinstance(detail, dict) else None
    folder = os.path.join(out_dir, "%s_%s" % (sanitize(nickname), video_id))
    os.makedirs(folder, exist_ok=True)
    saved, saved_videos, video_count = [], [], 0
    for i, img in enumerate(images, 1):
        # 1) 静态图片（多个候选地址依次尝试）
        urls = []
        if isinstance(img, dict):
            ul = img.get("url_list") or img.get("download_url_list") or []
            for u in ul:
                if isinstance(u, str) and u.strip() and u.strip() not in urls:
                    urls.append(u.strip())
        if urls:
            img_ok = False
            last_exc = None
            for u in urls[:4]:
                dest = os.path.join(folder, "%02d%s" % (i, guess_ext(u)))
                try:
                    real_path = download_image(opener, u, dest)
                    saved.append(real_path)
                    img_ok = True
                    log("  已保存图片 %d/%d：%s"
                        % (i, len(images), os.path.basename(real_path)))
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    _remove_quietly(dest)
                    _remove_quietly(_part_path(dest))
            if not img_ok:
                log("  第 %d 张图片下载失败：%s" % (i, last_exc))
        else:
            log("  第 %d 张图片无有效地址，跳过" % i)

        # 2) 动态图文：该图附带的动态视频（live photo）
        vurls = []
        if isinstance(img, dict):
            v = img.get("video")
            if isinstance(v, dict):
                pa = v.get("play_addr") or {}
                if isinstance(pa, dict):
                    vurls = [u.strip() for u in pa.get("url_list") or []
                             if isinstance(u, str) and u.strip()]
        if vurls:
            vdest = os.path.join(folder, "%02d.mp4" % i)
            v_ok = False
            for vurl in vurls[:3]:
                try:
                    download_video(opener, vurl, vdest)
                    v_ok = True
                    break
                except Exception as exc:  # noqa: BLE001
                    log("  第 %d 张动态视频尝试失败：%s" % (i, exc))
                    _remove_quietly(vdest)
                    _remove_quietly(_part_path(vdest))
            if v_ok:
                video_count += 1
                saved_videos.append(vdest)
                log("  已保存动态视频 %d/%d：%s"
                    % (i, len(images), os.path.basename(vdest)))
    if not saved and video_count == 0:
        raise RuntimeError("图文下载失败：未能保存任何图片或动态视频")
    return {
        "video_id": video_id,
        "kind": "note",
        "path": folder,
        "count": len(saved),
        "video_count": video_count,
        "files": saved + saved_videos,
        "nickname": nickname or "",
    }


def parse_one(url, out_dir, log=print):
    """解析单个链接并下载，返回 {'video_id','path','url','nickname'}。"""
    cj = http.cookiejar.CookieJar()
    opener = make_opener(DESKTOP_UA, cookiejar=cj)
    mobile_opener = make_opener(MOBILE_UA, cookiejar=cj)  # 共享 cookie，用于获取 ttwid

    final_url, body = url, ""
    try:
        final_url, body = resolve_share_url(opener, url)
        log("  跳转后地址：%s" % final_url)
    except Exception as exc:  # noqa: BLE001
        # 短链打开失败时，如果链接本身带作品 ID（如 /video/123…），仍可继续
        if not find_video_id(url, ""):
            raise RuntimeError("打开分享链接失败：%s" % exc)
        log("  打开分享链接失败（%s），直接从链接提取作品 ID 继续" % exc)

    video_id = find_video_id(final_url, body) or find_video_id(url, "")
    if not video_id:
        raise RuntimeError("未能从链接中解析出作品 ID，链接可能已失效")
    log("  作品 ID：%s" % video_id)

    # 1. 获取 ttwid 访问凭证 + 移动分享页数据（m.douyin 分享页以移动 UA 请求会直接下发 ttwid）
    log("  获取访问凭证...")
    mpage = fetch_mobile_page(mobile_opener, video_id, log=log)
    ttwid = any(c.name == "ttwid" for c in cj)
    log("  凭证获取%s" % ("成功" if ttwid else "异常（继续尝试）"))

    note_urls, nickname = [], None
    cands = []

    # 2. 优先解析分享页自带的数据（_ROUTER_DATA / RENDER_DATA，无需 API，速度快且不易被风控）
    page_parsed = None
    for html_text in (mpage, body):
        page_parsed = parse_page_data(html_text)
        if page_parsed is not None:
            break
    if page_parsed is not None:
        note_urls = collect_note_images(page_parsed)
        urls_play, urls_dl, uri, nick = collect_video_urls(page_parsed)
        cands = normalize_candidates(urls_play, urls_dl, uri)
        nickname = nick
        meta = meta_video_url(mpage) or meta_video_url(body)
        if meta:
            cands.append(meta)
        log("  页面解析出 %d 个图片地址、%d 个视频候选" % (len(note_urls), len(cands)))
        if not note_urls and not cands:
            reason_msg = page_filter_reason(page_parsed)
            if reason_msg:
                raise RuntimeError(reason_msg)

    # 3. 页面数据没有可用媒体时，调用 web 详情 API（带 ttwid 时返回完整 JSON；限流时自动重试）
    if not note_urls and not cands:
        log("  分享页无可用数据，尝试详情 API...")
        data = fetch_detail_api(opener, video_id, log=log)
        detail = data.get("aweme_detail") if isinstance(data, dict) else None
        if isinstance(detail, dict):
            images = detail.get("images") or []
            if images:
                log("  检测到图文作品，共 %d 张图片" % len(images))
                return save_note(detail, images, video_id, out_dir, opener, log=log)
            if not detail.get("video"):
                raise RuntimeError("作品无可下载内容（可能已删除或设为私密）")
            urls_play, urls_dl, uri, nick = collect_video_urls(data)
            cands = normalize_candidates(urls_play, urls_dl, uri)
            nickname = nick or nickname
            log("  API 解析出 %d 个候选地址" % len(cands))

    # 4. 仍无数据：回退到页面解析（分享页为空时带 ttwid 再取一次）
    if not note_urls and not cands and page_parsed is None:
        log("  API 未返回数据，尝试页面解析...")
        try:
            page = mpage
            if not page_has_data_script(page) and not page_has_data_script(body):
                page = fetch_mobile_page(mobile_opener, video_id, log=log) or page
            parsed = parse_page_data(page)
            if parsed is not None:
                note_urls = collect_note_images(parsed)
                urls_play, urls_dl, uri, nick = collect_video_urls(parsed)
                cands = normalize_candidates(urls_play, urls_dl, uri)
                nickname = nick or nickname
                if not note_urls and not cands:
                    reason_msg = page_filter_reason(parsed)
                    if reason_msg:
                        raise RuntimeError(reason_msg)
            meta = meta_video_url(page)
            if meta:
                cands.append(meta)
            log("  页面解析出 %d 个图片地址、%d 个视频候选"
                % (len(note_urls), len(cands)))
        except RuntimeError:
            raise
        except Exception as exc:  # noqa: BLE001
            log("  页面解析失败：%s" % exc)

    # 图文（页面解析路径）
    if note_urls:
        log("  检测到图文作品，共 %d 张图片" % len(note_urls))
        detail_for_note = {"author": {"nickname": nickname}} if nickname else {}
        return save_note(detail_for_note, note_urls, video_id, out_dir, opener, log=log)

    if not cands:
        if looks_like_antibot(mpage) or looks_like_antibot(body):
            raise RuntimeError(
                "抖音返回了人机验证页面（当前网络被限流）。请稍等片刻重试，"
                "或更换网络（如手机热点），也可先在浏览器打开链接确认视频可访问"
            )
        raise RuntimeError("未能解析出视频地址：可能被风控或链接已失效，请稍后重试")

    # 去重保序并限制尝试数量
    seen, uniq = set(), []
    for c in cands:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    cands = uniq[:MAX_ATTEMPTS]

    os.makedirs(out_dir, exist_ok=True)
    dest = os.path.join(out_dir, "%s_%s.mp4" % (sanitize(nickname), video_id))
    errors = []

    def _progress(done, total):
        if total:
            log("    已下载 %.1f MB / %.1f MB" % (done / 1048576.0, total / 1048576.0))
        else:
            log("    已下载 %.1f MB" % (done / 1048576.0))

    for i, cand in enumerate(cands, 1):
        log("  尝试下载 [%d/%d]..." % (i, len(cands)))
        try:
            download_video(opener, cand, dest, progress=_progress)
            log("  已保存：%s" % dest)
            return {"video_id": video_id, "path": dest, "url": cand,
                    "nickname": nickname or ""}
        except Exception as exc:  # noqa: BLE001
            errors.append("%s -> %s" % (cand, exc))
            _remove_quietly(dest)
            _remove_quietly(_part_path(dest))
    raise RuntimeError("前 %d 个候选地址下载均失败：\n%s"
                       % (len(cands), "\n".join(errors)))


def process_link(text, out_dir, log=print):
    """处理一段分享文本（可能包含多个链接），返回结果列表。"""
    urls = extract_urls(text)
    if not urls:
        raise ValueError("未找到链接，请粘贴包含抖音分享链接的文本")
    results = []
    for i, u in enumerate(urls, 1):
        log("[%d/%d] 解析：%s" % (i, len(urls), u))
        try:
            results.append(parse_one(u, out_dir, log=log))
        except Exception as exc:  # noqa: BLE001
            log("  [失败] %s" % exc)
            results.append({"error": str(exc), "url": u})
    return results


# --------------------------------------------------------------------------
# 图形界面
# --------------------------------------------------------------------------

def run_gui():
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import filedialog, messagebox, ttk

    # Windows 高分屏清晰渲染（失败则忽略）
    if sys.platform == "win32":
        try:
            import ctypes
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:  # noqa: BLE001
                ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass

    # ---- 配色（与 Web 版一致的现代浅色风格）----
    BG = "#f2f4f9"
    CARD = "#ffffff"
    CARD_2 = "#f7f8fc"
    TEXT = "#0f172a"
    MUTED = "#64748b"
    BORDER = "#e3e8f0"
    ACCENT = "#fe2c55"
    ACCENT_ACTIVE = "#e11d48"
    ACCENT_DISABLED = "#f3a3b3"
    CONSOLE_BG = "#0f172a"
    CONSOLE_FG = "#dbe3f0"
    CONSOLE_MUTED = "#7c8aa5"
    OK = "#16a34a"
    ERR = "#dc2626"
    WARN = "#d97706"
    INFO = "#2563eb"

    class App:
        def __init__(self, root):
            self.root = root
            self.q = queue.Queue()
            self.last_activity = time.time()
            self.idle_hint_shown = False
            self.busy = False
            self.placeholder_on = False

            root.title(APP_NAME)
            root.geometry("780x680")
            root.minsize(640, 560)
            root.configure(bg=BG)

            family = "Microsoft YaHei UI" if sys.platform == "win32" else \
                tkfont.nametofont("TkDefaultFont").actual()["family"]
            mono = "Consolas" if sys.platform == "win32" else \
                tkfont.nametofont("TkFixedFont").actual()["family"]

            style = ttk.Style(root)
            try:
                style.theme_use("clam")
            except Exception:  # noqa: BLE001
                pass
            style.configure("TFrame", background=BG)
            style.configure("Card.TFrame", background=CARD)
            style.configure("TLabel", background=BG, foreground=TEXT, font=(family, 10))
            style.configure("Title.TLabel", background=BG, foreground=TEXT,
                            font=(family, 17, "bold"))
            style.configure("Sub.TLabel", background=BG, foreground=MUTED,
                            font=(family, 9))
            style.configure("Card.TLabel", background=CARD, foreground=TEXT,
                            font=(family, 10))
            style.configure("CardBold.TLabel", background=CARD, foreground=TEXT,
                            font=(family, 10, "bold"))
            style.configure("CardHint.TLabel", background=CARD, foreground=MUTED,
                            font=(family, 9))
            style.configure("Ghost.TButton", background=CARD_2, foreground=TEXT,
                            font=(family, 9), borderwidth=0, padding=(10, 5))
            style.map("Ghost.TButton",
                      background=[("active", "#eef1f7"), ("pressed", "#e5e9f2")],
                      foreground=[("active", ACCENT)])
            style.configure("Accent.TButton", background=ACCENT, foreground="#ffffff",
                            font=(family, 11, "bold"), borderwidth=0, padding=(18, 10))
            style.map("Accent.TButton",
                      background=[("disabled", ACCENT_DISABLED),
                                  ("active", ACCENT_ACTIVE),
                                  ("pressed", ACCENT_ACTIVE)],
                      foreground=[("disabled", "#ffffff")])
            style.configure("Dir.TEntry", fieldbackground=CARD_2, foreground=TEXT,
                            bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER,
                            padding=6)
            style.configure("Accent.Horizontal.TProgressbar", troughcolor=BORDER,
                            background=ACCENT, bordercolor=BORDER, lightcolor=ACCENT,
                            darkcolor=ACCENT, thickness=5)

            # ================= 头部 =================
            outer = ttk.Frame(root, padding=(16, 14, 16, 12))
            outer.pack(fill="both", expand=True)

            head = ttk.Frame(outer)
            head.pack(fill="x", pady=(0, 12))
            logo = tk.Label(head, text="♪", bg=ACCENT, fg="#ffffff",
                            font=(family, 20, "bold"), width=2, height=1)
            logo.pack(side="left", padx=(0, 12), ipady=4)
            tbox = ttk.Frame(head)
            tbox.pack(side="left", fill="x", expand=True)
            ttk.Label(tbox, text=APP_NAME, style="Title.TLabel").pack(anchor="w")
            ttk.Label(tbox, text="粘贴抖音分享链接，一键保存无水印视频与图文",
                      style="Sub.TLabel").pack(anchor="w", pady=(1, 0))

            # ================= 输入卡片 =================
            card = tk.Frame(outer, bg=CARD, highlightbackground=BORDER,
                            highlightcolor=BORDER, highlightthickness=1)
            card.pack(fill="x")
            pad = tk.Frame(card, bg=CARD)
            pad.pack(fill="x", padx=14, pady=12)

            top_row = tk.Frame(pad, bg=CARD)
            top_row.pack(fill="x")
            tk.Label(top_row, text="分享链接", bg=CARD, fg=TEXT,
                     font=(family, 10, "bold")).pack(side="left")
            tk.Label(top_row, text="支持整段分享文案 · 可一次粘贴多个链接",
                     bg=CARD, fg=MUTED, font=(family, 9)).pack(side="left", padx=(8, 0))

            text_wrap = tk.Frame(pad, bg=CARD_2, highlightbackground=BORDER,
                                 highlightcolor=ACCENT, highlightthickness=1)
            text_wrap.pack(fill="x", pady=(8, 0))
            self.entry = tk.Text(text_wrap, height=5, wrap="word", relief="flat",
                                 bd=0, bg=CARD_2, fg=TEXT, insertbackground=TEXT,
                                 font=(family, 10), padx=10, pady=8)
            self.entry.pack(fill="x")
            self._set_placeholder()
            self.entry.bind("<FocusIn>", self._on_entry_focus_in)
            self.entry.bind("<FocusOut>", self._on_entry_focus_out)
            self.entry.bind("<KeyRelease>", lambda e: self._update_link_count())
            self.entry.bind("<Control-Return>", lambda e: (self.start(), "break")[1])

            tool_row = tk.Frame(pad, bg=CARD)
            tool_row.pack(fill="x", pady=(8, 0))
            ttk.Button(tool_row, text="粘贴", style="Ghost.TButton",
                       command=self.paste).pack(side="left")
            ttk.Button(tool_row, text="清空", style="Ghost.TButton",
                       command=self.clear_input).pack(side="left", padx=(6, 0))
            self.link_count = tk.Label(tool_row, text="已识别 0 个链接", bg=CARD,
                                       fg=MUTED, font=(family, 9))
            self.link_count.pack(side="right")

            dir_row = tk.Frame(pad, bg=CARD)
            dir_row.pack(fill="x", pady=(10, 0))
            tk.Label(dir_row, text="保存目录", bg=CARD, fg=TEXT,
                     font=(family, 10, "bold")).pack(side="left", padx=(0, 8))
            saved_dir = load_saved_dir()
            self.out_var = tk.StringVar(value=saved_dir or DEFAULT_OUT)
            self.dir_entry = ttk.Entry(dir_row, textvariable=self.out_var,
                                       style="Dir.TEntry", font=(family, 10))
            self.dir_entry.pack(side="left", fill="x", expand=True)
            ttk.Button(dir_row, text="浏览…", style="Ghost.TButton",
                       command=self.choose_dir).pack(side="left", padx=(6, 0))
            ttk.Button(dir_row, text="打开目录", style="Ghost.TButton",
                       command=self.open_dir).pack(side="left", padx=(6, 0))

            self.btn = ttk.Button(pad, text="开始解析并下载", style="Accent.TButton",
                                  command=self.start)
            self.btn.pack(fill="x", pady=(12, 0))
            self.progress = ttk.Progressbar(pad, mode="indeterminate",
                                            style="Accent.Horizontal.TProgressbar")

            # ================= 日志卡片 =================
            log_card = tk.Frame(outer, bg=CARD, highlightbackground=BORDER,
                                highlightcolor=BORDER, highlightthickness=1)
            log_card.pack(fill="both", expand=True, pady=(12, 0))
            lpad = tk.Frame(log_card, bg=CARD)
            lpad.pack(fill="both", expand=True, padx=14, pady=12)

            lhead = tk.Frame(lpad, bg=CARD)
            lhead.pack(fill="x", pady=(0, 8))
            tk.Label(lhead, text="运行日志", bg=CARD, fg=TEXT,
                     font=(family, 10, "bold")).pack(side="left")
            self.status_lbl = tk.Label(lhead, text="就绪", bg=CARD, fg=MUTED,
                                       font=(family, 9))
            self.status_lbl.pack(side="right")

            log_wrap = tk.Frame(lpad, bg=CONSOLE_BG)
            log_wrap.pack(fill="both", expand=True)
            self.log_area = tk.Text(log_wrap, height=12, wrap="word", relief="flat",
                                    bd=0, bg=CONSOLE_BG, fg=CONSOLE_FG,
                                    insertbackground=CONSOLE_FG, font=(mono, 9),
                                    padx=10, pady=8, state="disabled",
                                    spacing1=1, spacing3=1)
            scroll = ttk.Scrollbar(log_wrap, orient="vertical",
                                   command=self.log_area.yview)
            self.log_area.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
            self.log_area.pack(side="left", fill="both", expand=True)
            self.log_area.tag_configure("time", foreground=CONSOLE_MUTED)
            self.log_area.tag_configure("ok", foreground="#4ade80")
            self.log_area.tag_configure("err", foreground="#f87171")
            self.log_area.tag_configure("warn", foreground="#fbbf24")
            self.log_area.tag_configure("info", foreground="#93c5fd")
            self._append_log("等待任务开始…", tag="time")

            root.protocol("WM_DELETE_WINDOW", self.on_close)

        # ---------- 输入框占位提示 ----------
        PLACEHOLDER = "粘贴抖音分享链接，或整段分享文案，例如：\n8.43 abc:/ 复制打开抖音，看看… https://v.douyin.com/xxxxxx/"

        def _set_placeholder(self):
            self.entry.delete("1.0", "end")
            self.entry.insert("1.0", self.PLACEHOLDER)
            self.entry.configure(fg=MUTED)
            self.placeholder_on = True

        def _on_entry_focus_in(self, _event=None):
            if self.placeholder_on:
                self.entry.delete("1.0", "end")
                self.entry.configure(fg=TEXT)
                self.placeholder_on = False

        def _on_entry_focus_out(self, _event=None):
            if not self.entry.get("1.0", "end").strip():
                self._set_placeholder()

        def _get_input_text(self):
            if self.placeholder_on:
                return ""
            return self.entry.get("1.0", "end").strip()

        def _update_link_count(self):
            n = len(extract_urls(self._get_input_text()))
            self.link_count.configure(
                text="已识别 %d 个链接" % n,
                fg=(ACCENT if n else MUTED),
            )

        def paste(self):
            try:
                clip = self.root.clipboard_get()
            except Exception:  # noqa: BLE001
                clip = ""
            if not clip.strip():
                messagebox.showinfo(APP_NAME, "剪贴板为空")
                return
            if self.placeholder_on:
                self.entry.delete("1.0", "end")
                self.entry.configure(fg=TEXT)
                self.placeholder_on = False
            self.entry.delete("1.0", "end")
            self.entry.insert("1.0", clip.strip())
            self._update_link_count()

        def clear_input(self):
            self.entry.delete("1.0", "end")
            self.entry.configure(fg=TEXT)
            self.placeholder_on = False
            self._set_placeholder()
            self._update_link_count()
            self.entry.focus_set()

        # ---------- 目录 ----------
        def choose_dir(self):
            d = filedialog.askdirectory(initialdir=self.out_var.get() or DEFAULT_OUT)
            if d:
                self.out_var.set(d)
                remember_save_dir(d)

        def open_dir(self):
            d = (self.out_var.get() or "").strip() or DEFAULT_OUT
            d = os.path.abspath(os.path.expanduser(d))
            try:
                os.makedirs(d, exist_ok=True)
                if sys.platform == "win32":
                    os.startfile(d)  # type: ignore[attr-defined]
                elif sys.platform == "darwin":
                    import subprocess
                    subprocess.Popen(["open", d])
                else:
                    import subprocess
                    subprocess.Popen(["xdg-open", d])
            except Exception as exc:  # noqa: BLE001
                messagebox.showinfo(APP_NAME, "无法打开目录：%s" % exc)

        # ---------- 状态 / 日志 ----------
        def _set_status(self, text, color=MUTED):
            self.status_lbl.configure(text=text, fg=color)

        def _append_log(self, msg, tag=None):
            try:
                if not self.root.winfo_exists():
                    return
                area = self.log_area
                area.configure(state="normal")
                # 首条占位提示在写入第一条真实日志前清除
                if not getattr(self, "_log_started", False):
                    area.delete("1.0", "end")
                    self._log_started = True
                if tag is None:
                    if any(k in msg for k in ("失败", "错误", "均失败")):
                        tag = "err"
                    elif any(k in msg for k in ("已保存", "成功")):
                        tag = "ok"
                    elif any(k in msg for k in ("尝试", "异常", "未返回", "未能", "无可用")):
                        tag = "warn"
                    elif msg.startswith("[") and "]" in msg[:8]:
                        tag = "info"
                area.insert("end", time.strftime("%H:%M:%S") + "  ", "time")
                area.insert("end", msg + "\n", tag or ())
                # 限制日志行数，避免长时间运行占用内存
                line_count = int(area.index("end-1c").split(".")[0])
                if line_count > 2000:
                    area.delete("1.0", "%d.0" % (line_count - 1500))
                area.see("end")
                area.configure(state="disabled")
            except Exception:  # noqa: BLE001
                pass

        def _log(self, msg):
            self.q.put(("log", msg))

        # ---------- 任务 ----------
        def start(self):
            if self.busy:
                return
            text = self._get_input_text()
            if not text:
                messagebox.showwarning(APP_NAME, "请先粘贴抖音分享链接")
                return
            if not extract_urls(text):
                messagebox.showwarning(APP_NAME, "未在文本中找到链接")
                return
            out_dir = (self.out_var.get() or "").strip() or DEFAULT_OUT
            out_dir = os.path.abspath(os.path.expanduser(out_dir))
            self.out_var.set(out_dir)
            remember_save_dir(out_dir)

            self.busy = True
            self.btn.configure(state="disabled", text="正在解析下载…")
            self.progress.pack(fill="x", pady=(8, 0))
            self.progress.start(12)
            self._log_started = False
            self.idle_hint_shown = False
            self.last_activity = time.time()
            self._set_status("运行中…", INFO)
            self._log("开始解析：%s" % time.strftime("%H:%M:%S"))
            threading.Thread(target=self.worker, args=(text, out_dir),
                             daemon=True).start()
            self.root.after(80, self.poll)

        def worker(self, text, out_dir):
            try:
                results = process_link(text, out_dir, log=self._log)
                self.q.put(("done", results, None))
            except Exception as exc:  # noqa: BLE001
                self.q.put(("done", [], str(exc)))

        def poll(self):
            try:
                if not self.root.winfo_exists():
                    return
                drained = 0
                while drained < 200:
                    try:
                        kind, payload, err = self.q.get_nowait()
                    except queue.Empty:
                        break
                    drained += 1
                    self.last_activity = time.time()
                    self.idle_hint_shown = False
                    if kind == "log":
                        self._append_log(payload)
                        continue
                    self._finish(payload, err)
                    return
                if (drained == 0 and not self.idle_hint_shown
                        and time.time() - self.last_activity > 30):
                    self.idle_hint_shown = True
                    self._append_log("（仍在运行：网络请求或大文件下载中，请耐心等待…）",
                                     "warn")
                self.root.after(80, self.poll)
            except Exception as exc:  # noqa: BLE001
                try:
                    self._append_log("（界面异常：%s）" % exc, "err")
                    self.busy = False
                    self.btn.configure(state="normal", text="开始解析并下载")
                    self.progress.stop()
                    self.progress.pack_forget()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self.root.after(200, self.poll)
                except Exception:  # noqa: BLE001
                    pass

        def _finish(self, payload, err):
            self.busy = False
            self.btn.configure(state="normal", text="开始解析并下载")
            self.progress.stop()
            self.progress.pack_forget()
            remember_save_dir(self.out_var.get())
            ok = [r for r in payload if isinstance(r, dict) and "path" in r]
            failed = [r for r in payload if isinstance(r, dict) and "error" in r]
            if failed or err:
                self._set_status("完成 · 成功 %d，失败 %d" % (len(ok), len(failed) + (1 if err else 0)), ERR)
            else:
                self._set_status("完成 · 成功 %d" % len(ok), OK)
            msg = []
            if ok:
                msg.append("成功 %d 个：\n" % len(ok))
                for r in ok:
                    if r.get("kind") == "note":
                        extra = ""
                        if r.get("video_count"):
                            extra = " + 动态视频 %d 个" % r["video_count"]
                        msg.append("  %s （图文 %d 张%s）\n"
                                   % (r["path"], r.get("count", 0), extra))
                        self._append_log("已保存图文 %d 张%s：%s"
                                         % (r.get("count", 0), extra, r["path"]), "ok")
                    else:
                        msg.append("  " + r["path"] + "\n")
            if failed:
                msg.append("失败 %d 个：\n" % len(failed))
                for r in failed:
                    msg.append("  " + (r.get("url") or "") + " -> " + r["error"] + "\n")
            if err:
                msg.append("错误：" + err + "\n")
            text = "".join(msg) or "完成"
            if failed or err:
                messagebox.showerror(APP_NAME, text)
            else:
                messagebox.showinfo(APP_NAME, text)

        def on_close(self):
            try:
                self.root.destroy()
            except Exception:  # noqa: BLE001
                pass

    root = tk.Tk()
    App(root)
    root.mainloop()


# --------------------------------------------------------------------------
# Web 版（手机 / Windows 浏览器均可使用）
# --------------------------------------------------------------------------

WEB_TASK_LOCK = threading.Lock()
WEB_TASKS = {}            # task_id -> WebTask（保留最近若干任务，断线重连可回放日志）
WEB_ROOT = DEFAULT_OUT    # 最近一次下载使用的保存目录
WEB_DEFAULT_OUT = DEFAULT_OUT  # Web 版默认保存目录（网页留空时使用）
MAX_WEB_TASKS = 30
MAX_SERVED_FILES = 2000

# 仅允许下载任务实际产出并登记过的文件（绝对路径白名单），
# 防止局域网内他人借 /files/ 读取任意文件。
SERVED_FILES = collections.OrderedDict()
SERVED_FILES_LOCK = threading.Lock()


class WebTask:
    """一次 Web 下载任务：保存完整日志与最终结果，任意时刻重连 SSE 都能从头回放。"""

    __slots__ = ("cond", "logs", "done", "result")

    def __init__(self):
        self.cond = threading.Condition()
        self.logs = []
        self.done = False
        self.result = None

    def push_log(self, msg):
        with self.cond:
            self.logs.append(str(msg))
            self.cond.notify_all()

    def finish(self, result):
        with self.cond:
            self.result = result
            self.done = True
            self.cond.notify_all()


def register_served_files(paths):
    """登记允许通过 /files/ 下载的文件（绝对路径白名单，有上限）。"""
    with SERVED_FILES_LOCK:
        for p in paths or []:
            if not isinstance(p, str) or not p:
                continue
            ap = os.path.abspath(p)
            SERVED_FILES[ap] = True
            SERVED_FILES.move_to_end(ap)
        while len(SERVED_FILES) > MAX_SERVED_FILES:
            SERVED_FILES.popitem(last=False)


def is_served_file(path):
    ap = os.path.abspath(path)
    with SERVED_FILES_LOCK:
        return ap in SERVED_FILES


def is_under(base, target):
    """判断 target 是否位于 base 目录下（防路径穿越，Windows 下忽略大小写）。"""
    base = os.path.normcase(os.path.abspath(base))
    target = os.path.normcase(os.path.abspath(target))
    return target == base or target.startswith(base + os.sep)


def find_lan_ip():
    """获取本机局域网 IP（供手机访问）。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(2)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
        finally:
            s.close()
        return ip or "127.0.0.1"
    except Exception:  # noqa: BLE001
        return "127.0.0.1"


def _web_new_task():
    tid = uuid.uuid4().hex[:12]
    task = WebTask()
    with WEB_TASK_LOCK:
        WEB_TASKS[tid] = task
        if len(WEB_TASKS) > MAX_WEB_TASKS:
            # 只清理已完成的任务，运行中的任务不会被淘汰
            for k in list(WEB_TASKS):
                if k != tid and WEB_TASKS[k].done:
                    WEB_TASKS.pop(k, None)
                    if len(WEB_TASKS) <= MAX_WEB_TASKS:
                        break
    return tid, task


def _web_worker(text, save_dir, task):
    def push(msg):
        task.push_log(msg)

    results = []
    fatal = ""
    try:
        results = process_link(text, save_dir, log=push)
    except Exception as exc:  # noqa: BLE001
        fatal = str(exc)
        push("错误：%s" % exc)

    # 登记本次任务产出的文件，供 /files/ 下载与预览
    files = []
    for r in results:
        if not isinstance(r, dict):
            continue
        if isinstance(r.get("path"), str):
            files.append(r["path"])
        for f in r.get("files") or []:
            if isinstance(f, str):
                files.append(f)
    register_served_files(files)

    failed = sum(1 for r in results if isinstance(r, dict) and "error" in r)
    ok = sum(1 for r in results if isinstance(r, dict) and "error" not in r)
    task.finish({"results": results, "failed": failed, "ok": ok, "error": fatal})


FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0" stop-color="#fe2c55"/><stop offset="1" stop-color="#7c3aed"/>'
    '</linearGradient></defs><rect width="64" height="64" rx="16" fill="url(#g)"/>'
    '<path d="M26 44V20l18-4v24" fill="none" stroke="#fff" stroke-width="5" '
    'stroke-linecap="round" stroke-linejoin="round"/>'
    '<circle cx="21" cy="44" r="6" fill="#fff"/><circle cx="39" cy="40" r="6" fill="#fff"/></svg>'
)

CONTENT_TYPES = {
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".webp": "image/webp", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".png": "image/png", ".gif": "image/gif", ".avif": "image/avif",
    ".heic": "image/heic", ".ico": "image/x-icon",
}


class WebHandler(BaseHTTPRequestHandler):
    server_version = "DouyinDownloader/" + APP_VERSION

    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    # ---------- 基础响应 ----------
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _html(self, text, code=200):
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    # ---------- 路由 ----------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path in ("/", "/index.html"):
            self._html(WEB_HTML)
        elif path == "/favicon.ico":
            body = FAVICON_SVG.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        elif path == "/api/status":
            self._json({
                "ok": True,
                "version": APP_VERSION,
                "lan": find_lan_ip(),
                "port": self.server.server_address[1],
                "downloads": WEB_ROOT,
                "default_downloads": WEB_DEFAULT_OUT,
            })
        elif path == "/api/progress":
            self._sse(query)
        elif path.startswith("/files/"):
            self._serve_file(path, query)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/download":
            self._start_download()
        else:
            self._json({"error": "not found"}, 404)

    # ---------- 下载任务 ----------
    def _start_download(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length < 0 or length > (1 << 20):
            self._json({"error": "请求体过大"}, 413)
            return
        body = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(body.decode("utf-8", "ignore"))
        except Exception:  # noqa: BLE001
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        text = (payload.get("text") or "").strip()[:20000]
        raw_dir = str(payload.get("save_dir") or "").strip().strip('"')
        if raw_dir:
            save_dir = os.path.abspath(os.path.expanduser(raw_dir))
        else:
            save_dir = WEB_DEFAULT_OUT
        if not text:
            self._json({"error": "缺少链接"}, 400)
            return
        if not extract_urls(text):
            self._json({"error": "未找到链接，请粘贴包含抖音分享链接的文本"}, 400)
            return
        global WEB_ROOT
        WEB_ROOT = save_dir
        tid, task = _web_new_task()
        t = threading.Thread(target=_web_worker, args=(text, save_dir, task), daemon=True)
        t.start()
        self._json({"task_id": tid, "save_dir": save_dir})

    # ---------- SSE 进度 ----------
    def _sse(self, query):
        tid = (query.get("task_id") or [""])[0]
        with WEB_TASK_LOCK:
            task = WEB_TASKS.get(tid)
        if task is None:
            self._json({"error": "task not found"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        cursor = 0
        try:
            self.wfile.write(b"retry: 2000\n\n")
            self.wfile.flush()
            while True:
                with task.cond:
                    if cursor >= len(task.logs) and not task.done:
                        task.cond.wait(timeout=15)
                    new_logs = task.logs[cursor:]
                    cursor += len(new_logs)
                    done = task.done
                    result = task.result
                if not new_logs and not done:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                for msg in new_logs:
                    ev = json.dumps({"msg": msg}, ensure_ascii=False)
                    self.wfile.write(("event: log\ndata: %s\n\n" % ev).encode("utf-8"))
                if done:
                    ev = json.dumps(result or {}, ensure_ascii=False)
                    self.wfile.write(("event: done\ndata: %s\n\n" % ev).encode("utf-8"))
                    self.wfile.flush()
                    break
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    # ---------- 文件下载 / 预览 ----------
    def _serve_file(self, path, query):
        rel = urllib.parse.unquote(path[len("/files/"):])
        if not rel:
            self._json({"error": "not found"}, 404)
            return
        if os.path.isabs(rel):
            target = rel
        else:
            target = os.path.join(WEB_ROOT, rel)
        target = os.path.abspath(target)
        if not is_served_file(target):
            self._json({"error": "forbidden"}, 403)
            return
        if not os.path.isfile(target):
            self._json({"error": "not found"}, 404)
            return
        ctype = CONTENT_TYPES.get(os.path.splitext(target)[1].lower(),
                                  "application/octet-stream")
        inline = (query.get("inline") or [""])[0] in ("1", "true", "yes")
        try:
            size = os.path.getsize(target)
        except OSError:
            self._json({"error": "not found"}, 404)
            return

        start, end, use_range = 0, max(0, size - 1), False
        rng = (self.headers.get("Range") or "").strip()
        if size > 0 and rng.startswith("bytes=") and "," not in rng:
            m = re.match(r"^bytes=(\d*)-(\d*)$", rng)
            if m and (m.group(1) or m.group(2)):
                try:
                    if m.group(1) == "":
                        n = int(m.group(2))
                        if n > 0:
                            start, end, use_range = max(0, size - n), size - 1, True
                    else:
                        start = int(m.group(1))
                        end = int(m.group(2)) if m.group(2) else size - 1
                        use_range = True
                except ValueError:
                    use_range = False
            if use_range and (start > end or start >= size):
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if use_range:
                end = min(end, size - 1)

        length = max(0, end - start + 1) if size > 0 else 0
        self.send_response(206 if use_range else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if use_range:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        fname = os.path.basename(target)
        ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", fname) or "file"
        self.send_header(
            "Content-Disposition",
            "%s; filename=\"%s\"; filename*=UTF-8''%s"
            % ("inline" if inline else "attachment", ascii_name,
               urllib.parse.quote(fname)),
        )
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            with open(target, "rb") as f:
                if start:
                    f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(1 << 16, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass


def serve_web(host="0.0.0.0", port=8000, open_browser=False, log=print, default_out=None,
              port_holder=None):
    """启动 Web 版服务：Windows 浏览器与安卓手机（同一网络）均可访问。
    default_out：默认保存目录（可在网页中修改）。
    port_holder：可选 dict，绑定成功后写入 {"port": 实际端口}，供调用方使用。"""
    if default_out:
        global WEB_ROOT, WEB_DEFAULT_OUT
        WEB_DEFAULT_OUT = os.path.abspath(default_out)
        WEB_ROOT = WEB_DEFAULT_OUT
    server = None
    for p in range(port, port + 10):
        try:
            server = ThreadingHTTPServer((host, p), WebHandler)
            port = p
            break
        except OSError:
            continue
    if server is None:
        raise RuntimeError("端口 %d-%d 均被占用" % (port, port + 9))
    if port_holder is not None:
        port_holder["port"] = port
    lan = find_lan_ip()
    try:
        log("=" * 52)
        log("抖音无水印下载器 Web 版 v%s 已启动" % APP_VERSION)
        log("  本机访问：  http://127.0.0.1:%d/" % port)
        log("  手机访问：  http://%s:%d/  （需与电脑同一 Wi-Fi）" % (lan, port))
        log("  保存目录：  %s" % WEB_ROOT)
        log("  按 Ctrl+C 停止服务")
        log("=" * 52)
        if open_browser:
            webbrowser.open("http://127.0.0.1:%d/" % port)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


WEB_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<title>抖音无水印下载器</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop offset='0' stop-color='%23fe2c55'/%3E%3Cstop offset='1' stop-color='%237c3aed'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='64' height='64' rx='16' fill='url(%23g)'/%3E%3Cpath d='M26 44V20l18-4v24' fill='none' stroke='%23fff' stroke-width='5' stroke-linecap='round' stroke-linejoin='round'/%3E%3Ccircle cx='21' cy='44' r='6' fill='%23fff'/%3E%3Ccircle cx='39' cy='40' r='6' fill='%23fff'/%3E%3C/svg%3E">
<style>
  :root{
    --bg:#f2f4f9; --bg-glow:rgba(254,44,85,.10); --bg-glow2:rgba(14,165,233,.10);
    --card:#ffffff; --card-2:#f7f8fc; --text:#0f172a; --muted:#64748b; --border:#e3e8f0;
    --input-bg:#ffffff; --accent:#fe2c55; --accent-2:#ff5c7a; --accent-soft:rgba(254,44,85,.10);
    --cyan:#0ea5e9; --ok:#16a34a; --ok-soft:rgba(22,163,74,.10); --warn:#d97706;
    --warn-soft:rgba(217,119,6,.12); --err:#dc2626; --err-soft:rgba(220,38,38,.10);
    --console-bg:#0f172a; --console-text:#dbe3f0; --console-muted:#7c8aa5;
    --shadow:0 12px 32px rgba(15,23,42,.08), 0 2px 6px rgba(15,23,42,.04);
    --radius:18px;
  }
  html[data-theme="dark"]{
    --bg:#0b0f19; --bg-glow:rgba(254,44,85,.16); --bg-glow2:rgba(14,165,233,.14);
    --card:#121826; --card-2:#0f1522; --text:#e8edf6; --muted:#93a1b8; --border:#202a3d;
    --input-bg:#0d1320; --accent-soft:rgba(254,44,85,.16);
    --ok-soft:rgba(34,197,94,.14); --warn-soft:rgba(245,158,11,.16); --err-soft:rgba(239,68,68,.16);
    --console-bg:#070b13; --console-text:#d5deee; --console-muted:#6f7f9b;
    --shadow:0 14px 36px rgba(0,0,0,.45), 0 2px 8px rgba(0,0,0,.3);
  }
  *{box-sizing:border-box}
  html,body{margin:0;padding:0}
  body{
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei","Noto Sans SC",sans-serif;
    background:
      radial-gradient(900px 420px at 12% -8%, var(--bg-glow), transparent 62%),
      radial-gradient(760px 380px at 96% 4%, var(--bg-glow2), transparent 60%),
      var(--bg);
    color:var(--text); min-height:100vh; line-height:1.55;
    -webkit-font-smoothing:antialiased; transition:background-color .25s, color .25s;
  }
  .wrap{max-width:880px; margin:0 auto; padding:20px 16px 48px; padding-bottom:calc(48px + env(safe-area-inset-bottom))}
  /* ---------- 顶部 ---------- */
  .hero{display:flex; align-items:center; gap:14px; padding:8px 2px 18px; flex-wrap:wrap}
  .logo{
    width:50px; height:50px; border-radius:15px; flex:none; display:grid; place-items:center;
    background:linear-gradient(135deg,#fe2c55,#7c3aed); color:#fff;
    box-shadow:0 8px 22px rgba(254,44,85,.35);
  }
  .logo svg{width:28px;height:28px}
  .titles{flex:1; min-width:180px}
  .titles h1{margin:0; font-size:22px; font-weight:800; letter-spacing:.2px; display:flex; align-items:center; gap:8px; flex-wrap:wrap}
  .ver{font-size:11px; font-weight:600; color:var(--muted); border:1px solid var(--border); border-radius:999px; padding:1px 8px; background:var(--card)}
  .titles p{margin:2px 0 0; font-size:13px; color:var(--muted)}
  .hero-actions{display:flex; gap:8px; align-items:center}
  .icon-btn{
    width:40px; height:40px; border-radius:12px; border:1px solid var(--border); background:var(--card);
    color:var(--text); cursor:pointer; display:grid; place-items:center; transition:transform .15s, border-color .15s, background .15s;
  }
  .icon-btn:hover{border-color:var(--accent); transform:translateY(-1px)}
  .icon-btn svg{width:19px;height:19px}
  .icon-moon{display:none}
  html[data-theme="dark"] .icon-sun{display:none}
  html[data-theme="dark"] .icon-moon{display:block}
  @media (prefers-color-scheme:dark){
    html:not([data-theme="light"]) .icon-sun{display:none}
    html:not([data-theme="light"]) .icon-moon{display:block}
  }
  .lan-pill{
    display:inline-flex; align-items:center; gap:7px; font-size:12.5px; color:var(--muted);
    background:var(--card); border:1px solid var(--border); border-radius:999px; padding:6px 12px;
    max-width:100%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
  }
  .lan-pill .dot{width:7px;height:7px;border-radius:50%;background:var(--ok);box-shadow:0 0 0 3px var(--ok-soft);flex:none}
  .lan-pill b{color:var(--text); font-weight:600; font-family:ui-monospace,Consolas,monospace}
  .lan-pill button{border:none;background:none;color:var(--cyan);cursor:pointer;font-size:12.5px;padding:0 0 0 4px;font-weight:600}
  /* ---------- 卡片 ---------- */
  .card{
    background:var(--card); border:1px solid var(--border); border-radius:var(--radius);
    box-shadow:var(--shadow); padding:18px; margin-top:14px;
  }
  .card-head{display:flex; align-items:center; justify-content:space-between; gap:10px; margin-bottom:10px}
  .label{display:flex; align-items:center; gap:7px; font-size:13.5px; font-weight:700; color:var(--text)}
  .label svg{width:16px;height:16px;color:var(--accent)}
  .label .sub{font-weight:500; color:var(--muted); font-size:12px}
  textarea, input[type=text]{
    width:100%; font:inherit; color:var(--text); background:var(--input-bg);
    border:1.5px solid var(--border); border-radius:14px; padding:13px 14px; outline:none;
    transition:border-color .15s, box-shadow .15s;
  }
  textarea{min-height:124px; resize:vertical; font-size:15px; line-height:1.6; display:block}
  input[type=text]{font-size:14px; padding:11px 13px}
  textarea::placeholder, input::placeholder{color:var(--muted); opacity:.75}
  textarea:focus, input[type=text]:focus{border-color:var(--accent); box-shadow:0 0 0 4px var(--accent-soft)}
  .toolbar{display:flex; align-items:center; gap:8px; margin-top:10px; flex-wrap:wrap}
  .chip{
    display:inline-flex; align-items:center; gap:5px; font-size:12px; font-weight:600;
    padding:5px 11px; border-radius:999px; background:var(--card-2); border:1px solid var(--border); color:var(--muted);
  }
  .chip.ok{color:var(--ok); background:var(--ok-soft); border-color:transparent}
  .chip.err{color:var(--err); background:var(--err-soft); border-color:transparent}
  .chip.accent{color:var(--accent); background:var(--accent-soft); border-color:transparent}
  .ghost-btn{
    display:inline-flex; align-items:center; gap:5px; font:inherit; font-size:13px; font-weight:600;
    color:var(--text); background:var(--card-2); border:1px solid var(--border); border-radius:10px;
    padding:7px 12px; cursor:pointer; transition:border-color .15s, transform .15s;
  }
  .ghost-btn:hover{border-color:var(--accent); transform:translateY(-1px)}
  .ghost-btn svg{width:14px;height:14px}
  .ghost-btn.danger:hover{border-color:var(--err); color:var(--err)}
  .spacer{flex:1}
  .dir-row{display:flex; gap:8px; align-items:center; margin-top:12px}
  .dir-row .grow{flex:1; min-width:0}
  /* ---------- 主按钮 ---------- */
  .primary{
    width:100%; margin-top:14px; border:none; cursor:pointer; color:#fff; font:inherit;
    font-size:17px; font-weight:800; letter-spacing:.5px; padding:16px; border-radius:16px;
    background:linear-gradient(135deg,#fe2c55 0%,#ff5c7a 55%,#7c3aed 130%);
    box-shadow:0 10px 24px rgba(254,44,85,.32); display:flex; align-items:center; justify-content:center; gap:9px;
    transition:transform .15s, box-shadow .15s, filter .15s; -webkit-tap-highlight-color:transparent;
  }
  .primary:hover:not(:disabled){transform:translateY(-1px); box-shadow:0 14px 28px rgba(254,44,85,.38)}
  .primary:active:not(:disabled){transform:translateY(0)}
  .primary:disabled{cursor:default; filter:saturate(.55) brightness(1.05); opacity:.85}
  .primary svg{width:20px;height:20px}
  .spinner{
    width:18px; height:18px; border-radius:50%; border:2.5px solid rgba(255,255,255,.35);
    border-top-color:#fff; animation:spin .8s linear infinite; display:none;
  }
  .primary.busy .spinner{display:block}
  .primary.busy .btn-icon{display:none}
  @keyframes spin{to{transform:rotate(360deg)}}
  .progress{height:4px; border-radius:4px; background:var(--card-2); overflow:hidden; margin-top:10px; display:none}
  .progress.on{display:block}
  .progress i{
    display:block; height:100%; width:38%; border-radius:4px;
    background:linear-gradient(90deg,#fe2c55,#7c3aed,#0ea5e9);
    animation:slide 1.25s ease-in-out infinite;
  }
  @keyframes slide{0%{transform:translateX(-110%)}100%{transform:translateX(300%)}}
  .hint{font-size:12px; color:var(--muted); margin:10px 2px 0; display:flex; gap:6px; align-items:flex-start}
  .hint svg{width:14px;height:14px;flex:none;margin-top:2px;color:var(--cyan)}
  /* ---------- 日志 ---------- */
  .console{
    background:var(--console-bg); color:var(--console-text); border-radius:14px; padding:12px 14px;
    font-family:ui-monospace,SFMono-Regular,Consolas,"Liberation Mono",monospace; font-size:12.5px; line-height:1.7;
    max-height:270px; min-height:86px; overflow-y:auto; white-space:pre-wrap; word-break:break-all;
    scrollbar-width:thin; scrollbar-color:#334155 transparent;
  }
  .console .empty{color:var(--console-muted)}
  .console .line{display:block}
  .console .t{color:var(--console-muted); margin-right:6px}
  .console .l-ok{color:#4ade80}
  .console .l-err{color:#f87171}
  .console .l-warn{color:#fbbf24}
  .console .l-info{color:#93c5fd}
  .status-dot{width:8px;height:8px;border-radius:50%;background:var(--muted);display:inline-block;margin-right:2px}
  .status-dot.run{background:var(--cyan); animation:pulse 1.1s ease-in-out infinite}
  .status-dot.ok{background:var(--ok)}
  .status-dot.err{background:var(--err)}
  @keyframes pulse{50%{opacity:.35}}
  /* ---------- 结果 ---------- */
  #results{display:none}
  #results.show{display:block}
  .results-head{display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:12px}
  .results-head h2{margin:0; font-size:16px; font-weight:800}
  .res-card{
    border:1px solid var(--border); border-radius:16px; background:var(--card-2);
    padding:14px; margin-top:12px; animation:rise .25s ease both;
  }
  @keyframes rise{from{opacity:0; transform:translateY(6px)}to{opacity:1; transform:none}}
  .res-card.err-card{border-color:transparent; background:var(--err-soft)}
  .res-top{display:flex; align-items:center; gap:12px; flex-wrap:wrap}
  .res-ico{
    width:42px;height:42px;border-radius:12px;flex:none;display:grid;place-items:center;color:#fff;
    background:linear-gradient(135deg,#fe2c55,#7c3aed);
  }
  .res-ico.note{background:linear-gradient(135deg,#0ea5e9,#6366f1)}
  .res-ico.bad{background:linear-gradient(135deg,#ef4444,#b91c1c)}
  .res-ico svg{width:21px;height:21px}
  .res-info{flex:1; min-width:160px}
  .res-title{font-size:14.5px; font-weight:700; word-break:break-all}
  .res-sub{font-size:12px; color:var(--muted); word-break:break-all; margin-top:1px}
  .res-actions{display:flex; gap:8px; flex-wrap:wrap}
  .btn-sm{
    display:inline-flex; align-items:center; gap:6px; font:inherit; font-size:13px; font-weight:700;
    padding:8px 13px; border-radius:10px; cursor:pointer; text-decoration:none; border:1px solid var(--border);
    background:var(--card); color:var(--text); transition:border-color .15s, transform .15s;
  }
  .btn-sm:hover{border-color:var(--accent); transform:translateY(-1px)}
  .btn-sm.primary-sm{border-color:transparent; color:#fff; background:linear-gradient(135deg,#fe2c55,#ff5c7a)}
  .btn-sm svg{width:14px;height:14px}
  .player{margin-top:12px; border-radius:12px; overflow:hidden; background:#000; display:none}
  .player.on{display:block}
  .player video{width:100%; max-height:62vh; display:block; background:#000}
  .thumbs{display:grid; grid-template-columns:repeat(auto-fill,minmax(118px,1fr)); gap:9px; margin-top:12px}
  .thumb{
    position:relative; aspect-ratio:3/4; border-radius:12px; overflow:hidden; cursor:zoom-in;
    background:linear-gradient(135deg,#1e293b,#334155); border:1px solid var(--border);
  }
  .thumb img{width:100%; height:100%; object-fit:cover; display:block; transition:transform .25s}
  .thumb:hover img{transform:scale(1.05)}
  .thumb .ph{position:absolute; inset:0; display:grid; place-items:center; color:#cbd5e1}
  .thumb .ph svg{width:30px;height:30px}
  .thumb .badge{
    position:absolute; left:7px; top:7px; font-size:10.5px; font-weight:700; color:#fff;
    background:rgba(15,23,42,.62); backdrop-filter:blur(4px); padding:2px 7px; border-radius:999px;
    display:inline-flex; align-items:center; gap:4px; white-space:nowrap; line-height:1.5;
  }
  .thumb .badge svg{width:11px;height:11px;flex:none}
  .thumb .dl{
    position:absolute; right:7px; bottom:7px; width:30px; height:30px; border-radius:9px; display:grid; place-items:center;
    background:rgba(15,23,42,.66); color:#fff; text-decoration:none; backdrop-filter:blur(4px); transition:background .15s;
  }
  .thumb .dl:hover{background:var(--accent)}
  .thumb .dl svg{width:15px;height:15px}
  /* ---------- 预览弹层 ---------- */
  .modal{
    position:fixed; inset:0; z-index:50; display:none; align-items:center; justify-content:center;
    background:rgba(5,8,15,.78); backdrop-filter:blur(6px); padding:18px;
  }
  .modal.on{display:flex}
  .modal-box{position:relative; max-width:min(92vw,960px); max-height:88vh; display:flex; flex-direction:column; align-items:center}
  .modal-box img{max-width:100%; max-height:84vh; border-radius:14px; box-shadow:0 20px 60px rgba(0,0,0,.55); background:#111}
  .modal-box video{max-width:100%; max-height:84vh; border-radius:14px; background:#000; box-shadow:0 20px 60px rgba(0,0,0,.55)}
  .modal-close{
    position:absolute; right:-8px; top:-14px; width:38px; height:38px; border-radius:50%; border:none; cursor:pointer;
    background:var(--card); color:var(--text); display:grid; place-items:center; box-shadow:var(--shadow);
  }
  .modal-close svg{width:18px;height:18px}
  .modal-name{margin-top:10px; font-size:12.5px; color:#e2e8f0; text-align:center; word-break:break-all}
  /* ---------- Toast ---------- */
  #toast{
    position:fixed; left:50%; bottom:26px; transform:translate(-50%,20px); z-index:80; opacity:0; pointer-events:none;
    background:#111827; color:#fff; font-size:13px; font-weight:600; padding:10px 18px; border-radius:999px;
    box-shadow:0 12px 30px rgba(0,0,0,.3); transition:opacity .2s, transform .2s; max-width:88vw; text-align:center;
  }
  #toast.on{opacity:1; transform:translate(-50%,0)}
  footer{margin-top:26px; text-align:center; font-size:12px; color:var(--muted); line-height:1.8}
  @media (max-width:560px){
    .wrap{padding:14px 12px 40px}
    .card{padding:14px; border-radius:16px}
    .titles h1{font-size:19px}
    .logo{width:44px;height:44px;border-radius:13px}
    .primary{font-size:16px; padding:15px}
    .thumbs{grid-template-columns:repeat(auto-fill,minmax(98px,1fr))}
    .dir-row{flex-wrap:wrap}
    .dir-row .grow{flex-basis:100%}
  }
  @media (prefers-reduced-motion:reduce){
    *{animation:none!important; transition:none!important}
  }
</style>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <div class="logo" aria-hidden="true">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>
    </div>
    <div class="titles">
      <h1>抖音无水印下载器 <span class="ver" id="ver">v1.1</span></h1>
      <p>粘贴分享链接，一键保存无水印视频与图文</p>
    </div>
    <div class="hero-actions">
      <button class="icon-btn" id="themeBtn" type="button" title="切换深色 / 浅色主题" aria-label="切换主题">
        <svg class="icon-sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
        <svg class="icon-moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>
      </button>
    </div>
  </header>

  <div style="display:flex;justify-content:flex-end;margin-top:-8px;padding-bottom:10px">
    <span class="lan-pill" id="lanPill" style="display:none">
      <span class="dot"></span>手机同网访问：<b id="lanAddr"></b>
      <button type="button" id="copyLan">复制</button>
    </span>
  </div>

  <section class="card" aria-label="输入分享链接">
    <div class="card-head">
      <span class="label">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/></svg>
        分享链接
        <span class="sub">支持整段分享文案 · 可一次粘贴多个链接</span>
      </span>
    </div>
    <textarea id="text" placeholder="在此粘贴抖音分享链接，例如：&#10;8.43 abc:/ 复制打开抖音，看看【…的作品】 https://v.douyin.com/xxxxxx/" spellcheck="false" autocomplete="off"></textarea>
    <div class="toolbar">
      <button class="ghost-btn" id="pasteBtn" type="button">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="2" width="6" height="4" rx="1"/><path d="M9 4H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2h-3"/></svg>
        粘贴
      </button>
      <button class="ghost-btn danger" id="clearBtn" type="button">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6M10 11v6M14 11v6"/></svg>
        清空
      </button>
      <span class="spacer"></span>
      <span class="chip" id="linkCount">已识别 0 个链接</span>
    </div>
    <div class="dir-row">
      <span class="label" style="flex:none">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>
        保存目录
      </span>
      <input type="text" id="dir" class="grow" placeholder="留空使用默认 downloads/ 目录" spellcheck="false" autocomplete="off">
      <button class="ghost-btn" id="resetDir" type="button" title="恢复默认保存目录">默认</button>
    </div>
    <button class="primary" id="btn" type="button">
      <span class="spinner" aria-hidden="true"></span>
      <svg class="btn-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12M7 10l5 5 5-5M4 21h16"/></svg>
      <span id="btnText">解析并下载</span>
    </button>
    <div class="progress" id="progress"><i></i></div>
    <p class="hint">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/></svg>
      <span>视频保存为 MP4；图文保存到「昵称_ID」文件夹（含动态图视频）。完成后可在下方预览或下载到本机。按 <b>Ctrl + Enter</b> 快速开始。</span>
    </p>
  </section>

  <section class="card" aria-label="运行日志">
    <div class="card-head">
      <span class="label">
        <span class="status-dot" id="statusDot"></span>
        运行日志
        <span class="sub" id="statusText">就绪</span>
      </span>
      <button class="ghost-btn" id="clearLog" type="button">清空日志</button>
    </div>
    <div class="console" id="log" role="log" aria-live="polite"><span class="empty">等待任务开始…</span></div>
  </section>

  <section id="results" aria-label="下载结果">
    <div class="card">
      <div class="results-head">
        <h2>下载结果</h2>
        <span class="chip ok" id="sumOk" style="display:none"></span>
        <span class="chip err" id="sumFail" style="display:none"></span>
      </div>
      <div id="resultList"></div>
    </div>
  </section>

  <footer>
    文件保存在运行本服务的设备上 · 本工具仅供个人学习研究使用<br>
    请遵守平台规则，尊重原作者版权，下载内容请勿用于商业用途或二次传播
  </footer>
</div>

<div class="modal" id="modal" role="dialog" aria-modal="true" aria-label="媒体预览">
  <div class="modal-box">
    <button class="modal-close" id="modalClose" type="button" aria-label="关闭预览">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>
    </button>
    <div id="modalBody"></div>
    <div class="modal-name" id="modalName"></div>
  </div>
</div>
<div id="toast" role="status"></div>

<script>
(function(){
  "use strict";
  var $ = function(id){ return document.getElementById(id); };
  var textEl = $("text"), dirEl = $("dir"), btn = $("btn"), btnText = $("btnText");
  var logEl = $("log"), resultsEl = $("results"), resultList = $("resultList");
  var statusDot = $("statusDot"), statusText = $("statusText"), progressEl = $("progress");
  var modal = $("modal"), modalBody = $("modalBody"), modalName = $("modalName");
  var linkCountEl = $("linkCount");
  var state = { es:null, busy:false, finished:false, taskId:null, opened:false, logs:0 };
  var URL_RE = /https?:\/\/[^\s"'<>，。；、【】（）()\[\]{}]+/gi;

  function store(k, v){ try{ if(v===null) localStorage.removeItem(k); else localStorage.setItem(k, v); }catch(e){} }
  function load(k){ try{ return localStorage.getItem(k); }catch(e){ return null; } }

  function toast(msg){
    var t = $("toast"); t.textContent = msg; t.classList.add("on");
    clearTimeout(toast._tm); toast._tm = setTimeout(function(){ t.classList.remove("on"); }, 2200);
  }
  function copyText(s){
    if(navigator.clipboard && navigator.clipboard.writeText){
      return navigator.clipboard.writeText(s).then(function(){ return true; }, function(){ return false; });
    }
    try{
      var ta = document.createElement("textarea"); ta.value = s; ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select(); var ok = document.execCommand("copy"); document.body.removeChild(ta);
      return Promise.resolve(ok);
    }catch(e){ return Promise.resolve(false); }
  }
  function el(tag, cls, txt){
    var n = document.createElement(tag);
    if(cls) n.className = cls;
    if(txt !== undefined && txt !== null) n.textContent = txt;
    return n;
  }
  function svgIcon(kind){
    var p = {
      play:'<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>',
      video:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="5" width="14" height="14" rx="2"/><path d="M16 10l6-3v10l-6-3z"/></svg>',
      note:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8.5" cy="8.5" r="1.6"/><path d="M21 15l-5-5L5 21"/></svg>',
      down:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12M7 10l5 5 5-5M4 21h16"/></svg>',
      eye:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>',
      warn:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l10 18H2z"/><path d="M12 10v4M12 17h.01"/></svg>',
      motion:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M10 8.5l6 3.5-6 3.5z" fill="currentColor"/></svg>'
    };
    var span = el("span"); span.innerHTML = p[kind] || ""; return span.firstChild;
  }
  function fileUrl(path, inline){
    return "/files/" + encodeURIComponent(path) + (inline ? "?inline=1" : "");
  }
  function baseName(p){
    p = String(p || "");
    var i = Math.max(p.lastIndexOf("/"), p.lastIndexOf("\\"));
    return i >= 0 ? p.slice(i + 1) : p;
  }
  function isVideoPath(p){ return /\.(mp4|mov|webm)$/i.test(String(p || "")); }

  /* ---------- 主题 ---------- */
  function applyTheme(t){
    if(t === "dark" || t === "light") document.documentElement.setAttribute("data-theme", t);
    else document.documentElement.removeAttribute("data-theme");
  }
  applyTheme(load("dd_theme"));
  $("themeBtn").addEventListener("click", function(){
    var cur = document.documentElement.getAttribute("data-theme");
    var sysDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    var next = cur ? (cur === "dark" ? "light" : "dark") : (sysDark ? "light" : "dark");
    applyTheme(next); store("dd_theme", next);
  });

  /* ---------- 链接计数 ---------- */
  function countLinks(){
    var m = textEl.value.match(URL_RE);
    var n = m ? m.length : 0;
    linkCountEl.textContent = "已识别 " + n + " 个链接";
    linkCountEl.className = "chip" + (n ? " accent" : "");
  }
  textEl.addEventListener("input", countLinks);
  countLinks();

  $("pasteBtn").addEventListener("click", function(){
    if(navigator.clipboard && navigator.clipboard.readText){
      navigator.clipboard.readText().then(function(t){
        if(t){ textEl.value = t; countLinks(); toast("已粘贴剪贴板内容"); }
        else { textEl.focus(); toast("剪贴板为空"); }
      }, function(){ textEl.focus(); toast("请直接按 Ctrl+V 粘贴"); });
    }else{ textEl.focus(); toast("请直接按 Ctrl+V 粘贴"); }
  });
  $("clearBtn").addEventListener("click", function(){ textEl.value = ""; countLinks(); textEl.focus(); });
  $("resetDir").addEventListener("click", function(){ dirEl.value = ""; store("dd_dir", null); toast("已恢复默认保存目录"); });
  dirEl.addEventListener("change", function(){ store("dd_dir", dirEl.value.trim()); });
  textEl.addEventListener("keydown", function(e){
    if((e.ctrlKey || e.metaKey) && e.key === "Enter"){ e.preventDefault(); start(); }
  });

  /* ---------- 日志 ---------- */
  function clearLog(){
    logEl.textContent = ""; state.logs = 0;
  }
  function logClass(msg){
    if(/失败|错误|异常：|均失败/.test(msg)) return "l-err";
    if(/已保存|成功/.test(msg)) return "l-ok";
    if(/尝试|异常|未返回|未能|无可用|未找到|凭证获取异常/.test(msg)) return "l-warn";
    if(/^\[\d+\/\d+\]/.test(msg)) return "l-info";
    return "";
  }
  function appendLog(msg){
    if(state.logs === 0) logEl.textContent = "";
    if(state.logs > 3000){ logEl.removeChild(logEl.firstChild); } else { state.logs++; }
    var d = new Date();
    var ts = ("0"+d.getHours()).slice(-2) + ":" + ("0"+d.getMinutes()).slice(-2) + ":" + ("0"+d.getSeconds()).slice(-2);
    var line = el("span", "line");
    line.appendChild(el("span", "t", ts));
    line.appendChild(el("span", logClass(msg), msg));
    logEl.appendChild(line);
    logEl.scrollTop = logEl.scrollHeight;
  }
  $("clearLog").addEventListener("click", function(){ clearLog(); logEl.appendChild(el("span", "empty", "日志已清空")); });

  function setStatus(kind, text){
    statusDot.className = "status-dot" + (kind ? " " + kind : "");
    statusText.textContent = text;
  }
  function setBusy(b){
    state.busy = b;
    btn.disabled = b;
    btn.classList.toggle("busy", b);
    progressEl.classList.toggle("on", b);
    btnText.textContent = b ? "正在解析下载…" : "解析并下载";
  }

  /* ---------- 主流程 ---------- */
  function start(){
    if(state.busy) return;
    var text = textEl.value.trim();
    if(!text){ toast("请先粘贴抖音分享链接"); textEl.focus(); return; }
    if(!(text.match(URL_RE) || []).length){ toast("未在文本中找到链接"); textEl.focus(); return; }
    var dir = dirEl.value.trim();
    store("dd_dir", dir);
    if(state.es){ try{ state.es.close(); }catch(e){} state.es = null; }
    state.finished = false; state.opened = false; state.taskId = null;
    clearLog();
    resultsEl.classList.remove("show"); resultList.textContent = "";
    $("sumOk").style.display = "none"; $("sumFail").style.display = "none";
    setBusy(true); setStatus("run", "正在连接服务…");

    fetch("/api/download", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: text, save_dir: dir })
    }).then(function(resp){
      return resp.json().catch(function(){ return {}; }).then(function(data){ return { ok:resp.ok, data:data }; });
    }).then(function(r){
      if(!r.ok || !r.data.task_id){
        setBusy(false); setStatus("err", "启动失败");
        appendLog("错误：" + (r.data.error || "服务返回异常，请重试"));
        return;
      }
      state.taskId = r.data.task_id;
      setStatus("run", "正在解析…");
      connect(state.taskId);
    }).catch(function(e){
      setBusy(false); setStatus("err", "请求失败");
      appendLog("错误：请求服务失败（" + e + "）");
    });
  }

  function connect(tid){
    var es = new EventSource("/api/progress?task_id=" + encodeURIComponent(tid));
    state.es = es;
    es.onopen = function(){
      // 每次（重新）连接成功，服务端都会从头回放日志，这里先清空避免重复
      clearLog();
      if(state.opened) appendLog("已重新连接，正在同步日志…");
      state.opened = true;
      if(!state.finished && state.busy) setStatus("run", "运行中…");
    };
    es.addEventListener("log", function(e){
      try{ appendLog(JSON.parse(e.data).msg); }catch(err){}
    });
    es.addEventListener("done", function(e){
      var r = {};
      try{ r = JSON.parse(e.data) || {}; }catch(err){}
      state.finished = true;
      try{ es.close(); }catch(err){}
      if(state.es === es) state.es = null;
      setBusy(false);
      finish(r);
    });
    es.onerror = function(){
      if(state.finished) return;
      if(es.readyState === 2){
        setBusy(false); setStatus("err", "连接中断");
        appendLog("错误：与服务端的连接中断，请刷新页面后重试");
      }else{
        setStatus("run", "连接波动，自动重连中…");
      }
    };
  }

  function finish(r){
    var list = r.results || [];
    var ok = 0, fail = 0;
    list.forEach(function(it){ if(it && it.error) fail++; else if(it) ok++; });
    if(r.error){ fail++; appendLog("错误：" + r.error); }
    if(!list.length && !r.error){
      appendLog("没有可保存的内容");
    }
    setStatus(fail ? "err" : "ok", fail ? ("完成 · 成功 " + ok + "，失败 " + fail) : ("完成 · 成功 " + ok));
    renderResults(list, ok, fail);
    if(list.length){
      resultsEl.classList.add("show");
      try{ resultsEl.scrollIntoView({ behavior:"smooth", block:"start" }); }catch(e){}
    }
  }

  /* ---------- 结果渲染 ---------- */
  function renderResults(list, ok, fail){
    resultList.textContent = "";
    var sumOk = $("sumOk"), sumFail = $("sumFail");
    if(ok){ sumOk.textContent = "成功 " + ok + " 个"; sumOk.style.display = ""; }
    if(fail){ sumFail.textContent = "失败 " + fail + " 个"; sumFail.style.display = ""; }
    list.forEach(function(it){
      if(!it) return;
      if(it.error) resultList.appendChild(renderError(it));
      else if(it.kind === "note") resultList.appendChild(renderNote(it));
      else resultList.appendChild(renderVideo(it));
    });
  }

  function renderError(it){
    var card = el("div", "res-card err-card");
    var top = el("div", "res-top");
    var ico = el("div", "res-ico bad"); ico.appendChild(svgIcon("warn"));
    var info = el("div", "res-info");
    info.appendChild(el("div", "res-title", "解析失败"));
    info.appendChild(el("div", "res-sub", it.url || ""));
    var msg = el("div", "res-sub", it.error || "未知错误");
    msg.style.color = "var(--err)"; msg.style.marginTop = "4px";
    info.appendChild(msg);
    top.appendChild(ico); top.appendChild(info);
    card.appendChild(top);
    return card;
  }

  function renderVideo(it){
    var card = el("div", "res-card");
    var top = el("div", "res-top");
    var ico = el("div", "res-ico"); ico.appendChild(svgIcon("video"));
    var info = el("div", "res-info");
    var nick = it.nickname ? (it.nickname + " · ") : "";
    info.appendChild(el("div", "res-title", baseName(it.path)));
    info.appendChild(el("div", "res-sub", nick + "无水印视频 · " + it.path));
    var actions = el("div", "res-actions");
    var player = el("div", "player");
    var pv = el("button", "btn-sm"); pv.type = "button";
    pv.appendChild(svgIcon("eye")); pv.appendChild(document.createTextNode("预览"));
    pv.addEventListener("click", function(){
      if(player.classList.contains("on")){
        player.classList.remove("on"); var v = player.querySelector("video");
        if(v){ v.pause(); v.removeAttribute("src"); v.load(); }
        pv.lastChild.textContent = "预览"; return;
      }
      player.textContent = "";
      var v = document.createElement("video");
      v.controls = true; v.preload = "metadata"; v.playsInline = true; v.src = fileUrl(it.path, true);
      player.appendChild(v); player.classList.add("on");
      pv.lastChild.textContent = "收起";
      try{ var pr = v.play(); if(pr && pr.catch) pr.catch(function(){}); }catch(e){}
    });
    var dl = el("a", "btn-sm primary-sm");
    dl.href = fileUrl(it.path, false); dl.setAttribute("download", baseName(it.path));
    dl.appendChild(svgIcon("down")); dl.appendChild(document.createTextNode("下载到本机"));
    actions.appendChild(pv); actions.appendChild(dl);
    top.appendChild(ico); top.appendChild(info); top.appendChild(actions);
    card.appendChild(top); card.appendChild(player);
    return card;
  }

  function renderNote(it){
    var card = el("div", "res-card");
    var top = el("div", "res-top");
    var ico = el("div", "res-ico note"); ico.appendChild(svgIcon("note"));
    var info = el("div", "res-info");
    info.appendChild(el("div", "res-title", (it.nickname ? it.nickname + " · " : "") + "图文作品 · " + (it.count || 0) + " 张图"));
    var sub = "保存位置：" + it.path;
    if(it.video_count) sub += " · 含动态视频 " + it.video_count + " 个";
    info.appendChild(el("div", "res-sub", sub));
    top.appendChild(ico); top.appendChild(info);
    card.appendChild(top);
    var files = it.files || [];
    if(files.length){
      var grid = el("div", "thumbs");
      files.forEach(function(f){
        grid.appendChild(renderThumb(f));
      });
      card.appendChild(grid);
    }
    return card;
  }

  function renderThumb(f){
    var vid = isVideoPath(f);
    var t = el("div", "thumb");
    t.title = baseName(f);
    if(vid){
      var ph = el("div", "ph"); ph.appendChild(svgIcon("play")); t.appendChild(ph);
      var b = el("span", "badge"); b.appendChild(svgIcon("motion")); b.appendChild(document.createTextNode("动态")); t.appendChild(b);
    }else{
      var img = document.createElement("img");
      img.loading = "lazy"; img.alt = baseName(f); img.src = fileUrl(f, true);
      img.addEventListener("error", function(){
        img.style.display = "none";
        var ph2 = el("div", "ph"); ph2.appendChild(svgIcon("note")); t.insertBefore(ph2, t.firstChild);
      });
      t.appendChild(img);
    }
    var dl = el("a", "dl"); dl.href = fileUrl(f, false); dl.setAttribute("download", baseName(f));
    dl.title = "下载"; dl.appendChild(svgIcon("down"));
    dl.addEventListener("click", function(e){ e.stopPropagation(); });
    t.appendChild(dl);
    t.addEventListener("click", function(){ openPreview(f, vid); });
    return t;
  }

  /* ---------- 预览弹层 ---------- */
  function closeModal(){
    modal.classList.remove("on");
    var v = modalBody.querySelector("video");
    if(v){ try{ v.pause(); }catch(e){} v.removeAttribute("src"); try{ v.load(); }catch(e){} }
    modalBody.textContent = "";
    document.body.style.overflow = "";
  }
  function openPreview(path, isVideo){
    modalBody.textContent = "";
    if(isVideo){
      var v = document.createElement("video");
      v.controls = true; v.autoplay = true; v.playsInline = true; v.src = fileUrl(path, true);
      modalBody.appendChild(v);
    }else{
      var img = document.createElement("img");
      img.src = fileUrl(path, true); img.alt = baseName(path);
      modalBody.appendChild(img);
    }
    modalName.textContent = baseName(path);
    modal.classList.add("on");
    document.body.style.overflow = "hidden";
  }
  $("modalClose").addEventListener("click", closeModal);
  modal.addEventListener("click", function(e){ if(e.target === modal) closeModal(); });
  document.addEventListener("keydown", function(e){ if(e.key === "Escape" && modal.classList.contains("on")) closeModal(); });

  btn.addEventListener("click", start);

  /* ---------- 初始化 ---------- */
  var savedDir = load("dd_dir");
  if(savedDir) dirEl.value = savedDir;
  fetch("/api/status").then(function(r){ return r.json(); }).then(function(s){
    if(s.version) $("ver").textContent = "v" + s.version;
    if(s.downloads) dirEl.placeholder = "默认：" + s.downloads;
    if(s.lan && s.port && s.lan !== "127.0.0.1"){
      $("lanAddr").textContent = "http://" + s.lan + ":" + s.port + "/";
      $("lanPill").style.display = "";
    }
  }).catch(function(){});
  $("copyLan").addEventListener("click", function(){
    copyText($("lanAddr").textContent).then(function(ok){ toast(ok ? "已复制访问地址" : "复制失败，请手动选择复制"); });
  });
})();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------
# 命令行入口
# --------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="douyin_downloader",
        description=APP_NAME + "：粘贴抖音分享链接，无水印保存视频",
    )
    ap.add_argument("text", nargs="?", help="抖音分享链接或整段分享文本")
    ap.add_argument("--out", default=DEFAULT_OUT, help="保存目录（默认 downloads/）")
    ap.add_argument("--gui", action="store_true", help="打开图形界面")
    ap.add_argument("--web", action="store_true",
                    help="启动 Web 版（手机/浏览器访问，支持 Windows 与安卓）")
    ap.add_argument("--host", default="0.0.0.0", help="Web 监听地址（默认 0.0.0.0）")
    ap.add_argument("--port", type=int, default=8000, help="Web 端口（默认 8000）")
    args = ap.parse_args(argv)

    if args.web:
        try:
            serve_web(host=args.host, port=args.port, default_out=args.out)
        except Exception as exc:  # noqa: BLE001
            print("[错误] 无法启动 Web 服务：%s" % exc)
            sys.exit(1)
        return

    if args.gui or not args.text:
        try:
            run_gui()
        except Exception as exc:  # noqa: BLE001
            print("[错误] 无法启动图形界面：%s" % exc)
            print("提示：可改用命令行 python douyin_downloader.py \"分享链接\"")
            sys.exit(1)
        return

    try:
        results = process_link(args.text, args.out)
        failed = [r for r in results if "error" in r]
        if failed:
            print("\n共 %d 个链接，成功 %d 个，失败 %d 个。"
                  % (len(results), len(results) - len(failed), len(failed)))
            sys.exit(1)
        print("\n全部完成，文件已保存到：%s" % os.path.abspath(args.out))
    except Exception as exc:  # noqa: BLE001
        print("[错误] %s" % exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
