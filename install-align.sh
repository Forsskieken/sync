#!/usr/bin/env bash
# Builds the venv and downloads the model for the alignment worker.
#
#   ./install-align.sh              CPU worker (the web service's machine): ALIGN_DIR=/opt/subtitle-sync
#   ./install-align.sh --gpu        GPU worker (the desktop with the GPU): ALIGN_DIR=$HOME/subtitle-align
#   ./install-align.sh --bench-models   also fetch the models that only tools/align_bench.py uses
#
# The venv goes to $ALIGN_DIR/.venv-align (CPU) or $ALIGN_DIR/venv (GPU), the
# models to $ALIGN_DIR/models (outside git). All three can be overridden with
# ALIGN_DIR, VENV and MODELS, so a trial run never has to touch the production
# directory.
#
# --gpu keeps the CUDA build of torch that PyPI serves (the CPU build would
# silently compute on the CPU) and checks that the card is really visible.
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
    echo "install-align.sh: do not run as root; use the account that runs the service." >&2
    exit 1
fi

GPU=0
BENCH=0
for arg in "$@"; do
    case "$arg" in
        --gpu) GPU=1 ;;
        --bench-models) BENCH=1 ;;
        *) echo "install-align.sh: unknown option $arg (use --gpu and/or --bench-models)" >&2; exit 2 ;;
    esac
done

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ "$GPU" -eq 1 ]; then
    ALIGN_DIR="${ALIGN_DIR:-$HOME/subtitle-align}"
    VENV="${VENV:-$ALIGN_DIR/venv}"
    mkdir -p "$ALIGN_DIR"
else
    ALIGN_DIR="${ALIGN_DIR:-/opt/subtitle-sync}"
    VENV="${VENV:-$ALIGN_DIR/.venv-align}"
fi
MODELS="${MODELS:-$ALIGN_DIR/models}"
PYTHON="${PYTHON:-python3}"

if [ ! -d "$ALIGN_DIR" ] || [ ! -w "$ALIGN_DIR" ]; then
    echo "install-align.sh: $ALIGN_DIR does not exist or is not writable for $(id -un)." >&2
    exit 1
fi

# Revisions are pinned: a model that changes under our feet would silently
# change the results. Both repos hold safetensors/CTranslate2 weights only.
COHERE_REPO="CohereLabs/cohere-transcribe-2.0-nano"
COHERE_REV="d99838e261282b5198596c33d7a106ca66230ff0"
WHISPER_REPO="Systran/faster-whisper-small.en"
WHISPER_REV="d1d751a5f8271d482d14ca55d9e2deeebbae577f"

echo "== venv: $VENV"
"$PYTHON" -m venv "$VENV"
if [ "$GPU" -eq 1 ]; then
    # requirements-align.txt pins "+cpu" builds, which only the PyTorch CPU index
    # carries. On the GPU machine the plain version is the CUDA build from PyPI.
    REQ="$(mktemp)"
    trap 'rm -f "$REQ"' EXIT
    sed 's/+cpu//' "$HERE/requirements-align.txt" > "$REQ"
    nice -n 10 "$VENV/bin/pip" install --quiet -r "$REQ"
    echo "== check: torch sees the GPU"
    "$VENV/bin/python" -c "import torch,sys; ok=torch.cuda.is_available(); print('cuda', ok, torch.cuda.get_device_name(0) if ok else ''); sys.exit(0 if ok else 1)" \
        || { echo "install-align.sh: torch cannot see a GPU (driver? run nvidia-smi); the worker would be useless." >&2; exit 1; }
else
    # CPU index for torch; PyPI stays the main index for everything else.
    nice -n 15 "$VENV/bin/pip" install --quiet \
        --extra-index-url https://download.pytorch.org/whl/cpu \
        -r "$HERE/requirements-align.txt"
    echo "== check: no nvidia/cuda packages"
    if "$VENV/bin/pip" list 2>/dev/null | command grep -i -E 'nvidia|cuda|triton'; then
        echo "install-align.sh: CUDA packages ended up in $VENV; remove the venv and check requirements-align.txt." >&2
        exit 1
    fi
fi

echo "== models: $MODELS"
mkdir -p "$MODELS"
chmod 755 "$MODELS"

if [ "$BENCH" -eq 1 ]; then
    # torchaudio fetches its wav2vec2 weights through torch.hub; TORCH_HOME makes
    # them land in our model directory instead of ~/.cache. weights_only: the
    # checkpoint is a pickle, so load tensors only.
    TORCH_HOME="$MODELS/torch" "$VENV/bin/python" - <<'PY'
import torchaudio.pipelines as p
for name in ("MMS_FA", "WAV2VEC2_ASR_LARGE_LV60K_960H"):
    getattr(p, name).get_model(dl_kwargs={"weights_only": True})
    print("downloaded", name)
PY
fi

# Cohere: only what inference needs (no fp8 scales, no sample audio/images).
"$VENV/bin/python" - "$MODELS" "$COHERE_REPO" "$COHERE_REV" "$WHISPER_REPO" "$WHISPER_REV" "$BENCH" <<'PY'
import sys
from huggingface_hub import snapshot_download
models, c_repo, c_rev, w_repo, w_rev, bench = sys.argv[1:7]
snapshot_download(c_repo, revision=c_rev, local_dir=f"{models}/cohere-transcribe-2.0-nano",
                  allow_patterns=["*.json", "*.jinja", "model.safetensors", "alignment_tokenizer/*"],
                  ignore_patterns=["tests/*", "assets/*"])
print("downloaded cohere-transcribe-2.0-nano")
if bench == "1":
    snapshot_download(w_repo, revision=w_rev, local_dir=f"{models}/faster-whisper-small.en")
    print("downloaded faster-whisper-small.en")
PY

# sha256 of the weights: the worker checks this file when it starts and
# refuses to compute (503) when the model on disk no longer matches.
( cd "$MODELS" && find . -type f \( -name '*.safetensors' -o -name 'model.bin' -o -name '*.pth' -o -name '*.pt' \) \
    -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS )
find "$MODELS" -type d -exec chmod 755 {} +
find "$MODELS" -type f -exec chmod 644 {} +
du -sh "$VENV" "$MODELS"
