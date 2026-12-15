import base64
from io import BytesIO
import socket
import unittest
from unittest.mock import Mock, patch

from ocs_proxy import images


URL = "https://cdn.example/img?a=1&b=2"
REFERER = "https://mooc1.chaoxing.com/"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 8
DATA = base64.b64encode(PNG).decode("ascii")
URI = "data:image/png;base64," + DATA


class ImageBlocks(unittest.TestCase):
    def setUp(self):
        self.fetch = Mock(return_value=("image/png", PNG))

    def convert(self, payload, protocol):
        return images.prepare_images(payload, protocol, REFERER, fetch=self.fetch)

    def test_signatures(self):
        for prefix, mime in [(b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"),
                             (b"RIFF0000WEBP", "image/webp"), (b"\xff\xd8\xff", "image/jpeg"),
                             (b"RIFF0000WAVE", None), (b"<html>", None)]:
            self.assertEqual(mime, images.get_image_mime(prefix.ljust(16, b"\x00")))

    def test_chat(self):
        text = {"type": "text", "text": "题目"}
        embedded = {"type": "image_url", "image_url": {"url": URI}}
        remote = {"type": "image_url", "image_url": {"url": URL, "detail": "high"}}
        parts = [text, embedded, remote, {"type": "image_url"}, "vendor"]
        payload = {"messages": [{"content": "提示"}, {"content": parts}]}
        self.assertEqual((1, 1), self.convert(payload, "chat"))
        self.fetch.assert_called_once_with(URL, REFERER)
        self.assertEqual([text, embedded, remote, "vendor"], parts)
        self.assertEqual({"url": URI, "detail": "high"}, remote["image_url"])

    def test_responses(self):
        self.assertEqual((0, 0), self.convert({"input": "test"}, "responses"))
        parts = [{"type": "input_image", "file_id": "file-id"},
                 {"type": "input_image", "image_url": URL, "detail": "low"},
                 {"type": "input_text", "text": "question"}]
        self.assertEqual((1, 0), self.convert({"input": [{"content": parts}]}, "responses"))
        self.assertEqual("file-id", parts[0]["file_id"])
        self.assertEqual(URI, parts[1]["image_url"])
        self.assertEqual("low", parts[1]["detail"])
        self.assertEqual("question", parts[2]["text"])

    def test_anthropic(self):
        image = {"type": "image", "source": {"type": "url", "url": URL},
                 "cache_control": {"type": "ephemeral"}}
        source = {"type": "base64", "media_type": "image/png", "data": DATA}
        nested = [{"type": "image", "source": {"type": "url", "url": URL}}]
        parts = [image, {"type": "image", "source": source}, {"type": "tool_result", "content": nested}]
        payload = {"messages": [{"content": parts}]}
        self.assertEqual((2, 0), self.convert(payload, "anthropic"))
        self.assertEqual(source, image["source"])
        self.assertEqual(source, nested[0]["source"])
        self.assertEqual("ephemeral", image["cache_control"]["type"])
        self.assertEqual((0, 0), self.convert(payload, "anthropic"))

    def test_genai(self):
        other = [
            {"fileData": {"mimeType": "video/mp4", "fileUri": URL}},
            {"fileData": {"fileUri": "gs://bucket/f.jpg"}},
            {"fileData": {"fileUri": "https://generativelanguage.googleapis.com/v1beta/files/id"}},
            {"inlineData": {"mimeType": "image/png", "data": DATA}},
        ]
        parts = [{"fileData": {"fileUri": URL, "mimeType": "image/jpeg"}, "custom": 1},
                 {"file_data": {"file_uri": URL}}, *other]
        self.assertEqual((2, 0), self.convert({"contents": [{"parts": parts}]}, "genai"))
        self.assertEqual({"inlineData": {"mimeType": "image/png", "data": DATA}, "custom": 1}, parts[0])
        self.assertEqual({"inline_data": {"mime_type": "image/png", "data": DATA}}, parts[1])
        self.assertEqual(other, parts[2:])

    def test_invalid_failure_and_limits(self):
        parts = [{"type": "input_image", "image_url": u}
                 for u in ["ftp://host/p", *([URL] * 5)]]
        parts.append({"type": "input_text", "text": "kept"})
        self.fetch.side_effect = [TimeoutError(), ("image/png", PNG), ("image/png", PNG)]
        with patch.object(images, "MAX_IMAGES", 3), patch.object(images, "MAX_TOTAL_BYTES", 20):
            self.assertEqual((1, 5), self.convert({"input": [{"content": parts}]}, "responses"))
        self.assertEqual(3, self.fetch.call_count)
        self.assertEqual([{"type": "input_image", "image_url": URI},
                          {"type": "input_text", "text": "kept"}], parts)


def addresses(ip):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80))]


