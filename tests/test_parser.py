"""parser.py 的单元测试（标准库 unittest，无网络、无 GUI、无磁盘副作用）。

运行：
    python -m unittest discover -s tests -v

测试按「验收点」分组，每个类对应验收清单里的一类坑。
凡是断言「期望行为」而当前源码做不到的用例，会在类 docstring 里注明属于缺陷复现，
失败即代表源码 bug（QA 不改源码）。
"""

from __future__ import annotations

import json
import unittest

import parser

NOTE_ID = "65f1a2b3c4d5e6f7a8b9c0d1"  # 24 位十六进制，与线上 note_id 同形
FILE_ID = "1040g2sg31abcdefghijklmn"  # 23 位，符合 _FILE_ID_RE
OTHER_ID = "1040g2sg31zzzzzzzzzzzzz"
HDR_TOKEN = "notes_pre_post/1040g3k0325abcdefghij"
SHARE_URL = (
    "https://www.xiaohongshu.com/explore/"
    f"{NOTE_ID}?xsec_token=AB12cd34EF56gh78&xsec_source=pc_share"
)


# ---------------------------------------------------------------------------
# 1. 链接归一化 / note_id 提取
# ---------------------------------------------------------------------------


class TestLinkNormalization(unittest.TestCase):
    """验收点 1：短链 / explore / discovery / 纯 id / 空格 / 夹带文案。"""

    def test_short_link_http(self):
        self.assertEqual(
            parser.normalize_url("http://xhslink.com/a/AbCdEf"),
            "http://xhslink.com/a/AbCdEf",
        )

    def test_short_link_detected(self):
        url = parser.normalize_url("http://xhslink.com/xxxx")
        self.assertTrue(parser.is_short_link(url))
        self.assertTrue(parser.is_xhs_link(url))
        # 短链没有 note_id，靠采集窗口 302 后从最终 URL 取
        self.assertEqual(parser.extract_note_id(url), "")

    def test_short_link_without_scheme(self):
        self.assertEqual(
            parser.normalize_url("xhslink.com/a/xyz"), "https://xhslink.com/a/xyz"
        )

    def test_explore_url_with_xsec_token(self):
        self.assertEqual(parser.normalize_url(SHARE_URL), SHARE_URL)
        self.assertEqual(parser.extract_note_id(SHARE_URL), NOTE_ID)

    def test_discovery_item_url(self):
        url = f"https://www.xiaohongshu.com/discovery/item/{NOTE_ID}?source=share"
        self.assertEqual(parser.normalize_url(url), url)
        self.assertEqual(parser.extract_note_id(url), NOTE_ID)

    def test_item_and_note_paths(self):
        for path in ("item", "note"):
            with self.subTest(path=path):
                url = f"https://www.xiaohongshu.com/{path}/{NOTE_ID}"
                self.assertEqual(parser.extract_note_id(url), NOTE_ID)

    def test_note_id_in_query(self):
        url = f"https://www.xiaohongshu.com/explore?note_id={NOTE_ID}&xsec_token=a"
        self.assertEqual(parser.extract_note_id(url), NOTE_ID)

    def test_bare_note_id(self):
        self.assertEqual(parser.extract_note_id(NOTE_ID), NOTE_ID)
        self.assertEqual(parser.extract_note_id(f"  {NOTE_ID}  "), NOTE_ID)

    def test_bare_note_id_cannot_be_normalized_to_url(self):
        """现状记录：纯 note_id 无法拼成可加载 URL（详见报告 P2-3）。"""
        self.assertEqual(parser.normalize_url(NOTE_ID), "")

    def test_surrounding_whitespace(self):
        self.assertEqual(parser.normalize_url(f"  \n\t{SHARE_URL}  "), SHARE_URL)
        self.assertEqual(parser.extract_note_id(f"  {SHARE_URL}\n"), NOTE_ID)

    def test_share_text_with_chinese(self):
        text = (
            "71 林小满发布了一篇小红书笔记，快来看吧！ 😆 标题在这里 😆 "
            f"http://xhslink.com/a/AbCdEf，复制本条信息，打开【小红书】App查看精彩内容！"
        )
        self.assertEqual(parser.extract_url(text), "http://xhslink.com/a/AbCdEf")

    def test_share_text_with_chinese_and_full_url(self):
        text = f"看看这篇笔记 {SHARE_URL} 复制打开小红书"
        self.assertEqual(parser.extract_url(text), SHARE_URL)
        self.assertEqual(parser.extract_note_id(text), NOTE_ID)

    def test_text_without_link(self):
        self.assertEqual(parser.extract_url("这里没有链接"), "")
        self.assertEqual(parser.normalize_url("   "), "")
        self.assertEqual(parser.normalize_url(None), "")  # type: ignore[arg-type]

    def test_non_xhs_link_rejected(self):
        url = parser.normalize_url("https://example.com/explore/abc")
        self.assertEqual(url, "https://example.com/explore/abc")
        self.assertFalse(parser.is_xhs_link(url))

    def test_scheme_relative_and_uppercase(self):
        self.assertEqual(
            parser.normalize_url(f"HTTPS://www.xiaohongshu.com/explore/{NOTE_ID}"),
            f"HTTPS://www.xiaohongshu.com/explore/{NOTE_ID}",
        )
        self.assertTrue(
            parser.is_xhs_link(f"https://www.xiaohongshu.com/explore/{NOTE_ID}")
        )

    def test_host_of(self):
        self.assertEqual(parser.host_of(SHARE_URL), "www.xiaohongshu.com")
        self.assertEqual(parser.host_of("https://user:pw@XHSLink.com/a"), "xhslink.com")
        self.assertEqual(parser.host_of(""), "")


# ---------------------------------------------------------------------------
# 2. imageList → 条目
# ---------------------------------------------------------------------------


