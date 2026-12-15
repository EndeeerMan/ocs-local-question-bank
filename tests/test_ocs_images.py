"""全部使用本地构造的图片或假下载器，不访问外部网络。"""
import base64
from copy import deepcopy
import socket
import threading
import time
import unittest
from unittest.mock import Mock, patch

from ocs_proxy import question_images as ocs_images
from ocs_proxy.content import text_part, user_content
from ocs_proxy.question_images import prepare_ocs_images
from ocs_proxy.questions import make_request
from ocs_proxy.settings import Provider


URL = "https://cdn.example/private.png?token=secret"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(8)
URI = "data:image/png;base64," + base64.b64encode(PNG).decode()


def image(url=URL):
    return {"type": "image_url", "image_url": {"url": url}}


def question(parts, title="比较 [图片1] 和 [图片2]", options="甲\n乙"):
    context = {"type": "single", "title": title, "options": options}
    first = text_part("\n".join(context.values()), "chat")
    return {"ocs_context": context, "messages": [{"role": "user", "content": [first, *parts]}]}


def prepare(body, fetch, seconds=10, source="chat"):
    return prepare_ocs_images(body, source, "referer", deadline=time.monotonic() + seconds, fetch=fetch)


class OCSImages(unittest.TestCase):
    def test_blank_text_does_not_count_as_an_attachment_or_hide_a_missing_image(self):
        for protocol, field, key, remote in (
            ("chat", "messages", "content", image()),
            ("anthropic", "messages", "content", {"type": "image", "source": {"type": "url", "url": URL}}),
            ("responses", "input", "content", {"type": "input_image", "image_url": URL}),
            ("genai", "contents", "parts", {"fileData": {"fileUri": URL}}),
        ):
            with self.subTest(protocol=protocol):
                title = "依次比较 [图片1] 和 [图片2]"
                parts = [text_part("  ", protocol), text_part(title, protocol), deepcopy(remote),
                         text_part("\n　", protocol), deepcopy(remote), text_part("", protocol)]
                data = {field: [{"role": "user", key: parts}],
                        "ocs_context": {"type": "single", "title": title, "options": "甲\n乙"}}
                failed = deepcopy(data)
                result = prepare(data, Mock(return_value=("image/png", PNG)), source=protocol)
                self.assertEqual((result.available, result.skipped, result.issues), (2, 0, ()))
                sent, *_ = make_request(Provider(), protocol, data)
                self.assertEqual([p.get("text") for p in sent["messages"][-1]["content"][1:]],
                                 ["题干 [图片1]", None, "题干 [图片2]", None])
                with patch("ocs_proxy.question_images.MAX_IMAGES", 1):
                    result = prepare(failed, Mock(return_value=("image/png", PNG)), source=protocol)
                self.assertEqual((result.available, result.skipped), (1, 1))
                self.assertIn("题干 [图片2]", result.issues[0])

    def test_legacy_attachment_matching_keeps_explanations_and_rejects_invalid_blocks(self):
        data = question([image(URI), text_part("注释", "chat"), image(URI)])
        result = prepare(data, Mock())
        self.assertGreater(result.skipped, 0)
        self.assertIn("注释", str(user_content(data, "chat", "chat")))
        for position in (0, 1):
            bad = question([image(URI), image(URI)])
            parts = bad["messages"][-1]["content"]
            parts.pop(0)
            parts.insert(position, {"type": "other", "text": " "})
            with self.subTest(position=position), self.assertRaises(ValueError):
                prepare(bad, Mock())
                user_content(bad, "chat", "chat")

    def test_failed_label_cannot_claim_next_unlabelled_image(self):
        data = question([text_part("[图片1]", "chat"), image(), image(URI)], title="看 [图片1]")
        result = prepare(data, Mock(side_effect=TimeoutError))
        self.assertEqual((result.skipped, result.available), (1, 1))
        body, *_ = make_request(Provider(), "chat", data)
        parts = body["messages"][-1]["content"]
        self.assertEqual(parts[1]["text"], "题干 [图片1]（未能加载）")
        self.assertNotIn("[图片1]", parts[-2]["text"])
        self.assertEqual(parts[-1], image(URI))

    def test_legacy_mismatched_count_cannot_become_a_match_after_failure(self):
        for with_title in (True, False):
            with self.subTest(with_title=with_title):
                data = question([image(), image(URI)], title="看 [图片1]")
                if not with_title:
                    data["messages"][-1]["content"].pop(0)
                result = prepare(data, Mock(side_effect=TimeoutError))
                self.assertEqual(result.available, 1)
                self.assertIn("题干 [图片1] · 题面有图片标记但未收到附件", result.issues)
                body, *_ = make_request(Provider(), "chat", data)
                parts = body["messages"][-1]["content"]
                self.assertIn("看 [图片1]", parts[0]["text"])
                self.assertNotIn("[图片1]", parts[-2]["text"])
                self.assertEqual(parts[-1], image(URI))

    def test_empty_legacy_question_text_does_not_swallow_first_marker(self):
        data = question([image(), image(URI)])
        data["messages"][-1]["content"][0]["text"] = "  "
        result = prepare(data, Mock(side_effect=TimeoutError))
        self.assertEqual((result.skipped, result.available), (1, 1))
        body, *_ = make_request(Provider(), "chat", data)
        parts = body["messages"][-1]["content"]
        self.assertEqual(parts[1]["text"], "题干 [图片1]（未能加载）")
        self.assertEqual(parts[2]["text"], "题干 [图片2]")
        self.assertEqual(parts[3], image(URI))

    def test_explicit_labels_without_merged_header_keep_their_original_order(self):
        data = question([text_part("[图片2]", "chat"), image(URI), text_part("[图片1]", "chat"), image()],
                        title="看 [图片1]", options="甲\n[图片2]")
        data["messages"][-1]["content"].pop(0)
        result = prepare(data, Mock(side_effect=TimeoutError))
        self.assertEqual((result.skipped, result.available), (1, 1))
        body, *_ = make_request(Provider(), "chat", data)
        parts = body["messages"][-1]["content"]
        self.assertEqual(parts[1].get("text"), "选项 B [图片2]")
        self.assertEqual(parts[2], image(URI))
        self.assertEqual(parts[3]["text"], "题干 [图片1]（未能加载）")

    def test_single_marker_title_still_allows_complete_legacy_numbering(self):
        data = question([image(URI), image(URI)], title="[图片1]", options="[图片2]\n乙")
        data["messages"][-1]["content"][0]["text"] = "[图片1]"
        result = prepare(data, Mock())
        self.assertEqual((result.skipped, result.available), (0, 2))
        body, *_ = make_request(Provider(), "chat", data)
        parts = body["messages"][-1]["content"]
        self.assertEqual([p["text"] for p in parts[1:] if "text" in p],
                         ["题干 [图片1]", "选项 A [图片2]"])

    def test_image_only_legacy_request_uses_explicit_context_when_numbering_is_complete(self):
        data = question([image(URI), image(URI)], title="看 [图片1]", options="甲\n[图片2]")
        parts = data["messages"][-1]["content"]
        parts.pop(0)
        result = prepare(data, Mock())
        self.assertEqual((result.skipped, result.available), (0, 2))
        self.assertEqual([part["text"] for part in parts if "text" in part],
                         ["single\n看 [图片1]\n甲\n[图片2]", "[图片1]", "[图片2]"])

    def test_final_user_only_across_all_protocols(self):
        cases = [
            ("chat", "messages", "content", image()),
            ("responses", "input", "content", {"type": "input_image", "image_url": URL}),
            ("anthropic", "messages", "content", {"type": "image", "source": {"type": "url", "url": URL}}),
            ("genai", "contents", "parts", {"fileData": {"fileUri": URL}}),
        ]
        for protocol, field, key, remote in cases:
            with self.subTest(protocol=protocol):
                unused = [{"role": role, key: [deepcopy(remote) for _ in range(15)]}
                          for role in ("user", "assistant")]
                before = deepcopy(unused)
                parts = [text_part("题干 [图片1]", protocol), text_part("[图片1]", protocol), remote]
                data = {field: [unused[0], {"role": "user", key: parts}, unused[1]]}
                fetch = Mock(return_value=("image/png", PNG))
                result = prepare(data, fetch, source=protocol)
                fetch.assert_called_once_with(URL, "referer")
                self.assertEqual(unused, before)
                self.assertEqual((result.converted, result.available, result.skipped, result.issues), (1, 1, 0, ()))
                self.assertEqual(user_content(data, protocol, "chat")[-1], image(URI))

    def test_parallel_and_ordered_with_size_budget(self):
        # 前三张同时在途，第二张优先返回。必须保留第一、三张，不能按完成顺序分配字节。
        batch = threading.Barrier(3, timeout=2)
        ready = threading.Event()

        def fetch(url, referer):
            batch.wait()
            last = url[-1]
            if last == "1":
                ready.wait(1)
            if last == "2":
                ready.set()
            return "image/png", last.encode() * (3 if last == "3" else 5)

        data = question([image(URL + n) for n in "123"], options="甲\n[图片3]")
        with patch.object(ocs_images, "MAX_TOTAL_BYTES", 8):
            result = prepare(data, fetch)
        self.assertEqual((result.converted, result.available, result.skipped), (2, 2, 1))
        self.assertEqual(result.issues, ("题干 [图片2] · 超过网络图片总大小上限",))
        kept = data["messages"][-1]["content"]
        self.assertEqual([part["text"] for part in kept if "text" in part][1:], ["[图片1]", "[图片2]", "[图片3]"])
        self.assertEqual([base64.b64decode(p["image_url"]["url"].split(",")[1])
                          for p in kept if "image_url" in p], [b"11111", b"333"])

    def test_missing_labels_inline_and_shared_owners(self):
        data = question([text_part("[图片2]", "chat"), image(URI), text_part("[图片3]", "chat"), image()],
                        title="比较 [图片1] 和 [图片3]", options="A. [图片2]\nB. [图片3]\nC. [图片4]")
        result = prepare(data, Mock(side_effect=ValueError("下载图片失败，HTTP 403")))
        self.assertEqual((result.converted, result.skipped, result.available), (0, 3, 1))
        self.assertIn("题干、选项 B [图片3] · 下载图片失败，HTTP 403", result.issues)
        self.assertTrue(any("题干 [图片1]" in note for note in result.issues))
        self.assertTrue(any("选项 C [图片4]" in note for note in result.issues))
        self.assertIn(image(URI), data["messages"][-1]["content"])

    def test_later_small_images_start_while_first_is_slow(self):
        fourth = threading.Event()

        def fetch(url, referer):
            if url.endswith("1") and not fourth.wait(1):
                raise TimeoutError
            if url.endswith("4"):
                fourth.set()
            return "image/png", PNG

        data = question([image(URL + n) for n in "1234"], title="查看四张图")
        result = prepare(data, fetch)
        self.assertEqual((result.converted, result.skipped), (4, 0))

    def test_uncertain_option_and_additional_text_markers(self):
        data = question([text_part("另见 [图片3]", "chat")], title="题干", options="A. 甲\nC. [图片2]")
        result = prepare(data, Mock())
        self.assertEqual((result.available, result.skipped), (0, 2))
        self.assertIn("选项 [图片2]", result.issues[0])
        self.assertIn("[图片3]", result.issues[1])

    def test_failure_reasons_are_sanitized(self):
        for exc, reason in [(TimeoutError(URL), "超时"), (ValueError(URL), "下载失败"),
                            (socket.gaierror(URL), "域名解析失败"),
                            (ValueError("下载图片失败，HTTP 403 " + URL), "下载失败")]:
            with self.subTest(exc=type(exc)):
                data = question([text_part("[图片2]", "chat"), image()], title="查看 [图片2]")
                result = prepare(data, Mock(side_effect=exc))
                self.assertEqual((result.skipped, result.available), (1, 0))
                self.assertIn(reason, result.issues[0])
                self.assertNotIn("secret", str(result))
                self.assertNotIn("secret", str(data))

    def test_limits_and_inline_keep_original_order(self):
        data = question([image("bad"), image(URI), image(), image()], title="分析")
        fetch = Mock(return_value=("image/png", PNG))
        with patch.object(ocs_images, "MAX_IMAGES", 1), patch.object(ocs_images, "MAX_IMAGE_BYTES", 4):
            result = prepare(data, fetch)
        fetch.assert_called_once()
        self.assertEqual((result.skipped, result.available), (3, 1))
        self.assertEqual(result.issues, ("附件 1 · 无效的图片地址", "附件 3 · 图片过大", "附件 4 · 超过网络图片数量上限"))
        self.assertEqual(data["messages"][-1]["content"][1:], [image(URI)])

    def test_string_without_attachment_and_empty_label(self):
        data = {"input": "single\n题干\nA. 甲\nB. [图片8]"}
        fetch = Mock()
        result = prepare(data, fetch, source="responses")
        self.assertEqual((result.skipped, result.available), (1, 0))
        self.assertIn("选项 B [图片8]", result.issues[0])
        data = question([text_part("[图片7]", "chat")], title="题目")
        result = prepare(data, fetch)
        self.assertEqual(result.skipped, 1)
        self.assertIn("[图片7]", result.issues[0])
        fetch.assert_not_called()

    def test_deadline_does_not_wait_for_blocked_dns_or_mutate_after_return(self):
        release = threading.Event()
        finished = threading.Event()
        self.addCleanup(release.set)

        def fetch(url, referer):
            if url == URL:
                self.assertTrue(threading.current_thread().daemon)
                release.wait(3)
                finished.set()
            return "image/png", PNG

        data = question([image(), image(URL + "2")])
        started = time.monotonic()
        result = prepare(data, fetch, seconds=0.6)
        self.assertLess(time.monotonic() - started, 0.58)
        self.assertEqual((result.converted, result.skipped), (1, 1))
        self.assertIn("题干 [图片1] · 图片下载超时", result.issues)
        frozen = deepcopy(data)
        release.set()
        self.assertTrue(finished.wait(1))
        self.assertEqual(data, frozen)

    def test_expired_budget_does_not_start_downloads(self):
        data = question([image(), image(URI)])
        fetch = Mock()
        result = prepare(data, fetch, seconds=-1)
        fetch.assert_not_called()
        self.assertEqual((result.skipped, result.available), (1, 1))
        self.assertIn("超时", result.issues[0])

    def test_mixed_deadline_keeps_completed_result_and_order(self):
        release = threading.Event()
        self.addCleanup(release.set)
        title = " ".join(f"[图片{i}]" for i in range(1, 5))
        data = question([image(URL + n) for n in "1234"], title=title)

        def fetch(url, referer):
            if url.endswith("1"):
                release.wait(2)
            return "image/png", PNG

        with patch.object(ocs_images, "_PER_QUESTION", 2):
            result = prepare(data, fetch, seconds=0.5)
        release.set()
        self.assertEqual((result.available, result.skipped), (1, 3))
        self.assertEqual(result.issues, tuple(f"题干 [图片{n}] · 图片下载超时" for n in (1, 3, 4)))
        parts = data["messages"][-1]["content"]
        self.assertEqual(parts[parts.index(image(URI)) - 1]["text"], "[图片2]")

    def test_full_byte_budget_prevents_further_downloads(self):
        data = question([image() for _ in range(12)], title="图片")
        fetch = Mock(return_value=("image/png", PNG))
        with patch.object(ocs_images, "_PER_QUESTION", 1), patch.object(ocs_images, "MAX_TOTAL_BYTES", len(PNG)):
            result = prepare(data, fetch)
        self.assertEqual((result.available, result.skipped), (1, 11))
        fetch.assert_called_once()

    def test_unusually_large_marker_and_issue_counts_are_bounded(self):
        title = "[图片" + "9" * 10000 + "] " + " ".join(f"[图片{i}]" for i in range(1, 100))
        result = prepare(question([], title=title), Mock())
        self.assertEqual(result.skipped, 100)
        self.assertIn("编号过长", result.issues[0])
        self.assertIn("另有 68 张", result.issues[-1])
        self.assertLess(len("".join(result.issues)), 1500)

    def test_public_address_check_still_applies(self):
        blocked = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        data = question([image()], title="选择 [图片1]")
        with patch("ocs_proxy.images.socket.getaddrinfo", return_value=blocked), patch("ocs_proxy.images.socket.socket") as create:
            result = prepare(data, None)
        create.assert_not_called()
        self.assertEqual(result.available, 0)
        self.assertIn("公网", result.issues[0])
        self.assertNotIn("secret", str(result))

    def test_default_downloader_gets_shorter_absolute_deadline(self):
        data = question([image()], title="查看 [图片1]")
        end = time.monotonic() + 6
        with patch("ocs_proxy.question_images.download_image", return_value=("image/png", PNG)) as download:
            result = prepare_ocs_images(data, "chat", "", deadline=end)
        self.assertEqual(result.available, 1)
        self.assertLess(download.call_args.kwargs["deadline"], end - 2.5)

    def test_global_parallelism_is_bounded(self):
        # 用一个槽模拟全局已被其他题目占用。等待槽位也计入总时限。
        slot = threading.BoundedSemaphore(1)
        slot.acquire()
        fetch = Mock()
        with patch.object(ocs_images, "_DOWNLOADS", slot):
            result = prepare(question([image(), image()]), fetch, seconds=0.2)
        self.assertEqual((result.converted, result.skipped), (0, 2))
        fetch.assert_not_called()
