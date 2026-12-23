"""Effect lifecycle and safe-repeat reconciliation (Milestone D hardening).

Every effectful call moves through: proposed -> authorized -> started -> confirmed | disproved | uncertain, or
ends as cancelled (interrupted / stale turn) or blocked (denied before any attempt). States are journaled
(`maki-effects.jsonl` next to the audit log) so a crash, a server restart or a brain switch keeps them.

A repeat of the SAME effect (tool + target + content) whose last attempt is unresolved (uncertain, or started
with no final record) is never run automatically: it is refused until a read-only observation of that target
happened after the attempt, and even then it needs the user's explicit approval. The model's claim that a repeat
is safe is never taken. A repeat of a confirmed commit-type effect (submit, launch, run, send-like control) in the
same task also needs explicit approval. Idempotent effects (same final state when repeated) are not limited.

Ordering is causal: `seq` is a monotonic counter persisted through the audit log, never wall-clock time.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

PROPOSED, AUTHORIZED, STARTED = "proposed", "authorized", "started"
CONFIRMED, DISPROVED, UNCERTAIN = "confirmed", "disproved", "uncertain"
CANCELLED, BLOCKED, OBSERVED = "cancelled", "blocked", "observed"
UNRESOLVED = (STARTED, UNCERTAIN)
PRECISE_OBSERVERS = frozenset({"ui_elements", "check_outcome", "seat_elements", "observe_screen", "seat_observe"})

# observation ids, not identity: they change on every re-read, so a key holding one lets a repeat escape the gate.
# browser_fill `fields` are (ref, value) pairs; its identity carries the resolved field names + values instead.
VOLATILE_ARGS = frozenset({"element_id", "snapshot", "ref", "submit_ref", "fields"})
IDEMPOTENT = frozenset({"focus_window", "write_text_file", "browser_open"})  # same args -> same final state
FILE_OVERWRITE = frozenset({"write_text_file", "focus_window"})  # same end state even if the call raised mid-way
# act_on_element actions that SET a state named by the call (the same text, item or expansion): a repeat ends in
# the same final state. invoke and toggle are not: a toggle reads the state and flips it, so a late-delivered
# earlier press plus a retry ends in the wrong state.
_STATE_SETTING_UI = frozenset({"set_text", "select", "expand", "collapse", "scroll_into_view"})
RELEVANT_S = 900.0  # a CONFIRMED commit older than this belongs to an earlier request (unresolved never expire)
_SEND_LIKE = re.compile(r"\b(send|submit|post|pay|buy|order|purchase|delete|remove|confirm|publish|transfer)\b",
                        re.I)


UNSAFE_REPEAT = "this exact action was already attempted"


class DuplicateEffect(OSError):
    """The atomic STARTED claim found this effect already unresolved (another process, or a crash)."""


def final_state(status: str, attempted: bool, error: str) -> str:
    """Lifecycle end state from a finished receipt. An attempt that raised may still have taken effect (a timeout
    after the click landed): uncertain, unless the tool proved nothing changed (NotApplied)."""
    if status == "verified":
        return CONFIRMED
    if not attempted:
        return BLOCKED
    if status == "failed" and error.startswith("NotApplied"):
        return DISPROVED
    return UNCERTAIN  # executed-unverified, uncertain, or raised after the attempt began


SAFE_RETRY = "safe_retry"  # gate verdict: proceed, recorded as a retry of an unconfirmed idempotent attempt


class NotApplied(Exception):
    """The action provably did not take effect (-> disproved, safe to retry)."""


def effect_key(tool: str, args: dict[str, Any]) -> str:
    return tool + ":" + json.dumps({k: v for k, v in args.items() if k not in VOLATILE_ARGS}, sort_keys=True,
                                   default=str)


def target_of(tool: str, args: dict[str, Any], session: str | None) -> str:
    """What an effect changes / an observation looks at, so an observation can reconcile an effect."""
    if tool in ("act_on_element", "window_input", "focus_window", "ui_elements", "observe_screen", "seat_act",
                "seat_elements") or (
            tool == "check_outcome" and args.get("hwnd") is not None):
        return f"hwnd:{args.get('hwnd')}"
    if tool.startswith("browser_") or (tool == "check_outcome" and args.get("browser")):
        return f"browser:{session or ''}"
    path = args.get("path") or args.get("file")
    if path:
        return "file:" + os.path.normcase(os.path.normpath(str(path)))
    if tool == "list_windows" and args.get("launch_app"):  # a seat-only lookup never saw the user's desktop
        return "seat"
    if tool in ("launch_app", "open_in_user_browser", "list_windows", "list_processes"):
        return "desktop"
    return tool


def is_idempotent(tool: str, args: dict[str, Any]) -> bool:
    """By its arguments: same args -> same final state (the IDEMPOTENT tools, an act_on_element that sets a named
    state, browser field setting without a submit: fill replaces the value). Necessary, not sufficient, for a
    SAFE RETRY over an unresolved attempt: that also needs the attempt itself to have shown no consequence beyond
    the field (`consequential`; recorded as same_end), see gate_key."""
    if tool in IDEMPOTENT:
        return True
    if tool == "act_on_element":  # a select/set on a send-like control may itself commit: never idempotent
        return str(args.get("action") or "") in _STATE_SETTING_UI and not is_commit(tool, args)
    if tool == "browser_type":
        return not args.get("submit")
    if tool == "browser_fill":
        return not args.get("submit_ref")
    return False


def consequential(result: Any) -> bool:
    """The attempt did more than set its field: the page sent data (an auto-save / search-as-you-type / onchange
    send), a window opened or closed, focus moved, or a field was set by a click that flips it. A repeat of such an
    attempt may repeat that consequence, so it is never a safe retry."""
    if not isinstance(result, dict):
        return False
    page = result.get("page")
    page = page if isinstance(page, dict) else {}
    if result.get("sent_requests") or page.get("sent_requests") or result.get("new_windows") or \
            result.get("closed_windows") or result.get("foreground_changed") or result.get("flip"):
        return True
    return any(isinstance(f, dict) and f.get("flip") for f in result.get("fields") or [])


def is_commit(tool: str, args: dict[str, Any]) -> bool:
    """An effect whose repetition is a second, separate effect (another submit, launch, run, message)."""
    if tool in ("launch_app", "open_in_user_browser", "run_in_workspace", "edit_text_file"):
        return True
    if tool == "browser_type":
        return bool(args.get("submit"))
    if tool == "browser_fill":
        return bool(args.get("submit_ref"))
    if tool == "act_on_element":
        return bool(_SEND_LIKE.search(str(args.get("element_name") or "")))
    return False


def last_seq(path: Path, max_bytes: int = 256_000) -> int:
    """Highest seq in a JSONL file's tail (0 if none): continues the causal counter across restarts."""
    best = 0
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - max_bytes))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return 0
    for line in lines:
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            r = json.loads(line)
            best = max(best, int(r.get("end_seq") or 0), int(r.get("seq") or 0))
    return best


