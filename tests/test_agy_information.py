from datetime import datetime, timedelta, timezone
import subprocess
import time

import agy_information
import chat_information


def test_agy_native_quota_reports_partial_fields_and_expiration(monkeypatch):
    reset = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    stdout = (
        f"Gemini Models\tWeekly Limit Remaining\t98%\t{reset}\n"
        "Gemini Models\tFive Hour Limit Remaining\t99%\t\n"
        "Claude and GPT models\tWeekly Limit Remaining\t100%\t1969-12-31T23:59:59Z\n"
        "Claude and GPT models\tFive Hour Limit Remaining\t10%\t1970-01-01T00:00:00Z\n"
    )
    monkeypatch.setattr(agy_information, "find_agy_executable", lambda: "agy")

    def run(argv, **kwargs):
        assert argv[:3] == ["agy", "--print", "/usage"]
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    monkeypatch.setattr(subprocess, "run", run)
    status, quota, stamp = agy_information.read_agy_quota()
    assert not status
    assert quota["Gemini 周限额"] == ("98%", reset)
    rows = agy_information.agy_quota_rows((status, quota, stamp))
    assert rows[0].startswith("Gemini 周限额：剩余 98%，重置 ")
    assert "周" in rows[0].split("重置 ")[1]
    assert rows[1:] == ["Gemini 5 小时限额：剩余 99%，重置时间暂不可用",
                        "Claude 和 GPT 共用周限额：剩余 100%，尚未使用（未开始计时）",
                        "Claude 和 GPT 共用 5 小时限额：剩余 10%，重置时间暂不可用"]
    stale = agy_information.agy_quota_rows((status, quota, time.monotonic() - 120))
    assert all(row.endswith("：已过期") for row in stale)


def test_agy_native_quota_requires_login(monkeypatch):
    monkeypatch.setattr(agy_information, "find_agy_executable", lambda: "agy")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs:
                        subprocess.CompletedProcess(args[0], 1, "", "Authentication required"))
    assert agy_information.read_agy_quota()[:2] == ("未登录", {})


def test_agy_five_hour_quota_uses_local_day_names(monkeypatch):
    local_now = datetime(2026, 11, 28, 22, 15).astimezone()

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return local_now.astimezone(tz) if tz else local_now.replace(tzinfo=None)

    monkeypatch.setattr(agy_information, "datetime", FixedDateTime)
    monkeypatch.setattr(chat_information, "datetime", FixedDateTime)
    today = local_now + timedelta(hours=1)
    tomorrow = local_now + timedelta(hours=3)
    future = today + timedelta(days=3)
    quota = {
        "Gemini 周限额": ("60%", tomorrow.isoformat()),
        "Gemini 5 小时限额": ("80%", today.isoformat()),
        "Claude 和 GPT 共用周限额": ("100%", "invalid"),
        "Claude 和 GPT 共用 5 小时限额": ("30%", tomorrow.isoformat()),
    }
    rows = agy_information.agy_quota_rows(("", quota, time.monotonic()))
    assert rows[1] == f"Gemini 5 小时限额：剩余 80%，重置 今天 {today:%H}点{today:%M}分"
    assert rows[2] == "Claude 和 GPT 共用周限额：剩余 100%，重置时间暂不可用"
    assert rows[3] == f"Claude 和 GPT 共用 5 小时限额：剩余 30%，重置 明天 {tomorrow:%H}点{tomorrow:%M}分"
    quota["Gemini 5 小时限额"] = ("80%", future.isoformat())
    assert "周" in agy_information.agy_quota_rows(("", quota, time.monotonic()))[1].split("重置 ")[1]


def test_agy_weighted_cache_rate_and_partial_turn_use_exact_counts():
    chat = {"agy_session_id": "session", "agy_native_owner": "owner"}
    ownership = ["session", "owner", None, None]
    prior = {"model": "agy/main", "agy_usage_owner": ownership, "request_status": "done",
             "agy_prompt_usage": {"inputTokens": 1000, "cachedReadTokens": 200, "totalTokens": 1200}}
    latest = {**prior, "agy_prompt_usage": {"inputTokens": 3000, "cachedReadTokens": 2100, "totalTokens": 3200}}
    assert agy_information.agy_session_rows(chat, [prior, latest])[1:] == [
        "会话累计 token：4400", "当前缓存命中：70.0%（2100 token）", "累计缓存命中：57.5%（2300 token），覆盖 2/2 个回合",
    ]
    latest["agy_usage_partial"] = True
    assert agy_information.agy_session_rows(chat, [prior, latest])[1:] == [
        "会话累计 token：完整累计暂不可用（已记录 4400）", "当前缓存命中：70.0%（2100 token）",
        "累计缓存命中：20.0%（200 token），覆盖 1/2 个回合，全部已记录命中 2300 token",
    ]
    zero = {**prior, "agy_prompt_usage": {"inputTokens": 0, "cachedReadTokens": 0, "totalTokens": 0}}
    assert agy_information.agy_session_rows(chat, [zero])[1:] == [
        "会话累计 token：0", "当前缓存命中：0 token（命中率暂不可用：输入 token 数为零）",
        "累计缓存命中：已记录 0 token（命中率暂不可用：缺少完整的正数输入及命中统计）",
    ]
