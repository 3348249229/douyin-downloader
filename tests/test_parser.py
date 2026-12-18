#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""解析逻辑单元测试（不访问真实网络，使用 Mock 响应）。
运行：python -m unittest discover -s tests  或  python tests/test_parser.py
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

# 项目根目录（tests/ 的上一级）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import douyin_downloader as dd  # noqa: E402

VIDEO_ID = "7301234567890123456"
URI = "v0300fg10000c8abcdefgh"

# 现行 web 详情 API 响应结构
API_RESPONSE = {
    "status_code": 0,
    "aweme_detail": {
        "aweme_id": VIDEO_ID,
        "author": {"nickname": "测试用户"},
        "video": {
            "play_addr": {
                "uri": URI,
                "url_list": [
                    "https://v26-web.douyinvod.com/abc/video/tos/cn/tos-cn-ve-15/oUF84faqOA0vALWlEml6V9FBNJTfIRMZABCgQD/?a=6383&mime_type=video_mp4&br=3020",
                    "https://www.douyin.com/aweme/v1/play/?video_id=%s&line=0&file_id=5604fc2a5a3a47c08d6d5c28772fdbe0&sign=ba633b1f1b1d56f5668374a1ebca3aab" % URI,
                    # 占位模板地址应被过滤
                    "https://www.douyin.com/aweme/v1/play/?mime_type=video_mp4&video_id=%s&ratio=720p&line=0" % URI,
                    # DASH 流地址应被过滤
                    "https://www.douyin.com/aweme/v1/play/dash/?video_id=%s&line=0&file_id=x&sign=y" % URI,
                ],
            },
            "download_addr": {
                "uri": URI,
                "url_list": [
                    "https://www.douyin.com/aweme/v1/play/?video_id=%s&line=0&ratio=540p&watermark=1&media_type=4&biz_sign=NRPI1lC4Al" % URI,
                ],
            },
        },
    },
}


class FakeResp:
    def __init__(self, body, final="https://www.iesdouyin.com/share/video/%s/?region=CN" % VIDEO_ID):
        if isinstance(body, dict):
            body = json.dumps(body, ensure_ascii=False)
        self._body = body if isinstance(body, bytes) else body.encode("utf-8")
        self._final = final

    def geturl(self):
        return self._final

    def read(self):
        return self._body


def render_data_page(data):
    encoded = urllib.parse.quote(json.dumps(data, ensure_ascii=False))
    return '<html><head><script id="RENDER_DATA" type="application/json">%s</script></head></html>' % encoded


class TestExtract(unittest.TestCase):
    def test_extract_urls(self):
        text = "8.43 abc:/ 复制打开抖音 https://v.douyin.com/iR12345/ ，还有 https://v.douyin.com/iR67890/ 一起"
        urls = dd.extract_urls(text)
        self.assertEqual(len(urls), 2)
        self.assertTrue(urls[0].startswith("https://v.douyin.com/"))

    def test_find_video_id(self):
        self.assertEqual(
            dd.find_video_id("https://www.iesdouyin.com/share/video/%s/?region=CN" % VIDEO_ID),
            VIDEO_ID,
        )
        self.assertEqual(
            dd.find_video_id("https://www.douyin.com/video/%s" % VIDEO_ID), VIDEO_ID
        )

    def test_sanitize(self):
        self.assertEqual(dd.sanitize('a/b\\c:d*e?f"g<h>i|j'), "a_b_c_d_e_f_g_h_i_j")
        self.assertEqual(dd.sanitize("  "), "douyin")


