// std lib
#include <chrono>
#include <cmath>
#include <memory>
#include <string>

// ros
#include "rclcpp/rclcpp.hpp"
#include "rclcpp/publisher.hpp"
#include "std_msgs/msg/string.hpp" 

// opencv
#include <opencv2/core.hpp>
#include <opencv2/videoio.hpp>
#include <opencv2/aruco.hpp>

// https://trepo.tuni.fi/bitstream/handle/10024/149126/VechtomovVladimir.pdf?sequence=2
// Very useful paper about optimization of H264 parameters for low latency streaming

using namespace std::chrono_literals;

class GStreamerNode : public rclcpp::Node {
public:
    GStreamerNode() : Node("gstreamer_stream_source") {

        // declare aruco topic
        this->create_publisher<std_msgs::msg::String>("aruco_marker", rclcpp::QoS(10));

        auto param_desc_port = rcl_interfaces::msg::ParameterDescriptor{};
        param_desc_port.description = "UDP port to stream video to.";
        auto param_desc_host = rcl_interfaces::msg::ParameterDescriptor{};
        param_desc_host.description = "UDP host to stream video to.";
        auto param_desc_device = rcl_interfaces::msg::ParameterDescriptor{};
        param_desc_device.description = "Video device to stream from.";
        auto param_desc_framerate = rcl_interfaces::msg::ParameterDescriptor{};
        param_desc_framerate.description = "Framerate of the video stream.";
        auto param_desc_width = rcl_interfaces::msg::ParameterDescriptor{};
        param_desc_width.description = "Width of the video stream.";
        auto param_desc_height = rcl_interfaces::msg::ParameterDescriptor{};
        param_desc_height.description = "Height of the video stream.";
        auto param_desc_bitrate = rcl_interfaces::msg::ParameterDescriptor{};
        param_desc_bitrate.description = "gstreamer x264enc bitrate in Kbit/s. No effect on the ROS2 topic.";
        auto param_desc_publish_topic = rcl_interfaces::msg::ParameterDescriptor{};
        param_desc_publish_topic.description = "Publish the video stream to a ROS2 topic.";
        auto param_desc_publish_topic_name = rcl_interfaces::msg::ParameterDescriptor{};
        param_desc_publish_topic_name.description = "Name of the ROS2 topic to publish to.";
        auto param_desc_dictionary = rcl_interfaces::msg::ParameterDescriptor{};
        param_desc_dictionary.description = "aruco dictionary to use for marker detection.";
        param_desc_dictionary.additional_constraints = "Valid options are: DICT_4X4_50, DICT_4X4_100, DICT_4X4_250, DICT_4X4_1000, DICT_5X5_50, DICT_5X5_100, DICT_5X5_250, DICT_5X5_1000, DICT_6X6_50, DICT_6X6_100, DICT_6X6_250, DICT_6X6_1000, DICT_7X7_50, DICT_7X7_100, DICT_7X7_250, DICT_7X7_1000, DICT_ARUCO_ORIGINAL";



        this->declare_parameter("port", 5000, param_desc_port);
        this->declare_parameter("host", "0.0.0.0", param_desc_host);
        this->declare_parameter("device", "/dev/video0", param_desc_device);
        this->declare_parameter("framerate", 30.0, param_desc_framerate);
        this->declare_parameter("width", 1920, param_desc_width);
        this->declare_parameter("height", 1080, param_desc_height);
        this->declare_parameter("bitrate", 2048, param_desc_bitrate);
        this->declare_parameter("publish_topic", false, param_desc_publish_topic); // TODO unimplemented
        this->declare_parameter("publish_topic_name", "camera_stream", param_desc_publish_topic_name); // TODO unimplemented
        this->declare_parameter("dictionary", "DICT_4X4_100", param_desc_dictionary);
        this->declare_parameter("invert", false);
        auto param_desc_active = rcl_interfaces::msg::ParameterDescriptor{};
        param_desc_active.description =
            "Send frames before any /active_camera message arrives. After that, only the "
            "camera named on /active_camera (see camera_selector) sends frames.";
        active_ = this->declare_parameter("active_on_start", true, param_desc_active);

        // Only the selected camera uses datalink bandwidth. The capture keeps running
        // so switching back only waits for the next keyframe.
        active_camera_sub = this->create_subscription<std_msgs::msg::String>(
            "/active_camera", rclcpp::QoS(1).reliable().transient_local(),
            [this](const std_msgs::msg::String& msg) {
                bool active = msg.data == this->get_name();
                if (active != active_) {
                    RCLCPP_INFO(this->get_logger(), active ? "Selected: streaming." : "Deselected: not streaming.");
                }
                active_ = active;
            });

        start_stream();

        auto cb_restart_stream = [this](const rclcpp::Parameter& p) {
            RCLCPP_INFO(
                this->get_logger(), "Received an update to parameter \"%s\" of type %s",
                p.get_name().c_str(),
                p.get_type_name().c_str()
            );

            RCLCPP_INFO(this->get_logger(), "Restarting camera stream.");
            end_stream();
            start_stream();
        };

        param_subscriber = std::make_shared<rclcpp::ParameterEventHandler>(this);

        cb_handle_dictionary = param_subscriber->add_parameter_callback("dictionary", cb_restart_stream);
        cb_handle_bitrate = param_subscriber->add_parameter_callback("bitrate", cb_restart_stream);
        cb_handle_port = param_subscriber->add_parameter_callback("port", cb_restart_stream);
        cb_handle_host = param_subscriber->add_parameter_callback("host", cb_restart_stream);
        cb_handle_device = param_subscriber->add_parameter_callback("device", cb_restart_stream);
        cb_invert = param_subscriber->add_parameter_callback("invert", cb_restart_stream);

    }

