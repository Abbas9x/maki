#!/usr/bin/env bash
# Download and verify what `maki model start` needs: llama.cpp (Windows, CUDA) and Qwen3.5-9B. About 7.5 GB.
# Every file is checked against a pinned SHA-256. Safe to run again: finished files are not downloaded twice.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DL="$ROOT/.runtime/dl"; mkdir -p "$DL" "$ROOT/models/mtp" "$ROOT/.runtime/llama.cpp"
get() {  # url, file, sha256
  if [ ! -f "$2" ]; then curl -fL --retry 5 --retry-all-errors -C - -o "$2.part" "$1"; mv -f "$2.part" "$2"; fi
  local got; got=$(sha256sum "$2" | cut -d' ' -f1)
  [ "$got" = "$3" ] || { echo "BAD $2: got $got, want $3"; exit 1; }
  echo "OK  $2"
}
REL=https://github.com/ggml-org/llama.cpp/releases/download/b12987
get "$REL/llama-b12987-bin-win-cuda-13.5-x64.zip" "$DL/llama-b12987-bin-win-cuda-13.5-x64.zip" \
  7c1eed769d8964925901e250777fb0b3c756815ce701974887e8cecf3358d065
get "$REL/cudart-llama-bin-win-cuda-13.5-x64.zip" "$DL/cudart-llama-bin-win-cuda-13.5-x64.zip" \
  c2bf4cc202bfbaaa7a0b75f5082457c3811326947bb216059b72839d844e9cba
for z in "$DL"/*.zip; do unzip -qo "$z" -d "$ROOT/.runtime/llama.cpp"; done
[ -f "$ROOT/.runtime/llama.cpp/llama-server.exe" ] || { echo "llama-server.exe is missing after unpacking"; exit 1; }
HF=https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/main
get "$HF/Qwen3.5-9B-UD-Q4_K_XL.gguf" "$ROOT/models/Qwen3.5-9B-UD-Q4_K_XL.gguf" \
  6f5d30666c2d8ae16a306e616d95341dcf3cc46810df84d7e6f5a7d1e4c1b293
get "$HF/mmproj-F16.gguf" "$ROOT/models/mmproj-F16.gguf" \
  f70dc3509053962b0d0d3ee8a7eacebf5d60aa560cad78254ae8698516ae029f
# Draft head for speculative decoding (a4lg, Apache-2.0)
get https://huggingface.co/a4lg/Qwen3.5-9B-MTP-ONLY-GGUF/resolve/main/Qwen3.5-9B-MTP-ONLY-Q4_K_M.gguf \
  "$ROOT/models/mtp/Qwen3.5-9B-MTP-ONLY-Q4_K_M.gguf" 82f356f754e70172f474e70229153bb0fe7137f3a181af5bc5e6fe43d56876fa
