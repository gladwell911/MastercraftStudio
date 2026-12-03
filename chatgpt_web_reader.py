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
    raw_input = str(cdp_url if cdp_url is not None else (os.environ.get("MC_CHATGPT_CDP_URL") or DEFAULT_CDP_URL))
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
    const all = Array.from(document.querySelectorAll("[data-message-author-role]"));
    return all.filter(node => {
      let p = node.parentElement;
      while (p) {
        if (p.hasAttribute && p.hasAttribute("data-message-author-role")) return false;
        p = p.parentElement;
      }
      return true;
    });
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
    const containers = Array.from(node.querySelectorAll(".markdown, .prose, [data-message-content]")).filter(c => {
      let p = c.parentElement;
      while (p && p !== node) {
        if (p.matches && p.matches(".markdown, .prose, [data-message-content]")) return false;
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
    document.querySelector(".result-streaming, [data-is-streaming='true'], [data-streaming='true']")
  );

  const messages = messageNodes.map(node => {
    const role = String(node.getAttribute("data-message-author-role") || "").toLowerCase();
    const messageId = String(node.getAttribute("data-message-id") || "");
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

  return JSON.stringify({
    url,
    title,
    readyState,
    cloudflareChallenge,
    loginRequired,
    isStreaming: hasGlobalStreaming,
    hasStopButton,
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
        validated_origins = validate_allowed_origins(allowed_origins)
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
