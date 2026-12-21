"""fetcher 的字节进度（流式下载）相关测试。

覆盖：
- ``_read_body`` 在传入 on_bytes 时分块读取并回调 (已接收, 总字节)
- Content-Length 缺失时总字节回落 0，而不是崩
- ``fetch_bytes`` 只有在需要进度时才用 stream=True
- ``ImageDownloader`` 把字节回调绑定到正确的文件名
- 字节回调自身抛异常不能影响下载
"""

from __future__ import annotations

import unittest
from unittest import mock

import fetcher

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 400


class FakeResponse:
    """够用的 requests.Response 替身。"""

    def __init__(self, body: bytes = PNG, status: int = 200, headers=None, chunk: int = 64):
        self._body = body
        self.status_code = status
        self.headers = headers or {}
        self.content = body
        self.closed = False
        self._chunk = chunk

    def iter_content(self, chunk_size: int = 1024):
        for start in range(0, len(self._body), self._chunk):
            yield self._body[start : start + self._chunk]

    def close(self) -> None:
        self.closed = True


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls: list[dict] = []

    def get(self, url, **kwargs):
        self.calls.append(kwargs)
        return self.response


class ReadBodyTests(unittest.TestCase):
    def test_reports_received_and_total(self) -> None:
        body = PNG
        response = FakeResponse(body, headers={"Content-Length": str(len(body))})
        seen: list[tuple[int, int]] = []

        data = fetcher._read_body(response, lambda rec, exp: seen.append((rec, exp)))

        self.assertEqual(data, body)
        self.assertTrue(seen, "至少要回调一次")
        self.assertEqual(seen[-1][0], len(body))
        self.assertTrue(all(item[1] == len(body) for item in seen))
        self.assertTrue(response.closed, "流式读取后必须关闭响应")

    def test_unknown_length_falls_back_to_zero(self) -> None:
        response = FakeResponse(PNG, headers={})
        seen: list[tuple[int, int]] = []

        fetcher._read_body(response, lambda rec, exp: seen.append((rec, exp)))

        self.assertTrue(seen)
        self.assertTrue(all(item[1] == 0 for item in seen))

    def test_without_callback_uses_content(self) -> None:
        response = FakeResponse(PNG)
        self.assertEqual(fetcher._read_body(response, None), PNG)
        self.assertFalse(response.closed)

    def test_callback_exception_does_not_break_download(self) -> None:
        def boom(_rec: int, _exp: int) -> None:
            raise RuntimeError("回调炸了")

        response = FakeResponse(PNG, headers={"Content-Length": str(len(PNG))})
        self.assertEqual(fetcher._read_body(response, boom), PNG)


class FetchBytesStreamTests(unittest.TestCase):
    def test_stream_enabled_only_when_progress_needed(self) -> None:
        response = FakeResponse(PNG, headers={"Content-Length": str(len(PNG))})
        session = FakeSession(response)

        with mock.patch.object(fetcher, "_session", lambda: session):
            fetcher.fetch_bytes("https://example.test/a.png", on_bytes=lambda r, e: None)
            self.assertTrue(session.calls[-1]["stream"])

        session2 = FakeSession(FakeResponse(PNG))
        with mock.patch.object(fetcher, "_session", lambda: session2):
            fetcher.fetch_bytes("https://example.test/a.png")
            self.assertFalse(session2.calls[-1]["stream"])


class DownloaderByteCallbackTests(unittest.TestCase):
    def test_byte_callback_carries_filename(self) -> None:
        events: list[tuple[int, int, str]] = []

        def fake_download(url, folder, filename, cookie, alt_url, on_bytes):
            on_bytes(5, 10)
            on_bytes(10, 10)
            return folder

        downloader = fetcher.ImageDownloader(
            [("https://example.test/a.png", "第一张.png")],
            ".",
            on_bytes=lambda rec, exp, name: events.append((rec, exp, name)),
        )

        with mock.patch.object(fetcher, "download_image", fake_download):
            success, failures = downloader.run()

        self.assertEqual(success, 1)
        self.assertEqual(failures, [])
        self.assertEqual(events, [(5, 10, "第一张.png"), (10, 10, "第一张.png")])

    def test_raising_byte_callback_is_swallowed(self) -> None:
        def bad(_rec, _exp, _name):
            raise RuntimeError("炸了")

        downloader = fetcher.ImageDownloader(
            [("https://example.test/a.png", "a.png")], ".", on_bytes=bad
        )
        callback = downloader._make_byte_callback("a.png")
        callback(1, 2)  # 不抛异常即通过


if __name__ == "__main__":
    unittest.main()
