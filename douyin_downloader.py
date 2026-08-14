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
    """保存配置到本地；写入失败（如目录只读）时静默忽略。"""
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1"
)

URL_RE = re.compile(r"https?://[^\s\"'<>，。；、【】]+", re.IGNORECASE)
VIDEO_ID_RES = [
    re.compile(r"/share/video/(\d+)"),
    re.compile(r"/video/(\d+)"),
    re.compile(r"/note/(\d+)"),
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


# --------------------------------------------------------------------------
# 链接解析
# --------------------------------------------------------------------------

def extract_urls(text):
    """从分享文本中提取所有 http(s) 链接，去重保序。"""
    return list(dict.fromkeys(URL_RE.findall(text or "")))


def resolve_share_url(opener, url):
    """跟随短链跳转，返回 (最终地址, 页面内容)。"""
    resp = http_get(opener, url)
    final_url = resp.geturl()
    body = resp.read().decode("utf-8", "ignore")
    return final_url, body


def find_video_id(final_url, body=""):
    """从最终地址或页面内容中提取视频 ID。"""
    for rx in VIDEO_ID_RES:
        m = rx.search(final_url)
        if m:
            return m.group(1)
    for rx in AWEME_ID_RES:
        m = rx.search(body or "")
        if m:
            return m.group(1)
    m = re.search(r"/(\d{15,})", final_url)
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
        try:
            resp = http_get(opener, url, referer="https://m.douyin.com/", timeout=20)
            return resp.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as exc:
            log("  分享页请求 %s（第 %d/%d 次）" % (exc.code, attempt, retries))
        except Exception as exc:  # noqa: BLE001
            log("  分享页请求异常：%s（第 %d/%d 次）" % (exc, attempt, retries))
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
        "?aweme_id=%s&aid=6383&device_platform=webapp&channel=channel_pc_web" % video_id
    )
    for attempt in range(1, retries + 1):
        try:
            resp = http_get(opener, url, referer="https://www.douyin.com/", timeout=20)
            body = resp.read()
            if body.lstrip().startswith(b"<"):
                log("  API 返回反爬页面（第 %d/%d 次）" % (attempt, retries))
            else:
                try:
                    return json.loads(body.decode("utf-8", "ignore"))
                except Exception:  # noqa: BLE001
                    log("  API 返回非 JSON（第 %d/%d 次）" % (attempt, retries))
        except urllib.error.HTTPError as exc:
            log("  API 请求 %s（第 %d/%d 次）" % (exc.code, attempt, retries))
        except Exception as exc:  # noqa: BLE001
            log("  API 请求异常：%s（第 %d/%d 次）" % (exc, attempt, retries))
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
    返回：[{"url_list": [图地址], "video": {"play_addr": {"url_list": [动态视频地址]}}}, ...]
    仅取 url_list（展示图模板），download_url_list 为带水印模板，不采用。
    """
    found = []

    def walk(o):
        if isinstance(o, dict):
            imgs = o.get("images")
            if (isinstance(imgs, list) and imgs
                    and isinstance(imgs[0], dict) and "url_list" in imgs[0]):
                for im in imgs:
                    entry = {}
                    ul = im.get("url_list") or im.get("download_url_list") or []
                    ul = [u for u in ul if isinstance(u, str) and u.strip()]
                    if ul:
                        entry["url_list"] = [ul[0].strip()]
                    v = im.get("video")
                    if isinstance(v, dict):
                        pa = v.get("play_addr") or {}
                        vul = [u for u in pa.get("url_list") or []
                               if isinstance(u, str) and u.strip()]
                        if vul:
                            entry["video"] = {"play_addr": {"url_list": [vul[0].strip()]}}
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
    low = (html_text or "").lower()
    return ("captcha" in low or "验证码" in html_text or "访问验证" in html_text)


# --------------------------------------------------------------------------
# 下载
# --------------------------------------------------------------------------

def guess_ext(url):
    """根据 URL 猜测图片扩展名，默认 .jpg。"""
    m = re.search(r"\.(jpe?g|png|webp|gif|avif)(?:\?|$)", url or "", re.I)
    if m:
        ext = m.group(1).lower()
        return ".jpg" if ext == "jpeg" else "." + ext
    return ".jpg"


def download_image(opener, url, dest_path, referer="https://www.douyin.com/"):
    """下载图片到 dest_path，校验图片魔数；失败抛异常。"""
    req = urllib.request.Request(url, headers={"Referer": referer})
    resp = opener.open(req, timeout=60)
    head = resp.read(16)
    if not head:
        raise RuntimeError("响应为空")
    is_img = (
        head[:2] == b"\xff\xd8"                      # JPEG
        or head[:4] == b"\x89PNG"                    # PNG
        or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")  # WebP
        or head[:4] in (b"GIF8", b"\x00\x00\x01\x00")       # GIF / ICO
    )
    if head[:1] == b"<" or not is_img:
        raise RuntimeError("返回的不是图片文件（可能是验证页/防盗链/链接失效）")
    with open(dest_path, "wb") as f:
        f.write(head)
        while True:
            chunk = resp.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
    return dest_path


def download_video(opener, url, dest_path, referer="https://www.douyin.com/", progress=None):
    """下载视频到 dest_path，校验是否为 MP4；失败抛异常。
    progress(downloaded_bytes, total_bytes) 可选回调，约每 1MB 触发一次。"""
    req = urllib.request.Request(url, headers={"Referer": referer})
    resp = opener.open(req, timeout=60)
    head = resp.read(16)
    if not head:
        raise RuntimeError("响应为空")
    content_type = (resp.headers.get("Content-Type") or "").lower()
    is_video = b"ftyp" in head[:16] or "video" in content_type or "mp4" in content_type
    if head[:1] in (b"<", b"{") or not is_video:
        raise RuntimeError("返回的不是视频文件（可能是验证页/防盗链/链接失效）")
    total = 0
    try:
        total = int(resp.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        total = 0
    downloaded = len(head)
    last_report = 0
    with open(dest_path, "wb") as f:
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
    if progress:
        progress(downloaded, total)
    return dest_path


# --------------------------------------------------------------------------
# 核心流程
# --------------------------------------------------------------------------

def sanitize(name):
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name or "").strip(" .")
    return (name[:80] or "douyin")


# 单个视频最多尝试下载的候选地址数（前几个通常就是无水印直链，足够）
MAX_ATTEMPTS = 6


def save_note(detail, images, video_id, out_dir, opener, log=print):
    """
    保存图文作品：在 out_dir 下创建 昵称_ID 文件夹，按顺序保存每张图片。
    动态图文（live photo）的每张图还附带动态视频，会一并保存为 NN.mp4。
    返回 {'video_id','kind':'note','path':文件夹,'count':图片数,
          'video_count':动态视频数,'files':[...]}。
    """
    nickname = (detail.get("author") or {}).get("nickname") if isinstance(detail, dict) else None
    folder = os.path.join(out_dir, "%s_%s" % (sanitize(nickname), video_id))
    os.makedirs(folder, exist_ok=True)
    saved, saved_videos, video_count = [], [], 0
    for i, img in enumerate(images, 1):
        # 1) 静态图片
        urls = []
        if isinstance(img, dict):
            ul = img.get("url_list") or img.get("download_url_list") or []
            urls = [u.strip() for u in ul if isinstance(u, str) and u.strip()]
        if urls:
            dest = os.path.join(folder, "%02d%s" % (i, guess_ext(urls[0])))
            try:
                download_image(opener, urls[0], dest)
                saved.append(dest)
                log("  已保存图片 %d/%d：%s" % (i, len(images), os.path.basename(dest)))
            except Exception as exc:  # noqa: BLE001
                log("  第 %d 张图片下载失败：%s" % (i, exc))
                if os.path.exists(dest):
                    try:
                        os.remove(dest)
                    except OSError:
                        pass
        else:
            log("  第 %d 张图片无有效地址，跳过" % i)

        # 2) 动态图文：该图附带的动态视频（live photo）
        vurls = []
        if isinstance(img, dict):
            v = img.get("video")
            if isinstance(v, dict):
                pa = v.get("play_addr") or {}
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
                    if os.path.exists(vdest):
                        try:
                            os.remove(vdest)
                        except OSError:
                            pass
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
    }


def parse_one(url, out_dir, log=print):
    """解析单个链接并下载，返回 {'video_id','path','url'}。"""
    cj = http.cookiejar.CookieJar()
    opener = make_opener(DESKTOP_UA, cookiejar=cj)
    mobile_opener = make_opener(MOBILE_UA, cookiejar=cj)  # 共享 cookie，用于获取 ttwid

    final_url, body = resolve_share_url(opener, url)
    log("  跳转后地址：%s" % final_url)

    video_id = find_video_id(final_url, body)
    if not video_id:
        raise RuntimeError("未能从链接中解析出作品 ID，链接可能已失效")
    log("  作品 ID：%s" % video_id)

    # 1. 获取 ttwid 访问凭证（m.douyin 分享页以移动 UA 请求会直接下发 ttwid）
    log("  获取访问凭证...")
    mpage = fetch_mobile_page(mobile_opener, video_id, log=log)
    ttwid = any(c.name == "ttwid" for c in cj)
    log("  凭证获取%s" % ("成功" if ttwid else "异常（继续尝试）"))

    # 2. web 详情 API（带 ttwid 时返回完整 JSON；限流时自动重试）
    data = fetch_detail_api(opener, video_id, log=log)

    note_urls, nickname = [], None
    cands = []
    if data and data.get("aweme_detail"):
        detail = data["aweme_detail"]
        images = detail.get("images") or []
        if images:
            log("  检测到图文作品，共 %d 张图片" % len(images))
            return save_note(detail, images, video_id, out_dir, opener, log=log)
        if not detail.get("video"):
            raise RuntimeError("作品无可下载内容（可能已删除或设为私密）")
        urls_play, urls_dl, uri, nick = collect_video_urls(data)
        cands = normalize_candidates(urls_play, urls_dl, uri)
        nickname = nick
        log("  API 解析出 %d 个候选地址" % len(cands))
    else:
        # 3. 回退：m.douyin 页面 _ROUTER_DATA / RENDER_DATA / og:video
        log("  API 未返回数据，尝试页面解析...")
        try:
            page = mpage or fetch_mobile_page(mobile_opener, video_id, log=log)
            if parse_router_data(page) is None and parse_render_data(page) is None:
                page = fetch_mobile_page(mobile_opener, video_id, log=log)  # 带 ttwid 后再取一次
            parsed = parse_router_data(page) or parse_render_data(page)
            if parsed:
                note_urls = collect_note_images(parsed)
                urls_play, urls_dl, uri, nick = collect_video_urls(parsed)
                cands = normalize_candidates(urls_play, urls_dl, uri)
                nickname = nick or nickname
            meta = meta_video_url(page)
            if meta:
                cands.append(meta)
            log("  页面解析出 %d 个图片地址、%d 个视频候选"
                % (len(note_urls), len(cands)))
        except Exception as exc:  # noqa: BLE001
            log("  页面解析失败：%s" % exc)

    # 图文（页面回退路径）
    if note_urls:
        log("  检测到图文作品，共 %d 张图片" % len(note_urls))
        detail_for_note = {"author": {"nickname": nickname}} if nickname else {}
        return save_note(detail_for_note, note_urls, video_id, out_dir, opener, log=log)

    if not cands:
        if looks_like_antibot(mpage):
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
            return {"video_id": video_id, "path": dest, "url": cand}
        except Exception as exc:  # noqa: BLE001
            errors.append("%s -> %s" % (cand, exc))
            if os.path.exists(dest):
                try:
                    os.remove(dest)
                except OSError:
                    pass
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
    from tkinter import filedialog, messagebox, scrolledtext

    class App:
        def __init__(self, root):
            self.root = root
            self.root.title(APP_NAME)
            self.root.geometry("680x520")
            self.q = queue.Queue()
            self.last_activity = time.time()
            self.idle_hint_shown = False

            tk.Label(
                root,
                text="粘贴抖音分享链接（可粘贴整段分享文案，支持一次多个链接）：",
                anchor="w",
            ).pack(fill="x", padx=10, pady=(10, 2))

            self.entry = tk.Text(root, height=5, wrap="word", font=("Microsoft YaHei UI", 10))
            self.entry.pack(fill="x", padx=10)

            frm = tk.Frame(root)
            frm.pack(fill="x", padx=10, pady=6)
            # 记忆上次的保存目录
            saved_dir = (load_config().get("save_dir") or "").strip()
            if saved_dir and not os.path.isdir(saved_dir):
                saved_dir = ""
            self.out_var = tk.StringVar(value=saved_dir or DEFAULT_OUT)
            tk.Entry(frm, textvariable=self.out_var).pack(side="left", fill="x", expand=True)
            tk.Button(frm, text="选择保存目录", command=self.choose_dir).pack(side="left", padx=6)

            self.btn = tk.Button(
                root, text="解析并下载", command=self.start,
                bg="#1677ff", fg="white", font=("Microsoft YaHei UI", 11, "bold"),
            )
            self.btn.pack(pady=6, ipadx=20)

            self.log_area = scrolledtext.ScrolledText(
                root, height=14, state="normal", font=("Consolas", 9)
            )
            self.log_area.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        def choose_dir(self):
            d = filedialog.askdirectory(initialdir=self.out_var.get() or DEFAULT_OUT)
            if d:
                self.out_var.set(d)
                save_config({"save_dir": d})

        def start(self):
            text = self.entry.get("1.0", "end").strip()
            if not text:
                messagebox.showwarning(APP_NAME, "请先粘贴抖音分享链接")
                return
            # 保存目录必须在主线程读取（tkinter 变量非线程安全）
            out_dir = self.out_var.get()
            self.btn.config(state="disabled", text="解析中…")
            self.log_area.delete("1.0", "end")
            self.idle_hint_shown = False
            self._log("开始解析：%s" % time.strftime("%H:%M:%S"))
            threading.Thread(target=self.worker, args=(text, out_dir), daemon=True).start()
            self.root.after(100, self.poll)

        def worker(self, text, out_dir):
            try:
                results = process_link(text, out_dir, log=self._log)
                self.q.put(("done", results, None))
            except Exception as exc:  # noqa: BLE001
                self.q.put(("done", [], str(exc)))

        def _log(self, msg):
            self.q.put(("log", msg))

        def poll(self):
            try:
                try:
                    kind, payload, err = self.q.get_nowait()
                except queue.Empty:
                    # 长时间无进展时给出提示，避免用户误以为卡死
                    if (not self.idle_hint_shown
                            and time.time() - self.last_activity > 30):
                        self.idle_hint_shown = True
                        self.log_area.insert(
                            "end",
                            "（仍在运行：网络请求或大文件下载中，请耐心等待…）\n",
                        )
                        self.log_area.see("end")
                    self.root.after(100, self.poll)
                    return
                self.last_activity = time.time()
                self.idle_hint_shown = False
                if kind == "log":
                    self.log_area.insert("end", payload + "\n")
                    self.log_area.see("end")
                    self.root.after(100, self.poll)
                    return
                # done
                self.btn.config(state="normal", text="解析并下载")
                # 记录本次使用的保存目录，下次启动自动恢复
                save_config({"save_dir": self.out_var.get()})
                ok = [r for r in payload if "path" in r]
                failed = [r for r in payload if "error" in r]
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
                        else:
                            msg.append("  " + r["path"] + "\n")
                if failed:
                    msg.append("失败 %d 个：\n" % len(failed))
                    for r in failed:
                        msg.append("  " + r["url"] + " -> " + r["error"] + "\n")
                if err:
                    msg.append("错误：" + err + "\n")
                text = "".join(msg) or "完成"
                if failed or err:
                    messagebox.showerror(APP_NAME, text)
                else:
                    messagebox.showinfo(APP_NAME, text)
            except Exception as exc:  # noqa: BLE001
                # poll 自身异常不允许中断轮询链
                try:
                    self.log_area.insert("end", "（界面异常：%s）\n" % exc)
                except Exception:
                    pass
                self.btn.config(state="normal", text="解析并下载")
                self.root.after(100, self.poll)

    root = tk.Tk()
    App(root)
    root.mainloop()


# --------------------------------------------------------------------------
# Web 版（手机 / Windows 浏览器均可使用）
# --------------------------------------------------------------------------

WEB_TASKS = {}            # task_id -> 任务队列（日志 + 最终结果）
WEB_TASK_LOCK = threading.Lock()
WEB_ROOT = DEFAULT_OUT    # 最近一次下载使用的保存目录（/files/ 服务根目录）

WEB_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>抖音无水印下载器</title>
<style>
  body{font-family:system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
       max-width:720px;margin:0 auto;padding:12px;background:#f5f6f7;color:#222}
  h1{font-size:20px;margin:8px 0}
  #lan{color:#888;font-size:13px;font-weight:normal}
  textarea,input{width:100%;box-sizing:border-box;font-size:16px;
       border:1px solid #ccc;border-radius:8px;padding:10px;margin-top:8px}
  textarea{min-height:90px}
  button{width:100%;font-size:17px;padding:13px;border:none;border-radius:8px;
       background:#1677ff;color:#fff;margin-top:10px;cursor:pointer}
  button:disabled{background:#a0c4ff;cursor:default}
  #log{background:#fff;border-radius:8px;padding:10px;margin-top:12px;
       font-size:13px;white-space:pre-wrap;word-break:break-all;min-height:60px;
       max-height:60vh;overflow-y:auto}
  .file{display:block;margin:4px 0;color:#1677ff;word-break:break-all;font-size:14px}
  .ok{color:#16a34a}.err{color:#dc2626}
  .tip{color:#888;font-size:12px;margin-top:6px}
</style>
</head>
<body>
<h1>🎬 抖音无水印下载器 <span id="lan"></span></h1>
<textarea id="text" placeholder="粘贴抖音分享链接（可粘贴整段分享文案，支持多个链接）"></textarea>
<input id="dir" placeholder="保存目录（留空使用默认 downloads/）">
<button id="btn" onclick="start()">解析并下载</button>
<div id="log">就绪</div>
<div class="tip">视频保存为 mp4；图文保存到 昵称_ID 文件夹（含动态图视频）。完成后的文件可点链接直接下载到本机。</div>
<script>
let es = null, finished = false;
async function start(){
  const text = document.getElementById('text').value.trim();
  if(!text){ alert('请先粘贴链接'); return; }
  const dir = document.getElementById('dir').value.trim();
  localStorage.setItem('dir', dir);
  finished = false;
  const logEl = document.getElementById('log');
  logEl.textContent = '';
  const btn = document.getElementById('btn');
  btn.disabled = true;
  let resp;
  try{
    resp = await fetch('/api/download', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({text: text, save_dir: dir})});
  }catch(e){ btn.disabled=false; show('❌ 请求失败：' + e); return; }
  const data = await resp.json();
  if(!data.task_id){ btn.disabled=false; show('❌ 错误：' + (data.error || '未知')); return; }
  es = new EventSource('/api/progress?task_id=' + data.task_id);
  es.addEventListener('log', e => show(JSON.parse(e.data).msg));
  es.addEventListener('done', e => {
    finished = true;
    btn.disabled = false;
    showResult(JSON.parse(e.data));
    es.close();
  });
  es.onerror = () => { if(finished) return; btn.disabled=false; show('⚠ 连接中断，请刷新页面重试'); es.close(); };
}
function show(msg){
  const el = document.getElementById('log');
  el.textContent += msg + '\\n';
  el.scrollTop = el.scrollHeight;
}
function showResult(r){
  show('');
  const list = r.results || [];
  if(!list.length){ show('❌ 没有可保存的内容'); return; }
  let ok = 0, fail = 0;
  list.forEach(it => {
    if(it.error){ fail++; show('❌ ' + (it.url || '') + ' → ' + it.error); }
    else if(it.kind === 'note'){
      ok++;
      show('✅ 图文 ' + it.count + ' 张' + (it.video_count ? ' + 动态视频 ' + it.video_count + ' 个' : ''));
      (it.files || []).forEach(f => showLink(f));
    } else {
      ok++; show('✅ 视频：'); showLink(it.path);
    }
  });
  show('');
  show(ok + ' 个成功' + (fail ? '，' + fail + ' 个失败' : ''));
}
function showLink(path){
  const el = document.getElementById('log');
  const a = document.createElement('a');
  a.className = 'file';
  a.href = '/files/' + encodeURIComponent(path);
  a.textContent = '⬇ ' + path;
  el.appendChild(a);
  el.appendChild(document.createTextNode('\\n'));
  el.scrollTop = el.scrollHeight;
}
window.onload = function(){
  const d = localStorage.getItem('dir');
  if(d) document.getElementById('dir').value = d;
  fetch('/api/status').then(r=>r.json()).then(s=>{
    if(s.lan) document.getElementById('lan').textContent = '（' + s.lan + '）';
    if(s.downloads && !document.getElementById('dir').value)
      document.getElementById('dir').value = s.downloads;
  }).catch(()=>{});
};
</script>
</body>
</html>
"""


