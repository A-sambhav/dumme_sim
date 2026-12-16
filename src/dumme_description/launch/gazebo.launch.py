import os
from pathlib import Path

from ament_index_python.packages import get_package_share_directory

from launch import LaunchDescription
from launch.actions import (
    DeclareLaunchArgument,
    IncludeLaunchDescription,
    SetEnvironmentVariable,
)
from launch.substitutions import Command, LaunchConfiguration, PythonExpression
from launch.launch_description_sources import PythonLaunchDescriptionSource

from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


# Shelf top height in worlds/dumme_wall_world.sdf (keep the two equal).
WALL_MOUNT_Z = "0.45"


def generate_launch_description():

    dumme_description = get_package_share_directory(
        "dumme_description"
    )

    model_arg = DeclareLaunchArgument(
        name="model",
        default_value=os.path.join(
            dumme_description,
            "urdf",
            "dumme_description.urdf.xacro",
        ),
        description="Absolute path to robot URDF/Xacro file",
    )

    wall = LaunchConfiguration("wall")
    wall_arg = DeclareLaunchArgument(
        name="wall",
        default_value="False",
        description="Put Dumm-E on its 3D-printed wall shelf (dumme_wall_world.sdf)",
    )

    default_world = os.path.join(dumme_description, "worlds", "dumme_world.sdf")
    wall_world = os.path.join(dumme_description, "worlds", "dumme_wall_world.sdf")
    world_arg = DeclareLaunchArgument(
        name="world",
        default_value=PythonExpression(
            ["'", wall_world, "' if '", wall, "' == 'True' else '", default_world, "'"]
        ),
        description="SDF world (default has the Bambu Lab A1 printer); 'empty.sdf' for none",
    )

    # package share parent -> package:// meshes, <share>/models -> model://bambu_a1.
    # Fortress reads IGN_GAZEBO_RESOURCE_PATH, Garden+ reads GZ_SIM_RESOURCE_PATH.
    resource_path = os.pathsep.join(
        [
            str(Path(dumme_description).parent.resolve()),
            os.path.join(dumme_description, "models"),
        ]
    )
    gazebo_resource_path = SetEnvironmentVariable(
        name="GZ_SIM_RESOURCE_PATH", value=resource_path
    )
    ign_resource_path = SetEnvironmentVariable(
        name="IGN_GAZEBO_RESOURCE_PATH", value=resource_path
    )

    ros_distro = os.environ["ROS_DISTRO"]

    is_ignition = "True" if ros_distro == "humble" else "False"

    physics_engine = (
        ""
        if ros_distro == "humble"
        else "--physics-engine gz-physics-bullet-featherstone-plugin"
    )

    robot_description = ParameterValue(
        Command(
            [
                "xacro ",
                LaunchConfiguration("model"),
                " is_sim:=True",
                " is_ignition:=",
                is_ignition,
                " mount_z:=",
                PythonExpression(["'", WALL_MOUNT_Z, "' if '", wall, "' == 'True' else '0.0'"]),
            ]
        ),
        value_type=str,
    )

    robot_state_publisher_node = Node(
        package="robot_state_publisher",
        executable="robot_state_publisher",
        output="screen",
        parameters=[
            {
                "robot_description": robot_description,
                "use_sim_time": True,
            }
        ],
    )

    gazebo = IncludeLaunchDescription(
        PythonLaunchDescriptionSource(
            [
                os.path.join(
                    get_package_share_directory("ros_gz_sim"),
                    "launch",
                ),
                "/gz_sim.launch.py",
            ]
        ),
        launch_arguments=[
            (
                "gz_args",
                [
                    " -v 4 -r ",
                    LaunchConfiguration("world"),
                    " ",
                    physics_engine,
                ],
            )
        ],
    )

    gz_spawn_entity = Node(
        package="ros_gz_sim",
        executable="create",
        output="screen",
        arguments=[
            "-topic",
            "robot_description",
            "-name",
            "dumme",
        ],
    )

    gz_ros2_bridge = Node(
        package="ros_gz_bridge",
        executable="parameter_bridge",
        output="screen",
        arguments=[
            "/clock@rosgraph_msgs/msg/Clock[gz.msgs.Clock",
            "/camera/image_raw@sensor_msgs/msg/Image[gz.msgs.Image",
            "/camera/camera_info@sensor_msgs/msg/CameraInfo[gz.msgs.CameraInfo",
        ],
    )

    return LaunchDescription(
        [
            model_arg,
            wall_arg,
            world_arg,
            gazebo_resource_path,
            ign_resource_path,
            robot_state_publisher_node,
            gazebo,
            gz_spawn_entity,
            gz_ros2_bridge,
        ]
    )