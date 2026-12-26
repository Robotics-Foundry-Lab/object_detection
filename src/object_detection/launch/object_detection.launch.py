"""
Object detection bringup: Isaac ROS YOLOv8 or NanoOWL + visualizer + compressed image republisher.

detector:
    yolov8      Isaac ROS YOLOv8, 80 COCO classes, annotated image on /yolov8_processed_image
    nanoowl     NanoOWL (OWL-ViT), open vocabulary: detects whatever nanoowl_query names,
                annotated image on /nanoowl_processed_image. Change the query at runtime with
                ros2 topic pub --once /nanoowl/query std_msgs/String "data: 'a person, a chair'"

run_mode:
    standalone  RealSense camera + rectification + YOLOv8 in this container
    composite   YOLOv8 only, /image_rect + /camera_info_rect come from another container
    bag         YOLOv8 fed by the looping Isaac ROS quickstart rosbag (no camera needed)

vis_mode (yolov8 only; nanoowl always draws all query labels):
    sparse      draw only person, dog and potted plant
    full        draw all classes
    none        no visualizer / annotated image

Example:
    ros2 launch object_detection object_detection.launch.py run_mode:=bag vis_mode:=full
"""

import os

from launch import LaunchDescription
from launch.actions import (DeclareLaunchArgument, ExecuteProcess, IncludeLaunchDescription,
                            LogInfo, OpaqueFunction, RegisterEventHandler, Shutdown)
from launch.event_handlers import OnProcessExit
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node, SetParameter
from launch_ros.substitutions import FindPackageShare

ISAAC_ROS_WS = os.environ.get('ISAAC_ROS_WS', '/workspaces/object_detection')
MODEL_DIR = os.path.join(ISAAC_ROS_WS, 'isaac_ros_assets', 'models', 'yolov8')
NANOOWL_DIR = os.path.join(ISAAC_ROS_WS, 'isaac_ros_assets', 'models', 'nanoowl')
NANOOWL_MODEL = 'google/owlvit-base-patch32'
NANOOWL_ENGINE = os.path.join(NANOOWL_DIR, 'owl_image_encoder_patch32.engine')
QUICKSTART_DIR = os.path.join(ISAAC_ROS_WS, 'isaac_ros_assets', 'isaac_ros_yolov8')

# Isaac ROS launch fragments per detector and run mode (NanoOWL runs as its own node, Isaac ROS
# only provides the camera for it)
FRAGMENTS = {
    'yolov8': {'standalone': 'realsense_mono_rect,yolov8', 'composite': 'yolov8', 'bag': 'yolov8'},
    'nanoowl': {'standalone': 'realsense_mono_rect', 'composite': None, 'bag': None},
}
INTERFACE_SPECS = {
    'standalone': os.path.join(ISAAC_ROS_WS, 'realsense_specs.json'),
    'composite': os.path.join(ISAAC_ROS_WS, 'realsense_specs.json'),
    'bag': os.path.join(QUICKSTART_DIR, 'quickstart_interface_specs.json'),
}

# (package, executable) of the visualizer for each vis mode
VISUALIZERS = {
    'sparse': ('object_detection', 'yolov8_sparse_visualizer'),
    'full': ('isaac_ros_yolov8', 'isaac_ros_yolov8_visualizer.py'),
    'none': None,
}


