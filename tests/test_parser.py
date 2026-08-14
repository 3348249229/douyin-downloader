#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""解析逻辑单元测试（不访问真实网络，使用 Mock 响应）。
运行：python -m unittest discover -s tests  或  python tests/test_parser.py
"""
import json
import os
import sys
import unittest
import urllib.parse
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
