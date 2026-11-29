import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import tomllib
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
import tempfile
from datetime import datetime

from context_usage import cache_token_counts, normalize_context_usage
from browser_open import browser_open_argv, bundled_skill_root
from codex_windows_process import WindowsCodexProcess, start_windows_process
from remote_machine_config import resolve_onedrive_sj_root


CODEX_MODEL_PREFIX = "codex/"
DEFAULT_CODEX_MODEL = "codex/main"


class CodexRpcError(RuntimeError):
    """A JSON-RPC error response from the Codex App Server."""

    def __init__(self, message, *, code=None, rpc_message=""):
        super().__init__(message)
        self.code = code
        self.rpc_message = rpc_message


CODEX_MODEL_CONFIGS = {
    "codex/gpt-5.4-medium": {
        "model": "gpt-5.4",
        "model_reasoning_effort": "medium",
    },
    "codex/gpt-5.3-codex-spark-high": {
        "model": "gpt-5.3-codex-spark",
        "model_reasoning_effort": "high",
    },
}
CODEX_MODEL_BY_CONTEXT_WINDOW = {
    121600: "gpt-5.3-codex-spark",
    258400: "gpt-5-codex",
}
DEFAULT_INITIALIZE_TIMEOUT = 45
DEFAULT_REQUEST_TIMEOUT = 60
DEFAULT_CODEX_TURN_TIMEOUT = 300
DEFAULT_CODEX_APPROVAL_MODE = "auto-review"
DESKTOP_DEFAULT_CODEX_APPROVAL_MODE = "never"
DEFAULT_CODEX_APPROVAL_POLICY = "on-request"
DEFAULT_CODEX_SANDBOX = "danger-full-access"
DEFAULT_CODEX_APPROVALS_REVIEWER = "auto_review"
CODEX_SERVICE_TIER_FAST = "fast"
CODEX_SERVICE_TIER_STANDARD = ""


CODEX_APPROVAL_MODES = ("never", "on-request", "auto-review")


def normalize_codex_approval_mode(value: str | None) -> str:
    return value if value in CODEX_APPROVAL_MODES else DEFAULT_CODEX_APPROVAL_MODE


def resolve_native_approval_parameters(approval_policy=None, sandbox=None, approvals_reviewer=None):
    if approval_policy == "auto-review":
        raise ValueError("auto-review is a UI mode, not a native approval policy")
    manual = approval_policy is not None
    return {
        "approvalPolicy": approval_policy if manual else DEFAULT_CODEX_APPROVAL_POLICY,
        "sandbox": sandbox if sandbox is not None else ("danger-full-access" if manual else DEFAULT_CODEX_SANDBOX),
        "approvalsReviewer": approvals_reviewer if approvals_reviewer is not None else ("user" if manual else DEFAULT_CODEX_APPROVALS_REVIEWER),
    }


CODEX_SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")


def normalize_codex_sandbox(value: str | None) -> str:
    return value if value in CODEX_SANDBOX_MODES else DEFAULT_CODEX_SANDBOX


def codex_approval_parameters(value: str | None, sandbox: str | None = None) -> dict[str, str]:
    mode = normalize_codex_approval_mode(value)
    return {
        "approval_policy": "on-request" if mode == "auto-review" else mode,
        "sandbox": normalize_codex_sandbox(sandbox),
        "approvals_reviewer": "auto_review" if mode == "auto-review" else "user",
    }


def is_codex_model(model: str) -> bool:
    return str(model or "").strip().startswith(CODEX_MODEL_PREFIX)


def codex_cli_config_for_model(model: str) -> dict[str, str]:
    return dict(CODEX_MODEL_CONFIGS.get(str(model or "").strip(), {}))


def codex_disabled_features_for_model(model: str) -> tuple[str, ...]:
    normalized = str(model or "").strip()
    if normalized == "codex/gpt-5.3-codex-spark-high":
        return ("image_generation",)
    return ()


def normalize_codex_service_tier(value: str | None) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"fast", "快速"}:
        return CODEX_SERVICE_TIER_FAST
    return CODEX_SERVICE_TIER_STANDARD


def codex_service_tier_label(value: str | None) -> str:
    return "快速" if normalize_codex_service_tier(value) == CODEX_SERVICE_TIER_FAST else "标准"


def codex_model_label_for_model(model: str) -> str:
    config = codex_cli_config_for_model(model)
    model_name = str(config.get("model") or "").strip()
    effort = str(config.get("model_reasoning_effort") or "").strip()
    if model_name and effort:
        return f"{model_name} {effort}"
    return model_name


def resolve_codex_launch_command() -> list[str]:
    override = str(os.environ.get("CODEX_BIN") or "").strip()
    if override:
        return [override]

    if os.name == "nt":
        for candidate in ("codex.exe", "codex.cmd", "codex.bat", "codex"):
            resolved = shutil.which(candidate)
            if resolved:
                return [resolved]
        script_path = shutil.which("codex.ps1")
        if script_path:
            for shell_name in ("pwsh.exe", "pwsh", "powershell.exe", "powershell"):
                shell_path = shutil.which(shell_name)
                if shell_path:
                    return [shell_path, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script_path]
            raise FileNotFoundError("Found codex.ps1 but no pwsh/powershell executable is available.")

    resolved = shutil.which("codex")
    if resolved:
        return [resolved]
    raise FileNotFoundError("Codex CLI was not found. Install `codex` or set CODEX_BIN.")


def build_codex_app_server_command(
    cwd: str | None = None, codex_model: str = DEFAULT_CODEX_MODEL, *, model_config: dict[str, str] | None = None,
) -> list[str]:
    command = [
        *resolve_codex_launch_command(),
        "app-server",
        "--listen",
        "stdio://",
        "--analytics-default-enabled",
    ]
    legacy_config = codex_cli_config_for_model(codex_model)
    config = legacy_config if model_config is None else model_config
    for key, value in config.items():
        command.extend(["-c", f"{key}={json.dumps(value, ensure_ascii=False)}"])
    features = codex_disabled_features_for_model(codex_model) if config.get("model") == legacy_config.get("model") else ()
    for feature_name in features:
        command.extend(["--disable", feature_name])
    return command


def _codex_home_seed_files() -> tuple[str, ...]:
    return ("auth.json", "cap_sid", "config.toml", "models_cache.json", "version.json")


def _copy_codex_home_seed(source_home: Path, target_home: Path) -> None:
    for filename in _codex_home_seed_files():
        source_file = source_home / filename
        if not source_file.exists() or not source_file.is_file():
            continue
        try:
            shutil.copy2(source_file, target_home / filename)
        except Exception:
            pass


def _user_home() -> Path:
    return Path(os.environ.get("USERPROFILE") or str(Path.home()))


def _is_directory_link(path: Path) -> bool:
    try:
        return path.is_symlink() or bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except AttributeError:
        return path.is_symlink()
    except FileNotFoundError:
        return False


def _create_directory_link(source: Path, target: Path) -> None:
    try:
        target.symlink_to(source, target_is_directory=True)
        return
    except OSError as exc:
        if os.name != "nt":
            raise RuntimeError(f"Cannot link Codex directory {target} to {source}: {exc}") from exc
    # Junction creation does not require the symlink privilege or Developer Mode.
    quoted_target = str(target).replace("'", "''")
    quoted_source = str(source).replace("'", "''")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         f"New-Item -ItemType Junction -Path '{quoted_target}' -Target '{quoted_source}' -ErrorAction Stop | Out-Null"],
        capture_output=True, text=True, **_windows_popen_kwargs(),
    )
    if result.returncode or not _is_directory_link(target):
        raise RuntimeError(f"Cannot link Codex directory {target} to {source}: {result.stderr.strip()}")


