import json
import base64
import codecs
import os
import re
import unicodedata
from pathlib import Path
from typing import Callable

import requests

from context_usage import context_window_for_model, normalize_context_usage

BASE_URL = "https://openrouter.ai/api/v1"
DOUBAO_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
CHAT_COMPLETIONS_PATH = "/chat/completions"
DEFAULT_MODEL = "openai/gpt-5.2"
DEFAULT_OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
TIMEOUT_SECONDS = 60
TITLE_SYSTEM_PROMPT = (
    "你是标题助手。请把输入内容压缩成简洁精炼的中文主题短语，优先使用4-8个字的名词短语，"
    "例如把“用户需要介绍好吃的”压缩成“美食推荐”。"
    "只输出标题本身，不要引号，不要标点，不要句子。"
    "绝对不要回答问题，不要解释，不要续写，不要输出“X是……”这类回答句。"
)
DOUBAO_MODEL_MAP = {
    "doubao-2.0-pro": "doubao-seed-2-0-pro-260215",
    "doubao-2.0-lite": "doubao-seed-2-0-lite-260215",
    "doubao-2.0-mini": "doubao-seed-2-0-mini-260215",
}
OPENROUTER_IMAGE_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif",
}
OPENROUTER_TEXT_EXTENSIONS = {".txt", ".text", ".md", ".markdown", ".csv", ".tsv",
                             ".log", ".rst", ".json", ".yaml", ".yml", ".xml"}
AttachmentContent = tuple[str, str, bytes | str]
MAX_OPENROUTER_ATTACHMENT_BYTES = 32 * 1024 * 1024


class DoubaoError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def _doubao_headers() -> dict[str, str]:
    key = os.environ.get("ARK_API_KEY", "").strip()
    if not key:
        raise DoubaoError("未配置 ARK_API_KEY")
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def _check_doubao_response(response) -> None:
    status = response.status_code
    if status < 400:
        return
    code = ""
    try:
        body = response.json()
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            code = error.get("code")
    except (ValueError, AttributeError):
        pass
    if status == 401:
        raise DoubaoError("豆包请求失败：401 未授权，ARK_API_KEY 无效或未启用")
    if status == 403 and code == "AccountOverdueError":
        raise DoubaoError("豆包请求失败：403 方舟账户欠费（AccountOverdueError）")
    if status == 403:
        raise DoubaoError("豆包请求失败：403 方舟服务访问被拒绝")
    raise DoubaoError(f"豆包请求失败：HTTP {status}", retryable=status in (408, 429) or status >= 500)


class AttachmentReadError(ValueError):
    def __init__(self, failures: list[tuple[str, str]], *, over_budget: bool = False) -> None:
        self.failed_paths = {path for path, _ in failures}
        messages = [message for _, message in failures]
        if over_budget:
            messages.append("所选附件的总大小超出本次请求的附件容量")
        super().__init__("；".join(messages))


class _AttachmentBudgetExceeded(ValueError):
    pass


def is_openrouter_claude_model(model: str) -> bool:
    return str(model or "").strip().casefold().startswith("anthropic/claude")


def _decode_text_attachment(data: bytes) -> str:
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encodings = ("utf-16",)
    elif data.startswith(codecs.BOM_UTF8):
        encodings = ("utf-8-sig",)
    else:
        encodings = ("utf-8", "gb18030")
    for encoding in encodings:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if not all(char.isprintable() or char in "\t\r\n"
                   or unicodedata.category(char).startswith("Z") for char in text):
            break
        # Legacy decoding accepts arbitrary high bytes as well as real Chinese text.
        if (encoding == "gb18030" and text.strip()
                and not re.search(r"[\u3400-\u9fff\U00020000-\U000323af]", text)):
            break
        if text:
            return text
    raise ValueError("附件不是可读的 UTF-8、带 BOM 的 UTF-16 或 GB18030 文本")


def read_openrouter_claude_attachments(
    model: str, attachments: list[dict], *, byte_budget: int = MAX_OPENROUTER_ATTACHMENT_BYTES,
) -> list[AttachmentContent]:
    """Check every selected file before the send commits the editor draft."""
    prepared = []
    failures = []
    total = 0
    over_budget = False
    model_id = model.partition(":")[0].casefold()
    for attachment in attachments:
        path = Path(str(attachment["path"]))
        name = Path(str(attachment.get("name") or path.name)).name
        try:
            mime, data, size = _read_openrouter_claude_attachment(model, model_id, path, name, byte_budget)
        except _AttachmentBudgetExceeded:
            over_budget = True
            continue
        except ValueError as exc:
            failures.append((str(attachment["path"]), str(exc)))
            continue
        total += size
        if total > byte_budget:
            over_budget = True
        if not over_budget:
            prepared.append((name, mime, data))
    if failures or over_budget:
        raise AttachmentReadError(failures, over_budget=over_budget)
    return prepared


