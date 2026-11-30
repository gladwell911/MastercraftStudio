from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import wx
import pytest

from file_transfer import FileDirection, FileTransferStatus


def _menu_labels(menu):
    return [item.GetItemLabelText() for item in menu.GetMenuItems() if not item.IsSeparator()]


def _assert_url_path_and_token(url: str, expected_base_path: str) -> None:
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == expected_base_path
    assert query.get("t")


def test_alt_app_menu_contains_file_manager(frame):
    menu_bar = frame.GetMenuBar()
    app_menu = menu_bar.GetMenu(0)

    assert "文件管理" in _menu_labels(app_menu)


def test_alt_app_menu_contains_previous_tools_actions(frame):
    menu_bar = frame.GetMenuBar()
    app_menu = menu_bar.GetMenu(0)

    labels = _menu_labels(app_menu)

    assert "语音通话设置" in labels
    assert "载入图片或文件" in labels
    assert "过滤英文内容" in labels
    filter_items = [
        item
        for item in app_menu.GetMenuItems()
        if not item.IsSeparator() and item.GetItemLabelText() == "过滤英文内容"
    ]
    assert len(filter_items) == 1
    assert filter_items[0].IsCheckable()


def test_show_file_manager_uses_answer_list_style_listbox(frame):
    frame._show_file_manager()

    assert isinstance(frame.file_manager_list, wx.ListBox)
    assert frame.file_manager_list.GetName() == "文件管理"
    assert frame.file_manager_list_model.control is frame.file_manager_list
    assert frame.file_manager_list.IsShown()