def is_under(base, target):
    """判断 target 是否位于 base 目录下（防路径穿越）。"""
    base = os.path.abspath(base)
    target = os.path.abspath(target)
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
    q = queue.Queue()
    with WEB_TASK_LOCK:
        WEB_TASKS[tid] = q
        # 防止无限增长，最多保留 20 个任务
        while len(WEB_TASKS) > 20:
            WEB_TASKS.pop(next(iter(WEB_TASKS)), None)
    return tid, q


def _web_worker(tid, text, save_dir, q):
    def push(msg):
        q.put(("log", msg))

    try:
        results = process_link(text, save_dir, log=push)
    except Exception as exc:  # noqa: BLE001
        q.put(("log", "错误：%s" % exc))
        results = []
    failed = sum(1 for r in results if "error" in r)
    q.put(("done", {"results": results, "failed": failed}))


class WebHandler(BaseHTTPRequestHandler):
    server_version = "DouyinDownloader/1.0"

    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    # ---------- 基础响应 ----------
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, text, code=200):
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---------- 路由 ----------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/":
            self._html(WEB_HTML)
        elif path == "/api/status":
            self._json({
                "ok": True,
                "lan": find_lan_ip(),
                "port": self.server.server_address[1],
                "downloads": WEB_ROOT,
            })
        elif path.startswith("/api/progress"):
            self._sse(parsed)
        elif path.startswith("/files/"):
            self._serve_file(path)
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
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(body.decode("utf-8", "ignore"))
        except Exception:  # noqa: BLE001
            payload = {}
        text = (payload.get("text") or "").strip()
        save_dir = (payload.get("save_dir") or "").strip() or DEFAULT_OUT
        if not text:
            self._json({"error": "缺少链接"}, 400)
            return
        global WEB_ROOT
        WEB_ROOT = os.path.abspath(save_dir)
        tid, q = _web_new_task()
        t = threading.Thread(target=_web_worker, args=(tid, text, save_dir, q), daemon=True)
        t.start()
        self._json({"task_id": tid})

    # ---------- SSE 进度 ----------
    def _sse(self, parsed):
        query = urllib.parse.parse_qs(parsed.query)
        tid = (query.get("task_id") or [""])[0]
        with WEB_TASK_LOCK:
            q = WEB_TASKS.get(tid)
        if q is None:
            self._json({"error": "task not found"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            while True:
                try:
                    kind, payload = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if kind == "log":
                    # 前端按 {msg: ...} 对象解析，字符串需包装成对象
                    ev = json.dumps({"msg": payload}, ensure_ascii=False)
                    self.wfile.write(("event: log\ndata: %s\n\n" % ev).encode("utf-8"))
                else:
                    ev = json.dumps(payload, ensure_ascii=False)
                    self.wfile.write(("event: done\ndata: %s\n\n" % ev).encode("utf-8"))
                self.wfile.flush()
                if kind == "done":
                    break
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with WEB_TASK_LOCK:
                WEB_TASKS.pop(tid, None)

    # ---------- 文件下载 ----------
    def _serve_file(self, path):
        rel = urllib.parse.unquote(path[len("/files/"):])
        root = WEB_ROOT
        if not is_under(root, rel):
            self._json({"error": "forbidden"}, 403)
            return
        if not os.path.isfile(rel):
            self._json({"error": "not found"}, 404)
            return
        ctype = {
            ".mp4": "video/mp4", ".webp": "image/webp", ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
        }.get(os.path.splitext(rel)[1].lower(), "application/octet-stream")
        size = os.path.getsize(rel)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        fname = urllib.parse.quote(os.path.basename(rel))
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''%s" % fname)
        self.end_headers()
        try:
            with open(rel, "rb") as f:
                while True:
                    chunk = f.read(1 << 16)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def serve_web(host="0.0.0.0", port=8000, open_browser=False, log=print, default_out=None,
              port_holder=None):
    """启动 Web 版服务：Windows 浏览器与安卓手机（同一网络）均可访问。
    default_out：默认保存目录（可在网页中修改）。
    port_holder：可选 dict，绑定成功后写入 {"port": 实际端口}，供调用方使用。"""
    if default_out:
        global WEB_ROOT
        WEB_ROOT = os.path.abspath(default_out)
    server = None
    for p in range(port, port + 10):
        try:
            server = ThreadingHTTPServer((host, p), WebHandler)
            port = p
            break
        except OSError:
            continue
    if server is None:
        raise RuntimeError("端口 %d-%d 均被占用" % (port, port + 10))
    if port_holder is not None:
        port_holder["port"] = port
    lan = find_lan_ip()
    try:
        log("=" * 52)
        log("抖音无水印下载器 Web 版已启动")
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
