"""Own one Windows stdio process tree with a non-inheritable Job Object."""

import ctypes
import os
import subprocess
import sys
import threading
import time
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass

if sys.platform == "win32":
    import _winapi
    import msvcrt


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
    ]


class _StartupInfoEx(ctypes.Structure):
    _fields_ = [("startup", _StartupInfo), ("attributes", ctypes.c_void_p)]


class _ProcessInfo(ctypes.Structure):
    _fields_ = [("process", wintypes.HANDLE), ("thread", wintypes.HANDLE),
                ("pid", wintypes.DWORD), ("tid", wintypes.DWORD)]


class _JobBasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JobExtendedLimits(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _JobBasicLimits), ("IoInfo", ctypes.c_ulonglong * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _JobAccounting(ctypes.Structure):
    _fields_ = [("times", ctypes.c_longlong * 4), ("TotalPageFaultCount", wintypes.DWORD),
                ("TotalProcesses", wintypes.DWORD), ("ActiveProcesses", wintypes.DWORD),
                ("TotalTerminatedProcesses", wintypes.DWORD)]


if sys.platform == "win32":
    _api = ctypes.WinDLL("kernel32", use_last_error=True)
    for _name, _result, _args in (
        ("CreateJobObjectW", wintypes.HANDLE, [ctypes.c_void_p, wintypes.LPCWSTR]),
        ("SetInformationJobObject", wintypes.BOOL,
         [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]),
        ("QueryInformationJobObject", wintypes.BOOL,
         [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]),
        ("AssignProcessToJobObject", wintypes.BOOL, [wintypes.HANDLE, wintypes.HANDLE]),
        ("TerminateJobObject", wintypes.BOOL, [wintypes.HANDLE, wintypes.UINT]),
        ("InitializeProcThreadAttributeList", wintypes.BOOL,
         [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)]),
        ("UpdateProcThreadAttribute", wintypes.BOOL,
         [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t,
          ctypes.c_void_p, ctypes.c_void_p]),
        ("DeleteProcThreadAttributeList", None, [ctypes.c_void_p]),
        ("CreateProcessW", wintypes.BOOL,
         [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL,
          wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(_StartupInfoEx),
          ctypes.POINTER(_ProcessInfo)]),
        ("ResumeThread", wintypes.DWORD, [wintypes.HANDLE]),
    ):
        _function = getattr(_api, _name)
        _function.restype, _function.argtypes = _result, _args


_JOB_BASIC_ACCOUNTING = 1
_JOB_EXTENDED_LIMITS = 9
_KILL_ON_JOB_CLOSE = 0x2000
_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x20002
_CREATE_SUSPENDED = 0x4
_CREATE_UNICODE_ENVIRONMENT = 0x400
_EXTENDED_STARTUPINFO_PRESENT = 0x80000
_SHUTDOWN_GRACE_SECONDS = 2
_REAP_TIMEOUT_SECONDS = 2


def _checked(value):
    if not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


def _create_suspended(command, env, child_handles, creationflags, startupinfo, info):
    startup = _StartupInfoEx()
    startup.startup.cb = ctypes.sizeof(startup)
    startup.startup.dwFlags = getattr(startupinfo, "dwFlags", 0) | subprocess.STARTF_USESTDHANDLES
    startup.startup.wShowWindow = getattr(startupinfo, "wShowWindow", 0)
    startup.startup.hStdInput, startup.startup.hStdOutput, startup.startup.hStdError = child_handles
    size = ctypes.c_size_t()
    _api.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    _checked(_api.InitializeProcThreadAttributeList(attributes, 1, 0, ctypes.byref(size)))
    try:
        startup.attributes = ctypes.addressof(attributes)
        handles = (wintypes.HANDLE * 3)(*child_handles)
        _checked(_api.UpdateProcThreadAttribute(attributes, 0, _PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                                handles, ctypes.sizeof(handles), None, None))
        command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
        environment = ctypes.create_unicode_buffer("\0".join(
            f"{key}={env[key]}" for key in sorted(env, key=str.upper)
        ) + "\0")
        flags = creationflags | _CREATE_SUSPENDED | _CREATE_UNICODE_ENVIRONMENT | _EXTENDED_STARTUPINFO_PRESENT
        _checked(_api.CreateProcessW(None, command_line, None, None, True, flags, environment,
                                     None, ctypes.byref(startup), ctypes.byref(info)))
    finally:
        _api.DeleteProcThreadAttributeList(attributes)


def _wait_for_empty_job(job, deadline):
    accounting = _JobAccounting()
    while True:
        _checked(_api.QueryInformationJobObject(job, _JOB_BASIC_ACCOUNTING, ctypes.byref(accounting),
                                                ctypes.sizeof(accounting), None))
        if accounting.ActiveProcesses == 0:
            return True
        delay = min(0.02, deadline - time.monotonic())
        if delay <= 0:
            return False
        time.sleep(delay)