def _read_openrouter_claude_attachment(model: str, model_id: str, path: Path,
                                      name: str, byte_budget: int) -> tuple[str, bytes | str, int]:
    extension = path.suffix.casefold()
    mime = OPENROUTER_IMAGE_MIME.get(extension)
    if mime is not None:
        if re.match(r"anthropic/claude-(?:instant|[12](?:[.-]|$))", model_id):
            raise ValueError(f"模型 {model} 不支持图片附件：{name}")
    elif extension == ".pdf":
        mime = "application/pdf"
    elif extension in OPENROUTER_TEXT_EXTENSIONS:
        mime = "text/plain"
    else:
        raise ValueError(f"附件 {name} 的扩展名 {extension or '缺失'} 不受支持")
    try:
        with path.open("rb") as handle:
            data = handle.read(byte_budget + 1)
    except OSError as exc:
        raise ValueError(f"无法读取附件 {name}：{exc.strerror or '读取失败'}") from exc
    if len(data) > byte_budget:
        raise _AttachmentBudgetExceeded
    size = len(data)
    if not data:
        raise ValueError(f"附件 {name} 没有内容")
    if mime == "text/plain":
        try:
            data = _decode_text_attachment(data)
        except ValueError as exc:
            raise ValueError(f"文本附件 {name} 的编码无效，请保存为 UTF-8、带 BOM 的 UTF-16 或 GB18030") from exc
    return mime, data, size


def _attachment_parts(attachments: list[AttachmentContent]) -> list[dict]:
    parts = []
    for name, mime, data in attachments:
        if mime == "text/plain":
            parts.append({"type": "text", "text": f"附件：{name}\n\n{data}"})
            continue
        uri = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
        if mime == "application/pdf":
            # OpenRouter chooses native parsing when available, then OCR.
            parts.append({"type": "file", "file": {"filename": name, "file_data": uri}})
        else:
            parts.append({"type": "image_url", "image_url": {"url": uri}})
    return parts


def is_doubao_model(model: str | None) -> bool:
    return str(model or "").strip() in DOUBAO_MODEL_MAP


def resolve_doubao_model(model: str | None) -> str:
    return DOUBAO_MODEL_MAP.get(str(model or "").strip(), "")