def test_file_manager_lists_records_newest_first(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    first_source = tmp_path / "first.txt"
    second_source = tmp_path / "second.txt"
    first_source.write_text("first", encoding="utf-8")
    second_source.write_text("second", encoding="utf-8")
    first = frame.file_library.add_local_file(first_source, now=10.0)
    second = frame.file_library.add_local_file(second_source, now=20.0, direction=FileDirection.PHONE_TO_DESKTOP)

    frame._show_file_manager()

    assert frame.file_manager_ids == [second.id, first.id]
    assert frame.file_manager_list.GetString(0).startswith("second.txt")
    assert frame.file_manager_list.GetString(1).startswith("first.txt")


def test_file_manager_context_menu_contains_required_actions(frame, monkeypatch):
    captured = {"items": []}
    monkeypatch.setattr(
        frame,
        "PopupMenu",
        lambda menu: captured.__setitem__(
            "items",
            [(item.GetItemLabelText(), item.GetId()) for item in menu.GetMenuItems() if not item.IsSeparator()],
        ),
    )

    frame._show_file_manager_menu()

    labels = [label for label, _item_id in captured["items"]]
    assert labels == ["添加文件", "发送到手机", "删除"]


def test_file_manager_enter_opens_selected_file(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "open.txt"
    source.write_text("open", encoding="utf-8")
    record = frame.file_library.add_local_file(source)
    opened = []
    monkeypatch.setattr(frame, "_open_path_with_default_app", lambda path: opened.append(Path(path)) or True)

    frame._show_file_manager()
    frame.file_manager_list.SetSelection(frame.file_manager_ids.index(record.id))

    assert frame._open_selected_file_manager_record() is True
    assert opened == [record.stored_path]


def test_file_manager_delete_removes_record_and_file(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "delete.txt"
    source.write_text("delete", encoding="utf-8")
    record = frame.file_library.add_local_file(source)
    monkeypatch.setattr(frame, "_confirm", lambda *_args, **_kwargs: True)

    frame._show_file_manager()
    frame.file_manager_list.SetSelection(frame.file_manager_ids.index(record.id))

    assert frame._delete_selected_file_manager_record() is True
    assert frame.file_manager_ids == []
    assert not record.stored_path.exists()


def test_file_offer_for_selected_file_manager_record(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "offer.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source)
    frame.file_service = type(
        "FakeFileService",
        (),
        {"download_url_for": lambda _self, item: f"http://127.0.0.1:18080/{item.name}"},
    )()

    offer = frame._file_offer_for_record(record)

    assert offer["type"] == "file_offer"
    assert offer["body"]["file_id"] == record.id
    assert offer["body"]["name"] == "offer.txt"
    assert offer["body"]["size_bytes"] == 7
    assert offer["body"]["download_url"] == "http://127.0.0.1:18080/offer.txt"


def test_send_selected_file_to_phone_publishes_file_offer(frame, tmp_path, monkeypatch, wait_for_wx):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "send.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source)
    published = []
    monkeypatch.setattr(frame, "_broadcast_remote_event", lambda payload, **_kwargs: published.append(payload))

    frame._show_file_manager()
    frame.file_manager_list.SetSelection(frame.file_manager_ids.index(record.id))

    assert frame._send_selected_file_to_phone() is True
    wait_for_wx(lambda: len(published) == 1 and
        frame.file_library.get_record(record.id).status == FileTransferStatus.WAITING_CONFIRMATION, "file offer")
    assert len(published) == 1
    assert published[0]["type"] == "file_offer"
    assert published[0]["body"]["file_id"] == record.id
    assert frame.file_library.get_record(record.id).status == FileTransferStatus.WAITING_CONFIRMATION


def test_send_selected_file_to_phone_repairs_public_file_route(frame, tmp_path, monkeypatch, wait_for_wx):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "123.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source)
    frame.file_service.set_public_base_url("https://rc.tingyou.cc")
    calls = []
    monkeypatch.setattr(frame, "_start_cloudflared_origin_proxy", lambda: calls.append("proxy") or True)
    monkeypatch.setattr(
        frame,
        "_ensure_cloudflared_tunnel",
        lambda port: calls.append(("tunnel", port)) or (True, "managed", "verified"),
    )
    monkeypatch.setattr(frame, "_broadcast_remote_event", lambda _payload, **_kwargs: None)

    frame._show_file_manager()
    frame.file_manager_list.SetSelection(frame.file_manager_ids.index(record.id))

    assert frame._send_selected_file_to_phone() is True
    wait_for_wx(lambda: frame.file_library.get_record(record.id).status == FileTransferStatus.WAITING_CONFIRMATION, "route repair")
    assert "proxy" in calls
    assert ("tunnel", 18080) in calls


def test_send_selected_file_to_phone_preserves_immediate_acceptance(frame, tmp_path, monkeypatch, wait_for_wx):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "immediate-accept.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source)
    frame._show_file_manager()
    frame.file_manager_list.SetSelection(frame.file_manager_ids.index(record.id))

    observed = []
    def accept_at_publication(_offer, **_kwargs):
        observed.append(frame.file_library.get_record(record.id).status)
        frame.file_library.update_record_status(record.id, FileTransferStatus.ACCEPTED)

    monkeypatch.setattr(frame, "_broadcast_remote_event", accept_at_publication)
    assert frame._send_selected_file_to_phone()
    wait_for_wx(lambda: "已创建文件发送请求" in frame.GetStatusBar().GetStatusText(), "file offer completion")
    assert observed == [FileTransferStatus.WAITING_CONFIRMATION]
    assert frame.file_library.get_record(record.id).status == FileTransferStatus.ACCEPTED


def test_file_offer_does_not_fall_back_to_local_file_url_when_public_route_unavailable(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "123.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source)
    frame.file_service.set_public_base_url("https://rc.tingyou.cc")
    monkeypatch.setattr(frame, "_ensure_public_file_route_ready", lambda: False)

    offer = frame._file_offer_for_record(record)

    assert offer["body"]["download_url"] == ""
    assert "公网文件通道不可用" in offer["body"]["error"]


def test_send_selected_file_to_phone_fails_when_public_route_unavailable(frame, tmp_path, monkeypatch, wait_for_wx):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "123.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source)
    frame.file_service.set_public_base_url("https://rc.tingyou.cc")
    monkeypatch.setattr(frame, "_ensure_public_file_route_ready", lambda: False)
    published = []
    monkeypatch.setattr(frame, "_broadcast_remote_event", lambda payload: published.append(payload))

    frame._show_file_manager()
    frame.file_manager_list.SetSelection(frame.file_manager_ids.index(record.id))

    assert frame._send_selected_file_to_phone() is True
    wait_for_wx(lambda: frame.file_library.get_record(record.id).status == FileTransferStatus.FAILED, "failed route")
    assert published == []
    updated = frame.file_library.get_record(record.id)
    assert updated.status == FileTransferStatus.FAILED
    assert "公网文件通道不可用" in updated.error_message


def test_send_selected_extracted_file_to_phone_fails_when_public_route_unavailable(frame, tmp_path, monkeypatch, wait_for_wx):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "123.txt"
    source.write_text("payload", encoding="utf-8")
    frame.file_service.set_public_base_url("https://rc.tingyou.cc")
    monkeypatch.setattr(frame, "_ensure_public_file_route_ready", lambda: False)
    published = []
    monkeypatch.setattr(frame, "_broadcast_remote_event", lambda payload: published.append(payload))

    frame.active_session_turns = [{"question": "文件", "answer_md": str(source), "model": ""}]
    frame.answer_list.Clear()
    frame.answer_list.Append(str(source))
    frame.answer_meta = [("answer", 0, str(source), str(source))]
    frame.answer_list.SetSelection(0)
    assert frame._extract_files_from_selected_answer()
    assert frame._extracted_file_window.IsShown()

    assert frame._send_selected_extracted_file_to_phone() is True
    wait_for_wx(lambda: any(row.status == FileTransferStatus.FAILED for row in frame.file_library.list_records()), "failed extracted-file route")
    assert published == []
    records = frame.file_library.list_records()
    assert len(records) == 1
    assert records[0].status == FileTransferStatus.FAILED
    assert "公网文件通道不可用" in records[0].error_message


@pytest.mark.parametrize("copy_then_send", [False, True])
def test_file_offer_route_wait_keeps_selection_and_original_chat(
        frame, tmp_path, monkeypatch, wait_for_wx, copy_then_send):
    from threading import Event

    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    route_started, release = Event(), Event()
    copying, release_copy = Event(), Event()
    records = []
    for name in ("first.txt", "second.txt"):
        source = tmp_path / name
        source.write_text(name, encoding="utf-8")
        records.append(frame.file_library.add_local_file(source))
    first, second = records
    def wait_for_route():
        route_started.set()
        return release.wait(3)
    monkeypatch.setattr(frame, "_ensure_public_file_route_ready", wait_for_route)
    source = tmp_path / "extracted.txt"
    source.write_text("extracted contents", encoding="utf-8")
    prepare = frame.file_library.prepare_local_file
    def wait_for_copy(path, *, deadline):
        copying.set()
        assert release_copy.wait(5)
        return prepare(path, deadline=deadline)
    monkeypatch.setattr(frame.file_library, "prepare_local_file", wait_for_copy)
    published = []
    monkeypatch.setattr(frame, "_broadcast_remote_event", lambda payload, **_kwargs: published.append(payload))
    frame.active_chat_id = "initial-chat"
    frame._show_file_manager()
    frame.file_manager_list.SetSelection(frame.file_manager_ids.index(first.id))
    try:
        if copy_then_send:
            assert frame._copy_file_to_manager(source, send=True)
            wait_for_wx(copying.is_set, "copy worker start")
        else:
            assert frame._send_selected_file_to_phone()
            wait_for_wx(route_started.is_set, "route worker start")
        keyboard = []
        def navigate():
            frame.active_chat_id = "other-chat"
            frame.file_manager_list.SetSelection(frame.file_manager_ids.index(second.id))
            keyboard.append("keyboard")
        wx.CallAfter(navigate)
        wait_for_wx(lambda: bool(keyboard), "keyboard callback with route held")
        assert not published
        release_copy.set()
        wait_for_wx(route_started.is_set, "route worker started after copy")
    finally:
        release_copy.set()
        release.set()
    wait_for_wx(lambda: bool(published) and "已创建文件发送请求" in frame.GetStatusBar().GetStatusText(),
                "published file offer")
    assert published[0]["chat_id"] == "initial-chat"
    assert frame.file_manager_list_model.selected_id() == second.id


@pytest.mark.parametrize("external_removal", [False, True])
def test_file_deleted_during_route_preparation_is_never_offered(
        frame, tmp_path, monkeypatch, wait_for_wx, wx_app, external_removal):
    from threading import Event

    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "removed-before-offer.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source)
    preparing, release = Event(), Event()

    def prepare():
        preparing.set()
        return release.wait(5)

    published = []
    monkeypatch.setattr(frame, "_ensure_public_file_route_ready", prepare)
    monkeypatch.setattr(frame, "_broadcast_remote_event", lambda offer, **_kwargs: published.append(offer))
    monkeypatch.setattr(frame, "_confirm", lambda _message: True)
    frame._show_file_manager()
    frame.file_manager_list.SetSelection(frame.file_manager_ids.index(record.id))
    try:
        assert frame._send_selected_file_to_phone()
        wait_for_wx(preparing.is_set, "file route preparation")
        if external_removal:
            record.stored_path.unlink()
        else:
            assert frame._delete_selected_file_manager_record()
        assert not record.stored_path.exists()
    finally:
        release.set()
    frame._desktop_file_executor.submit(lambda: None).result(timeout=5)
    assert published == []
    current = frame.file_library.get_record(record.id)
    if external_removal:
        assert current.status == FileTransferStatus.FAILED
        assert "文件不存在" in current.error_message
        wait_for_wx(lambda: current.error_message in frame.GetStatusBar().GetStatusText(), "missing file status")
    else:
        assert current is None
        wx_app.Yield()
        assert frame.GetStatusBar().GetStatusText() == "已删除文件"


def test_file_offer_with_no_remote_transport_is_retryable(frame, tmp_path, monkeypatch, wait_for_wx):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "offline-offer.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source)
    monkeypatch.setattr(frame, "_remote_nats_transport", None, raising=False)
    monkeypatch.setattr(frame, "_ensure_public_file_route_ready", lambda: True)
    frame._show_file_manager()
    frame.file_manager_list.SetSelection(frame.file_manager_ids.index(record.id))

    assert frame._send_selected_file_to_phone()
    wait_for_wx(lambda: "远程连接不可用" in frame.GetStatusBar().GetStatusText(), "offline offer failure")
    failed = frame.file_library.get_record(record.id)
    assert failed.status == FileTransferStatus.FAILED
    assert failed.stored_path.is_file()


@pytest.mark.parametrize("commit_fails", [False, True])
def test_file_offer_commit_protects_record_and_releases_it(frame, tmp_path, monkeypatch, wait_for_wx, commit_fails):
    from threading import Event
    from types import SimpleNamespace

    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "committing-offer.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source)
    committing, release = Event(), Event()
    committed = []
    real_commit = frame.chat_store.commit_durable_fact

    def commit(**kwargs):
        committing.set()
        if not release.wait(5) or commit_fails:
            raise OSError("commit unavailable")
        result = real_commit(**kwargs)
        committed.append(kwargs["envelope"]["body"]["file_id"])
        return result

    monkeypatch.setattr(frame, "_remote_nats_transport", SimpleNamespace(
        protocol_version=2, subjects=SimpleNamespace(pair_id="default")), raising=False)
    monkeypatch.setattr(frame, "_ensure_public_file_route_ready", lambda: True)
    monkeypatch.setattr(frame.chat_store, "commit_durable_fact", commit)
    monkeypatch.setattr(frame, "_confirm", lambda _message: True)
    frame.active_chat_id = "file-offer-chat"
    frame._show_file_manager()
    frame.file_manager_list.SetSelection(frame.file_manager_ids.index(record.id))
    delete_command = {"type": "file_delete", "body": {"file_id": record.id}}
    try:
        assert frame._send_selected_file_to_phone()
        wait_for_wx(committing.is_set, "file offer commit")
        assert not frame._delete_selected_file_manager_record()
        status, body = frame._remote_api_file_command_ui(delete_command)
        assert status == 409
        assert body == {"accepted": False, "file_id": record.id,
                        "error": "file_offer_publication_in_progress", "retryable": True}
        assert record.stored_path.is_file()
    finally:
        release.set()
    frame._desktop_file_executor.submit(lambda: None).result(timeout=5)
    expected = FileTransferStatus.FAILED if commit_fails else FileTransferStatus.WAITING_CONFIRMATION
    assert frame.file_library.get_record(record.id).status == expected
    assert committed == ([] if commit_fails else [record.id])
    assert not getattr(frame, "_pending_v2_remote_facts", None)
    if commit_fails:
        commit_fails = False
        assert frame._send_selected_file_to_phone()
        frame._desktop_file_executor.submit(lambda: None).result(timeout=5)
        assert committed == [record.id]
        assert frame.file_library.get_record(record.id).status == FileTransferStatus.WAITING_CONFIRMATION
    assert frame._remote_api_file_command_ui(delete_command) == (200, {"accepted": True, "file_id": record.id})
    assert frame._remote_api_file_command_ui(delete_command) == (404, {"accepted": False, "file_id": record.id})
    assert not record.stored_path.exists()


def test_file_dialog_returns_before_copy_finishes(frame, tmp_path, monkeypatch, wait_for_wx):
    from threading import Event
    from types import SimpleNamespace

    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "copy.txt"
    source.write_text("complete content", encoding="utf-8")
    copying, release = Event(), Event()
    prepare = frame.file_library.prepare_local_file
    def wait_for_copy(path, *, deadline):
        copying.set()
        assert release.wait(3)
        return prepare(path, deadline=deadline)
    monkeypatch.setattr(frame.file_library, "prepare_local_file", wait_for_copy)
    monkeypatch.setattr(wx, "FileDialog", lambda *args, **kwargs: SimpleNamespace(
        ShowModal=lambda: wx.ID_OK, GetPath=lambda: str(source), Destroy=lambda: None))
    frame._show_file_manager()
    try:
        assert frame._add_file_to_manager_from_dialog()
        wait_for_wx(copying.is_set, "file preparation")
        keyboard = []
        wx.CallAfter(keyboard.append, "keyboard")
        wait_for_wx(lambda: bool(keyboard), "keyboard callback with copy held")
        assert not frame.file_library.list_records()
    finally:
        release.set()
    wait_for_wx(lambda: bool(frame.file_manager_ids), "file manager completion")
    copied, = frame.file_library.list_records()
    assert copied.stored_path.read_text(encoding="utf-8") == "complete content"
    assert not list(copied.stored_path.parent.parent.glob(".mc-file-*"))


def test_close_drains_prepared_desktop_copy_before_stopping_file_services(frame, tmp_path, monkeypatch, wait_for_wx):
    from threading import Event

    storage = tmp_path / "storage"
    monkeypatch.setattr(frame.file_library, "storage_dir", storage)
    source = tmp_path / "accepted-copy.txt"
    source.write_text("complete content", encoding="utf-8")
    staged, release = Event(), Event()
    prepare = frame.file_library.prepare_local_file

    def prepare_and_hold(path, *, deadline):
        result = prepare(path, deadline=deadline)
        staged.set()
        if not release.wait(5):
            result[0].unlink(missing_ok=True)
            raise TimeoutError("test copy gate")
        return result

    monkeypatch.setattr(frame.file_library, "prepare_local_file", prepare_and_hold)
    stops = []
    monkeypatch.setattr(frame.file_service, "stop", lambda: stops.append("file"))
    monkeypatch.setattr(frame, "_stop_remote_servers", lambda: stops.append("proxy"))
    try:
        assert frame._copy_file_to_manager(source)
        wait_for_wx(staged.is_set, "copy stage before close")
        assert len(list(tmp_path.glob(".mc-file-*"))) == 1
        frame.Close()
        callback = []
        wx.CallAfter(callback.append, True)
        wait_for_wx(lambda: bool(callback), "wx callback while close drains file copy")
        assert not frame._close_producers_done.is_set() and not stops
    finally:
        release.set()
    wait_for_wx(lambda: getattr(frame, "_close_complete", False), "file copy and close complete")
    assert (storage / source.name).read_text(encoding="utf-8") == "complete content"
    assert not list(tmp_path.glob(".mc-file-*"))
    assert set(stops) == {"file", "proxy"}


def test_windows_application_key_on_file_manager_shows_menu(frame, monkeypatch):
    seen = {"shown": 0}
    monkeypatch.setattr(frame, "_show_file_manager_menu", lambda: seen.__setitem__("shown", seen["shown"] + 1))

    event = type(
        "Event",
        (),
        {
            "GetKeyCode": lambda self: wx.WXK_WINDOWS_MENU,
            "Skip": lambda self: None,
        },
    )()
    frame._on_file_manager_key_down(event)

    assert seen["shown"] == 1


def test_remote_file_accept_updates_desktop_record(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "accept.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source)

    status, body = frame._remote_api_file_command_ui({
        "type": "file_accept",
        "body": {"file_id": record.id},
    })

    assert status == 200
    assert body["accepted"] is True
    assert frame.file_library.get_record(record.id).status == FileTransferStatus.ACCEPTED


def test_remote_file_progress_updates_desktop_record(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "progress.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source, status=FileTransferStatus.ACCEPTED)

    status, body = frame._remote_api_file_command_ui({
        "type": "file_progress",
        "body": {
            "file_id": record.id,
            "transferred_bytes": 3,
            "speed_bytes_per_second": 42,
        },
    })

    updated = frame.file_library.get_record(record.id)
    assert status == 200
    assert body["accepted"] is True
    assert updated.status == FileTransferStatus.TRANSFERRING
    assert updated.transferred_bytes == 3
    assert updated.speed_bytes_per_second == 42


@pytest.mark.parametrize("status", [
    FileTransferStatus.COMPLETED, FileTransferStatus.CANCELED,
    FileTransferStatus.REJECTED, FileTransferStatus.FAILED, FileTransferStatus.PAUSED,
])
def test_remote_late_progress_preserves_nonactive_record(frame, tmp_path, monkeypatch, status):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "late.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source, status=FileTransferStatus.TRANSFERRING)
    # Exercise completion through the same command consumer as the mobile peer.
    if status == FileTransferStatus.COMPLETED:
        code, _ = frame._remote_api_file_command_ui({"type": "file_complete", "body": {
            "file_id": record.id, "size_bytes": 7, "transferred_bytes": 7}})
        assert code == 200
    else:
        frame.file_library.update_record_status(record.id, status,
            transferred_bytes=3, speed_bytes_per_second=5, size_bytes=7)
    before = frame.file_library.get_record(record.id)
    refreshes = []
    monkeypatch.setattr(frame, "_refresh_file_manager_if_visible", lambda **kwargs: refreshes.append(kwargs))
    code, body = frame._remote_api_file_command_ui({"type": "file_progress", "body": {
        "file_id": record.id, "transferred_bytes": 99, "speed_bytes_per_second": 999, "size_bytes": 9999}})
    assert code == 200 and body["accepted"] is True
    assert frame.file_library.get_record(record.id) == before
    assert not refreshes
    if status == FileTransferStatus.COMPLETED:
        code, body = frame._remote_api_file_command_ui({"type": "file_accept", "body": {"file_id": record.id}})
        assert code == 200 and body["accepted"] is True
        assert frame.file_library.get_record(record.id).status == FileTransferStatus.ACCEPTED


def test_remote_progress_unknown_record_returns_404(frame):
    code, body = frame._remote_api_file_command_ui({"type": "file_progress", "body": {"file_id": "missing"}})
    assert code == 404 and body["accepted"] is False


def test_remote_file_controls_broadcast_state_and_cancel_is_terminal(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "controlled.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(
        source,
        status=FileTransferStatus.TRANSFERRING,
    )
    published = []
    monkeypatch.setattr(frame, "_broadcast_remote_event", lambda event: published.append(event))

    for command_type, expected_status, expected_event in (
        ("file_pause", FileTransferStatus.PAUSED, "file_paused"),
        ("file_resume", FileTransferStatus.TRANSFERRING, "file_resumed"),
        ("file_cancel", FileTransferStatus.CANCELED, "file_canceled"),
    ):
        status, body = frame._remote_api_file_command_ui({
            "type": command_type,
            "body": {"file_id": record.id},
        })
        assert status == 200
        assert body["accepted"] is True
        assert frame.file_library.get_record(record.id).status == expected_status
        assert published[-1]["type"] == expected_event

    status, body = frame._remote_api_file_command_ui({
        "type": "file_complete",
        "body": {"file_id": record.id, "transferred_bytes": 7},
    })

    assert status == 200
    assert body["accepted"] is True
    assert frame.file_library.get_record(record.id).status == FileTransferStatus.CANCELED

    # Delayed control commands against a canceled record are successful
    # no-ops. They must not publish a state that differs from the stored
    # terminal status.
    published_count = len(published)
    for command_type in ("file_pause", "file_resume", "file_cancel"):
        status, body = frame._remote_api_file_command_ui({
            "type": command_type,
            "body": {"file_id": record.id},
        })
        assert status == 200
        assert body["accepted"] is True
        assert frame.file_library.get_record(record.id).status == FileTransferStatus.CANCELED
        assert len(published) == published_count

    # Other inapplicable conversions are likewise harmless and silent.
    completed = frame.file_library.add_local_file(source)
    for command_type in ("file_pause", "file_resume", "file_cancel"):
        status, body = frame._remote_api_file_command_ui({
            "type": command_type,
            "body": {"file_id": completed.id},
        })
        assert status == 200
        assert body["accepted"] is True
        assert frame.file_library.get_record(completed.id).status == FileTransferStatus.COMPLETED
        assert len(published) == published_count


def test_remote_file_probe_existing_path_publishes_offer(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "probe.txt"
    source.write_text("payload", encoding="utf-8")
    published = []
    monkeypatch.setattr(frame, "_broadcast_remote_event", lambda payload: published.append(payload))

    status, body = frame._remote_api_file_command_ui({
        "type": "file_probe",
        "body": {"path": str(source)},
    })

    assert status == 200
    assert body["accepted"] is True
    assert body["exists"] is True
    assert len(published) == 1
    assert published[0]["type"] == "file_offer"
    assert published[0]["body"]["name"] == "probe.txt"


def test_remote_file_probe_uses_cloudflare_download_url(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "cloud-probe.txt"
    source.write_text("payload", encoding="utf-8")
    frame.file_service.set_public_base_url("https://rc.tingyou.cc")
    published = []
    monkeypatch.setattr(frame, "_broadcast_remote_event", lambda payload: published.append(payload))
    monkeypatch.setattr(frame, "_ensure_public_file_route_ready", lambda: True)

    status, body = frame._remote_api_file_command_ui({
        "type": "file_probe",
        "body": {"path": str(source)},
    })

    assert status == 200
    _assert_url_path_and_token(body["download_url"], "https://rc.tingyou.cc/cloud-probe.txt")
    _assert_url_path_and_token(published[0]["body"]["download_url"], "https://rc.tingyou.cc/cloud-probe.txt")


def test_remote_file_probe_fails_when_public_route_unavailable(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "123.txt"
    source.write_text("payload", encoding="utf-8")
    frame.file_service.set_public_base_url("https://rc.tingyou.cc")
    published = []
    monkeypatch.setattr(frame, "_broadcast_remote_event", lambda payload: published.append(payload))
    monkeypatch.setattr(frame, "_ensure_public_file_route_ready", lambda: False)

    status, body = frame._remote_api_file_command_ui({
        "type": "file_probe",
        "body": {"path": str(source)},
    })

    assert status == 503
    assert body["accepted"] is False
    assert body["exists"] is True
    assert body["download_url"] == ""
    assert "公网文件通道不可用" in body["error"]
    assert published == []


def test_remote_file_upload_request_prepares_upload_url(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    frame.file_service = type(
        "FakeFileService",
        (),
        {"upload_url_for": lambda _self, name: f"http://127.0.0.1:18080/{name}"},
    )()

    status, body = frame._remote_api_file_command_ui({
        "type": "file_upload_request",
        "body": {"name": "phone.txt", "size_bytes": 12},
    })

    records = frame.file_library.list_records()
    assert status == 200
    assert body["accepted"] is True
    assert body["upload_url"] == "http://127.0.0.1:18080/phone.txt"
    assert body["file_id"] == records[0].id
    assert records[0].name == "phone.txt"
    assert records[0].direction == FileDirection.PHONE_TO_DESKTOP


def test_remote_file_upload_request_uses_cloudflare_upload_url(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    frame.file_service.set_public_base_url("https://rc.tingyou.cc")

    status, body = frame._remote_api_file_command_ui({
        "type": "file_upload_request",
        "body": {"name": "phone.txt", "size_bytes": 12},
    })

    assert status == 200
    assert body["accepted"] is True
    _assert_url_path_and_token(body["upload_url"], "https://rc.tingyou.cc/phone.txt")


def test_remote_file_list_returns_records(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "listed.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source)

    status, body = frame._remote_api_file_command_ui({"type": "file_list", "body": {}})

    assert status == 200
    assert body["accepted"] is True
    assert body["files"][0]["file_id"] == record.id
    assert body["files"][0]["name"] == "listed.txt"


def test_remote_file_add_adds_existing_path(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "added.txt"
    source.write_text("payload", encoding="utf-8")

    status, body = frame._remote_api_file_command_ui({"type": "file_add", "body": {"path": str(source)}})

    records = frame.file_library.list_records()
    assert status == 200
    assert body["accepted"] is True
    assert body["file_id"] == records[0].id
    assert records[0].name == "added.txt"


def test_remote_file_download_request_aliases_probe(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "download-request.txt"
    source.write_text("payload", encoding="utf-8")
    published = []
    monkeypatch.setattr(frame, "_broadcast_remote_event", lambda payload: published.append(payload))

    status, body = frame._remote_api_file_command_ui({"type": "file_download_request", "body": {"path": str(source)}})

    assert status == 200
    assert body["accepted"] is True
    assert body["download_url"] == published[0]["body"]["download_url"]


def test_remote_file_delete_removes_record_and_file(frame, tmp_path, monkeypatch):
    monkeypatch.setattr(frame.file_library, "storage_dir", tmp_path / "storage")
    source = tmp_path / "delete-remote.txt"
    source.write_text("payload", encoding="utf-8")
    record = frame.file_library.add_local_file(source)

    status, body = frame._remote_api_file_command_ui({"type": "file_delete", "body": {"file_id": record.id}})

    assert status == 200
    assert body["accepted"] is True
    assert frame.file_library.get_record(record.id) is None
    assert not record.stored_path.exists()


@pytest.mark.parametrize("failure", ["copy_expired", "closed", "runtime_changed", "service_changed", "probe_failed", "probe_expired", "copy_error", "missing", "queued_commit", "service_start"])
def test_file_worker_failures_never_publish_late_record(frame, tmp_path, monkeypatch, failure):
    import threading
    import time
    from types import SimpleNamespace
    from file_transfer import DesktopFileLibrary
    source = tmp_path / "payload.txt"
    source.write_bytes(b"complete payload")
    frame.file_library = DesktopFileLibrary(tmp_path / "storage")
    frame.file_service = SimpleNamespace(public_base_url="https://files.example", download_url_for=lambda r: "https://files.example/" + r.name)
    monkeypatch.setattr(frame, "_build_remote_nats_url", lambda: "wss://files.example/nats?token=synthetic")
    frame._file_preparation_budget_seconds = .15 if failure in {"copy_expired", "probe_expired", "queued_commit"} else 2
    if failure == "service_start":
        def fail_start():
            assert threading.current_thread() is not threading.main_thread()
            raise OSError("controlled service startup failure")
        frame.file_service.start = fail_start
    entered, release = threading.Event(), threading.Event()
    original = frame.file_library.prepare_local_file
    def prepare(*args, **kwargs):
        assert threading.current_thread() is not threading.main_thread()
        if failure in {"copy_expired", "closed", "runtime_changed", "service_changed"}:
            entered.set()
            assert release.wait(3)
        if failure == "copy_error":
            raise OSError("controlled copy failure")
        return original(*args, **kwargs)
    monkeypatch.setattr(frame.file_library, "prepare_local_file", prepare)
    def verify(_url, *, timeout_seconds):
        assert threading.current_thread() is not threading.main_thread()
        assert 0 < timeout_seconds <= min(5, frame._file_preparation_budget_seconds) + 1e-8
        if failure == "probe_expired":
            entered.set()
            assert release.wait(3)
        return failure != "probe_failed", "controlled"
    monkeypatch.setattr(frame, "_verify_remote_public_ws", verify)
    offers = []
    monkeypatch.setattr(frame, "_broadcast_remote_event", lambda event, **kwargs: offers.append(event))
    queued = []
    original_call_after = frame._call_after_if_alive
    calls = []
    def call_after(callback, *args, **kwargs):
        if threading.current_thread() is thread:
            calls.append(callback)
        if failure == "queued_commit" and threading.current_thread() is thread and len(calls) == 2:
            queued.append(callback)
            entered.set()
            return True
        return original_call_after(callback, *args, **kwargs)
    monkeypatch.setattr(frame, "_call_after_if_alive", call_after)
    result = []
    path = source if failure != "missing" else source.with_name("absent.txt")
    thread = threading.Thread(target=lambda: result.append(frame._remote_api_file_command_worker({
        "type": "file_probe", "id": failure, "body": {"path": str(path)}})))
    try:
        thread.start()
        limit = time.monotonic() + 3
        changed = False
        while thread.is_alive() and time.monotonic() < limit:
            wx.Yield()
            if entered.is_set() and not changed:
                changed = True
                if failure == "closed":
                    frame._closing = True
                if failure == "runtime_changed":
                    frame._remote_nats_transport = object()
                if failure == "service_changed":
                    frame.file_service = object()
                if failure in {"copy_expired", "probe_expired"}:
                    threading.Event().wait(.17)
                release.set()
            time.sleep(.002)
        assert not thread.is_alive()
        for callback in queued:
            callback()
        assert result[0][0] == (404 if failure == "missing" else 500 if failure == "copy_error" else 503), result[0]
        assert offers == []
        assert frame.file_library.list_records() == []
        assert list(tmp_path.glob(".mc-file-*")) == []
        assert not (tmp_path / "storage").exists() or list((tmp_path / "storage").iterdir()) == []
    finally:
        release.set()
        thread.join(1)


@pytest.mark.parametrize("failure", ["offer_build", "durable_publish", "after_publish_refresh"])
def test_file_worker_rolls_back_only_unpublished_own_file(frame, tmp_path, monkeypatch, failure):
    from types import SimpleNamespace
    from file_transfer import DesktopFileLibrary
    import main
    source = tmp_path / "payload.txt"
    source.write_bytes(b"payload")
    frame.file_library = DesktopFileLibrary(tmp_path / "storage")
    existing = frame.file_library.add_local_file(source)
    frame.file_service = None
    frame.file_http_base_url = "https://files.example"
    frame._remote_nats_transport = SimpleNamespace(protocol_version=2, subjects=SimpleNamespace(pair_id="default"), _loop=None)
    frame.active_chat_id = "file-owner"
    def fail(*args, **kwargs):
        raise RuntimeError("controlled failure")
    if failure == "offer_build":
        monkeypatch.setattr(frame, "_file_offer_for_record", fail)
    elif failure == "durable_publish":
        monkeypatch.setattr(frame.chat_store, "commit_durable_fact", fail)
        # The regression must not leave a delayed retry task behind.
        monkeypatch.setattr(main.threading, "Timer", lambda *args: SimpleNamespace(start=lambda: None))
    else:
        monkeypatch.setattr(frame, "_refresh_file_manager_if_visible", fail)
    status, body = frame._remote_api_file_command_worker({"type": "file_probe", "id": failure,
        "chat_id": "file-owner", "body": {"path": str(source)}})
    assert status == 500, body
    records = frame.file_library.list_records()
    assert existing in records and existing.stored_path.read_bytes() == b"payload"
    assert len(records) == (2 if failure == "after_publish_refresh" else 1)
    assert len(list((tmp_path / "storage").iterdir())) == len(records)
    assert list(tmp_path.glob(".mc-file-*")) == []
    assert not getattr(frame, "_pending_v2_remote_facts", [])
    assert len(frame.chat_store.pending_outbox(pair_id="default", domain="files")) == (1 if failure == "after_publish_refresh" else 0)


@pytest.mark.parametrize("invalidate", ["closing", "service_replaced"])
def test_file_worker_does_not_revive_service_after_context_invalidated(frame, tmp_path, monkeypatch, invalidate):
    import socket
    import threading
    import time
    from file_transfer import DesktopFileHttpService, DesktopFileLibrary
    source = tmp_path / "payload.txt"
    source.write_bytes(b"payload")
    frame.file_library = DesktopFileLibrary(tmp_path / "storage")
    service = DesktopFileHttpService(frame.file_library, host="127.0.0.1", port=0)
    frame.file_service = service
    replacement = DesktopFileHttpService(frame.file_library, host="127.0.0.1", port=0)
    entered, release = threading.Event(), threading.Event()
    original = service.start
    started = []
    def blocked_start():
        entered.set()
        assert release.wait(3)
        result = original()
        started.append((service._thread, service._server.server_address))
        return result
    monkeypatch.setattr(service, "start", blocked_start)
    offers = []
    monkeypatch.setattr(frame, "_broadcast_remote_event", lambda event, **kwargs: offers.append(event))
    result = []
    thread = threading.Thread(target=lambda: result.append(frame._remote_api_file_command_worker({
        "type": "file_probe", "id": invalidate, "body": {"path": str(source)}})))
    try:
        thread.start()
        limit = time.monotonic() + 3
        while not entered.is_set() and time.monotonic() < limit:
            wx.Yield()
            time.sleep(.002)
        assert entered.is_set()
        if invalidate == "closing":
            frame._closing = True
        else:
            replacement.start()
            frame.file_service = replacement
        service.stop()
        assert service._server is None
        release.set()
        limit = time.monotonic() + 3
        while thread.is_alive() and time.monotonic() < limit:
            wx.Yield()
            time.sleep(.002)
        assert not thread.is_alive()
        assert result[0][0] == 503
        assert offers == [] and frame.file_library.list_records() == []
        assert service._server is None
        assert started and not started[0][0].is_alive()
        with socket.socket() as client:
            assert client.connect_ex(started[0][1]) != 0
        if invalidate == "service_replaced":
            assert replacement._server is not None and replacement._thread.is_alive()
    finally:
        release.set()
        thread.join(3)
        service.stop()
        replacement.stop()


@pytest.mark.parametrize("failure", ["config_exception", "running_capture_timeout"])
def test_file_capture_failure_same_id_retry_has_no_phantom_owner(frame, tmp_path, monkeypatch, failure):
    import threading
    import time
    from types import SimpleNamespace
    from file_transfer import DesktopFileLibrary
    frame.file_library = DesktopFileLibrary(tmp_path / "storage")
    frame.file_service = SimpleNamespace(public_base_url="https://files.example")
    frame._file_preparation_budget_seconds = 35 if failure == "running_capture_timeout" else .12
    entered, expired = threading.Event(), threading.Event()
    calls = []
    def build_url():
        calls.append(True)
        if len(calls) == 1:
            if failure == "config_exception":
                raise RuntimeError("controlled config failure")
            entered.set()
            assert expired.wait(7)
        return "wss://files.example/nats?token=synthetic"
    monkeypatch.setattr(frame, "_build_remote_nats_url", build_url)
    result = []
    payload = {"type": "file_probe", "id": "retry-same-id", "body": {"path": str(tmp_path / "missing.txt")}}
    def run():
        try:
            result.append(frame._remote_api_file_command_worker(payload))
        except Exception as exc:
            result.append(exc)
        finally:
            expired.set()
    thread = threading.Thread(target=run)
    try:
        thread.start()
        limit = time.monotonic() + 7
        while thread.is_alive() and time.monotonic() < limit:
            wx.Yield()
            time.sleep(.002)
        assert not thread.is_alive()
        assert isinstance(result[0], tuple) and result[0][0] == (503 if failure == "running_capture_timeout" else 500)
        if failure == "running_capture_timeout":
            assert entered.is_set()
        assert not any(not entry["done"].is_set() for entry in getattr(frame, "_file_preparation_requests", {}).values())
        # The corrected configuration and same identity must execute a producer.
        status, body = frame._remote_api_file_command_worker(payload)
        assert status == 404 and body["exists"] is False
    finally:
        expired.set()
        thread.join(7)


def test_file_capture_capacity_keeps_inflight_and_evicts_completed_only(frame, tmp_path, monkeypatch):
    import threading
    import time
    from file_transfer import DesktopFileLibrary
    frame.file_library = DesktopFileLibrary(tmp_path / "storage")
    frame.file_service = None
    frame._remote_nats_transport = None
    entries = {}
    for index in range(128):
        entries[(id(None), "", "", "", "", f"existing-{index}")] = {"done": threading.Event(), "result": None}
    frame._file_preparation_requests = entries
    original = dict(entries)
    payload = {"type": "file_probe", "id": "new-id", "body": {"path": str(tmp_path / "missing.txt")}}
    assert frame._remote_api_file_command_worker(payload)[0] == 503
    assert len(entries) == 128 and all(entries[key] is value for key, value in original.items())
    def never_prepare(*args, **kwargs):
        raise AssertionError("same RPC must share the in-flight producer")
    real_prepare = frame.file_library.prepare_local_file
    monkeypatch.setattr(frame.file_library, "prepare_local_file", never_prepare)
    shared = entries[(id(None), "", "", "", "", "existing-0")]
    result = []
    thread = threading.Thread(target=lambda: result.append(frame._remote_api_file_command_worker(dict(payload, id="existing-0"))))
    try:
        thread.start()
        wx.Yield()
        shared["result"] = (200, {"accepted": True, "file_id": "shared-existing"})
        shared["done"].set()
        limit = time.monotonic() + 2
        while thread.is_alive() and time.monotonic() < limit:
            wx.Yield()
            time.sleep(.002)
        assert result == [shared["result"]]
        assert len(entries) == 128
        # Keep existing-0 in flight; only the separately completed entry may leave.
        shared["done"].clear()
        evicted_key = (id(None), "", "", "", "", "existing-127")
        entries[evicted_key]["done"].set()
        entries[evicted_key]["result"] = (404, {"accepted": False})
        monkeypatch.setattr(frame.file_library, "prepare_local_file", real_prepare)
        assert frame._remote_api_file_command_worker(payload)[0] == 404
        assert len(entries) == 128 and evicted_key not in entries
        assert entries[(id(None), "", "", "", "", "existing-0")] is shared
    finally:
        shared["done"].set()
        thread.join(2)


def test_file_offer_sqlite_writer_lock_cannot_commit_after_worker_timeout(frame, tmp_path, monkeypatch):
    import sqlite3
    import threading
    import time
    from contextlib import contextmanager
    from types import SimpleNamespace
    from file_transfer import DesktopFileLibrary
    source = tmp_path / "payload.txt"
    source.write_bytes(b"payload")
    frame.file_library = DesktopFileLibrary(tmp_path / "storage")
    frame.file_service = None
    frame.file_http_base_url = "https://files.example"
    frame.active_chat_id = "file-owner"
    frame._remote_nats_transport = SimpleNamespace(protocol_version=2, subjects=SimpleNamespace(pair_id="default"), _loop=None)
    frame._file_preparation_budget_seconds = .3
    entered, worker_finished, released = threading.Event(), threading.Event(), threading.Event()
    original_connect = frame.chat_store._connect
    @contextmanager
    def traced_connect():
        with original_connect() as connection:
            connection.set_trace_callback(lambda sql: entered.set() if sql == "BEGIN IMMEDIATE" else None)
            yield connection
    monkeypatch.setattr(frame.chat_store, "_connect", traced_connect)
    writer = sqlite3.connect(frame.chat_store.db_path, check_same_thread=False)
    writer.execute("BEGIN IMMEDIATE")
    result = []
    def run():
        try:
            result.append(frame._remote_api_file_command_worker({"type": "file_probe", "id": "writer-lock",
                "chat_id": "file-owner", "body": {"path": str(source)}}))
        finally:
            worker_finished.set()
    def unlock_after_timeout():
        try:
            assert entered.wait(2)
            assert worker_finished.wait(2)
        finally:
            writer.rollback()
            writer.close()
            released.set()
    worker = threading.Thread(target=run)
    unlocker = threading.Thread(target=unlock_after_timeout)
    try:
        unlocker.start()
        worker.start()
        limit = time.monotonic() + 3
        while (worker.is_alive() or not released.is_set()) and time.monotonic() < limit:
            wx.Yield()
            time.sleep(.002)
        assert entered.is_set() and released.is_set() and not worker.is_alive()
        assert result[0][0] == 503
        assert frame.file_library.list_records() == []
        assert list((tmp_path / "storage").iterdir()) == []
        assert frame.chat_store.pending_outbox(pair_id="default", domain="files") == []
        with original_connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM durable_facts WHERE domain='files'").fetchone()[0] == 0
        assert not getattr(frame, "_pending_v2_remote_facts", [])
    finally:
        worker_finished.set()
        worker.join(3)
        unlocker.join(3)
