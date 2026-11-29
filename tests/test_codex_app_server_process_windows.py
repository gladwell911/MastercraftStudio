"""Exercise real Windows stdio descendants through the Codex client."""

import contextlib
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from codex_client import CodexAppServerClient


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="requires Windows process handles")

SERVER = r'''
import json
import os
from pathlib import Path
import subprocess
import sys
import time

mode, report = sys.argv[1:3]
if mode == "detached-shell":
    subprocess.Popen([sys.executable, __file__, "ignore-eof", report])
    sys.exit(0)

child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
temporary_report = Path(report + ".tmp")
temporary_report.write_text(f"{os.getpid()} {child.pid}")
temporary_report.replace(report)
for line in sys.stdin:
    request = json.loads(line)
    if request.get("method") == "initialize":
        response = {"id": request["id"], "result": {"userAgent": "fixture"}}
        if mode == "bad-initialize":
            while not Path(report + ".initialize").exists():
                time.sleep(0.02)
            response = {"id": request["id"], "error": {"code": -1, "message": "fixture failure"}}
        print(json.dumps(response), flush=True)
    if request.get("method") == "exit":
        os._exit(9)
    if request.get("method") == "stop-reading":
        Path(report + ".ready-to-block").touch()
        assert os.read(sys.stdin.fileno(), 1) == b"{"
        Path(report + ".blocked").touch()
        time.sleep(60)
    if request.get("method") == "close-output":
        os.close(sys.stdout.fileno())
        time.sleep(60)
    if request.get("method") == "fixture/check":
        print(json.dumps({"id": request["id"], "result": {"pid": os.getpid()}}), flush=True)
    if request.get("method") == "send-event":
        print(json.dumps({"method": "fixture/event"}), flush=True)
if mode == "eof":
    # A final burst must be drained even though its messages are retired.
    sys.stdout.write((json.dumps({"method": "fixture/eof"}) + "\n") * 10000)
    sys.stdout.flush()
    sys.stderr.write("fixture/eof\n" * 10000)
    sys.stderr.flush()
    child.terminate()
    child.wait()
    Path(report + ".eof").touch()
else:
    time.sleep(60)
'''


class ProcessHandle:
    def __init__(self, pid):
        import ctypes
        from ctypes import wintypes

        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, result, args in (
            ("OpenProcess", wintypes.HANDLE, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]),
            ("WaitForSingleObject", wintypes.DWORD, [wintypes.HANDLE, wintypes.DWORD]),
            ("TerminateProcess", wintypes.BOOL, [wintypes.HANDLE, wintypes.UINT]),
            ("CloseHandle", wintypes.BOOL, [wintypes.HANDLE]),
        ):
            function = getattr(self.api, name)
            function.restype, function.argtypes = result, args
        self.handle = self.api.OpenProcess(0x00100001, False, pid)  # SYNCHRONIZE | PROCESS_TERMINATE
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def exited(self, timeout=0):
        result = self.api.WaitForSingleObject(self.handle, int(timeout * 1000))
        assert result in (0, 258)
        return result == 0

    def cleanup(self):
        try:
            if not self.exited():
                self.api.TerminateProcess(self.handle, 1)
                assert self.exited(5)
        finally:
            self.api.CloseHandle(self.handle)


def wait_for_file(path):
    deadline = time.monotonic() + 5
    while not path.exists():
        assert time.monotonic() < deadline, path
        time.sleep(0.02)


