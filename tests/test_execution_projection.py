import pytest

from agy_execution import AgyPublicOutput
from execution_projection import (
    collapse_kimi_execution_lifecycle,
    execution_command_list_text,
    execution_list_text_from_detail,
    should_show_execution_step,
    execution_row_id,
    project_execution_rows,
)


def test_kimi_lifecycle_keeps_first_position_and_latest_content():
    first = {"source_kind": "tool.started", "thread_id": "t", "turn_id": "u", "item_id": "x", "list_text": "start"}
    other = {"source_kind": "tool.started", "thread_id": "t", "turn_id": "u", "item_id": "y", "list_text": "other"}
    completed = {"source_kind": "tool.completed", "thread_id": "t", "turn_id": "u", "item_id": "x", "list_text": "done"}

    assert collapse_kimi_execution_lifecycle([first, other, completed]) == [completed, other]


def test_kimi_lifecycle_does_not_merge_across_turns():
    first = {"source_kind": "tool.started", "thread_id": "t", "turn_id": "u1", "item_id": "x"}
    second = {"source_kind": "tool.completed", "thread_id": "t", "turn_id": "u2", "item_id": "x"}

    assert collapse_kimi_execution_lifecycle([first, second]) == [first, second]


def test_execution_content_filter_and_list_text_match_desktop_rules():
    assert not should_show_execution_step({"display_kind": "command", "list_text": "命令：run"})
    assert not should_show_execution_step({"display_kind": "error", "list_text": "错误"})
    assert not should_show_execution_step({"display_kind": "status", "detail_text": "active"})
    assert should_show_execution_step({"display_kind": "commentary", "detail_text": "检查完成"})
    assert should_show_execution_step({"display_kind": "command", "kimi_summary": "已运行工具"})
    assert execution_list_text_from_detail("第一行\n第二行", "plan") == "计划：第一行 第二行"
    assert execution_command_list_text("item_completed", "test", "pytest", 0) == "命令：完成执行 test pytest 退出码：0"


def test_agy_public_fragments_only_publish_complete_chinese_units():
    output = AgyPublicOutput()
    update = {"messageId": "stable"}
    assert list(output.progress(update, "English only\n正在读取 C:/")) == []
    rows = list(output.progress(update, "work/report.md\n```python\nprint('隐藏')\n```\n验证了。还有尾巴"))
    assert [(row[0], row[2]) for row in rows] == [
        ("public:stable:0", "正在读取 C:/work/report.md"),
        ("public:stable:1", "验证了。"),
    ]
    assert [row[2] for row in output.flush_progress()] == ["还有尾巴"]
    assert not should_show_execution_step({"provider": "agy", "display_kind": "tool", "list_text": "工具"})
    assert should_show_execution_step({"provider": "agy", "display_kind": "error", "list_text": "错误"})


def test_agy_final_phase_retains_unfiltered_answer():
    output = AgyPublicOutput()
    output.record({"phase": "commentary"}, "正在处理。")
    output.record({"phase": "final_answer"}, "First paragraph\n\n")
    output.record({"phase": "final_answer"}, "最终答案。")
    assert output.answer() == "First paragraph\n\n最终答案。"
    assert not list(output.progress({"phase": "final_answer"}, "最终答案。"))


def test_agy_mixed_phase_final_keeps_source_order_and_message_identity():
    output = AgyPublicOutput()
    output.record({"phase": "commentary", "messageId": "progress"}, "正在")
    output.record({"messageId": "progress"}, "处理。")
    output.record({"messageId": "final"}, "English\n")
    output.record({"messageId": "final"}, "完整终答")
    assert output.answer() == "English\n完整终答"
    assert output.answer_message_id() == "final"


def test_projected_kimi_update_keeps_id_and_duplicate_legacy_text_stays_distinct():
    started = {"source_kind": "tool.started", "thread_id": "thread", "turn_id": "turn",
               "item_id": "item", "display_kind": "commentary", "list_text": "开始"}
    completed = {**started, "source_kind": "tool.completed", "list_text": "完成"}
    def rows(steps):
        return project_execution_rows(
            chat_id="owner", revision=2, steps=steps, turns=[], view_mode="history",
            active_turn_index=-1, selected_model="", requesting_text="...",
            answer_to_plain=lambda answer, model: answer,
        )
    before = rows([started])
    after = rows([completed])
    assert before[0]["row_id"] == after[0]["row_id"]
    assert before[0]["list_text"] == "开始"
    assert after[0]["list_text"] == "完成"
    duplicate = {"display_kind": "commentary", "list_text": "重复"}
    duplicates = rows([duplicate, dict(duplicate)])
    assert len({row["row_id"] for row in duplicates}) == 2
    assert execution_row_id("owner", 2, started) == execution_row_id("owner", 2, completed)