class TestImageListExtraction(unittest.TestCase):
    """验收点 2：三种来源、! 后缀、HDR 前缀、跳过计数、去重。"""

    def test_file_id_normal(self):
        images, skipped = parser.build_images({"imageList": [{"fileId": FILE_ID}]})
        self.assertEqual(skipped, 0)
        self.assertEqual(len(images), 1)
        entry = images[0]
        self.assertEqual(entry.index, 0)
        self.assertEqual(entry.file_id, FILE_ID)
        self.assertEqual(entry.token, FILE_ID)
        self.assertEqual(
            entry.original_url,
            f"https://ci.xiaohongshu.com/{FILE_ID}?imageView2/2/format/png",
        )

    def test_empty_file_id_falls_back_to_url_default(self):
        note = {
            "imageList": [
                {
                    "fileId": "",
                    "urlDefault": (
                        "https://sns-webpic-qc.xhscdn.com/20240101/"
                        f"1234567890abcdef1234567890abcdef/{FILE_ID}"
                        "!nd_dft_wlteh_webp_6"
                    ),
                }
            ]
        }
        images, skipped = parser.build_images(note)
        self.assertEqual(skipped, 0)
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].file_id, FILE_ID)
        # CDN hash 目录不能被当成场景前缀
        self.assertEqual(images[0].token, FILE_ID)
        self.assertEqual(
            images[0].original_url,
            f"https://ci.xiaohongshu.com/{FILE_ID}?imageView2/2/format/png",
        )

    def test_bang_suffix_is_stripped(self):
        url = (
            "https://sns-webpic-qc.xhscdn.com/20240101/abcdefg/"
            f"{FILE_ID}!nd_dft_wlteh_webp_6"
        )
        self.assertEqual(parser.file_id_from_url(url), FILE_ID)
        self.assertNotIn("!", parser.file_id_from_url(url))

    def test_short_hash_directory_not_treated_as_scene_prefix(self):
        """规格里给的样例直链（hash 目录是 7 位 ``abcdefg``）。

        hash 目录不是场景目录，拼原图 URL 时必须只取纯 file_id，
        否则会拼出 ``https://ci.xiaohongshu.com/abcdefg/1040g...`` → 404。
        """
        url = (
            "https://sns-webpic-qc.xhscdn.com/20240101/abcdefg/"
            f"{FILE_ID}!nd_dft_wlteh_webp_6"
        )
        self.assertEqual(parser.file_id_from_url(url), FILE_ID)
        self.assertEqual(parser.token_from_url(url), FILE_ID)
        images, _ = parser.build_images({"imageList": [{"fileId": "", "urlDefault": url}]})
        self.assertEqual(images[0].token, FILE_ID)
        self.assertEqual(
            images[0].original_url,
            f"https://ci.xiaohongshu.com/{FILE_ID}?imageView2/2/format/png",
        )

    def test_info_list_as_third_source(self):
        note = {
            "imageList": [
                {
                    "fileId": "",
                    "infoList": [
                        {"url": f"https://sns-img-hw.xhscdn.com/{FILE_ID}.jpg"}
                    ],
                }
            ]
        }
        images, skipped = parser.build_images(note)
        self.assertEqual(skipped, 0)
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].file_id, FILE_ID)
        self.assertEqual(images[0].token, FILE_ID)

    def test_info_list_url_default_key(self):
        note = {
            "imageList": [
                {
                    "infoList": [
                        {"urlDefault": f"https://sns-img-hw.xhscdn.com/{FILE_ID}"}
                    ]
                }
            ]
        }
        images, _ = parser.build_images(note)
        self.assertEqual(images[0].file_id, FILE_ID)

    def test_hdr_file_id_keeps_scene_prefix(self):
        """HDR 图：token 保留前缀，file_id 是纯 id，两者都要在条目里。"""
        images, skipped = parser.build_images({"imageList": [{"fileId": HDR_TOKEN}]})
        self.assertEqual(skipped, 0)
        entry = images[0]
        self.assertEqual(entry.token, HDR_TOKEN)
        self.assertEqual(entry.file_id, "1040g3k0325abcdefghij")
        self.assertIn("notes_pre_post/", entry.original_url)
        # 兜底 URL 必须是纯 id 形态（主地址 404 时换它）
        self.assertEqual(
            entry.original_url_fallback,
            "https://ci.xiaohongshu.com/1040g3k0325abcdefghij"
            "?imageView2/2/format/png",
        )

    def test_hdr_prefix_recovered_from_cdn_url(self):
        url = (
            "https://sns-webpic-qc.xhscdn.com/20240101/"
            "1234567890abcdef1234567890abcdef/"
            "notes_pre_post/1040g3k0325abcdefghij!nd_dft_wlteh_jpg_3"
        )
        self.assertEqual(parser.file_id_from_url(url), "1040g3k0325abcdefghij")
        self.assertEqual(parser.token_from_url(url), HDR_TOKEN)
        images, _ = parser.build_images({"imageList": [{"urlDefault": url}]})
        self.assertEqual(images[0].token, HDR_TOKEN)
        self.assertEqual(images[0].file_id, "1040g3k0325abcdefghij")

    def test_all_sources_missing_is_skipped(self):
        note = {
            "imageList": [
                {"fileId": "", "urlDefault": "", "url": "", "infoList": []},
                {},
                None,
                "not-a-dict",
            ]
        }
        images, skipped = parser.build_images(note)
        self.assertEqual(images, [])
        self.assertEqual(skipped, 4)

    def test_duplicate_file_id_deduped(self):
        note = {"imageList": [{"fileId": FILE_ID}, {"fileId": FILE_ID}]}
        images, _ = parser.build_images(note)
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].index, 0)

    def test_indexes_are_contiguous_after_skip(self):
        note = {
            "imageList": [
                {},
                {"fileId": FILE_ID},
                {},
                {"fileId": OTHER_ID},
            ]
        }
        images, skipped = parser.build_images(note)
        self.assertEqual(skipped, 2)
        self.assertEqual([img.index for img in images], [0, 1])
        self.assertEqual([img.file_id for img in images], [FILE_ID, OTHER_ID])

    def test_non_mapping_note_and_missing_image_list(self):
        self.assertEqual(parser.build_images(None), ([], 0))  # type: ignore[arg-type]
        self.assertEqual(parser.build_images({"title": "x"}), ([], 0))

    def test_nested_image_field(self):
        note = {"imageList": [{"image": {"fileId": FILE_ID}}]}
        images, skipped = parser.build_images(note)
        self.assertEqual(skipped, 0)
        self.assertEqual(images[0].file_id, FILE_ID)

    def test_as_dict_exposes_only_frontend_fields(self):
        images, _ = parser.build_images({"imageList": [{"fileId": FILE_ID}]})
        data = images[0].as_dict()
        self.assertEqual(
            set(data), {"index", "file_id", "thumb_url", "fallback_thumb_url"}
        )
        json.dumps(data)  # 必须可序列化

    def test_pure_file_id_helper(self):
        self.assertEqual(parser.pure_file_id(HDR_TOKEN), "1040g3k0325abcdefghij")
        self.assertEqual(parser.pure_file_id(FILE_ID), FILE_ID)
        self.assertEqual(parser.pure_file_id(""), "")
        self.assertEqual(parser.pure_file_id("a/b/c!suffix"), "c")

    def test_file_id_from_url_variants(self):
        cases = {
            f"https://ci.xiaohongshu.com/{FILE_ID}": FILE_ID,
            f"https://sns-img-hw.xhscdn.com/{FILE_ID}.jpg": FILE_ID,
            f"https://sns-img-hw.xhscdn.com/{FILE_ID}.webp?x=1": FILE_ID,
            f"https://sns-img-hw.xhscdn.com/{FILE_ID}.jpeg#frag": FILE_ID,
            "https://ci.xiaohongshu.com/short": "",
            "": "",
            None: "",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(parser.file_id_from_url(url), expected)


# ---------------------------------------------------------------------------
# 3. 原图 URL 拼接
# ---------------------------------------------------------------------------


class TestUrlBuilding(unittest.TestCase):
    """验收点 3：{token} 原样填入模板，带 / 不带场景前缀都要对。"""

    def test_original_url_plain(self):
        self.assertEqual(
            parser.build_original_url(FILE_ID),
            f"https://ci.xiaohongshu.com/{FILE_ID}?imageView2/2/format/png",
        )

    def test_original_url_with_scene_prefix(self):
        self.assertEqual(
            parser.build_original_url(HDR_TOKEN),
            "https://ci.xiaohongshu.com/notes_pre_post/1040g3k0325abcdefghij"
            "?imageView2/2/format/png",
        )

    def test_original_url_empty(self):
        for value in ("", "   ", None):
            with self.subTest(value=value):
                self.assertEqual(parser.build_original_url(value), "")  # type: ignore[arg-type]

    def test_original_url_strips_whitespace(self):
        self.assertEqual(
            parser.build_original_url(f"  {FILE_ID}  "),
            f"https://ci.xiaohongshu.com/{FILE_ID}?imageView2/2/format/png",
        )

    def test_thumb_url(self):
        self.assertEqual(
            parser.build_thumb_url(FILE_ID),
            f"https://ci.xiaohongshu.com/{FILE_ID}?imageView2/2/w/400/format/jpg",
        )
        self.assertEqual(
            parser.build_thumb_url(FILE_ID, 800),
            f"https://ci.xiaohongshu.com/{FILE_ID}?imageView2/2/w/800/format/jpg",
        )
        # 非法宽度回落到默认 400
        self.assertIn("/w/400/", parser.build_thumb_url(FILE_ID, 0))
        self.assertEqual(parser.build_thumb_url(""), "")


# ---------------------------------------------------------------------------
# 4. extract_state_from_html
# ---------------------------------------------------------------------------


class TestStateFromHtml(unittest.TestCase):
    """验收点 4：SSR 内联 JSON 的括号配平（含字符串内括号 / 转义引号 / 截断）。"""

    def test_normal_html(self):
        html = (
            "<html><head><script>window.__INITIAL_STATE__="
            '{"note":{"noteDetailMap":{"abc":{"note":{"title":"t"}}}},"user":{}}'
            "</script><script>console.log(1)</script></head></html>"
        )
        state = json.loads(parser.extract_state_from_html(html))
        self.assertEqual(
            state["note"]["noteDetailMap"]["abc"]["note"]["title"], "t"
        )
        # 不能把后面的 script 吞进来
        self.assertEqual(state, {
            "note": {"noteDetailMap": {"abc": {"note": {"title": "t"}}}},
            "user": {},
        })

    def test_with_spaces_around_assignment(self):
        html = 'x<script>window.__INITIAL_STATE__   =   {"a":[1,2]};</script>'
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"a": [1, 2]})

    def test_braces_inside_json_string_do_not_break_balance(self):
        payload = '{"title":"标题{带}括号[也是]","nested":[1,{"y":2}],"tail":"}}"}'
        html = f"<script>window.__INITIAL_STATE__={payload}</script>"
        state = json.loads(parser.extract_state_from_html(html))
        self.assertEqual(state["title"], "标题{带}括号[也是]")
        self.assertEqual(state["nested"], [1, {"y": 2}])
        self.assertEqual(state["tail"], "}}")

    def test_escaped_quotes_inside_string(self):
        payload = '{"desc":"他说\\"你好\\"，然后走了","n":1}'
        html = f"<script>window.__INITIAL_STATE__={payload}</script>"
        state = json.loads(parser.extract_state_from_html(html))
        self.assertEqual(state["desc"], '他说"你好"，然后走了')

    def test_missing_marker_returns_empty(self):
        self.assertEqual(parser.extract_state_from_html("<html>hi</html>"), "")
        self.assertEqual(parser.extract_state_from_html(""), "")
        self.assertEqual(parser.extract_state_from_html(None), "")  # type: ignore[arg-type]

    def test_truncated_json_fails_gracefully(self):
        html = '<script>window.__INITIAL_STATE__={"note":{"a":1'
        self.assertEqual(parser.extract_state_from_html(html), "")
        # 交给上层时必须是可展示的错误，而不是抛异常
        result = parser.parse_note_state(parser.extract_state_from_html(html))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "no_state")

    def test_html_string_with_braces_before_assignment(self):
        html = (
            "<script>var css='a{b}';</script>"
            '<script>window.__INITIAL_STATE__={"k":"v"}</script>'
        )
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"k": "v"})


