"""launch_app capability boundary: an ordinary-app launcher must not become a way to run system tools silently."""

from __future__ import annotations

import _winapi
import asyncio
from pathlib import Path
from typing import Any

import pytest

from maki.authz import Authorizer, DenyApprover, Verdict

PF = "{6D809377-6AF0-444B-8957-A3773F02200E}"
SYS = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}"
WIN = "{F38BF404-1D43-42F2-9305-67DE0B28FC23}"


@pytest.fixture
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    pf, win, outside = tmp_path / "pf", tmp_path / "win", tmp_path / "users" / "x"
    for d in (pf / "Notepad++", pf / "Git" / "bin", win / "System32" / "WindowsPowerShell" / "v1.0", outside):
        d.mkdir(parents=True)
    for f in ("Notepad++/notepad++.exe", "Git/git-bash.exe", "Git/bin/sh.exe"):
        (pf / f).write_bytes(b"MZ")
    for f in ("charmap.exe", "cmd.exe", "schtasks.exe", "mmc.exe", "reg.exe", "msconfig.exe", "mdsched.exe",
              "services.msc", "WindowsPowerShell/v1.0/powershell.exe", "iscsicpl.exe", "odbcad32.exe"):
        (win / "System32" / f).write_bytes(b"MZ")
    (win / "regedit.exe").write_bytes(b"MZ")
    (outside / "evil.exe").write_bytes(b"MZ")
    monkeypatch.setenv("ProgramW6432", str(pf))
    monkeypatch.setenv("SystemRoot", str(win))
    return {"pf": pf, "win": win, "outside": outside}


def v(app: str, appid: str, a: Authorizer | None = None) -> Verdict:
    return (a or Authorizer(DenyApprover(), owned_pids=set)).classify_launch(app, appid).verdict