def _context_rows(turns, steps=(), mode="history", active_index=-1):
    return project_execution_rows(
        chat_id="history-owner", revision=2, steps=list(steps), turns=turns,
        view_mode=mode, active_turn_index=active_index, selected_model="fallback",
        requesting_text="requesting", answer_to_plain=lambda answer, model: answer,
    )


def test_history_context_uses_latest_turn_without_visible_steps():
    turns = [
        {"question": "old q", "answer_md": "old a"},
        {"question": "new q", "answer_md": "new a", "created_at": 10, "answer_at": 12},
    ]
    steps = [
        {"turn_idx": 0, "display_kind": "commentary", "list_text": "visible"},
        {"turn_idx": 1, "display_kind": "command", "list_text": "hidden"},
        {"turn_idx": 1, "event_type": "item_completed", "phase": "final_answer",
         "detail_text": "hidden final"},
    ]
    rows = _context_rows(turns, steps)
    assert [row["list_text"] for row in rows] == ["我：new q", "visible", "小诸葛：new a"]
    assert [rows[0]["created_at"], rows[-1]["created_at"]] == [10, 12]
    assert [rows[0]["row_id"], rows[-1]["row_id"]] == [
        "execution:history-owner:turn:1:question", "execution:history-owner:turn:1:answer",
    ]


def test_final_answer_projects_exact_message_identity_for_equal_bodies():
    turns = [{"answer_md": "**same**", "request_status": "done"} for _ in range(2)]
    rows = [project_execution_rows(
        chat_id="owner", revision=2, steps=[], turns=turns, view_mode="active",
        active_turn_index=index, selected_model="", requesting_text="pending",
        answer_to_plain=lambda answer, model: "same", answer_message_ids={0: "first", 1: "second"},
    )[-1] for index in range(2)]
    assert [row["message_id"] for row in rows] == ["first", "second"]
    assert [row["kind"] for row in rows] == ["final", "final"]
    assert [row["answer_text"] for row in rows] == ["**same**", "**same**"]


@pytest.mark.parametrize("metadata,kind", [
    ({"answer_at": 5}, "final"), ({"answer_order": 2}, "final"),
    ({"request_status": "failed", "answer_at": 5}, "answer_preview"),
    ({"request_status": "pending"}, "answer_preview"), ({}, "answer_preview"),
    ({"request_status": "done", "private_reasoning": True}, None),
])
def test_execution_answer_action_requires_public_completion(metadata, kind):
    rows = _context_rows([{"answer_md": "**legacy Markdown**", **metadata}])
    if kind is None:
        assert rows == []
        return
    assert rows[0]["kind"] == kind
    assert "message_id" not in rows[0]
    assert rows[0].get("answer_text") == ("**legacy Markdown**" if kind == "final" else None)


@pytest.mark.parametrize("tail,expected", [
    ({"question": "last q", "answer_md": "last a"}, ["我：last q", "小诸葛：last a"]),
    ({"question": "", "answer_md": ""}, []),
    ({"question": "pending", "answer_md": "requesting"}, ["我：pending"]),
])
def test_history_consecutive_plain_turns_never_fall_back_to_old_answer(tail, expected):
    turns = [{"question": "old q", "answer_md": "old a"},
             {"question": "middle q", "answer_md": "middle a"}, tail, None]
    assert [row["list_text"] for row in _context_rows(turns)] == expected


@pytest.mark.parametrize("turns", [[], [None, "invalid"], [None, {}]])
def test_history_empty_or_invalid_turns_keep_hidden_steps_hidden(turns):
    assert _context_rows(turns, [{"display_kind": "command", "list_text": "hidden"}]) == []


def test_active_context_keeps_selected_turn_and_existing_step_fallback():
    turns = [{"question": "first", "answer_md": "a"}, {"question": "last", "answer_md": "b"}]
    assert [row["list_text"] for row in _context_rows(turns, mode="active", active_index=0)] == [
        "我：first", "小诸葛：a",
    ]
    steps = [{"turn_idx": 0, "display_kind": "command", "list_text": "hidden"}]
    assert [row["list_text"] for row in _context_rows(turns, steps, mode="active")] == [
        "我：first", "小诸葛：a",
    ]
