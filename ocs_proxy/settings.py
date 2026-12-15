"""服务商配置、上游 URL 规则和 Windows 用户级加密存储。"""
import ctypes
import json
import os
import re
import sys
import tempfile
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote_plus, urlencode, urlsplit, urlunsplit

from . import HTTP_PRODUCT, PROTOCOLS
from .model_params import apply_model_params, validate_params
from .questions import DEFAULT_PROMPT, LAYOUT_PROMPT, PREVIOUS_PROMPT, default_body, validate_template


BASES = {
    "chat": "https://api.openai.com",
    "responses": "https://api.openai.com",
    "anthropic": "https://api.anthropic.com",
    "genai": "https://generativelanguage.googleapis.com",
}
PATHS = {"chat": "chat/completions", "responses": "responses", "anthropic": "messages"}
AUTH = {
    "auto": "自动（按协议）", "bearer": "Authorization · Bearer",
    "x-api-key": "x-api-key", "x-goog-api-key": "x-goog-api-key",
    "api-key": "api-key", "query": "查询参数 key", "none": "不添加密钥",
}
DEFAULT_REFERER = "https://mooc1.chaoxing.com/"
HOME = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
SETTINGS = HOME / "settings.dpapi"
FORBIDDEN = {"host", "content-length", "transfer-encoding", "connection", "upgrade",
             "proxy-authorization", "accept-encoding", "content-type", "expect"}


def check_url(value):
    try:
        u = urlsplit(value)
        if (u.scheme not in ("http", "https") or not u.hostname or u.port == 0
                or u.username is not None or u.fragment or "\\" in value
                or not re.fullmatch(r"[!-~]+", value)):
            raise ValueError
        return u
    except ValueError:
        raise ValueError("请填写有效的 HTTP(S) 地址，中文或空格需做 URL 编码。") from None


def check_headers(headers):
    if not isinstance(headers, dict):
        raise ValueError("附加请求头应为 JSON 对象。")
    for k, v in headers.items():
        if (not re.fullmatch(r"[A-Za-z0-9_-]+", k) or k.lower() in FORBIDDEN
                or not isinstance(v, str) or not re.fullmatch(r"[ -~]*", v)):
            raise ValueError("请检查附加请求头名称及值，不能修改 Host、长度等传输字段。")


def genai_path(model, stream=False):
    name = model.removeprefix("models/")
    if not name or name in (".", ".."):
        raise ValueError("请填写 Gemini 模型名。")
    action = "streamGenerateContent" if stream else "generateContent"
    return "models/" + quote(name, safe="-._~") + ":" + action


