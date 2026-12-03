"""Keyboard-accessible settings for the next desktop question."""

import json
import sqlite3
import threading

import wx

import web_chat_worker

import mc_frame_bindings as bindings
from agy_acp import AGY_MODEL_ID
from codex_client import (
    DEFAULT_CODEX_MODEL,
    CodexAppServerClient,
    codex_cli_config_for_model,
    is_codex_model,
    normalize_codex_service_tier,
)
from kimi_server_client import KimiServerClient, is_kimi_model, kimi_model_to_server_alias
from mc_frame_settings import VISIBLE_MODEL_IDS


TOOLS = (("codex", "Codex"), ("agy", "AGY"), ("kimi", "Kimi Code"), ("chatgpt_web", "ChatGPT 网页版"), ("other", "其他"))
EFFORT_NAMES = {"none": "无", "minimal": "最低", "low": "低", "medium": "中",
                "high": "高", "xhigh": "极高", "max": "最高", "ultra": "超高"}
MODE_NAMES = {"default": "默认协作模式", "plan": "计划模式"}
KIMI_MODES = (("default", "关闭计划模式"), ("plan", "计划模式"))
KIMI_PERMISSIONS = (("auto", "自动审批"), ("manual", "逐次询问"), ("yolo", "免审批"))
KIMI_EFFORT_NAMES = {**EFFORT_NAMES, "off": "关闭", "on": "开启"}
UNAVAILABLE = "此工具不支持"
TOOL_SETTING_FIELDS = {
    "chatgpt_web": ("model", "effort"),
    "codex": ("model", "effort", "speed", "mode"),
    "agy": ("model", "effort", "mode"),
    "kimi": ("model", "effort", "mode", "permission"),
}


class ToolSettingsUnavailable(ValueError):
    code = "tool_catalog_unavailable"


def tool_settings_fallback_notice(tool, selected, effective):
    if any(selected.get(key) and selected[key] != effective.get(key) for key in TOOL_SETTING_FIELDS.get(tool, ())):
        return "部分已保存的工具设置已不可用，已改用当前工具目录的默认值。"
    return ""


def tool_for_route(model):
    if model == "chatgpt_web/main":
        return "chatgpt_web"
    if is_codex_model(model):
        return "codex"
    if model == AGY_MODEL_ID:
        return "agy"
    if is_kimi_model(model):
        return "kimi"
    return "other"


def effective_tool_settings(tool, options, selected):
    """Resolve the pending choices against the selected model's live catalog."""
    defaults = options.get("defaults", {})
    catalog_defaults = options.get("catalog_defaults", {})

    def resolve(key, choices, default):
        values = dict(choices)
        value = selected.get(key)
        if value and value in values:
            return value
        if default and default in values:
            return default
        if value:
            catalog_default = catalog_defaults.get(key)
            if catalog_default and catalog_default in values:
                return catalog_default
            return next((key for key in values if key), "")
        return next(iter(values), "")

    model = resolve("model", options.get("models", ()), defaults.get("model"))
    capabilities = options.get("model_options", {}).get(model, {})
    efforts = capabilities.get("efforts", ())
    speeds = capabilities.get("speeds")
    if speeds is None and tool in {"codex", "agy", "kimi"}:
        speeds = [("standard", "标准")]
    settings = {
        "tool": tool, "model": model,
        "effort": resolve("effort", efforts, capabilities.get("default_effort", defaults.get("effort"))),
        "speed": resolve("speed", speeds or (), defaults.get("speed")),
        "mode": resolve("mode", options.get("modes", ()), defaults.get("mode")),
    }
    if tool == "kimi":
        settings["permission"] = resolve("permission", KIMI_PERMISSIONS, "auto")
    if tool == "codex" and selected.get("explicit"):
        settings["explicit"] = True
    return settings


class ChatModelCombo(wx.ComboBox):
    """Accept the application's legacy route-display writes on chat switches."""

    def __init__(self, parent, frame):
        super().__init__(parent, style=wx.CB_READONLY, size=(235, -1), name="模型")
        self.frame = frame

    def SetValue(self, value):
        route = bindings.app.normalize_model_id(value, default="")
        if route:
            self.frame._select_tool_route(route)
        else:
            super().SetValue(value)

    def SetStringSelection(self, value, *args):
        if self.FindString(value) == wx.NOT_FOUND:
            route = bindings.app.normalize_model_id(value, default="")
            if route in VISIBLE_MODEL_IDS:
                self.frame._select_tool_route(route)
                return True
        return super().SetStringSelection(value, *args)