def _link_user_directory(source: Path, target: Path) -> None:
    if not source.is_dir():
        return
    source = source.resolve()
    if source == target.absolute():
        raise RuntimeError(f"Codex directory cannot link to itself: {target}")
    linked = _is_directory_link(target)
    if linked and target.resolve() == source:
        return
    legacy = None
    if linked:
        # Remove only the reparse node; never enumerate its target.
        if target.is_symlink():
            target.unlink()
        else:
            target.rmdir()
    elif os.path.lexists(target):
        suffix = 0
        legacy = target.with_name(f"{target.name}.legacy-{datetime.now():%Y%m%d%H%M%S%f}")
        while os.path.lexists(legacy):
            suffix += 1
            legacy = target.with_name(f"{target.name}.legacy-{suffix}")
        target.rename(legacy)
    try:
        _create_directory_link(source, target)
    except Exception:
        if legacy is not None and not os.path.lexists(target):
            legacy.rename(target)
        raise


def _link_user_codex_directories(source_home: Path, target_home: Path) -> None:
    for name in ("skills", "plugins"):
        _link_user_directory(source_home / name, target_home / name)


def _plugin_settings(source_home: Path) -> dict:
    config = source_home / "config.toml"
    data = tomllib.loads(config.read_text(encoding="utf-8-sig")) if config.is_file() else {}
    return {key: data[key] for key in ("plugins", "marketplaces") if key in data}


def _toml_inline(value) -> str:
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(key, ensure_ascii=False)} = {_toml_inline(item)}" for key, item in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(_toml_inline(item) for item in value) + "]"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value).lower()
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return value.isoformat()


def _update_plugin_settings(target_home: Path, settings: dict) -> None:
    config = target_home / "config.toml"
    text = config.read_text(encoding="utf-8-sig") if config.is_file() else ""
    existing = tomllib.loads(text)
    kept = []
    section = None
    pending = ""
    keep_pending = False
    for line in text.splitlines(keepends=True):
        if pending:
            pending += line
            if keep_pending:
                kept.append(line)
            try:
                tomllib.loads(pending)
            except tomllib.TOMLDecodeError:
                continue
            pending = ""
            continue
        if line.lstrip().startswith("["):
            # Parsing the table header also handles quoted names and array tables.
            section = next(iter(tomllib.loads(line)), None)
        remove_root = section is None and re.match(r'^\s*(?:plugins|marketplaces|"plugins"|"marketplaces")\s*[.=]', line)
        keep_pending = section not in {"plugins", "marketplaces"} and not remove_root
        if "=" in line and not line.lstrip().startswith(("#", "[")):
            try:
                tomllib.loads(line)
            except tomllib.TOMLDecodeError:
                pending = line
        if keep_pending:
            kept.append(line)
    updated = "".join(f"{key} = {_toml_inline(value)}\n" for key, value in settings.items()) + "".join(kept)
    expected = {key: value for key, value in existing.items() if key not in {"plugins", "marketplaces"}}
    expected.update(settings)
    if tomllib.loads(updated) != expected:
        raise RuntimeError("Cannot update Codex plugin configuration without changing other settings")
    temporary = config.with_suffix(".toml.tmp")
    temporary.write_text(updated, encoding="utf-8")
    temporary.replace(config)


def _load_onedrive_codex_proxy(env: dict[str, str]) -> None:
    # Windows exposes uppercase keys when os.environ is copied into a dict.
    sj_root = resolve_onedrive_sj_root({
        "OneDriveConsumer": env.get("OneDriveConsumer") or env.get("ONEDRIVECONSUMER"),
        "OneDrive": env.get("OneDrive") or env.get("ONEDRIVE"),
    })
    if sj_root is None:
        return
    config_dir = sj_root.parent / "mc"
    paths = [config_dir / "codex-proxy.env"]
    computer = env.get("COMPUTERNAME", "")
    if re.fullmatch(r"[a-zA-Z0-9_-]+", computer):
        paths.append(config_dir / "machines" / f"{computer}.env")

    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError):
            continue
        for line in lines:
            key, separator, value = line.partition("=")
            key = key.strip()
            if not separator or key not in {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"}:
                continue
            value = value.strip()
            if value.startswith(('"', "'")):
                if len(value) < 2 or value[-1] != value[0]:
                    continue
                value = value[1:-1]
            if "\x00" not in value:
                env[key] = value


def build_codex_app_server_env(cwd: str | None = None) -> tuple[dict[str, str], Path | None]:
    env = os.environ.copy()
    workspace = Path(str(cwd or "").strip() or Path.cwd())
    try:
        codex_home = workspace / ".codex-home"
        codex_home.mkdir(parents=True, exist_ok=True)
    except Exception:
        codex_home = Path(tempfile.mkdtemp(prefix=".codex-home-"))
    source_home = _user_home() / ".codex"
    _copy_codex_home_seed(source_home, codex_home)
    _link_user_codex_directories(source_home, codex_home)
    env["CODEX_HOME"] = str(codex_home)
    return env, codex_home


def _candidate_codex_home_dirs(cwd: str | None = None) -> list[Path]:
    candidates: list[Path] = []
    if cwd:
        candidates.append(Path(str(cwd)).expanduser() / ".codex-home")
    env_home = str(os.environ.get("CODEX_HOME") or "").strip()
    if env_home:
        candidates.append(Path(env_home).expanduser())
    candidates.append(Path(os.environ.get("USERPROFILE") or str(Path.home())) / ".codex")
    out: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        out.append(candidate)
    return out


def read_codex_cli_model_label(cwd: str | None = None) -> str:
    for codex_home in _candidate_codex_home_dirs(cwd):
        config_path = codex_home / "config.toml"
        if not config_path.is_file():
            continue
        try:
            data = tomllib.loads(config_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        model = str(data.get("model") or "").strip()
        effort = str(data.get("model_reasoning_effort") or data.get("reasoning_effort") or "").strip()
        if model and effort:
            return f"{model} {effort}"
        if model:
            return model
    return ""


def _windows_popen_kwargs() -> dict:
    if os.name != "nt":
        return {}
    kwargs = {}
    creationflags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0) or 0)
    if creationflags:
        kwargs["creationflags"] = creationflags
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    use_show_window = int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0) or 0)
    hide_window = int(getattr(subprocess, "SW_HIDE", 0) or 0)
    if startupinfo_cls is not None:
        try:
            startupinfo = startupinfo_cls()
            if use_show_window:
                startupinfo.dwFlags |= use_show_window
            if hide_window:
                startupinfo.wShowWindow = hide_window
            kwargs["startupinfo"] = startupinfo
        except Exception:
            pass
    return kwargs


