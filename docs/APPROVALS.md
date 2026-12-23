# What Maki asks before doing (personal-agent mode)

With `[ui] personal = true` in `config/maki.toml` (and `confirmations = "dialog"`; without a dialog channel nothing runs unasked), routine
actions on your own desktop run **without an approval dialog**. The published config sets it to `false` (every
action of unknown effect asks). The deterministic boundary is unchanged either way: every call is still checked by
`maki.policy` + `maki.authz` inside the maki-tools process, receipted (allowed / attempted / executed / verified),
and the Hermes fail-closed patches are untouched.

## Runs without asking
| Action | Tool |
|---|---|
| Look at the screen, list windows/controls, read files in scope | observe_screen, ui_elements, ... (always read-only) |
| Click, type into a field, select, expand, scroll a control into view in an app | act_on_element / act_sequence |
| Scroll a page, press keys (Enter, Page Down, Esc, Ctrl+T...), type, click a point you can see, close a window (WM_CLOSE: the app itself asks about unsaved work) | window_input |
| Bring a window to the front | focus_window |
| Open an installed app (machine-wide, packaged, or per-user installs such as games' launchers). A Start-menu shortcut counts only when every shortcut of that name points at a plain .exe that is no shell, script host, installer or Windows admin tool and runs no script | launch_app |
| Open a page in your own browser; open pages, click links/buttons, fill fields in Maki's isolated browser | open_in_user_browser, browser_* |

## Still asks you (and why)
| Asks | Why |
|---|---|
| A control or key whose label says **delete, remove, erase, send, submit, post, publish, buy, purchase, pay, order, checkout, transfer, sign/log out, shut down, restart, reset, discard, don't save, overwrite, install, uninstall, empty recycle bin, wipe, factory** (incl. the Delete key) | irreversible or leaves the PC |
| **Enter in a message / chat / reply / comment / email field** | that sends it |
| window_input: a click on a point whose control has **no name**, Enter into an unnamed focus, typed text with a **line break**, **Del / Shift+Del / Ctrl+D**, keys or text in **Explorer or a code editor** (their bars and terminals run commands), and any click/answer key in a **dialog** (Save changes?, Delete?) | the effect is unknown or answers a destructive prompt |
| Opening a link with a **query or fragment** in your logged-in browser | it can carry a logged-in action (unsubscribe, consent) |
| **Submitting** a form in Maki's browser (filling is routine) | sends the data |
| Anything in **Windows Settings / Control Panel / Task Manager / registry / services / device manager** etc. | changes the system |
| Launching **installers/uninstallers, terminals and script hosts, remote-control apps**, Windows admin programs, unrecognised launch targets | runs code or administers the PC |
| `run_in_workspace` (running code), Maki's background-desktop apps (`seat_*`) | runs code / you can't see it |
| **Repeating** an effect whose first attempt may already have happened | a double send/submit |

## Never, even if you approve
Terminals and command hosts are never driven; Maki's own windows (approval dialogs) are never touched; anti-cheat
protected games are never touched; password fields are never filled; the Windows key and Ctrl+Alt chords are never
sent.

The rules live in `src/maki/authz.py` (`classify_ui`, `routine`, `Authorizer.authorize`); tests:
`tests/test_authz.py`, `tests/test_launch_policy.py`.
