"""Per-action authorization for effectful desktop operations, plus Maki's user-confirmation channel.

The model plans; it never authorizes. Safety is decided from WHAT is targeted (process identity, window,
element, operation) and whether the user approved THAT exact operation, never from how a control is
labelled. Unknown effect is not low risk: outside dedicated test applications every UI action needs an
explicit, single-use user approval that is bound to the target and expires.

The approval channel is owned by this process. Nothing the model sends can create, carry or replay an
approval: there is no token in the tool interface, and the dialog belongs to the maki-tools process,
which the UI tools refuse to act on.
"""

from __future__ import annotations

import ctypes
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol

import psutil

UI_ACTIONS = frozenset({"invoke", "toggle", "select", "expand", "collapse", "set_text", "scroll_into_view",
                        # window_input (maki.tools.desktop_input): direct input to one window
                        "click", "double_click", "right_click", "scroll", "keys", "type", "close"})

# Dedicated test applications where low-risk UI actions run without a prompt, identified by Windows package
# family name (publisher-hash bound, assigned by the OS to the process), never by a path glob, title or label.
# The process image must also live under %ProgramFiles%\WindowsApps (TrustedInstaller-owned, not user-writable),
# which rules out developer-mode loose registrations from arbitrary folders.
DEFAULT_AUTO_ALLOW_APPS: tuple[str, ...] = ("Microsoft.WindowsCalculator_8wekyb3d8bbwe",)
_WINDOWSAPPS = (Path(os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles") or r"C:\Program Files")
                / "WindowsApps")

# Launch targets auto-allowed (see classify_launch): packaged apps outside sensitive families, desktop apps under
# the admin-only Program Files roots that are not command hosts, and a fixed set of Windows viewer utilities.
# Anything else (per-user installs, user-writable Start Menu shortcuts, Windows admin tools) asks per launch.
_CONTROL_CHARS = re.compile("[\x00-\x1f\x7f\u2028\u2029\u200e\u200f\u202a-\u202e\u2066-\u2069]")

# Defense in depth only (NOT the primary control): even inside an auto-allowed test app, a control whose
# label suggests an irreversible effect is escalated to a user confirmation.
_RISKY_LABEL = re.compile(
    r"\b(delete|remove|erase|format|uninstall|send|submit|post|publish|buy|purchase|pay|checkout|order|"
    r"transfer|sign out|log out|shut ?down|restart|reset|discard|overwrite|install|don'?t save|do not save|"
    r"empty (?:the )?(?:recycle bin|trash)|factory|wipe)\b", re.IGNORECASE)


# apps where typed text or Enter can run commands (Explorer's address bar, IDE terminals)
_COMMAND_SURFACE = re.compile(r"(^|[\\/])(explorer|code|code - insiders|cursor|windsurf|devenv|idea64|pycharm64|"
                              r"webstorm64|rider64|clion64|zed|sublime_text|notepad\+\+)\.exe$", re.IGNORECASE)
_DELETE_KEY = re.compile(r"(^|[\s+,])(del|delete|ctrl\+d|control\+d)\b", re.IGNORECASE)
_CONFIRM_KEY = re.compile(r"(^|[\s+,])(enter|return|y|n|alt\+[yn])\b", re.IGNORECASE)
RAW_INPUT_ACTIONS = frozenset({"click", "double_click", "right_click", "keys", "type"})


def _raw_input_risk(t: UiTarget) -> str:
    """Why a window_input click/keys/type is not routine ("" = routine). The label is what the OS reports at the
    point or the focus; an unknown one is never assumed harmless (icon-only Send/trash buttons have no name)."""
    if t.action not in RAW_INPUT_ACTIONS:
        return ""
    if t.action in ("keys", "type") and _COMMAND_SURFACE.search(t.exe):
        return "keys or text in this app can run commands (address bar / terminal)"
    if t.action == "type" and ("\n" in t.text or "\r" in t.text):
        return "typed text with a line break presses Enter (may send or run)"
    if t.action == "keys" and _DELETE_KEY.search(t.text):
        return "a delete key"
    if t.automation_id == "#dialog" and (t.action != "keys" or _CONFIRM_KEY.search(t.text)):
        return "input to a dialog answers it (it may discard work or confirm a delete)"
    if t.action in ("click", "double_click", "right_click") and not t.element_name.strip():
        return "the control at that point has no name, so its effect is unknown"
    if t.action == "keys" and _CONFIRM_KEY.search(t.text) and not t.element_name.strip():
        return "Enter into an unnamed focused control may submit"
    return ""


def risky_label(text: str) -> bool:
    """A visible label that suggests an irreversible effect (delete, send, buy, discard...)."""
    return bool(_RISKY_LABEL.search(text or ""))


# Windows' own settings/administration surfaces: a click there can change the system, so it always asks.
_SYSTEM_UI = re.compile(r"(^|[\\/])(systemsettings|mmc|regedit|control|taskmgr|msconfig|services|devmgmt|"
                        r"compmgmt|diskmgmt|gpedit|secpol|useraccountcontrolsettings|optionalfeatures)(\.exe)?$",
                        re.IGNORECASE)
# Enter in a message/compose field sends it
_ENTER = re.compile(r"(^|[\s+,])(enter|return)\b", re.IGNORECASE)
_SEND_FIELD = re.compile(r"\b(message|reply|comment|chat|compose|post|tweet|e-?mail|mail|dm)\b", re.IGNORECASE)

# Launch targets that act on the system by merely starting (installers / uninstallers).
_INSTALLER_TARGET = re.compile(
    r"(^|[\\/])(unins\w*|uninstall\w*|setup\w*|install\w*)\.exe$|\.msi$|msiexec", re.IGNORECASE)

# Capability classes for `launch_app` (an ordinary-app launcher, never a command runner). Defense in depth on
# top of the root rules below: wherever they are installed, these programs execute commands or scripts,
# change system configuration, or start code indirectly, so launching one always needs the user's approval.
_COMMAND_HOST = re.compile(
    r"(^|[\\/!])(cmd|command|powershell|pwsh|powershell_ise|wt|windowsterminal|openconsole|conhost|wsl|wslg|"
    r"bash|sh|zsh|mintty|git-bash|git-cmd|wscript|cscript|mshta|rundll32|regsvr32|certutil|bitsadmin|msbuild|"
    r"installutil|regasm|regsvcs|python\w*|py|pyw|node|deno|bun|java|javaw|ruby|perl|php|lua|autohotkey\w*|"
    r"regedit|regedt32|reg|schtasks|at|sc|mmc|control|msdt|hh|cmstp|forfiles|wmic|netsh|bcdedit|diskpart|"
    r"takeown|icacls|cacls|vssadmin|wevtutil|pnputil|dism|sfc|shutdown|runas|msiexec|msconfig|mdsched|"
    r"recoverydrive|systemreset|psr|quickassist|msra|mstsc|ftp|tftp|ssh|scp|sftp|curl|wget|winget|"
    r"teamviewer\w*|anydesk|rustdesk|parsecd?|vncviewer|winvnc\w*|tvnserver|remoting_\w+|splashtop\w*|"
    r"srstreamer|pad\.console\.host|autoit3\w*|ammyy\w*|screenconnect\w*|logmein\w*|"
    r"chromeremotedesktop\w*|remotedesktop\w*)(\.exe)?$"
    r"|microsoft\.windowsterminal|microsoft\.powershell", re.IGNORECASE)

# Packaged apps (AUMID "Family_hash!App") are publisher-signed installs and launch without a prompt, except
# families whose purpose is executing code, remote control, automation or changing system settings.
_SENSITIVE_PACKAGES = re.compile(
    r"^(microsoft\.windowsterminal|microsoft\.powershell|microsoftcorporationii\.quickassist|"
    r"microsoft\.powerautomatedesktop|microsoft\.windows\.devhome|windows\.immersivecontrolpanel|"
    r"microsoft\.sechealthui|microsoftwindows\.client\.cbs|microsoft\.windowsstore|"
    r"microsoft\.desktopappinstaller|microsoft\.wsl|microsoftcorporationii\.windowssubsystemforlinux|"
    r"pythonsoftwarefoundation\.|canonicalgroup|thedebianproject|46932suse|kalilinux|"
    r"microsoft\.remotedesktop|microsoft\.windowsapp_|microsoft\.windows365|microsoftcorporationii\.windows365|"
    r"\w*\.?(ubuntu|debian|opensuse|fedora|archlinux|alpine))", re.IGNORECASE)
_AUMID = re.compile(r"^[A-Za-z0-9.\-]+_[a-z0-9]{13}![A-Za-z0-9.\-_]+$")

# Windows ships administration consoles next to harmless utilities, so under the System / Windows roots only
# this exact set of viewer / accessibility programs launches without a prompt; everything else there asks.
_SYSTEM_ROOT_ALLOW = frozenset({"charmap.exe", "magnify.exe", "osk.exe", "narrator.exe", "livecaptions.exe",
                                "msinfo32.exe", "notepad.exe", "mspaint.exe", "snippingtool.exe"})
_KNOWN_FOLDERS = {  # AppID known-folder prefix -> (env var, fallback, auto-allow everything not a host?)
    "{6d809377-6af0-444b-8957-a3773f02200e}": ("ProgramW6432", r"C:\Program Files", True),
    "{7c5a40ef-a0fb-4bfc-874a-c0f2e0b9fa8e}": ("ProgramFiles(x86)", r"C:\Program Files (x86)", True),
    "{f38bf404-1d43-42f2-9305-67de0b28fc23}": ("SystemRoot", r"C:\Windows", False),
    "{1ac14e77-02e7-4e5d-b744-2eb1ae5198b7}": ("SystemRoot", r"C:\Windows", False),  # + System32
}
# A Start-menu entry that is not a path (AutoGenerated / app-set AppIDs) hides its real target: "Git CMD",
# "Node.js command prompt", "Computer Management" are shortcuts to shells/consoles. Routine only when every
# shortcut of that name points at a plain .exe that is no host/installer/admin tool and runs no script.
_SCRIPT_ARGS = re.compile(r"\.(bat|cmd|ps1|psm1|vbs|vbe|js|jse|wsf|wsh|msc|py|pyw|reg|hta|lnk|msi|cpl|exe|com|scr|"
                          r"pif|url|appref-ms|application|jar|settingcontent-ms|diagcab|msix|appx)\b|shell:|::\{"
                          r"|ms-settings:|(^|\s)(--?|/)(c|k|command|file|f|enc\w*|ec|e|exec\w*)\b", re.IGNORECASE)
_PLAIN_ENTRY = re.compile(r"^([a-z]:\\[^\x00-\x1f]+\.exe|https?://\S+|steam://rungameid/\d+|battlenet://game/\w+"
                          r"|microsoft\.windows\.explorer)$",
                          re.IGNORECASE)


def _benign_shortcut(target: str, args: str) -> bool:
    t = os.path.expandvars(target.strip()).lower()
    if not re.match(r"^[a-z]:\\", t) or not t.endswith(".exe"):  # no UNC / \?\ / unexpanded forms
        return False
    windir = Path(os.path.realpath(os.environ.get("WINDIR") or r"C:\Windows"))
    try:
        in_windir = Path(os.path.realpath(t)).is_relative_to(windir)
    except (OSError, ValueError):
        return False
    name = os.path.basename(t)
    # Squirrel apps (Discord, Slack): "--processStart X.exe" starts a bare exe name from their own app folder
    args = re.sub(r'(^|\s)--processStart\s+(?:"[\w .-]+\.exe"|[\w.-]+\.exe)(?=\s|$)', " ", args or "")
    return (not _COMMAND_HOST.search(t) and not _INSTALLER_TARGET.search(t) and not _SYSTEM_UI.search(t)
            and not _SCRIPT_ARGS.search(args or "")
            and (not in_windir or name in _SYSTEM_ROOT_ALLOW
                 or (name == "explorer.exe" and not (args or "").strip())))  # explorer + args opens anything


_SUSPICIOUS_PATH = re.compile(r"~\d|\.\.|:|[\x00-\x1f]|^[\\/]|[\\/]{2}|^modifiablewindowsapps[\\/]")

APPROVAL_TIMEOUT_S = 60.0


class Verdict(StrEnum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"


@dataclass(frozen=True)
class UiTarget:
    """Identity of one intended UI operation, captured from the OS (never from model-supplied text)."""

    hwnd: int
    pid: int
    exe: str  # full executable path, lower-cased
    package: str  # package family name of the element-owning process ("" if unpackaged)
    window_title: str
    element_name: str
    element_type: str
    automation_id: str
    rid: tuple[int, ...]
    action: str
    text: str = ""  # set_text: the exact text; toggle: the wanted state

    def binding(self) -> tuple[object, ...]:
        """Fields an approval is bound to. A change in any of them invalidates the approval."""
        return (self.hwnd, self.pid, self.exe, self.package, self.rid, self.element_name, self.element_type,
                self.action, self.text)


@dataclass(frozen=True)
class AuthDecision:
    verdict: Verdict
    reason: str
    # a CONFIRM for an ordinary, reversible action on the user's own desktop (a click, typing, scrolling, focusing
    # or opening an app, a page in their browser). In personal mode ([authz] personal, the default) it runs without
    # a dialog; deleting, sending, buying, system settings and running code are never routine (docs/APPROVALS.md).
    routine: bool = False


@dataclass
class ApprovalRequest:
    summary: str  # what the user sees
    binding: tuple[object, ...]
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    created: float = field(default_factory=time.monotonic)
    expires_s: float = APPROVAL_TIMEOUT_S


class Approver(Protocol):
    def ask(self, req: ApprovalRequest) -> bool: ...


class DenyApprover:
    """No confirmation channel available (headless, tests): every confirmation is a denial."""

    def ask(self, req: ApprovalRequest) -> bool:
        del req
        return False


class DialogApprover:
    """Native, system-modal Windows dialog owned by the maki-tools process.

    Default button is "No"; closing, timing out or any error denies. The dialog runs in this process, and
    maki_owned_pids() always contains this process, so Maki's own UI tools cannot press it.
    """

    MB_YESNO, MB_ICONWARNING, MB_DEFBUTTON2, MB_TOPMOST = 0x4, 0x30, 0x100, 0x40000
    IDYES = 6
    TITLE = "Maki - approve this action?"

    def __init__(self, timeout_s: float = APPROVAL_TIMEOUT_S, mirror: Path | None = None) -> None:
        self.timeout_s = timeout_s
        self._lock = threading.Lock()  # one prompt at a time
        # mirror: a DISPLAY-ONLY copy of the open prompt for Maki's app window (<home>/run/approval-pending.json).
        # Nothing reads it back as an answer: the dialog's own button is the only way to approve.
        self.mirror = mirror

    def _show(self, req: ApprovalRequest, outcome: str | None = None) -> None:
        if self.mirror is None:
            return
        import json
        try:
            self.mirror.parent.mkdir(parents=True, exist_ok=True)
            if outcome is None:
                rec = {"id": req.id, "summary": req.summary, "expires_at": time.time() + self.timeout_s}
                self.mirror.write_text(json.dumps(rec), encoding="utf-8")
            else:
                self.mirror.unlink(missing_ok=True)
                last = self.mirror.with_name("approval-last.json")
                last.write_text(json.dumps({"id": req.id, "outcome": outcome, "at": time.time()}), encoding="utf-8")
        except OSError:
            pass  # display only: the dialog itself is unaffected

    def ask(self, req: ApprovalRequest) -> bool:
        if sys.platform != "win32":
            return False
        with self._lock:
            self._show(req)
            ok = False
            try:
                ok = self._dialog(req)
                return ok
            finally:
                self._show(req, "approved" if ok else "denied")

    def _dialog(self, req: ApprovalRequest) -> bool:
        text = (f"{req.summary}\n\nApprove this one action? (request {req.id}; expires in "
                f"{int(self.timeout_s)} s)\nNames shown come from the application and may be misleading.")
        # Topmost so it is seen, but NOT foreground/system-modal: it must not take keyboard focus, or a user still
        # typing elsewhere could answer it with a stray "y". Approval needs a deliberate click.
        flags = self.MB_YESNO | self.MB_ICONWARNING | self.MB_DEFBUTTON2 | self.MB_TOPMOST
        try:  # the caller (ask) holds self._lock: one prompt at a time
            fn = ctypes.windll.user32.MessageBoxTimeoutW  # stable user32 export; returns 32000 on timeout
            fn.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint,
                           ctypes.c_ushort, ctypes.c_uint]
            rc = fn(None, text, self.TITLE, flags, 0, int(self.timeout_s * 1000))
        except Exception:  # noqa: BLE001 — any failure of the channel denies
            return False
        return rc == self.IDYES


def maki_owned_pids() -> set[int]:
    """This process and its ancestors (the Hermes session hosting it, its terminal).

    Maki never drives its own UI, so the model cannot approve its own requests or steer its host.
    """
    # deliberately not caught: if ancestry cannot be read, classify_ui raises and the action is denied
    return {os.getpid(), *(p.pid for p in psutil.Process().parents())}


def process_package_family(pid: int) -> str:
    """Windows package family name of a process (OS-assigned package identity); "" when unpackaged/unknown."""
    if sys.platform != "win32" or pid <= 0:
        return ""
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.GetPackageFamilyName.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_wchar_p]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        n = ctypes.c_uint32(0)
        if k32.GetPackageFamilyName(h, ctypes.byref(n), None) != 122:  # ERROR_INSUFFICIENT_BUFFER, else no package
            return ""
        buf = ctypes.create_unicode_buffer(n.value)
        return buf.value if k32.GetPackageFamilyName(h, ctypes.byref(n), buf) == 0 else ""
    finally:
        k32.CloseHandle(h)


