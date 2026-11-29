from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import time

import pytest


def test_pyinstaller_specs_exclude_zdsr_dlls_from_upx():
    root = Path(__file__).resolve().parents[1]
    for spec_name in ("ZhugeQA_A11y.spec", "zgwd.spec"):
        text = (root / spec_name).read_text(encoding="utf-8")

        assert "'ZDSRAPI.dll'" in text
        assert "'ZDSRAPI_x64.dll'" in text
        assert "upx_exclude=['ZDSRAPI.dll', 'ZDSRAPI_x64.dll']" in text


def test_pyinstaller_specs_do_not_import_unused_pydub():
    root = Path(__file__).resolve().parents[1]
    for spec_name in ("ZhugeQA_A11y.spec", "zgwd.spec"):
        text = (root / spec_name).read_text(encoding="utf-8")

        assert "'pydub'" not in text
        assert '"pydub"' not in text

    requirements = (root / "requirements.txt").read_text(encoding="utf-8")
    assert "pydub" not in requirements.lower()


def test_default_pyinstaller_spec_does_not_bundle_runtime_history():
    root = Path(__file__).resolve().parents[1]
    spec_text = (root / "zgwd.spec").read_text(encoding="utf-8")

    assert "dist/history" not in spec_text
    assert "('dist/history', 'history')" not in spec_text


def test_default_pyinstaller_spec_bundles_chat_title_rules():
    root = Path(__file__).resolve().parents[1]
    for spec_name in ("ZhugeQA_A11y.spec", "zgwd.spec"):
        spec_text = (root / spec_name).read_text(encoding="utf-8")

        assert "('assets/chat_title_rules.json', 'assets')" in spec_text


def test_default_pyinstaller_spec_builds_separate_console_worker_executable():
    root = Path(__file__).resolve().parents[1]
    spec_text = (root / "zgwd.spec").read_text(encoding="utf-8")
    launcher_text = (root / "worker_launcher.py").read_text(encoding="utf-8")

    assert "['worker_launcher.py']" in spec_text
    assert "name='mc_worker'" in spec_text
    assert "console=True" in spec_text
    assert "worker_exe," in spec_text
    assert "from codex_worker_process import main" in launcher_text


def test_package_script_builds_and_validates_before_updating_and_launching_final_package():
    root = Path(__file__).resolve().parents[1]
    script_text = (root / "package_mc.ps1").read_text(encoding="utf-8")

    assert script_text.index('Assert-PackageArtifacts -PackagePath $builtPackage') < script_text.index('Update-PackageOutput -BuiltPackage $builtPackage')
    assert script_text.index('Assert-PackageArtifacts -PackagePath $finalPackage') < script_text.index('Start-Process -FilePath')
    assert "Get-Process" in script_text
    assert script_text.index('Assert-PackageArtifacts -PackagePath $builtPackage') < script_text.index('Close-PackageProcesses -PackagePath $finalPackage')
    assert script_text.index('Close-PackageProcesses -PackagePath $finalPackage') < script_text.index('Update-PackageOutput -BuiltPackage $builtPackage')
    assert ".CloseMainWindow()" in script_text
    assert "Get-ChildItem -LiteralPath $item.FullName -Force" in script_text
    assert "-Recurse" not in script_text
    assert script_text.count("Start-Process -FilePath") == 1
    assert "-WorkingDirectory $finalPackage" in script_text
    assert "-Wait" not in script_text


def make_isolated_package_inputs(tmp_path):
    # Stub the environmental administrator check in a fixture-local copy.
    root = Path(__file__).resolve().parents[1]
    script = tmp_path / "package_mc.ps1"
    text = (root / "package_mc.ps1").read_text(encoding="utf-8")
    guard = 'return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)'
    assert text.count(guard) == 1
    script.write_text(text.replace(guard, 'return $false'), encoding="utf-8-sig")
    nats_source = tmp_path / "tools" / "nats-server" / "nats-server.exe"
    nats_source.parent.mkdir(parents=True)
    nats_source.write_bytes(b"fake-nats-source")
    spec = tmp_path / "fake.spec"
    spec.write_text("fake only", encoding="utf-8")
    return script, spec


