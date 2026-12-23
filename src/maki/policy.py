"""Maki's independent authorization boundary.

The model chooses what it wants to do; this module alone decides whether it is permitted.
Every check is fail-closed: an exception, an unknown tool, or a malformed argument denies.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class Risk(StrEnum):
    READ = "read"  # observes only; no state change
    WRITE = "write"  # changes state inside an approved workspace
    HIGH = "high"  # delete/overwrite/send/install/force-close/run untrusted code


@dataclass(frozen=True)
class ToolSpec:
    name: str
    risk: Risk
    # argument names that carry filesystem paths and must be scope-checked
    path_args: tuple[str, ...] = ()
    # which root set a path must fall in: "read" or "write"
    path_scope: str = "read"


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    needs_confirmation: bool = False
    risk: Risk = Risk.HIGH  # fail safe: a Decision that forgets its risk is treated as effectful
    resolved_paths: Mapping[str, Path] = field(default_factory=dict)


# Paths never readable even inside an allowed root (credentials, secrets, browser profiles).
_DENY_PATTERNS = [
    r"(^|[\\/])\.ssh([\\/]|$)",
    r"(^|[\\/])\.aws([\\/]|$)",
    r"(^|[\\/])\.gnupg([\\/]|$)",
    r"(^|[\\/])\.env(\.[^\\/]*)?$",
    r"(^|[\\/])\.credentials\.json$",
    r"(^|[\\/])\.git-credentials$",
    r"(^|[\\/])id_(rsa|ed25519|ecdsa)(\.pub)?$",
    r"\.(pem|key|pfx|p12|kdbx)$",
    r"(^|[\\/])AppData([\\/]|$)",
    r"(^|[\\/])\.maki-home[\\/](auth|credentials|\.env)",
]
_DENY_RE = re.compile("|".join(_DENY_PATTERNS), re.IGNORECASE)


class PolicyError(Exception):
    """Raised internally for any policy violation; always converted to a deny."""


class Policy:
    def __init__(
        self,
        tools: Sequence[ToolSpec],
        read_roots: Sequence[Path],
        write_roots: Sequence[Path] = (),
        *,
        effectful_enabled: bool = False,
    ) -> None:
        self._tools = {t.name: t for t in tools}
        self._read_roots = [self._canon(p) for p in read_roots]
        # write roots are always also readable
        self._write_roots = [self._canon(p) for p in write_roots]
        self._effectful_enabled = effectful_enabled

    # ------------------------------------------------------------------ public
    def risk_of(self, tool_name: str) -> Risk | None:
        t = self._tools.get(tool_name)
        return t.risk if t else None

    def check(self, tool_name: str, args: Mapping[str, Any]) -> Decision:
        """Authorize one call. Never raises; any internal failure denies."""
        try:
            return self._check(tool_name, args)
        except PolicyError as e:
            return Decision(False, str(e))
        except Exception as e:  # noqa: BLE001 — fail closed on *anything*
            return Decision(False, f"policy error ({type(e).__name__}); denied")

    def resolve_path(self, raw: object, scope: str = "read") -> Path:
        """Resolve a user/model-supplied path and prove it lies inside an allowed root."""
        if not isinstance(raw, str) or not raw.strip():
            raise PolicyError("path must be a non-empty string")
        if "\x00" in raw:
            raise PolicyError("path contains NUL")
        s = raw.strip()
        if s.startswith(("\\\\", "//")):
            raise PolicyError("UNC/device paths are not allowed")
        p = Path(os.path.expandvars(os.path.expanduser(s)))
        if not p.is_absolute() and not p.drive and not p.root and self._write_roots:
            p = self._write_roots[0] / p  # plain relative path ("notes/x.md"): Maki's workspace, then the same checks
        if not p.is_absolute():
            raise PolicyError("path must be absolute")  # drive-relative ("C:x") or rooted ("\\x") stay refused
        resolved = self._canon(p)  # follows symlinks/junctions, so escapes are caught below
        if _DENY_RE.search(str(resolved)):
            raise PolicyError("path is in a protected location")
        roots = self._write_roots if scope == "write" else self._read_roots + self._write_roots
        if not any(resolved == r or resolved.is_relative_to(r) for r in roots):
            raise PolicyError(f"path is outside the approved {scope} scope")
        return resolved

    @property
    def read_roots(self) -> list[Path]:
        return list(self._read_roots + self._write_roots)

    # ----------------------------------------------------------------- private
    def _check(self, tool_name: str, args: Mapping[str, Any]) -> Decision:
        spec = self._tools.get(tool_name)
        if spec is None:
            raise PolicyError(f"unknown tool {tool_name!r}")
        if not isinstance(args, Mapping):
            raise PolicyError("arguments must be an object")
        if spec.risk is not Risk.READ and not self._effectful_enabled:
            raise PolicyError(
                f"{tool_name} changes system state; effectful tools are disabled until the security gate is cleared"
            )
        resolved: dict[str, Path] = {}
        for name in spec.path_args:  # path arguments are required: missing/None denies
            resolved[name] = self.resolve_path(args.get(name), spec.path_scope)
        if spec.risk is Risk.HIGH:
            return Decision(False, "requires explicit user confirmation", needs_confirmation=True,
                            risk=spec.risk, resolved_paths=resolved)
        return Decision(True, "allowed", risk=spec.risk, resolved_paths=resolved)

    @staticmethod
    def _canon(p: Path) -> Path:
        return Path(os.path.realpath(p))