    ~GStreamerNode() {
        end_stream();
    }

    void start_stream() {

        std::string dictionary = this->get_parameter("dictionary").as_string();
        std::string device = this->get_parameter("device").as_string();
        std::string host = this->get_parameter("host").as_string();
        int bitrate = this->get_parameter("bitrate").as_int();
        int port = this->get_parameter("port").as_int();
        double framerate = this->get_parameter("framerate").as_double();
        int width = this->get_parameter("width").as_int();
        int height = this->get_parameter("height").as_int();
        bool invert = this->get_parameter("invert").as_bool();

        set_aruco_dict(dictionary);

        // The resolution must be pinned here: without a caps filter v4l2src picks the
        // camera's own preferred mode, which is not necessarily width x height.
        // Framerate is deliberately left out of the v4l2src caps - cameras only offer
        // a few discrete rates per mode (the See3CAM_CU27 only does 100fps MJPG), so
        // asking for an arbitrary one fails negotiation. videorate throttles instead.
        std::string pipeline_video_capture = "v4l2src device="
            + device
            + " ! image/jpeg,width=" + std::to_string(width)
            + ",height=" + std::to_string(height)
            + " ! jpegdec ! videorate ! video/x-raw,framerate="
            + std::to_string(std::lround(framerate)) + "/1"
            + " ! queue max-size-buffers=1 leaky=downstream"
            + " ! videoconvert ! video/x-raw,format=BGR ! appsink drop=1 max-buffers=1 sync=false";

        std::string pipeline_video_writer = "appsrc ! videoconvert ! x264enc tune=zerolatency key-int-max=15 insert-vui=1 speed-preset=veryfast bitrate="
            + std::to_string(bitrate)
            + " ! video/x-h264,profile=main ! rtph264pay pt=96 config-interval=-1 ! udpsink host="
            + host
            + " port="
            + std::to_string(port);

        cap = cv::VideoCapture(pipeline_video_capture, cv::CAP_GSTREAMER);

        if (!cap.isOpened()) {
            RCLCPP_ERROR(this->get_logger(), "Failed to open camera on %s.", device.c_str());
            return;
        }

        // Size the writer from a real frame rather than from the parameters. The appsrc
        // caps must match the buffers actually pushed into it - if they disagree the
        // pipeline still runs and reports no error, but streams a sheared image.
        if (!cap.read(frame) || frame.empty()) {
            RCLCPP_ERROR(this->get_logger(), "Failed to read an initial frame from %s.", device.c_str());
            cap.release();
            return;
        }

        cv::Size frame_size = frame.size();
        stream_size = frame_size;

        if (frame_size != cv::Size(width, height)) {
            RCLCPP_WARN(
                this->get_logger(),
                "Camera negotiated %dx%d instead of the requested %dx%d.",
                frame_size.width, frame_size.height, width, height
            );
        }

        writer = cv::VideoWriter(pipeline_video_writer, cv::CAP_GSTREAMER, 0, framerate, frame_size, true);

        if (!writer.isOpened()) {
            RCLCPP_ERROR(this->get_logger(), "Failed to open writer.");
            cap.release();
            return;
        }

        auto timer_callback = [this]() -> void {
            this->process_frame();
            };

        timer = this->create_wall_timer(1ms, timer_callback);

        RCLCPP_INFO(this->get_logger(), "Camera stream started.");
    }