@pytest.mark.skipif(os.name != "nt", reason="PowerShell packaging on Windows")
@pytest.mark.parametrize("mode", [
    "success", "build_only", "build_fail", "missing_worker", "empty_worker", "missing_skill", "empty_skill",
    "missing_sound", "empty_sound", "final_missing_sound", "final_empty_sound",
    "bundled_kimi", "linked_kimi", "staged_history_kimi", "staged_codex_home_kimi",
    "update_fail", "final_invalid", "final_bundled_kimi", "start_fail",
    "locked_nats_same", "locked_nats_replace", "locked_nats_delete_only", "locked_nats_blocked",
])
def test_package_script_isolated_fake_build_and_launch_matrix(tmp_path, mode):
    import codex_client

    dist = tmp_path / "dist"
    package = dist / "mc"
    internal = package / "_internal"
    home = internal / ".codex-home"
    home.mkdir(parents=True)
    (home / "rollout.db").write_bytes(b"keep-session")
    (home / "kimi.exe").write_bytes(b"preserved user data")
    bundled_history = internal / "history"
    bundled_history.mkdir()
    (bundled_history / "keep.db").write_bytes(b"keep-old-history")
    (package / "mc.exe").write_bytes(b"old-gui")
    (package / "mc_worker.exe").write_bytes(b"old-worker")
    (package / "user-data.txt").write_bytes(b"keep-local")
    installed_nats = internal / "nats-server" / "nats-server.exe"
    if mode.startswith("locked_nats_"):
        installed_nats.parent.mkdir()
        installed_nats.write_bytes(b"fake-nats-package" if mode == "locked_nats_same" else b"old-nats-package")
    kimi_relative = "_internal/runtimes/kimi/2.5.3/kimi.exe"
    kimi_target = package / kimi_relative
    kimi_target.parent.mkdir(parents=True)
    kimi_target.write_bytes(b"old-kimi")
    history = dist / "history"
    history.mkdir()
    from chat_store import ChatStore
    preserved_store = ChatStore(history / "chat_history.db")
    preserved_store.initialize()
    preserved_store.upsert_chat({"id": "preserved", "title": "User history"})
    feed_before = preserved_store.get_meta("notification_feed_id")
    database_before = (history / "chat_history.db").read_bytes()
    (history / "remote_machine.json").write_bytes(b'identity-and-token')
    nats_data = history / "nats" / "jetstream" / "stream.blk"
    nats_data.parent.mkdir(parents=True)
    nats_data.write_bytes(b'broker-data')
    onedrive = tmp_path / "OneDrive"
    onedrive.mkdir()
    (onedrive / "notes.db").write_bytes(b"outside-notes")
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "SKILL.md"
    sentinel.write_bytes(b"\xef\xbb\xbfglobal-unchanged")
    sentinel.chmod(0o444)
    attributes = sentinel.stat().st_file_attributes
    cache = internal / "old-cache"
    cache.mkdir()
    codex_client._create_directory_link(outside, cache / "remote")
    codex_client._create_directory_link(outside, home / "skills")

    script, spec = make_isolated_package_inputs(tmp_path)
    external_kimi = outside / "kimi.exe"
    external_kimi.write_bytes(b"independent local installation")
    excluded_dirs = [".dev", "tests", "test", "screenshots", "screenshot", "reverse-engineering",
        "reverse_engineering", "apktool", "jadx", "android-reverse", "jetstream", ".git", ".pytest_cache",
        "_bmad-output", ".codex-home", ".codex-home-other", "history"]
    excluded_files = ["new.apk", "new.aab", "app_state.json", "remote_machine.json", "output.log",
        "notes.db", "cache.sqlite", "cache.sqlite3", "chat_history.db", "chat_history.db-wal", "chat_history.db-shm"]
    artifact_paths = [base + name + "/unwanted-build-artifact" for base in ("", "_internal/nested/") for name in excluded_dirs]
    artifact_paths += [base + name for base in ("", "_internal/nested/") for name in excluded_files]
    runtime_paths = ["ZDSRAPI.dll", "ZDSRAPI_x64.dll", "_internal/python311.dll", "_internal/sound/done.wav"]
    builder = tmp_path / "fake-builder.py"
    builder.write_text(
        "import pathlib, subprocess, sys\n"
        "assert sys.argv[1:3] == ['-m', 'PyInstaller']\n"
        f"mode = {mode!r}\n"
        f"fixture = pathlib.Path({str(tmp_path)!r}).resolve()\n"
        "dist = pathlib.Path(sys.argv[sys.argv.index('--distpath') + 1]).resolve()\n"
        "assert fixture in dist.parents and dist.name.startswith('.mc-build-')\n"
        "if mode == 'build_fail': sys.exit(7)\n"
        "package = dist / 'mc'\n"
        "(package / '_internal' / 'assets').mkdir(parents=True)\n"
        "nats = package / '_internal' / 'nats-server' / 'nats-server.exe'\n"
        "nats.parent.mkdir()\n"
        "nats.write_bytes(b'fake-nats-package')\n"
        "(package / 'mc.exe').write_bytes(b'new-gui')\n"
        "if mode != 'missing_worker': (package / 'mc_worker.exe').write_bytes(b'' if mode == 'empty_worker' else b'new-worker')\n"
        "(package / '_internal' / 'assets' / 'chat_title_rules.json').write_text('{}')\n"
        "skill = package / '_internal' / 'assets' / 'codex-skills' / 'mc-browser-open' / 'SKILL.md'\n"
        "skill.parent.mkdir(parents=True)\n"
        "if mode != 'missing_skill': skill.write_bytes(b'' if mode == 'empty_skill' else b'skill')\n"
        "sound = package / '_internal' / 'sound' / 'start mc.wav'\n"
        "sound.parent.mkdir()\n"
        "if mode != 'missing_sound': sound.write_bytes(b'' if mode == 'empty_sound' else b'startup-sound')\n"
        f"kimi = package / {kimi_relative!r}\n"
        "if mode == 'linked_kimi':\n"
        "    kimi.parent.mkdir(parents=True)\n"
        "    subprocess.run(['cmd.exe', '/c', 'mklink', '/J', str(kimi), str(fixture / 'outside')], check=True)\n"
        "elif mode == 'bundled_kimi':\n"
        "    kimi.parent.mkdir(parents=True)\n"
        "    kimi.write_bytes(b'unexpected bundled Kimi')\n"
        f"for relative in {artifact_paths + runtime_paths!r}:\n"
        "    artifact = package / relative\n"
        "    artifact.parent.mkdir(parents=True, exist_ok=True)\n"
        "    artifact.write_bytes(b'fixture-artifact')\n"
        "for name in ['history', '.codex-home']:\n"
        "    folder = package / '_internal' / name\n"
        "    folder.mkdir()\n"
        "    (folder / 'unwanted-build-state').write_bytes(b'do-not-import')\n"
        "    if (name, mode) in [('history', 'staged_history_kimi'), ('.codex-home', 'staged_codex_home_kimi')]:\n"
        "        (folder / 'kimi.exe').write_bytes(b'unexpected staged Kimi')\n",
        encoding="utf-8",
    )
    fake_python = tmp_path / "fake-python.cmd"
    fake_python.write_text(f'@"{sys.executable}" "{builder}" %*\r\n', encoding="utf-8")
    launches = tmp_path / "launches.jsonl"
    wrapper = tmp_path / "run.ps1"
    def quote(value):
        return "'" + str(value).replace("'", "''") + "'"
    lock_nats = ""
    unlock_nats = ""
    if mode.startswith("locked_nats_"):
        share = "[IO.FileShare]::Read"
        if mode == "locked_nats_replace":
            share += " -bor [IO.FileShare]::Delete"
        elif mode == "locked_nats_delete_only":
            share = "[IO.FileShare]::Delete"
        lock_nats = f"$lock = [IO.File]::Open({quote(installed_nats)}, 'Open', 'Read', ({share}))\ntry {{\n"
        unlock_nats = "} finally { $lock.Dispose() }\n"
    damage_final_sound = {
        "final_missing_sound": "[IO.File]::Delete($Destination)",
        "final_empty_sound": "[IO.File]::WriteAllBytes($Destination, [byte[]]@())",
    }.get(mode)
    flags = {"build_only": " -BuildOnly", "locked_nats_blocked": " -ShowErrorDialog"}.get(mode, "")
    wrapper.write_text(
        "function Get-Process { param($Name, $ErrorAction) }\n"
        "function Start-Process { param($FilePath, $WorkingDirectory, $ErrorAction)\n"
        + ("throw 'fake launch failure'\n" if mode == "start_fail" else
           f"@{{file=$FilePath; cwd=$WorkingDirectory}} | ConvertTo-Json -Compress | Add-Content -LiteralPath {quote(launches)}\n")
        + "}\n"
        + ("function Copy-Item { param($LiteralPath, $Destination, [switch]$Force)\n"
           "if ($Destination.EndsWith('mc.exe')) { throw 'fake update failure' }\n"
           "Microsoft.PowerShell.Management\\Copy-Item @PSBoundParameters\n}\n" if mode == "update_fail" else "")
        + ("function Copy-Item { param($LiteralPath, $Destination, [switch]$Force)\n"
           "Microsoft.PowerShell.Management\\Copy-Item @PSBoundParameters\n"
           "if ($Destination.EndsWith('mc_worker.exe')) { [IO.File]::WriteAllBytes($Destination, [byte[]]@()) }\n}\n"
           if mode == "final_invalid" else "")
        + ("function Copy-Item { param($LiteralPath, $Destination, [switch]$Force)\n"
           "Microsoft.PowerShell.Management\\Copy-Item @PSBoundParameters\n"
           "if ($Destination.EndsWith('mc_worker.exe')) { [IO.File]::WriteAllText((Join-Path (Split-Path $Destination -Parent) 'kimi.exe'), 'unexpected final Kimi') }\n}\n"
           if mode == "final_bundled_kimi" else "")
        + ("function Copy-Item { param($LiteralPath, $Destination, [switch]$Force)\n"
           "Microsoft.PowerShell.Management\\Copy-Item @PSBoundParameters\n"
           f"if ($Destination.EndsWith('start mc.wav')) {{ {damage_final_sound} }}\n}}\n"
           if damage_final_sound else "")
        + lock_nats
        + f"& {quote(script)} -DistPath {quote(dist)} -WorkPath {quote(tmp_path / 'work')} -SpecPath {quote(spec)} -PythonExe {quote(fake_python)}{flags}\n"
        + "$packageCode = $LASTEXITCODE\n"
        + unlock_nats
        + "exit $packageCode\n",
        encoding="utf-8-sig",
    )
    result = subprocess.run(
        [shutil.which("powershell.exe"), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)],
        capture_output=True, text=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
        env={**os.environ, "KIMI_BIN": str(external_kimi), "KIMI_CODE_NO_AUTO_UPDATE": "0"},
    )
    launch_modes = {"success", "locked_nats_same", "locked_nats_replace", "locked_nats_delete_only"}
    success_modes = launch_modes | {"build_only"}
    assert result.returncode == (0 if mode in success_modes else 1), result.stdout + result.stderr
    launch_rows = [json.loads(line) for line in launches.read_text(encoding="utf-8-sig").splitlines()] if launches.exists() else []
    assert launch_rows == ([{"file": str(package / "mc.exe"), "cwd": str(package)}] if mode in launch_modes else [])
    assert (home / "rollout.db").read_bytes() == b"keep-session"
    assert (home / "kimi.exe").read_bytes() == b"preserved user data"
    assert (home / "skills" / "SKILL.md").read_bytes() == b"\xef\xbb\xbfglobal-unchanged"
    assert (bundled_history / "keep.db").read_bytes() == b"keep-old-history"
    assert (history / "chat_history.db").read_bytes() == database_before
    assert ChatStore(history / "chat_history.db").get_meta("notification_feed_id") == feed_before
    assert ChatStore(history / "chat_history.db").load_chat("preserved")["title"] == "User history"
    assert (history / "remote_machine.json").read_bytes() == b'identity-and-token'
    assert nats_data.read_bytes() == b'broker-data'
    assert (onedrive / "notes.db").read_bytes() == b"outside-notes"
    assert (package / "user-data.txt").read_bytes() == b"keep-local"
    assert sentinel.read_bytes() == b"\xef\xbb\xbfglobal-unchanged"
    assert sentinel.stat().st_file_attributes == attributes
    assert not list((tmp_path / "work").glob(".mc-build-*"))
    assert not (home / "unwanted-build-state").exists()
    if mode in {"build_fail", "missing_worker", "empty_worker", "missing_skill", "empty_skill",
                "missing_sound", "empty_sound",
                "bundled_kimi", "linked_kimi", "staged_history_kimi", "staged_codex_home_kimi", "locked_nats_blocked"}:
        assert (package / "mc.exe").read_bytes() == b"old-gui"
        assert (package / "mc_worker.exe").read_bytes() == b"old-worker"
        assert kimi_target.read_bytes() == b"old-kimi"
        assert cache.exists()
    if mode in {"missing_sound", "empty_sound", "final_missing_sound", "final_empty_sound"}:
        assert "Required package artifact missing or invalid" in result.stderr
        # PowerShell's error formatter can wrap long paths.
        assert "startmc.wav" in "".join(result.stderr.split())
    assert external_kimi.read_bytes() == b"independent local installation"
    if mode in {"bundled_kimi", "final_bundled_kimi", "staged_history_kimi", "staged_codex_home_kimi"}:
        assert "bundled Kimi CLI" in result.stderr, result.stderr
    if mode == "linked_kimi":
        assert "bundled Kimi CLI" in result.stderr, result.stderr
    if mode == "locked_nats_blocked":
        assert installed_nats.read_bytes() == b"old-nats-package"
        failure_log = tmp_path / "work" / "package-occupancy-error.log"
        assert "Could not replace the installed NATS binary" in failure_log.read_text(encoding="utf-8-sig")
    if mode in success_modes:
        assert (package / "mc.exe").read_bytes() == b"new-gui"
        assert (package / "mc_worker.exe").read_bytes() == b"new-worker"
        assert installed_nats.read_bytes() == b"fake-nats-package"
        assert (internal / "sound" / "start mc.wav").read_bytes() == b"startup-sound"
        assert not cache.exists()
        for base in ("", "_internal/nested/"):
            for name in excluded_dirs + excluded_files:
                assert not (package / base / name).exists(), base + name
        for relative in runtime_paths:
            assert (package / relative).read_bytes() == b"fixture-artifact"
        assert set(package.rglob("kimi.exe")) == {home / "kimi.exe"}