@pytest.fixture
def launched_server(tmp_path, monkeypatch):
    fixture = tmp_path / "fixture server.py"
    fixture.write_text(SERVER, encoding="utf-8")
    launcher = tmp_path / "codex fixture.cmd"
    report = tmp_path / "reported processes"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CODEX_BIN", str(launcher))

    with contextlib.ExitStack() as cleanup:
        def configure(mode, *, direct=False):
            launcher.write_text(f'@echo off\n"{sys._base_executable}" "{fixture}" {mode} "{report}" %*\n',
                                encoding="utf-8")
            client = CodexAppServerClient(native_home=home, use_native_config=True)
            if direct:
                client._app_server_command = lambda: [sys._base_executable, str(fixture), mode, str(report)]
            return client

        def processes():
            wait_for_file(report)
            handles = []
            for pid in map(int, report.read_text().split()):
                handle = ProcessHandle(pid)
                cleanup.callback(handle.cleanup)
                handles.append(handle)
            assert len(handles) == 2
            return handles

        yield configure, processes, report, cleanup


def test_close_reaps_confirmed_descendants_without_terminating_independent_process(launched_server):
    configure, processes, _, cleanup = launched_server
    independent = subprocess.Popen([sys._base_executable, "-c", "import time; time.sleep(60)"])

    def stop_independent():
        independent.terminate()
        independent.wait(timeout=5)

    cleanup.callback(stop_independent)
    client = configure("ignore-eof")
    try:
        client._ensure_started()
        descendants = processes()
        assert all(not process.exited() for process in descendants)
        client.close()
        assert [process.exited(1) for process in descendants] == [True, True]
        assert independent.poll() is None
    finally:
        client.close()


def test_close_sends_eof_drains_final_output_and_can_be_repeated(launched_server):
    configure, processes, report, _ = launched_server
    events = []
    client = configure("eof")
    client.on_event = events.append
    try:
        client._ensure_started()
        descendants = processes()
        client.close()
        client.close()
        assert report.with_name(report.name + ".eof").exists()
        assert all(process.exited(1) for process in descendants)
        assert events == []
    finally:
        client.close()


def test_close_reaps_job_after_launcher_exits_first(launched_server):
    configure, processes, _, _ = launched_server
    client = configure("detached-shell")
    try:
        launcher = client._ensure_started()
        descendants = processes()
        with contextlib.ExitStack() as cleanup:
            launcher_handle = ProcessHandle(launcher.pid)
            cleanup.callback(launcher_handle.cleanup)
            assert launcher_handle.exited(5)
            assert all(not process.exited() for process in descendants)
        client.close()
        assert all(process.exited(1) for process in descendants)
    finally:
        client.close()


def test_failed_initialization_reaps_members_before_raising(launched_server):
    configure, processes, report, _ = launched_server
    client = configure("bad-initialize")
    with ThreadPoolExecutor(max_workers=1) as executor:
        started = executor.submit(client._ensure_started)
        try:
            descendants = processes()
            assert all(not process.exited() for process in descendants)
            report.with_name(report.name + ".initialize").touch()
            with pytest.raises(RuntimeError, match="fixture failure"):
                started.result(timeout=6)
            assert client._proc is None
            assert all(process.exited(1) for process in descendants)
        finally:
            client.close()


def test_restart_reaps_descendants_of_exited_launcher_before_replacement(launched_server):
    configure, processes, report, _ = launched_server
    client = configure("eof")
    try:
        old = client._ensure_started()
        server, child = processes()
        client._send_json({"method": "exit"})
        assert server.exited(5)
        assert not child.exited()
        deadline = time.monotonic() + 5
        while old.poll() is None:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        report.unlink()
        new = client._ensure_started()
        assert new is not old
        assert child.exited(1)
        replacement = processes()
        assert all(not process.exited() for process in replacement)
        client.close()
        assert all(process.exited(1) for process in replacement)
    finally:
        client.close()


