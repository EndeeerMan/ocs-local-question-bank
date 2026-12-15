"""导出的 OCS 模板、回环代理与四种模拟上游之间的图文及答案传递。"""
import base64
from functools import partial
import json
import shutil
import subprocess
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from ocs_proxy.question_images import prepare_ocs_images
from ocs_proxy.template import build_template
from test_completion import WORKER
import test_native_ocs as native
import test_proxy


# 模拟 OCS 优化后的五张图片，用不同的内容检测错位和重复。
IMAGES = ["data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes([n]) * 8).decode()
          for n in range(1, 6)]


def image_url(protocol, part):
    if protocol == "chat":
        return part["image_url"]["url"]
    if protocol == "responses":
        return part["image_url"]
    if protocol == "anthropic":
        source = part["source"]
        return f"data:{source['media_type']};base64,{source['data']}"
    blob = part["inlineData"]
    return f"data:{blob['mimeType']};base64,{blob['data']}"


def compact(text):
    return "".join(text.split())


@unittest.skipUnless(shutil.which("node"), "需要 Node.js 执行导出的 OCS 模板")
class TemplateFlow(unittest.TestCase):
    def setUp(self):
        self.http = test_proxy.ProxyTests()
        self.addCleanup(self.http.doClassCleanups)
        self.http.setUpClass()
        self.http.setUp()

    def call_target(self, item, body, target, answer):
        self.http.up.reply = 200, native.reply(target, answer), "application/json"
        code, reply = self.http.call(urlsplit(item["url"]).path, body, item["headers"])
        self.assertEqual(code, 200, reply)
        return reply

    def check_handlers(self, item, replies, env, expected):
        _, answers = native.run_wrapper(item, replies, env)
        self.assertEqual(answers, [["", expected, {"ai": True}]] * len(native.ROUTES))


class OCSFlow(TemplateFlow):
    @unittest.skipUnless((WORKER / "utils.ts").is_file(), "需要本地 OCS 源码")
    def test_wrapped_choices_reach_ocs_letter_resolver(self):
        received = []
        cases = [("single", "答案：B"), ("single", "（Ｂ）"),
                 ("multiple", '["A","C"]'), ("multiple", "ＡＣ")]
        for source, (kind, raw) in zip(native.ROUTES, cases, strict=True):
            env = {"type": kind, "title": "选择季节", "options": "春季\n夏季\n秋季\n冬季"}
            item, = json.loads(build_template(self.http.port, "local-token", source, "demo"))
            request, _ = native.run_wrapper(item, [], env)
            self.http.use(source)
            response = self.call_target(item, request, source, raw)
            _, (result,) = native.run_wrapper(item, [response], env)
            received.append(result[1])
        script = r"""
            import {readFileSync} from 'node:fs';
            import {stripTypeScriptTypes} from 'node:module';
            const [source, answers] = JSON.parse(readFileSync(0, 'utf8'));
            const code = stripTypeScriptTypes(source.replace(/^import .+;$/gm, ''));
            const {resolvePlainAnswer} = await import('data:text/javascript;base64,' + Buffer.from(code).toString('base64'));
            process.stdout.write(JSON.stringify(answers.map(resolvePlainAnswer)));
        """
        source = (WORKER / "utils.ts").read_text(encoding="utf-8-sig")
        run = subprocess.run(["node", "--input-type=module", "-e", script], input=json.dumps([source, received]),
                             capture_output=True, encoding="utf-8", timeout=10, check=True)
        self.assertEqual(json.loads(run.stdout), ["B", "B", "AC", "AC"])

    def test_inequalities_in_different_blanks_survive_the_exported_handler(self):
        env = {"type": "completion", "title": "填写 __ 和 __"}
        for source in native.ROUTES:
            with self.subTest(source=source):
                item, = json.loads(build_template(self.http.port, "local-token", source, "demo"))
                body, _ = native.run_wrapper(item, [], env)
                self.http.use(source)
                reply = self.call_target(item, body, source, '["x<y","u>v"]')
                _, (result,) = native.run_wrapper(item, [reply], env)
                self.assertIsNotNone(result)
                self.assertEqual(json.loads(result[1]), ["x<y", "u>v"])

    def test_exported_templates_after_switching(self):
        http = self.http
        fetch = Mock(return_value=("image/png", b"\x89PNG\r\n\x1a\n" + bytes(8)))
        cases = [
            ("single", "A " + native.URL + "\nB 其他", "A", "A"),
            ("completion", "", "1. 春天\n2. 秋天", '["春天","秋天"]'),
        ]
        with patch("ocs_proxy.proxy.prepare_ocs_images", partial(prepare_ocs_images, fetch=fetch)):
            for source in native.ROUTES:
                item, = json.loads(build_template(http.port, "local-token", source, "demo-model"))
                for kind, options, text, expected in cases:
                    title = "选择 [图片1]" if options else "请填写 __ 和 __ [图片1] " + native.URL
                    env = {"type": kind, "suggestion_title": title, "options": options, "images": [native.INLINE]}
                    body, _ = native.run_wrapper(item, [], env)
                    replies = []
                    for target, (path, _, _) in native.ROUTES.items():
                        with self.subTest(source=source, target=target, kind=kind):
                            overlay = {"temperature": 0.1}
                            if target == "genai":
                                overlay = {"generationConfig": overlay}
                            http.use(target, ocs_prompt="测试{{type}}", ocs_bodies={target: overlay})
                            replies.append(self.call_target(item, body, target, text))
                            sent_path, headers, sent = http.up.received[-1]
                            self.assertEqual(sent_path, "/gateway" + path.replace("demo-model", "fixed"))
                            self.assertNotIn("local-token", str(headers))
                            self.assertNotIn("ocs_context", sent)
                            self.assertEqual(sent.get("generationConfig", sent)["temperature"], 0.1)
                            for value in ("测试" + kind, native.JPEG, "iVBORw0KGgo"):
                                self.assertIn(value, str(sent))
                            self.assertNotIn(native.URL, str(sent))
                    with self.subTest(source=source, kind=kind):
                        self.check_handlers(item, replies, env, expected)
        self.assertEqual(fetch.call_count, len(native.ROUTES) ** 2 * len(cases))