# ---------------------------------------------------------------------------
# 5. 文件名清洗
# ---------------------------------------------------------------------------


class TestFilenames(unittest.TestCase):
    """验收点 5：非法字符、换行、50 字截断、空标题回退、三位序号、.png。"""

    def test_all_invalid_chars_removed(self):
        cleaned = parser.sanitize_title('a\\b/c:d*e?f"g<h>i|j')
        self.assertEqual(cleaned, "abcdefghij")
        for char in parser.INVALID_FILENAME_CHARS:
            self.assertNotIn(char, cleaned)

    def test_newlines_and_tabs_collapsed(self):
        cleaned = parser.sanitize_title("第一行\n第二行\t第三行\r\n")
        self.assertEqual(cleaned, "第一行 第二行 第三行")
        self.assertNotIn("\n", cleaned)

    def test_control_chars_removed(self):
        self.assertEqual(parser.sanitize_title("标题\x00\x07好"), "标题好")

    def test_truncate_to_50_chars(self):
        self.assertEqual(len(parser.sanitize_title("字" * 80)), parser.TITLE_MAX_LEN)
        self.assertEqual(parser.sanitize_title("字" * 80), "字" * 50)

    def test_empty_title_falls_back_to_note_id(self):
        self.assertEqual(parser.sanitize_title("", NOTE_ID), NOTE_ID)
        self.assertEqual(parser.sanitize_title("   ", NOTE_ID), NOTE_ID)
        self.assertEqual(parser.sanitize_title(None, NOTE_ID), NOTE_ID)  # type: ignore[arg-type]

    def test_empty_title_and_empty_fallback(self):
        self.assertEqual(parser.sanitize_title("", ""), "xhs_note")

    def test_trailing_dots_and_spaces_stripped(self):
        self.assertEqual(parser.sanitize_title("标题...  "), "标题")

    def test_filename_three_digit_index_and_png(self):
        self.assertEqual(parser.make_filename("标题", 1, 10), "标题_001.png")
        self.assertEqual(parser.make_filename("标题", 9, 10), "标题_009.png")
        self.assertEqual(parser.make_filename("标题", 12, 20), "标题_012.png")
        self.assertEqual(parser.make_filename("标题", 100, 120), "标题_100.png")

    def test_filename_suffix_handling(self):
        self.assertEqual(parser.make_filename("标题", 1, suffix="jpg"), "标题_001.jpg")
        self.assertEqual(parser.make_filename("标题", 1, suffix=".jpeg"), "标题_001.jpeg")
        self.assertEqual(parser.make_filename("标题", 1, suffix=""), "标题_001.png")

    def test_filename_invalid_index_recovers(self):
        self.assertEqual(parser.make_filename("标题", 0), "标题_001.png")
        self.assertEqual(parser.make_filename("标题", -5), "标题_001.png")

    def test_filename_sanitizes_stem_again(self):
        self.assertEqual(parser.make_filename('a/b:c*?', 1), "abc_001.png")

    def test_full_title_still_safe(self):
        name = parser.make_filename("【" + "长标题" * 40 + "】", 3)
        self.assertTrue(name.endswith("_003.png"))
        self.assertLessEqual(len(name), parser.TITLE_MAX_LEN + len("_003.png"))


# ---------------------------------------------------------------------------
# 6. 视频笔记
# ---------------------------------------------------------------------------


class TestVideoNote(unittest.TestCase):
    """验收点 6：视频笔记只下封面，并给出 notice。"""

    @staticmethod
    def _state(note: dict) -> dict:
        return {"note": {"noteDetailMap": {NOTE_ID: {"note": note}}}}

    def test_video_with_cover_in_image_list(self):
        note = {
            "noteId": NOTE_ID,
            "title": "视频笔记",
            "type": "video",
            "imageList": [{"fileId": FILE_ID}],
            "video": {"media": {"stream": {}}},
        }
        result = parser.parse_note_state(self._state(note))
        self.assertTrue(result.ok, result.error)
        self.assertTrue(result.is_video)
        self.assertEqual(result.count, 1)
        self.assertEqual(result.notice, "视频笔记，仅下载封面")
        self.assertEqual(result.stem, "视频笔记")

    def test_video_flag_by_video_field_only(self):
        note = {
            "noteId": NOTE_ID,
            "title": "无 type 字段",
            "imageList": [{"fileId": FILE_ID}],
            "video": {"consumer": {"originVideoKey": "x"}},
        }
        result = parser.parse_note_state(self._state(note))
        self.assertTrue(result.ok)
        self.assertTrue(result.is_video)
        self.assertEqual(result.notice, "视频笔记，仅下载封面")

    def test_video_cover_without_image_list(self):
        """规格要求：无 imageList 但有封面 → 返回 1 张并标记视频。

        当前 parser 只从 imageList 取图，视频封面没有兜底通道（缺陷 P2-2）。
        """
        note = {
            "noteId": NOTE_ID,
            "title": "视频笔记",
            "type": "video",
            "video": {
                "image": {
                    "firstFrame": f"https://sns-img.xhscdn.com/{FILE_ID}.jpg",
                    "thumbnail": f"https://sns-img.xhscdn.com/{FILE_ID}.jpg",
                }
            },
        }
        result = parser.parse_note_state(self._state(note))
        self.assertTrue(result.ok, f"期望拿到封面，实际：{result.error}")
        self.assertEqual(result.count, 1)
        self.assertTrue(result.is_video)
        self.assertEqual(result.notice, "视频笔记，仅下载封面")


# ---------------------------------------------------------------------------
# 附：parse_note_state 整体行为
# ---------------------------------------------------------------------------