def launch_setup(context):
    run_mode = LaunchConfiguration('run_mode').perform(context)
    vis_mode = LaunchConfiguration('vis_mode').perform(context)
    model = LaunchConfiguration('model').perform(context)
    detector = LaunchConfiguration('detector').perform(context)

    model_info = f' model={model}' if detector == 'yolov8' else ''
    actions = [LogInfo(
        msg=f'detector={detector} run_mode={run_mode} vis_mode={vis_mode}{model_info}')]
    critical = []

    fragments = FRAGMENTS[detector][run_mode]
    if fragments:
        actions.append(IncludeLaunchDescription(
            PythonLaunchDescriptionSource(os.path.join(
                FindPackageShare('isaac_ros_examples').perform(context),
                'launch', 'isaac_ros_examples.launch.py')),
            launch_arguments={
                'launch_fragments': fragments,
                'interface_specs_file': INTERFACE_SPECS[run_mode],
                'model_file_path': os.path.join(MODEL_DIR, f'{model}.onnx'),
                'engine_file_path': os.path.join(MODEL_DIR, f'{model}.plan'),
            }.items(),
        ))
    if run_mode == 'bag':
        bag_player = ExecuteProcess(
            cmd=['ros2', 'bag', 'play', '--loop', os.path.join(QUICKSTART_DIR, 'quickstart.bag')],
            output='screen',
        )
        critical.append(bag_player)
        actions.append(bag_player)

    if detector == 'nanoowl':
        # Not respawned: loading takes ~30 s and a crash is usually a GPU OOM, so let Docker
        # restart the whole container instead
        nanoowl = Node(
            package='object_detection', executable='nanoowl_detector', output='screen',
            parameters=[{
                'model': NANOOWL_MODEL,
                'image_encoder_engine': NANOOWL_ENGINE,
                'query': LaunchConfiguration('nanoowl_query').perform(context),
                'threshold': float(LaunchConfiguration('nanoowl_threshold').perform(context)),
                'draw': True,  # vis_mode is a YOLOv8 setting
            }],
        )
        critical.append(nanoowl)
        actions.append(nanoowl)
        processed_image = '/nanoowl_processed_image'
    else:
        if VISUALIZERS[vis_mode]:
            package, executable = VISUALIZERS[vis_mode]
            actions.append(Node(package=package, executable=executable, output='screen',
                                respawn=True, respawn_delay=2.0))
        processed_image = '/yolov8_processed_image'

    if detector == 'nanoowl' or vis_mode != 'none':
        actions.append(Node(
            package='image_transport', executable='republish',
            name=f'{processed_image[1:]}_republisher',
            arguments=['raw', 'compressed'],
            remappings=[('in', processed_image),
                        ('out/compressed', f'{processed_image}/compressed')],
            parameters=[{'out.jpeg_quality': 80}],  # prefix is the publisher's base topic 'out'
            output='screen', respawn=True, respawn_delay=2.0,
        ))

    # Visualizer and republisher respawn on their own. If the Isaac ROS container (camera +
    # YOLOv8), the NanoOWL node or the bag player dies, shut everything down so Docker restarts
    # the container instead of leaving it running half-broken.
    def shutdown_if_critical(event, context):
        if context.is_shutdown:  # processes exiting because of an ongoing shutdown
            return None
        executable = getattr(event.action, 'node_executable', None)
        if event.action in critical or executable == 'component_container_mt':
            return [Shutdown(reason=f'{event.action.name} exited with code {event.returncode}')]
        return None

    actions.append(RegisterEventHandler(OnProcessExit(on_exit=shutdown_if_critical)))
    return actions


def generate_launch_description():
    return LaunchDescription([
        DeclareLaunchArgument('detector', default_value='yolov8', choices=list(FRAGMENTS),
                              description='yolov8 (COCO classes) or nanoowl (open vocabulary)'),
        DeclareLaunchArgument('run_mode', default_value='composite',
                              choices=list(INTERFACE_SPECS),
                              description='Where the camera images come from'),
        DeclareLaunchArgument('vis_mode', default_value='sparse', choices=list(VISUALIZERS),
                              description='Which detections are drawn into the annotated image'),
        DeclareLaunchArgument('model', default_value='yolov8n',
                              description=f'YOLOv8 model, expects <model>.onnx in {MODEL_DIR}'),
        DeclareLaunchArgument('nanoowl_query', default_value='a person, a dog, a potted plant',
                              description='Comma-separated NanoOWL text query (initial value)'),
        DeclareLaunchArgument('nanoowl_threshold', default_value='0.25',
                              description='NanoOWL score threshold for every query label'),
        DeclareLaunchArgument('use_sim_time', default_value='false',
                              description='true with the simulator (/clock)'),
        SetParameter(name='use_sim_time', value=LaunchConfiguration('use_sim_time')),
        OpaqueFunction(function=launch_setup),
    ])