@pytest.mark.skipif(os.name != "nt", reason="PowerShell packaging on Windows")
@pytest.mark.parametrize("shared_resource", ["work", "dist"])
def test_package_script_rejects_parallel_builds_sharing_a_resource(tmp_path, shared_resource):
    script, spec = make_isolated_package_inputs(tmp_path)
    builder = tmp_path / "fake-builder.py"
    builder.write_text(
        "import os, pathlib, sys, time\n"
        f"fixture = pathlib.Path({str(tmp_path)!r})\n"
        "invocation = os.environ['MC_TEST_PACKAGE_INVOCATION']\n"
        "(fixture / invocation).touch()\n"
        "if invocation == 'first':\n"
        "    deadline = time.monotonic() + 30\n"
        "    while not (fixture / 'release').exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.05)\n"
        "sys.exit(7)\n",
        encoding="utf-8",
    )
    fake_python = tmp_path / "fake-python.cmd"
    fake_python.write_text(f'@"{sys.executable}" "{builder}" %*\r\n', encoding="utf-8")
    command = [shutil.which("powershell.exe"), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
               "-File", str(script), "-SpecPath", str(spec), "-PythonExe", str(fake_python), "-BuildOnly"]
    first_command = command + ["-WorkPath", str(tmp_path / "work"), "-DistPath", str(tmp_path / "dist")]
    second_work = "work" if shared_resource == "work" else "second-work"
    second_dist = "dist" if shared_resource == "dist" else "second-dist"
    second_command = command + ["-WorkPath", str(tmp_path / second_work), "-DistPath", str(tmp_path / second_dist)]
    options = {"text": True, "creationflags": subprocess.CREATE_NO_WINDOW}
    first = subprocess.Popen(first_command, env={**os.environ, "MC_TEST_PACKAGE_INVOCATION": "first"},
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
    try:
        deadline = time.monotonic() + 10
        while not (tmp_path / "first").exists() and first.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (tmp_path / "first").exists(), "First invocation did not enter the fake builder"
        second = subprocess.run(second_command, env={**os.environ, "MC_TEST_PACKAGE_INVOCATION": "second"},
                                capture_output=True, timeout=10, **options)
        assert first.poll() is None
    finally:
        (tmp_path / "release").touch()
        first_out, first_err = first.communicate(timeout=10)

    assert first.returncode == 1, first_out + first_err
    assert "PyInstaller failed with exit code 7" in first_err
    assert second.returncode == 1, second.stdout + second.stderr
    assert not (tmp_path / "second").exists()
    assert "Another MC packaging instance is using" in second.stderr
    retry = subprocess.run(second_command, env={**os.environ, "MC_TEST_PACKAGE_INVOCATION": "retry"},
                           capture_output=True, timeout=10, **options)
    assert retry.returncode == 1, retry.stdout + retry.stderr
    assert (tmp_path / "retry").exists()
    assert "PyInstaller failed with exit code 7" in retry.stderr


def test_default_spec_has_no_kimi_binary_dependency():
    spec = (Path(__file__).resolve().parents[1] / "zgwd.spec").read_text(encoding="utf-8")
    assert "kimi_runtime" not in spec
    assert "kimi.exe" not in spec


def test_pyinstaller_specs_bundle_websocket_client_for_kimi_server_client():
    """kimi_server_client imports websocket-client lazily; keep it in hiddenimports."""
    root = Path(__file__).resolve().parents[1]
    for spec_name in ("ZhugeQA_A11y.spec", "zgwd.spec"):
        text = (root / spec_name).read_text(encoding="utf-8")

        assert "'websocket'" in text, f"{spec_name} must include the websocket hiddenimport"


def test_main_imports_kimi_server_client_module():
    root = Path(__file__).resolve().parents[1]
    main_text = (root / "main.py").read_text(encoding="utf-8")

    assert "from kimi_server_client import" in main_text
    import threading
    from types import SimpleNamespace

    import main
    from kimi_server_client import KimiServerClient

    owner = SimpleNamespace(
        _kimi_client_lock=threading.Lock(),
        _kimi_client=None,
        _on_kimi_client_message=lambda _message: None,
        _on_kimi_client_exit=lambda _code: None,
    )
    client = main.ChatFrame._ensure_kimi_client(owner)
    try:
        assert isinstance(client, KimiServerClient)
        assert client.on_message is owner._on_kimi_client_message
        assert client.on_exit is owner._on_kimi_client_exit
        assert main.ChatFrame._ensure_kimi_client(owner) is client
    finally:
        client.close()


def test_package_collected_inputs_exclude_development_and_user_data(tmp_path):
    from package_inputs import filter_package_toc
    required = ["ZDSRAPI.dll", "ZDSRAPI_x64.dll", "nats-server/nats-server.exe",
                "assets/chat_title_rules.json", "assets/codex-skills/mc-browser-open/SKILL.md",
                "sound/done.wav", "python311.dll", "wx/msw/core.pyd"]
    excluded = ["new.apk", "screenshots/screen.png", "tests/fixture.json",
                "reverse-engineering/decompiled.txt", "jadx/sources/Main.java",
                "history/chat_history.db", ".codex-home/session.json", ".dev/run/out.txt"]
    entries = []
    for name in required + excluded:
        source = tmp_path / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"fixture")
        entries.append((name, str(source), "DATA"))
    assert [entry[0] for entry in filter_package_toc(entries)] == required
    spec = (Path(__file__).resolve().parents[1] / "zgwd.spec").read_text(encoding="utf-8")
    assert "a.datas = filter_package_toc(a.datas)" in spec
    assert "b.datas = filter_package_toc(b.datas)" in spec


@pytest.mark.parametrize("ancestor", ["test", "tests"])
def test_package_source_filter_uses_collection_relative_boundary(tmp_path, monkeypatch, ancestor):
    import package_inputs
    collection = tmp_path / ancestor / "mc"
    monkeypatch.setattr(package_inputs, "__file__", str(collection / "package_inputs.py"))
    required = [("python311.dll", str(collection / ".venv/Lib/python311.dll"), "BINARY"),
                ("assets/chat_title_rules.json", str(collection / "assets/chat_title_rules.json"), "DATA"),
                ("wx/core.pyd", str(tmp_path / ancestor / "external-python/wx/core.pyd"), "BINARY")]
    test_artifacts = [("assets/renamed-fixture.json", str(collection / "tests/fixture.json"), "DATA"),
                      ("assets/other-fixture.json", str(collection / "test/fixture.json"), "DATA")]
    assert package_inputs.filter_package_toc(required + test_artifacts) == required