class TestParseNoteState(unittest.TestCase):
    """整链路：state 输入容错、错误码、标题回落、跳过计数、去重。"""

    @staticmethod
    def _note(**extra):
        note = {
            "noteId": NOTE_ID,
            "title": "一个标题",
            "imageList": [{"fileId": FILE_ID}],
        }
        note.update(extra)
        return {"note": {"noteDetailMap": {NOTE_ID: {"note": note}}}}

    def test_ok_from_dict(self):
        result = parser.parse_note_state(self._note())
        self.assertTrue(result.ok)
        self.assertEqual(result.note_id, NOTE_ID)
        self.assertEqual(result.title, "一个标题")
        self.assertEqual(result.stem, "一个标题")
        self.assertEqual(result.count, 1)
        self.assertFalse(result.is_video)
        self.assertEqual(result.notice, "")

    def test_ok_from_json_string(self):
        result = parser.parse_note_state(json.dumps(self._note(), ensure_ascii=False))
        self.assertTrue(result.ok)

    def test_ok_from_double_encoded_json(self):
        result = parser.parse_note_state(
            json.dumps(json.dumps(self._note(), ensure_ascii=False))
        )
        self.assertTrue(result.ok)

    def test_undefined_literal_normalized(self):
        raw = (
            '{"note":{"noteDetailMap":{"%s":{"note":{"noteId":"%s",'
            '"title":"t","imageList":[{"fileId":"%s","x":undefined}]}}}},'
            '"user":undefined}' % (NOTE_ID, NOTE_ID, FILE_ID)
        )
        result = parser.parse_note_state(raw)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.count, 1)

    def test_bad_json(self):
        for raw in ("{not json", "}{", "[1,2]"):
            with self.subTest(raw=raw):
                result = parser.parse_note_state(raw)
                self.assertFalse(result.ok)
                self.assertIn(result.error_code, ("bad_json", "no_state"))
                self.assertTrue(result.error)

    def test_no_state(self):
        for raw in ("", "   ", None, "null", "{}"):
            with self.subTest(raw=raw):
                result = parser.parse_note_state(raw)
                self.assertFalse(result.ok)
                self.assertEqual(result.error_code, "no_state")

    def test_note_missing_marker(self):
        state = {
            "note": {"noteDetailMap": {}},
            "errorMsg": "当前笔记暂时无法浏览",
        }
        result = parser.parse_note_state(state)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "note_missing")
        self.assertIn("笔记不存在", result.error)

    def test_login_required_when_user_logged_out(self):
        state = {"note": {"noteDetailMap": {}}, "user": {"loggedIn": False}}
        result = parser.parse_note_state(state)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "login_required")

    def test_login_required_from_hint_text(self):
        state = {"note": {"noteDetailMap": {}}, "toast": "请先登录"}
        result = parser.parse_note_state(state)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "login_required")

    def test_title_falls_back_to_desc(self):
        note = {
            "noteId": NOTE_ID,
            "desc": "正文当标题",
            "imageList": [{"fileId": FILE_ID}],
        }
        result = parser.parse_note_state(
            {"note": {"noteDetailMap": {NOTE_ID: {"note": note}}}}
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.title, "正文当标题")
        self.assertEqual(result.stem, "正文当标题")

    def test_title_empty_uses_note_id_for_stem(self):
        note = {"noteId": NOTE_ID, "imageList": [{"fileId": FILE_ID}]}
        result = parser.parse_note_state(
            {"note": {"noteDetailMap": {NOTE_ID: {"note": note}}}}
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.stem, NOTE_ID)

    def test_image_note_without_images(self):
        note = {"noteId": NOTE_ID, "title": "纯文字", "imageList": []}
        result = parser.parse_note_state(
            {"note": {"noteDetailMap": {NOTE_ID: {"note": note}}}}
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "no_image")
        self.assertFalse(result.is_video)

    def test_skipped_count_surfaces(self):
        note = {
            "noteId": NOTE_ID,
            "title": "t",
            "imageList": [{}, {"fileId": FILE_ID}, {"fileId": ""}],
        }
        result = parser.parse_note_state(
            {"note": {"noteDetailMap": {NOTE_ID: {"note": note}}}}
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.count, 1)
        self.assertEqual(result.skipped, 2)

    def test_note_id_hint_prefers_matching_entry(self):
        state = {
            "note": {
                "noteDetailMap": {
                    "aaaaaaaaaaaaaaaaaaaaaaaa": {
                        "note": {"noteId": "aaaaaaaaaaaaaaaaaaaaaaaa", "title": "错的"}
                    },
                    NOTE_ID: {"note": {"noteId": NOTE_ID, "title": "对的",
                                       "imageList": [{"fileId": FILE_ID}]}},
                }
            }
        }
        result = parser.parse_note_state(state, NOTE_ID)
        self.assertTrue(result.ok)
        self.assertEqual(result.title, "对的")

    def test_as_dict_shape(self):
        data = parser.parse_note_state(self._note()).as_dict()
        for key in (
            "ok", "error", "code", "note_id", "title", "stem",
            "count", "skipped", "is_video", "notice", "images",
        ):
            self.assertIn(key, data)
        json.dumps(data, ensure_ascii=False)


class TestMiscHelpers(unittest.TestCase):
    """登录墙识别 / 404 页 URL 解析 / JS 字面量清洗。"""

    def test_detect_login_wall(self):
        self.assertTrue(parser.detect_login_wall("页面提示：请先登录"))
        self.assertFalse(parser.detect_login_wall("正常内容"))
        self.assertFalse(parser.detect_login_wall(""))

    def test_describe_page_url_error(self):
        self.assertEqual(parser.describe_page_url_error("https://www.xiaohongshu.com/explore/x"), "")
        msg = parser.describe_page_url_error(
            "https://www.xiaohongshu.com/404?error_code=-510001"
            "&error_msg=%E7%AC%94%E8%AE%B0%E5%B7%B2%E5%88%A0%E9%99%A4"
        )
        self.assertIn("笔记已删除", msg)
        self.assertEqual(
            parser.describe_page_url_error("https://www.xiaohongshu.com/404?x=1"),
            "笔记无法查看（笔记不存在、已删除，或需要登录后查看）。",
        )

    def test_sanitize_js_literals(self):
        self.assertEqual(
            json.loads(parser.sanitize_js_literals('{"a": undefined, "b": [undefined]}')),
            {"a": None, "b": [None]},
        )
        # 字符串里的 undefined 不能动
        self.assertEqual(
            parser.sanitize_js_literals('{"t":"a undefined b"}'),
            '{"t":"a undefined b"}',
        )
        self.assertEqual(parser.sanitize_js_literals(None), "")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 第二轮回归：修复项 + 兜底对称性的副作用
# ---------------------------------------------------------------------------