class TestParseData(unittest.TestCase):
    def test_collect_and_priority(self):
        urls_play, urls_dl, uri, nick = dd.collect_video_urls(API_RESPONSE)
        self.assertEqual(nick, "测试用户")
        self.assertEqual(uri, URI)
        self.assertEqual(len(urls_play), 4)  # 含模板与 DASH 地址（过滤在 normalize 阶段）
        self.assertEqual(len(urls_dl), 1)
        cands = dd.normalize_candidates(urls_play, urls_dl, uri)
        # 模板占位（mime_type 紧跟问号）与 DASH 被过滤，真实 CDN 的 mime_type 参数保留
        self.assertFalse(any("/aweme/v1/play/?mime_type=" in c for c in cands))
        self.assertFalse(any("/play/dash/" in c for c in cands))
        self.assertTrue(any("douyinvod.com" in c and "mime_type=video_mp4" in c for c in cands))
        # 无水印 play 地址在前，带水印 download_addr 在后
        first = cands[0]
        self.assertIn("douyinvod.com", first)
        wm_idx = next(i for i, c in enumerate(cands) if "watermark=1" in c)
        play_idx = next(i for i, c in enumerate(cands) if "aweme/v1/play/?" in c and "watermark" not in c)
        self.assertLess(play_idx, wm_idx)
        # 构造的兜底地址存在
        self.assertTrue(any("aweme/v1/play/?" in c and "video_id=%s&ratio=720p" % URI in c for c in cands))
        self.assertTrue(any("aweme.snssdk.com" in c for c in cands))

    def test_parse_render_data(self):
        item = {"aweme_id": VIDEO_ID, "author": {"nickname": "N"}, "video": {"play_addr": {"uri": URI, "url_list": []}}}
        page = render_data_page({"app": {"videoInfoRes": {"item_list": [item]}}})
        data = dd.parse_render_data(page)
        self.assertIsNotNone(data)
        urls_play, urls_dl, uri, nick = dd.collect_video_urls(data)
        self.assertEqual(nick, "N")
        self.assertEqual(uri, URI)

    def test_parse_router_data(self):
        data = {"loaderData": {"video_(id)/page": {"videoInfoRes": {"item_list": [API_RESPONSE["aweme_detail"]]}}}}
        page = "<script>window._ROUTER_DATA = %s;</script>" % json.dumps(data, ensure_ascii=False)
        parsed = dd.parse_router_data(page)
        self.assertIsNotNone(parsed)
        urls_play, urls_dl, uri, nick = dd.collect_video_urls(parsed)
        self.assertEqual(nick, "测试用户")

    def test_meta_video_url(self):
        page = '<meta property="og:video" content="https://cdn.example.com/v.mp4">'
        self.assertEqual(dd.meta_video_url(page), "https://cdn.example.com/v.mp4")
        page2 = '<meta content="https://cdn.example.com/v2.mp4" property="og:video">'
        self.assertEqual(dd.meta_video_url(page2), "https://cdn.example.com/v2.mp4")
        self.assertIsNone(dd.meta_video_url("<html></html>"))

    def test_collect_note_images(self):
        data = {
            "loaderData": {
                "page": {
                    "item": {
                        "images": [
                            {"url_list": ["https://p3.douyinpic.com/1.webp?a=1"]},
                            {"url_list": ["https://p3.douyinpic.com/2.jpeg?a=2"],
                             "download_url_list": ["https://p3.douyinpic.com/2-water.jpeg?a=2"],
                             "video": {"play_addr": {"url_list": [
                                 "https://v26-web.douyinvod.com/motion.mp4",
                                 "https://v26-web.douyinvod.com/motion2.mp4",
                             ]}}},
                        ]
                    }
                }
            }
        }
        items = dd.collect_note_images(data)
        self.assertEqual(len(items), 2)
        # 取 url_list（展示图）而非 download_url_list（水印模板）
        self.assertNotIn("water", items[1]["url_list"][0])
        # 第二张图附带动态视频
        self.assertIn("motion.mp4", items[1]["video"]["play_addr"]["url_list"][0])
        self.assertNotIn("video", items[0])
        self.assertEqual(dd.collect_note_images({"a": {"b": [1, 2]}}), [])

    def test_guess_ext(self):
        self.assertEqual(dd.guess_ext("https://x.com/a~tplv-dy-aweme-images:q75.webp?x=1"), ".webp")
        self.assertEqual(dd.guess_ext("https://x.com/a.jpeg?x=1"), ".jpg")
        self.assertEqual(dd.guess_ext("https://x.com/a.png"), ".png")
        self.assertEqual(dd.guess_ext("https://x.com/novideo"), ".jpg")