def test_close_wakes_a_request_while_stdin_write_is_stalled(launched_server):
    configure, processes, report, _ = launched_server
    client = configure("eof")
    try:
        client._ensure_started()
        descendants = processes()
        client._send_json({"method": "stop-reading"})
        wait_for_file(report.with_name(report.name + ".ready-to-block"))
        with ThreadPoolExecutor(max_workers=2) as executor:
            request = executor.submit(client.request, "fixture/blocked", {"body": "x" * (8 * 1024 * 1024)})
            try:
                wait_for_file(report.with_name(report.name + ".blocked"))
                assert not request.done()
                closed = executor.submit(client.close)
                with pytest.raises(RuntimeError, match="stopped"):
                    request.result(timeout=1)
                closed.result(timeout=5)
            finally:
                client.close()
        assert all(process.exited(1) for process in descendants)
    finally:
        client.close()


def test_retired_reader_callback_cannot_stop_the_replacement(launched_server):
    configure, processes, report, _ = launched_server
    client = configure("eof")
    entered = threading.Event()
    resume = threading.Event()
    finished = threading.Event()

    def on_event(event):
        if event.method == "fixture/event":
            entered.set()
            assert resume.wait(10)
            client._stop_process()
            finished.set()

    client.on_event = on_event
    try:
        old = client._ensure_started()
        descendants = processes()
        client._send_json({"method": "send-event"})
        assert entered.wait(5)
        client._stop_process()
        assert all(process.exited(1) for process in descendants)
        report.unlink()
        new = client._ensure_started()
        replacement = processes()
        assert new is not old
        resume.set()
        assert finished.wait(5)
        assert client._proc is new
        assert all(not process.exited() for process in replacement)
        client.close()
        assert all(process.exited(1) for process in replacement)
    finally:
        resume.set()
        client.close()


def test_stdout_eof_rejects_reader_restart_while_launcher_is_alive(launched_server):
    configure, processes, report, _ = launched_server
    client = configure("ignore-eof", direct=True)
    callback_finished = threading.Event()
    outcomes = []

    def on_event(event):
        if event.type == "transport_error":
            try:
                outcomes.append(client.request("fixture/check"))
            except RuntimeError as exc:
                outcomes.append(exc)
            finally:
                callback_finished.set()

    client.on_event = on_event
    try:
        old = client._ensure_started()
        descendants = processes()
        client._send_json({"method": "close-output"})
        assert callback_finished.wait(8)
        assert isinstance(outcomes[0], RuntimeError), outcomes
        assert client._proc is old
        assert old.poll() is None
        assert all(not process.exited() for process in descendants)
        report.unlink()
        replacement = client.request("fixture/check")
        assert replacement["pid"] != old.pid
        assert all(process.exited(1) for process in descendants)
        new_descendants = processes()
        client.close()
        assert all(process.exited(1) for process in new_descendants)
    finally:
        client.close()


@pytest.mark.parametrize("owned", [True, False])
def test_close_preserves_shutdown_error_and_cleans_only_owned_home(launched_server, monkeypatch, owned):
    configure, _, _, _ = launched_server
    client = configure("eof")
    client._owns_codex_home_dir = owned
    home = client._codex_home_dir
    proc = client._ensure_started()
    shutdown = proc.shutdown
    shutdown_error = TimeoutError("fixture shutdown timeout")

    def fail_shutdown(readers):
        shutdown(readers)
        raise shutdown_error

    monkeypatch.setattr(proc, "shutdown", fail_shutdown)
    try:
        with pytest.raises(TimeoutError) as exc:
            client.close()
        assert exc.value is shutdown_error
        assert home.exists() is not owned
    finally:
        client.close()