class TestPrimaryUrlAlwaysClean(unittest.TestCase):
    """P2-1 修复回归：主地址必须始终干净，噪音目录只允许出现在 fallback。"""

    NOISE = "abcdefg"

    def _entry(self, item):
        images, skipped = parser.build_images({"imageList": [item]})
        self.assertEqual(skipped, 0)
        self.assertEqual(len(images), 1)
        return images[0]

    def _assert_primary_clean(self, entry):
        # primary 只允许两种形态：纯 id，或白名单场景前缀 + 纯 id
        parts = entry.token.split("/")
        self.assertLessEqual(len(parts), 2, f"primary token 带多层目录：{entry.token}")
        if len(parts) == 2:
            self.assertIn(parts[0], parser.SCENE_PREFIXES)
        self.assertEqual(entry.file_id, parts[-1])
        self.assertEqual(
            entry.original_url,
            f"https://ci.xiaohongshu.com/{entry.token}?imageView2/2/format/png",
        )

    def test_pure_file_id(self):
        entry = self._entry({"fileId": FILE_ID})
        self._assert_primary_clean(entry)
        self.assertEqual(entry.token, FILE_ID)
        self.assertEqual(entry.original_url_fallback, "")

    def test_notes_pre_post_prefix(self):
        entry = self._entry({"fileId": HDR_TOKEN})
        self._assert_primary_clean(entry)
        self.assertIn("notes_pre_post/", entry.original_url)
        # 主地址带前缀 → 兜底换纯 id
        self.assertIn("/1040g3k0325abcdefghij?", entry.original_url_fallback)
        self.assertNotIn("notes_pre_post", entry.original_url_fallback)

    def test_spectrum_prefix(self):
        entry = self._entry({"fileId": f"spectrum/{FILE_ID}"})
        self._assert_primary_clean(entry)
        self.assertEqual(entry.token, f"spectrum/{FILE_ID}")
        self.assertEqual(
            entry.original_url_fallback,
            f"https://ci.xiaohongshu.com/{FILE_ID}?imageView2/2/format/png",
        )

    def test_notes_uhdr_prefix(self):
        entry = self._entry({"fileId": f"notes_uhdr/{FILE_ID}"})
        self._assert_primary_clean(entry)
        self.assertEqual(entry.token, f"notes_uhdr/{FILE_ID}")

    def test_noise_directory_in_url_default(self):
        url = (
            "https://sns-webpic-qc.xhscdn.com/20240101/"
            f"{self.NOISE}/{FILE_ID}!nd_dft_wlteh_webp_6"
        )
        entry = self._entry({"fileId": "", "urlDefault": url})
        self._assert_primary_clean(entry)
        self.assertEqual(entry.token, FILE_ID)
        # 注意：FILE_ID 自身含 "abcdefg" 子串，必须按目录段断言
        self.assertNotIn(f"/{self.NOISE}/", entry.original_url)
        # 已知取舍：噪音只允许出现在 fallback，且必须与 primary 不同
        self.assertIn(f"/{self.NOISE}/", entry.original_url_fallback)
        self.assertNotEqual(entry.original_url, entry.original_url_fallback)

    def test_hash_directory_in_url_default(self):
        url = (
            "https://sns-webpic-qc.xhscdn.com/20240101/"
            f"1234567890abcdef1234567890abcdef/{FILE_ID}"
        )
        entry = self._entry({"fileId": "", "urlDefault": url})
        self._assert_primary_clean(entry)
        self.assertNotIn("1234567890abcdef", entry.original_url)

    def test_unknown_scene_prefix_primary_pure_fallback_prefixed(self):
        entry = self._entry({"fileId": f"brand_new_scene/{FILE_ID}"})
        self._assert_primary_clean(entry)
        self.assertEqual(entry.token, FILE_ID)
        self.assertIn(f"brand_new_scene/{FILE_ID}", entry.original_url_fallback)

    def test_scene_prefix_recovered_from_cdn_url(self):
        url = (
            "https://sns-webpic-qc.xhscdn.com/20240101/"
            f"1234567890abcdef1234567890abcdef/notes_pre_post/{FILE_ID}"
            "!nd_dft_wlteh_jpg_3"
        )
        entry = self._entry({"urlDefault": url})
        self._assert_primary_clean(entry)
        self.assertEqual(entry.token, f"notes_pre_post/{FILE_ID}")


class TestNormalizeInput(unittest.TestCase):
    """P2-3 修复回归：纯 note_id 补全，且不能把畸形输入误判成 id。"""

    def test_bare_id_becomes_explore_url(self):
        self.assertEqual(
            parser.normalize_input(NOTE_ID),
            f"https://www.xiaohongshu.com/explore/{NOTE_ID}",
        )

    def test_bare_id_with_surrounding_spaces(self):
        self.assertEqual(
            parser.normalize_input(f"  {NOTE_ID}\n"),
            f"https://www.xiaohongshu.com/explore/{NOTE_ID}",
        )

    def test_uppercase_hex_id_accepted(self):
        upper = NOTE_ID.upper()
        self.assertEqual(
            parser.normalize_input(upper),
            f"https://www.xiaohongshu.com/explore/{upper}",
        )

    def test_wrong_lengths_rejected(self):
        for candidate in (NOTE_ID[:-1], NOTE_ID + "a"):
            with self.subTest(len=len(candidate)):
                self.assertEqual(parser.normalize_input(candidate), "")

    def test_id_embedded_in_chinese_rejected(self):
        self.assertEqual(parser.normalize_input(f"笔记 {NOTE_ID} 看一下"), "")

    def test_garbage_rejected_without_exception(self):
        for value in (
            "", "   ", "这里没有链接", "javascript:alert(1)", "null", "None",
            None, 123, [], {"a": 1},
        ):
            with self.subTest(value=value):
                self.assertEqual(parser.normalize_input(value), "")  # type: ignore[arg-type]

    def test_url_forms_still_work(self):
        self.assertEqual(parser.normalize_input(SHARE_URL), SHARE_URL)
        self.assertEqual(
            parser.normalize_input("http://xhslink.com/a/AbCdEf"),
            "http://xhslink.com/a/AbCdEf",
        )
        self.assertEqual(parser.normalize_input(f"看这个 {SHARE_URL} 快"), SHARE_URL)

    def test_normalize_url_semantics_unchanged(self):
        """normalize_url 不接受纯 id，这是保留行为（normalize_input 才是入口）。"""
        self.assertEqual(parser.normalize_url(NOTE_ID), "")


class TestVideoCoverSources(unittest.TestCase):
    """P2-2 修复回归：三种封面来源 + 全缺失报错。"""

    @staticmethod
    def _parse(note: dict):
        note = {"noteId": NOTE_ID, "title": "v", "type": "video", **note}
        return parser.parse_note_state(
            {"note": {"noteDetailMap": {NOTE_ID: {"note": note}}}}
        )

    def _assert_cover(self, result, expected_url=None):
        self.assertTrue(result.ok, result.error)
        self.assertTrue(result.is_video)
        self.assertEqual(result.count, 1)
        self.assertEqual(result.notice, "视频笔记，仅下载封面")
        if expected_url:
            self.assertEqual(result.images[0].original_url, expected_url)

    def test_first_frame_only(self):
        result = self._parse(
            {"video": {"image": {"firstFrame": f"https://sns-img.xhscdn.com/{FILE_ID}.jpg"}}}
        )
        self._assert_cover(
            result, f"https://ci.xiaohongshu.com/{FILE_ID}?imageView2/2/format/png"
        )

    def test_thumbnail_only(self):
        result = self._parse(
            {"video": {"image": {"thumbnail": f"https://sns-img.xhscdn.com/{FILE_ID}.jpg"}}}
        )
        self._assert_cover(result)
        self.assertEqual(result.images[0].file_id, FILE_ID)

    def test_origin_video_key_with_spectrum_prefix(self):
        result = self._parse(
            {"video": {"consumer": {"originVideoKey": f"spectrum/{FILE_ID}"}}}
        )
        self._assert_cover(
            result,
            f"https://ci.xiaohongshu.com/spectrum/{FILE_ID}?imageView2/2/format/png",
        )
        self.assertEqual(result.images[0].token, f"spectrum/{FILE_ID}")

    def test_origin_video_key_plain_id(self):
        result = self._parse({"video": {"consumer": {"originVideoKey": FILE_ID}}})
        self._assert_cover(
            result, f"https://ci.xiaohongshu.com/{FILE_ID}?imageView2/2/format/png"
        )

    def test_first_frame_wins_over_thumbnail(self):
        result = self._parse(
            {
                "video": {
                    "image": {
                        "firstFrame": f"https://sns-img.xhscdn.com/{FILE_ID}.jpg",
                        "thumbnail": f"https://sns-img.xhscdn.com/{OTHER_ID}.jpg",
                    }
                }
            }
        )
        self._assert_cover(result)
        self.assertEqual(result.images[0].file_id, FILE_ID)

    def test_protocol_relative_cover(self):
        result = self._parse(
            {"video": {"image": {"firstFrame": f"//sns-img.xhscdn.com/{FILE_ID}.jpg"}}}
        )
        self._assert_cover(result)
        self.assertEqual(result.images[0].file_id, FILE_ID)

    def test_cover_without_token_still_downloadable(self):
        """反推不出 file_id 时，直接把封面 URL 当原图地址（不应报错）。"""
        cover = "https://example.com/cover?id=1"
        result = self._parse({"video": {"image": {"firstFrame": cover}}})
        self._assert_cover(result, cover)
        self.assertEqual(result.images[0].file_id, "")
        self.assertEqual(result.images[0].fallback_thumb_url, cover)

    def test_no_cover_at_all(self):
        result = self._parse({"video": {"image": {}, "consumer": {}}})
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "no_image")
        self.assertIn("封面", result.error)

    def test_image_list_still_wins_when_present(self):
        result = self._parse(
            {
                "imageList": [{"fileId": FILE_ID}],
                "video": {"image": {"firstFrame": f"https://sns-img.xhscdn.com/{OTHER_ID}.jpg"}},
            }
        )
        self._assert_cover(result)
        self.assertEqual(result.images[0].file_id, FILE_ID)