class TestConfig(unittest.TestCase):
    def test_config_roundtrip(self):
        tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_test_cfg.json")
        old = dd.CONFIG_FILE
        dd.CONFIG_FILE = tmp
        try:
            self.assertEqual(dd.load_config(), {})
            dd.save_config({"save_dir": "D:\\videos"})
            self.assertEqual(dd.load_config(), {"save_dir": "D:\\videos"})
            # 损坏的配置文件应回退为空 dict
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("not json{{{")
            self.assertEqual(dd.load_config(), {})
        finally:
            dd.CONFIG_FILE = old
            if os.path.exists(tmp):
                os.remove(tmp)


class TestWeb(unittest.TestCase):
    def test_is_under(self):
        base = os.path.abspath("C:/base")
        self.assertTrue(dd.is_under(base, "C:/base/a.mp4"))
        self.assertTrue(dd.is_under(base, "C:/base/sub/01.webp"))
        self.assertTrue(dd.is_under(base, "C:/base"))  # 根目录本身
        self.assertFalse(dd.is_under(base, "C:/base2/a.mp4"))
        self.assertFalse(dd.is_under(base, "C:/base_evil/a.mp4"))
        # 路径穿越
        self.assertFalse(dd.is_under(base, "C:/base/../secret.txt"))
        self.assertFalse(dd.is_under(base, "C:/secret.txt"))


