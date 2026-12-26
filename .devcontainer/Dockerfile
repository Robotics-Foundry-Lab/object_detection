# The tag contains a hash: the x86_64 image for the simulation has a different one
ARG BASE_IMAGE=nvcr.io/nvidia/isaac/ros:aarch64-ros2_humble_adc428c7077de4984a00b63c55903b0a
FROM ${BASE_IMAGE}

# Set up auto-source of workspace for ros user
ENV ISAAC_ROS_WS=/workspaces/object_detection

# Install host setup script
COPY install_realsense.sh /usr/local/bin/install_realsense.sh
RUN bash /usr/local/bin/install_realsense.sh

# Install yolo assets setup script
# (the entrypoint runs the mounted copy in /workspaces/object_detection instead, so edits apply without a rebuild)
COPY setup_yolo_v8_assets.sh /usr/local/bin/setup_yolo_v8_assets.sh
RUN chmod +x /usr/local/bin/setup_yolo_v8_assets.sh

RUN mkdir -p /opt/ros_ws/src
WORKDIR /opt/ros_ws/src

# Clone the exact ROS wrapper version
# Clone the repo without checking out HEAD
RUN git clone https://github.com/IntelRealSense/realsense-ros.git /opt/ros_ws/src/realsense-ros && \
    cd /opt/ros_ws/src/realsense-ros && \
    git checkout tags/4.51.1

RUN rm -f /etc/apt/sources.list.d/yarn.list

# Build the workspace, but ignore librealsense2 packages as they are built locally in the correct version
WORKDIR /opt/ros_ws/

RUN /bin/bash -c "source /opt/ros/humble/setup.bash && \
                  apt-get update --allow-releaseinfo-change && \
                  rosdep update && \
                  rosdep install --from-paths src --ignore-src -r -y --skip-keys='librealsense2 librealsense2-dev librealsense2-utils' && \
                  colcon build --symlink-install --executor sequential --cmake-args '-DCMAKE_BUILD_TYPE=RelWithDebInfo' '-DCMAKE_EXPORT_COMPILE_COMMANDS=On' '-DNVBLOX_ENABLE_REALSENSE=ON'"

RUN apt-get update --allow-releaseinfo-change \
    && apt-get install -y \
    ros-humble-isaac-ros-detectnet ros-humble-isaac-ros-yolov8 ros-humble-isaac-ros-tensor-rt \
    ros-humble-isaac-ros-dnn-image-encoder ros-humble-isaac-ros-triton ros-humble-isaac-ros-examples ros-humble-isaac-ros-realsense \
    curl jq tar \
    && rm -rf /var/lib/apt/lists/*

# torch/torchvision must be the Jetson CUDA builds (the pypi wheels pulled in by ultralytics have no
# CUDA on the Jetson). 2.8 is the last version whose torch.onnx.export defaults to the TorchScript
# exporter that NanoOWL's ONNX export relies on. The jetson-ai-lab index mirrors pypi for the rest.
# packaging>=24: the preinstalled 21.3 breaks setuptools for the legacy setup.py installs below.
RUN pip3 install --index-url https://pypi.jetson-ai-lab.io/jp6/cu126 \
    torch==2.8.0 torchvision==0.23.0 ultralytics onnx "numpy<2" \
    transformers==4.46.3 "packaging>=24"

# NanoOWL + torch2trt (runs the TensorRT image encoder engine), pinned to tested commits.
# --no-build-isolation: torch2trt's setup.py imports torch and tensorrt. tensorrt cannot load
# during docker build (libnvdla_compiler.so is only mounted by the nvidia runtime) and setup.py
# only reads its version, so it is replaced by a stub. torch2trt itself is first imported at
# container start, where the runtime provides the library.
ARG TORCH2TRT_COMMIT=4e820ae31b4e35d59685935223b05b2e11d47b03
ARG NANOOWL_COMMIT=fb553dee4c58f8c53ec2bf01f355a54648e67dbd
RUN git clone https://github.com/NVIDIA-AI-IOT/torch2trt.git /tmp/torch2trt \
    && git -C /tmp/torch2trt checkout ${TORCH2TRT_COMMIT} \
    && sed -i 's/^import tensorrt$/import types; tensorrt = types.SimpleNamespace(__version__="10.7")/' \
        /tmp/torch2trt/setup.py \
    && git clone https://github.com/NVIDIA-AI-IOT/nanoowl.git /tmp/nanoowl \
    && git -C /tmp/nanoowl checkout ${NANOOWL_COMMIT} \
    && pip3 install --no-deps --no-build-isolation /tmp/torch2trt /tmp/nanoowl \
    && rm -rf /tmp/torch2trt /tmp/nanoowl \
    && python3 -c "import nanoowl.owl_predictor"

RUN echo "source /opt/ros/humble/setup.bash" >> /root/.bashrc
ARG WORKSPACE
RUN echo "source /opt/ros_ws/install/setup.bash" >> ~/.bashrc

# Add fancy colors to bash for root user
SHELL ["/bin/bash", "-c"]
RUN cat <<'EOF' >> /root/.bashrc
# ---- colorful root prompt ----
if command -v dircolors >/dev/null 2>&1; then
  eval "$(dircolors -b)"
fi
export PS1="\[\e[1;31m\]\u@\h \[\e[1;34m\]\w \[\e[0m\]# "
EOF
