#!/bin/bash
set -euo pipefail

# One-command SenseNova-Decision-4B (GGUF Q4 + Metal llama.cpp worker) installer for macOS Apple Silicon.
FREEFALL_HOME="${HOME}/.freefall"
REPO_DIR="${FREEFALL_HOME}/sensenova-decision"
WEIGHTS_DIR="${FREEFALL_HOME}/models/sensenova-decision-4b-q4"
HF_BASE="https://huggingface.co/sensenova/SenseNova-Decision-4B-GGUF-Q4/resolve/main"

echo "==> Checking Apple Silicon build tools"
command -v cmake >/dev/null 2>&1 || { echo "error: install cmake (brew install cmake)" >&2; exit 1; }
command -v git >/dev/null 2>&1 || { echo "error: git is required" >&2; exit 1; }

mkdir -p "${FREEFALL_HOME}" "${WEIGHTS_DIR}"

if [ ! -d "${REPO_DIR}/.git" ]; then
  echo "==> Cloning OpenSenseNova/SenseNova-Decision into ${REPO_DIR}"
  git clone --depth 1 https://github.com/OpenSenseNova/SenseNova-Decision.git "${REPO_DIR}"
fi

# Patch main() to allow persistent two-file worker mode:
#   sensenova-decision-infer MODEL.gguf MMPROJ.gguf --worker
CPP="${REPO_DIR}/src/llama.cpp/tools/server/sensenova-decision-infer.cpp"
python3 - "${CPP}" <<'PY'
from pathlib import Path
import sys
p = Path(sys.argv[1])
txt = p.read_text(encoding="utf-8")
old = """    if (argc != 2 && argc != 3) {
        print_usage(std::cerr);
        return 2;
    }
    const bool worker = argc == 3 && std::string(argv[2]) == "--worker";
    const char * vision_path = argc == 3 && !worker ? argv[2] : argv[1];"""
new = """    if (argc < 2 || argc > 4) {
        print_usage(std::cerr);
        return 2;
    }
    const bool worker = (argc == 3 && std::string(argv[2]) == "--worker") ||
                        (argc == 4 && std::string(argv[3]) == "--worker");
    if (argc == 4 && !worker) {
        print_usage(std::cerr);
        return 2;
    }
    const char * vision_path = (argc == 4 || (argc == 3 && !worker)) ? argv[2] : argv[1];"""
if old in txt:
    p.write_text(txt.replace(old, new, 1), encoding="utf-8")
    print("Patched two-file --worker support in sensenova-decision-infer.cpp")
else:
    print("Two-file --worker patch already applied or source changed; continuing.")
PY

echo "==> Building sensenova-decision-infer with Metal"
cmake -S "${REPO_DIR}" -B "${REPO_DIR}/build/macos" -DCMAKE_BUILD_TYPE=Release
cmake --build "${REPO_DIR}/build/macos" --config Release --target sensenova-decision-infer -j "$(sysctl -n hw.ncpu || echo 4)"

echo "==> Downloading SenseNova-Decision-4B Q4_K_M + F16 mmproj (~3.4 GB)"
curl -L --fail -C - -o "${WEIGHTS_DIR}/SHA256SUMS" "${HF_BASE}/SHA256SUMS"
curl -L --fail -C - -o "${WEIGHTS_DIR}/mmproj-SenseNova-Decision-4B-F16.gguf" "${HF_BASE}/mmproj-SenseNova-Decision-4B-F16.gguf"
curl -L --fail -C - -o "${WEIGHTS_DIR}/SenseNova-Decision-4B-Q4_K_M.gguf" "${HF_BASE}/SenseNova-Decision-4B-Q4_K_M.gguf"

echo "==> Done! Freefall will auto-detect:"
echo "    Binary:  ${REPO_DIR}/build/macos/bin/sensenova-decision-infer"
echo "    Model:   ${WEIGHTS_DIR}/SenseNova-Decision-4B-Q4_K_M.gguf"
echo "    MMProj:  ${WEIGHTS_DIR}/mmproj-SenseNova-Decision-4B-F16.gguf"
