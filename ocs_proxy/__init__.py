"""OCS 本地题库的程序标识、资源位置和协议字段。"""
from pathlib import Path


APP_NAME = "OCS本地题库"
HTTP_PRODUCT = "OCSLocalQuestionBank"  # HTTP 产品标识须使用 ASCII。

APP_ICON = Path(__file__).with_name("app.ico")

PROTOCOLS = {
    "chat": "OpenAI Chat Completions",
    "responses": "OpenAI Responses",
    "anthropic": "Anthropic Messages",
    "genai": "Google GenAI · Gemini",
}

CONTENT_FIELDS = {
    "chat": ("messages", "content"),
    "responses": ("input", "content"),
    "anthropic": ("messages", "content"),
    "genai": ("contents", "parts"),
}