class TestPipeline(unittest.TestCase):
    def _run_pipeline(self, api_resp=API_RESPONSE, share_final=None):
        share_page = "<html>share landing</html>"
        final = share_final or ("https://www.iesdouyin.com/share/video/%s/?region=CN" % VIDEO_ID)
        mpage = '<script>window._ROUTER_DATA = {};</script>'
        responses = [
            FakeResp(share_page, final=final),  # 1. 短链跳转
            FakeResp(mpage),                    # 2. m.douyin 页面（下发 ttwid）
            FakeResp(api_resp),                 # 3. web 详情 API
        ]
        out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_test_out")

        def fake_download(opener, url, dest_path, referer=None, progress=None):
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, "wb") as f:
                f.write(b"\x00\x00\x00\x18ftypisom")
            if progress:
                progress(100, 100)
            return dest_path

        with mock.patch.object(dd, "http_get", side_effect=responses), \
                mock.patch.object(dd, "download_video", side_effect=fake_download):
            return dd.parse_one("https://v.douyin.com/iR12345/", out_dir, log=lambda m: None)

    def test_parse_one_api_path(self):
        result = self._run_pipeline()
        self.assertEqual(result["video_id"], VIDEO_ID)
        self.assertTrue(os.path.exists(result["path"]))
        self.assertIn(VIDEO_ID, result["path"])
        os.remove(result["path"])
        os.rmdir(os.path.dirname(result["path"]))

    def test_parse_one_note_saved(self):
        # 图文作品：API 返回 images -> 保存图片 + 动态图文附带的动态视频
        note_api = {
            "status_code": 0,
            "aweme_detail": {
                "aweme_id": VIDEO_ID,
                "author": {"nickname": "图集作者"},
                "images": [
                    {"url_list": ["https://p3-pc-sign.douyinpic.com/a~tplv-dy-aweme-images:q75.webp?x=1"]},
                    {
                        "url_list": ["https://p3-pc-sign.douyinpic.com/b~tplv-dy-aweme-images:q75.jpeg?x=2"],
                        "video": {"play_addr": {"url_list": [
                            "https://v26-web.douyinvod.com/xyz/video/tos/cn/motion.mp4?a=1",
                            "https://v26-web.douyinvod.com/xyz/video/tos/cn/motion2.mp4?a=2",
                        ]}},
                    },
                ],
            },
        }
        share_page = "<html>share landing</html>"
        final = "https://www.douyin.com/note/%s" % VIDEO_ID
        mpage = '<script>window._ROUTER_DATA = {};</script>'
        responses = [
            FakeResp(share_page, final=final),
            FakeResp(mpage),
            FakeResp(note_api),
        ]
        out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_test_out")

        def fake_image_download(opener, url, dest_path, referer=None):
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, "wb") as f:
                f.write(b"\xff\xd8\xff\xe0fakejpeg")
            return dest_path

        def fake_video_download(opener, url, dest_path, referer=None, progress=None):
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, "wb") as f:
                f.write(b"\x00\x00\x00\x18ftypisom")
            return dest_path

        with mock.patch.object(dd, "http_get", side_effect=responses), \
                mock.patch.object(dd, "download_image", side_effect=fake_image_download), \
                mock.patch.object(dd, "download_video", side_effect=fake_video_download):
            result = dd.parse_one("https://v.douyin.com/iR12345/", out_dir, log=lambda m: None)
        self.assertEqual(result["kind"], "note")
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["video_count"], 1)
        self.assertTrue(os.path.isdir(result["path"]))
        files = sorted(os.listdir(result["path"]))
        self.assertEqual(files, ["01.webp", "02.jpg", "02.mp4"])  # 扩展名来自 URL + 动态视频
        import shutil
        shutil.rmtree(result["path"])
        os.rmdir(out_dir)

    def test_parse_one_api_empty_then_page_fallback(self):
        # API 返回空 aweme_detail -> 走 m.douyin 页面解析回退
        empty_api = {"status_code": 0, "aweme_detail": None}
        share_page = "<html>share landing</html>"
        final = "https://www.iesdouyin.com/share/video/%s/?region=CN" % VIDEO_ID
        rich_page = render_data_page(
            {"app": {"videoInfoRes": {"item_list": [API_RESPONSE["aweme_detail"]]}}}
        )
        responses = [
            FakeResp(share_page, final=final),
            FakeResp(rich_page),   # 第一次 m.douyin（ttwid）
            FakeResp(empty_api),   # API 无数据
            FakeResp(rich_page),   # 回退：再取一次 m.douyin 页面
        ]
        out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_test_out")

        def fake_download(opener, url, dest_path, referer=None, progress=None):
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, "wb") as f:
                f.write(b"\x00\x00\x00\x18ftypisom")
            if progress:
                progress(100, 100)
            return dest_path

        with mock.patch.object(dd, "http_get", side_effect=responses), \
                mock.patch.object(dd, "download_video", side_effect=fake_download):
            result = dd.parse_one("https://v.douyin.com/iR12345/", out_dir, log=lambda m: None)
        self.assertEqual(result["video_id"], VIDEO_ID)
        self.assertTrue(os.path.exists(result["path"]))
        os.remove(result["path"])
        os.rmdir(os.path.dirname(result["path"]))

    def test_process_link_missing_url(self):
        with self.assertRaises(ValueError):
            dd.process_link("没有链接的文本", os.path.dirname(os.path.abspath(__file__)))