@patch("ocs_proxy.images.socket.socket")
@patch("ocs_proxy.images.socket.getaddrinfo")
class Download(unittest.TestCase):
    def test_connection_timeout_stays_distinct_from_address_rejection(self, resolve, create):
        resolve.return_value = addresses("8.8.8.8") + addresses("127.0.0.1")
        create.return_value.connect.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            images.download_image("http://cdn.example/test", "")
        create.assert_called_once()
        create.return_value.close.assert_called_once()

    def test_next_public_address_can_succeed_after_timeout(self, resolve, create):
        resolve.return_value = addresses("8.8.8.8") + addresses("8.8.4.4")
        create.return_value.connect.side_effect = [TimeoutError, None]
        create.return_value.makefile.return_value = BytesIO(b"HTTP/1.0 200 OK\r\n\r\n" + PNG)
        self.assertEqual(("image/png", PNG), images.download_image("http://cdn.example/test", ""))
        self.assertEqual(create.call_count, 2)

    def test_https_uses_original_hostname(self, resolve, create):
        resolve.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
        with patch("ssl.SSLContext.wrap_socket") as wrap:
            wrap.return_value.makefile.return_value = BytesIO(b"HTTP/1.0 200 OK\r\n\r\n" + PNG)
            self.assertEqual(("image/png", PNG), images.download_image(URL, ""))
        wrap.assert_called_once_with(create.return_value, server_hostname="cdn.example")
        create.return_value.connect.assert_called_once_with(("8.8.8.8", 443))

    def test_pins_address_and_keeps_host(self, resolve, create):
        resolve.return_value = addresses("8.8.8.8")
        sock = create.return_value
        sock.makefile.return_value = BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 16\r\n\r\n" + PNG)
        result = images.download_image("http://cdn.example/img?q=%2F&v=1#hash", REFERER)
        self.assertEqual(("image/png", PNG), result)
        resolve.assert_called_once_with("cdn.example", 80, type=socket.SOCK_STREAM)
        sock.connect.assert_called_once_with(("8.8.8.8", 80))
        request = sock.sendall.call_args.args[0]
        self.assertIn(b"GET /img?q=%2F&v=1 HTTP/1.1", request)
        self.assertIn(b"Host: cdn.example", request)
        self.assertIn(b"Referer: " + REFERER.encode(), request)
        self.assertNotIn(b"Authorization:", request)

    def test_rechecks_on_redirect(self, resolve, create):
        resolve.side_effect = [addresses("8.8.8.8"), addresses("127.0.0.1")]
        create.return_value.makefile.return_value = BytesIO(
            b"HTTP/1.1 302 Redirect\r\nLocation: /private\r\n\r\n")
        with self.assertRaises(OSError):
            images.download_image("http://cdn.example/test", "")
        self.assertEqual(2, resolve.call_count)
        self.assertEqual(1, create.call_count)

    def test_nonpublic_never_connected(self, resolve, create):
        for ip in ("127.0.0.1", "169.254.169.254", "10.1.2.3", "100.64.0.1", "224.0.0.1",
                   "::1", "fc00::1", "::ffff:127.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::"):
            resolve.return_value = addresses(ip)
            with self.subTest(ip=ip), self.assertRaises(OSError):
                images.download_image("http://img.example", "")
        create.assert_not_called()

    def test_invalid_and_oversize(self, resolve, create):
        resolve.return_value = addresses("8.8.8.8")
        for body in [b"RIFF0000WAVEdata", b"not an image at all", PNG + b"x"]:
            create.return_value.makefile.return_value = BytesIO(b"HTTP/1.0 200 OK\r\n\r\n" + body)
            with patch.object(images, "MAX_IMAGE_BYTES", 16), self.assertRaises(ValueError):
                images.download_image("http://img.example", "")


if __name__ == "__main__":
    unittest.main()
