"""Desktop K22a: received stickers fetched from their own CDN reference. Fake CDN only."""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from stella.media import MediaAttachment, MediaKind, NormalizedInbound
from stella.media.unavailable import UNAVAILABLE_MEDIA_RULE
from stella.media.wechat_emoji import (REASONS, EmojiFetcher, EmojiFetchError, EmojiRef, _frame_indices,
                                       allowed_url, default_http_get, parse_emoji_xml, picture_from)
from stella.providers import TextGenerationRequest
from stella.service import StellaService, StellaServiceConfig, _has_image_blocks, _without_images

AESKEY = "00112233445566778899aabbccddeeff"
CDN = "http://vweixinf.tc.qq.com/110/20401/stodownload?m=abc"
ENC = "http://vweixinf.tc.qq.com/110/20402/stodownload?m=abc&filekey=x"


def png(color=(250, 200, 0, 255)) -> bytes:
    from PIL import Image
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    for x in range(16, 48):
        for y in range(16, 48):
            image.putpixel((x, y), color)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def gif() -> bytes:
    from PIL import Image
    frames = [Image.new("RGB", (40, 40), color) for color in ((255, 0, 0), (0, 255, 0), (0, 0, 255), (9, 9, 9))]
    output = io.BytesIO()
    frames[0].save(output, format="GIF", save_all=True, append_images=frames[1:], duration=80, loop=0)
    return output.getvalue()


def encrypt(data: bytes) -> bytes:
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    key = bytes.fromhex(AESKEY)
    padder = padding.PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(key)).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def xml(data: bytes, *, cdnurl=CDN, encrypturl=ENC, length=None) -> str:
    md5 = hashlib.md5(data).hexdigest()
    return (f'<msg><emoji fromusername="wxid_a" tousername="wxid_b" type="2" md5="{md5}" '
            f'len="{len(data) if length is None else length}" width="64" height="64" '
            f'cdnurl="{cdnurl.replace("&", "&amp;")}" encrypturl="{encrypturl.replace("&", "&amp;")}" '
            f'aeskey="{AESKEY}" /></msg>')


class FakeCdn:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url, *, timeout, max_bytes):
        self.calls.append(url)
        value = self.routes.get(url)
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise EmojiFetchError("cdn_expired")
        return value


class FetcherTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.cache = Path(self.directory.name) / "media_cache" / "stickers"

    def tearDown(self):
        self.directory.cleanup()

    def fetcher(self, routes, **kwargs):
        self.cdn = FakeCdn(routes)
        return EmojiFetcher(self.cache, http_get=self.cdn, **kwargs)

    def test_cdnurl_success_is_cached_and_the_cache_is_used_next_time(self):
        data = png()
        ref = parse_emoji_xml(xml(data))
        self.assertEqual(ref.md5, hashlib.md5(data).hexdigest())
        self.assertNotIn(AESKEY, repr(ref))
        picture = self.fetcher({CDN: data}).fetch(ref)
        self.assertEqual((picture.source, picture.mime_type, picture.animated, len(picture.frames)), ("cdn", "image/png", False, 1))
        self.assertEqual(self.cdn.calls, [CDN])
        self.assertTrue((self.cache / f"{ref.md5}.png").exists())
        again = self.fetcher({}).fetch(ref)
        self.assertEqual(again.source, "cache")
        self.assertEqual(self.cdn.calls, [])

    def test_encrypturl_with_aeskey_after_cdnurl_fails(self):
        data = png((10, 120, 250, 255))
        ref = parse_emoji_xml(xml(data))
        picture = self.fetcher({CDN: EmojiFetchError("cdn_expired"), ENC: encrypt(data)}).fetch(ref)
        self.assertEqual(picture.source, "encrypted")
        self.assertEqual(self.cdn.calls, [CDN, ENC])

    def test_md5_mismatch_fails_with_decode_failed(self):
        ref = parse_emoji_xml(xml(png()))
        with self.assertRaises(EmojiFetchError) as caught:
            self.fetcher({CDN: png((1, 2, 3, 255)), ENC: encrypt(png((1, 2, 3, 255)))}).fetch(ref)
        self.assertEqual(caught.exception.reason, "decode_failed")
        self.assertFalse(self.cache.exists() and any(self.cache.iterdir()))

    def test_size_limit_and_host_allowlist(self):
        ref = parse_emoji_xml(xml(png(), length=25 * 1024 * 1024))
        with self.assertRaises(EmojiFetchError) as caught:
            self.fetcher({CDN: png()}).fetch(ref)
        self.assertEqual(caught.exception.reason, "too_large")  # K57: no longer http_error
        self.assertEqual(self.cdn.calls, [])
        foreign = parse_emoji_xml(xml(png(), cdnurl="http://evil.invalid/x.png", encrypturl="https://vweixinf.tc.qq.com.evil.invalid/y"))
        with self.assertRaises(EmojiFetchError):
            self.fetcher({}).fetch(foreign)
        self.assertEqual(self.cdn.calls, [])
        self.assertTrue(allowed_url(CDN))
        for url in ("ftp://vweixinf.tc.qq.com/x", "http://user:pw@vweixinf.tc.qq.com/x", "http://qq.com/x",
                    "http://vweixinf.tc.qq.com.evil.invalid/x"):
            self.assertFalse(allowed_url(url), url)
        with self.assertRaises(EmojiFetchError):
            default_http_get("http://evil.invalid/x", timeout=1, max_bytes=10)

    def test_an_animated_sticker_becomes_one_grid_of_its_frames(self):
        data = gif()
        picture = self.fetcher({CDN: data}).fetch(parse_emoji_xml(xml(data)))
        self.assertTrue(picture.animated)
        self.assertEqual(picture.mime_type, "image/gif")
        self.assertEqual((len(picture.frames), picture.frame_count), (1, 4))
        self.assertTrue(picture.frames[0].startswith(b"\x89PNG"))
        from PIL import Image
        with Image.open(io.BytesIO(picture.frames[0])) as grid:
            self.assertLessEqual(max(grid.size), 512)
            self.assertEqual(grid.size[0], grid.size[1])  # 4 frames → 2×2

    def test_frame_choice_is_even_and_transparent_frames_are_skipped(self):
        self.assertEqual(_frame_indices(1), [0])
        self.assertEqual(_frame_indices(2), [0, 1])
        self.assertEqual(_frame_indices(10), [0, 3, 6, 9])
        from PIL import Image
        frames = [Image.new("RGBA", (40, 40), (0, 0, 0, 0)), Image.new("RGBA", (40, 40), (200, 0, 0, 255)),
                  Image.new("RGBA", (40, 40), (0, 0, 0, 0)), Image.new("RGBA", (40, 40), (0, 200, 0, 255))]
        output = io.BytesIO()
        frames[0].save(output, format="WEBP", save_all=True, append_images=frames[1:], duration=80, lossless=True)
        picture = picture_from(output.getvalue(), "0" * 32)
        self.assertTrue(picture.animated)
        self.assertEqual(picture.frame_count, 2)
        with Image.open(io.BytesIO(picture.frames[0])) as grid:
            self.assertEqual(grid.size, (80, 40))  # 2 visible frames side by side

    def test_each_miss_has_one_fine_reason(self):
        data = png()
        ref = parse_emoji_xml(xml(data))
        cases = {
            "cdn_expired": {CDN: EmojiFetchError("cdn_expired"), ENC: EmojiFetchError("cdn_expired")},
            "http_error": {CDN: EmojiFetchError("http_error"), ENC: OSError("reset")},
            "aes_decrypt_failed": {CDN: EmojiFetchError("http_error"), ENC: b"x" * 32},
            "decode_failed": {CDN: b"not a picture", ENC: EmojiFetchError("http_error")},
            "timeout": {CDN: TimeoutError(), ENC: TimeoutError()},
        }
        for reason, routes in cases.items():
            with self.subTest(reason=reason), self.assertRaises(EmojiFetchError) as caught:
                self.fetcher(routes).fetch(ref)
            self.assertEqual(caught.exception.reason, reason)
        bare = EmojiRef(md5=ref.md5, cdnurl="", encrypturl="", aeskey="", length=len(data))
        with self.assertRaises(EmojiFetchError) as caught:
            self.fetcher({}).fetch(bare)
        self.assertEqual(caught.exception.reason, "cdn_missing")
        with self.assertRaises(EmojiFetchError) as caught:
            picture_from(b"wxgf" + b"\0" * 64, ref.md5)
        self.assertEqual(caught.exception.reason, "wxgf_unsupported")
        self.assertEqual(set(REASONS), {"cdn_missing", "cdn_expired", "http_error", "aes_decrypt_failed",
                                        "wxgf_unsupported", "decode_failed", "timeout", "too_large"})

    def test_k57_a_12_mb_animated_sticker_is_read(self):
        data = gif()
        data += b"\0" * (12 * 1024 * 1024 - len(data))  # padding after the GIF trailer; still a real GIF
        ref = parse_emoji_xml(xml(data))
        self.assertEqual(ref.length, 12 * 1024 * 1024)
        picture = self.fetcher({CDN: data}).fetch(ref)
        self.assertTrue(picture.animated)
        self.assertGreaterEqual(picture.frame_count, 2)
        self.assertEqual(len(self.cdn.calls), 1)

    def test_k57_over_20_mb_is_too_large_with_a_size_band_only(self):
        with self.assertLogs("stella.media.wechat_emoji", level="WARNING") as logs:
            with self.assertRaises(EmojiFetchError) as caught:
                self.fetcher({CDN: png()}).fetch(parse_emoji_xml(xml(png(), length=25 * 1024 * 1024)))
        self.assertEqual(caught.exception.reason, "too_large")
        self.assertEqual(self.cdn.calls, [])
        (line,) = logs.output
        self.assertIn("reason=too_large", line)
        self.assertIn("declared_bytes=over_20mb", line)
        self.assertNotIn(str(25 * 1024 * 1024), line)
        self.assertEqual(logs.records[0].declared_bytes, "over_20mb")

    def test_k57_a_body_over_the_limit_is_too_large_too(self):
        import urllib.error
        from unittest import mock
        from stella.media import wechat_emoji

        class Response:
            headers = {"Content-Length": str(30 * 1024 * 1024)}

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False
        with mock.patch("urllib.request.OpenerDirector.open", return_value=Response()):
            with self.assertRaises(EmojiFetchError) as caught:
                default_http_get(CDN, timeout=1, max_bytes=wechat_emoji.MAX_BYTES)
        self.assertEqual(caught.exception.reason, "too_large")
        self.assertEqual(wechat_emoji.MAX_BYTES, 20 * 1024 * 1024)
        self.assertEqual([wechat_emoji.size_band(n) for n in (0, 1, 5 * 1024 * 1024, 20 * 1024 * 1024,
                                                              20 * 1024 * 1024 + 1)],
                         [None, "under_5mb", "5_to_20mb", "5_to_20mb", "over_20mb"])
        del urllib

    def test_k57_she_is_told_it_is_too_big_not_a_network_failure(self):
        def label(reason):
            return MediaAttachment(kind=MediaKind.STICKER, metadata={
                "media_status": "unavailable", "media_status_reason": reason}).prompt_label()
        self.assertEqual(label("too_large"), "[对方发来一个很大的动图，你这边打不开]")
        self.assertEqual(label("http_error"), "[对方发来一个表情，你这边打不开，看不到内容]")

    def test_out_of_time_before_a_request_is_a_timeout(self):
        data = png()
        ticks = iter([0.0, 100.0, 100.0, 100.0])
        fetcher = self.fetcher({CDN: data}, clock=lambda: next(ticks, 100.0))
        with self.assertRaises(EmojiFetchError) as caught:
            fetcher.fetch(parse_emoji_xml(xml(data)))
        self.assertEqual(caught.exception.reason, "timeout")
        self.assertEqual(self.cdn.calls, [])

    def test_http_status_is_classified(self):
        import urllib.error
        from unittest import mock
        for status, reason in ((404, "cdn_expired"), (410, "cdn_expired"), (403, "cdn_expired"), (500, "http_error")):
            error = urllib.error.HTTPError(CDN, status, "x", {}, None)
            with self.subTest(status=status), mock.patch("urllib.request.OpenerDirector.open", side_effect=error):
                with self.assertRaises(EmojiFetchError) as caught:
                    default_http_get(CDN, timeout=1, max_bytes=10)
                self.assertEqual(caught.exception.reason, reason)
        timeout = urllib.error.URLError(TimeoutError("timed out"))
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=timeout):
            with self.assertRaises(EmojiFetchError) as caught:
                default_http_get(CDN, timeout=1, max_bytes=10)
            self.assertEqual(caught.exception.reason, "timeout")

    def test_cache_is_bounded_by_least_recent_use(self):
        pictures = [png((index, 0, 0, 255)) for index in range(1, 4)]
        size = max(len(item) for item in pictures)
        fetcher = self.fetcher({}, cache_limit=size * 2 + 10)
        for index, data in enumerate(pictures):
            fetcher.cdn = None
            self.cdn.routes = {CDN: data}
            fetcher.fetch(parse_emoji_xml(xml(data)))
        names = {path.stem for path in self.cache.iterdir()}
        self.assertNotIn(hashlib.md5(pictures[0]).hexdigest(), names)
        self.assertIn(hashlib.md5(pictures[2]).hexdigest(), names)

    def test_logs_carry_no_url_and_no_key(self):
        data = png()
        with self.assertLogs("stella.media.wechat_emoji", level="INFO") as logs:
            self.fetcher({CDN: data}).fetch(parse_emoji_xml(xml(data)))
            with self.assertRaises(EmojiFetchError):
                self.fetcher({}).fetch(parse_emoji_xml(xml(png((5, 5, 5, 255)))))
        text = "\n".join(logs.output) + repr([record.__dict__ for record in logs.records])
        self.assertNotIn("vweixinf", text)
        self.assertNotIn(AESKEY, text)
        self.assertIn(hashlib.md5(data).hexdigest()[:8], text)
        self.assertNotIn(hashlib.md5(data).hexdigest(), text)


class ServiceWiringTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.directory.cleanup()

    def service(self, routes):
        service = object.__new__(StellaService)
        service.config = StellaServiceConfig(model="m", role_prompt="你是白羽。")
        service.logger = logging.getLogger("test.stella.k22a")
        service.runtime = SimpleNamespace(data_dir=self.directory.name)
        service._emoji_fetcher = EmojiFetcher(Path(self.directory.name) / "cache", http_get=FakeCdn(routes))
        return service

    def inbound(self, text):
        return NormalizedInbound(message_id="m1", scope_id="wechatauto-private", entity_id="wxid_a", text=text,
                                 attachments=(MediaAttachment(kind=MediaKind.STICKER, metadata={
                                     "media_available": False, "media_preparation_error": "media_not_hydrated"}),),
                                 sender_id="wxid_a", metadata={"conversation_id": "wxid_a"})

    def hydrate(self, service, text):
        refs = {}
        service.channel = SimpleNamespace(normalize_sync_event=lambda payload, scope_prefix: (self.inbound(text),))
        [normalized] = service._normalize_sync_event({}, refs)
        self.assertEqual(normalized.text, "")
        return asyncio.run(service._hydrate_wechat_emoji(normalized, refs["m1"]))

    def test_fetched_sticker_reaches_the_model_as_a_picture(self):
        data = png()
        result = self.hydrate(self.service({CDN: data}), xml(data))
        [sticker] = result.attachments
        self.assertEqual(sticker.metadata["media_status"], "hydrated")
        self.assertNotIn("aeskey", repr(sticker.metadata))
        blocks = result.to_llm_content()
        self.assertEqual(blocks[0], {"type": "text", "text": "[对方发来一个表情]"})
        self.assertTrue(blocks[1]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertEqual(result.prompt_text(), "[对方发来一个表情]")

    def test_failed_fetch_falls_back_to_the_sentence_with_a_reason(self):
        result = self.hydrate(self.service({}), xml(png()))
        [sticker] = result.attachments
        self.assertEqual((sticker.metadata["media_status"], sticker.metadata["media_status_reason"]),
                         ("unavailable", "cdn_expired"))
        self.assertEqual(result.prompt_text(), "[对方发来一个表情，你这边打不开，看不到内容]")

    def test_a_sticker_without_a_reference_is_logged_as_cdn_missing(self):
        with self.assertLogs("stella.media.wechat_emoji", level="WARNING") as logs:
            result = self.hydrate(self.service({}), "<msg><emoji md5=\"zz\" /></msg>")
        [sticker] = result.attachments
        self.assertEqual(sticker.metadata["media_status_reason"], "cdn_missing")
        self.assertIn("reason=cdn_missing", "\n".join(logs.output))

    def test_an_outer_timeout_is_logged_not_swallowed(self):
        service = self.service({})
        def slow(ref):
            raise TimeoutError()
        service._emoji_fetcher = SimpleNamespace(fetch=slow)
        with self.assertLogs("stella.media.wechat_emoji", level="WARNING") as logs:
            result = self.hydrate(service, xml(png()))
        self.assertEqual(result.attachments[0].metadata["media_status_reason"], "timeout")
        self.assertIn("reason=timeout", "\n".join(logs.output))

    def test_an_animated_grid_is_named_in_the_prompt(self):
        data = gif()
        result = self.hydrate(self.service({CDN: data}), xml(data))
        [sticker] = result.attachments
        self.assertEqual(sticker.metadata["grid_frames"], 4)
        blocks = result.to_llm_content()
        self.assertIn("这是一张动图的几帧", blocks[0]["text"])
        self.assertEqual(sum(1 for block in blocks if block["type"] == "image_url"), 1)


class NoVisionTest(unittest.TestCase):
    def test_images_become_the_sentence_and_the_rule(self):
        request = TextGenerationRequest(model="m", messages=(
            {"role": "system", "content": "你是白羽。"},
            {"role": "user", "content": [{"type": "text", "text": "[对方发来一个表情]"},
                                         {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]},
        ))
        self.assertTrue(_has_image_blocks(request))
        blind = _without_images(request)
        self.assertFalse(_has_image_blocks(blind))
        self.assertTrue(blind.messages[0]["content"].endswith(UNAVAILABLE_MEDIA_RULE))
        self.assertIn("看不到内容", blind.messages[1]["content"][1]["text"])
        self.assertNotIn("base64", repr(blind))


if __name__ == "__main__":
    unittest.main()