class TestRobustness(unittest.TestCase):
    def test_extract_urls_strips_trailing_punctuation(self):
        text = ("看这里（https://v.douyin.com/abc/），还有 https://v.douyin.com/def/。"
                "以及重复的 https://v.douyin.com/abc/")
        self.assertEqual(
            dd.extract_urls(text),
            ["https://v.douyin.com/abc/", "https://v.douyin.com/def/"],
        )
        self.assertEqual(dd.extract_urls("https://example.com/x)."), ["https://example.com/x"])

    def test_find_video_id_variants(self):
        self.assertEqual(
            dd.find_video_id("https://www.douyin.com/?modal_id=%s" % VIDEO_ID), VIDEO_ID)
        self.assertEqual(
            dd.find_video_id("https://www.iesdouyin.com/share/note/%s/" % VIDEO_ID), VIDEO_ID)
        self.assertEqual(
            dd.find_video_id("https://www.douyin.com/discover?vid=%s" % VIDEO_ID), VIDEO_ID)
        self.assertEqual(
            dd.find_video_id("https://x.com/a", '"aweme_id":"%s"' % VIDEO_ID), VIDEO_ID)
        self.assertIsNone(dd.find_video_id("https://example.com/"))

    def test_sanitize_control_chars_and_reserved_names(self):
        self.assertEqual(dd.sanitize("a\x00b\x1fc"), "abc")
        self.assertEqual(dd.sanitize("CON"), "_CON")
        self.assertEqual(dd.sanitize("nul.txt"), "_nul.txt")
        self.assertEqual(dd.sanitize("正常昵称"), "正常昵称")

    def test_looks_like_antibot_no_false_positive(self):
        # 正常分享页的 JS 资源地址里也会出现 captcha，不能误判为人机验证
        normal = ('<script src="https://lf-rc2.yhgfb-cn-static.com/obj/rc-verifycenter/'
                  'sec_sdk_build/4.0.10/captcha/index.js"></script><div>ok</div>')
        self.assertFalse(dd.looks_like_antibot(normal))
        self.assertTrue(dd.looks_like_antibot("<div id='captcha-verify-container'>请完成下列验证</div>"))
        self.assertTrue(dd.looks_like_antibot("<title>验证码中间页</title>"))
        self.assertFalse(dd.looks_like_antibot(""))

    def test_page_filter_reason(self):
        data = {"videoInfoRes": {"filter_list": [
            {"aweme_id": VIDEO_ID, "filter_reason": "SYSTEM_ITEM_NOT_EXIST"}]}}
        self.assertIn("不存在", dd.page_filter_reason(data))
        self.assertIsNone(dd.page_filter_reason({"item_list": []}))
        self.assertIn("custom_reason", dd.page_filter_reason(
            {"filter_list": [{"filter_reason": "custom_reason"}]}))

    def test_collect_note_images_keeps_multiple_urls(self):
        data = {
            "images": [
                {"url_list": ["https://p3.douyinpic.com/1.webp?a=1",
                              "https://p9.douyinpic.com/1.webp?a=2",
                              "https://p3.douyinpic.com/1.webp?a=1"]},
                {"url_list": ["https://p3.douyinpic.com/2.jpeg"],
                 "video": {"play_addr": {"url_list": [
                     "https://v.douyinvod.com/m.mp4", "https://v.douyinvod.com/m.mp4"]}}},
            ],
            # 后面的其它 images 数组不应再被追加
            "extra": {"images": [{"url_list": ["https://p3.douyinpic.com/other.webp"]}]},
        }
        items = dd.collect_note_images(data)
        self.assertEqual(len(items), 2)
        self.assertEqual(len(items[0]["url_list"]), 2)
        self.assertEqual(items[1]["video"]["play_addr"]["url_list"],
                         ["https://v.douyinvod.com/m.mp4"])

    def test_sniff_image_ext(self):
        self.assertEqual(dd.sniff_image_ext(b"\xff\xd8\xff\xe0" + b"0" * 12), ".jpg")
        self.assertEqual(dd.sniff_image_ext(b"RIFF\x00\x00\x00\x00WEBPVP8 "), ".webp")
        self.assertEqual(dd.sniff_image_ext(b"\x89PNG\r\n\x1a\n" + b"0" * 8), ".png")
        self.assertEqual(dd.sniff_image_ext(b"\x00\x00\x00\x18ftypavif"), ".avif")
        self.assertIsNone(dd.sniff_image_ext(b"\x00\x00\x00\x18ftypisom"))  # MP4 不是图片
        self.assertIsNone(dd.sniff_image_ext(b"<html>"))


class FakeStream:
    """模拟 urllib 响应对象。"""

    def __init__(self, body, content_type="application/octet-stream", length=None):
        self._body = body
        self._pos = 0
        self.headers = {"Content-Type": content_type}
        if length is not None:
            self.headers["Content-Length"] = str(length)
        self.closed = False

    def read(self, n=-1):
        if n is None or n < 0:
            data = self._body[self._pos:]
            self._pos = len(self._body)
            return data
        data = self._body[self._pos:self._pos + n]
        self._pos += len(data)
        return data

    def close(self):
        self.closed = True