@dataclass(frozen=True)
class Provider:
    name: str = "我的服务商"
    protocol: str = "chat"
    url: str = BASES["chat"]
    key: str = field(default="", repr=False)
    model: str = ""
    auth: str = "auto"
    exact: bool = False
    headers: dict = field(default_factory=dict, repr=False)
    ocs_prompt: str = field(default=DEFAULT_PROMPT, repr=False)
    ocs_bodies: dict = field(default_factory=dict, repr=False)
    model_params: dict = field(default_factory=dict, repr=False)

    def validate(self, *, ready=True):
        if not self.name.strip() or len(self.name) > 60:
            raise ValueError("请填写服务商名称，最多 60 个字符。")
        if self.protocol not in PROTOCOLS or self.auth not in AUTH:
            raise ValueError("请检查接口协议和认证方式。")
        u = check_url(self.url)
        if not self.exact:
            path = u.path.rstrip("/")
            for protocol, suffix in PATHS.items():
                if protocol != self.protocol and path.endswith("/" + suffix):
                    raise ValueError("完整地址与所选协议不符，请检查接口路径，或勾选「使用完整地址」。")
            if self.protocol != "genai" and path.endswith((":generateContent", ":streamGenerateContent")):
                raise ValueError("此地址看起来是 Gemini 原生接口，请检查协议。")
        if any(k.lower() in ("key", "api_key", "api-key", "access_token") for k, _ in
               parse_qsl(u.query, keep_blank_values=True)):
            raise ValueError("请把密钥填到 API Key 栏，查询参数可在认证方式中选 key。")
        if ready and self.auth != "none" and not self.key:
            raise ValueError("请填写 API Key。若服务无需密钥，请将认证方式设为「不添加密钥」。")
        if self.key and not re.fullmatch(r"[!-~]+", self.key):
            raise ValueError("API Key 应为可打印的英文字符，请去掉空格和 Bearer 前缀。")
        check_headers(self.headers)
        if not isinstance(self.ocs_prompt, str) or not isinstance(self.ocs_bodies, dict):
            raise ValueError("请检查 OCS 提示词和请求体配置。")
        for protocol, body in self.ocs_bodies.items():
            validate_template(protocol, body)
        if not isinstance(self.model_params, dict):
            raise ValueError("请检查模型参数设置。")
        for protocol, params in self.model_params.items():
            validate_params(protocol, params)
        if self.model_params.get(self.protocol):
            sample = default_body(self.protocol)
            sample.update(deepcopy(self.ocs_bodies.get(self.protocol, {})))
            apply_model_params(self, sample)
        self.endpoint(self.model or "model")

    def validate_model(self, *, required=True):
        # 在使用模型时检查，旧版保存的完整地址仍可打开并修正。
        if not self.model.strip():
            if required:
                raise ValueError("请先填写模型名。")
            return
        if self.model == "ocs-local":
            raise ValueError("ocs-local 是本地题库占位符，请填写服务商的实际模型名。")
        if self.protocol == "genai":
            genai_path(self.model)

    def endpoint(self, model, stream=False):
        """生成实际请求地址，预览时不注入认证参数。"""
        base = check_url(self.url)
        path = base.path.rstrip("/")
        gemini = self.protocol == "genai"
        if self.exact:
            path = base.path or "/"
        elif gemini and re.search(r":(?:streamGenerateContent|generateContent)$", path):
            pass
        elif not gemini and path.endswith("/" + PATHS[self.protocol]):
            pass
        else:
            if not re.search(r"/v\d+(?:beta\d*|alpha\d*)?$", path):
                path += "/v1beta" if gemini else "/v1"
            path += "/" + (genai_path(model, stream) if gemini else PATHS[self.protocol])
        query = base.query
        if gemini:
            path = re.sub(r":(?:streamGenerateContent|generateContent)(?=/?$)",
                          ":streamGenerateContent" if stream else ":generateContent", path)
            # 只改动流式开关，保留网关其他参数的原始编码、顺序和重复键。
            parts = []
            for item in query.split("&") if query else ():
                key, _, value = item.partition("=")
                if unquote_plus(key) == "alt" and (stream or unquote_plus(value) == "sse"):
                    continue
                parts.append(item)
            if stream:
                parts.append("alt=sse")
            query = "&".join(parts)
        path = path.replace("{model}", quote(model.removeprefix("models/"), safe=""))
        return urlunsplit(base._replace(path=path, query=query))

    def request_info(self, model, stream=False):
        url = self.endpoint(model, stream)
        headers = {"content-type": "application/json", "user-agent": f"{HTTP_PRODUCT}/1.0",
                   "accept": "text/event-stream" if stream else "application/json"}
        if self.protocol == "anthropic":
            headers["anthropic-version"] = "2023-06-01"
        auth = self.auth
        if auth == "auto":
            auth = {"anthropic": "x-api-key", "genai": "x-goog-api-key"}.get(self.protocol, "bearer")
        if auth == "bearer":
            headers["authorization"] = "Bearer " + self.key
        elif auth == "query":
            url += ("&" if "?" in url else "?") + urlencode({"key": self.key})
        elif auth != "none":
            headers[auth] = self.key
        headers.update({k.lower(): v for k, v in self.headers.items()})
        return url, headers


