#!/usr/bin/env bash
# Builds the venv and downloads the model for the alignment worker.
#
#   ./install-align.sh              CPU worker (the web service's machine): ALIGN_DIR=/opt/subtitle-sync
#   ./install-align.sh --gpu        GPU worker (the desktop with the GPU): ALIGN_DIR=$HOME/subtitle-align
#   ./install-align.sh --bench-models   also fetch the models that only tools/align_bench.py uses
#   ./install-align.sh --translate      also install the translation models (CPU worker only),
#                                       from the converted models in TRANSLATE_SRC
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
TRANSLATE=0
for arg in "$@"; do
    case "$arg" in
        --gpu) GPU=1 ;;
        --bench-models) BENCH=1 ;;
        --translate) TRANSLATE=1 ;;
        *) echo "install-align.sh: unknown option $arg (use --gpu, --bench-models and/or --translate)" >&2; exit 2 ;;
    esac
done

# Translating runs on the processor of the web service's machine; the GPU worker has no part in it.
if [ "$GPU" -eq 1 ] && [ "$TRANSLATE" -eq 1 ]; then
    echo "install-align.sh: --translate is for the CPU worker; leave out --gpu." >&2
    exit 2
fi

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

# Opus-MT, converted to CTranslate2 (int8) beforehand, one directory per language pair; see the
# README. They are copied, not downloaded: the hub has them in another format. Checked against
# TRANSLATE_SUMS before anything is copied, so that a broken or different copy never gets listed.
TRANSLATE_SRC="${TRANSLATE_SRC:-$HOME/.local/share/subtitle-sync/opus-ct2}"
TRANSLATE_SUMS="${TRANSLATE_SUMS:-$HERE/translate-models.sha256}"
if [ "$TRANSLATE" -eq 1 ]; then
    if [ ! -d "$TRANSLATE_SRC" ] || [ ! -r "$TRANSLATE_SUMS" ]; then
        echo "install-align.sh: no translation models in $TRANSLATE_SRC (set TRANSLATE_SRC) or no $TRANSLATE_SUMS." >&2
        exit 1
    fi
    TRANSLATE_SUMS="$(realpath "$TRANSLATE_SUMS")"
    # Only names of the shape ./directory/file, no dots or slashes to climb out with: the list decides what is copied where.
    if command grep -v -E '^[0-9a-f]{64}  \./[a-z0-9][a-z0-9_-]*/[A-Za-z0-9_]+\.[a-z]+$' "$TRANSLATE_SUMS" >&2; then
        echo "install-align.sh: unexpected line(s) in $TRANSLATE_SUMS (shown above)." >&2
        exit 1
    fi
    echo "== translation models: checking $TRANSLATE_SRC"
    ( cd "$TRANSLATE_SRC" && sha256sum --check --quiet "$TRANSLATE_SUMS" ) \
        || { echo "install-align.sh: the models in $TRANSLATE_SRC do not match $TRANSLATE_SUMS; nothing copied." >&2; exit 1; }
fi

# Revisions are pinned: a model that changes under our feet would silently
# change the results. Both repos hold safetensors/CTranslate2 weights only.
COHERE_REPO="CohereLabs/cohere-transcribe-2.0-nano"
COHERE_REV="d99838e261282b5198596c33d7a106ca66230ff0"
WHISPER_REPO="Systran/faster-whisper-small.en"
WHISPER_REV="d1d751a5f8271d482d14ca55d9e2deeebbae577f"
# The global route (blueprint 2026-12-18): small.en int8 on the CPU machine, large-v3-turbo on the GPU.
# faster-whisper itself names this repository for "large-v3-turbo"; the old owner name redirects to the
# current one, which is why the revision is pinned.
TURBO_REPO="mobiuslabsgmbh/faster-whisper-large-v3-turbo"
TURBO_REV="0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf"
# sha256 of the big files, from the model hubs' own listing (LFS object id) and, for MMS_FA, from the
# first install. A file that differs after the download is refused here and not only by the worker later.
SMALL_SHA="62b2a45b05ee59acb4a5341b33ee35e041395d378d418a18acfe4c9e768ee37a"
TURBO_SHA="e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da"
MMS_FA_SHA="20ef12963ab4924bef49ac4fc7f58ad5da2ee43b2c11bc8c853c9b90ecdbc680"

echo "== venv: $VENV"
"$PYTHON" -m venv "$VENV"
if [ "$GPU" -eq 1 ]; then
    # requirements-align.txt pins "+cpu" builds, which only the PyTorch CPU index
    # carries. On the GPU machine the plain version is the CUDA build from PyPI.
    REQ="$(mktemp)"
    trap 'rm -f "$REQ"' EXIT
    sed 's/+cpu//' "$HERE/requirements-align.txt" > "$REQ"
    nice -n 10 "$VENV/bin/pip" install --quiet -r "$REQ"
    # CUDA 12 libraries for CTranslate2, in a directory of their own (why: requirements-align-cuda12.txt)
    nice -n 10 "$VENV/bin/pip" install --quiet --target "$ALIGN_DIR/cuda12" --no-deps -r "$HERE/requirements-align-cuda12.txt"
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