def submit_class(tool: str, args: dict[str, Any], ident: Any) -> str | None:
    """Semantic class key of a web form submission, whatever tool did it (a button click, Enter in a field,
    browser_fill's submit): the same form's submit is one effect class, so another tool / new refs / reordered
    fields never escape the repeat gate. Bounded and conservative: a click on a form-owned submit control counts as
    a submit; a link (href) is navigation, not a submit. The form part (METHOD + action path, from the page's own
    attributes) separates two forms on one page (Save a draft / Publish it); every tool derives it the same way
    from the same form, so it never splits one submission into two classes."""
    if not (tool.startswith("browser_") and isinstance(ident, tuple) and ident):
        return None
    page = str(ident[0])
    def key(form: Any) -> str:
        return f"web_submit:{page}" + (f"|{form}" if form else "")
    if tool == "browser_fill" and args.get("submit_ref"):
        return key(ident[2] if len(ident) > 2 else "")
    if tool == "browser_type" and args.get("submit"):
        return key(ident[2] if len(ident) > 2 else "")
    if tool == "browser_click" and len(ident) > 3 and ident[3]:
        return key(ident[4] if len(ident) > 4 else "")
    return None


@contextlib.contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Cross-process exclusive lock (Windows msvcrt byte lock; fcntl elsewhere). Raises OSError when it cannot be
    taken (~1 s of retries), so a strict caller refuses the effect instead of racing another maki-tools."""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+b")  # closed in finally
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        f.close()


class EffectJournal:
    """Last lifecycle state per effect key, persisted; observations per target since each effect."""

    def __init__(self, path: Path, audit_path: Path | None = None) -> None:
        self.path = path
        self.proc = uuid.uuid4().hex[:8]
        self._lock = threading.Lock()
        self.last: dict[str, dict[str, Any]] = {}
        self._seq = max(last_seq(path), last_seq(audit_path) if audit_path else 0)
        self._lockpath = path.with_suffix(".lock")
        self._offset = 0
        self._load()

    def _load(self) -> None:
        try:
            data = self.path.read_bytes()
        except OSError:
            return
        self._offset = len(data)
        for line in data.decode("utf-8", errors="replace").splitlines()[-2000:]:
            with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):  # a bad line is skipped
                r = json.loads(line)
                self._apply(r)
        for r in self.last.values():  # started with no final record: the process died mid-effect
            if r.get("state") == STARTED:
                r["state"] = UNCERTAIN
                r["why"] = "the action started but Maki stopped before its result was recorded"

    def _refresh(self) -> None:
        """Apply records other maki-tools processes appended since the last read (call under the file lock)."""
        try:
            rotated = self.path.stat().st_size < self._offset
        except FileNotFoundError:
            rotated = self._offset > 0
        if rotated:  # the journal was archived away (eval harness reset): the file is the truth, so is memory
            self.last.clear()
            self._offset = 0
        try:
            with open(self.path, "rb") as f:
                f.seek(self._offset)
                data = f.read()
        except OSError:
            return
        end = data.rfind(b"\n") + 1  # a partial last line is read next time
        self._offset += end
        for line in data[:end].decode("utf-8", errors="replace").splitlines():
            with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
                r = json.loads(line)
                if r.get("proc") != self.proc:
                    self._apply(r)

    def _apply(self, r: dict[str, Any]) -> None:
        self._seq = max(self._seq, int(r.get("seq") or 0))  # one causal order across processes
        cur = self.last.get(r["key"])
        if r.get("state") == OBSERVED:
            if cur is not None:
                cur["observed_seq"] = int(r["seq"])
                cur["observed_by"], cur["observed_task"] = r.get("why") or "", r.get("task") or ""
        elif not (cur is not None and cur.get("state") in UNRESOLVED and r.get("state") in (CANCELLED, BLOCKED)):
            self.last[r["key"]] = r  # a later refused/cancelled call never clears an unresolved attempt

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def record(self, key: str, tool: str, target: str, state: str, why: str = "", receipt: str = "",
               strict: bool = False, scope: str = "", task: str = "", idempotent: bool | None = None) -> None:
        """Append a lifecycle record. `strict` (STARTED): raise OSError when it cannot be persisted, so the caller
        refuses the effect (a restart must find it); otherwise an unwritable journal still guards this process."""
        with self._lock:
            try:
                with _file_lock(self._lockpath):
                    self._refresh()
                    cur = self.last.get(key)
                    same_end = tool in IDEMPOTENT if idempotent is None else idempotent
                    # a STARTED record is never a proven same-end attempt (it may crash or time out mid-way):
                    # stored False, so a restart reconciles it and a second process cannot claim past it
                    if strict and state == STARTED and not (same_end and cur is not None and cur.get(
                            "same_end")) and cur is not None and (
                            cur.get("state") in UNRESOLVED) and (
                            int(cur.get("observed_seq") or 0) <= int(cur.get("seq") or 0)):
                        # atomic claim: another process (or an earlier attempt) holds this effect unresolved
                        raise DuplicateEffect(f"{UNSAFE_REPEAT}: another attempt of this action is in progress or "  # noqa: TRY301
                                              "its result is unknown; not run")
                    self._seq += 1
                    rec = {"key": key, "tool": tool, "target": target, "state": state, "seq": self._seq,
                           "ts": time.time(), "proc": self.proc, "why": why[:200], "receipt": receipt,
                           "scope": scope, "task": task, "same_end": same_end and state != STARTED}
                    with open(self.path, "a", encoding="utf-8") as f:
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    self._offset = self.path.stat().st_size
            except DuplicateEffect:
                raise
            except (OSError, ValueError) as e:
                if strict:
                    raise OSError(f"effect journal not writable: {e}") from e
                self._seq += 1
                rec = {"key": key, "tool": tool, "target": target, "state": state, "seq": self._seq,
                       "ts": time.time(), "proc": self.proc, "why": why[:200], "receipt": receipt, "scope": scope,
                       "task": task,
                       "same_end": state != STARTED and (tool in IDEMPOTENT if idempotent is None else idempotent)}
            self._apply(rec)

    def observed(self, target: str, by: str = "", task: str = "") -> None:
        """A successful read-only observation of `target` (by tool `by`, in request `task`): reconciles unresolved
        effects on it."""
        for key, r in list(self.last.items()):
            if r.get("target") == target and r.get("state") in UNRESOLVED:
                self.record(key, str(r.get("tool")), target, OBSERVED, why=by, task=task)

    def gate(self, tool: str, args: dict[str, Any], scope: str = "", task: str = "") -> tuple[str, str] | None:
        """None: proceed normally. ("deny", why) or ("confirm", why): an unsafe repeat. `scope` (the window an
        app-control effect ran in): an UNRESOLVED effect is gated in any window of that app (a reopened window
        never escapes it), a CONFIRMED commit only in the same one (a new window is a new task, not a repeat)."""
        key = effect_key(tool, args)
        self.sync()
        return self.gate_key(key, tool, args, scope, task=task)

    def sync(self) -> None:
        """Pick up other processes' records (unreadable: the local view still gates)."""
        with self._lock, contextlib.suppress(OSError), _file_lock(self._lockpath):
            self._refresh()

    def unresolved_submits(self, ckey: str, include_self: bool = False) -> list[tuple[str, dict[str, Any]]]:
        """Unresolved submit classes on ckey's page that may be the same submission: a known form matches the
        page-level key (no form / a script send); the page-level key matches every form on the page. Two
        DIFFERENT known forms (Save / Publish) never match."""
        page, _, form = ckey.partition("|")
        if not page.startswith("web_submit:"):
            return []
        self._refresh()
        return [(k, r) for k, r in self.last.items() if r.get("state") in UNRESOLVED and
                ((include_self and k == ckey) or (k != ckey and (k == page if form else k.startswith(page + "|"))))]

    def gate_key(self, key: str, tool: str, args: dict[str, Any], scope: str = "",
                 commit: bool | None = None, task: str = "") -> tuple[str, str] | None:
        r = self.last.get(key)
        if r is None:
            return None
        if r.get("state") in UNRESOLVED:  # never expires: only an observation + the user's approval resolves it
            if is_idempotent(tool, args) and r.get("same_end") is True:
                # SAFE RETRY, not reconciliation: the earlier attempt set the same value and showed no other
                # consequence, so whether it landed or not, this attempt ends in the same state. Recorded as such.
                return (SAFE_RETRY, f"safe retry of unconfirmed receipt {r.get('receipt') or '?'}: sets the same "
                                    "value, and that attempt showed no other effect")
            why = r.get("why") or "its result was never confirmed"
            looked = int(r.get("observed_seq") or 0) > int(r.get("seq") or 0)
            # security review 5 Dec: only an app control, looked at by a precise read of that app in the SAME
            # request that attempted it; never a web submit or a launch (nobody saw those outcomes)
            precise = (looked and r.get("observed_by") in PRECISE_OBSERVERS and r.get("observed_task") == r.get("task")
                       and str(r.get("target") or "").startswith("app:") and not key.startswith("web_submit:"))
            if precise and task and r.get("task") and task != r.get("task"):
                return None  # observed since, and the user asked again in a new request: new intent, as for a
                #              confirmed effect (live 5 Dec: task B was refused the Apply that task A had done)
            if not looked:
                return ("deny", f"{UNSAFE_REPEAT} and may have taken effect ({why}). Do "
                                "not repeat it: observe the target first (ui_elements / check_outcome / "
                                "browser_read / read_text_file) to see whether it already happened")
            return ("confirm", f"REPEAT of an action whose earlier attempt may already have taken effect ({why})")
        recent = time.time() - float(r.get("ts") or 0) <= RELEVANT_S
        if commit is None:
            commit = is_commit(tool, args)
        prev_task = str(r.get("task") or "")
        if task and prev_task and task != prev_task:  # the user asked again in a new request: not a repeat
            return None
        if r.get("state") == CONFIRMED and commit and recent and str(r.get("scope", "")) == scope:
            return ("confirm", "REPEAT of an action that already took effect (a second submit/launch/send)")
        return None