class TestStateScanning(unittest.TestCase):
    """P3-5 修复回归：多处赋值点扫描，空 state 跳过，且必须终止。"""

    def test_placeholder_then_real_state(self):
        html = (
            "<script>window.__INITIAL_STATE__=window.__INITIAL_STATE__||{};</script>"
            '<script>window.__INITIAL_STATE__={"note":{"noteDetailMap":{}}};</script>'
        )
        self.assertEqual(
            json.loads(parser.extract_state_from_html(html)),
            {"note": {"noteDetailMap": {}}},
        )

    def test_truncated_then_real_state(self):
        html = (
            '<script>window.__INITIAL_STATE__={"a":1</script>'
            '<script>window.__INITIAL_STATE__={"b":2};</script>'
        )
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"b": 2})

    def test_null_then_real_state(self):
        html = (
            "<script>window.__INITIAL_STATE__=null;</script>"
            '<script>window.__INITIAL_STATE__={"a":1};</script>'
        )
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"a": 1})

    def test_only_empty_states_returns_empty(self):
        for html in (
            "<script>window.__INITIAL_STATE__={}</script>",
            "<script>window.__INITIAL_STATE__=null;</script>",
        ):
            with self.subTest(html=html):
                self.assertEqual(parser.extract_state_from_html(html), "")
                self.assertEqual(
                    parser.parse_note_state(parser.extract_state_from_html(html)).error_code,
                    "no_state",
                )

    def test_unrelated_json_variable_not_picked(self):
        html = (
            "<script>window.__INITIAL_STATE__={}</script>"
            '<script>var cfg={"api":"/x","ver":2};</script>'
        )
        self.assertEqual(parser.extract_state_from_html(html), "")

    def test_many_empty_assignments_terminate_fast(self):
        import time

        html = "<script>window.__INITIAL_STATE__={}</script>" * 500
        started = time.monotonic()
        self.assertEqual(parser.extract_state_from_html(html), "")
        self.assertLess(time.monotonic() - started, 2.0, "扫描空 state 疑似未推进/死循环")


class TestFrontendBackendWiring(unittest.TestCase):
    """静态接线检查：前端只许调用后端真实存在的方法，attach 已私有化。"""

    @staticmethod
    def _read(*parts: str) -> str:
        import pathlib

        root = pathlib.Path(__file__).resolve().parent.parent
        return root.joinpath(*parts).read_text(encoding="utf-8")

    def test_frontend_calls_exist_on_api(self):
        import re

        api_src = self._read("api.py")
        js_src = self._read("ui", "app.js")
        # XhsApi 的公开方法（def 名不以 _ 结尾的除外）
        public = set(
            re.findall(r"^    def ([a-zA-Z][a-zA-Z0-9_]*)\(self", api_src, re.M)
        )
        public.discard("attach")  # 已改名 _attach，不应存在
        calls = set(re.findall(r"\bapi\.([a-zA-Z_][a-zA-Z0-9_]*)\((?!=)", js_src))
        missing = calls - public
        self.assertFalse(missing, f"前端调用了不存在的 js_api 方法：{sorted(missing)}")

    def test_attach_is_private_and_used_by_main(self):
        api_src = self._read("api.py")
        main_src = self._read("main.py")
        js_src = self._read("ui", "app.js")
        self.assertIn("def _attach(", api_src)
        self.assertNotIn("def attach(", api_src)
        self.assertIn("_attach(window)", main_src)
        self.assertNotIn("api.attach", js_src)

    def test_frontend_callbacks_cover_all_backend_pushes(self):
        import re

        api_src = self._read("api.py")
        js_src = self._read("ui", "app.js")
        pushed = set(re.findall(r"window\.__xhs\.([a-zA-Z_][a-zA-Z0-9_]*)\(", api_src))
        defined = set(
            re.findall(r"^  function ([a-zA-Z_][a-zA-Z0-9_]*)\(", js_src, re.M)
        )
        self.assertTrue(pushed, "未在 api.py 中找到任何 __xhs 推送")
        self.assertFalse(pushed - defined, f"后端推送了前端未定义的回调：{pushed - defined}")


# ---------------------------------------------------------------------------
# 8. 改版防御性兼容（2026-12 外部依赖改版：只验证纯函数分支，不编造线上事实）
# ---------------------------------------------------------------------------


class TestCollectorJsCompatibility(unittest.TestCase):
    """采集窗口 _GRAB_FN 的改版兜底是否与 Python 侧对齐（静态可验证）。"""

    @staticmethod
    def _grab_fn_source():
        import pathlib

        root = pathlib.Path(__file__).resolve().parent.parent
        source = (root / "api.py").read_text(encoding="utf-8")
        start = source.index("_GRAB_FN = r\"\"\"") + len('_GRAB_FN = r"""')
        end = source.index('"""', start)
        return source[start:end]

    def test_candidate_var_names_present(self):
        js = self._grab_fn_source()
        for name in ("__INITIAL_STATE__", "__INITIALSTATE__", "__XHS_INITIAL_STATE__"):
            self.assertIn(name, js)

    def test_json_parse_and_json_script_branches_present(self):
        js = self._grab_fn_source()
        self.assertIn("JSON.parse", js)
        self.assertIn("application/json", js)

    def test_a1_shell_validation_present(self):
        """A1 抓到 SSR JSON 后必须用 stateHasNote 校验，空壳不提前 return。"""
        js = self._grab_fn_source()
        self.assertIn("function stateHasNote(", js)
        self.assertIn("function noteMapHasData(", js)
        self.assertIn("if (stateHasNote(parsed))", js)
        self.assertIn("shell-only", js)

    def test_a2_runtime_multipath_present(self):
        """A2 必须支持 Pinia / 运行时全局，并裁剪循环引用。"""
        js = self._grab_fn_source()
        for token in (
            "function runtimeNoteJson(", "function digForNote(", "function prune(",
            "$pinia", "__PINIA__", "instanceof Map", "runtime-state",
        ):
            self.assertIn(token, js)


class TestStateAssignmentVariants(unittest.TestCase):
    """state 注入形态：前缀 / 变量名 / 包裹方式 / script type 变化。"""

    def test_global_this_prefix(self):
        html = f'<script>globalThis.__INITIAL_STATE__={{"a":1}};</script>'
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"a": 1})

    def test_bare_variable_name(self):
        html = '<script>__INITIAL_STATE__={"a":2};</script>'
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"a": 2})

    def test_renamed_variable(self):
        html = '<script>window.__INITIALSTATE__={"a":3};</script>'
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"a": 3})

    def test_json_parse_wrapped(self):
        # JSON.parse("...") 里的 JSON 带转义双引号
        inner = json.dumps({"note": {"noteDetailMap": {}}})
        js_string = json.dumps(inner)  # 再加一层引号并转义
        html = f'<script>window.__INITIAL_STATE__=JSON.parse({js_string});</script>'
        self.assertEqual(
            json.loads(parser.extract_state_from_html(html)),
            {"note": {"noteDetailMap": {}}},
        )

    def test_json_script_tag_with_note_data(self):
        payload = json.dumps({"note": {"noteDetailMap": {"x": {"note": {"title": "t"}}}}})
        html = (
            '<script type="application/json" id="__INITIAL_STATE__">'
            + payload
            + "</script>"
        )
        self.assertEqual(
            json.loads(parser.extract_state_from_html(html))["note"]["noteDetailMap"]["x"]["note"]["title"],
            "t",
        )

    def test_json_script_tag_empty_skipped(self):
        html = (
            '<script type="application/json" id="__INITIAL_STATE__">{}</script>'
            '<script type="application/json" data-x="__INITIAL_STATE__">{"a":9}</script>'
        )
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"a": 9})

    def test_unrelated_variable_still_ignored(self):
        html = '<script>window.__OTHER__={"a":1};</script>'
        self.assertEqual(parser.extract_state_from_html(html), "")


