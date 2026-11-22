#!/bin/bash
# Makes sure the NanoOWL image encoder engine exists:
#   ${ISAAC_ROS_WS}/isaac_ros_assets/models/nanoowl/<name>.onnx and <name>.engine
# Usage: setup_nanoowl_assets.sh [hf_model]   (default: $NANOOWL_MODEL or google/owlvit-base-patch32)
#
# The Hugging Face weights are cached in $HF_HOME (set by entrypoint.sh to isaac_ros_assets).
# The ONNX export runs on the CPU so it does not compete for GPU memory. The TensorRT build is
# done here before launch, like for YOLOv8: building inside the running pipeline runs out of
# memory on the Jetson. Even standalone it needs several GB, so it refuses to start when the
# robot is short on memory (it froze the Jetson once while YOLOv8 was running next to it).
set -euo pipefail

NANOOWL_MODEL="${1:-${NANOOWL_MODEL:-google/owlvit-base-patch32}}"
MODEL_DIR="${ISAAC_ROS_WS}/isaac_ros_assets/models/nanoowl"
NAME="owl_image_encoder_${NANOOWL_MODEL##*-}"   # google/owlvit-base-patch32 -> ..._patch32
ONNX="${MODEL_DIR}/${NAME}.onnx"
ENGINE="${MODEL_DIR}/${NAME}.engine"
MIN_AVAILABLE_MB="${NANOOWL_MIN_AVAILABLE_MB:-3500}"

if [ -f "${ENGINE}" ]; then
    echo "NanoOWL engine found: ${ENGINE}"
    # The node loads the HF weights for the text encoder itself (downloads them if missing)
    exit 0
fi

available_mb=$(awk '/MemAvailable/ {print int($2 / 1024)}' /proc/meminfo)
if [ "${available_mb}" -lt "${MIN_AVAILABLE_MB}" ]; then
    echo "ERROR: Only ${available_mb} MB memory available, building the NanoOWL engine needs"
    echo "about ${MIN_AVAILABLE_MB} MB. Stop other GPU containers (Navigation, YOLOv8) for the"
    echo "first start, or override with NANOOWL_MIN_AVAILABLE_MB."
    exit 1
fi

mkdir -p "${MODEL_DIR}"
if [ ! -f "${ONNX}" ]; then
    echo "Exporting ${NANOOWL_MODEL} image encoder to ONNX (downloads the weights on first use)..."
    python3 -c "from nanoowl.owl_predictor import OwlPredictor; \
OwlPredictor('${NANOOWL_MODEL}', device='cpu').export_image_encoder_onnx('${ONNX}.tmp', onnx_opset=16)"
    mv "${ONNX}.tmp" "${ONNX}"
fi

image_size=$(python3 -c "from nanoowl.owl_predictor import _owl_get_image_size as s; print(s('${NANOOWL_MODEL}'))")
# The build regularly hits CUDA OOM on the 8 GB Jetson (7 of 8 attempts failed with ~3.9 GB
# available). Page cache counts as "available" but is not handed to the GPU allocator fast enough,
# so drop it first (works in the privileged container). A failed build exits the container and
# Docker retries it (restart: on-failure).
sync && echo 3 > /proc/sys/vm/drop_caches || echo "WARNING: could not drop page caches"
echo "Building TensorRT engine ${NAME}.engine (takes several minutes)..."
/usr/src/tensorrt/bin/trtexec \
    --onnx="${ONNX}" \
    --saveEngine="${ENGINE}.tmp" \
    --fp16 --shapes="image:1x3x${image_size}x${image_size}" \
    --memPoolSize=workspace:512M --skipInference \
    | grep -E "Engine built|PASSED|FAILED|ERROR|\[E\]"
mv "${ENGINE}.tmp" "${ENGINE}"
