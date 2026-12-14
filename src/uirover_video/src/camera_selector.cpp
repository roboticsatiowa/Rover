// Chooses which camera streams video so only one stream uses datalink bandwidth.
//
//   service  /select_camera  uirover_msgs/srv/SelectCamera   (camera node name)
//   topic    /active_camera  std_msgs/String, latched (transient local)
//
// Each camera_stream node subscribes to /active_camera and only sends frames
// while its node name matches. The topic is latched, so camera nodes and the
// basestation HUD that start later still receive the current selection.

#include <algorithm>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

#include "rclcpp/rclcpp.hpp"
#include "std_msgs/msg/string.hpp"
#include "uirover_msgs/srv/select_camera.hpp"

using SelectCamera = uirover_msgs::srv::SelectCamera;

class CameraSelector : public rclcpp::Node {
public:
    CameraSelector() : Node("camera_selector") {
        cameras_ = this->declare_parameter<std::vector<std::string>>(
            "cameras", std::vector<std::string>{"camera_0", "camera_1"});
        active_ = this->declare_parameter<std::string>("initial_camera", "camera_0");

        if (cameras_.empty()) {
            throw std::invalid_argument("parameter 'cameras' must list at least one camera");
        }
        if (!is_known(active_)) {
            RCLCPP_WARN(this->get_logger(), "initial_camera '%s' is not in cameras, using '%s'.",
                        active_.c_str(), cameras_.front().c_str());
            active_ = cameras_.front();
        }

        publisher_ = this->create_publisher<std_msgs::msg::String>(
            "/active_camera", rclcpp::QoS(1).reliable().transient_local());

        service_ = this->create_service<SelectCamera>(
            "/select_camera",
            [this](const std::shared_ptr<SelectCamera::Request> request,
                   std::shared_ptr<SelectCamera::Response> response) {
                if (!is_known(request->camera)) {
                    response->success = false;
                    response->message = "unknown camera '" + request->camera + "'";
                } else {
                    if (request->camera != active_) {
                        RCLCPP_INFO(this->get_logger(), "Switching video from %s to %s.",
                                    active_.c_str(), request->camera.c_str());
                        active_ = request->camera;
                        publish();
                    }
                    response->success = true;
                    response->message = "streaming " + active_;
                }
                response->active_camera = active_;
            });

        publish();
        RCLCPP_INFO(this->get_logger(), "Active camera: %s", active_.c_str());
    }

private:
    bool is_known(const std::string& name) const {
        return std::find(cameras_.begin(), cameras_.end(), name) != cameras_.end();
    }

    void publish() {
        std_msgs::msg::String msg;
        msg.data = active_;
        publisher_->publish(msg);
    }

    std::vector<std::string> cameras_;
    std::string active_;
    rclcpp::Publisher<std_msgs::msg::String>::SharedPtr publisher_;
    rclcpp::Service<SelectCamera>::SharedPtr service_;
};

int main(int argc, char* argv[]) {
    rclcpp::init(argc, argv);
    rclcpp::spin(std::make_shared<CameraSelector>());
    rclcpp::shutdown();
    return 0;
}