MISSING_IMAGE_POLICIES = {"continue": "继续发送并提醒", "all": "全部缺图时停止", "any": "任一缺图就停止"}


@dataclass(frozen=True)
class Settings:
    providers: list[Provider] = field(default_factory=list)
    active: int = 0
    port: int = 8000
    token: str = field(default="", repr=False)
    referer: str = DEFAULT_REFERER
    timeout: int = 90
    log_directory: str = ""
    auto_save_logs: bool = False
    ocs_retries: int = 2
    ask_save_logs_on_exit: bool = True
    missing_images: str = "continue"
    merge_ocs: bool = False

    @property
    def history_folder(self):
        return Path(self.log_directory) if self.log_directory else HOME / "logs"

    @property
    def current(self):
        return self.providers[self.active]

    def validate(self):
        if type(self.merge_ocs) is not bool:
            raise ValueError("请检查 OCS 重复请求合并设置。")
        if not isinstance(self.missing_images, str) or self.missing_images not in MISSING_IMAGE_POLICIES:
            raise ValueError("请选择有效的 OCS 缺图处理方式。")
        if (type(self.auto_save_logs) is not bool or type(self.ask_save_logs_on_exit) is not bool
                or not isinstance(self.log_directory, str)
                or "\0" in self.log_directory or (self.log_directory and not Path(self.log_directory).is_absolute())):
            raise ValueError("请检查日志保存方式和目录。")
        if not 1 <= self.port <= 65535:
            raise ValueError("端口应为 1 至 65535。")
        if not 5 <= self.timeout <= 600:
            raise ValueError("上游超时应为 5 至 600 秒。")
        if type(self.ocs_retries) is not int or not 0 <= self.ocs_retries <= 5:
            raise ValueError("OCS 最多重试次数应为 0 至 5 的整数。")
        if self.token and not re.fullmatch(r"[!-~]+", self.token):
            raise ValueError("本地令牌请使用不含空格的英文字符、数字或符号。")
        if self.referer:
            check_url(self.referer)
        if self.providers and not 0 <= self.active < len(self.providers):
            raise ValueError("当前服务商无效。")
        if len({p.name.casefold() for p in self.providers}) != len(self.providers):
            raise ValueError("已有同名服务商，请换个名称。")
        for p in self.providers:
            p.validate()
            if self.token and self.token == p.key:
                raise ValueError("请为本地令牌设置不同于上游 API Key 的值。")
            u = urlsplit(p.url)
            if u.hostname in ("localhost", "127.0.0.1", "::1") and (
                    u.port or (443 if u.scheme == "https" else 80)) == self.port:
                raise ValueError("上游地址指向了代理自身，请修改端口或服务商地址。")


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _protect(data: bytes, decrypt=False) -> bytes:
    if sys.platform != "win32":
        raise OSError("加密配置需要 Windows DPAPI。")
    buf = ctypes.create_string_buffer(data)
    src, dst = _Blob(len(data), ctypes.addressof(buf)), _Blob()
    lib = ctypes.WinDLL("crypt32", use_last_error=True)
    func = lib.CryptUnprotectData if decrypt else lib.CryptProtectData
    if not func(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.data))


def save(settings: Settings, path=SETTINGS):
    settings.validate()
    encrypted = _protect(json.dumps(asdict(settings), ensure_ascii=False).encode("utf-8"))
    f = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(f.name)
    try:
        with f:
            f.write(encrypted)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def load(path=SETTINGS):
    if not path.exists():
        return Settings()
    data = json.loads(_protect(path.read_bytes(), decrypt=True))
    # 只升级完全未修改的旧内置提示词。加载本身不回写配置。
    for provider in data["providers"]:
        if isinstance(provider, dict) and provider.get("ocs_prompt") in (PREVIOUS_PROMPT, LAYOUT_PROMPT):
            del provider["ocs_prompt"]
    data["providers"] = [Provider(**p) for p in data["providers"]]
    settings = Settings(**data)
    settings.validate()
    return settings