def test_invalid_creation_job_releases_handles_without_starting_launcher(launched_server, monkeypatch):
    import ctypes
    from ctypes import wintypes
    import _winapi

    from codex_windows_process import _api, _PROC_THREAD_ATTRIBUTE_JOB_LIST

    configure, _, report, _ = launched_server
    client = configure("eof")
    update = _api.UpdateProcThreadAttribute
    create_job = _api.CreateJobObjectW
    create_process = _api.CreateProcessW
    fdopen = os.fdopen
    jobs = []
    children = []
    streams = []

    def track_job(*args):
        job = create_job(*args)
        jobs.append(job)
        return job

    def invalidate_job_attribute(attributes, flags, attribute, value, *remaining):
        if attribute == _PROC_THREAD_ATTRIBUTE_JOB_LIST:
            ctypes.cast(value, ctypes.POINTER(wintypes.HANDLE))[0] = -1
        return update(attributes, flags, attribute, value, *remaining)

    def track_process(*args):
        launched = create_process(*args)
        children.append(launched)
        return launched

    def track_stream(*args, **kwargs):
        stream = fdopen(*args, **kwargs)
        streams.append(stream)
        return stream

    monkeypatch.setattr(_api, "CreateJobObjectW", track_job)
    monkeypatch.setattr(_api, "UpdateProcThreadAttribute", invalidate_job_attribute)
    monkeypatch.setattr(_api, "CreateProcessW", track_process)
    monkeypatch.setattr(os, "fdopen", track_stream)
    try:
        with pytest.raises(OSError):
            client._ensure_started()
        assert children == [False]
        assert not report.exists()
        assert len(streams) == 3 and all(stream.closed for stream in streams)
        assert len(jobs) == 1
        with pytest.raises(OSError) as closed:
            _winapi.WaitForSingleObject(jobs[0], 0)
        assert closed.value.winerror == 6  # ERROR_INVALID_HANDLE
    finally:
        client.close()


def test_host_killed_without_close_reaps_job(launched_server, tmp_path):
    configure, processes, _, cleanup = launched_server
    client = configure("ignore-eof")
    cmd = (
        "import sys, time; from pathlib import Path; from codex_client import CodexAppServerClient; "
        "client = CodexAppServerClient(native_home=Path(sys.argv[1]), use_native_config=True); "
        "client._ensure_started(); Path(sys.argv[2]).touch(); time.sleep(60)"
    )
    ready = tmp_path / "host ready"
    python_root = os.path.dirname(os.path.dirname(__file__))
    host = subprocess.Popen([sys._base_executable, "-c", cmd, str(client._codex_home_dir), str(ready)], cwd=python_root)

    def stop_host():
        if host.poll() is None:
            host.kill()
        host.wait(timeout=5)

    cleanup.callback(stop_host)
    wait_for_file(ready)
    descendants = processes()
    assert all(not process.exited() for process in descendants)
    stop_host()
    assert all(process.exited(5) for process in descendants)


def test_host_killed_when_create_process_returns_reaps_launcher(launched_server, tmp_path):
    configure, _, report, cleanup = launched_server
    client = configure("ignore-eof")
    host_source = """
import ctypes
from pathlib import Path
import sys
import time

from codex_client import CodexAppServerClient
from codex_windows_process import _api, _ProcessInfo

create = _api.CreateProcessW
ready = Path(sys.argv[2])

def pause_at_creation(*args):
    result = create(*args)
    if result:
        info = ctypes.cast(args[-1], ctypes.POINTER(_ProcessInfo)).contents
        temporary = ready.with_suffix('.tmp')
        temporary.write_text(str(info.pid))
        temporary.replace(ready)
        time.sleep(60)
    return result

_api.CreateProcessW = pause_at_creation
CodexAppServerClient(native_home=Path(sys.argv[1]), use_native_config=True)._ensure_started()
"""
    ready = tmp_path / "launcher pid"
    python_root = os.path.dirname(os.path.dirname(__file__))
    host = subprocess.Popen([sys._base_executable, "-c", host_source, str(client._codex_home_dir), str(ready)],
                            cwd=python_root)

    def stop_host():
        if host.poll() is None:
            host.kill()
        host.wait(timeout=5)

    cleanup.callback(stop_host)
    wait_for_file(ready)
    launcher = ProcessHandle(int(ready.read_text()))
    cleanup.callback(launcher.cleanup)
    assert not launcher.exited()
    assert not report.exists()  # The intercepted launcher is still suspended.
    stop_host()
    assert launcher.exited(1)