class FakeOpener:
    def __init__(self, resp):
        self.resp = resp

    def open(self, req, timeout=60):
        return self.resp


class TestDownloads(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dd_dl_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_download_image_fixes_extension_and_is_atomic(self):
        webp = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"d" * 40
        resp = FakeStream(webp)
        dest = os.path.join(self.tmp, "01.jpg")
        real = dd.download_image(FakeOpener(resp), "https://x/1.jpg", dest)
        self.assertTrue(real.endswith("01.webp"))
        self.assertTrue(os.path.exists(real))
        self.assertFalse(os.path.exists(dest))
        self.assertFalse(os.path.exists(dest + ".part"))
        with open(real, "rb") as f:
            self.assertEqual(f.read(), webp)
        self.assertTrue(resp.closed)

    def test_download_image_rejects_html(self):
        dest = os.path.join(self.tmp, "01.jpg")
        resp = FakeStream(b"<html>blocked</html>", content_type="text/html")
        with self.assertRaises(RuntimeError):
            dd.download_image(FakeOpener(resp), "https://x/1.jpg", dest)
        self.assertEqual(os.listdir(self.tmp), [])
        self.assertTrue(resp.closed)

    def test_download_video_ok_progress_and_atomic(self):
        body = b"\x00\x00\x00\x18ftypisom" + b"v" * 100
        resp = FakeStream(body, content_type="video/mp4", length=len(body))
        dest = os.path.join(self.tmp, "v.mp4")
        calls = []
        dd.download_video(FakeOpener(resp), "https://x/v.mp4", dest,
                          progress=lambda d, t: calls.append((d, t)))
        self.assertTrue(os.path.exists(dest))
        self.assertFalse(os.path.exists(dest + ".part"))
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), body)
        self.assertEqual(calls[-1], (len(body), len(body)))
        self.assertTrue(resp.closed)

    def test_download_video_truncated_cleans_up(self):
        body = b"\x00\x00\x00\x18ftypisom" + b"v" * 10
        resp = FakeStream(body, content_type="video/mp4", length=len(body) + 500)
        dest = os.path.join(self.tmp, "v.mp4")
        with self.assertRaises(RuntimeError):
            dd.download_video(FakeOpener(resp), "https://x/v.mp4", dest)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_download_video_rejects_html_and_json(self):
        dest = os.path.join(self.tmp, "v.mp4")
        with self.assertRaises(RuntimeError):
            dd.download_video(FakeOpener(FakeStream(b"<html>verify</html>", "text/html")),
                              "https://x/v.mp4", dest)
        with self.assertRaises(RuntimeError):
            dd.download_video(FakeOpener(FakeStream(b'{"error":1}', "video/mp4")),
                              "https://x/v.mp4", dest)
        self.assertEqual(os.listdir(self.tmp), [])