class QuestionImagesFlow(TemplateFlow):
    def check_upstream(self, target, body, title, options, owners):
        field = {"responses": "input", "genai": "contents"}.get(target, "messages")
        user = body[field][-1]
        self.assertEqual(user["role"], "user")
        parts = user["parts" if target == "genai" else "content"]
        question = compact(parts[0]["text"])
        fragments = ["题干", title, *(f"{letter}. {value}" for letter, value in zip("ABCD", options))]
        offset = 0
        for fragment in fragments:
            text = compact(fragment)
            self.assertIn(text, question[offset:])
            offset = question.index(text, offset) + len(text)

        indexes = [i for i, part in enumerate(parts) if "text" not in part]
        self.assertEqual([image_url(target, parts[i]) for i in indexes], IMAGES)
        for number, (index, owner) in enumerate(zip(indexes, owners, strict=True), 1):
            self.assertGreater(index, 1)
            label = compact(parts[index - 1]["text"])
            self.assertIn(f"[图片{number}]", label)
            self.assertIn(compact(owner), label)

    def exercise(self, kind, title, options, owners, answer):
        env = {"type": kind, "suggestion_title": title, "suggestion_options": "\n".join(options), "images": IMAGES}
        for source in native.ROUTES:
            item, = json.loads(build_template(self.http.port, "local-token", source, "demo-model"))
            body, _ = native.run_wrapper(item, [], env)
            replies = []
            for target in native.ROUTES:
                with self.subTest(source=source, target=target):
                    self.http.use(target)
                    replies.append(self.call_target(item, body, target, answer))
                    self.check_upstream(target, self.http.up.received[-1][2], title, options, owners)
            with self.subTest(source=source):
                self.check_handlers(item, replies, env, answer)

    def test_picture_only_single(self):
        self.exercise("single", " [图片1] ", [" [图片2] ", " [图片3] ", " [图片4] ", " [图片5] "],
                      ["题干", "选项 A", "选项 B", "选项 C", "选项 D"], "B")

    def test_mixed_multiple(self):
        self.exercise("multiple", "比较 [图片1] 和 [图片2]，选择相符的图形",
                      ["[图片3]", "都不相符", "旋转后 [图片4]", "[图片5]"],
                      ["题干", "题干", "选项 A", "选项 C", "选项 D"], "AC")