@dataclass
class CodexEvent:
    type: str
    thread_id: str = ""
    turn_id: str = ""
    item_id: str = ""
    text: str = ""
    raw_text: str = ""
    title: str = ""
    command: str = ""
    exit_code: int | None = None
    subtype: str = ""
    display_kind: str = ""
    phase: str = ""
    status: str = ""
    flags: list[str] = field(default_factory=list)
    request_id: str | int | None = None
    method: str = ""
    params: dict = field(default_factory=dict)
    data: dict = field(default_factory=dict)
    usage: dict = field(default_factory=dict)
    provider: str = "codex"
    event_id: str = ""
    fragment_id: str = ""
    offset: int | None = None
    session_id: str = ""
    stream_id: str = ""
    tool_call_id: str = ""
    revision: int | None = None
    origin_timestamp: float | None = None


_MIN_PROVIDER_EPOCH = 946684800.0  # 2000-01-01 UTC
_MAX_PROVIDER_EPOCH = 4102444800.0  # 2100-01-01 UTC


def _provider_origin_timestamp(*payloads: dict) -> float | None:
    """Return a schema-authoritative, plausible Unix origin in seconds."""
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        for key in ("created_at", "createdAt", "timestamp"):
            value = payload.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                parsed = float(value)
            elif isinstance(value, str) and value.strip():
                try:
                    parsed = float(value.strip())
                except ValueError:
                    try:
                        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
                        if moment.tzinfo is None or moment.utcoffset() is None:
                            continue
                        parsed = moment.timestamp()
                    except (ValueError, OverflowError, OSError):
                        continue
            else:
                continue
            if 1_000_000_000_000.0 <= parsed <= 4_102_444_800_000.0:
                parsed /= 1000.0
            if parsed == parsed and abs(parsed) != float("inf") and _MIN_PROVIDER_EPOCH <= parsed <= _MAX_PROVIDER_EPOCH:
                return parsed
    return None


def _first_non_empty(*values) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _item_title(item: dict) -> str:
    if not isinstance(item, dict):
        return ""
    return _first_non_empty(item.get("title"), item.get("name"), item.get("label"))


def _item_command(item: dict) -> str:
    if not isinstance(item, dict):
        return ""
    return _first_non_empty(item.get("command"), item.get("commandLine"), item.get("cmd"))


def _item_exit_code(item: dict) -> int | None:
    if not isinstance(item, dict):
        return None
    value = item.get("exitCode")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _item_file_change_summary(item: dict) -> str:
    if not isinstance(item, dict):
        return "File change"
    path = _first_non_empty(item.get("path"), item.get("filePath"), item.get("file"), item.get("uri"))
    if path:
        return f"Changed {path}"
    files = item.get("files")
    if isinstance(files, list) and files:
        first_file = files[0] if isinstance(files[0], dict) else {}
        first_path = _first_non_empty(
            first_file.get("path"),
            first_file.get("filePath"),
            first_file.get("file"),
            first_file.get("uri"),
        )
        if first_path:
            remaining = max(len(files) - 1, 0)
            if remaining:
                return f"Changed {first_path} and {remaining} more"
            return f"Changed {first_path}"
    return _first_non_empty(item.get("summary"), item.get("description"), "File change")


def _event_from_item(method: str, params: dict, raw: dict | None = None) -> CodexEvent:
    item = params.get("item") if isinstance(params.get("item"), dict) else {}
    item_type = str(item.get("type") or "").strip()
    raw_text = str(item.get("text") or "")
    title = _item_title(item)
    command = _item_command(item)
    exit_code = _item_exit_code(item)
    display_kind = "status"
    phase = str(item.get("phase") or "")
    text = _first_non_empty(raw_text, title)

    if item_type == "commandExecution":
        display_kind = "command"
        if isinstance(item.get("aggregatedOutput"), str):
            raw_text = item["aggregatedOutput"]
        text = _first_non_empty(raw_text, command, title)
    elif item_type == "agentMessage":
        display_kind = "commentary"
        text = raw_text
    elif item_type == "plan":
        display_kind = "plan"
        if method == "item/completed" and raw_text.strip():
            phase = "final_answer"
    elif item_type == "fileChange":
        display_kind = "artifact"
        text = _first_non_empty(raw_text, title, _item_file_change_summary(item))
    else:
        if command:
            display_kind = "command"
            text = _first_non_empty(raw_text, command, title)
        elif raw_text:
            display_kind = "commentary"
        elif title:
            display_kind = "status"
        elif any(item.get(key) for key in ("path", "filePath", "file", "uri", "files")):
            display_kind = "artifact"
            text = _item_file_change_summary(item)

    return CodexEvent(
        type="item_completed" if method.endswith("completed") else "item_started",
        thread_id=str(params.get("threadId") or ""),
        turn_id=str(params.get("turnId") or ""),
        item_id=str(item.get("id") or ""),
        text=text,
        raw_text=raw_text,
        title=title,
        command=command,
        exit_code=exit_code,
        subtype=item_type,
        display_kind=display_kind,
        phase=phase,
        status=str(item.get("status") or item_type),
        data=item,
        event_id=str(item.get("id") or ""),
        session_id=str(params.get("threadId") or ""),
        stream_id=str(item.get("id") or ""),
        tool_call_id=str(item.get("toolCallId") or item.get("callId") or ""),
        origin_timestamp=_provider_origin_timestamp(item, params, raw or {}),
    )


def _subagent_completed_text(status) -> str:
    if isinstance(status, dict):
        for key in ("completed", "failed", "error", "message"):
            text = str(status.get(key) or "").strip()
            if text:
                return text
        if status and all(str(key).lower().replace(" ", "") == "notloaded" for key in status):
            return ""
    text = str(status or "").strip()
    return "" if text.lower() in {"notloaded", "not loaded"} else text


def _subagent_result_heading(agent: dict, fallback_id: str = "") -> str:
    nickname = _first_non_empty(agent.get("agent_nickname"), agent.get("nickname"), agent.get("name"))
    role = _first_non_empty(agent.get("agent_role"), agent.get("role"))
    thread_id = _first_non_empty(agent.get("thread_id"), fallback_id)
    if nickname and role:
        return f"{nickname} ({role})"
    return _first_non_empty(nickname, role, thread_id, "subagent")


def _collab_waiting_end_text(params: dict) -> str:
    if not isinstance(params, dict):
        return ""
    parts: list[str] = []
    agent_statuses = params.get("agent_statuses")
    if isinstance(agent_statuses, list):
        for agent in agent_statuses:
            if not isinstance(agent, dict):
                continue
            text = _subagent_completed_text(agent.get("status"))
            if not text:
                continue
            heading = _subagent_result_heading(agent)
            parts.append(f"{heading}\n{text}".strip())
    statuses = params.get("statuses")
    if isinstance(statuses, dict):
        for agent_id, status in statuses.items():
            text = _subagent_completed_text(status)
            if not text:
                continue
            heading = _subagent_result_heading({}, str(agent_id or ""))
            item = f"{heading}\n{text}".strip()
            if item not in parts:
                parts.append(item)
    return "\n\n".join(parts).strip()


