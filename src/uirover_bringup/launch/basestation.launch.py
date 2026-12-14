from doctest import OutputChecker
from launch import LaunchDescription 
import launch
from launch.actions import ExecuteProcess, IncludeLaunchDescription
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch_ros.actions import Node
from launch_ros.substitutions import FindPackageShare
from launch.substitutions import PathJoinSubstitution


def generate_launch_description():
    launch_description_list = []
    
    zenoh_config = PathJoinSubstitution(
        [FindPackageShare("uirover_bringup"), "config", "zenoh_basestation.config.json"]
    )

    # Zenoh Bridge
    # https://zenoh.io/blog/2021-09-28-iac-experiences-from-the-trenches/
    launch_description_list.append(
        Node(
            package="rmw_zenoh_cpp",
            executable="rmw_zenohd",
            output="both"
        )
    )
    
    # Operator HUD: receives the camera streams (udp 5000/5001) itself, so the
    # standalone gstreamer_sink windows must not run alongside it.
    launch_description_list.append(
        Node(
            package="uirover_basestation",
            executable="rover_hud",
            name="rover_hud",
            output="both",
            parameters=[{
                "fullscreen": False,
            }]
        )
    )

    launch_description_list.append(
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource(
                PathJoinSubstitution([
                    FindPackageShare("uirover_basestation"),
                    "launch",
                    "mapproxy.launch.py"
                ])
            )
        )
    )
        

    launch_description_list.append(
        Node(
            name="joy",
            
            package="joy",
            executable="game_controller_node",

        )
    )
    
    launch_description_list.append(
        Node(
            package='foxglove_bridge',
            executable='foxglove_bridge',
            name='foxglove_bridge'
        )
    )

    return LaunchDescription(launch_description_list)