class TestFindNoteStructureVariants(unittest.TestCase):
    """note 定位：包裹层改名 / 无包裹 / detail_map 改名 / 顶层直挂。"""

    def _note(self):
        return {"noteId": NOTE_ID, "title": "t", "imageList": [{"fileId": FILE_ID}]}

    def test_wrapper_field_renamed(self):
        state = {"note": {"noteDetailMap": {NOTE_ID: {"noteDetail": self._note()}}}}
        note, resolved = parser.find_note(state, NOTE_ID)
        self.assertEqual(resolved, NOTE_ID)
        self.assertEqual(note["title"], "t")

    def test_entry_is_note_without_wrapper(self):
        state = {"note": {"noteDetailMap": {NOTE_ID: self._note()}}}
        note, resolved = parser.find_note(state, NOTE_ID)
        self.assertEqual(resolved, NOTE_ID)
        self.assertIn("imageList", note)

    def test_detail_map_renamed_to_note_map(self):
        state = {"note": {"noteMap": {NOTE_ID: {"note": self._note()}}}}
        note, resolved = parser.find_note(state, NOTE_ID)
        self.assertEqual(resolved, NOTE_ID)
        self.assertEqual(note["title"], "t")

    def test_detail_map_as_list(self):
        state = {"note": {"noteDetailList": [{"note": self._note()}]}}
        note, resolved = parser.find_note(state, NOTE_ID)
        self.assertEqual(resolved, NOTE_ID)
        self.assertEqual(note["title"], "t")

    def test_note_root_directly_holds_note(self):
        state = {"note": self._note()}
        note, resolved = parser.find_note(state, NOTE_ID)
        self.assertEqual(note["title"], "t")
        self.assertEqual(resolved, NOTE_ID)

    def test_parse_note_state_with_variant_structure(self):
        state = {"note": {"noteMap": {NOTE_ID: {"noteDetail": self._note()}}}}
        result = parser.parse_note_state(state, NOTE_ID)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.count, 1)


class TestImageListStructureVariants(unittest.TestCase):
    """图片提取：列表改名 / 浅层嵌套 / fileId 与 url 字段改名。"""

    def test_image_list_renamed_to_images(self):
        note = {"noteId": NOTE_ID, "images": [{"fileId": FILE_ID}]}
        images, skipped = parser.build_images(note)
        self.assertEqual(len(images), 1)
        self.assertEqual(skipped, 0)
        self.assertEqual(images[0].file_id, FILE_ID)

    def test_image_list_nested_in_image_wrapper(self):
        note = {"noteId": NOTE_ID, "image": {"imageList": [{"fileId": FILE_ID}]}}
        images, _ = parser.build_images(note)
        self.assertEqual(len(images), 1)

    def test_file_id_field_renamed(self):
        note = {"imageList": [{"imageId": FILE_ID}]}
        images, _ = parser.build_images(note)
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].file_id, FILE_ID)

    def test_url_field_renamed_to_url_master(self):
        from urllib.parse import quote

        url = (
            "https://sns-webpic-qc.xhscdn.com/20260101/abcdefg/"
            + FILE_ID
            + "!nd_dft_wlteh_webp_6"
        )
        note = {"imageList": [{"urlMaster": url}]}
        images, _ = parser.build_images(note)
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].file_id, FILE_ID)

    def test_new_file_id_field_in_info_list_subitem(self):
        note = {"imageList": [{"specs": [{"fileId": FILE_ID}]}]}
        images, _ = parser.build_images(note)
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].file_id, FILE_ID)

    def test_scene_prefix_preserved_on_new_field(self):
        note = {"imageList": [{"imageId": HDR_TOKEN}]}
        images, _ = parser.build_images(note)
        self.assertEqual(len(images), 1)
        self.assertIn("notes_pre_post/", images[0].original_url)
        self.assertEqual(images[0].file_id, HDR_TOKEN.split("/", 1)[1])


# ---------------------------------------------------------------------------
# 9. QA 独立回归边界（严过关 / Yan）：验证重写逻辑不会误判、不吞后续 JS
# ---------------------------------------------------------------------------


class TestQAExtractStateEdges(unittest.TestCase):
    """extract_state_from_html 重写后的边界：转义引号 / 换行 / 多赋值点 / 前缀。"""

    def test_escaped_quotes_no_swallow_following_js(self):
        html = (
            r'<script>window.__INITIAL_STATE__={"note":{"title":"he said \"hi\""}};'
            r" var later={\"x\":9};</script>"
        )
        self.assertEqual(
            json.loads(parser.extract_state_from_html(html))["note"]["title"],
            'he said "hi"',
        )

    def test_json_parse_with_newline_in_literal(self):
        inner = '{"a":1,\n"b":2}'
        js_string = json.dumps(inner)
        html = f"<script>window.__INITIAL_STATE__=JSON.parse({js_string});</script>"
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"a": 1, "b": 2})

    def test_empty_json_parse_then_real_state(self):
        html = (
            '<script>window.__INITIAL_STATE__=JSON.parse("{}");</script>'
            '<script>window.__INITIAL_STATE__={"real":1};</script>'
        )
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"real": 1})

    def test_lookbehind_rejects_unrelated_object_property(self):
        html = (
            '<script>foo.__INITIAL_STATE__={"evil":1};'
            ' window.__INITIAL_STATE__={"good":2};</script>'
        )
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"good": 2})

    def test_self_prefix(self):
        html = '<script>self.__INITIAL_STATE__={"a":5};</script>'
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"a": 5})

    def test_single_quote_json_parse(self):
        inner = json.dumps({"note": {"title": "SQ"}})
        sq = "'" + inner.replace('"', '\\"') + "'"
        html = f"<script>window.__INITIAL_STATE__=JSON.parse({sq});</script>"
        self.assertEqual(
            json.loads(parser.extract_state_from_html(html))["note"]["title"], "SQ"
        )

    def test_two_nonempty_assignments_take_first(self):
        html = (
            '<script>window.__INITIAL_STATE__={"first":1};</script>'
            '<script>window.__INITIAL_STATE__={"second":2};</script>'
        )
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"first": 1})

    def test_escaped_script_close_tag_inside_string(self):
        inner = json.dumps({"desc": "a</script>b", "note": {"title": "T"}}).replace(
            "</script>", "<\\/script>"
        )
        html = f"<script>window.__INITIAL_STATE__={inner}; var z=1;</script>"
        self.assertEqual(json.loads(parser.extract_state_from_html(html))["desc"], "a</script>b")

    def test_xhs_renamed_variable(self):
        html = '<script>window.__XHS_INITIAL_STATE__={"a":7};</script>'
        self.assertEqual(json.loads(parser.extract_state_from_html(html)), {"a": 7})