# torchaudio fetches its wav2vec2 weights through torch.hub; TORCH_HOME makes them land in our
# model directory instead of ~/.cache. weights_only: the checkpoint is a pickle, so load tensors only.
# MMS_FA is needed by the global route's refinement; the second model only by the bench tool.
TORCH_HOME="$MODELS/torch" BENCH="$BENCH" "$VENV/bin/python" - <<'PY'
import os
import torchaudio.pipelines as p
names = ["MMS_FA"] + (["WAV2VEC2_ASR_LARGE_LV60K_960H"] if os.environ["BENCH"] == "1" else [])
for name in names:
    getattr(p, name).get_model(dl_kwargs={"weights_only": True})
    print("downloaded", name)
PY

# Cohere: only what inference needs (no fp8 scales, no sample audio/images).
"$VENV/bin/python" - "$MODELS" "$COHERE_REPO" "$COHERE_REV" "$WHISPER_REPO" "$WHISPER_REV" "$BENCH" "$GPU" \
    "$TURBO_REPO" "$TURBO_REV" <<'PY'
import sys
from huggingface_hub import snapshot_download
models, c_repo, c_rev, w_repo, w_rev, bench, gpu, t_repo, t_rev = sys.argv[1:10]
snapshot_download(c_repo, revision=c_rev, local_dir=f"{models}/cohere-transcribe-2.0-nano",
                  allow_patterns=["*.json", "*.jinja", "model.safetensors", "alignment_tokenizer/*"],
                  ignore_patterns=["tests/*", "assets/*"])
print("downloaded cohere-transcribe-2.0-nano")
# global route: the CPU machine uses small.en, the GPU machine large-v3-turbo
if gpu == "1":
    snapshot_download(t_repo, revision=t_rev, local_dir=f"{models}/faster-whisper-large-v3-turbo")
    print("downloaded faster-whisper-large-v3-turbo")
if gpu != "1" or bench == "1":
    snapshot_download(w_repo, revision=w_rev, local_dir=f"{models}/faster-whisper-small.en")
    print("downloaded faster-whisper-small.en")
PY

# The pins above: refuse a file that is not the one we meant, before it is listed in SHA256SUMS.
check_sha() {
    local want="$1" file="$2"
    [ -e "$file" ] || return 0          # this machine does not use that model
    local got
    got="$(sha256sum "$file" | cut -d' ' -f1)"
    if [ "$got" != "$want" ]; then
        echo "install-align.sh: $file has sha256 $got, expected $want; not listing it. Remove it and run again." >&2
        exit 1
    fi
}
check_sha "$SMALL_SHA" "$MODELS/faster-whisper-small.en/model.bin"
check_sha "$TURBO_SHA" "$MODELS/faster-whisper-large-v3-turbo/model.bin"
check_sha "$MMS_FA_SHA" "$MODELS/torch/hub/checkpoints/model.pt"

if [ "$TRANSLATE" -eq 1 ]; then
    echo "== translation models: copying to $MODELS/translate"
    while read -r _ rel; do
        rel="${rel#./}"
        mkdir -p "$MODELS/translate/${rel%/*}"
        # through a temporary name: a half copy is never under the real one
        cp "$TRANSLATE_SRC/$rel" "$MODELS/translate/$rel.part"
        mv "$MODELS/translate/$rel.part" "$MODELS/translate/$rel"
    done < "$TRANSLATE_SUMS"
    ( cd "$MODELS/translate" && sha256sum --check --quiet "$TRANSLATE_SUMS" ) \
        || { echo "install-align.sh: a copied model is damaged; run again." >&2; exit 1; }
fi

# sha256 of the weights: the worker checks this file when it starts and
# refuses to compute (503) when the model on disk no longer matches.
# The translation models are listed from TRANSLATE_SUMS and never hashed from disk: a run without
# --translate must not bless a file that got damaged since.
if [ "$TRANSLATE" -eq 1 ]; then
    TRANSLATE_LINES="$(sed 's|  \./|  ./translate/|' "$TRANSLATE_SUMS")"
else
    TRANSLATE_LINES="$(command grep -E '  \./translate/' "$MODELS/SHA256SUMS" 2>/dev/null || true)"
fi
( cd "$MODELS" && find . -type f ! -path './translate/*' \( -name '*.safetensors' -o -name 'model.bin' -o -name '*.pth' -o -name '*.pt' \) \
    -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS
  if [ -n "$TRANSLATE_LINES" ]; then printf '%s\n' "$TRANSLATE_LINES" >> SHA256SUMS; fi )
find "$MODELS" -type d -exec chmod 755 {} +
find "$MODELS" -type f -exec chmod 644 {} +
du -sh "$VENV" "$MODELS"