def start_windows_process(command, *, env, creationflags=0, startupinfo=None):
    """Attach the suspended launcher before its first instruction can spawn children."""
    job = _checked(_api.CreateJobObjectW(None, None))
    info = _ProcessInfo()
    assigned = False
    descriptors = set()
    streams = []
    try:
        limits = _JobExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
        _checked(_api.SetInformationJobObject(job, _JOB_EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)))

        child_fds = []
        for mode in ("w", "r", "r"):
            read_fd, write_fd = os.pipe()
            descriptors.update((read_fd, write_fd))
            parent, child = (write_fd, read_fd) if mode == "w" else (read_fd, write_fd)
            stream = os.fdopen(parent, mode, buffering=1, encoding="utf-8", errors="replace")
            descriptors.remove(parent)
            streams.append(stream)
            os.set_inheritable(child, True)
            child_fds.append(child)

        _create_suspended(command, env, [msvcrt.get_osfhandle(fd) for fd in child_fds], creationflags, startupinfo, info)
        for fd in child_fds:
            os.close(fd)
            descriptors.remove(fd)
        _checked(_api.AssignProcessToJobObject(job, info.process))
        assigned = True
        if _api.ResumeThread(info.thread) == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        return WindowsCodexProcess(job, info, *streams)
    except BaseException:
        try:
            if info.process:
                if assigned:
                    _checked(_api.TerminateJobObject(job, 1))
                    if not _wait_for_empty_job(job, time.monotonic() + _REAP_TIMEOUT_SECONDS):
                        raise TimeoutError("Timed out reclaiming the failed Codex app-server job.")
                else:
                    _winapi.TerminateProcess(info.process, 1)
                    if _winapi.WaitForSingleObject(info.process, _REAP_TIMEOUT_SECONDS * 1000) != _winapi.WAIT_OBJECT_0:
                        raise TimeoutError("Timed out reclaiming the suspended Codex app-server launcher.")
        finally:
            if info.process:
                _winapi.CloseHandle(info.process)
            _winapi.CloseHandle(job)
            for stream in streams:
                stream.close()
        raise
    finally:
        if info.thread:
            _winapi.CloseHandle(info.thread)
        for fd in descriptors:
            os.close(fd)


@dataclass
class _Write:
    line: str
    finished: bool = False
    error: OSError | ValueError | None = None


class WindowsCodexProcess:
    def __init__(self, job, info, stdin, stdout, stderr):
        self._job = job
        self._process = info.process
        self.pid = info.pid
        self._exit_code = None
        self.stdin, self.stdout, self.stderr = stdin, stdout, stderr
        self._handle_lock = threading.Lock()
        self._writes = deque()
        self._write_ready = threading.Condition()
        self._writer_error = None
        self._retired = False
        self._writer = threading.Thread(target=self._write_lines, daemon=True, name="codex-stdio-writer")
        self._writer.start()

    def poll(self):
        with self._handle_lock:
            if self._exit_code is None and self._process is not None:
                if _winapi.WaitForSingleObject(self._process, 0) == _winapi.WAIT_OBJECT_0:
                    self._exit_code = _winapi.GetExitCodeProcess(self._process)
            return self._exit_code

    def send(self, line):
        with self._write_ready:
            if self._retired:
                raise BrokenPipeError("Codex app-server stopped.")
            if self._writer_error is not None:
                raise self._writer_error
            write = _Write(line)
            self._writes.append(write)
            self._write_ready.notify_all()
            self._write_ready.wait_for(lambda: write.finished or self._retired or self._writer_error is not None)
            if self._retired:
                raise BrokenPipeError("Codex app-server stopped.")
            if write.error is not None:
                raise write.error
            if not write.finished:
                raise self._writer_error

    def _write_lines(self):
        try:
            with self.stdin:
                while True:
                    with self._write_ready:
                        self._write_ready.wait_for(lambda: self._writes or self._retired)
                        if self._retired:
                            return
                        write = self._writes.popleft()
                    try:
                        self.stdin.write(write.line)
                        self.stdin.flush()
                    except (OSError, ValueError) as exc:
                        with self._write_ready:
                            write.error = self._writer_error = exc
                            self._write_ready.notify_all()
                        return
                    with self._write_ready:
                        write.finished = True
                        self._write_ready.notify_all()
        except (OSError, ValueError) as exc:
            with self._write_ready:
                self._writer_error = exc
                self._write_ready.notify_all()

    def shutdown(self, readers):
        grace_deadline = time.monotonic() + _SHUTDOWN_GRACE_SECONDS
        with self._write_ready:
            self._retired = True
            self._writes.clear()
            self._write_ready.notify_all()
        deadline = grace_deadline
        try:
            if not _wait_for_empty_job(self._job, grace_deadline):
                deadline = time.monotonic() + _REAP_TIMEOUT_SECONDS
                _checked(_api.TerminateJobObject(self._job, 1))
                if not _wait_for_empty_job(self._job, deadline):
                    raise TimeoutError("Timed out reclaiming the Codex app-server job.")
        finally:
            try:
                self.poll()
            finally:
                with self._handle_lock:
                    _winapi.CloseHandle(self._job)
                    self._job = None
                    _winapi.CloseHandle(self._process)
                    self._process = None
            for thread, stream in zip((*readers, self._writer), (self.stdout, self.stderr, self.stdin)):
                if thread is not None and thread is not threading.current_thread() and thread.ident is not None:
                    thread.join(timeout=max(0, deadline - time.monotonic()))
                if thread is None or not thread.is_alive():
                    stream.close()