class TestQAFindNoteEdges(unittest.TestCase):
    """find_note 重写后：多 note 精确命中 / 旧结构优先 / 命中非 note 回落。"""

    def _note(self, tid, title):
        return {"noteId": tid, "title": title, "imageList": [{"fileId": FILE_ID}]}

    def test_hint_precise_among_many_notes(self):
        state = {"note": {"noteDetailMap": {
            "aaaa": {"note": self._note("aaaa", "A")},
            "bbbb": {"note": self._note("bbbb", "B")},
        }}}
        note, resolved = parser.find_note(state, "bbbb")
        self.assertEqual(resolved, "bbbb")
        self.assertEqual(note["title"], "B")

    def test_old_wrapper_note_takes_priority(self):
        state = {"note": {"noteDetailMap": {"x": {
            "note": {"noteId": "x", "title": "wrapped"},
            "data": {"noteId": "x", "title": "datawrap"},
        }}}}
        note, _ = parser.find_note(state, "x")
        self.assertEqual(note["title"], "wrapped")

    def test_hint_hits_non_note_then_falls_through(self):
        state = {"note": {"noteDetailMap": {
            "hint": {"errorMsg": "gone"},
            "other": {"note": self._note("other", "OK")},
        }}}
        note, resolved = parser.find_note(state, "hint")
        self.assertEqual(resolved, "other")
        self.assertEqual(note["title"], "OK")


class TestQATokenExtractionEdges(unittest.TestCase):
    """候选字段不会误把非图片字段当图片；HDR 前缀保留；CDN 噪音丢弃。"""

    def test_non_string_fields_ignored(self):
        item = {"fileId": 12345, "urlDefault": 999, "infoList": "not-a-list", "images": {"a": 1}}
        self.assertEqual(parser._token_from_item(item), "")

    def test_hdr_scene_prefix_kept(self):
        token = "notes_pre_post/1040g3k0325abcdefgh"
        self.assertEqual(parser._token_from_item({"fileId": token}, whitelist=True), token)

    def test_short_hash_dir_not_treated_as_scene(self):
        self.assertEqual(
            parser._token_from_item({"fileId": "abcdefg/1040g2sg31xxxxxxxx"}, whitelist=True),
            "1040g2sg31xxxxxxxx",
        )

    def test_cdn_date_and_hash_dirs_dropped(self):
        url = "https://sns-webpic-qc.xhscdn.com/20240101/abcdefg/1040g2sg31yyyyyyyy!nd_dft"
        self.assertEqual(parser._token_from_item({"urlDefault": url}, whitelist=True),
                         "1040g2sg31yyyyyyyy")

    def test_scene_prefix_inside_url_kept(self):
        url = "https://sns-webpic-qc.xhscdn.com/20240101/hash/notes_uhdr/1040g3k03zzzzzzzz!nd"
        self.assertEqual(parser._token_from_item({"urlDefault": url}, whitelist=True),
                         "notes_uhdr/1040g3k03zzzzzzzz")

    def test_shallow_wrapper_candidate_key(self):
        note = {"imageGroup": {"imageListV2": [{"fileId": FILE_ID}]}}
        self.assertEqual(len(parser._find_image_list(note)), 1)

    def test_string_list_yields_no_image_entry(self):
        images, skipped = parser.build_images({"images": ["plain-string", 12345]})
        self.assertEqual(images, [])
        self.assertEqual(skipped, 2)


class TestEmptyShellDetection(unittest.TestCase):
    """2026-12 实测：SSR __INITIAL_STATE__ 只剩 global/user/feed 空壳，无 note 键。

    A1 必须识别空壳并让位给运行时 state；parsers 层的 state_has_note_data
    是这套判定的可单测镜像。
    """

    def test_real_shape_shell_has_no_note(self):
        # 复刻真实样本：顶层 19 个 store，user.loggedIn=false，完全没有 note 键
        shell = {
            "global": {"appSettings": {"notificationInterval": 30}},
            "user": {"loggedIn": False, "userInfo": {}},
            "feed": {"feeds": [], "currentChannel": "homefeed_recommend"},
            "login": {},
        }
        self.assertFalse(parser.state_has_note_data(shell))
        self.assertFalse(parser.state_has_note_data(json.dumps(shell)))
        # 空壳不该被当成"有效笔记"返回
        note, resolved = parser.find_note(shell, NOTE_ID)
        self.assertIsNone(note)

    def test_empty_note_detail_map_is_shell(self):
        shell = {"note": {"noteDetailMap": {}}}
        self.assertFalse(parser.state_has_note_data(shell))

    def test_shell_with_logged_out_still_no_note(self):
        shell = {"note": {"noteDetailMap": {}}, "user": {"loggedIn": False}}
        self.assertFalse(parser.state_has_note_data(shell))

    def test_state_with_note_detected(self):
        state = {
            "note": {"noteDetailMap": {
                NOTE_ID: {"note": {"noteId": NOTE_ID, "imageList": [{"fileId": FILE_ID}]}}
            }}
        }
        self.assertTrue(parser.state_has_note_data(state))
        self.assertTrue(parser.state_has_note_data(state, NOTE_ID))

    def test_runtime_note_map_renamed_detected(self):
        state = {"note": {"noteMap": {NOTE_ID: {"noteDetail": {
            "noteId": NOTE_ID, "images": [{"imageId": FILE_ID}]
        }}}}}
        self.assertTrue(parser.state_has_note_data(state))


class TestEmptyImageListFallback(unittest.TestCase):
    """P2 修复：空列表不能抢占候选，必须继续找后面的非空列表。"""

    def test_empty_image_list_falls_through_to_v2(self):
        note = {"imageList": [], "imageListV2": [{"fileId": FILE_ID}]}
        found = parser._find_image_list(note)
        self.assertEqual(len(found), 1)
        images, skipped = parser.build_images(note)
        self.assertEqual(len(images), 1)
        self.assertEqual(skipped, 0)

    def test_nested_empty_list_falls_through(self):
        note = {"image": {"imageList": [], "images": [{"fileId": FILE_ID}]}}
        found = parser._find_image_list(note)
        self.assertEqual(len(found), 1)

    def test_parse_note_state_with_empty_primary_list(self):
        state = {"note": {"noteDetailMap": {NOTE_ID: {"note": {
            "noteId": NOTE_ID, "title": "t",
            "imageList": [], "imageListV2": [{"fileId": FILE_ID}],
        }}}}}
        result = parser.parse_note_state(state, NOTE_ID)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.count, 1)


class TestQAShellDetectionEdges(unittest.TestCase):
    """QA 独立回归：空壳检测与 P2 修复的补充边界（严过关 / Yan）。"""

    def test_map_value_empty_dict_is_shell(self):
        # noteDetailMap 有 key，但 value 是空 dict —— 不得误判为有 note
        state = {"note": {"noteDetailMap": {NOTE_ID: {}}}}
        self.assertFalse(parser.state_has_note_data(state))

    def test_multiple_notes_only_one_valid(self):
        state = {"note": {"noteDetailMap": {
            "bad1": {"note": {}},
            "bad2": {"errorMsg": "笔记不存在"},
            NOTE_ID: {"note": {"noteId": NOTE_ID, "imageList": [{"fileId": FILE_ID}]}},
        }}}
        self.assertTrue(parser.state_has_note_data(state))
        note, resolved = parser.find_note(state, NOTE_ID)
        self.assertIsNotNone(note)
        self.assertEqual(resolved, NOTE_ID)

    def test_shell_with_logged_in_false_not_mistaken_for_note(self):
        # 空壳里 user.loggedIn=false 是已知现象，不应因此被当成有效 state
        shell = {"user": {"loggedIn": False}, "note": {"noteDetailMap": {}}, "feed": {}}
        self.assertFalse(parser.state_has_note_data(json.dumps(shell)))

    def test_p2_empty_primary_list_v2_via_parse_state(self):
        # 上轮 QA 报的 P2：空 imageList 不得抢占有效 imageListV2
        state = {"note": {"noteDetailMap": {NOTE_ID: {"note": {
            "noteId": NOTE_ID,
            "imageList": [],
            "imageListV2": [{"fileId": FILE_ID}, {"fileId": OTHER_ID}],
        }}}}}
        result = parser.parse_note_state(state, NOTE_ID)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.count, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
