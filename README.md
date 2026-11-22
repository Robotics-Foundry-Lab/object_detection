# ISAAC-ROS Object Detection Container

This repository provides a ROS 2–based object‑detection container using Isaac ROS YOLOv8 [NVIDIA-ROS-Object-Detection](https://nvidia-isaac-ros.github.io/v/release-3.2/repositories_and_packages/isaac_ros_object_detection/isaac_ros_yolov8/index.html). 

- automatic model download + ONNX export for yolov8n/s/m/l/x

- standalone mode (camera + detection in one container)

- composite mode (camera in the realsense container, detection in this one)

- bag mode (detection on the looping Isaac ROS quickstart rosbag, no camera needed)

For constrained GPUs, use the smaller `yolov8n` model. `yolov8s` can trigger CUDA OOMs on lower-VRAM Jetson or desktop GPUs even though it is the default in some older examples.

## 🚀 Quick Start

Build and run the container with the defaults (`yolov8n`, `composite`, `sparse`):
```bash
cd .devcontainer
docker compose up --build
```
Pick a different configuration per run without editing any file:
```bash
RUN_MODE=standalone docker compose up
RUN_MODE=bag VIS_MODE=full docker compose up
YOLO_MODEL=yolov8s VIS_MODE=none docker compose up
```
Variables set in the shell apply only to that command. Without them, the defaults from `docker-compose.yml` apply. To change the defaults permanently, edit them there (`${RUN_MODE:-composite}` etc.).

`export RUN_MODE=bag` keeps the value for the whole terminal session, until `unset RUN_MODE`. Scripts can pass the variables via the environment of the `docker compose` process, e.g. `subprocess.run([...], env=...)` in Python.

Check which values Compose will use without starting anything:
```bash
RUN_MODE=bag docker compose config | grep -E "RUN_MODE|VIS_MODE|YOLO_MODEL"
```

## 🧩 How it starts

1. [entrypoint.sh](entrypoint.sh) sources ROS and runs [setup_yolo_v8_assets.sh](setup_yolo_v8_assets.sh), which makes sure the model exists (downloading and exporting it if needed).
2. It then `exec`s [object_detection.launch.py](src/object_detection/launch/object_detection.launch.py), which contains all mode logic.

The visualizer and the image republisher respawn automatically if they crash. If the Isaac ROS container (camera + YOLOv8), the NanoOWL node or the bag player dies, the launch shuts down, [entrypoint.sh](entrypoint.sh) exits with 1 and Docker restarts the container (`restart: on-failure`). `ros2 launch` itself would exit with 0 there, which Docker does not restart.

The launch file can also be used directly inside the container:
```bash
ros2 launch object_detection object_detection.launch.py --show-args
ros2 launch object_detection object_detection.launch.py run_mode:=bag vis_mode:=full model:=yolov8n
```
After changing anything in `src/`, rebuild with `./build.sh`.

## ⚙️ Configuration

DETECTOR

    yolov8  → Isaac ROS YOLOv8, 80 fixed COCO classes (default)
    nanoowl → NanoOWL (OWL-ViT B/32 in TensorRT), open vocabulary: detects whatever NANOOWL_QUERY names

NANOOWL_QUERY / NANOOWL_THRESHOLD (only for `DETECTOR=nanoowl`)

    comma-separated text query, default "a person, a dog, a potted plant"
    score threshold for every label, default 0.25 (adjustable live, see below)

YOLO_MODEL (only for `DETECTOR=yolov8`)

    yolov8n (default, lower memory usage)
    yolov8s, yolov8m, yolov8l, yolov8x (larger, need more VRAM)
    <custom> (must be placed manually, see below)

RUN_MODE

    standalone → RealSense camera + rectification + detection + visualization in this container
    composite  → detection only, expects /image_rect + /camera_info_rect from another container (default)
    bag        → detection on the looping quickstart rosbag (publishes /image_rect itself)

VIS_MODE (only for `DETECTOR=yolov8`; NanoOWL always draws all query labels)

    sparse → displays only persons, dogs and potted plants (default)
    full   → displays all classes
    none   → no visualizer

The detection node always publishes all found classes on /detections_output, VIS_MODE only affects /yolov8_processed_image (and its /compressed version).

## 🦉 NanoOWL (open-vocabulary detection)

```bash
DETECTOR=nanoowl NANOOWL_QUERY="a person, a backpack, an open door" docker compose up
```
Change the query at runtime without a restart (the text embeddings are recomputed once per query):
```bash
ros2 topic pub --once /nanoowl/query std_msgs/String "data: 'a person, a red chair'"
ros2 topic pub --once /nanoowl/threshold std_msgs/Float32 "data: 0.3"
```
The threshold matters a lot: OWL-ViT reports many weak hits (0.1-0.2, parts of objects, look-alikes) that come and go from frame to frame, while real objects scored 0.3-0.5 in a test. At 0.1 the number of boxes changed in 139 of 224 frames, at 0.25 in 12. Scores depend on the wording of the query, so raise the threshold when boxes flicker and lower it when objects are missed. The node adds "a"/"an" to labels without an article, because OWL-ViT learned from captions: for the same camera image "Person" scored 0.11 and "a person" 0.36 (case does not matter). Labels that start with a determiner, or are one word ending in "s" (taken as a plural), are used as typed. Both are also in the feature manager's Detection tab.
- Subscribes /image_rect (from the RealSense in `standalone`, from the Navigation container in `composite`, from the rosbag in `bag`).
- Publishes /detections_output (`vision_msgs/Detection2DArray`, boxes in /image_rect pixels; `class_id` is the query label text, not a COCO index) and /nanoowl_processed_image (+ /compressed, whitelisted in the foxglove bridge).
- Node: [nanoowl_detector.py](src/object_detection/object_detection/nanoowl_detector.py). It always works on the newest image and logs its rate every 10 s.

On first start [setup_nanoowl_assets.sh](setup_nanoowl_assets.sh) downloads the OWL-ViT weights into `isaac_ros_assets/huggingface/`, exports the image encoder to ONNX on the CPU and builds `isaac_ros_assets/models/nanoowl/owl_image_encoder_patch32.engine` with `trtexec`. The build needs several GB of memory: it once froze the Jetson while YOLOv8 was running next to it, so the script refuses to build with less than 3.5 GB available (`NANOOWL_MIN_AVAILABLE_MB`). Do the first start with Navigation and YOLOv8 stopped. Even then TensorRT often runs out of GPU memory mid-build (on 2026-11-22, 7 of 8 attempts failed with 3.9 GB available, ~2 min each); a failed attempt exits the container and Docker retries automatically until the engine exists. After that, starts take ~15 s.

Measured on the Orin 8 GB: ~50 ms per image, ~15 Hz with the RealSense in `standalone` mode. Only the TensorRT engine runs on the GPU: the text encoder (needed only when the query changes, < 0.5 s) stays on the CPU without the unused vision tower. Loading the full model to the GPU ran out of memory next to the RealSense pipeline. On the Jetson, a CUDA out-of-memory error in PyTorch shows up as `NVML_SUCCESS == r INTERNAL ASSERT FAILED`. Overlapping boxes of the same label are merged by NMS (`nms_iou` parameter, default 0.5).

The image ships the Jetson CUDA build of torch 2.8 (jetson-ai-lab index) plus pinned `torch2trt`, `nanoowl` and `transformers==4.46.3`, see the [Dockerfile](.devcontainer/Dockerfile).

## 📁 Asset Management

The container expects model assets in:
```
${ISAAC_ROS_WS}/isaac_ros_assets/models/yolov8/
```
For yolov8n/s/m/l/x the container automatically:

- downloads the Isaac ROS quickstart assets once (rosbag for `RUN_MODE=bag`)
- downloads `<model>.pt` from ultralytics and exports it to `<model>.onnx`
- builds the TensorRT engine `<model>.plan` with `trtexec` (about 8 minutes for yolov8n on the Jetson)

The engine is built before launch on purpose: letting Isaac ROS build it while the pipeline is running runs out of memory on the Jetson.

Custom models

For any other model name, place
```
<model>.onnx
<model>.plan   (optional, built with trtexec on first start if missing)
```
into `isaac_ros_assets/models/yolov8/` and set `YOLO_MODEL=<model>`. If the file is missing, the container exits with an error.

## 🧠 Runtime Modes
Standalone Mode

Runs:

- RealSense camera pipeline
- YOLOv8 inference
- Visualization node
- Image republisher

Useful for development or running on a single machine.

Composite Mode

Runs only:

- YOLOv8 inference
- Visualization node
- Image republisher

Assumes another container publishes camera topics.

Bag Mode

Same as composite, plus `ros2 bag play --loop` of the quickstart rosbag as the image source. Useful for testing detection without the robot's camera. Note that the bag publishes /image_rect on the shared host network.

```mermaid
flowchart TD
    %% CAMERA PIPELINE
    A[RealSense Camera Node<br/>Publishes:<br/>/camera/color/image_raw<br/>/camera/color/camera_info]

    B[Rectification Node<br/>realsense_mono_rect<br/>Publishes:<br/>/image_rect]

    %% YOLO INFERENCE
    C[YOLOv8 Inference Node<br/>isaac_ros_yolov8<br/>Publishes:<br/>/detections<br/>/yolov8_processed_image]

    %% VISUALIZATION
    D[Visualizer<br/>isaac_ros_yolov8_visualizer.py<br/>Subscribes:<br/>/detections<br/>/yolov8_processed_image]

    %% REPUBLISHER
    E[Image Republisher<br/>image_transport<br/>Publishes:<br/>/yolov8_processed_image/compressed]

    %% FLOWS
    A -->|/camera/color/image_raw<br/>/camera/color/camera_info| B
    B -->|/image_rect| C
    C -->|/detections<br/>/yolov8_processed_image| D
    C -->|/yolov8_processed_image| E
```