class TestPipelineExtra(unittest.TestCase):
    def _fake_download(self, opener, url, dest_path, referer=None, progress=None):
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        with open(dest_path, "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypisom")
        return dest_path

    def test_resolve_failure_falls_back_to_url_id(self):
        rich_page = render_data_page(
            {"app": {"videoInfoRes": {"item_list": [API_RESPONSE["aweme_detail"]]}}})
        out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_test_out2")
        url = "https://www.douyin.com/video/%s" % VIDEO_ID
        with mock.patch.object(dd, "http_get",
                               side_effect=[OSError("net down"), FakeResp(rich_page)]), \
                mock.patch.object(dd, "download_video", side_effect=self._fake_download):
            result = dd.parse_one(url, out_dir, log=lambda m: None)
        self.assertEqual(result["video_id"], VIDEO_ID)
        self.assertTrue(os.path.exists(result["path"]))
        os.remove(result["path"])
        os.rmdir(out_dir)

    def test_page_filter_reason_raises_without_api_call(self):
        filtered = {"loaderData": {"video_(id)/page": {"videoInfoRes": {
            "status_code": 0, "item_list": [],
            "filter_list": [{"aweme_id": VIDEO_ID, "filter_reason": "SYSTEM_ITEM_NOT_EXIST"}],
        }}}}
        page = "<script>window._ROUTER_DATA = %s;</script>" % json.dumps(filtered)
        responses = [
            FakeResp("<html></html>", final="https://www.douyin.com/video/%s" % VIDEO_ID),
            FakeResp(page),
        ]
        out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_test_out3")
        with mock.patch.object(dd, "http_get", side_effect=responses) as m:
            with self.assertRaises(RuntimeError) as ctx:
                dd.parse_one("https://v.douyin.com/abc/", out_dir, log=lambda m: None)
        self.assertIn("不存在", str(ctx.exception))
        self.assertEqual(m.call_count, 2)  # 未再浪费请求调用详情 API


class TestConfigExtra(unittest.TestCase):
    def test_remember_and_load_saved_dir(self):
        tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_test_cfg2.json")
        old = dd.CONFIG_FILE
        dd.CONFIG_FILE = tmp
        try:
            dd.save_config({"other": 1, "save_dir": "old"})
            dd.remember_save_dir("D:\\not_exists_dir_dd")
            self.assertEqual(dd.load_config(), {"other": 1, "save_dir": "D:\\not_exists_dir_dd"})
            self.assertEqual(dd.load_saved_dir(), "")  # 目录不存在时返回空串
            here = os.path.dirname(os.path.abspath(__file__))
            dd.remember_save_dir(here)
            self.assertEqual(dd.load_saved_dir(), here)
        finally:
            dd.CONFIG_FILE = old
            for p in (tmp, tmp + ".tmp"):
                if os.path.exists(p):
                    os.remove(p)


class TestWebServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from http.server import ThreadingHTTPServer
        cls.tmp = tempfile.mkdtemp(prefix="ddweb_test_")
        cls.old_root = dd.WEB_ROOT
        cls.old_default = dd.WEB_DEFAULT_OUT
        dd.WEB_ROOT = cls.tmp
        dd.WEB_DEFAULT_OUT = cls.tmp
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), dd.WebHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        dd.WEB_ROOT = cls.old_root
        dd.WEB_DEFAULT_OUT = cls.old_default
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        with dd.WEB_TASK_LOCK:
            dd.WEB_TASKS.clear()
        with dd.SERVED_FILES_LOCK:
            dd.SERVED_FILES.clear()

    def _req(self, path, data=None, headers=None, method=None):
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            return urllib.request.urlopen(req, timeout=10)
        except urllib.error.HTTPError as exc:
            return exc

    def _post_download(self, payload):
        return self._req("/api/download", data=json.dumps(payload).encode("utf-8"),
                         headers={"Content-Type": "application/json"})

    def test_index_and_status_and_favicon(self):
        r = self._req("/")
        self.assertEqual(r.status, 200)
        body = r.read().decode("utf-8")
        self.assertIn("抖音无水印下载器", body)
        self.assertIn("/api/download", body)
        r = self._req("/api/status")
        status = json.loads(r.read())
        self.assertTrue(status["ok"])
        self.assertEqual(status["version"], dd.APP_VERSION)
        self.assertEqual(status["downloads"], self.tmp)
        r = self._req("/favicon.ico")
        self.assertEqual(r.status, 200)
        self.assertIn("svg", r.headers.get("Content-Type"))
        r = self._req("/no/such/path")
        self.assertEqual(r.status, 404)

    def test_download_validation(self):
        r = self._post_download({"text": ""})
        self.assertEqual(r.status, 400)
        r = self._post_download({"text": "没有链接"})
        self.assertEqual(r.status, 400)
        with mock.patch.object(dd, "process_link", return_value=[]):
            r = self._post_download({"text": "https://v.douyin.com/abc/", "save_dir": ""})
            self.assertEqual(r.status, 200)
            self.assertEqual(json.loads(r.read())["save_dir"], self.tmp)
        r = self._req("/api/progress?task_id=missing")
        self.assertEqual(r.status, 404)

    def test_sse_replay_and_file_whitelist(self):
        fpath = os.path.join(self.tmp, "测试视频_1.mp4")
        payload = b"\x00\x00\x00\x18ftypisom" + b"x" * 100
        with open(fpath, "wb") as f:
            f.write(payload)
        secret = os.path.join(self.tmp, "secret.txt")
        with open(secret, "w", encoding="utf-8") as f:
            f.write("top secret")

        def fake(text, out_dir, log=print):
            log("step 1")
            log("已保存：%s" % fpath)
            return [{"video_id": "1", "path": fpath, "url": "u", "nickname": "N"}]

        with mock.patch.object(dd, "process_link", side_effect=fake):
            r = self._post_download({"text": "https://v.douyin.com/abc/"})
            tid = json.loads(r.read())["task_id"]
            raw = self._req("/api/progress?task_id=" + tid).read().decode("utf-8")

        self.assertIn("event: log", raw)
        self.assertIn("event: done", raw)
        self.assertIn("step 1", raw)
        # 重连后能完整回放日志与结果
        raw2 = self._req("/api/progress?task_id=" + tid).read().decode("utf-8")
        self.assertEqual(raw, raw2)

        url = "/files/" + urllib.parse.quote(fpath)
        r = self._req(url)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.read(), payload)
        self.assertIn("attachment", r.headers.get("Content-Disposition"))
        self.assertEqual(r.headers.get("Accept-Ranges"), "bytes")

        r = self._req(url + "?inline=1", headers={"Range": "bytes=4-11"})
        self.assertEqual(r.status, 206)
        self.assertEqual(r.read(), b"ftypisom")
        self.assertEqual(r.headers.get("Content-Range"), "bytes 4-11/%d" % len(payload))
        self.assertIn("inline", r.headers.get("Content-Disposition"))

        r = self._req(url + "?inline=1", headers={"Range": "bytes=-10"})
        self.assertEqual(r.status, 206)
        self.assertEqual(r.read(), payload[-10:])

        r = self._req(url, method="HEAD")
        self.assertEqual(r.status, 200)
        self.assertEqual(int(r.headers.get("Content-Length")), len(payload))
        self.assertEqual(r.read(), b"")

        # 未登记的文件一律禁止访问（防任意文件读取）
        r = self._req("/files/" + urllib.parse.quote(secret))
        self.assertEqual(r.status, 403)
        r = self._req("/files/" + urllib.parse.quote(self.tmp))
        self.assertEqual(r.status, 403)

    def test_worker_fatal_error_reported(self):
        with mock.patch.object(dd, "process_link", side_effect=RuntimeError("boom")):
            r = self._post_download({"text": "https://v.douyin.com/abc/"})
            tid = json.loads(r.read())["task_id"]
            raw = self._req("/api/progress?task_id=" + tid).read().decode("utf-8")
        self.assertIn("event: done", raw)
        done_line = [ln for ln in raw.splitlines() if ln.startswith("data: ")][-1]
        done = json.loads(done_line[len("data: "):])
        self.assertEqual(done["error"], "boom")
        self.assertEqual(done["ok"], 0)
        self.assertEqual(done["failed"], 0)

    def test_task_eviction_keeps_running_tasks(self):
        running = []
        for _ in range(dd.MAX_WEB_TASKS + 5):
            _, task = dd._web_new_task()
            if len(running) < 2:
                running.append(task)  # 保持运行状态（未 done）
            else:
                task.finish({"results": [], "ok": 0, "failed": 0, "error": ""})
        with dd.WEB_TASK_LOCK:
            self.assertLessEqual(len(dd.WEB_TASKS), dd.MAX_WEB_TASKS)
            self.assertTrue(any(t is running[0] for t in dd.WEB_TASKS.values()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