class CodexAppServerClient:
    def __init__(
        self,
        on_event: Callable[[CodexEvent], None] | None = None,
        timeout: int = DEFAULT_REQUEST_TIMEOUT,
        codex_model: str = DEFAULT_CODEX_MODEL,
        native_home: Path | None = None,
        use_native_config: bool = False,
        unload_idle_threads: bool = False,
    ) -> None:
        self.on_event = on_event
        self.timeout = max(int(timeout or DEFAULT_REQUEST_TIMEOUT), 1)
        self.codex_model = str(codex_model or DEFAULT_CODEX_MODEL).strip() or DEFAULT_CODEX_MODEL
        self._proc: subprocess.Popen[str] | WindowsCodexProcess | None = None
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._lifecycle_lock = threading.RLock()
        self._windows_ready: threading.Event | None = None
        self._windows_reader = threading.local()
        self._stdout_disconnected = False
        self._send_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._request_seq = 1
        self._pending_requests: dict[str | int, dict] = {}
        self.last_context_usage = None
        self._initialized = False
        self.server_user_agent = ""
        self._initializing = False
        self._closed = False
        self._codex_home_dir = native_home
        self.use_native_config = use_native_config
        self._launch_model_config: dict[str, str] | None = None
        self._unload_idle_threads = unload_idle_threads
        self._owns_codex_home_dir = False
        self._global_plugin_settings: dict | None = None
        self._stderr_tail: deque[str] = deque(maxlen=40)

    def close(self) -> None:
        reader_proc = getattr(self._windows_reader, "proc", None)
        if reader_proc is not None and reader_proc is not self._proc:
            return
        owned_home = None
        try:
            with self._lifecycle_lock:
                if reader_proc is not None and reader_proc is not self._proc:
                    return
                self._closed = True
                try:
                    self._stop_process()
                finally:
                    if self._owns_codex_home_dir:
                        owned_home = self._codex_home_dir
                    self._codex_home_dir = None
                    self._owns_codex_home_dir = False
        finally:
            if owned_home is not None:
                try:
                    shutil.rmtree(owned_home)
                except Exception:
                    pass

    def _stop_process(self) -> None:
        if sys.platform == "win32":
            reader_proc = getattr(self._windows_reader, "proc", None)
            if reader_proc is not None and reader_proc is not self._proc:
                return
            with self._lifecycle_lock:
                if reader_proc is None or reader_proc is self._proc:
                    self._retire_process()
        else:
            self._retire_process()

    def _retire_process(self) -> None:
        proc = self._proc
        if isinstance(proc, WindowsCodexProcess):
            with self._request_lock:
                self._proc = None
                self._initialized = False
                self._windows_ready.set()
                self._windows_ready = None
                self._fail_pending_requests_locked("Codex app-server stopped.", proc)
            readers = (self._stdout_thread, self._stderr_thread)
            self._stdout_thread = self._stderr_thread = None
            proc.shutdown(readers)
            return
        self._proc = None
        self._fail_pending_requests("Codex app-server stopped.")
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass
        for reader in (self._stdout_thread, self._stderr_thread):
            if reader is not None and reader is not threading.current_thread():
                reader.join(timeout=2)
        self._initialized = False

    def prepare_task(self, cwd: str | None = None) -> None:
        """Refresh native skill discovery before starting or resuming a new task."""
        if self.use_native_config:
            self._ensure_started()
            self._refresh_native_skills(cwd)
            return
        source_home = _user_home() / ".codex"
        settings = _plugin_settings(source_home)
        if self._codex_home_dir is None:
            self._build_launch_env()
        _link_user_codex_directories(source_home, self._codex_home_dir)
        if self._global_plugin_settings != settings:
            _update_plugin_settings(self._codex_home_dir, settings)
            self._stop_process()
            self._global_plugin_settings = settings
        self._ensure_started()
        self._refresh_native_skills(cwd)

    def _refresh_native_skills(self, cwd: str | None) -> None:
        roots = []
        seen = set()
        for root in (_user_home() / ".agents" / "skills", bundled_skill_root()):
            root = root.resolve()
            key = os.path.normcase(str(root))
            if root.is_dir() and key not in seen:
                roots.append(str(root))
                seen.add(key)
        self.request("skills/extraRoots/set", {"extraRoots": roots})
        self.request("skills/list", {"cwds": [str(Path(cwd or Path.cwd()).resolve())], "forceReload": True})

    def start_thread(
        self,
        cwd: str,
        approval_policy: str | None = None,
        sandbox: str | None = None,
        personality: str = "pragmatic",
        ephemeral: bool = False,
        service_tier: str | None = None,
        approvals_reviewer: str | None = None,
    ) -> dict:
        params = {
            "cwd": str(cwd or "").strip() or str(Path.cwd()),
            **resolve_native_approval_parameters(approval_policy, sandbox, approvals_reviewer),
            "personality": personality,
            "ephemeral": bool(ephemeral),
            "serviceTier": normalize_codex_service_tier(service_tier) or None,
        }
        return self._request_thread_configuration("thread/start", params)

    def resume_thread(
        self,
        thread_id: str,
        approval_policy: str | None = None,
        sandbox: str | None = None,
        personality: str = "pragmatic",
        cwd: str | None = None,
        service_tier: str | None = None,
        approvals_reviewer: str | None = None,
    ) -> dict:
        params = {
            "threadId": str(thread_id or "").strip(),
        }
        if not self.use_native_config:
            params.update(resolve_native_approval_parameters(approval_policy, sandbox, approvals_reviewer),
                          personality=personality, serviceTier=normalize_codex_service_tier(service_tier) or None)
        if cwd:
            params["cwd"] = str(cwd).strip()
        return self._request_thread_configuration("thread/resume", params)

    def _request_thread_configuration(self, method: str, params: dict) -> dict:
        result = self._request_clearing_context_usage(method, params)
        thread = result.get("thread") if isinstance(result, dict) else None
        thread_id = str((thread or {}).get("id") or params.get("threadId") or "")
        if not hasattr(self, "thread_configurations"):
            self.thread_configurations = {}
        self.thread_configurations[thread_id] = {
            key: result[key] for key in ("approvalPolicy", "sandbox", "approvalsReviewer")
            if isinstance(result, dict) and key in result
        }
        return result

    def read_thread(self, thread_id: str, include_turns: bool = True) -> dict:
        return self.request(
            "thread/read",
            {
                "threadId": str(thread_id or "").strip(),
                "includeTurns": bool(include_turns),
            },
        )

    def read_account(self, refresh_token: bool = False) -> dict:
        return self.request("account/read", {"refreshToken": bool(refresh_token)})

    def read_tool_settings_catalog(self) -> dict:
        rows = []
        cursor = None
        while True:
            page = self.request("model/list", {"cursor": cursor, "includeHidden": False})
            rows.extend(item for item in page.get("data", ()) if item.get("model") and not item.get("hidden"))
            cursor = page.get("nextCursor")
            if not cursor:
                break
        if not rows:
            raise CodexRpcError("供应商未返回可用模型")
        try:
            modes = self.request("collaborationMode/list", {}).get("data", ())
        except CodexRpcError as exc:
            if exc.code != -32601:
                raise
            modes = ()
        default = next((item for item in rows if item.get("isDefault")), rows[0])
        return {"models": rows, "modes": modes, "default_model": default["model"]}

    def read_native_usage(self, thread_id: str) -> dict:
        """Read only this thread's authoritative, complete rollout token record."""
        response = self.read_thread(thread_id, include_turns=False)
        thread = response.get("thread") or {}
        if thread.get("id") != thread_id:
            raise ValueError("native thread identity mismatch")
        path = thread.get("path") or thread.get("rolloutPath")
        if not path:
            return {}
        with open(path, "rb") as stream:
            header = stream.readline(65536)
            meta = json.loads(header)
            if (not isinstance(meta, dict) or meta.get("type") != "session_meta"
                    or not isinstance(meta.get("payload"), dict) or meta["payload"].get("id") != thread_id):
                raise ValueError("rollout session identity mismatch")
            stream.seek(0, os.SEEK_END)
            position = stream.tell()
            scanned, budget = 0, 8 * 1048576
            partial, discard_trailing = b"", True
            while position and scanned < budget:
                amount = min(65536, position, budget - scanned)
                position -= amount
                scanned += amount
                stream.seek(position)
                block = stream.read(amount) + partial
                if discard_trailing:
                    if b"\n" not in block:
                        partial = block
                        continue
                    block = block.rsplit(b"\n", 1)[0]
                    discard_trailing = False
                lines = block.split(b"\n")
                partial = lines[0] if position else b""
                for line in reversed(lines[1:] if position else lines):
                    try:
                        record = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if not isinstance(record, dict):
                        continue
                    payload = record.get("payload")
                    if record.get("type") != "event_msg" or not isinstance(payload, dict) or payload.get("type") != "token_count":
                        continue
                    usage = codex_context_usage_from_payload(payload, self.codex_model)
                    total = codex_session_total_tokens_from_payload(payload)
                    cache_hits = codex_cache_hits_from_payload(payload)
                    if usage is not None or total is not None or any(cache_hits.values()):
                        return {"context_usage": usage, "session_total_tokens": total,
                                "cache_hits": cache_hits,
                                "observed_at": record.get("timestamp")}
            if position:
                raise ValueError("native usage scan limit reached (8 MiB)")
        return {}

    def read_rate_limits(self) -> dict:
        return self.request("account/rateLimits/read")

    def release_idle_thread(self, thread_id: str) -> None:
        self.request("thread/unsubscribe", {"threadId": thread_id}, timeout=4)

    def compact_thread(self, thread_id: str) -> dict:
        return self.request("thread/compact/start", {"threadId": str(thread_id or "").strip()})

    def interrupt_turn(self, thread_id: str, turn_id: str) -> dict:
        return self.request(
            "turn/interrupt",
            {
                "threadId": str(thread_id or "").strip(),
                "turnId": str(turn_id or "").strip(),
            },
        )

    def start_turn(self, thread_id: str, text: str, timeout: int | None = None, service_tier: str | None = None) -> dict:
        return self.start_turn_items(
            thread_id,
            [{"type": "text", "text": str(text or "")}],
            timeout=timeout,
            service_tier=service_tier,
        )

    def start_turn_items(
        self,
        thread_id: str,
        items: list[dict],
        timeout: int | None = None,
        service_tier: str | None = None,
        approval_policy: str | None = None,
        sandbox: str | None = None,
        approvals_reviewer: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        collaboration_mode: str | None = None,
        turn_speed: str | None = None,
    ) -> dict:
        params = {
            "threadId": str(thread_id or "").strip(),
            "input": list(items or []),
            "serviceTier": normalize_codex_service_tier(service_tier) or None,
        }
        configuration = getattr(self, "thread_configurations", {}).get(params["threadId"], {})
        if model:
            params["model"] = model
        if effort:
            params["effort"] = effort
        if turn_speed:
            params["serviceTierForTurn"] = {"standard": "default", "fast": "priority"}.get(turn_speed, turn_speed)
        if collaboration_mode and model:
            params["collaborationMode"] = {
                "mode": collaboration_mode,
                "settings": {"model": model, "reasoning_effort": effort or None},
            }
        if approval_policy is not None:
            params["approvalPolicy"] = approval_policy
        if approvals_reviewer is not None:
            params["approvalsReviewer"] = approvals_reviewer
        if sandbox is not None:
            policy_type = {"danger-full-access": "dangerFullAccess", "read-only": "readOnly",
                           "workspace-write": "workspaceWrite"}[normalize_codex_sandbox(sandbox)]
            confirmed = getattr(self, "thread_configurations", {}).get(params["threadId"], {}).get("sandbox")
            params["sandboxPolicy"] = dict(confirmed) if isinstance(confirmed, dict) and confirmed.get("type") == policy_type else {"type": policy_type}
        result = self._request_clearing_context_usage("turn/start", params,
            timeout=timeout or DEFAULT_CODEX_TURN_TIMEOUT)
        changed = any(key in params and params[key] != configuration.get(key)
                      for key in ("approvalPolicy", "approvalsReviewer"))
        if "sandboxPolicy" in params:
            confirmed_sandbox = configuration.get("sandbox")
            changed = changed or not isinstance(confirmed_sandbox, dict) or confirmed_sandbox.get("type") != params["sandboxPolicy"]["type"]
        if changed:
            # turn/start does not confirm effective policy; the old response is stale.
            getattr(self, "thread_configurations", {}).pop(params["threadId"], None)
        return result

    def steer_turn(self, thread_id: str, expected_turn_id: str, text: str, timeout: int | None = None) -> dict:
        return self.steer_turn_items(
            thread_id,
            expected_turn_id,
            [{"type": "text", "text": str(text or "")}],
            timeout=timeout,
        )

    def steer_turn_items(
        self,
        thread_id: str,
        expected_turn_id: str,
        items: list[dict],
        timeout: int | None = None,
    ) -> dict:
        return self._request_clearing_context_usage(
            "turn/steer",
            {
                "threadId": str(thread_id or "").strip(),
                "expectedTurnId": str(expected_turn_id or "").strip(),
                "input": list(items or []),
            },
            timeout=timeout or DEFAULT_CODEX_TURN_TIMEOUT,
        )

    def _request_clearing_context_usage(self, method: str, params: dict | None = None, timeout: int | None = None) -> dict:
        self.last_context_usage = None
        try:
            return self.request(method, params, timeout=timeout)
        except Exception:
            self.last_context_usage = None
            raise

    def respond_tool_request_user_input(self, request_id: str | int, answers: dict[str, list[str]]) -> None:
        payload = {
            "answers": {qid: {"answers": list(values or [])} for qid, values in dict(answers or {}).items()}
        }
        self._send_json({"id": request_id, "result": payload})

    def respond_command_approval(self, request_id: str | int, decision) -> None:
        self._send_json({"id": request_id, "result": {"decision": decision}})

    def respond_file_change_approval(self, request_id: str | int, decision: str) -> None:
        self._send_json({"id": request_id, "result": {"decision": decision}})

    def respond_permissions_approval(
        self,
        request_id: str | int,
        permissions: dict | None = None,
        scope: str = "turn",
    ) -> None:
        self._send_json(
            {
                "id": request_id,
                "result": {
                    "permissions": permissions if isinstance(permissions, dict) else {},
                    "scope": scope if scope in {"turn", "session"} else "turn",
                },
            }
        )

    def request(self, method: str, params: dict | None = None, timeout: int | None = None) -> dict:
        proc = self._ensure_started()
        if isinstance(proc, WindowsCodexProcess):
            return self._request_internal(method, params=params, timeout=timeout, proc=proc)
        return self._request_internal(method, params=params, timeout=timeout)

    def _ensure_started(self) -> WindowsCodexProcess | None:
        if sys.platform == "win32":
            return self._ensure_windows_started()
        if self._closed:
            raise RuntimeError("Codex app-server has already been closed.")
        proc = self._proc
        if proc is not None and proc.poll() is None:
            if not self._initialized and not self._initializing:
                self._initialize()
            return

        command = self._app_server_command()
        if self._unload_idle_threads:
            command.extend(("-c", "thread_unload_delay_secs=0"))
        self._proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            bufsize=1,
            env=self._build_launch_env(),
            **_windows_popen_kwargs(),
        )
        self._stdout_thread = threading.Thread(target=self._stdout_loop, args=(self._proc,), daemon=True)
        self._stderr_thread = threading.Thread(target=self._stderr_loop, args=(self._proc,), daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()
        self._initialized = False
        self._initialize()

    def _ensure_windows_started(self) -> WindowsCodexProcess:
        reader_proc = getattr(self._windows_reader, "proc", None)
        with self._lifecycle_lock:
            if reader_proc is not None and reader_proc is not self._proc:
                raise RuntimeError("Codex app-server stopped before the request could start.")
            if self._closed:
                raise RuntimeError("Codex app-server has already been closed.")
            proc = self._proc
            start = proc is None or proc.poll() is not None or self._stdout_disconnected
            if start:
                if reader_proc is not None:
                    raise RuntimeError("Codex app-server stopped before the request could start.")
                self._retire_process()
                command = self._app_server_command()
                if self._unload_idle_threads:
                    command.extend(("-c", "thread_unload_delay_secs=0"))
                proc = start_windows_process(command, env=self._build_launch_env(), **_windows_popen_kwargs())
                with self._request_lock:
                    self._windows_ready = threading.Event()
                    self._stdout_disconnected = False
                    self._stderr_tail.clear()
                    self._proc = proc
                try:
                    self._stdout_thread = threading.Thread(target=self._stdout_loop, args=(proc,), daemon=True)
                    self._stderr_thread = threading.Thread(target=self._stderr_loop, args=(proc,), daemon=True)
                    self._stdout_thread.start()
                    self._stderr_thread.start()
                except BaseException:
                    self._retire_process()
                    raise
            ready = self._windows_ready

        if start:
            try:
                response = self._initialize_request(proc)
                self._send_windows_json(proc, {"method": "initialized"})
                with self._request_lock:
                    if proc is self._proc and not self._stdout_disconnected:
                        self.server_user_agent = str(response.get("userAgent") or "")
                        self._initialized = True
                        ready.set()
                    else:
                        raise RuntimeError("Codex app-server stopped during initialization.")
            except BaseException:
                with self._lifecycle_lock:
                    if proc is self._proc:
                        self._retire_process()
                raise
        else:
            ready.wait()
        with self._request_lock:
            if proc is not self._proc or self._stdout_disconnected or not self._initialized:
                raise RuntimeError("Codex app-server stopped before the request could start.")
        return proc

    def set_next_launch_model(self, model: str, effort: str | None) -> None:
        # Per-turn overrides apply to a running server. Update future launches
        # without changing this client's canonical route or native home.
        legacy_config = codex_cli_config_for_model(self.codex_model)
        self._launch_model_config = None
        if legacy_config and model:
            config = {"model": model}
            if effort:
                config["model_reasoning_effort"] = effort
            if config != legacy_config:
                self._launch_model_config = config

    def _app_server_command(self) -> list[str]:
        if self.use_native_config:
            return [*resolve_codex_launch_command(), "app-server", "--listen", "stdio://"]
        if self._launch_model_config is not None:
            return build_codex_app_server_command(codex_model=self.codex_model, model_config=self._launch_model_config)
        return build_codex_app_server_command(codex_model=self.codex_model)

    def _build_launch_env(self) -> dict[str, str]:
        if self._codex_home_dir is None:
            env, codex_home_dir = build_codex_app_server_env()
            self._codex_home_dir = codex_home_dir
            self._owns_codex_home_dir = bool(codex_home_dir and codex_home_dir.name.startswith(".codex-home-"))
            self._global_plugin_settings = _plugin_settings(codex_home_dir) if codex_home_dir else {}
        else:
            env = os.environ.copy()
            env["CODEX_HOME"] = str(self._codex_home_dir)
        if not self.use_native_config:
            _load_onedrive_codex_proxy(env)
        # These inherited compatibility flags break restricted Windows process
        # creation together even with an elevated Codex token (native A/B).
        for key in list(env):
            if key.upper() == "__COMPAT_LAYER":
                layers = [token for token in env[key].split()
                          if token.casefold() not in {"runasadmin", "detectorsadminprotection"}]
                if layers:
                    env[key] = " ".join(layers)
                else:
                    env.pop(key)
        env["MC_BROWSER_OPEN_ARGV"] = json.dumps(browser_open_argv(), ensure_ascii=False)
        return env

    def _initialize(self) -> None:
        if self._initialized or self._initializing:
            return
        self._initializing = True
        try:
            response = self._initialize_request()
            self.server_user_agent = str(response.get("userAgent") or "")
            self._send_json({"method": "initialized"})
            self._initialized = True
        finally:
            self._initializing = False

    def _initialize_request(self, proc=None) -> dict:
        return self._request_internal(
            "initialize",
            {
                "clientInfo": {"name": "zgwd", "version": "1.0"},
                "capabilities": {"experimentalApi": True},
            },
            timeout=DEFAULT_INITIALIZE_TIMEOUT,
            **({"proc": proc} if proc is not None else {}),
        )

    def _next_request_id(self) -> int:
        with self._request_lock:
            request_id = self._request_seq
            self._request_seq += 1
        return request_id

    def _request_internal(self, method: str, params: dict | None = None, timeout: int | None = None, *, proc=None) -> dict:
        request_id = self._next_request_id()
        waiter = threading.Event()
        with self._request_lock:
            if proc is not None and (proc is not self._proc or self._stdout_disconnected):
                raise RuntimeError(f"Codex app-server request failed: {method}: Codex app-server stopped.")
            self._pending_requests[request_id] = {"event": waiter, "result": None, "error": None, "proc": proc}
        payload = {"id": request_id, "method": method, "params": params or {}}
        try:
            if proc is None:
                self._send_json(payload)
            else:
                self._send_windows_json(proc, payload)
        except BaseException:
            with self._request_lock:
                failed = self._pending_requests.pop(request_id, {})
            if not failed.get("error"):
                raise
            raise RuntimeError(f"Codex app-server request failed: {method}: {failed['error']['message']}") from None
        wait_seconds = max(int(timeout or self.timeout), 1)
        if not waiter.wait(wait_seconds):
            with self._request_lock:
                self._pending_requests.pop(request_id, None)
            raise RuntimeError(f"Codex app-server request timed out: {method}")
        with self._request_lock:
            state = self._pending_requests.pop(request_id, {})
        error = state.get("error")
        if error:
            message = str(error.get("message") or "unknown error")
            detail = f"Codex app-server request failed: {method}: {message}"
            if isinstance(error.get("code"), int):
                raise CodexRpcError(detail, code=error["code"], rpc_message=message)
            raise RuntimeError(detail)
        result = state.get("result")
        return result if isinstance(result, dict) else {}

    def _send_json(self, payload: dict) -> None:
        proc = getattr(self._windows_reader, "proc", None) or self._proc
        if isinstance(proc, WindowsCodexProcess):
            self._send_windows_json(proc, payload)
            return
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError(self._app_server_transport_error())
        line = json.dumps(payload, ensure_ascii=False)
        with self._send_lock:
            try:
                proc.stdin.write(line + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise RuntimeError(self._app_server_transport_error()) from exc

    def _send_windows_json(self, proc: WindowsCodexProcess, payload: dict) -> None:
        if proc is not self._proc:
            raise RuntimeError("Codex app-server stopped.")
        try:
            proc.send(json.dumps(payload, ensure_ascii=False) + "\n")
        except (OSError, ValueError) as exc:
            if proc is not self._proc:
                raise RuntimeError("Codex app-server stopped.") from exc
            raise RuntimeError(self._app_server_transport_error()) from exc

    def _app_server_transport_error(self) -> str:
        proc = self._proc
        exit_code = proc.poll() if proc is not None else None
        detail = f" (exit code {exit_code})" if exit_code is not None else ""
        stderr = " | ".join(self._stderr_tail)[-1000:]
        suffix = f" Stderr: {stderr}" if stderr else ""
        return f"Codex app-server is not running{detail}.{suffix}"

    def _stdout_loop(self, proc=None) -> None:
        proc = proc if proc is not None else self._proc
        if proc is None or proc.stdout is None:
            return
        windows = isinstance(proc, WindowsCodexProcess)
        if windows:
            self._windows_reader.proc = proc
        try:
            for raw_line in proc.stdout:
                if proc is not self._proc:
                    if windows:
                        continue
                    break
                line = str(raw_line or "").strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except Exception:
                    continue
                self._handle_message(message)
        finally:
            if windows:
                proc.stdout.close()
                with self._request_lock:
                    current = proc is self._proc
                    if current:
                        self._stdout_disconnected = True
                        self._fail_pending_requests_locked("Codex app-server disconnected.", proc)
                if current and not self._closed:
                    self._emit_event(CodexEvent(type="transport_error", text="Codex app-server disconnected."))
            elif proc is self._proc:
                if not self._closed:
                    self._emit_event(CodexEvent(type="transport_error", text="Codex app-server disconnected."))
                self._fail_pending_requests("Codex app-server disconnected.")

    def _stderr_loop(self, proc=None) -> None:
        proc = proc if proc is not None else self._proc
        if proc is None or proc.stderr is None:
            return
        windows = isinstance(proc, WindowsCodexProcess)
        if windows:
            self._windows_reader.proc = proc
        try:
            for raw_line in proc.stderr:
                if proc is not self._proc:
                    if windows:
                        continue
                    break
                line = str(raw_line or "").strip()
                if line:
                    with self._request_lock:
                        if proc is not self._proc:
                            continue
                        self._stderr_tail.append(line)
                    self._emit_event(
                        CodexEvent(
                            type="stderr",
                            text=line,
                            raw_text=line,
                            subtype="stderr",
                            display_kind="error",
                        )
                    )
        finally:
            if windows:
                proc.stderr.close()

    def _fail_pending_requests(self, message: str) -> None:
        with self._request_lock:
            self._fail_pending_requests_locked(message)

    def _fail_pending_requests_locked(self, message: str, proc=None) -> None:
        for state in self._pending_requests.values():
            if proc is not None and state.get("proc") is not proc:
                continue
            state["error"] = {"message": message}
            event = state.get("event")
            if isinstance(event, threading.Event):
                event.set()

    def _handle_message(self, message: dict) -> None:
        if not isinstance(message, dict):
            return
        if str(message.get("type") or "").strip() == "event_msg":
            payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
            event_type = str(payload.get("type") or payload.get("method") or "").strip()
            if payload and event_type:
                self._emit_protocol_event(event_type, payload, message)
                return
        if "id" in message and ("result" in message or "error" in message) and "method" not in message:
            self._handle_response(message)
            return
        if "id" in message and "method" in message:
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            self._emit_event(
                CodexEvent(
                    type="server_request",
                    thread_id=str(params.get("threadId") or params.get("thread_id") or ""),
                    turn_id=str(params.get("turnId") or params.get("turn_id") or ""),
                    request_id=message.get("id"),
                    method=str(message.get("method") or ""),
                    params=params,
                    data=message,
                )
            )
            return
        method = str(message.get("method") or "").strip()
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        self._emit_protocol_event(method, params, message)

    def _handle_response(self, message: dict) -> None:
        request_id = message.get("id")
        proc = getattr(self._windows_reader, "proc", None)
        with self._request_lock:
            state = self._pending_requests.get(request_id)
            if not state or (proc is not None and (proc is not self._proc or state.get("proc") is not proc)):
                return
            state["result"] = message.get("result")
            state["error"] = message.get("error")
            event = state.get("event")
            if isinstance(event, threading.Event):
                event.set()

    def _emit_protocol_event(self, method: str, params: dict, raw: dict) -> None:
        if method == "thread/name/updated":
            self._emit_event(CodexEvent(type="native_title", thread_id=str(params.get("threadId") or ""),
                                        text=str(params.get("threadName") or ""), origin_timestamp=time.time()))
            return
        if method == "serverRequest/resolved":
            self._emit_event(CodexEvent(type="server_request_resolved", thread_id=str(params.get("threadId") or ""),
                                        request_id=params.get("requestId"), method=method))
            return
        if method == "collab_waiting_end" or str(params.get("type") or "").strip() == "collab_waiting_end":
            text = _collab_waiting_end_text(params)
            if text:
                self._emit_event(
                    CodexEvent(
                        type="subagent_result",
                        thread_id=str(params.get("sender_thread_id") or params.get("threadId") or params.get("thread_id") or ""),
                        method=method,
                        text=text,
                        raw_text=text,
                        subtype="collab_waiting_end",
                        display_kind="commentary",
                        params=params,
                        data=raw,
                    )
                )
                return
        if method in {"token_count", "codex/event/token_count", "thread/tokenUsage/updated"} or str(params.get("type") or "").strip() == "token_count":
            usage = codex_context_usage_from_payload(params)
            session_total_tokens = codex_session_total_tokens_from_payload(params)
            data = dict(params)
            if usage:
                data["context_usage"] = usage
            if session_total_tokens is not None:
                data["session_total_tokens"] = session_total_tokens
            data["cache_hits"] = codex_cache_hits_from_payload(params)
            self._emit_event(
                CodexEvent(
                    type="token_count",
                    thread_id=str(params.get("threadId") or params.get("thread_id") or ""),
                    turn_id=str(params.get("turnId") or params.get("turn_id") or ""),
                    method=method,
                    params=params,
                    data=data,
                    usage=usage or {},
                )
            )
            return
        if method == "thread/started":
            thread = params.get("thread") if isinstance(params.get("thread"), dict) else {}
            self._emit_event(
                CodexEvent(
                    type="thread_started",
                    thread_id=str(thread.get("id") or ""),
                    data=thread,
                )
            )
            return
        if method == "thread/status/changed":
            status = params.get("status") if isinstance(params.get("status"), dict) else {}
            self._emit_event(
                CodexEvent(
                    type="thread_status_changed",
                    thread_id=str(params.get("threadId") or ""),
                    status=str(status.get("type") or ""),
                    flags=list(status.get("activeFlags") or []),
                    data=status,
                )
            )
            return
        if method == "turn/started":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            self._emit_event(
                CodexEvent(
                    type="turn_started",
                    thread_id=str(params.get("threadId") or ""),
                    turn_id=str(turn.get("id") or ""),
                    status=str(turn.get("status") or ""),
                    subtype="turnStarted",
                    display_kind="status",
                    data=turn,
                )
            )
            return
        if method == "turn/completed":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            self._emit_event(
                CodexEvent(
                    type="turn_completed",
                    thread_id=str(params.get("threadId") or ""),
                    turn_id=str(turn.get("id") or ""),
                    status=str(turn.get("status") or ""),
                    text=str((turn.get("error") or {}).get("message") or ""),
                    raw_text=str((turn.get("error") or {}).get("message") or ""),
                    subtype="turnCompleted",
                    display_kind="status",
                    data=turn,
                )
            )
            return
        if method == "turn/plan/updated":
            self._emit_event(
                CodexEvent(
                    type="plan_updated",
                    thread_id=str(params.get("threadId") or ""),
                    turn_id=str(params.get("turnId") or ""),
                    text=str(params.get("explanation") or ""),
                    raw_text=str(params.get("explanation") or ""),
                    subtype="turnPlanUpdated",
                    display_kind="plan",
                    data=params,
                )
            )
            return
        if method == "turn/diff/updated":
            diff_text = str(params.get("diff") or "")
            self._emit_event(
                CodexEvent(
                    type="diff_updated",
                    thread_id=str(params.get("threadId") or ""),
                    turn_id=str(params.get("turnId") or ""),
                    text=diff_text,
                    raw_text=diff_text,
                    subtype="turnDiffUpdated",
                    display_kind="artifact",
                    data=params,
                )
            )
            return
        delta_types = {
            "item/agentMessage/delta": ("agentMessageDelta", "commentary"),
            "item/commandExecution/outputDelta": ("commandExecution", "command"),
            "item/reasoning/summaryTextDelta": ("reasoningSummary", "thinking"),
        }
        if method in delta_types:
            subtype, kind = delta_types[method]
            self._emit_event(
                CodexEvent(
                    type="agent_message_delta",
                    thread_id=str(params.get("threadId") or ""),
                    turn_id=str(params.get("turnId") or ""),
                    item_id=str(params.get("itemId") or ""),
                    text=str(params.get("delta") or ""),
                    raw_text=str(params.get("delta") or ""),
                    subtype=subtype,
                    display_kind=kind,
                    data=params,
                    event_id=str(params.get("eventId") or params.get("itemId") or ""),
                    fragment_id=str(params.get("fragmentId") or params.get("deltaId") or params.get("eventId") or ""),
                    offset=params.get("offset") if isinstance(params.get("offset"), int) else None,
                    session_id=str(params.get("threadId") or ""),
                    stream_id=str(params.get("itemId") or ""),
                    origin_timestamp=_provider_origin_timestamp(params, raw),
                )
            )
            return
        if method in {"item/started", "item/completed"}:
            self._emit_event(_event_from_item(method, params, raw))
            return
        if method == "stderr":
            line = str(params.get("line") or "")
            self._emit_event(
                CodexEvent(
                    type="stderr",
                    text=line,
                    raw_text=line,
                    subtype="stderr",
                    display_kind="error",
                    data=params,
                )
            )
            return
        if method == "error":
            self._emit_event(
                CodexEvent(
                    type="error",
                    text=str(params.get("message") or ""),
                    data=params,
                )
            )
            return
        self._emit_event(CodexEvent(type="notification", method=method, params=params, data=raw))

    def _emit_event(self, event: CodexEvent) -> None:
        if event.origin_timestamp is None:
            event.origin_timestamp = _provider_origin_timestamp(event.data, event.params)
        proc = getattr(self._windows_reader, "proc", None)
        with self._request_lock:
            if proc is not None and proc is not self._proc:
                return
            if event.type == "token_count" and event.usage:
                self.last_context_usage = event.usage
        if callable(self.on_event):
            try:
                self.on_event(event)
            except Exception:
                with self._request_lock:
                    if proc is None or proc is self._proc:
                        self.last_context_usage = None
                raise


def _non_negative_int(value) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return max(parsed, 0)


def _usage_int_field(stats: dict, names: tuple[str, ...], default: int | None = 0) -> int | None:
    for name in names:
        if name in stats:
            return _non_negative_int(stats.get(name))
    return default


def _first_dict(*values) -> dict:
    for value in values:
        if isinstance(value, dict):
            return value
    return {}


def _codex_model_from_rate_limits(payload: dict) -> str:
    rate_limits = payload.get("rate_limits") if isinstance(payload.get("rate_limits"), dict) else {}
    return str(rate_limits.get("limit_name") or "").strip()


def _codex_model_from_context_window(context_window: int) -> str:
    try:
        window = int(context_window or 0)
    except Exception:
        window = 0
    return CODEX_MODEL_BY_CONTEXT_WINDOW.get(window, "")


def codex_session_total_tokens_from_payload(payload: dict) -> int | None:
    if not isinstance(payload, dict):
        return None
    info = _first_dict(payload.get("info"), payload.get("usage"), payload)
    token_usage = _first_dict(payload.get("tokenUsage"), info.get("tokenUsage"), info.get("token_usage"))
    total = _first_dict(token_usage.get("total"), info.get("total_token_usage"), info.get("totalTokenUsage"))
    raw = total.get("totalTokens", total.get("total_tokens"))
    if isinstance(raw, bool) or (isinstance(raw, float) and not raw.is_integer()):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def codex_cache_hits_from_payload(payload: dict) -> dict:
    info = _first_dict(payload.get("info"), payload.get("usage"), payload)
    usage = _first_dict(payload.get("tokenUsage"), info.get("tokenUsage"), info.get("token_usage"))
    hits = {}
    for field in ("last", "total"):
        counts = _first_dict(usage.get(field), info.get(f"{field}_token_usage"),
                             info.get(f"{field}TokenUsage"))
        hits[field] = cache_token_counts(
            counts.get("inputTokens", counts.get("input_tokens")),
            counts.get("cachedInputTokens", counts.get("cached_input_tokens")),
        )
    return hits


def codex_context_usage_from_payload(payload: dict, fallback_model: str = DEFAULT_CODEX_MODEL) -> dict | None:
    if not isinstance(payload, dict):
        return None
    info = _first_dict(payload.get("info"), payload.get("usage"), payload)
    token_usage = _first_dict(payload.get("tokenUsage"), info.get("tokenUsage"), info.get("token_usage"))
    last_usage = _first_dict(token_usage.get("last"), info.get("last_token_usage"), info.get("lastTokenUsage"))
    used = _usage_int_field(last_usage, ("totalTokens", "total_tokens"), default=None)
    if used is None:
        return None

    explicit_model_name = str(
        info.get("model")
        or info.get("model_id")
        or info.get("modelId")
        or payload.get("model")
        or payload.get("model_id")
        or payload.get("modelId")
        or ""
    ).strip()
    context_window = _usage_int_field(token_usage, ("modelContextWindow", "model_context_window"), default=None)
    if context_window is None:
        context_window = _usage_int_field(info, ("model_context_window", "modelContextWindow", "context_window", "contextWindow"), default=0)
    model_name = explicit_model_name or _codex_model_from_rate_limits(payload) or _codex_model_from_context_window(context_window) or str(fallback_model or "").strip()
    return normalize_context_usage(
        used_tokens=used,
        context_window=context_window,
        source="codex",
        exact=bool(context_window),
        fresh=True,
        model=model_name,
    ).to_dict()
