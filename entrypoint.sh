#!/bin/bash
# Container entrypoint: prepare model assets, then hand over to the ROS launch file.
# Mode logic lives in src/object_detection/launch/object_detection.launch.py.
set -eo pipefail

# Only run in the boot in which the feature manager started the container. Docker's restart:
# on-failure also starts a container at power-on if it was still running at power-off; exit 0 then,
# which on-failure does not retry. Crash restarts within the same boot keep the matching id.
BOOT_ID="$(cat /proc/sys/kernel/random/boot_id)"
if [ "${START_BOOT_ID:-}" != "${BOOT_ID}" ]; then
    echo "Object detection not started: START_BOOT_ID '${START_BOOT_ID:-}' is not this boot (${BOOT_ID})."
    echo "Start it from the feature manager, or manually with"
    echo "  START_BOOT_ID=\$(cat /proc/sys/kernel/random/boot_id) docker compose up -d"
    exit 0
fi

# Source ROS environments
source /opt/ros/humble/setup.bash
source /opt/ros_ws/install/setup.bash
source "${ISAAC_ROS_WS}/install/setup.bash"

YOLO_MODEL="${YOLO_MODEL:-yolov8n}"     # yolov8n/s/m/l/x or a custom model in isaac_ros_assets/models/yolov8
RUN_MODE="${RUN_MODE:-composite}"       # standalone / composite / bag
VIS_MODE="${VIS_MODE:-sparse}"          # sparse / full / none
DETECTOR="${DETECTOR:-yolov8}"          # yolov8 (80 COCO classes) / nanoowl (open vocabulary text query)
NANOOWL_QUERY="${NANOOWL_QUERY:-a person, a dog, a potted plant}"
NANOOWL_THRESHOLD="${NANOOWL_THRESHOLD:-0.25}"
# Hugging Face cache on the mounted assets folder, so the OWL-ViT weights survive container rebuilds
export HF_HOME="${HF_HOME:-${ISAAC_ROS_WS}/isaac_ros_assets/huggingface}"

echo "=============================================="
echo "  Object Detection Container Startup"
echo "  Detector: ${DETECTOR}"
echo "  Mode:  ${RUN_MODE}"
if [ "${DETECTOR}" = "nanoowl" ]; then
    echo "  Query: ${NANOOWL_QUERY}"
else
    echo "  Model: ${YOLO_MODEL}"
fi
echo "  Vis:   ${VIS_MODE}"
echo "=============================================="

if [ "${DETECTOR}" = "nanoowl" ]; then
    bash "${ISAAC_ROS_WS}/setup_nanoowl_assets.sh"
else
    bash "${ISAAC_ROS_WS}/setup_yolo_v8_assets.sh" "${YOLO_MODEL}"
fi

# ros2 launch exits with 0 even when the launch file shut down because a critical node died,
# which would keep Docker's restart: on-failure from restarting the container. So it runs as a
# child: docker stop is forwarded to it (clean shutdown, exit code kept), and if the launch ends
# on its own the container exits with 1.
stopping=""
forward() { stopping=1; kill -s "$1" "${launch_pid}" 2>/dev/null || true; }
trap 'forward TERM' TERM
trap 'forward TERM' INT   # background jobs start with SIGINT ignored, TERM always works
ros2 launch object_detection object_detection.launch.py \
    run_mode:="${RUN_MODE}" \
    vis_mode:="${VIS_MODE}" \
    model:="${YOLO_MODEL}" \
    detector:="${DETECTOR}" \
    nanoowl_query:="${NANOOWL_QUERY}" \
    nanoowl_threshold:="${NANOOWL_THRESHOLD}" \
    use_sim_time:="${USE_SIM_TIME:-false}" &
launch_pid=$!
rc=0
while kill -0 "${launch_pid}" 2>/dev/null; do
    wait "${launch_pid}" && rc=0 || rc=$?   # returns early when a trapped signal arrives
done
if [ -z "${stopping}" ]; then
    echo "Launch ended without docker stop (exit ${rc}): exiting with 1 so Docker restarts the container"
    exit 1
fi
exit "${rc}"