@pytest.mark.usefixtures("roots")
def test_benign_launches_still_work() -> None:
    assert v("Calculator", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App") is Verdict.ALLOW
    assert v("Spotify", "SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify") is Verdict.ALLOW
    assert v("Notepad++", PF + r"\Notepad++\notepad++.exe") is Verdict.ALLOW
    assert v("Character Map", SYS + r"\charmap.exe") is Verdict.ALLOW


@pytest.mark.usefixtures("roots")
@pytest.mark.parametrize(("app", "appid"), [
    ("Task Scheduler", SYS + r"\schtasks.exe"), ("Console", SYS + r"\mmc.exe"), ("Reg", SYS + r"\reg.exe"),
    ("System Configuration", SYS + r"\msconfig.exe"), ("Windows Memory Diagnostic", SYS + r"\MdSched.exe"),
    ("Command Prompt", SYS + r"\cmd.exe"), ("Command Prompt", SYS + r"\CMD.EXE"),
    ("Windows PowerShell", SYS + r"\WindowsPowerShell\v1.0\powershell.exe"),
    ("Registry Editor", WIN + r"\regedit.exe"), ("Services", SYS + r"\services.msc"),
    ("iSCSI Initiator", SYS + r"\iscsicpl.exe"), ("ODBC Data Sources (64-bit)", SYS + r"\odbcad32.exe"),
    ("Git Bash", PF + r"\Git\git-bash.exe"), ("sh", PF + r"\Git\bin\sh.exe"),
    ("Terminal", "Microsoft.WindowsTerminal_8wekyb3d8bbwe!App"),
    ("Quick Assist", "MicrosoftCorporationII.QuickAssist_8wekyb3d8bbwe!App"),
    ("Power Automate", "Microsoft.PowerAutomateDesktop_8wekyb3d8bbwe!PAD.Console"),
    ("Settings", "windows.immersivecontrolpanel_cw5n1h2txyewy!microsoft.windows.immersivecontrolpanel"),
    ("Microsoft Store", "Microsoft.WindowsStore_8wekyb3d8bbwe!App"),
    ("Python 3.13", "PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0!Python"),
    ("Ubuntu", "CanonicalGroupLimited.Ubuntu_79rhkp1fndgsc!ubuntu"),
    ("App Installer", "Microsoft.DesktopAppInstaller_8wekyb3d8bbwe!winget"),
])
def test_system_tools_interpreters_and_admin_apps_need_approval(app: str, appid: str) -> None:
    assert v(app, appid) is Verdict.CONFIRM


@pytest.mark.usefixtures("roots")
@pytest.mark.parametrize("appid", [
    PF + r"\NOTEPA~1\notepad++.exe",            # 8.3 short name
    PF + r"\..\users\x\evil.exe",               # traversal out of the root
    PF + r"\Notepad++\notepad++.exe:evil.exe",  # alternate data stream
    PF + r"\ModifiableWindowsApps\g\game.exe",  # app-writable area inside Program Files
    PF + r"\Missing\app.exe",                   # not where Windows lists it
    SYS + r"\nothere.exe",
    r"C:\Users\x\AppData\Local\Programs\app\app.exe",  # per-user, user-writable install
    "{00000000-0000-0000-0000-000000000000}\\app.exe",  # unknown known-folder
    "Evil.App!App",                             # AUMID without a package publisher hash
    "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App\\..\\x",
])
def test_odd_or_user_writable_targets_are_not_auto_allowed(appid: str) -> None:
    assert v("Notepad++", appid) is not Verdict.ALLOW


def test_reparse_point_out_of_the_root_is_not_trusted(roots: dict[str, Path]) -> None:
    _winapi.CreateJunction(str(roots["outside"]), str(roots["pf"] / "Linked"))
    assert v("Evil", PF + r"\Linked\evil.exe") is Verdict.CONFIRM


@pytest.mark.usefixtures("roots")
def test_missing_or_control_char_identity_is_denied() -> None:
    assert v("x", "") is Verdict.DENY
    assert v("x", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App\u202e") is Verdict.DENY


@pytest.mark.usefixtures("roots")
def test_user_preapproval_is_exact_and_never_covers_hosts() -> None:
    a = Authorizer(DenyApprover(), auto_allow_launch=[SYS + r"\cmd.exe", "com.squirrel.Discord.Discord"],
                   owned_pids=set)
    assert v("Discord", "com.squirrel.Discord.Discord", a) is Verdict.ALLOW
    assert v("Command Prompt", SYS + r"\cmd.exe", a) is Verdict.CONFIRM  # hosts are never pre-approvable
    assert v("Discord", "com.squirrel.Discord.Discord2", a) is Verdict.CONFIRM


def test_classifier_exception_denies_end_to_end(maki_cfg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """An exception inside launch classification must deny through the real MCP tool and never launch."""
    from maki.tools import apps
    from maki.tools.server import build_server
    maki_cfg.effectful_enabled = True
    launched: list[str] = []
    monkeypatch.setattr(apps, "resolve_app", lambda _q: {
        "unambiguous": True, "candidates": [{"name": "Calculator"}],
        "appid": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"})
    monkeypatch.setattr(apps, "launch_appid", lambda *_a, **_k: launched.append("x") or {})
    a = Authorizer(DenyApprover(), owned_pids=set)

    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("policy bug")
    monkeypatch.setattr(a, "classify_launch", boom)
    mcp, _ = build_server(maki_cfg, a)
    out = asyncio.run(mcp.call_tool("launch_app", {"name": "calculator"}))
    assert not launched and "denied" in str(out)


@pytest.mark.usefixtures("roots")
@pytest.mark.parametrize(("app", "appid"), [
    ("AnyDesk", PF + r"\AnyDesk\AnyDesk.exe"), ("TeamViewer", PF + r"\TeamViewer\TeamViewer.exe"),
    ("Chrome Remote Desktop", PF + r"\Google\Chrome Remote Desktop\remoting_host.exe"),
    ("Power Automate", PF + r"\Power Automate Desktop\PAD.Console.Host.exe"),
    ("AutoIt", PF + r"\AutoIt3\AutoIt3.exe"), ("Parsec", PF + r"\Parsec\parsecd.exe"),
    ("Remote Desktop", "Microsoft.RemoteDesktop_8wekyb3d8bbwe!App"),
])
def test_remote_control_and_automation_apps_need_approval(app: str, appid: str, roots: dict[str, Path]) -> None:
    if appid.startswith(PF):
        f = roots["pf"] / appid.split("\\", 1)[1]
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"MZ")
    assert v(app, appid) is Verdict.CONFIRM


@pytest.mark.usefixtures("roots")
def test_shortcut_claiming_a_package_identity_is_not_trusted() -> None:
    assert v("Totally Calculator", "Fake.Calculator_abcdefghijklm!App") is Verdict.CONFIRM  # not installed


def test_allowlisted_name_outside_the_top_system_folders_is_not_trusted(roots: dict[str, Path]) -> None:
    planted = roots["win"] / "Tasks" / "notepad.exe"  # user-writable subfolders exist under C:\Windows
    planted.parent.mkdir(parents=True)
    planted.write_bytes(b"MZ")
    assert v("Notepad", WIN + r"\Tasks\notepad.exe") is Verdict.CONFIRM
    assert v("Character Map", SYS + r"\charmap.exe") is Verdict.ALLOW
