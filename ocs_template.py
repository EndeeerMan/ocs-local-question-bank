"""Generate the OCS custom wrapper. Only the loopback token belongs in this JSON."""

import json

from app_info import APP_NAME
from proxy import local_url


# OCS executes a top-level field handler with the current question environment.
# Keep these functions static. Neither credentials nor question text become JS source.
_EXTRACT = r"""return env => {
  const images = Array.isArray(env.images) ? env.images.slice() : [];
  const optimized = images.length > 0;
  const links = new Map();
  function extract(text) {
    return text.replace(/\bhttps?:\/\/[^\s<>"'\\()\[\]{}一-鿿\u3000-\u303f\uff00-\uffef]+/gi, raw => {
      const url = raw.replace(/[.,;!]+$/, '');
      let parsed;
      try { parsed = new URL(url); } catch { return raw; }
      if (parsed.username || parsed.password) return '[已忽略带凭据的链接]';
      const cxImage = /(^|\.)chaoxing\.com$/i.test(parsed.hostname) &&
        /^\/star3\/origin\/[^/]+/i.test(parsed.pathname);
      if (!cxImage && !/\.(png|jpe?g|gif|webp)$/i.test(parsed.pathname)) return raw;
      if (!links.has(url)) links.set(url, images.push(url));
      return ' [图片' + links.get(url) + '] ' + raw.slice(url.length);
    });
  }
  const title = extract((optimized && env.suggestion_title) || env.title || '');
  const options = extract((optimized && env.suggestion_options) || env.options || '');
"""

# The two fields run independently in OCS. Share the numbering algorithm but never
# include a second copy of the images in the context used by the proxy's prompt.
_CONTEXT = _EXTRACT + """  return {type:env.type || 'unknown', title, options};
}"""

# Only constants below enter the JS source. Protocol-specific snippets produce
# native text and image parts directly, without sending an extra conversion prompt.
_PARTS = {
    "chat": ("messages", "content", "{type:'text', text}",
             "{type:'image_url', image_url:{url}}"),
    "responses": ("input", "content", "{type:'input_text', text}",
                  "{type:'input_image', image_url:url}"),
    "anthropic": ("messages", "content", "{type:'text', text}",
                  "{type:'image', source:mime ? {type:'base64', media_type:mime, data} : {type:'url', url}}"),
    "genai": ("contents", "parts", "{text}",
              "mime ? {inlineData:{mimeType:mime, data}} : {fileData:{fileUri:url}}"),
}
_CONTENT = r"""  const asText = text => (%s);
  const text = [env.type, title, options].filter(Boolean).join('\n');
  const content = [asText(text)];
  images.forEach((url, i) => {
    if (optimized && i < env.images.length) {
      if (typeof url !== 'string' || !/^data:image\/(png|jpeg|gif|webp);base64,.+/i.test(url)) return;
      const types = {'/9j/':'jpeg', 'R0lGOD':'gif', 'UklGR':'webp'};
      url = url.replace(/^data:image\/png;base64,(\/9j\/|R0lGOD|UklGR)/,
        (_, sig) => 'data:image/' + types[sig] + ';base64,' + sig);
    }
    const mime = /^data:([^;]+);base64,/i.exec(url)?.[1];
    const data = mime && url.slice(url.indexOf(',') + 1);
    content.push(asText('[图片' + (i + 1) + ']'), %s);
  });
  return [{role:'user', %s:content}];
}"""

# Only accept final visible text. Ignore hidden reasoning and truncated replies.
_READ = {
    "chat": """  const choice = res.choices?.[0];
  if (choice?.finish_reason && choice.finish_reason !== 'stop') return;
  const value = choice?.message?.content;
  const text = typeof value === 'string' ? value : read(value, 'text');""",
    "responses": """  if (res.status && res.status !== 'completed') return;
  const messages = Array.isArray(res.output) ? res.output.filter(m => m?.type === 'message') : [];
  if (messages.some(m => m.status && m.status !== 'completed')) return;
  const text = messages.map(m => read(m.content, 'output_text')).join('') || res.output_text;""",
    "anthropic": """  if (res.stop_reason && !['end_turn','stop_sequence'].includes(res.stop_reason)) return;
  const text = read(res.content, 'text');""",
    "genai": """  const candidate = res.candidates?.[0];
  if (candidate?.finishReason && candidate.finishReason !== 'STOP') return;
  const text = read(candidate?.content?.parts);""",
}

# OCS renders answers as HTML and turns image links into <img> elements.
_ANSWER = r"""return res => {
  if (!res || res.error) return;
  const read = (parts, type) => Array.isArray(parts) ? parts
    .filter(p => p && !p.thought && p.type === type && typeof p.text === 'string')
    .map(p => p.text).join('') : '';
%s
  if (typeof text !== 'string' || !text.trim()) return;
  if (/<[a-z!\/][^>]*>|https?:\/\/\S+\.(png|jpe?g|gif|bmp|webp|svg)/i.test(text)) return;
  return ['', text.trim(), {ai:true}];
}"""


def build_template(port: int, token: str, protocol: str = "chat", model: str = "") -> str:
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("端口必须是 1 至 65535 的整数。")
    if "\r" in token or "\n" in token:
        raise ValueError("本地令牌不能包含换行。")
    if protocol not in _PARTS:
        raise ValueError("不支持该 OCS 接口。")
    field, parts_key, text_part, image_part = _PARTS[protocol]
    content = _EXTRACT + _CONTENT % (text_part, image_part, parts_key)
    data = {field: {"handler": content}, "ocs_context": {"handler": _CONTEXT}}
    headers = {}
    if protocol == "genai":
        headers["X-OCS-Proxy"] = "1"
    else:
        data.update(model="ocs-local", stream=False)
    if protocol == "anthropic":
        data["max_tokens"] = 4096
    if token:
        key = {"anthropic": "x-api-key", "genai": "x-goog-api-key"}.get(protocol, "Authorization")
        headers[key] = f"Bearer {token}" if key == "Authorization" else token
    wrapper = {
        "name": APP_NAME,
        "url": local_url(port, protocol, model),
        "method": "post",
        "type": "GM_xmlhttpRequest",
        "responseType": "json",
        "headers": headers,
        "data": data,
        "handler": _ANSWER % _READ[protocol],
    }
    return json.dumps([wrapper], ensure_ascii=False, indent=2)