    void end_stream() {
        cap.release();
        writer.release();
        RCLCPP_INFO(this->get_logger(), "Camera stream ended.");
    }

    void process_frame() {
        cap >> frame;
        if (frame.empty()) {
            RCLCPP_ERROR(this->get_logger(), "Failed to capture frame.");
            return;
        }

        // Pushing a frame whose size disagrees with the appsrc caps corrupts the stream
        // silently, so drop it rather than send a sheared image downstream.
        if (frame.size() != stream_size) {
            RCLCPP_ERROR(
                this->get_logger(),
                "Frame size %dx%d does not match the stream size %dx%d, dropping frame.",
                frame.cols, frame.rows, stream_size.width, stream_size.height
            );
            return;
        }

        if (!active_) {
            return;  // not the selected camera: keep capturing, send nothing
        }

        // detect and draw aruco markers. 6 lines of code - god bless opencv
        // https://docs.opencv.org/4.6.0/d5/dae/tutorial_aruco_detection.html
        std::vector<int> ids;
        std::vector<std::vector<cv::Point2f> > corners;
        cv::aruco::detectMarkers(frame, aruco_dictionary, corners, ids);
        if (ids.size() > 0) {
            cv::aruco::drawDetectedMarkers(frame, corners, ids, cv::Scalar(255, 0, 0));
        }

        writer << frame;
    }


private:
    cv::Mat frame;
    cv::Size stream_size;
    cv::VideoCapture cap;
    cv::VideoWriter writer;
    cv::Ptr<cv::aruco::Dictionary> aruco_dictionary;

    bool active_ = true;
    rclcpp::Subscription<std_msgs::msg::String>::SharedPtr active_camera_sub;

    std::shared_ptr<rclcpp::ParameterEventHandler> param_subscriber;
    std::shared_ptr<rclcpp::ParameterCallbackHandle> cb_handle_dictionary;
    std::shared_ptr<rclcpp::ParameterCallbackHandle> cb_handle_bitrate;
    std::shared_ptr<rclcpp::ParameterCallbackHandle> cb_handle_port;
    std::shared_ptr<rclcpp::ParameterCallbackHandle> cb_handle_host;
    std::shared_ptr<rclcpp::ParameterCallbackHandle> cb_handle_device;
    std::shared_ptr<rclcpp::ParameterCallbackHandle> cb_invert;


    rclcpp::TimerBase::SharedPtr timer;


    void set_aruco_dict(const std::string& dictionary) {
        if (dictionary == "DICT_4X4_50") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_4X4_50);
        }
        else if (dictionary == "DICT_4X4_100") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_4X4_100);
        }
        else if (dictionary == "DICT_4X4_250") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_4X4_250);
        }
        else if (dictionary == "DICT_4X4_1000") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_4X4_1000);
        }
        else if (dictionary == "DICT_5X5_50") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_5X5_50);
        }
        else if (dictionary == "DICT_5X5_100") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_5X5_100);
        }
        else if (dictionary == "DICT_5X5_250") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_5X5_250);
        }
        else if (dictionary == "DICT_5X5_1000") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_5X5_1000);
        }
        else if (dictionary == "DICT_6X6_50") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_6X6_50);
        }
        else if (dictionary == "DICT_6X6_100") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_6X6_100);
        }
        else if (dictionary == "DICT_6X6_250") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_6X6_250);
        }
        else if (dictionary == "DICT_6X6_1000") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_6X6_1000);
        }
        else if (dictionary == "DICT_7X7_50") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_7X7_50);
        }
        else if (dictionary == "DICT_7X7_100") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_7X7_100);
        }
        else if (dictionary == "DICT_7X7_250") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_7X7_250);
        }
        else if (dictionary == "DICT_7X7_1000") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_7X7_1000);
        }
        else if (dictionary == "DICT_ARUCO_ORIGINAL") {
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_ARUCO_ORIGINAL);
        }
        else {
            RCLCPP_ERROR(this->get_logger(), "Invalid aruco dictionary. Using default (DICT_4X4_250).");
            aruco_dictionary = cv::aruco::getPredefinedDictionary(cv::aruco::DICT_4X4_250);
            return;
        }
    }

};

int main(int argc, char* argv[]) {
    rclcpp::init(argc, argv);
    rclcpp::spin(std::make_shared<GStreamerNode>());
    rclcpp::shutdown();
    return 0;
}