class ChatClient:
    def __init__(self, api_key: str, base_url: str = BASE_URL, model: str = DEFAULT_MODEL, timeout: int = TIMEOUT_SECONDS) -> None:
        self.api_key = str(api_key or "").strip() or DEFAULT_OPENROUTER_API_KEY
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.last_context_usage = None

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "http://localhost",
            "X-Title": "Accessible ChatGPT Desktop",
        }

    def _build_messages(self, user_text: str, history_turns: list[dict] | None = None) -> list[dict]:
        messages = [
            {
                "role": "system",
                "content": "请使用 Markdown 格式回答，尽量使用标题、段落、列表等结构化格式。不要使用任何表情符号（emoji）。",
            },
        ]
        history_budget = MAX_OPENROUTER_ATTACHMENT_BYTES
        for turn in history_turns or []:
            q = str(turn.get("question") or "").strip()
            a = str(turn.get("answer_md") or "").strip()
            files = turn.get("attachments") if is_openrouter_claude_model(self.model) else None
            if isinstance(files, list) and files:
                parts = [{"type": "text", "text": q or "请读取并说明所附文件的内容。"}]
                for file in files:
                    if not isinstance(file, dict) or file.get("direction") == "incoming":
                        continue
                    name = Path(str(file.get("name") or file.get("path") or "附件")).name
                    try:
                        if not file.get("path") or file.get("status") == "failed":
                            raise ValueError("附件不可读取")
                        prepared = read_openrouter_claude_attachments(self.model, [file], byte_budget=history_budget)
                    except ValueError as exc:
                        parts.append({"type": "text", "text": f"历史附件 {name} 不可读取：{exc}"})
                    else:
                        data = prepared[0][2]
                        history_budget = max(0, history_budget - (len(data) if isinstance(data, bytes) else len(data.encode("utf-8"))))
                        parts.extend(_attachment_parts(prepared))
                messages.append({"role": "user", "content": parts})
            elif q:
                messages.append({"role": "user", "content": q})
            if a:
                messages.append({"role": "assistant", "content": a})
        messages.append({"role": "user", "content": user_text})
        return messages

    def stream_chat(self, user_text: str, on_delta: Callable[[str], None], history_turns: list[dict] | None = None,
                    *, attachments: list[AttachmentContent] | None = None) -> str:
        self.last_context_usage = None
        messages = self._build_messages(user_text, history_turns=history_turns)
        if attachments:
            if not is_openrouter_claude_model(self.model):
                raise ValueError(f"模型 {self.model} 的当前发送路径不支持这些附件")
            parts = [{"type": "text", "text": user_text or "请读取并说明所附文件的内容。"}]
            parts.extend(_attachment_parts(attachments))
            messages[-1]["content"] = parts
        if is_doubao_model(self.model):
            return self._stream_doubao_request(messages, on_delta)
        need_web = (not attachments or bool(user_text.strip())) and self._should_use_web(user_text)
        if not need_web:
            answer = self._stream_request(self.model, messages, on_delta)
        else:
            # 本轮按需开启联网。优先 online 变体，失败则回退 plugins:web。
            try:
                answer = self._stream_request(f"{self.model}:online", messages, on_delta)
            except RuntimeError as online_err:
                try:
                    answer = self._stream_request(self.model, messages, on_delta, plugins=[{"id": "web"}])
                except RuntimeError:
                    raise online_err

        if attachments and not answer.strip():
            raise RuntimeError("附件请求未返回回答，请重试。")
        return answer

    @staticmethod
    def is_no_endpoint_error(error_text: str, model: str | None = None) -> bool:
        txt = str(error_text or "")
        if "HTTP 404" not in txt:
            return False
        if "No endpoints found for" not in txt:
            return False
        if model:
            return re.search(re.escape(model), txt) is not None
        return True

    @staticmethod
    def _first_choice(data: dict) -> dict:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return {}
        first = choices[0]
        return first if isinstance(first, dict) else {}

    @staticmethod
    def _extract_title_text(data: object) -> str:
        message = ChatClient._first_choice(data).get("message") if isinstance(data, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise ValueError("Invalid title response")
        text = content.strip()
        if not text:
            return ""
        return text.splitlines()[0][:40]

    def _stream_request(self, model: str, messages: list[dict], on_delta: Callable[[str], None], plugins: list[dict] | None = None) -> str:
        url = f"{self.base_url}{CHAT_COMPLETIONS_PATH}"
        payload = {
            "model": model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if plugins:
            payload["plugins"] = plugins

        parts: list[str] = []
        try:
            with requests.post(url, headers=self._headers(), json=payload, timeout=self.timeout, stream=True) as resp:
                if resp.status_code == 401:
                    raise RuntimeError("请求失败：401 未授权。请检查 OPENROUTER_API_KEY。")
                if resp.status_code >= 400:
                    raise RuntimeError(f"请求失败：HTTP {resp.status_code}。{self._extract_error_detail(resp)}")

                for raw_line in resp.iter_lines(decode_unicode=False):
                    if not raw_line:
                        continue
                    line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else str(raw_line)
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    self._capture_usage(obj)
                    delta = self._first_choice(obj).get("delta", {}).get("content", "")
                    if delta:
                        parts.append(delta)
                        on_delta(delta)
        except requests.Timeout as exc:
            raise RuntimeError("请求超时：60 秒内未完成，请稍后重试。") from exc
        except requests.RequestException as exc:
            raise RuntimeError(f"网络请求失败：{exc}") from exc

        return "".join(parts)

    def _stream_doubao_request(self, messages: list[dict], on_delta: Callable[[str], None]) -> str:
        resolved_model = resolve_doubao_model(self.model)
        url = f"{DOUBAO_BASE_URL}{CHAT_COMPLETIONS_PATH}"
        payload = {
            "model": resolved_model,
            "messages": messages,
            "stream": True,
        }
        headers = _doubao_headers()

        parts: list[str] = []
        try:
            with requests.post(url, headers=headers, json=payload, timeout=self.timeout, stream=True) as resp:
                _check_doubao_response(resp)

                for raw_line in resp.iter_lines(decode_unicode=False):
                    if not raw_line:
                        continue
                    line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else str(raw_line)
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    self._capture_usage(obj)
                    delta = self._first_choice(obj).get("delta", {}).get("content", "")
                    if delta:
                        parts.append(delta)
                        on_delta(delta)
        except requests.Timeout:
            raise DoubaoError("豆包请求超时，请稍后重试", retryable=True) from None
        except requests.RequestException:
            raise DoubaoError("豆包网络请求失败，请稍后重试", retryable=True) from None

        if not parts:
            raise RuntimeError("豆包未返回任何内容。")
        return "".join(parts)

    def _capture_usage(self, obj: dict) -> None:
        usage = obj.get("usage") if isinstance(obj, dict) else None
        if not isinstance(usage, dict):
            return
        total = self._usage_int_or_none(usage.get("total_tokens"))
        if total is None or total <= 0:
            prompt = self._usage_int_or_none(usage.get("prompt_tokens"))
            completion = self._usage_int_or_none(usage.get("completion_tokens"))
            if prompt is None or completion is None:
                return
            total = prompt + completion
        if total <= 0:
            return
        self.last_context_usage = normalize_context_usage(
            used_tokens=total,
            context_window=context_window_for_model(self.model),
            source="api",
            exact=True,
            fresh=True,
            model=self.model,
        ).to_dict()

    @staticmethod
    def _usage_int_or_none(value) -> int | None:
        if value is None:
            return None
        try:
            return max(int(value), 0)
        except Exception:
            return None

    def _should_use_web(self, user_text: str) -> bool:
        url = f"{self.base_url}{CHAT_COMPLETIONS_PATH}"
        payload = {
            "model": self.model,
            "stream": False,
            "temperature": 0,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "你是联网判断器。仅输出 YES 或 NO。"
                        "当问题明显需要最新事实、新闻、实时数据、近期价格、政策/赛程/版本变更时输出 YES；"
                        "否则输出 NO。不要输出其他字符。"
                    ),
                },
                {"role": "user", "content": user_text},
            ],
        }
        try:
            resp = requests.post(url, headers=self._headers(), json=payload, timeout=min(self.timeout, 20))
            if resp.status_code >= 400:
                return False
            data = resp.json()
            text = str(self._first_choice(data).get("message", {}).get("content", "")).strip().upper()
            return text.startswith("YES")
        except Exception:
            return False

    def generate_chat_title(self, transcript: str) -> str:
        if is_doubao_model(self.model):
            return self._generate_doubao_chat_title(transcript)
        url = f"{self.base_url}{CHAT_COMPLETIONS_PATH}"
        payload = {
            "model": self.model,
            "stream": False,
            "messages": [
                {"role": "system", "content": TITLE_SYSTEM_PROMPT},
                {"role": "user", "content": transcript},
            ],
            "temperature": 0.2,
        }
        try:
            resp = requests.post(url, headers=self._headers(), json=payload, timeout=self.timeout)
            if resp.status_code >= 400:
                return ""
            return self._extract_title_text(resp.json())
        except Exception:
            return ""

    def _generate_doubao_chat_title(self, transcript: str) -> str:
        resolved_model = resolve_doubao_model(self.model)
        if not resolved_model:
            return ""
        url = f"{DOUBAO_BASE_URL}{CHAT_COMPLETIONS_PATH}"
        payload = {
            "model": resolved_model,
            "stream": False,
            "messages": [
                {"role": "system", "content": TITLE_SYSTEM_PROMPT},
                {"role": "user", "content": transcript},
            ],
            "temperature": 0.2,
        }
        headers = _doubao_headers()
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=self.timeout)
        except requests.Timeout:
            raise DoubaoError("豆包请求超时，请稍后重试", retryable=True) from None
        except requests.RequestException:
            raise DoubaoError("豆包网络请求失败，请稍后重试", retryable=True) from None
        _check_doubao_response(resp)
        try:
            return self._extract_title_text(resp.json())
        except (ValueError, RecursionError):
            raise DoubaoError("豆包标题响应格式无效，请稍后重试", retryable=True) from None

    def rewrite_text(self, text: str, instruction: str, model: str | None = None) -> str:
        url = f"{self.base_url}{CHAT_COMPLETIONS_PATH}"
        payload = {
            "model": model or self.model,
            "stream": False,
            "messages": [
                {"role": "system", "content": instruction},
                {"role": "user", "content": text},
            ],
            "temperature": 0.2,
        }
        try:
            resp = requests.post(url, headers=self._headers(), json=payload, timeout=self.timeout)
            if resp.status_code >= 400:
                return ""
            data = resp.json()
            out = str(self._first_choice(data).get("message", {}).get("content", "")).strip()
            return out
        except Exception:
            return ""

    def _extract_error_detail(self, resp: requests.Response) -> str:
        try:
            data = resp.json()
            msg = data.get("error", {}).get("message")
            if msg:
                return f"错误信息：{msg}"
        except ValueError:
            pass
        txt = resp.text.strip()
        return f"响应内容：{txt[:300]}" if txt else "服务端未返回更多错误信息。"


