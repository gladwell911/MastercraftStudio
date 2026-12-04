"""Read-only ChatGPT web answer reader over local loopback Chrome DevTools Protocol."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import Any
from urllib.parse import urlsplit
import urllib.error
import urllib.request

import websocket

from browser_open import CDP, CDPError, ready_call

DEFAULT_CDP_URL = "http://127.0.0.1:9222"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
RECEIPT_IDENTITY_FIELDS = ("chat_id", "revision", "device_id", "client_send_id", "turn_index", "turn_id")
SESSION_ID_RE = re.compile(r"(?:^|/)c/([A-Za-z0-9_-]+)(?:/|$)")
AUTH_HOSTS = frozenset({"auth.openai.com", "auth0.openai.com"})
ALLOWED_ORIGINS_ENV = "MC_CHATGPT_ALLOWED_ORIGINS"


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _extract_valid_port(parsed, scheme: str) -> int | None:
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        if scheme == "https":
            return 443
        if scheme == "http":
            return 80
        return None
    if not (1 <= port <= 65535):
        return None
    return port


def validate_cdp_url(cdp_url: str | None = None) -> tuple[str, str, int]:
    """Validate and normalize a local loopback CDP HTTP endpoint."""
    if cdp_url is None:
        env_raw = os.environ.get("MC_CHATGPT_CDP_URL")
        if env_raw is not None and str(env_raw).strip():
            raw_input = str(env_raw)
        else:
            raw_input = DEFAULT_CDP_URL
    else:
        raw_input = str(cdp_url)
    if _has_control_chars(raw_input):
        raise ValueError("CDP 地址无效。")
    raw = raw_input.strip()
    if not raw:
        raise ValueError("CDP 地址无效。")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("CDP 地址端口无效。") from exc
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("CDP 地址必须使用 HTTP(S) 协议。")
    if parsed.username or parsed.password:
        raise ValueError("CDP 地址不允许包含凭据。")
    if host not in LOOPBACK_HOSTS:
        raise ValueError("仅允许连接本机 loopback CDP 地址（127.0.0.1 / localhost）。")
    if port is None or not (1 <= port <= 65535):
        raise ValueError("CDP 地址必须指定有效的本机端口。")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("CDP 地址不应包含额外路径或查询参数。")
    return f"{scheme}://{host}:{port}", host, port


def validate_ws_url(ws_url: str, expected_port: int) -> str:
    raw_input = str(ws_url or "")
    if _has_control_chars(raw_input):
        raise ValueError("CDP WebSocket 地址无效。")
    raw = raw_input.strip()
    if not raw:
        raise ValueError("CDP WebSocket 地址无效。")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("拒绝连接非预期的 CDP WebSocket 端点。") from exc
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "ws" or host not in LOOPBACK_HOSTS or port != expected_port:
        raise ValueError("拒绝连接非预期的 CDP WebSocket 端点。")
    return raw


def validate_allowed_origins(allowed_origins: list[str] | tuple[str, ...] | None) -> list[tuple[str, str, int]]:
    """Allow explicit loopback origins only (used for controlled local simulation tests)."""
    validated: list[tuple[str, str, int]] = []
    for item in allowed_origins or ():
        raw_input = str(item or "")
        if _has_control_chars(raw_input):
            raise ValueError("allowed_origins 包含非法项。")
        raw = raw_input.strip()
        if not raw:
            raise ValueError("allowed_origins 包含非法项。")
        try:
            parsed = urlsplit(raw)
        except ValueError as exc:
            raise ValueError("allowed_origins 包含非法项。") from exc
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if scheme not in ("http", "https") or host not in LOOPBACK_HOSTS or parsed.username or parsed.password:
            raise ValueError("allowed_origins 仅允许本机 loopback 地址。")
        port = _extract_valid_port(parsed, scheme)
        if port is None:
            raise ValueError("allowed_origins 包含非法端口。")
        validated.append((scheme, host, port))
    return validated


def resolve_allowed_origins(
    allowed_origins: list[str] | tuple[str, ...] | None = None,
) -> list[tuple[str, str, int]]:
    """Resolve explicit loopback origins, falling back to MC_CHATGPT_ALLOWED_ORIGINS when None."""
    if allowed_origins is None:
        raw_env = str(os.environ.get(ALLOWED_ORIGINS_ENV) or "").strip()
        items = [part for part in re.split(r"[\s,]+", raw_env) if part] if raw_env else []
        return validate_allowed_origins(items)
    return validate_allowed_origins(allowed_origins)


def _format_origin(scheme: str, host: str, port: int) -> str:
    if (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _extract_origin_from_url(url: str) -> str:
    try:
        parsed = urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = _extract_valid_port(parsed, scheme)
    if not scheme or not host or port is None:
        return ""
    return _format_origin(scheme, host, port)


def probe_cdp_chatgpt_ready(
    cdp_url: str | None = None,
    allowed_origins: list[str] | tuple[str, ...] | None = None,
    timeout: float = 0.25,
) -> dict[str, Any]:
    """Lightweight loopback CDP readiness probe for ChatGPT web desktop auto-submit."""
    env_cdp = (os.environ.get("MC_CHATGPT_CDP_URL") or "").strip()
    explicit = bool(cdp_url is not None and str(cdp_url).strip()) or bool(env_cdp)
    raw_display = (
        str(cdp_url).strip()
        if cdp_url is not None
        else (env_cdp or str(DEFAULT_CDP_URL).strip())
    )
    if not explicit and os.environ.get("MC_CHATGPT_DISABLE_DEFAULT_PROBE") == "1":
        return {
            "ready": False,
            "reason": "default_probe_disabled",
            "message": "本机默认 Chrome 调试端口探测已禁用。",
            "cdp_url": raw_display,
            "explicit": False,
            "matched_pages": 0,
            "has_auth_page": False,
        }
    try:
        cdp_base, _host, _port = validate_cdp_url(cdp_url)
        validated_origins = resolve_allowed_origins(allowed_origins)
    except ValueError as exc:
        return {
            "ready": False,
            "reason": "invalid_cdp_config",
            "message": str(exc),
            "cdp_url": raw_display,
            "explicit": explicit,
            "matched_pages": 0,
            "has_auth_page": False,
        }

    probe_timeout = max(0.05, float(timeout or 0.25))
    try:
        targets = cdp_http_json(cdp_base, "/json/list", timeout=probe_timeout)
    except (urllib.error.URLError, OSError, ValueError):
        return {
            "ready": False,
            "reason": "cdp_unreachable",
            "message": f"无法连接本机 Chrome 调试端口（{cdp_base}）。",
            "cdp_url": cdp_base,
            "explicit": explicit,
            "matched_pages": 0,
            "has_auth_page": False,
        }

    if not isinstance(targets, list):
        return {
            "ready": False,
            "reason": "cdp_invalid_targets",
            "message": "本机 Chrome 返回的页面列表格式无效。",
            "cdp_url": cdp_base,
            "explicit": explicit,
            "matched_pages": 0,
            "has_auth_page": False,
        }

    pages = [
        item for item in targets
        if isinstance(item, dict)
        and item.get("type") == "page"
        and isinstance(item.get("webSocketDebuggerUrl"), str)
        and item["webSocketDebuggerUrl"].strip()
    ]
    matched_pages = sum(
        1 for item in pages if is_allowed_page_url(str(item.get("url") or ""), validated_origins)
    )
    has_auth_page = any(is_auth_page_url(str(item.get("url") or "")) for item in pages)
    if matched_pages > 0 or explicit:
        return {
            "ready": True,
            "reason": "ready",
            "message": "已连接本机受管 Chrome 调试端口。",
            "cdp_url": cdp_base,
            "explicit": explicit,
            "matched_pages": matched_pages,
            "has_auth_page": has_auth_page,
        }
    return {
        "ready": False,
        "reason": "no_chatgpt_page",
        "message": "本机 Chrome 未检测到已打开的 ChatGPT 网页。",
        "cdp_url": cdp_base,
        "explicit": explicit,
        "matched_pages": 0,
        "has_auth_page": has_auth_page,
    }


def is_allowed_page_url(url: str, allowed_origins: list[tuple[str, str, int]] | None = None) -> bool:
    raw_input = str(url or "")
    if _has_control_chars(raw_input):
        return False
    raw = raw_input.strip()
    if not raw:
        return False
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = _extract_valid_port(parsed, scheme)
    if port is None:
        return False
    if scheme == "https" and port == 443 and (host == "chatgpt.com" or host.endswith(".chatgpt.com")):
        return True
    if allowed_origins and scheme in ("http", "https") and host in LOOPBACK_HOSTS:
        return (scheme, host, port) in allowed_origins
    return False


def is_auth_page_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw or _has_control_chars(raw):
        return False
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if host in AUTH_HOSTS:
        return True
    if (host == "chatgpt.com" or host.endswith(".chatgpt.com")) and ("/auth/" in path or path.startswith("/u/login")):
        return True
    return False


def is_new_chat_home_url(url: str) -> bool:
    """Return True only when the URL points to the clean new-chat root path (not /gpts, /library, etc.)."""
    raw = str(url or "").strip()
    if not raw or _has_control_chars(raw):
        return False
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    path = (parsed.path or "").strip()
    return path in ("", "/")


def extract_session_id(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    match = SESSION_ID_RE.search(parsed.path or "")
    return match.group(1) if match else ""


def normalize_question_exact(text: str | None) -> str:
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def normalize_question_collapsed(text: str | None) -> str:
    return re.sub(r"\s+", " ", normalize_question_exact(text))


def cdp_http_json(cdp_base_url: str, path: str, *, timeout: float = 3.0) -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(cdp_base_url + path, timeout=timeout) as response:
        return json.load(response)


def cdp_connect(ws_url: str, expected_port: int, *, timeout: float = 5.0) -> CDP:
    checked = validate_ws_url(ws_url, expected_port)
    transport = websocket.create_connection(
        checked,
        suppress_origin=True,
        timeout=timeout,
        http_no_proxy=["127.0.0.1", "localhost"],
    )
    return CDP(transport)


# Read-only DOM inspection and structured DOM -> Markdown extraction.
# Never mutates DOM, never clicks buttons, never touches clipboard.
_INSPECT_PAGE_JS = r"""
(() => {
  const url = String(location.href || "");
  const title = String(document.title || "");
  const readyState = String(document.readyState || "");
  const lowerUrl = url.toLowerCase();
  const lowerTitle = title.toLowerCase();

  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.hidden) return false;
    if (el.tagName === "INPUT" && String(el.type || "").toLowerCase() === "hidden") return false;
    const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
    if (style && (style.display === "none" || style.visibility === "hidden" || style.opacity === "0")) {
      return false;
    }
    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    if (rect && rect.width === 0 && rect.height === 0) {
      return false;
    }
    return true;
  }

  function findMessageNodes() {
    const all = Array.from(document.querySelectorAll(
      "[data-message-author-role], [data-user-message-bubble], [data-chatgpt-assistant-response]"
    ));
    const entries = [];
    for (const node of all) {
      let role = String(node.getAttribute("data-message-author-role") || "").toLowerCase();
      let messageId = String(node.getAttribute("data-message-id") || "");
      if (!role) {
        if (node.hasAttribute("data-user-message-bubble")) role = "user";
        else if (node.hasAttribute("data-chatgpt-assistant-response")) role = "assistant";
        if (!role) continue;
        if (!isVisible(node)) continue;
        if (!messageId) {
          const respBody = node.hasAttribute("data-response-body") ? node : node.querySelector("[data-response-body]");
          if (respBody) messageId = String(respBody.getAttribute("data-response-body") || "");
        }
      }
      if (!role) continue;
      let nested = false;
      let p = node.parentElement;
      while (p) {
        if (p.hasAttribute && (
          p.hasAttribute("data-message-author-role") ||
          (role === "user" && p.hasAttribute("data-user-message-bubble")) ||
          (role === "assistant" && p.hasAttribute("data-chatgpt-assistant-response"))
        )) { nested = true; break; }
        p = p.parentElement;
      }
      if (nested) continue;
      entries.push({ node, role, messageId });
    }
    return entries;
  }

  const messageNodes = findMessageNodes();
  const bodyText = (document.body && typeof document.body.innerText === "string") ? document.body.innerText : "";

  const visibleCfSelectors = [
    "#challenge-running",
    "#challenge-stage",
    "#cf-challenge-running",
    "form#challenge-form",
    "iframe[src*='challenges.cloudflare.com']",
    "[data-cf-challenge]"
  ];
  const passiveCfSelectors = [
    "input[name='cf-turnstile-response']",
    "meta[name='cf-challenge']"
  ];
  const hasVisibleCfEl = visibleCfSelectors.some(sel =>
    Array.from(document.querySelectorAll(sel)).some(isVisible)
  );
  const hasPassiveCfEl = (
    messageNodes.length === 0 &&
    passiveCfSelectors.some(sel => !!document.querySelector(sel))
  );
  const hasCfTitle = (
    messageNodes.length === 0 && (
      lowerTitle.includes("just a moment") ||
      lowerTitle.includes("attention required") ||
      lowerTitle.includes("verify you are human") ||
      lowerTitle.includes("checking your browser") ||
      title.includes("请稍候") ||
      title.includes("安全验证")
    )
  );
  const hasCfText = (
    messageNodes.length === 0 &&
    /verify you are human|checking if the site connection is secure|enable javascript and cookies to continue|cloudflare/i.test(bodyText)
  );
  const cloudflareChallenge = Boolean(hasVisibleCfEl || hasPassiveCfEl || hasCfTitle || hasCfText);

  const loginUrl = (
    lowerUrl.includes("/auth/login") ||
    lowerUrl.includes("auth.openai.com") ||
    lowerUrl.includes("auth0.openai.com") ||
    lowerUrl.includes("/u/login")
  );
  const loginButton = document.querySelector(
    "[data-testid='login-button'], [data-testid='welcome-login-button'], [data-testid='auth-login-button'], a[href*='/auth/login']"
  );
  const loginDialog = Array.from(document.querySelectorAll("[role='dialog'], [data-testid='login-modal']")).some(el => {
    if (!isVisible(el)) return false;
    const txt = (el.innerText || "").toLowerCase();
    return txt.includes("log in") || txt.includes("sign in") || txt.includes("登录");
  });
  const explicitLoginGate = Boolean(document.querySelector("[data-mc-login-required='true'], [data-auth-required='true']"));
  const loginRequired = Boolean(
    loginUrl ||
    explicitLoginGate ||
    loginDialog ||
    (messageNodes.length === 0 && isVisible(loginButton))
  );

  const SKIP_TAGS = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE", "SVG", "BUTTON", "TEXTAREA", "INPUT", "SELECT"]);

  function shouldSkipElement(el) {
    if (!el || el.nodeType !== 1) return true;
    if (SKIP_TAGS.has(el.tagName)) return true;
    if (el.hidden) return true;
    if (el.getAttribute("data-mc-ui-chrome") === "true") return true;
    const testId = (el.getAttribute("data-testid") || "").toLowerCase();
    if (testId.includes("copy") || testId.includes("turn-action") || testId.includes("code-header")) return true;
    const cls = typeof el.className === "string" ? el.className : "";
    if (/\bsr-only\b/.test(cls)) return true;
    if (el.getAttribute("aria-hidden") === "true" && !/\bkatex\b/.test(cls)) return true;
    return false;
  }

  function longestBacktickRun(text) {
    const matches = String(text || "").match(/`+/g);
    if (!matches) return 0;
    let best = 0;
    for (const m of matches) {
      if (m.length > best) best = m.length;
    }
    return best;
  }

  function extractCodeLanguage(preEl, codeEl) {
    const candidates = [
      codeEl ? (typeof codeEl.className === "string" ? codeEl.className : "") : "",
      typeof preEl.className === "string" ? preEl.className : "",
    ];
    for (const cls of candidates) {
      const m = cls.match(/(?:^|\s)(?:language-|lang-)([A-Za-z0-9_+#.-]+)/);
      if (m) return m[1];
    }
    const attrLang = (codeEl && codeEl.getAttribute("data-language")) || preEl.getAttribute("data-language") || "";
    if (attrLang.trim()) return attrLang.trim();
    // Inspect optional header label outside <code>, ignoring buttons.
    const headerRoot = codeEl ? preEl : preEl.querySelector("[data-testid*='code-header']");
    if (headerRoot) {
      const spans = Array.from(headerRoot.querySelectorAll("span, div"));
      for (const el of spans) {
        if (codeEl && (el === codeEl || codeEl.contains(el) || el.contains(codeEl))) continue;
        if (el.closest("button")) continue;
        if (el.querySelector("button")) continue;
        const txt = (el.textContent || "").trim();
        if (!txt || txt.length > 24) continue;
        const lower = txt.toLowerCase();
        if (lower === "copy" || lower === "copy code" || lower === "copied" || txt.includes("复制")) continue;
        if (/^[A-Za-z0-9_+#.-]+$/.test(txt)) return txt;
      }
    }
    return "";
  }

  function extractPreText(container, stripSkippedLeadingNewlines) {
    const parts = [];
    let hasContent = false;
    let skippedLeadingChrome = false;
    function walk(n) {
      if (!n) return;
      if (n.nodeType === 3) {
        const val = n.nodeValue || "";
        if (!hasContent && val.trim().length > 0) hasContent = true;
        parts.push(val);
        return;
      }
      if (n.nodeType !== 1) return;
      if (shouldSkipElement(n)) {
        if (!hasContent) skippedLeadingChrome = true;
        return;
      }
      if (n.tagName === "BR") {
        parts.push("\n");
        return;
      }
      for (const child of Array.from(n.childNodes)) walk(child);
    }
    walk(container);
    let text = parts.join("").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
    if (stripSkippedLeadingNewlines && skippedLeadingChrome) {
      text = text.replace(/^\n+/, "");
    }
    return text;
  }

  function renderPre(preEl) {
    const codeEl = preEl.querySelector("code");
    const lang = extractCodeLanguage(preEl, codeEl);
    let codeText = extractPreText(codeEl || preEl, !codeEl);
    if (codeText.endsWith("\n")) {
      codeText = codeText.slice(0, -1);
    }
    const fence = "`".repeat(Math.max(3, longestBacktickRun(codeText) + 1));
    return "\n\n" + fence + lang + "\n" + codeText + "\n" + fence + "\n\n";
  }

  function renderInlineCode(codeEl) {
    const raw = String(codeEl.textContent || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
    const ticks = "`".repeat(longestBacktickRun(raw) + 1);
    const needsPad = raw.startsWith("`") || raw.endsWith("`") || (raw.startsWith(" ") && raw.endsWith(" ") && raw.trim().length > 0);
    return needsPad ? (ticks + " " + raw + " " + ticks) : (ticks + raw + ticks);
  }

  function normalizeTextNode(raw) {
    return String(raw || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").replace(/[ \t\n\f\v]+/g, " ");
  }

  function collapseBlankLinesOutsideFences(raw) {
    const lines = String(raw || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").split("\n");
    const out = [];
    let fenceChar = "";
    let fenceLen = 0;
    let emptyRun = 0;
    for (const line of lines) {
      const trimmed = line.trimStart();
      if (!fenceChar) {
        const openMatch = trimmed.match(/^(`{3,}|~{3,})/);
        if (openMatch) {
          fenceChar = openMatch[1][0];
          fenceLen = openMatch[1].length;
          emptyRun = 0;
          out.push(line);
          continue;
        }
        if (line.trim() === "") {
          emptyRun += 1;
          if (emptyRun <= 1) out.push("");
        } else {
          emptyRun = 0;
          out.push(line);
        }
      } else {
        out.push(line);
        const closeRe = new RegExp("^" + fenceChar + "{" + fenceLen + ",}[ \\t]*$");
        if (closeRe.test(trimmed)) {
          fenceChar = "";
          fenceLen = 0;
        }
      }
    }
    return out.join("\n");
  }

  function wrapInline(raw, prefix, suffix) {
    const str = String(raw || "");
    const core = str.trim();
    if (!core) return str ? " " : "";
    const lead = /^\s/.test(str) ? " " : "";
    const trail = /\s$/.test(str) ? " " : "";
    return lead + prefix + core + suffix + trail;
  }

  function sanitizeLinkHref(rawHref) {
    const trimmed = String(rawHref || "").trim();
    if (!trimmed) return "";
    const lower = trimmed.toLowerCase();
    if (lower.startsWith("javascript:") || lower.startsWith("vbscript:")) return "";
    let resolved = trimmed;
    try {
      resolved = new URL(trimmed, location.href).href;
    } catch (_err) {
      resolved = trimmed;
    }
    return resolved
      .replace(/\s+/g, "%20")
      .replace(/\(/g, "%28")
      .replace(/\)/g, "%29")
      .replace(/</g, "%3C")
      .replace(/>/g, "%3E");
  }

  function renderTable(tableEl, ctx) {
    const rows = Array.from(tableEl.querySelectorAll("tr")).filter(tr => tr.closest("table") === tableEl);
    if (!rows.length) return "";
    const matrix = rows.map(tr => {
      const cells = Array.from(tr.children).filter(c => c.tagName === "TH" || c.tagName === "TD");
      return cells.map(cell => renderChildren(cell, { ...ctx, inTableCell: true }).trim().replace(/\n+/g, "<br>").replace(/\|/g, "\\|"));
    }).filter(r => r.length > 0);
    if (!matrix.length) return "";
    const colCount = Math.max(...matrix.map(r => r.length));
    const padRow = r => {
      const out = r.slice();
      while (out.length < colCount) out.push("");
      return "| " + out.join(" | ") + " |";
    };
    const header = padRow(matrix[0]);
    const sep = "| " + Array(colCount).fill("---").join(" | ") + " |";
    const body = matrix.slice(1).map(padRow);
    return "\n\n" + [header, sep, ...body].join("\n") + "\n\n";
  }

  function renderList(listEl, ctx) {
    const ordered = listEl.tagName === "OL";
    let num = ordered ? parseInt(listEl.getAttribute("start") || "1", 10) : 1;
    if (Number.isNaN(num)) num = 1;
    const items = Array.from(listEl.children).filter(child => child.tagName === "LI");
    const lines = [];
    for (const li of items) {
      const marker = ordered ? (String(num) + ". ") : "- ";
      num += 1;
      const rawJoined = renderChildren(li, { ...ctx, inListItem: true });
      const normalized = collapseBlankLinesOutsideFences(rawJoined);
      const leadingBlock = normalized.replace(/^[ \t]+/, "").startsWith("\n");
      const trimmedContent = normalized.replace(/^\n+|\n+$/g, "").replace(/[ \t]+$/, "");
      if (!trimmedContent.trim()) {
        lines.push(marker.trimEnd());
        continue;
      }
      const splitLines = trimmedContent.split("\n");
      let startIdx = 0;
      if (leadingBlock) {
        lines.push(marker.trimEnd());
      } else {
        lines.push(marker + splitLines[0].trimStart().replace(/[ \t]+$/, ""));
        startIdx = 1;
      }
      let fenceChar = "";
      let fenceLen = 0;
      for (let i = startIdx; i < splitLines.length; i += 1) {
        const line = splitLines[i];
        const trimmed = line.trimStart();
        if (!fenceChar) {
          const openMatch = trimmed.match(/^(`{3,}|~{3,})/);
          if (openMatch) {
            fenceChar = openMatch[1][0];
            fenceLen = openMatch[1].length;
            lines.push("    " + line);
            continue;
          }
          lines.push(line.trim() ? ("    " + line) : "");
        } else {
          lines.push(line ? ("    " + line) : "");
          const closeRe = new RegExp("^" + fenceChar + "{" + fenceLen + ",}[ \\t]*$");
          if (closeRe.test(trimmed)) {
            fenceChar = "";
            fenceLen = 0;
          }
        }
      }
    }
    const joined = lines.join("\n");
    return ctx.inListItem ? ("\n" + joined + "\n") : ("\n\n" + joined + "\n\n");
  }

  function renderChildren(el, ctx) {
    let out = "";
    for (const child of Array.from(el.childNodes)) {
      let chunk = renderNode(child, ctx);
      if (!chunk) continue;
      if (out.endsWith(" ") && chunk.startsWith(" ")) {
        chunk = chunk.slice(1);
      }
      out += chunk;
    }
    return out;
  }

  function renderNode(node, ctx) {
    if (!node) return "";
    if (node.nodeType === 3) {
      return normalizeTextNode(node.nodeValue || "");
    }
    if (node.nodeType !== 1) return "";
    if (shouldSkipElement(node)) return "";
    const tag = node.tagName;
    if (tag === "PRE") return renderPre(node);
    if (tag === "CODE") return renderInlineCode(node);
    if (tag === "BR") return "\n";
    if (tag === "HR") return "\n\n---\n\n";
    if (/^H[1-6]$/.test(tag)) {
      const level = Number(tag.slice(1));
      const inner = renderChildren(node, ctx).trim();
      return inner ? ("\n\n" + "#".repeat(level) + " " + inner + "\n\n") : "";
    }
    if (tag === "P") {
      const inner = renderChildren(node, ctx).trim();
      if (!inner) return "";
      return ctx.inListItem ? (inner + "\n") : ("\n\n" + inner + "\n\n");
    }
    if (tag === "UL" || tag === "OL") {
      return renderList(node, ctx);
    }
    if (tag === "BLOCKQUOTE") {
      const inner = collapseBlankLinesOutsideFences(renderChildren(node, ctx)).trim();
      if (!inner) return "";
      const quoted = inner.split("\n").map(line => line.trim() ? ("> " + line) : ">").join("\n");
      return "\n\n" + quoted + "\n\n";
    }
    if (tag === "TABLE") {
      return renderTable(node, ctx);
    }
    if (tag === "A") {
      const rawHref = String(node.getAttribute("href") || "").trim();
      const rawLabel = renderChildren(node, ctx);
      const safeHref = sanitizeLinkHref(rawHref);
      const labelCore = rawLabel.trim();
      if (!safeHref) return rawLabel;
      const lead = /^\s/.test(rawLabel) ? " " : "";
      const trail = /\s$/.test(rawLabel) ? " " : "";
      if (!labelCore) return lead + safeHref + trail;
      return lead + "[" + labelCore + "](" + safeHref + ")" + trail;
    }
    if (tag === "STRONG" || tag === "B") {
      return wrapInline(renderChildren(node, ctx), "**", "**");
    }
    if (tag === "EM" || tag === "I") {
      return wrapInline(renderChildren(node, ctx), "*", "*");
    }
    if (tag === "DEL" || tag === "S") {
      return wrapInline(renderChildren(node, ctx), "~~", "~~");
    }
    if (tag === "DIV" || tag === "SECTION" || tag === "ARTICLE") {
      const inner = renderChildren(node, ctx);
      if (!inner.trim()) return "";
      const hasBlock = !!node.querySelector("p, pre, ul, ol, h1, h2, h3, h4, h5, h6, blockquote, table");
      if (hasBlock) return inner;
      return ctx.inListItem ? (inner.trim() + "\n") : ("\n\n" + inner.trim() + "\n\n");
    }
    return renderChildren(node, ctx);
  }

  function cleanMarkdown(raw) {
    // Preserve fenced code blocks verbatim while normalizing blank lines outside them.
    const lines = String(raw || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").split("\n");
    const out = [];
    let fenceChar = "";
    let fenceLen = 0;
    let emptyRun = 0;
    for (const line of lines) {
      const trimmed = line.trimStart();
      if (!fenceChar) {
        const openMatch = trimmed.match(/^(`{3,}|~{3,})/);
        if (openMatch) {
          fenceChar = openMatch[1][0];
          fenceLen = openMatch[1].length;
          emptyRun = 0;
          out.push(line.replace(/[ \t]+$/, ""));
          continue;
        }
        const cleaned = line.replace(/[ \t]+$/, "");
        if (cleaned === "") {
          emptyRun += 1;
          if (emptyRun <= 1) out.push("");
        } else {
          emptyRun = 0;
          out.push(cleaned);
        }
      } else {
        out.push(line);
        const closeRe = new RegExp("^" + fenceChar + "{" + fenceLen + ",}[ \\t]*$");
        if (closeRe.test(trimmed)) {
          fenceChar = "";
          fenceLen = 0;
        }
      }
    }
    return out.join("\n").trim();
  }

  function extractUserText(node) {
    const target = node.querySelector(".whitespace-pre-wrap, [data-message-content], .markdown") || node;
    const parts = [];
    function walk(n) {
      if (!n) return;
      if (n.nodeType === 3) {
        parts.push(n.nodeValue || "");
        return;
      }
      if (n.nodeType !== 1 || shouldSkipElement(n)) return;
      const tag = n.tagName;
      if (tag === "BR") {
        parts.push("\n");
        return;
      }
      const isBlock = tag === "P" || tag === "DIV" || tag === "LI";
      if (isBlock && parts.length > 0 && !parts[parts.length - 1].endsWith("\n")) {
        parts.push("\n");
      }
      for (const child of Array.from(n.childNodes)) walk(child);
      if (isBlock && parts.length > 0 && !parts[parts.length - 1].endsWith("\n")) {
        parts.push("\n");
      }
    }
    walk(target);
    return parts.join("").replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim();
  }

  function extractAssistantMarkdown(node) {
    const containers = Array.from(node.querySelectorAll(".markdown, .prose, [data-message-content], [data-response-body]")).filter(c => {
      let p = c.parentElement;
      while (p && p !== node) {
        if (p.matches && p.matches(".markdown, .prose, [data-message-content], [data-response-body]")) return false;
        p = p.parentElement;
      }
      return true;
    });
    const targets = containers.length ? containers : [node];
    const chunks = targets.map(t => cleanMarkdown(renderChildren(t, { listDepth: 0 }))).filter(Boolean);
    return cleanMarkdown(chunks.join("\n\n"));
  }

  function isNodeStreaming(node) {
    if (!node) return false;
    if (node.classList && node.classList.contains("result-streaming")) return true;
    if (node.getAttribute("data-is-streaming") === "true") return true;
    if (node.getAttribute("data-streaming") === "true") return true;
    if (node.getAttribute("data-turn-complete") === "false") return true;
    if (node.getAttribute("aria-busy") === "true") return true;
    if (node.querySelector(".result-streaming, [data-is-streaming='true'], [data-streaming='true'], [data-turn-complete='false']")) {
      return true;
    }
    const turnStateRoot = node.closest ? node.closest("[data-talvt-turn-state]") : null;
    if (turnStateRoot) {
      const st = String(turnStateRoot.getAttribute("data-talvt-turn-state") || "").toLowerCase();
      if (st && st !== "complete" && st !== "completed") return true;
    }
    const turnRoot = node.closest ? node.closest("article, [data-testid^='conversation-turn-']") : null;
    if (turnRoot) {
      if (turnRoot.getAttribute("data-is-streaming") === "true" || turnRoot.getAttribute("data-turn-complete") === "false") {
        return true;
      }
    }
    return false;
  }

  const stopSelectors = [
    "button[data-testid='stop-button']",
    "button[data-testid='composer-stop-button']",
    "button[aria-label*='Stop' i]",
    "button[aria-label*='停止']"
  ];
  const hasStopButton = stopSelectors.some(sel => Array.from(document.querySelectorAll(sel)).some(isVisible));
  const hasGlobalStreaming = Boolean(
    hasStopButton ||
    document.querySelector(".result-streaming, [data-is-streaming='true'], [data-streaming='true'], [data-talvt-turn-state]:not([data-talvt-turn-state='complete'])")
  );

  const messages = messageNodes.map(entry => {
    const role = entry.role;
    const messageId = entry.messageId;
    const node = entry.node;
    if (role === "user") {
      return {
        role: "user",
        messageId,
        text: extractUserText(node),
        markdown: "",
        streaming: false
      };
    }
    if (role === "assistant") {
      return {
        role: "assistant",
        messageId,
        text: "",
        markdown: extractAssistantMarkdown(node),
        streaming: isNodeStreaming(node)
      };
    }
    return null;
  }).filter(Boolean);

  const convAttr = (
    (document.documentElement && document.documentElement.getAttribute("data-conversation-id")) ||
    (document.body && document.body.getAttribute("data-conversation-id")) ||
    ""
  );

  function isInExcludedContainer(el) {
    if (!el || !el.closest) return false;
    return Boolean(el.closest("[data-message-author-role], [data-user-message-bubble], [data-chatgpt-assistant-response], [data-response-body], nav, aside, [role='dialog']"));
  }

  const composerSelectors = [
    "#prompt-textarea",
    "div#prompt-textarea[contenteditable='true']",
    "textarea#prompt-textarea",
    "div.ProseMirror[contenteditable='true']",
    "div[contenteditable='true'][data-testid*='prompt']",
    "div[contenteditable='true'][role='textbox']",
    "textarea[name='prompt-textarea']",
    "textarea[data-testid*='prompt']",
    "textarea[placeholder]"
  ];
  let composerEl = null;
  let composerKind = "";
  for (const sel of composerSelectors) {
    const nodes = Array.from(document.querySelectorAll(sel));
    for (const el of nodes) {
      if (!isVisible(el) || isInExcludedContainer(el)) continue;
      if (el.tagName === "TEXTAREA" || el.tagName === "INPUT") {
        if (el.disabled || el.readOnly) continue;
        composerEl = el;
        composerKind = "textarea";
        break;
      }
      const ce = String(el.getAttribute("contenteditable") || "").toLowerCase();
      if ((el.isContentEditable || ce === "" || ce === "true" || ce === "plaintext-only") && ce !== "false" && el.getAttribute("aria-disabled") !== "true") {
        composerEl = el;
        composerKind = "contenteditable";
        break;
      }
    }
    if (composerEl) break;
  }

  return JSON.stringify({
    url,
    title,
    readyState,
    cloudflareChallenge,
    loginRequired,
    isStreaming: hasGlobalStreaming,
    hasStopButton,
    hasComposer: Boolean(composerEl),
    composerKind,
    conversationIdAttr: String(convAttr || "").trim(),
    messages
  });
})()
"""


def pair_conversation_turns(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group ordered user/assistant DOM messages into (question, answer_md, streaming) turns."""
    turns: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for msg in messages or ():
        role = str(msg.get("role") or "").lower()
        if role == "user":
            if current is not None:
                turns.append(current)
            current = {
                "question": str(msg.get("text") or ""),
                "assistant_chunks": [],
                "assistant_message_ids": [],
                "streaming": False,
                "has_assistant": False,
            }
        elif role == "assistant" and current is not None:
            current["has_assistant"] = True
            md = str(msg.get("markdown") or "").strip()
            if md:
                current["assistant_chunks"].append(md)
            if msg.get("messageId"):
                current["assistant_message_ids"].append(str(msg["messageId"]))
            if msg.get("streaming"):
                current["streaming"] = True
    if current is not None:
        turns.append(current)
    for turn in turns:
        turn["answer_md"] = "\n\n".join(turn["assistant_chunks"]).strip()
    return turns


def match_question_turns(turns: list[dict[str, Any]], question: str) -> list[dict[str, Any]]:
    target_exact = normalize_question_exact(question)
    if not target_exact:
        return []
    exact = [turn for turn in turns if normalize_question_exact(turn.get("question")) == target_exact]
    if exact:
        return exact
    target_collapsed = normalize_question_collapsed(question)
    return [turn for turn in turns if normalize_question_collapsed(turn.get("question")) == target_collapsed]


def _inspect_target(ws_url: str, expected_port: int, deadline: float) -> dict[str, Any]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("读取网页已超时。")
    page = cdp_connect(ws_url, expected_port, timeout=min(5.0, remaining))
    try:
        eval_deadline = min(deadline, time.monotonic() + 8.0)
        response = ready_call(
            page,
            "Runtime.evaluate",
            {"expression": _INSPECT_PAGE_JS, "returnByValue": True},
            eval_deadline,
        )
        exception = response.get("exceptionDetails")
        if exception:
            raise RuntimeError(f"页面检测脚本执行失败: {exception.get('text') or 'unknown'}")
        raw = response.get("result", {}).get("value")
        if not isinstance(raw, str):
            raise RuntimeError("页面检测脚本未返回有效结果。")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise RuntimeError("页面检测结果格式异常。")
        return data
    finally:
        try:
            page.close()
        except Exception:
            pass


def _response_base(receipt: dict[str, Any] | None) -> dict[str, Any]:
    base: dict[str, Any] = {}
    if isinstance(receipt, dict):
        for key in RECEIPT_IDENTITY_FIELDS:
            if key in receipt:
                base[key] = receipt[key]
    return base


def _select_candidate_targets(
    targets: list[dict[str, Any]],
    *,
    page_url: str | None,
    expected_session_id: str | None,
    allowed_origins: list[tuple[str, str, int]],
) -> tuple[list[dict[str, Any]], str]:
    pages = [
        item for item in targets
        if isinstance(item, dict)
        and item.get("type") == "page"
        and isinstance(item.get("webSocketDebuggerUrl"), str)
        and item["webSocketDebuggerUrl"].strip()
    ]
    if page_url:
        req_url = page_url.strip()
        req_session = extract_session_id(req_url)
        exact = [item for item in pages if str(item.get("url") or "").strip() == req_url]
        if exact:
            return exact, ""
        if req_session:
            by_session = [
                item for item in pages
                if is_allowed_page_url(str(item.get("url") or ""), allowed_origins)
                and extract_session_id(str(item.get("url") or "")) == req_session
            ]
            if by_session:
                return by_session, ""
        auth_pages = [item for item in pages if is_auth_page_url(str(item.get("url") or ""))]
        if auth_pages:
            return [], "login_required"
        return [], "page_not_found"

    allowed_pages = [item for item in pages if is_allowed_page_url(str(item.get("url") or ""), allowed_origins)]
    if not allowed_pages:
        if any(is_auth_page_url(str(item.get("url") or "")) for item in pages):
            return [], "login_required"
        return [], "page_not_found"

    if expected_session_id:
        matching = [
            item for item in allowed_pages
            if extract_session_id(str(item.get("url") or "")) == expected_session_id
        ]
        if matching:
            return matching, ""
        # Check whether any allowed page is still on a non-session/challenge/login URL before declaring mismatch.
        without_session = [
            item for item in allowed_pages
            if not extract_session_id(str(item.get("url") or ""))
        ]
        if without_session:
            return without_session, ""
        if any(is_auth_page_url(str(item.get("url") or "")) for item in pages):
            return [], "login_required"
        return [], "session_mismatch"

    return allowed_pages, ""


def read_chatgpt_web_answer(
    *,
    receipt: dict[str, Any] | None,
    question: str,
    cdp_url: str | None = None,
    page_url: str | None = None,
    expected_session_id: str | None = None,
    allowed_origins: list[str] | tuple[str, ...] | None = None,
    timeout: float = 60.0,
    poll_interval: float = 0.4,
    stability_checks: int = 2,
) -> dict[str, Any]:
    """Read one completed answer for `question` from a local CDP browser without modifying the page."""
    base = _response_base(receipt)
    clean_question = str(question or "")
    if not clean_question.strip():
        return {**base, "status": "unverified", "reason": "empty_question", "message": "目标提问为空，无法核对网页回答。"}

    try:
        cdp_base, _host, cdp_port = validate_cdp_url(cdp_url)
        validated_origins = resolve_allowed_origins(allowed_origins)
    except ValueError as exc:
        return {**base, "status": "error", "reason": "invalid_cdp_config", "message": str(exc)}

    req_page_url = str(page_url or "").strip() or None
    if req_page_url and not is_allowed_page_url(req_page_url, validated_origins):
        return {
            **base,
            "status": "unverified",
            "reason": "disallowed_page_url",
            "message": "目标页面地址不属于允许的 ChatGPT 网页域名。",
        }

    exp_session = str(expected_session_id or "").strip() or None
    if req_page_url and exp_session:
        req_sid = extract_session_id(req_page_url)
        if req_sid and req_sid != exp_session:
            return {
                **base,
                "status": "unverified",
                "reason": "session_mismatch",
                "message": "目标网页会话与已绑定会话不一致，已拒绝回填。",
            }

    total_timeout = max(0.5, float(timeout or 60.0))
    interval = max(0.05, min(2.0, float(poll_interval or 0.4)))
    required_stable = max(1, int(stability_checks or 2))
    deadline = time.monotonic() + total_timeout

    last_candidate: tuple[str, str] | None = None
    stable_count = 0
    saw_streaming = False
    saw_incomplete = False
    did_final_sample = False
    last_reason = "page_not_found"
    last_message = "未在已连接的本机 Chrome 中找到匹配的 ChatGPT 网页。"

    while True:
        now = time.monotonic()
        sample_deadline = (
            max(deadline, now + min(1.0, max(0.25, interval)))
            if did_final_sample
            else deadline
        )
        list_remaining = sample_deadline - now
        if list_remaining <= 0:
            if saw_streaming or saw_incomplete:
                return {
                    **base,
                    "status": "pending_verification",
                    "reason": last_reason,
                    "message": last_message,
                }
            return {**base, "status": "unverified", "reason": last_reason, "message": last_message}
        try:
            targets = cdp_http_json(cdp_base, "/json/list", timeout=min(3.0, max(0.05, list_remaining)))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return {
                **base,
                "status": "error",
                "reason": "cdp_unreachable",
                "message": f"无法连接本机 Chrome 调试端口（{cdp_base}）：{exc}",
            }

        if not isinstance(targets, list):
            return {**base, "status": "error", "reason": "cdp_invalid_targets", "message": "本机 Chrome 返回的页面列表格式无效。"}

        auth_pages = [
            item for item in targets
            if isinstance(item, dict)
            and item.get("type") == "page"
            and is_auth_page_url(str(item.get("url") or ""))
        ]

        candidates, select_error = _select_candidate_targets(
            targets,
            page_url=req_page_url,
            expected_session_id=exp_session,
            allowed_origins=validated_origins,
        )
        if not candidates:
            if select_error == "login_required":
                return {
                    **base,
                    "status": "needs_manual_action",
                    "reason": "login_required",
                    "message": "ChatGPT 网页尚未登录，请在浏览器中人工登录后再重试读取。",
                }
            if select_error == "session_mismatch":
                return {
                    **base,
                    "status": "unverified",
                    "reason": "session_mismatch",
                    "message": "未找到与已绑定会话 ID 一致的 ChatGPT 网页，已拒绝回填。",
                }
            last_reason = "page_not_found"
            last_message = "未在已连接的本机 Chrome 中找到匹配的 ChatGPT 网页。"
            if did_final_sample or time.monotonic() >= deadline:
                return {**base, "status": "unverified", "reason": last_reason, "message": last_message}
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            if time.monotonic() >= deadline:
                did_final_sample = True
            continue

        inspections: list[dict[str, Any]] = []
        for target in candidates:
            if time.monotonic() >= sample_deadline:
                break
            try:
                info = _inspect_target(target["webSocketDebuggerUrl"], cdp_port, sample_deadline)
            except (CDPError, TimeoutError, OSError, RuntimeError, ValueError, websocket.WebSocketException):
                continue
            actual_url = str(info.get("url") or target.get("url") or "").strip()
            if is_auth_page_url(actual_url):
                info["loginRequired"] = True
            elif not is_allowed_page_url(actual_url, validated_origins):
                continue
            info["resolvedSessionId"] = extract_session_id(actual_url) or str(info.get("conversationIdAttr") or "").strip()
            info["turns"] = pair_conversation_turns(info.get("messages") or [])
            info["matches"] = match_question_turns(info["turns"], clean_question)
            inspections.append(info)

        if not inspections:
            if did_final_sample or time.monotonic() >= deadline:
                if saw_streaming or saw_incomplete:
                    return {
                        **base,
                        "status": "pending_verification",
                        "reason": last_reason,
                        "message": last_message,
                    }
                return {
                    **base,
                    "status": "unverified",
                    "reason": "page_inspect_failed",
                    "message": "未能读取 ChatGPT 网页内容，请确认页面可访问。",
                }
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            if time.monotonic() >= deadline:
                did_final_sample = True
            continue

        # Filter out manual-action pages when checking question matches;
        # if no usable tab matches the target question, surface Cloudflare/login gates immediately.
        usable = [
            item for item in inspections
            if not item.get("cloudflareChallenge") and not item.get("loginRequired")
        ]
        cf_pages = [item for item in inspections if item.get("cloudflareChallenge")]
        login_pages = [item for item in inspections if item.get("loginRequired")]
        matched_pages = [item for item in usable if item["matches"]]

        if len(matched_pages) > 1:
            return {
                **base,
                "status": "unverified",
                "reason": "ambiguous_session",
                "message": "多个 ChatGPT 网页标签页均包含相同问题，存在歧义，已拒绝回填。",
            }

        if not matched_pages:
            any_loading = any(item.get("readyState") != "complete" for item in usable)
            if not any_loading or did_final_sample or time.monotonic() >= deadline:
                if cf_pages:
                    return {
                        **base,
                        "status": "needs_manual_action",
                        "reason": "cloudflare_challenge",
                        "message": "页面处于 Cloudflare 安全验证，请在浏览器中人工完成后再重试读取。",
                        "page_url": cf_pages[0].get("url", ""),
                        "page_title": cf_pages[0].get("title", ""),
                    }
                if login_pages:
                    return {
                        **base,
                        "status": "needs_manual_action",
                        "reason": "login_required",
                        "message": "ChatGPT 网页尚未登录，请在浏览器中人工登录后再重试读取。",
                        "page_url": login_pages[0].get("url", ""),
                        "page_title": login_pages[0].get("title", ""),
                    }
                if not req_page_url and auth_pages:
                    return {
                        **base,
                        "status": "needs_manual_action",
                        "reason": "login_required",
                        "message": "ChatGPT 网页尚未登录，请在浏览器中人工登录后再重试读取。",
                        "page_url": str(auth_pages[0].get("url") or ""),
                        "page_title": str(auth_pages[0].get("title") or ""),
                    }
            # If any single page was bound by session id or page_url, check session mismatch first.
            if exp_session:
                non_matching_sids = [item["resolvedSessionId"] for item in usable if item["resolvedSessionId"]]
                if non_matching_sids and all(sid != exp_session for sid in non_matching_sids):
                    return {
                        **base,
                        "status": "unverified",
                        "reason": "session_mismatch",
                        "message": "网页会话 ID 与已绑定会话不一致，已拒绝回填。",
                    }
            if not any_loading and any(item["turns"] for item in usable):
                return {
                    **base,
                    "status": "unverified",
                    "reason": "question_mismatch",
                    "message": "ChatGPT 网页中未找到与当前轮次完全匹配的问题，已拒绝回填。",
                }
            last_reason = "question_mismatch"
            last_message = "ChatGPT 网页中未找到与当前轮次匹配的问题。"
            if did_final_sample or time.monotonic() >= deadline:
                return {**base, "status": "unverified", "reason": last_reason, "message": last_message}
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            if time.monotonic() >= deadline:
                did_final_sample = True
            continue

        page_info = matched_pages[0]
        matches = page_info["matches"]
        if len(matches) > 1:
            return {
                **base,
                "status": "unverified",
                "reason": "ambiguous_question",
                "message": "同一 ChatGPT 网页会话中存在多条相同问题，存在歧义，已拒绝回填。",
                "page_url": page_info.get("url", ""),
            }

        session_id = page_info["resolvedSessionId"]
        if not session_id:
            if did_final_sample or time.monotonic() >= deadline:
                return {
                    **base,
                    "status": "unverified",
                    "reason": "missing_session_id",
                    "message": "未能从网页地址确认会话 ID，原轮次保持待核对。",
                    "page_url": page_info.get("url", ""),
                }
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            if time.monotonic() >= deadline:
                did_final_sample = True
            continue

        if exp_session and session_id != exp_session:
            return {
                **base,
                "status": "unverified",
                "reason": "session_mismatch",
                "message": "网页会话 ID 与已绑定会话不一致，已拒绝回填。",
                "page_url": page_info.get("url", ""),
            }

        matched_turn = matches[0]
        answer_md = str(matched_turn.get("answer_md") or "").strip()
        is_streaming = bool(page_info.get("isStreaming") or matched_turn.get("streaming"))

        if is_streaming or not matched_turn.get("has_assistant") or not answer_md:
            last_candidate = None
            stable_count = 0
            if is_streaming:
                saw_streaming = True
                last_reason = "still_streaming"
                last_message = "ChatGPT 网页仍在生成回答，已超出等待时间，原轮次保持待核对。"
            else:
                saw_incomplete = True
                last_reason = "answer_incomplete"
                last_message = "ChatGPT 网页尚未出现完整回答，原轮次保持待核对。"
            if did_final_sample:
                return {
                    **base,
                    "status": "pending_verification",
                    "reason": last_reason,
                    "message": last_message,
                    "page_url": page_info.get("url", ""),
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    **base,
                    "status": "pending_verification",
                    "reason": last_reason,
                    "message": last_message,
                    "page_url": page_info.get("url", ""),
                }
            time.sleep(min(interval, remaining))
            if time.monotonic() >= deadline:
                did_final_sample = True
            continue

        candidate_key = (session_id, answer_md)
        if candidate_key == last_candidate:
            stable_count += 1
        else:
            last_candidate = candidate_key
            stable_count = 1

        if stable_count >= required_stable:
            session_payload = {
                "id": session_id,
                "owner": base.get("chat_id", ""),
                "revision": base.get("revision"),
                "last": clean_question,
                "url": str(page_info.get("url") or ""),
                "source": "chatgpt_web",
            }
            return {
                **base,
                "status": "ok",
                "reason": "completed",
                "message": "已读取完整网页回答。",
                "answer": answer_md,
                "session": session_payload,
                "confirmed_web_settings": {
                    "confirmed": False,
                    "model": None,
                    "effort": None,
                    "reason": "web_settings_unverified",
                },
                "page_url": str(page_info.get("url") or ""),
                "page_title": str(page_info.get("title") or ""),
            }

        if did_final_sample:
            reason = "still_streaming" if saw_streaming else ("answer_incomplete" if saw_incomplete else "answer_unstable")
            return {
                **base,
                "status": "pending_verification",
                "reason": reason,
                "message": "未能确认 ChatGPT 网页回答已稳定完成，原轮次保持待核对。",
                "page_url": page_info.get("url", ""),
            }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            reason = "still_streaming" if saw_streaming else ("answer_incomplete" if saw_incomplete else "answer_unstable")
            return {
                **base,
                "status": "pending_verification",
                "reason": reason,
                "message": "未能确认 ChatGPT 网页回答已稳定完成，原轮次保持待核对。",
                "page_url": page_info.get("url", ""),
            }
        time.sleep(min(interval, remaining))
        if time.monotonic() >= deadline:
            did_final_sample = True


def _browser_cdp_ws_url(cdp_base: str, timeout: float = 3.0) -> str:
    version = cdp_http_json(cdp_base, "/json/version", timeout=max(0.05, timeout))
    if not isinstance(version, dict):
        raise RuntimeError("本机 Chrome /json/version 返回格式无效。")
    ws_url = str(version.get("webSocketDebuggerUrl") or "").strip()
    if not ws_url:
        raise RuntimeError("本机 Chrome 未提供浏览器级调试端点。")
    return ws_url


def _create_cdp_target(cdp_base: str, cdp_port: int, url: str, deadline: float) -> str:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("创建网页标签页已超时。")
    browser_ws = _browser_cdp_ws_url(cdp_base, timeout=min(3.0, remaining))
    browser = cdp_connect(browser_ws, cdp_port, timeout=min(5.0, max(0.2, deadline - time.monotonic())))
    try:
        res = ready_call(browser, "Target.createTarget", {"url": url}, deadline)
        target_id = str((res or {}).get("targetId") or "").strip()
        if not target_id:
            raise RuntimeError("本机 Chrome 未返回新标签页 ID。")
        return target_id
    finally:
        try:
            browser.close()
        except Exception:
            pass


def _close_cdp_target(cdp_base: str, cdp_port: int, target_id: str, timeout: float = 3.0) -> bool:
    """Close ONLY a blank target created by this worker prior to dispatch."""
    tid = str(target_id or "").strip()
    if not tid:
        return False
    try:
        browser_ws = _browser_cdp_ws_url(cdp_base, timeout=timeout)
        browser = cdp_connect(browser_ws, cdp_port, timeout=timeout)
        try:
            browser.call("Target.closeTarget", {"targetId": tid}, timeout=timeout)
            return True
        finally:
            try:
                browser.close()
            except Exception:
                pass
    except Exception:
        return False


def _find_target_by_id(cdp_base: str, target_id: str, timeout: float = 3.0) -> dict[str, Any] | None:
    targets = cdp_http_json(cdp_base, "/json/list", timeout=max(0.05, timeout))
    if not isinstance(targets, list):
        return None
    for item in targets:
        if (
            isinstance(item, dict)
            and item.get("type") == "page"
            and str(item.get("id") or "") == target_id
            and isinstance(item.get("webSocketDebuggerUrl"), str)
            and item["webSocketDebuggerUrl"].strip()
        ):
            return item
    return None


def _inspect_and_annotate(
    target: dict[str, Any],
    cdp_port: int,
    deadline: float,
    validated_origins: list[tuple[str, str, int]],
) -> dict[str, Any] | None:
    info = _inspect_target(target["webSocketDebuggerUrl"], cdp_port, deadline)
    actual_url = str(info.get("url") or target.get("url") or "").strip()
    if is_auth_page_url(actual_url):
        info["loginRequired"] = True
    elif not is_allowed_page_url(actual_url, validated_origins):
        return None
    info["targetId"] = str(target.get("id") or "")
    info["wsUrl"] = str(target.get("webSocketDebuggerUrl") or "")
    info["resolvedSessionId"] = extract_session_id(actual_url) or str(info.get("conversationIdAttr") or "").strip()
    info["turns"] = pair_conversation_turns(info.get("messages") or [])
    return info


def _wait_for_target_inspection(
    cdp_base: str,
    cdp_port: int,
    target_id: str,
    validated_origins: list[tuple[str, str, int]],
    deadline: float,
    *,
    expected_session_id: str | None = None,
    expect_history: bool = False,
    poll_interval: float = 0.2,
    composer_grace: float | None = None,
) -> dict[str, Any] | None:
    """Wait until a target page finishes loading and stabilizes enough for prepare checks."""
    complete_since: float | None = None
    last_info: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        try:
            target = _find_target_by_id(cdp_base, target_id, timeout=min(2.0, remaining))
        except (urllib.error.URLError, OSError, ValueError):
            target = None
        if target is None:
            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
            continue
        target_url = str(target.get("url") or "").strip()
        if not target_url or target_url == "about:blank":
            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
            continue
        if is_auth_page_url(target_url):
            return {
                "url": target_url,
                "title": str(target.get("title") or ""),
                "readyState": "complete",
                "cloudflareChallenge": False,
                "loginRequired": True,
                "isStreaming": False,
                "hasComposer": False,
                "composerKind": "",
                "resolvedSessionId": "",
                "turns": [],
                "targetId": target_id,
                "wsUrl": str(target.get("webSocketDebuggerUrl") or ""),
            }
        try:
            info = _inspect_and_annotate(target, cdp_port, deadline, validated_origins)
        except (CDPError, TimeoutError, OSError, RuntimeError, ValueError, websocket.WebSocketException):
            info = None
        if info is None:
            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
            continue
        last_info = info
        if info.get("cloudflareChallenge") or info.get("loginRequired"):
            return info
        if info.get("readyState") == "complete":
            now = time.monotonic()
            if complete_since is None:
                complete_since = now
            sid_ok = (not expected_session_id) or (info.get("resolvedSessionId") == expected_session_id)
            history_ok = (not expect_history) or bool(info.get("turns"))
            if sid_ok and info.get("isStreaming"):
                return info
            if sid_ok and history_ok and info.get("hasComposer"):
                return info
            if composer_grace is not None and (now - complete_since >= composer_grace):
                return info
        time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
    return last_info


def _resolve_origin_for_new_target(
    *,
    base_url: str | None,
    usable_pages: list[dict[str, Any]],
    allowed_pages: list[dict[str, Any]],
    validated_origins: list[tuple[str, str, int]],
) -> str:
    if base_url:
        origin = _extract_origin_from_url(base_url)
        if origin and is_allowed_page_url(origin + "/", validated_origins):
            return origin
    for item in usable_pages:
        origin = _extract_origin_from_url(str(item.get("url") or ""))
        if origin and is_allowed_page_url(origin + "/", validated_origins):
            return origin
    for item in allowed_pages:
        origin = _extract_origin_from_url(str(item.get("url") or ""))
        if origin and is_allowed_page_url(origin + "/", validated_origins):
            return origin
    if validated_origins:
        scheme, host, port = validated_origins[0]
        return _format_origin(scheme, host, port)
    return "https://chatgpt.com"


def _evaluate_prepared_info(
    info: dict[str, Any] | None,
    *,
    expected_session_id: str | None,
    created_target: bool,
    cdp_base: str,
    cdp_port: int,
    target_id: str,
    require_history: bool = False,
) -> dict[str, Any]:
    def _cleanup_if_created() -> None:
        if created_target and target_id:
            _close_cdp_target(cdp_base, cdp_port, target_id)

    if info is None:
        _cleanup_if_created()
        return {
            "status": "not_ready",
            "reason": "page_inspect_failed",
            "message": "未能读取 ChatGPT 网页状态，问题已保留，请确认页面已加载后重试。",
        }
    if info.get("cloudflareChallenge"):
        _cleanup_if_created()
        return {
            "status": "needs_manual_action",
            "reason": "cloudflare_challenge",
            "message": "ChatGPT 网页处于 Cloudflare 安全验证，请在浏览器中人工完成后再发送，问题已保留。",
            "page_url": str(info.get("url") or ""),
            "page_title": str(info.get("title") or ""),
        }
    if info.get("loginRequired"):
        _cleanup_if_created()
        return {
            "status": "needs_manual_action",
            "reason": "login_required",
            "message": "ChatGPT 网页尚未登录，请在浏览器中人工登录后再发送，问题已保留。",
            "page_url": str(info.get("url") or ""),
            "page_title": str(info.get("title") or ""),
        }
    resolved_sid = str(info.get("resolvedSessionId") or "")
    if expected_session_id and resolved_sid != expected_session_id:
        _cleanup_if_created()
        return {
            "status": "unverified",
            "reason": "session_mismatch",
            "message": "原 ChatGPT 网页会话不可用或会话 ID 不一致，问题已保留，请新建聊天或检查浏览器页面。",
            "page_url": str(info.get("url") or ""),
        }
    if not expected_session_id and (resolved_sid or info.get("turns")):
        _cleanup_if_created()
        return {
            "status": "not_ready",
            "reason": "unexpected_existing_session",
            "message": "新建 ChatGPT 对话页意外进入了已有会话，为避免污染旧对话已取消发送，问题已保留。",
            "page_url": str(info.get("url") or ""),
        }
    if info.get("isStreaming"):
        _cleanup_if_created()
        return {
            "status": "busy",
            "reason": "page_busy",
            "message": "目标 ChatGPT 网页正在生成回答，请等待生成完成后再发送，问题已保留。",
            "page_url": str(info.get("url") or ""),
        }
    if require_history and expected_session_id and not info.get("turns"):
        _cleanup_if_created()
        return {
            "status": "not_ready",
            "reason": "history_not_loaded",
            "message": "原 ChatGPT 网页会话历史尚未加载完成，问题已保留，请等待页面加载后重试。",
            "page_url": str(info.get("url") or ""),
        }
    if not info.get("hasComposer"):
        _cleanup_if_created()
        return {
            "status": "not_ready",
            "reason": "composer_missing",
            "message": "ChatGPT 网页未检测到可用的提问输入框，问题已保留，请确认页面就绪后重试。",
            "page_url": str(info.get("url") or ""),
        }
    return {
        "status": "prepared",
        "reason": "ready",
        "message": "ChatGPT 网页已就绪。",
        "target_id": str(info.get("targetId") or target_id),
        "ws_url": str(info.get("wsUrl") or ""),
        "page_url": str(info.get("url") or ""),
        "page_title": str(info.get("title") or ""),
        "session_id": resolved_sid,
        "prior_turn_count": len(info.get("turns") or []),
        "created_target": bool(created_target),
        "composer_kind": str(info.get("composerKind") or ""),
    }


def prepare_chatgpt_web_target(
    *,
    cdp_url: str | None = None,
    expected_session_id: str | None = None,
    expected_session_url: str | None = None,
    allowed_origins: list[str] | tuple[str, ...] | None = None,
    base_url: str | None = None,
    excluded_target_ids: list[str] | tuple[str, ...] | set[str] | None = None,
    timeout: float = 15.0,
    poll_interval: float = 0.2,
) -> dict[str, Any]:
    """Phase 1 of live submit: locate/prepare a clean ChatGPT tab without mutating existing chats."""
    try:
        cdp_base, _host, cdp_port = validate_cdp_url(cdp_url)
        validated_origins = resolve_allowed_origins(allowed_origins)
    except ValueError as exc:
        return {"status": "error", "reason": "invalid_cdp_config", "message": str(exc)}

    exp_session = str(expected_session_id or "").strip() or None
    exp_url = str(expected_session_url or "").strip() or None
    excluded_ids = {str(x or "").strip() for x in (excluded_target_ids or ()) if str(x or "").strip()}
    if exp_url and (not is_allowed_page_url(exp_url, validated_origins) or (exp_session and extract_session_id(exp_url) != exp_session)):
        exp_url = None

    total_timeout = max(1.0, float(timeout or 15.0))
    interval = max(0.05, min(1.0, float(poll_interval or 0.2)))
    deadline = time.monotonic() + total_timeout

    try:
        targets = cdp_http_json(cdp_base, "/json/list", timeout=min(3.0, total_timeout))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {
            "status": "error",
            "reason": "cdp_unreachable",
            "message": f"无法连接本机 Chrome 调试端口（{cdp_base}）：{exc}",
        }
    if not isinstance(targets, list):
        return {"status": "error", "reason": "cdp_invalid_targets", "message": "本机 Chrome 返回的页面列表格式无效。"}

    pages = [
        item for item in targets
        if isinstance(item, dict)
        and item.get("type") == "page"
        and isinstance(item.get("webSocketDebuggerUrl"), str)
        and item["webSocketDebuggerUrl"].strip()
    ]
    allowed_pages = [item for item in pages if is_allowed_page_url(str(item.get("url") or ""), validated_origins)]
    auth_pages = [item for item in pages if is_auth_page_url(str(item.get("url") or ""))]

    # Case 1: Continuation on an existing /c/<session_id> conversation.
    if exp_session:
        matching_targets = [
            item for item in allowed_pages
            if extract_session_id(str(item.get("url") or "")) == exp_session
        ]
        if matching_targets:
            target = matching_targets[0]
            target_tid = str(target.get("id") or "")
            if target_tid in excluded_ids:
                return {
                    "status": "busy",
                    "reason": "page_busy",
                    "message": "目标 ChatGPT 网页会话正在处理另一条提问，请稍候再试，问题已保留。",
                    "page_url": str(target.get("url") or ""),
                }
            info = _wait_for_target_inspection(
                cdp_base,
                cdp_port,
                target_tid,
                validated_origins,
                deadline,
                expected_session_id=exp_session,
                expect_history=True,
                poll_interval=interval,
                composer_grace=None,
            )
            return _evaluate_prepared_info(
                info,
                expected_session_id=exp_session,
                created_target=False,
                cdp_base=cdp_base,
                cdp_port=cdp_port,
                target_id=target_tid,
                require_history=True,
            )

        # No open tab for exp_session: verify existing allowed tabs are not all blocked before opening one.
        inspections = []
        for target in allowed_pages:
            if time.monotonic() >= deadline:
                break
            if str(target.get("id") or "") in excluded_ids:
                continue
            try:
                inspected = _inspect_and_annotate(target, cdp_port, deadline, validated_origins)
            except (CDPError, TimeoutError, OSError, RuntimeError, ValueError, websocket.WebSocketException):
                continue
            if inspected is not None:
                inspections.append(inspected)
        usable = [item for item in inspections if not item.get("cloudflareChallenge") and not item.get("loginRequired")]
        if inspections and not usable:
            cf_pages = [item for item in inspections if item.get("cloudflareChallenge")]
            if cf_pages:
                return _evaluate_prepared_info(
                    cf_pages[0], expected_session_id=exp_session, created_target=False,
                    cdp_base=cdp_base, cdp_port=cdp_port, target_id="",
                )
            return _evaluate_prepared_info(
                inspections[0], expected_session_id=exp_session, created_target=False,
                cdp_base=cdp_base, cdp_port=cdp_port, target_id="",
            )
        if not allowed_pages and auth_pages:
            return {
                "status": "needs_manual_action",
                "reason": "login_required",
                "message": "ChatGPT 网页尚未登录，请在浏览器中人工登录后再发送，问题已保留。",
                "page_url": str(auth_pages[0].get("url") or ""),
            }

        origin = _resolve_origin_for_new_target(
            base_url=base_url,
            usable_pages=usable,
            allowed_pages=allowed_pages,
            validated_origins=validated_origins,
        )
        session_url = exp_url or f"{origin}/c/{exp_session}"
        if not is_allowed_page_url(session_url, validated_origins):
            return {
                "status": "unverified",
                "reason": "disallowed_page_url",
                "message": "原会话地址不属于允许的 ChatGPT 网页域名。",
            }
        try:
            new_target_id = _create_cdp_target(cdp_base, cdp_port, session_url, deadline)
        except Exception as exc:
            return {
                "status": "error",
                "reason": "create_target_failed",
                "message": f"无法打开原 ChatGPT 会话标签页：{type(exc).__name__}",
            }
        info = _wait_for_target_inspection(
            cdp_base,
            cdp_port,
            new_target_id,
            validated_origins,
            deadline,
            expected_session_id=exp_session,
            expect_history=True,
            poll_interval=interval,
            composer_grace=None,
        )
        return _evaluate_prepared_info(
            info,
            expected_session_id=exp_session,
            created_target=True,
            cdp_base=cdp_base,
            cdp_port=cdp_port,
            target_id=new_target_id,
            require_history=True,
        )

    # Case 2: New independent chat (never contaminate existing conversation tabs or in-flight targets).
    candidate_pages = [item for item in allowed_pages if str(item.get("id") or "") not in excluded_ids]
    inspections: list[dict[str, Any]] = []
    for target in candidate_pages:
        now = time.monotonic()
        if now >= deadline:
            break
        remaining = deadline - now
        target_url = str(target.get("url") or "")
        is_home = is_new_chat_home_url(target_url)
        per_tab_budget = min(remaining, 6.0 if is_home else 2.0)
        per_tab_grace = min(2.2, max(1.0, remaining * 0.5)) if is_home else 0.4
        try:
            inspected = _wait_for_target_inspection(
                cdp_base,
                cdp_port,
                str(target.get("id") or ""),
                validated_origins,
                now + per_tab_budget,
                expected_session_id=None,
                poll_interval=interval,
                composer_grace=per_tab_grace,
            )
        except (CDPError, TimeoutError, OSError, RuntimeError, ValueError, websocket.WebSocketException):
            continue
        if inspected is not None:
            inspections.append(inspected)

    usable = [item for item in inspections if not item.get("cloudflareChallenge") and not item.get("loginRequired")]
    if inspections and not usable:
        cf_pages = [item for item in inspections if item.get("cloudflareChallenge")]
        if cf_pages:
            return _evaluate_prepared_info(
                cf_pages[0], expected_session_id=None, created_target=False,
                cdp_base=cdp_base, cdp_port=cdp_port, target_id="",
            )
        return _evaluate_prepared_info(
            inspections[0], expected_session_id=None, created_target=False,
            cdp_base=cdp_base, cdp_port=cdp_port, target_id="",
        )
    if not allowed_pages and auth_pages:
        return {
            "status": "needs_manual_action",
            "reason": "login_required",
            "message": "ChatGPT 网页尚未登录，请在浏览器中人工登录后再发送，问题已保留。",
            "page_url": str(auth_pages[0].get("url") or ""),
        }

    # Reuse an already-open clean blank home tab (path == '/' only, not /gpts or /library) when available.
    blank_pages = [
        item for item in usable
        if str(item.get("targetId") or "") not in excluded_ids
        and not item.get("resolvedSessionId")
        and not item.get("turns")
        and is_new_chat_home_url(str(item.get("url") or ""))
    ]
    if blank_pages:
        ready_blank = [item for item in blank_pages if not item.get("isStreaming") and item.get("hasComposer")]
        chosen = ready_blank[0] if ready_blank else blank_pages[0]
        return _evaluate_prepared_info(
            chosen,
            expected_session_id=None,
            created_target=False,
            cdp_base=cdp_base,
            cdp_port=cdp_port,
            target_id=str(chosen.get("targetId") or ""),
        )

    # All existing tabs carry prior conversations, are non-home routes, or are in-flight: open a fresh tab.
    origin = _resolve_origin_for_new_target(
        base_url=base_url,
        usable_pages=usable,
        allowed_pages=allowed_pages,
        validated_origins=validated_origins,
    )
    new_chat_url = f"{origin}/"
    if not is_allowed_page_url(new_chat_url, validated_origins):
        return {
            "status": "unverified",
            "reason": "disallowed_page_url",
            "message": "新建对话地址不属于允许的 ChatGPT 网页域名。",
        }
    try:
        new_target_id = _create_cdp_target(cdp_base, cdp_port, new_chat_url, deadline)
    except Exception as exc:
        return {
            "status": "error",
            "reason": "create_target_failed",
            "message": f"无法新建 ChatGPT 网页标签页：{type(exc).__name__}",
        }
    info = _wait_for_target_inspection(
        cdp_base,
        cdp_port,
        new_target_id,
        validated_origins,
        deadline,
        expected_session_id=None,
        poll_interval=interval,
        composer_grace=None,
    )
    return _evaluate_prepared_info(
        info,
        expected_session_id=None,
        created_target=True,
        cdp_base=cdp_base,
        cdp_port=cdp_port,
        target_id=new_target_id,
    )


def cancel_prepared_target(
    prepared: dict[str, Any] | None,
    *,
    cdp_url: str | None = None,
) -> bool:
    """Safely close a newly-created blank tab when MC cancels before dispatch."""
    if not isinstance(prepared, dict) or not prepared.get("created_target"):
        return False
    target_id = str(prepared.get("target_id") or "").strip()
    if not target_id:
        return False
    try:
        cdp_base, _host, cdp_port = validate_cdp_url(cdp_url)
    except ValueError:
        return False
    return _close_cdp_target(cdp_base, cdp_port, target_id)


_COMPOSER_HELPER_JS = r"""
  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.hidden) return false;
    if (el.tagName === "INPUT" && String(el.type || "").toLowerCase() === "hidden") return false;
    const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
    if (style && (style.display === "none" || style.visibility === "hidden" || style.opacity === "0")) {
      return false;
    }
    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    if (rect && rect.width === 0 && rect.height === 0) return false;
    return true;
  }

  function isInExcludedContainer(el) {
    if (!el || !el.closest) return false;
    return Boolean(el.closest("[data-message-author-role], [data-user-message-bubble], [data-chatgpt-assistant-response], [data-response-body], nav, aside, [role='dialog']"));
  }

  function findComposer() {
    const selectors = [
      "#prompt-textarea",
      "div#prompt-textarea[contenteditable='true']",
      "textarea#prompt-textarea",
      "div.ProseMirror[contenteditable='true']",
      "div[contenteditable='true'][data-testid*='prompt']",
      "div[contenteditable='true'][role='textbox']",
      "textarea[name='prompt-textarea']",
      "textarea[data-testid*='prompt']",
      "textarea[placeholder]"
    ];
    for (const sel of selectors) {
      const nodes = Array.from(document.querySelectorAll(sel));
      for (const el of nodes) {
        if (!isVisible(el) || isInExcludedContainer(el)) continue;
        if (el.tagName === "TEXTAREA" || el.tagName === "INPUT") {
          if (el.disabled || el.readOnly) continue;
          return { el, kind: "textarea" };
        }
        const ce = String(el.getAttribute("contenteditable") || "").toLowerCase();
        if ((el.isContentEditable || ce === "" || ce === "true" || ce === "plaintext-only") && ce !== "false" && el.getAttribute("aria-disabled") !== "true") {
          return { el, kind: "contenteditable" };
        }
      }
    }
    return null;
  }

  function readComposerText(el, kind) {
    if (!el) return "";
    if (kind === "textarea") return String(el.value || "");
    const ps = Array.from(el.querySelectorAll("p"));
    if (ps.length > 0) {
      return ps.map(p => (p.textContent || "")).join("\n");
    }
    return String(el.innerText || el.textContent || "");
  }

  function findSendButton(composerEl) {
    const comp = composerEl || (findComposer() && findComposer().el) || null;
    const compForm = comp && comp.closest ? comp.closest("form") : null;
    const specificSelectors = [
      "button[data-testid='send-button']",
      "button[data-testid='composer-send-button']",
      "button[aria-label*='Send' i]",
      "button[aria-label*='发送']"
    ];
    function isExcludedBtn(btn) {
      const testId = String(btn.getAttribute("data-testid") || "").toLowerCase();
      const label = String(btn.getAttribute("aria-label") || "").toLowerCase();
      return (
        testId.includes("stop") ||
        testId.includes("attach") ||
        testId.includes("voice") ||
        testId.includes("speech") ||
        label.includes("stop") ||
        label.includes("停止") ||
        label.includes("语音") ||
        label.includes("附件")
      );
    }
    let disabledCandidate = null;
    function scan(root, selectors, skipExcludedContainers) {
      if (!root) return null;
      for (const sel of selectors) {
        const nodes = Array.from(root.querySelectorAll(sel));
        for (const btn of nodes) {
          if (!isVisible(btn)) continue;
          if (skipExcludedContainers && isInExcludedContainer(btn)) continue;
          if (isExcludedBtn(btn)) continue;
          const disabled = Boolean(btn.disabled || btn.getAttribute("aria-disabled") === "true");
          if (!disabled) {
            return { btn, enabled: true };
          }
          if (!disabledCandidate) {
            disabledCandidate = btn;
          }
        }
      }
      return null;
    }
    if (compForm) {
      const hit = scan(compForm, specificSelectors, false);
      if (hit) return hit;
    }
    const docHit = scan(document, specificSelectors, true);
    if (docHit) return docHit;
    if (compForm) {
      const submitHit = scan(compForm, ["button[type='submit']"], false);
      if (submitHit) return submitHit;
    }
    if (disabledCandidate) {
      return { btn: disabledCandidate, enabled: false };
    }
    return null;
  }
"""


def _build_fill_composer_js(question: str) -> str:
    encoded_q = json.dumps(question, ensure_ascii=False)
    return (
        "(() => {"
        + _COMPOSER_HELPER_JS
        + f"""
  const text = {encoded_q};
  const found = findComposer();
  if (!found) {{
    return JSON.stringify({{ ok: false, reason: "composer_missing" }});
  }}
  const {{ el, kind }} = found;
  el.focus();
  if (kind === "textarea") {{
    const proto = el.tagName === "TEXTAREA" ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
    const descriptor = proto ? Object.getOwnPropertyDescriptor(proto, "value") : null;
    if (descriptor && typeof descriptor.set === "function") {{
      descriptor.set.call(el, text);
    }} else {{
      el.value = text;
    }}
    try {{
      el.dispatchEvent(new InputEvent("input", {{ bubbles: true, composed: true, inputType: "insertText", data: text }}));
    }} catch (_err) {{
      el.dispatchEvent(new Event("input", {{ bubbles: true }}));
    }}
    el.dispatchEvent(new Event("change", {{ bubbles: true }}));
  }} else {{
    // Single canonical DOM write path for ProseMirror/contenteditable:
    // never dispatch beforeinput(insertText) after mutating DOM (would duplicate text).
    while (el.firstChild) {{
      el.removeChild(el.firstChild);
    }}
    const lines = text.split(/\\r\\n|\\r|\\n/);
    for (const line of lines) {{
      const p = document.createElement("p");
      if (line.length === 0) {{
        p.appendChild(document.createElement("br"));
      }} else {{
        p.appendChild(document.createTextNode(line));
      }}
      el.appendChild(p);
    }}
    try {{
      const sel = window.getSelection();
      if (sel) {{
        const range = document.createRange();
        range.selectNodeContents(el);
        range.collapse(false);
        sel.removeAllRanges();
        sel.addRange(range);
      }}
    }} catch (_err) {{}}
    try {{
      el.dispatchEvent(new InputEvent("input", {{ bubbles: true, composed: true, inputType: "insertText", data: text }}));
    }} catch (_err) {{
      el.dispatchEvent(new Event("input", {{ bubbles: true }}));
    }}
    el.dispatchEvent(new Event("change", {{ bubbles: true }}));
  }}
  const sendInfo = findSendButton(el);
  return JSON.stringify({{
    ok: true,
    kind,
    editorText: readComposerText(el, kind),
    hasSendButton: Boolean(sendInfo),
    sendEnabled: Boolean(sendInfo && sendInfo.enabled)
  }});
}})()
"""
    )


_CLEAR_AND_FOCUS_COMPOSER_JS = (
    "(() => {"
    + _COMPOSER_HELPER_JS
    + """
  const found = findComposer();
  if (!found) return JSON.stringify({ ok: false, reason: "composer_missing" });
  const { el, kind } = found;
  el.focus();
  if (kind === "textarea") {
    const proto = el.tagName === "TEXTAREA" ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
    const descriptor = proto ? Object.getOwnPropertyDescriptor(proto, "value") : null;
    if (descriptor && typeof descriptor.set === "function") descriptor.set.call(el, "");
    else el.value = "";
  } else {
    while (el.firstChild) el.removeChild(el.firstChild);
    try {
      const sel = window.getSelection();
      if (sel) {
        const range = document.createRange();
        range.selectNodeContents(el);
        range.collapse(true);
        sel.removeAllRanges();
        sel.addRange(range);
      }
    } catch (_err) {}
  }
  try {
    el.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, inputType: "deleteContentBackward", data: null }));
  } catch (_err) {
    el.dispatchEvent(new Event("input", { bubbles: true }));
  }
  return JSON.stringify({ ok: true, kind });
})()
"""
)


_CLICK_SEND_BUTTON_JS = (
    "(() => {"
    + _COMPOSER_HELPER_JS
    + """
  const found = findComposer();
  if (!found) {
    return JSON.stringify({ ok: false, reason: "composer_missing" });
  }
  const sendInfo = findSendButton(found.el);
  if (sendInfo && sendInfo.enabled && sendInfo.btn) {
    sendInfo.btn.click();
    return JSON.stringify({ ok: true, method: "button" });
  }
  found.el.focus();
  return JSON.stringify({
    ok: false,
    reason: sendInfo ? "send_button_disabled" : "send_button_missing",
    kind: found.kind
  });
})()
"""
)


def _eval_json_on_page(page: CDP, expression: str, deadline: float) -> dict[str, Any]:
    eval_deadline = min(deadline, time.monotonic() + 8.0)
    response = ready_call(
        page,
        "Runtime.evaluate",
        {"expression": expression, "returnByValue": True},
        eval_deadline,
    )
    exception = response.get("exceptionDetails")
    if exception:
        raise RuntimeError(f"页面交互脚本执行失败: {exception.get('text') or 'unknown'}")
    raw = response.get("result", {}).get("value")
    if not isinstance(raw, str):
        raise RuntimeError("页面交互脚本未返回有效结果。")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise RuntimeError("页面交互结果格式异常。")
    return data


def _cdp_insert_multiline_text(page: CDP, question: str, deadline: float) -> None:
    """Fallback text entry via native CDP Input.insertText (no clipboard)."""
    lines = question.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for idx, line in enumerate(lines):
        if line:
            ready_call(page, "Input.insertText", {"text": line}, deadline)
        if idx + 1 < len(lines):
            # Shift+Enter inserts a newline without submitting the composer.
            for event_type in ("rawKeyDown", "char", "keyUp"):
                params: dict[str, Any] = {
                    "type": event_type,
                    "modifiers": 8,
                    "key": "Enter",
                    "code": "Enter",
                    "windowsVirtualKeyCode": 13,
                    "nativeVirtualKeyCode": 13,
                }
                if event_type == "char":
                    params["text"] = "\r"
                    params["unmodifiedText"] = "\r"
                ready_call(page, "Input.dispatchKeyEvent", params, deadline)


def _cdp_press_enter(page: CDP, deadline: float) -> None:
    for event_type in ("rawKeyDown", "char", "keyUp"):
        params: dict[str, Any] = {
            "type": event_type,
            "key": "Enter",
            "code": "Enter",
            "windowsVirtualKeyCode": 13,
            "nativeVirtualKeyCode": 13,
        }
        if event_type == "char":
            params["text"] = "\r"
            params["unmodifiedText"] = "\r"
        ready_call(page, "Input.dispatchKeyEvent", params, deadline)


def send_and_read_chatgpt_web_turn(
    *,
    prepared: dict[str, Any],
    receipt: dict[str, Any] | None,
    question: str,
    cdp_url: str | None = None,
    expected_session_id: str | None = None,
    allowed_origins: list[str] | tuple[str, ...] | None = None,
    timeout: float = 180.0,
    poll_interval: float = 0.4,
    stability_checks: int = 2,
) -> dict[str, Any]:
    """Phase 2 of live submit: fill & click once (never resend), wait for completion, return Markdown."""
    base = _response_base(receipt)
    clean_question = str(question or "")
    if not clean_question.strip():
        return {**base, "status": "unverified", "reason": "empty_question", "message": "目标提问为空，无法提交到网页。", "dispatched": False}
    if not isinstance(prepared, dict) or prepared.get("status") != "prepared":
        return {**base, "status": "error", "reason": "invalid_prepared_target", "message": "缺少已就绪的 ChatGPT 网页目标。", "dispatched": False}

    try:
        cdp_base, _host, cdp_port = validate_cdp_url(cdp_url)
        validated_origins = resolve_allowed_origins(allowed_origins)
    except ValueError as exc:
        return {**base, "status": "error", "reason": "invalid_cdp_config", "message": str(exc), "dispatched": False}

    target_id = str(prepared.get("target_id") or "").strip()
    if not target_id:
        return {**base, "status": "error", "reason": "missing_target_id", "message": "缺少目标标签页 ID。", "dispatched": False}

    prior_turn_count = max(0, int(prepared.get("prior_turn_count") or 0))
    exp_session = str(expected_session_id or prepared.get("session_id") or "").strip() or None
    total_timeout = max(0.5, float(timeout or 180.0))
    interval = max(0.05, min(2.0, float(poll_interval or 0.4)))
    required_stable = max(1, int(stability_checks or 2))
    deadline = time.monotonic() + total_timeout

    # Locate the prepared tab and perform a final pre-dispatch sanity check.
    try:
        target = _find_target_by_id(cdp_base, target_id, timeout=min(3.0, total_timeout))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {
            **base,
            "status": "error",
            "reason": "cdp_unreachable",
            "message": f"无法连接本机 Chrome 调试端口（{cdp_base}）：{exc}",
            "dispatched": False,
        }
    if target is None:
        return {
            **base,
            "status": "error",
            "reason": "target_closed",
            "message": "已准备的 ChatGPT 网页标签页已关闭，未能提交问题。",
            "dispatched": False,
        }

    try:
        pre_info = _inspect_and_annotate(target, cdp_port, min(deadline, time.monotonic() + 8.0), validated_origins)
    except (CDPError, TimeoutError, OSError, RuntimeError, ValueError, websocket.WebSocketException) as exc:
        return {
            **base,
            "status": "error",
            "reason": "precheck_failed",
            "message": f"提交前检测 ChatGPT 网页失败：{type(exc).__name__}",
            "dispatched": False,
        }

    if pre_info is None:
        return {**base, "status": "unverified", "reason": "disallowed_page_url", "message": "目标页面已离开允许的 ChatGPT 域名。", "dispatched": False}
    if pre_info.get("cloudflareChallenge"):
        return {
            **base,
            "status": "needs_manual_action",
            "reason": "cloudflare_challenge",
            "message": "ChatGPT 网页出现 Cloudflare 安全验证，未提交问题，请在浏览器人工处理。",
            "page_url": str(pre_info.get("url") or ""),
            "dispatched": False,
        }
    if pre_info.get("loginRequired"):
        return {
            **base,
            "status": "needs_manual_action",
            "reason": "login_required",
            "message": "ChatGPT 网页需要重新登录，未提交问题，请在浏览器人工登录。",
            "page_url": str(pre_info.get("url") or ""),
            "dispatched": False,
        }
    if exp_session and pre_info.get("resolvedSessionId") != exp_session:
        return {
            **base,
            "status": "unverified",
            "reason": "session_mismatch",
            "message": "目标网页会话 ID 已变化，未提交问题。",
            "page_url": str(pre_info.get("url") or ""),
            "dispatched": False,
        }
    if not exp_session and (pre_info.get("resolvedSessionId") or pre_info.get("turns")):
        return {
            **base,
            "status": "not_ready",
            "reason": "unexpected_existing_session",
            "message": "新建 ChatGPT 对话页已进入已有会话，未提交问题。",
            "page_url": str(pre_info.get("url") or ""),
            "dispatched": False,
        }
    if pre_info.get("isStreaming"):
        return {
            **base,
            "status": "busy",
            "reason": "page_busy",
            "message": "目标 ChatGPT 网页正在生成回答，未提交问题。",
            "page_url": str(pre_info.get("url") or ""),
            "dispatched": False,
        }
    if not pre_info.get("hasComposer"):
        return {
            **base,
            "status": "not_ready",
            "reason": "composer_missing",
            "message": "ChatGPT 网页未检测到可用的提问输入框，未提交问题。",
            "page_url": str(pre_info.get("url") or ""),
            "dispatched": False,
        }

    # Synchronize prior_turn_count from the live pre-dispatch inspection snapshot.
    prior_turn_count = max(prior_turn_count, len(pre_info.get("turns") or []))

    # Fill and dispatch ONCE (never auto-resend after dispatch).
    dispatch_deadline = min(deadline, time.monotonic() + 10.0)
    try:
        page = cdp_connect(target["webSocketDebuggerUrl"], cdp_port, timeout=min(5.0, max(0.2, dispatch_deadline - time.monotonic())))
    except Exception as exc:
        return {
            **base,
            "status": "error",
            "reason": "cdp_connect_failed",
            "message": f"提交前连接 ChatGPT 网页失败（{type(exc).__name__}），未提交问题。",
            "dispatched": False,
        }

    def _poll_click_send(max_wait: float) -> dict[str, Any]:
        click_limit = min(dispatch_deadline, time.monotonic() + max(0.0, max_wait))
        last_click: dict[str, Any] = {"ok": False, "reason": "send_button_missing"}
        while True:
            last_click = _eval_json_on_page(page, _CLICK_SEND_BUTTON_JS, dispatch_deadline)
            if last_click.get("ok") or last_click.get("reason") == "composer_missing":
                return last_click
            now_inner = time.monotonic()
            if now_inner >= click_limit:
                return last_click
            time.sleep(min(0.06, max(0.0, click_limit - now_inner)))

    dispatch_attempted = False
    try:
        fill_res = _eval_json_on_page(page, _build_fill_composer_js(clean_question), dispatch_deadline)
        if not fill_res.get("ok"):
            return {
                **base,
                "status": "not_ready",
                "reason": str(fill_res.get("reason") or "fill_failed"),
                "message": "未能向 ChatGPT 网页输入框填入问题，未提交问题。",
                "dispatched": False,
            }

        text_matches = normalize_question_exact(fill_res.get("editorText")) == normalize_question_exact(clean_question)
        click_res: dict[str, Any] = {"ok": False, "reason": "text_mismatch"}
        if text_matches:
            dispatch_attempted = True
            if fill_res.get("hasSendButton") and fill_res.get("sendEnabled"):
                click_res = _poll_click_send(0.0)
            else:
                # Reactive UIs may render send-button asynchronously (replacing voice button) or enable it shortly after input.
                click_res = _poll_click_send(0.6)

        if not click_res.get("ok") and click_res.get("reason") != "composer_missing":
            # Previous poll confirmed send button was never clicked; safe to fallback via CDP Input.insertText.
            dispatch_attempted = False
            clear_res = _eval_json_on_page(page, _CLEAR_AND_FOCUS_COMPOSER_JS, dispatch_deadline)
            if not clear_res.get("ok"):
                return {
                    **base,
                    "status": "not_ready",
                    "reason": str(clear_res.get("reason") or "composer_missing"),
                    "message": "提交时 ChatGPT 网页输入框已消失，未提交问题。",
                    "dispatched": False,
                }
            _cdp_insert_multiline_text(page, clean_question, dispatch_deadline)
            dispatch_attempted = True
            click_res = _poll_click_send(0.6)

        if not click_res.get("ok"):
            if click_res.get("reason") == "composer_missing":
                return {
                    **base,
                    "status": "not_ready",
                    "reason": "composer_missing",
                    "message": "提交时 ChatGPT 网页输入框已消失，未提交问题。",
                    "dispatched": False,
                }
            # Final Enter-key fallback when no clickable send button is exposed.
            dispatch_attempted = True
            _cdp_press_enter(page, dispatch_deadline)
    except Exception as exc:
        if not dispatch_attempted:
            return {
                **base,
                "status": "error",
                "reason": "fill_failed",
                "message": f"向 ChatGPT 网页填入问题失败（{type(exc).__name__}），未提交问题。",
                "dispatched": False,
            }
        return {
            **base,
            "status": "pending_verification",
            "reason": "dispatch_uncertain",
            "message": f"向 ChatGPT 网页提交问题时结果未确认（{type(exc).__name__}），不会自动重发，原轮次保持待核对。",
        }
    finally:
        try:
            page.close()
        except Exception:
            pass

    # Dispatched! Poll ONLY for the new turn (index >= prior_turn_count) and NEVER resend.
    last_candidate: tuple[str, str] | None = None
    stable_count = 0
    saw_streaming = False
    saw_incomplete = False
    did_final_sample = False
    last_reason = "user_message_not_observed"
    last_message = "已向 ChatGPT 网页发出提问，但等待回答超时，不会自动重发，原轮次保持待核对，可稍后右键读取。"

    while True:
        now = time.monotonic()
        sample_deadline = (
            max(deadline, now + min(1.0, max(0.25, interval)))
            if did_final_sample
            else deadline
        )
        remaining_sample = sample_deadline - now
        if remaining_sample <= 0:
            return {
                **base,
                "status": "pending_verification",
                "reason": last_reason,
                "message": last_message,
                "dispatched": True,
            }

        try:
            current_target = _find_target_by_id(cdp_base, target_id, timeout=min(3.0, max(0.05, remaining_sample)))
        except (urllib.error.URLError, OSError, ValueError):
            current_target = None

        if current_target is None:
            last_reason = "target_unreachable"
            last_message = "与 ChatGPT 网页标签页的连接中断，不会自动重发，原轮次保持待核对，可稍后右键读取。"
            if did_final_sample or time.monotonic() >= deadline:
                return {**base, "status": "pending_verification", "reason": last_reason, "message": last_message, "dispatched": True}
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            if time.monotonic() >= deadline:
                did_final_sample = True
            continue

        try:
            page_info = _inspect_and_annotate(current_target, cdp_port, sample_deadline, validated_origins)
        except (CDPError, TimeoutError, OSError, RuntimeError, ValueError, websocket.WebSocketException):
            page_info = None

        if page_info is None:
            actual_target_url = str(current_target.get("url") or "").strip()
            if is_auth_page_url(actual_target_url):
                return {
                    **base,
                    "status": "needs_manual_action",
                    "reason": "login_required",
                    "message": "ChatGPT 网页跳转至登录页，不会自动重发，原轮次保持待核对。",
                    "page_url": actual_target_url,
                    "dispatched": True,
                }
            if did_final_sample or time.monotonic() >= deadline:
                return {**base, "status": "pending_verification", "reason": last_reason, "message": last_message, "dispatched": True}
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            if time.monotonic() >= deadline:
                did_final_sample = True
            continue

        if page_info.get("cloudflareChallenge"):
            return {
                **base,
                "status": "needs_manual_action",
                "reason": "cloudflare_challenge",
                "message": "提交后页面出现 Cloudflare 安全验证，不会自动重发，原轮次保持待核对。",
                "page_url": str(page_info.get("url") or ""),
                "dispatched": True,
            }
        if page_info.get("loginRequired"):
            return {
                **base,
                "status": "needs_manual_action",
                "reason": "login_required",
                "message": "提交后页面需要重新登录，不会自动重发，原轮次保持待核对。",
                "page_url": str(page_info.get("url") or ""),
                "dispatched": True,
            }

        turns = page_info.get("turns") or []
        new_turns = turns[prior_turn_count:] if len(turns) > prior_turn_count else []
        matches = match_question_turns(new_turns, clean_question)

        if not matches:
            last_candidate = None
            stable_count = 0
            last_reason = "user_message_not_observed"
            last_message = "已向 ChatGPT 网页提交问题，但尚未在页面确认新轮次，不会自动重发，原轮次保持待核对。"
            if did_final_sample or time.monotonic() >= deadline:
                return {
                    **base,
                    "status": "pending_verification",
                    "reason": last_reason,
                    "message": last_message,
                    "page_url": str(page_info.get("url") or ""),
                    "dispatched": True,
                }
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            if time.monotonic() >= deadline:
                did_final_sample = True
            continue

        if len(matches) > 1:
            return {
                **base,
                "status": "unverified",
                "reason": "ambiguous_question",
                "message": "网页新轮次中出现多条相同问题，存在歧义，原轮次保持待核对。",
                "page_url": str(page_info.get("url") or ""),
                "dispatched": True,
            }

        session_id = str(page_info.get("resolvedSessionId") or "")
        if not session_id:
            last_candidate = None
            stable_count = 0
            last_reason = "missing_session_id"
            last_message = "ChatGPT 网页尚未分配会话 ID，不会自动重发，原轮次保持待核对。"
            if did_final_sample or time.monotonic() >= deadline:
                return {
                    **base,
                    "status": "pending_verification",
                    "reason": last_reason,
                    "message": last_message,
                    "page_url": str(page_info.get("url") or ""),
                    "dispatched": True,
                }
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            if time.monotonic() >= deadline:
                did_final_sample = True
            continue

        if exp_session and session_id != exp_session:
            return {
                **base,
                "status": "unverified",
                "reason": "session_mismatch",
                "message": "网页会话 ID 与已绑定会话不一致，已拒绝回填，原轮次保持待核对。",
                "page_url": str(page_info.get("url") or ""),
                "dispatched": True,
            }

        matched_turn = matches[0]
        answer_md = str(matched_turn.get("answer_md") or "").strip()
        is_streaming = bool(page_info.get("isStreaming") or matched_turn.get("streaming"))

        if is_streaming or not matched_turn.get("has_assistant") or not answer_md:
            last_candidate = None
            stable_count = 0
            if is_streaming:
                saw_streaming = True
                last_reason = "still_streaming"
                last_message = "ChatGPT 网页仍在生成回答且已超出等待时间，不会自动重发，原轮次保持待核对，可稍后右键读取。"
            else:
                saw_incomplete = True
                last_reason = "answer_incomplete"
                last_message = "ChatGPT 网页尚未返回完整回答，不会自动重发，原轮次保持待核对，可稍后右键读取。"
            if did_final_sample or time.monotonic() >= deadline:
                return {
                    **base,
                    "status": "pending_verification",
                    "reason": last_reason,
                    "message": last_message,
                    "page_url": str(page_info.get("url") or ""),
                    "dispatched": True,
                }
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            if time.monotonic() >= deadline:
                did_final_sample = True
            continue

        candidate_key = (session_id, answer_md)
        if candidate_key == last_candidate:
            stable_count += 1
        else:
            last_candidate = candidate_key
            stable_count = 1

        if stable_count >= required_stable:
            session_payload = {
                "id": session_id,
                "owner": base.get("chat_id", ""),
                "revision": base.get("revision"),
                "last": clean_question,
                "url": str(page_info.get("url") or ""),
                "source": "chatgpt_web",
            }
            return {
                **base,
                "status": "ok",
                "reason": "completed",
                "message": "已向 ChatGPT 网页提交问题并读取完整回答。",
                "answer": answer_md,
                "session": session_payload,
                "confirmed_web_settings": {
                    "confirmed": False,
                    "model": None,
                    "effort": None,
                    "reason": "web_settings_unverified",
                },
                "page_url": str(page_info.get("url") or ""),
                "page_title": str(page_info.get("title") or ""),
                "dispatched": True,
            }

        if did_final_sample or time.monotonic() >= deadline:
            reason = "still_streaming" if saw_streaming else ("answer_incomplete" if saw_incomplete else "answer_unstable")
            return {
                **base,
                "status": "pending_verification",
                "reason": reason,
                "message": "未能确认 ChatGPT 网页回答已稳定完成，不会自动重发，原轮次保持待核对，可稍后右键读取。",
                "page_url": str(page_info.get("url") or ""),
                "dispatched": True,
            }
        time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
        if time.monotonic() >= deadline:
            did_final_sample = True


def main_submit() -> int:
    """Two-phase worker protocol: prepare -> (send | cancel)."""
    print("ready", flush=True)
    line = sys.stdin.readline()
    if not line:
        return 2
    prepared: dict[str, Any] | None = None
    prep_cdp_url: str | None = None
    prep_allowed_origins: list[str] | None = None
    prep_expected_session: str | None = None
    try:
        req1 = json.loads(line)
        if not isinstance(req1, dict) or req1.get("cmd") != "prepare":
            raise ValueError("缺少有效的 prepare 请求。")
        prep_cdp_url = req1.get("cdp_url")
        prep_allowed_origins = req1.get("allowed_origins")
        prep_expected_session = req1.get("expected_session_id")
        prepared = prepare_chatgpt_web_target(
            cdp_url=prep_cdp_url,
            expected_session_id=prep_expected_session,
            expected_session_url=req1.get("expected_session_url"),
            allowed_origins=prep_allowed_origins,
            base_url=req1.get("base_url"),
            excluded_target_ids=req1.get("excluded_target_ids"),
            timeout=float(req1.get("timeout") or 15.0),
            poll_interval=float(req1.get("poll_interval") or 0.2),
        )
    except Exception as exc:
        prepared = {
            "status": "error",
            "reason": "worker_exception",
            "message": f"准备 ChatGPT 网页提交时发生异常：{type(exc).__name__}",
        }
    print(json.dumps(prepared, ensure_ascii=True), flush=True)
    if not isinstance(prepared, dict) or prepared.get("status") != "prepared":
        return 0

    # Wait for phase 2 command: send or cancel (EOF also cancels).
    line2 = sys.stdin.readline()
    if not line2:
        cancel_prepared_target(prepared, cdp_url=prep_cdp_url)
        return 0
    try:
        req2 = json.loads(line2)
        if not isinstance(req2, dict):
            raise ValueError("提交指令格式无效。")
        cmd = str(req2.get("cmd") or "")
        if cmd == "cancel":
            closed = cancel_prepared_target(prepared, cdp_url=prep_cdp_url)
            print(json.dumps({"status": "cancelled", "closed_target": closed}, ensure_ascii=True), flush=True)
            return 0
        if cmd != "send":
            raise ValueError("未知的第二阶段指令。")
        result = send_and_read_chatgpt_web_turn(
            prepared=prepared,
            receipt=req2.get("receipt"),
            question=str(req2.get("question") or ""),
            cdp_url=req2.get("cdp_url") if req2.get("cdp_url") is not None else prep_cdp_url,
            expected_session_id=req2.get("expected_session_id") or prep_expected_session,
            allowed_origins=req2.get("allowed_origins") if req2.get("allowed_origins") is not None else prep_allowed_origins,
            timeout=float(req2.get("timeout") or 180.0),
            poll_interval=float(req2.get("poll_interval") or 0.4),
            stability_checks=int(req2.get("stability_checks") or 2),
        )
    except Exception as exc:
        result = {
            "status": "error",
            "reason": "worker_exception",
            "message": f"提交 ChatGPT 网页问题时发生异常：{type(exc).__name__}",
        }
    print(json.dumps(result, ensure_ascii=True), flush=True)
    return 0


def main() -> int:
    print("ready", flush=True)
    line = sys.stdin.readline()
    if not line:
        return 2
    try:
        request = json.loads(line)
        if not isinstance(request, dict):
            raise ValueError("读取请求格式无效。")
        result = read_chatgpt_web_answer(
            receipt=request.get("receipt"),
            question=str(request.get("question") or ""),
            cdp_url=request.get("cdp_url"),
            page_url=request.get("page_url"),
            expected_session_id=request.get("expected_session_id"),
            allowed_origins=request.get("allowed_origins"),
            timeout=float(request.get("timeout") or 60.0),
            poll_interval=float(request.get("poll_interval") or 0.4),
            stability_checks=int(request.get("stability_checks") or 2),
        )
    except Exception as exc:
        result = {
            "status": "error",
            "reason": "worker_exception",
            "message": f"读取 ChatGPT 网页回答时发生异常：{type(exc).__name__}",
        }
    print(json.dumps(result, ensure_ascii=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
