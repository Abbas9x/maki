#!/usr/bin/env bash
# Re-create vendor/hermes-agent at the pinned commit and apply Maki's patches (idempotent).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PIN=fd8a6c41ace59b476193c61002ce6a86d667b18a
V="$ROOT/vendor/hermes-agent"
if [ ! -d "$V/.git" ]; then
  mkdir -p "$ROOT/vendor" && git init -q "$V"
  git -C "$V" config core.longpaths true
  git -C "$V" remote add origin https://github.com/NousResearch/hermes-agent.git
  git -C "$V" fetch -q --depth 1 origin "$PIN"
  git -C "$V" -c advice.detachedHead=false checkout -q FETCH_HEAD
fi
[ "$(git -C "$V" rev-parse HEAD)" = "$PIN" ] || { echo "vendor/hermes-agent is not at $PIN"; exit 1; }
mapfile -t P < <(ls "$ROOT"/patches/hermes/*.patch | sort)
mapfile -t F < <(sed -n 's#^+++ b/##p; s#^--- a/##p' "${P[@]}" | sort -u)
# Applied prefix: the largest k such that patches k..1 reverse-apply IN SEQUENCE (on a scratch copy of the
# touched files). Checking each patch alone fails once a later patch edits lines an earlier one added
# (0007 over 0005, 0008 over 0007), and one `git apply` call does not chain patches to the same file.
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
stack_reverses() {  # $1 = k
  local d="$TMP/k$1"; mkdir -p "$d"
  for f in "${F[@]}"; do [ -f "$V/$f" ] && { mkdir -p "$d/$(dirname "$f")"; cp "$V/$f" "$d/$f"; }; done
  for ((i=$1-1; i>=0; i--)); do (cd "$d" && git apply --reverse "${P[i]}" 2>/dev/null) || return 1; done
}
applied=0
for ((k=${#P[@]}; k>0; k--)); do if stack_reverses "$k"; then applied=$k; break; fi; done
for ((i=0; i<${#P[@]}; i++)); do
  if (( i < applied )); then echo "already applied: $(basename "${P[i]}")";
  elif [ -n "${DRY_RUN:-}" ]; then echo "would apply: $(basename "${P[i]}")";
  else git -C "$V" apply "${P[i]}" && echo "applied: $(basename "${P[i]}")"; fi
done