def package_installed(family: str) -> bool:
    """Is a package with this family name installed (OS package registry, not a shortcut's claim)?"""
    if sys.platform != "win32" or not family:
        return False
    k32 = ctypes.windll.kernel32
    count, buf_len = ctypes.c_uint32(0), ctypes.c_uint32(0)
    rc = k32.GetPackagesByPackageFamily(ctypes.c_wchar_p(family), ctypes.byref(count), None,
                                        ctypes.byref(buf_len), None)
    return rc in (0, 122) and count.value > 0  # ERROR_SUCCESS / ERROR_INSUFFICIENT_BUFFER with packages


def under_windowsapps(exe: str) -> bool:
    try:
        return Path(os.path.realpath(exe)).is_relative_to(Path(os.path.realpath(_WINDOWSAPPS)))
    except (OSError, ValueError):
        return False


def process_exe(pid: int) -> str:
    try:
        return (psutil.Process(pid).exe() or "").lower()
    except psutil.Error:
        return ""


class Authorizer:
    def __init__(self, approver: Approver, auto_allow_apps: Sequence[str] = DEFAULT_AUTO_ALLOW_APPS,
                 protected_processes: Sequence[str] = (), auto_allow_launch: Sequence[str] = (),
                 owned_pids: Callable[[], set[int]] = maki_owned_pids,
                 approval_timeout_s: float = APPROVAL_TIMEOUT_S, personal: bool = False) -> None:
        self.approver = approver
        self.personal = personal  # personal-agent mode: routine CONFIRMs run without a dialog (see authorize)
        self.approval_timeout_s = approval_timeout_s
        self.auto_allow = {p.lower() for p in auto_allow_apps}  # package family names
        self.auto_allow_launch = {a.lower() for a in auto_allow_launch}  # exact AppIDs the user opted in
        self.protected = {p.lower() for p in protected_processes}
        self._owned_pids = owned_pids

    # ------------------------------------------------------------- classification
    def classify_ui(self, t: UiTarget) -> AuthDecision:
        if t.action not in UI_ACTIONS:
            return AuthDecision(Verdict.DENY, f"unsupported UI operation {t.action!r}")
        if not t.exe or t.pid <= 0:
            return AuthDecision(Verdict.DENY, "target process identity unknown")
        if t.pid in self._owned_pids():
            return AuthDecision(Verdict.DENY, "Maki never operates its own windows (approval dialogs, host)")
        if _COMMAND_HOST.search(t.exe):  # a terminal may be running `maki` approval/recovery commands
            return AuthDecision(Verdict.DENY, "Maki never drives terminals or command hosts")
        if Path(t.exe).name in self.protected:
            return AuthDecision(Verdict.DENY, f"{Path(t.exe).name} is protected (anti-cheat); no interaction")
        if t.package.lower() in self.auto_allow and under_windowsapps(t.exe):
            if _RISKY_LABEL.search(t.element_name):
                return AuthDecision(Verdict.CONFIRM, "control label suggests an irreversible effect")
            return AuthDecision(Verdict.ALLOW, "dedicated test application (auto-allowed low-risk UI action)")
        if _RISKY_LABEL.search(t.element_name) or (t.action == "keys" and _RISKY_LABEL.search(t.text)):
            return AuthDecision(Verdict.CONFIRM, "control label suggests an irreversible effect (delete, send, buy, "
                                                 "discard...); confirmation required")
        if t.action == "keys" and _ENTER.search(t.text) and _SEND_FIELD.search(t.element_name):
            return AuthDecision(Verdict.CONFIRM, "Enter in a message/compose field sends it; confirmation required")
        if why := _raw_input_risk(t):  # window_input: security review 9 Dec
            return AuthDecision(Verdict.CONFIRM, why + "; confirmation required")
        if _SYSTEM_UI.search(t.exe) or (t.package and _SENSITIVE_PACKAGES.match(t.package)):
            return AuthDecision(Verdict.CONFIRM, "Windows settings or administration app: may change the system; "
                                                 "confirmation required")
        return AuthDecision(Verdict.CONFIRM, "effect of this control is unknown; user confirmation required",
                            routine=True)

    def classify_launch(self, app_name: str, appid: str,
                        shortcuts: Sequence[tuple[str, str]] | None = None) -> AuthDecision:
        """Fail closed: ALLOW only for a positively recognised ordinary-app shape; anything else asks."""
        if not appid or _CONTROL_CHARS.search(appid):
            return AuthDecision(Verdict.DENY, "launch target identity missing or malformed")
        if _INSTALLER_TARGET.search(appid) or _INSTALLER_TARGET.search(app_name + ".exe"):
            return AuthDecision(Verdict.CONFIRM, "target installs or uninstalls software")
        name_stem = app_name.strip().lower().replace(" ", "")
        if _COMMAND_HOST.search(appid) or _COMMAND_HOST.search(app_name) or _COMMAND_HOST.search(name_stem):
            return AuthDecision(Verdict.CONFIRM, "target runs commands/scripts or administers the system; "
                                                 "confirmation required")
        low = appid.lower()
        if low in self.auto_allow_launch:
            return AuthDecision(Verdict.ALLOW, "application the user pre-approved for launching")
        if "!" in appid:
            if not _AUMID.match(appid):
                return AuthDecision(Verdict.CONFIRM, "packaged-app identity has an unexpected shape")
            if not package_installed(appid.split("!", 1)[0]):
                return AuthDecision(Verdict.CONFIRM, "no installed package has this identity (a shortcut can "
                                                     "claim any AppUserModelID)")
            if _SENSITIVE_PACKAGES.match(appid):
                return AuthDecision(Verdict.CONFIRM, "packaged app executes code, controls the PC remotely or "
                                                     "changes system settings; confirmation required")
            return AuthDecision(Verdict.ALLOW, "launching an installed packaged application")
        d = self._classify_rooted(low)
        if d.routine and not _PLAIN_ENTRY.match(low) and not (shortcuts and all(_benign_shortcut(*s)
                                                                                 for s in shortcuts)):
            return AuthDecision(Verdict.CONFIRM, "Start-menu shortcut whose real target is a shell, script, installer "
                                                 "or admin tool, or could not be read; confirmation required")
        return d

    @staticmethod
    def _classify_rooted(low: str) -> AuthDecision:
        prefix, _, rel = low.partition("\\")
        root = _KNOWN_FOLDERS.get(prefix)
        if root is None or not rel:
            return AuthDecision(Verdict.CONFIRM, "launch target is a per-user or shortcut entry; confirmation "
                                                 "required", routine=True)  # hosts/installers were checked first
        if _SUSPICIOUS_PATH.search(rel) or not rel.endswith(".exe"):
            return AuthDecision(Verdict.CONFIRM, "launch target is not a plain installed program; confirmation "
                                                 "required")
        env, fallback, broad = root
        base = Path(os.environ.get(env) or fallback)
        candidates = [base / rel] if broad else [base / "System32" / rel, base / rel]
        target = next((c for c in candidates if c.is_file()), None)
        if target is None:
            return AuthDecision(Verdict.CONFIRM, "launch target not found where Windows lists it; confirmation "
                                                 "required")
        try:  # a reparse point / junction leading out of the admin-only root is not trusted
            if not Path(os.path.realpath(target)).is_relative_to(Path(os.path.realpath(base))):
                return AuthDecision(Verdict.CONFIRM, "launch target resolves outside its install root")
        except (OSError, ValueError):
            return AuthDecision(Verdict.CONFIRM, "launch target could not be resolved; confirmation required")
        if broad:
            return AuthDecision(Verdict.ALLOW, "launching an application installed machine-wide")
        in_top = Path(os.path.realpath(target.parent)) in {Path(os.path.realpath(base)),
                                                           Path(os.path.realpath(base / "System32"))}
        if in_top and target.name.lower() in _SYSTEM_ROOT_ALLOW:
            return AuthDecision(Verdict.ALLOW, "launching a Windows viewer/accessibility utility")
        return AuthDecision(Verdict.CONFIRM, "Windows system program: may administer the PC; confirmation required")

    def classify_seat_launch(self, name: str, argv: Sequence[str] | None) -> AuthDecision:
        """Starting an app on Maki's hidden background desktop (maki.tools.seat). Only an app the user listed in
        [seat].apps (trusted config, fixed args) can start there; never a command host or installer, whatever the
        config says (the user cannot watch an invisible console). The first start of each app is shown to the user."""
        if not argv:
            return AuthDecision(Verdict.DENY, f"{name!r} is not in [seat].apps; only apps the user configured for "
                                              "the background desktop can start there")
        exe = str(argv[0])
        if _CONTROL_CHARS.search(" ".join(argv)) or not Path(exe).is_absolute() or not exe.lower().endswith(".exe"):
            return AuthDecision(Verdict.DENY, "background-desktop app path is malformed")
        if _COMMAND_HOST.search(exe.lower()) or _INSTALLER_TARGET.search(exe):
            return AuthDecision(Verdict.DENY, "command hosts, script hosts and installers never run on the hidden "
                                              "background desktop")
        if not Path(exe).is_file():
            return AuthDecision(Verdict.DENY, f"configured program not found: {exe}")
        return AuthDecision(Verdict.CONFIRM, "starts a program on Maki's hidden background desktop")

    def classify_focus(self, pid: int) -> AuthDecision:
        if pid <= 0 or pid in self._owned_pids():
            return AuthDecision(Verdict.DENY, "Maki does not focus its own or unidentified windows")
        if Path(process_exe(pid)).name in self.protected:
            return AuthDecision(Verdict.DENY, "protected (anti-cheat) process; no interaction")
        # taking the foreground interrupts the user (a game minimizes, keystrokes go elsewhere): the user decides
        return AuthDecision(Verdict.CONFIRM, "bringing a window to the foreground takes it from what the user is "
                                             "doing", routine=True)

    # ---------------------------------------------------------------- authorization
    def authorize(self, decision: AuthDecision, summary: str, binding: tuple[object, ...],
                  revalidate: Callable[[], tuple[object, ...]]) -> AuthDecision:
        """Turn a classification into a final allow/deny. Never raises; any error denies.

        For CONFIRM, the user is asked. An approval is never materialised as a token: it exists only as this call's
        return value, consumed by the one synchronous execution that follows (single use; never replayable or shared
        across calls or sessions). It expires, and is honoured only if revalidate() re-reads exactly the same target
        identity from the OS.
        """
        try:
            if decision.verdict is Verdict.ALLOW:
                return decision
            if decision.verdict is Verdict.DENY:
                return decision
            if decision.routine and self.personal:
                return AuthDecision(Verdict.ALLOW, f"personal mode, routine action (no prompt): {decision.reason}")
            req = ApprovalRequest(summary=summary, binding=binding, expires_s=self.approval_timeout_s)
            approved = self.approver.ask(req)
            if not approved:
                return AuthDecision(Verdict.DENY, "the user was asked in Maki's approval dialog and declined (or "
                                                  "did not answer in time). Do not retry; tell the user it was not "
                                                  "done.")
            if time.monotonic() - req.created > req.expires_s:
                return AuthDecision(Verdict.DENY, "approval expired")
            if revalidate() != binding:
                return AuthDecision(Verdict.DENY, "target changed after approval was requested; not executed")
            return AuthDecision(Verdict.ALLOW, f"approved by user (request {req.id})")
        except Exception as e:  # noqa: BLE001 — fail closed
            return AuthDecision(Verdict.DENY, f"authorization error ({type(e).__name__}); denied")


def clean(s: str, n: int = 80) -> str:
    """App-controlled text for display: no control/bidi characters (cannot forge dialog lines), clipped."""
    s = _CONTROL_CHARS.sub(" ", s)
    return s if len(s) <= n else s[: n - 1] + "\u2026"


def describe_ui(t: UiTarget) -> str:
    return (f"Application: {clean(Path(t.exe).name)}  [{clean(t.package or 'unpackaged', 60)}]\n"
            f"  {clean(t.exe, 120)}\nWindow (app-supplied text): \"{clean(t.window_title)}\"\n"
            f"Control (app-supplied text): {clean(t.element_type, 30)} \"{clean(t.element_name)}\"\n"
            f"Operation: {t.action}" + (f"\nText: {clean(t.text, 300)}" if t.text else ""))