class ChatToolSettingsMixin:
    def _build_tool_settings_controls(self, panel, row):
        self._tool_mode = ""
        self._codex_settings_explicit = False
        self._restored_tool_settings = {}
        self._restored_tool_settings_fallback = False
        self._unavailable_tool_settings = set()
        self._tool_mode_menu_ids = []
        self._tool_route = DEFAULT_CODEX_MODEL
        self._codex_settings_catalog = {}
        self._codex_settings_loading = False
        self._codex_settings_catalog_error = ""
        self._kimi_settings_catalog = {}
        self._kimi_settings_loading = False
        self._kimi_settings_catalog_error = ""
        self._kimi_permission = "auto"
        self._kimi_permission_items = {}
        self._chatgpt_web_last_state = None
        self.tool_combo = wx.ComboBox(panel, style=wx.CB_READONLY, size=(100, -1), name="工具")
        self.model_combo = ChatModelCombo(panel, self)
        self.reasoning_combo = wx.ComboBox(panel, style=wx.CB_READONLY, size=(104, -1), name="推理强度")
        self.codex_speed_combo = wx.ComboBox(panel, style=wx.CB_READONLY, size=(100, -1), name="速度")
        self._set_tool_choices(self.tool_combo, TOOLS, "codex")
        for name, combo in (("工具", self.tool_combo), ("模型", self.model_combo),
                            ("推理强度", self.reasoning_combo), ("速度", self.codex_speed_combo)):
            row.Add(wx.StaticText(panel, label=name + "："), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)
            row.Add(combo, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self._refresh_tool_setting_choices()

    def _tool_settings_options(self, tool, *, chat=None):
        if tool == "chatgpt_web":
            return web_chat_worker.catalog(allow_network=False)
        if tool == "codex":
            if self._codex_settings_catalog:
                return self._codex_settings_catalog
            config = codex_cli_config_for_model((chat or {}).get("model") or self._tool_route)
            model = config.get("model", "")
            effort = config.get("model_reasoning_effort", "")
            return {
                "models": [(model, model or "codex")],
                "model_options": {model: {"efforts": [(effort, EFFORT_NAMES[effort])] if effort else [],
                                          "speeds": [("standard", "标准"), ("fast", "快速")]}},
                "modes": [("default", MODE_NAMES["default"])],
                "defaults": {"model": model, "effort": effort, "speed": "standard", "mode": "default"},
            }
        if tool == "agy":
            return self._agy_tool_settings_options(chat)
        if tool == "kimi":
            return self._kimi_settings_catalog or {
                "modes": KIMI_MODES, "defaults": {"speed": "standard", "mode": "default"},
            }
        return {"models": [(model, bindings.app.model_display_name(model))
                           for model in VISIBLE_MODEL_IDS if tool_for_route(model) == "other"]}

    @staticmethod
    def _set_tool_choices(combo, choices, selected):
        choices = list(choices) or [("", UNAVAILABLE)]
        ids = tuple(key for key, _ in choices)
        labels = [label for _, label in choices]
        if list(combo.GetItems()) != labels:
            combo.SetItems(labels)
        combo.setting_ids = ids
        selection = ids.index(selected) if selected in ids else 0
        if combo.GetSelection() != selection:
            combo.SetSelection(selection)

    @staticmethod
    def _selected_tool_value(combo):
        index = combo.GetSelection()
        ids = getattr(combo, "setting_ids", ())
        return ids[index] if 0 <= index < len(ids) else ""

    def _current_tool(self):
        return self._selected_tool_value(self.tool_combo)

    def _tool_defaults(self, tool):
        load = getattr(getattr(self, "chat_store", None), "get_meta", None)
        if tool not in TOOL_SETTING_FIELDS or not callable(load):
            return {}
        try:
            saved = json.loads(load(f"tool-defaults:{tool}") or "{}")
        except (ValueError, sqlite3.Error):
            return {}
        if not isinstance(saved, dict):
            return {}
        return {key: saved[key] for key in TOOL_SETTING_FIELDS[tool]
                if isinstance(saved.get(key), str) and saved[key]}

    def _record_desktop_tool_preferences(self, settings, chat, *, changed=()):
        tool = settings.get("tool")
        if tool not in TOOL_SETTING_FIELDS:
            return
        chosen = {key: settings[key] for key in TOOL_SETTING_FIELDS[tool] if settings.get(key)}
        updates = chosen
        if self._restored_tool_settings:
            updates = {key: chosen[key] for key in changed if key in chosen}
            self._restored_tool_settings.update(updates)
            chosen = self._restored_tool_settings
            chosen = {key: chosen[key] for key in TOOL_SETTING_FIELDS[tool] if chosen.get(key)}
        store = getattr(self, "chat_store", None)
        previous_defaults = self._tool_defaults(tool)
        defaults = {**previous_defaults, **updates}
        if store is not None and defaults != previous_defaults:
            try:
                store.set_meta(f"tool-defaults:{tool}", json.dumps(defaults, ensure_ascii=False))
            except sqlite3.Error:
                self.SetStatusText("暂时无法保存此工具的默认设置。")
        route = (chat or {}).get("model")
        if chat and (tool_for_route(route) == tool or not route):
            pending = dict(chosen, tool=tool)
            if settings.get("explicit"):
                pending["explicit"] = True
            if pending != chat.get("chat_tool_settings"):
                chat["chat_tool_settings"] = pending
                self._mark_chat_metadata_dirty(chat)
                self._defer_chat_state_save()

    def _inherit_chat_tool_settings(self, chat):
        tool = tool_for_route(chat.get("model"))
        if tool not in TOOL_SETTING_FIELDS:
            return
        defaults = self._tool_defaults(tool)
        chat["chat_tool_settings"] = dict(defaults, tool=tool)
        if tool == "codex" and defaults.get("model"):
            chat["chat_tool_settings"]["explicit"] = True
        if tool == "codex" and defaults.get("speed"):
            effective = effective_tool_settings(tool, self._tool_settings_options(tool, chat=chat), defaults)
            chat["codex_service_tier"] = normalize_codex_service_tier(effective["speed"])
        if tool == "agy" and defaults:
            chat["agy_desktop_settings"] = True

    @staticmethod
    def _saved_chat_tool_settings(chat, tool):
        pending = (chat or {}).get("chat_tool_settings")
        if isinstance(pending, dict) and pending.get("tool") == tool:
            return pending
        return None

    def _last_chat_tool_settings(self, chat, tool, turns=None):
        if turns is None:
            turns = (chat or {}).get("turns")
        if isinstance(turns, list):
            return next((turn["tool_settings"] for turn in reversed(turns)
                          if isinstance(turn, dict) and isinstance(turn.get("tool_settings"), dict)
                          and turn["tool_settings"].get("tool") == tool), None)
        owner = (chat or {}).get("id")
        load = getattr(getattr(self, "chat_store", None), "load_latest_tool_settings", None)
        if owner and getattr(self, "_chat_store_enabled", False) and callable(load):
            return load(owner, tool)
        return None

    def _chat_tool_settings_selection(self, chat, tool, route, turns=None, *, include_native_defaults=True):
        pending = self._saved_chat_tool_settings(chat, tool)
        last_turn = None if pending else self._last_chat_tool_settings(chat, tool, turns)
        selected = dict(pending or last_turn or {})
        allow_fallback = pending is not None or not last_turn
        if not selected:
            selected = self._tool_defaults(tool)
            if tool == "codex" and selected.get("model"):
                selected["explicit"] = True
        legacy = {}
        if tool == "codex":
            config = codex_cli_config_for_model(route)
            legacy = {"model": config.get("model"), "effort": config.get("model_reasoning_effort"),
                      "speed": self._codex_service_tier_for_chat(chat) or "standard"}
        if not include_native_defaults:
            has_selection = any(selected.get(key) for key in TOOL_SETTING_FIELDS[tool])
            has_preset = legacy.get("model") or legacy.get("effort") or legacy.get("speed") == "fast"
            # A chat with no recorded choices can keep its native dispatch defaults.
            if not (has_selection or has_preset):
                return {}, allow_fallback
        if tool == "codex":
            inherited = {key: value for key, value in legacy.items() if key not in selected}
            selected.update(inherited)
            if last_turn:
                selected["_inherited_codex_settings"] = tuple(inherited)
        elif tool == "agy":
            selected = {**self._agy_prior_tool_settings(chat), **selected}
        elif tool == "kimi" and route != "kimi/main":
            selected.setdefault("model", kimi_model_to_server_alias(route))
        return selected, allow_fallback

    def _pending_tool_settings(self):
        tool = self._current_tool()
        settings = {"tool": tool, "model": self._selected_tool_value(self.model_combo),
                    "effort": self._selected_tool_value(self.reasoning_combo),
                    "speed": self._selected_tool_value(self.codex_speed_combo), "mode": self._tool_mode}
        if tool == "codex" and self._codex_settings_explicit:
            settings["explicit"] = True
        if tool == "kimi":
            settings["permission"] = self._kimi_permission
        return settings

    def _refresh_tool_setting_choices(self, selected=None, *, notify_fallback=False):
        selected = selected or {}
        tool = self._current_tool()
        options = self._tool_settings_options(tool)
        if tool == "other":
            options = dict(options, defaults={"model": self._tool_route})
        effective = effective_tool_settings(tool, options, selected)
        models = options.get("models", ())
        model = effective["model"]
        self._set_tool_choices(self.model_combo, models, model)
        model_options = options.get("model_options", {}).get(model, {})
        self._set_tool_choices(self.reasoning_combo, model_options.get("efforts", ()), effective["effort"])
        speeds = model_options.get("speeds")
        if speeds is None and tool in {"codex", "agy", "kimi"}:
            speeds = [("standard", "标准")]
        self._set_tool_choices(self.codex_speed_combo, speeds or (), effective["speed"])
        self._tool_mode = effective["mode"]
        if tool == "kimi":
            self._kimi_permission = effective["permission"]
        self._refresh_tool_mode_menu()
        if notify_fallback and (notice := tool_settings_fallback_notice(tool, selected, effective)):
            self.SetStatusText(notice)

    def _desktop_tool_settings_error(self, settings):
        tool = settings.get("tool")
        if tool == "codex" and not self._codex_settings_catalog and self._restored_tool_settings:
            self._request_codex_settings_catalog()
            return "正在确认此聊天的 Codex 模型设置，请稍后重试。"
        if tool == "kimi" and not self._kimi_settings_catalog:
            self._request_kimi_settings_catalog()
            return "正在读取 Kimi Code 模型目录，请稍后重试。"
        if self._unavailable_tool_settings:
            return "此聊天保存的工具设置不再可用，请重新选择后发送。"
        if tool == "codex" and self._codex_settings_catalog and not settings.get("model"):
            return "Codex 没有可用的默认模型，请选择模型或检查 Codex 配置。"
        if tool == "kimi" and not settings.get("model"):
            return "Kimi Code 没有可用的默认模型，请选择模型或检查 Kimi CLI 配置。"
        return ""

    def _restore_tool_setting_choices(self, selected):
        self._refresh_tool_setting_choices(selected)
        visible = self._pending_tool_settings()
        inherited = {key: selected[key] for key in selected.get("_inherited_codex_settings", ())}
        self._unavailable_tool_settings = {
            key for key in ("model", "effort", "mode", "speed", "permission")
            if key not in inherited and selected.get(key) and selected[key] != visible.get(key)
        }
        if not self._unavailable_tool_settings:
            if notice := tool_settings_fallback_notice(visible["tool"], inherited, visible):
                self.SetStatusText(notice)
        if "model" in self._unavailable_tool_settings:
            choices = self._tool_settings_options(visible["tool"])["models"]
            self._set_tool_choices(self.model_combo, [("", "请选择模型"), *(row for row in choices if row[0])], "")
            self._set_tool_choices(self.reasoning_combo, (), "")

    def _select_tool_route(self, route):
        tool = tool_for_route(route)
        if self._current_tool() == tool and self._tool_route == route:
            return
        self._tool_route = route
        self._restored_tool_settings = {}
        self._restored_tool_settings_fallback = False
        self._unavailable_tool_settings.clear()
        self._codex_settings_explicit = False
        self._set_tool_choices(self.tool_combo, TOOLS, tool)
        self._refresh_tool_setting_choices(self._tool_defaults(tool))

    def _sync_tool_settings_from_chat(self, chat, route):
        self._select_tool_route(route)
        tool = self._current_tool()
        selected, allow_fallback = self._chat_tool_settings_selection(chat, tool, route)
        self._codex_settings_explicit = bool(selected.get("explicit"))
        self._restored_tool_settings = {}
        self._restored_tool_settings_fallback = allow_fallback
        self._unavailable_tool_settings.clear()
        if is_codex_model(route):
            if not self._codex_settings_catalog and (selected.get("model") or selected.get("effort")
                                                     or selected.get("mode") not in (None, "", "default")):
                self._restored_tool_settings = dict(selected)
                self._request_codex_settings_catalog()
        elif route == AGY_MODEL_ID:
            if not self._agy_tool_settings_options().get("models") and selected:
                self._restored_tool_settings = dict(selected)
                self._request_agy_settings_catalog()
        elif is_kimi_model(route):
            if not self._kimi_settings_catalog:
                self._restored_tool_settings = dict(selected)
            self._request_kimi_settings_catalog()
        if tool == "chatgpt_web":
            web_state = web_chat_worker.resolve_state(allow_network=False)
            self._chatgpt_web_last_state = (web_state["mode"], web_state["reason"])
            if web_state["mode"] and not web_state["reason"]:
                self._restore_tool_setting_choices(selected)
            else:
                self._restored_tool_settings = dict(selected)
                self._refresh_tool_setting_choices(selected)
            if web_state["stale"]:
                self._request_chatgpt_web_catalog(force_refresh=False, update_status=False)
        elif ((tool == "codex" and self._codex_settings_catalog)
                or (tool == "kimi" and self._kimi_settings_catalog)):
            if allow_fallback:
                self._refresh_tool_setting_choices(selected, notify_fallback=True)
            else:
                self._restore_tool_setting_choices(selected)
        else:
            self._refresh_tool_setting_choices(
                selected, notify_fallback=tool == "agy" and allow_fallback and not self._restored_tool_settings,
            )

    def _on_tool_changed(self, _event):
        tool = self._current_tool()
        if tool != "agy":
            self._agy_new_chat_pending = None
        chat = self._visible_codex_speed_chat()
        route = str(chat.get("model") or "")
        if tool == tool_for_route(route) and route:
            self._sync_tool_settings_from_chat(chat, route)
        else:
            self._tool_route = {"codex": DEFAULT_CODEX_MODEL, "agy": AGY_MODEL_ID,
                                "kimi": "kimi/main", "chatgpt_web": "chatgpt_web/main", "other": "claudecode/default"}[tool]
            self._codex_settings_explicit = False
            defaults = self._tool_defaults(tool)
            self._restored_tool_settings = defaults if not self._tool_settings_options(tool).get("models") else {}
            if tool == "codex" and not self._codex_settings_catalog:
                self._restored_tool_settings = defaults
            self._restored_tool_settings_fallback = True
            self._unavailable_tool_settings.clear()
            self._refresh_tool_setting_choices(defaults)
            if tool == "codex" and defaults.get("model"):
                self._codex_settings_explicit = True
        self._on_model_changed(None)
        if tool == "chatgpt_web":
            web_state = web_chat_worker.resolve_state(allow_network=False)
            self._chatgpt_web_last_state = (web_state["mode"], web_state["reason"])
            self.SetStatusText(web_chat_worker.status_for_state(web_state))
            self._request_chatgpt_web_catalog(force_refresh=True, update_status=True)
        if tool == "codex":
            self._request_codex_settings_catalog()
        elif tool == "agy":
            self._request_agy_settings_catalog()
        elif tool == "kimi":
            self._request_kimi_settings_catalog()

    def _on_tool_model_changed(self, event):
        settings = self._pending_tool_settings()
        restore_web_effort = settings["tool"] == "chatgpt_web" and "model" in self._unavailable_tool_settings
        if restore_web_effort:
            chat = self._visible_codex_speed_chat()
            previous, _ = self._chat_tool_settings_selection(chat, "chatgpt_web", self._tool_route)
            settings["effort"] = previous.get("effort")
        self._unavailable_tool_settings.difference_update(("model", "effort", "speed"))
        self._on_tool_setting_changed(event)
        if restore_web_effort:
            self._restore_tool_setting_choices(settings)
            if "effort" in self._unavailable_tool_settings:
                self.SetStatusText("原网页推理强度不再可用，请重新选择。")
                return
        else:
            self._refresh_tool_setting_choices(settings)
        self._on_model_changed(event)
        self._record_desktop_tool_preferences(self._pending_tool_settings(), self._visible_codex_speed_chat(),
                                              changed=("model", "effort", "speed"))
        if self._current_tool() == "kimi":
            choice = self._selected_tool_value(self.model_combo).rsplit("/", 1)[-1]
            label = self.model_combo.GetStringSelection()
            if choice == "kimi-for-coding-highspeed" and "K2.7" in label:
                self.SetStatusText("K2.7 Code Highspeed 约消耗 3 倍用量")
            elif choice == "k3.1-pro-highspeed" and "K3.1" in label:
                self.SetStatusText("K3.1 Pro Highspeed 约消耗 2 倍用量")

    def _on_tool_setting_changed(self, event):
        if event is not None and event.GetEventObject() is self.reasoning_combo:
            self._unavailable_tool_settings.discard("effort")
        if self._current_tool() == "codex":
            self._codex_settings_explicit = True
        if event is not None and event.GetEventObject() is self.reasoning_combo:
            self._record_desktop_tool_preferences(self._pending_tool_settings(), self._visible_codex_speed_chat(),
                                                  changed=("effort",))

    def _on_tool_model_focus(self, event):
        event.Skip()
        if self._current_tool() == "codex":
            self._request_codex_settings_catalog()
        elif self._current_tool() == "agy":
            self._request_agy_settings_catalog()
        elif self._current_tool() == "kimi":
            self._request_kimi_settings_catalog()
        elif self._current_tool() == "chatgpt_web":
            self._request_chatgpt_web_catalog(force_refresh=True, update_status=True)

    def _request_chatgpt_web_catalog(self, *, force_refresh=False, update_status=False):
        if getattr(self, "_closing", False):
            return
        web_chat_worker.refresh_probe_async(
            lambda state: self._call_after_if_alive(self._apply_chatgpt_web_catalog, state, update_status),
            force_refresh=force_refresh,
        )

    def _apply_chatgpt_web_catalog(self, state, update_status=False):
        if getattr(self, "_closing", False) or self._current_tool() != "chatgpt_web":
            return
        if not isinstance(state, dict) or state.get("env_key") != web_chat_worker._probe_env_key():
            return
        # Never downgrade the visible combo while a web submission is mid-prepare, or admit() would misread it as user change.
        if getattr(self, "_desktop_web_preparations", None) and (not state.get("mode") or state.get("reason")):
            return
        state_sig = (str(state.get("mode") or ""), str(state.get("reason") or ""))
        prev_sig = getattr(self, "_chatgpt_web_last_state", None)
        self._chatgpt_web_last_state = state_sig
        expected_labels = [label for _, label in web_chat_worker.catalog_for_state(state).get("models", ())]
        combo_changed = list(self.model_combo.GetItems()) != expected_labels
        if state_sig != prev_sig or combo_changed:
            if state.get("mode") and not state.get("reason"):
                restored = self._restored_tool_settings
                self._restored_tool_settings = {}
                if restored:
                    if self._restored_tool_settings_fallback:
                        self._refresh_tool_setting_choices(restored, notify_fallback=True)
                    else:
                        self._restore_tool_setting_choices(restored)
                else:
                    self._refresh_tool_setting_choices(self._pending_tool_settings())
            else:
                self._refresh_tool_setting_choices()
            if not getattr(self, "_desktop_web_preparations", None) and not getattr(self, "_desktop_web_workers", None):
                self.SetStatusText(web_chat_worker.status_for_state(state))
        elif update_status and not getattr(self, "_desktop_web_preparations", None) and not getattr(self, "_desktop_web_workers", None):
            bar = self.GetStatusBar() if hasattr(self, "GetStatusBar") else None
            if bar is not None and not (bar.GetStatusText() or "").strip():
                self.SetStatusText(web_chat_worker.status_for_state(state))

    def _request_kimi_settings_catalog(self):
        if self._kimi_settings_catalog or self._kimi_settings_loading:
            return
        self._kimi_settings_loading = True

        def read():
            client = KimiServerClient()
            try:
                client.start()
                result = client.read_tool_settings_catalog()
            except Exception as exc:
                self._call_after_if_alive(self._apply_kimi_settings_catalog, {}, str(exc))
            else:
                self._call_after_if_alive(self._apply_kimi_settings_catalog, result, "")
            finally:
                client.close()

        threading.Thread(target=read, daemon=True, name="kimi-model-catalog").start()

    def _apply_kimi_settings_catalog(self, result, error):
        self._kimi_settings_loading = False
        self._kimi_settings_catalog_error = "无法读取 Kimi Code 模型目录" if error else ""
        visible = self._current_tool() == "kimi"
        if error:
            if visible:
                self.SetStatusText(f"无法读取 Kimi Code 模型目录：{error}")
            return
        models = []
        model_options = {}
        for row in result["models"]:
            model = row.get("model")
            if not model or model in model_options:
                continue
            models.append((model, row.get("display_name") or model))
            capabilities = row.get("capabilities") or ()
            efforts = row.get("support_efforts") or ()
            default_effort = row.get("default_effort")
            if not efforts:
                if "always_thinking" in capabilities:
                    efforts = ("on",)
                elif "thinking" in capabilities:
                    efforts = ("on", "off")
                default_effort = "on"
            model_options[model] = {
                "efforts": [(name, KIMI_EFFORT_NAMES.get(name, name)) for name in efforts],
                "default_effort": default_effort,
            }
        default = result["default_model"]
        if default not in model_options:
            default = ""
            models.insert(0, ("", "请选择模型" if model_options else UNAVAILABLE))
        self._kimi_settings_catalog = {
            "models": models, "model_options": model_options, "modes": KIMI_MODES,
            "defaults": {"model": default, "speed": "standard", "mode": "default"},
        }
        if visible:
            selection = self._pending_tool_settings()
            for key in ("model", "effort"):
                selection.pop(key)
            if self._tool_route != "kimi/main":
                selection["model"] = kimi_model_to_server_alias(self._tool_route)
            restored = self._restored_tool_settings
            self._restored_tool_settings = {}
            if self._restored_tool_settings_fallback:
                self._refresh_tool_setting_choices(dict(selection, **restored), notify_fallback=True)
            else:
                self._restore_tool_setting_choices(dict(selection, **restored))
            if not default:
                self.SetStatusText("Kimi Code 没有可用的默认模型，请选择模型或检查 Kimi CLI 配置")

    def _request_codex_settings_catalog(self):
        if self._codex_settings_catalog or self._codex_settings_loading:
            return
        self._codex_settings_loading = True

        def read():
            client = CodexAppServerClient(timeout=10)
            try:
                result = client.read_tool_settings_catalog()
            except Exception as exc:
                self._call_after_if_alive(self._apply_codex_settings_catalog, {}, str(exc))
            else:
                self._call_after_if_alive(self._apply_codex_settings_catalog, result, "")
            finally:
                client.close()

        threading.Thread(target=read, daemon=True).start()

    def _apply_codex_settings_catalog(self, result, error):
        self._codex_settings_loading = False
        self._codex_settings_catalog_error = "无法读取 Codex 模型目录" if error else ""
        if error:
            if self._current_tool() == "codex":
                self.SetStatusText(f"无法读取 Codex 模型目录：{error}")
            return
        rows = result["models"]
        models = []
        model_options = {}
        for item in rows:
            model = item["model"]
            if model in model_options:
                continue
            models.append((model, item.get("displayName") or model))
            efforts = [entry["reasoningEffort"] for entry in item.get("supportedReasoningEfforts", ())
                       if entry.get("reasoningEffort")]
            speeds = [("standard", "标准")]
            tiers = item.get("serviceTiers") or ()
            for tier in tiers:
                tier_id = tier.get("id")
                if tier_id and tier_id != "standard":
                    name = tier.get("name")
                    speeds.append((tier_id, "快速" if name == "Fast" else name or tier_id))
            if not tiers and "fast" in (item.get("additionalSpeedTiers") or ()):
                speeds.append(("fast", "快速"))
            model_options[model] = {
                "efforts": [(effort, EFFORT_NAMES.get(effort, effort)) for effort in efforts],
                "default_effort": item.get("defaultReasoningEffort", ""),
                "speeds": speeds,
            }
        modes = [("default", MODE_NAMES["default"])]
        modes.extend((mode, MODE_NAMES.get(mode, entry.get("name") or mode))
                     for entry in result["modes"] if (mode := entry.get("mode")) and mode != "default")
        default = result["default_model"]
        if default not in model_options:
            default = ""
            models.insert(0, ("", "请选择模型" if model_options else UNAVAILABLE))
        self._codex_settings_catalog = {
            "models": models, "model_options": model_options, "modes": modes,
            "defaults": {"model": default, "speed": "standard", "mode": "default"},
        }
        if self._current_tool() == "codex":
            restored = self._restored_tool_settings
            self._restored_tool_settings = {}
            current = {key: value for key, value in self._pending_tool_settings().items() if value}
            if self._restored_tool_settings_fallback:
                self._refresh_tool_setting_choices(dict(current, **restored), notify_fallback=True)
            else:
                self._restore_tool_setting_choices(dict(current, **restored))

    def _append_tool_modes(self, menu, id_refs):
        options = self._tool_settings_options(self._current_tool())
        modes = options.get("modes", ())
        if not modes:
            return
        submenu = wx.Menu()
        self._populate_tool_modes(submenu, modes, id_refs)
        if self._current_tool() == "kimi":
            self._append_kimi_permissions(submenu, id_refs)
        menu.AppendSubMenu(submenu, "工具模式")

    def _refresh_tool_mode_menu(self):
        menu = self._tool_mode_menu
        modes = self._tool_settings_options(self._current_tool()).get("modes", ())
        if tuple(modes) == getattr(self, "_listed_tool_modes", None):
            for item, (mode, _label) in zip(menu.GetMenuItems(), modes):
                item.Check(mode == self._tool_mode)
            for mode, item in self._kimi_permission_items.items():
                item.Check(mode == self._kimi_permission)
            return
        for item in menu.GetMenuItems():
            menu.Unbind(wx.EVT_MENU, id=item.GetId())
            menu.DestroyItem(item)
        self._tool_mode_menu_ids.clear()
        self._kimi_permission_items = {}
        self._listed_tool_modes = tuple(modes)
        self._populate_tool_modes(menu, modes, self._tool_mode_menu_ids)
        if self._current_tool() == "kimi":
            self._kimi_permission_items = self._append_kimi_permissions(menu, self._tool_mode_menu_ids)
        if not modes:
            menu.Append(wx.ID_ANY, UNAVAILABLE).Enable(False)

    def _populate_tool_modes(self, menu, modes, id_refs):
        for value, label in modes:
            menu_id = wx.NewIdRef()
            id_refs.append(menu_id)
            item = menu.AppendRadioItem(menu_id, label)
            item.Check(self._tool_mode == value)
            menu.Bind(wx.EVT_MENU, lambda _event, mode=value, name=label: self._select_tool_mode(mode, name),
                      id=menu_id)

    def _select_tool_mode(self, mode, label):
        self._unavailable_tool_settings.discard("mode")
        if self._restored_tool_settings:
            self._restored_tool_settings["mode"] = mode
        self._tool_mode = mode
        self._refresh_tool_mode_menu()
        self._record_desktop_tool_preferences(self._pending_tool_settings(), self._visible_codex_speed_chat(),
                                              changed=("mode",))
        self.SetStatusText(f"下一回合的工具模式：{label}")

    def _append_kimi_permissions(self, menu, id_refs):
        submenu = wx.Menu()
        items = {}
        for mode, label in KIMI_PERMISSIONS:
            menu_id = wx.NewIdRef()
            id_refs.append(menu_id)
            item = submenu.AppendRadioItem(menu_id, label)
            item.Check(mode == self._kimi_permission)
            items[mode] = item
            submenu.Bind(wx.EVT_MENU, lambda _event, key=mode, name=label: self._select_kimi_permission(key, name),
                         id=menu_id)
        menu.AppendSubMenu(submenu, "Kimi 执行审批")
        return items

    def _select_kimi_permission(self, mode, label):
        self._unavailable_tool_settings.discard("permission")
        if self._restored_tool_settings:
            self._restored_tool_settings["permission"] = mode
        self._kimi_permission = mode
        self._refresh_tool_mode_menu()
        self._record_desktop_tool_preferences(self._pending_tool_settings(), self._visible_codex_speed_chat(),
                                              changed=("permission",))
        self.SetStatusText(f"下一回合的 Kimi 执行审批：{label}")
