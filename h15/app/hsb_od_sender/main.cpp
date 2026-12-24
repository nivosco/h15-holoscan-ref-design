// SPDX-License-Identifier: MIT
// Copyright (C) 2026 Microchip Technology Inc. and its subsidiaries.
//
// Hailo-15 Holoscan Sensor Bridge sender: sends a raw NV12 frontend stream over HSB and, unless
// disabled, runs Hailo's object detection and tracking pipeline on a frontend stream and publishes
// the detections as protobuf over ZMQ. The pipeline wiring follows the Hailo analytics detection
// case study.

#include "h15_hsb/system_utils.hpp"
#include "hsb_sink_stage.hpp"
#include "sensor_frame_rate_guard.hpp"

#include "hailo_analytics/analytics/ai_models_config.hpp"
#include "hailo_analytics/analytics/analytic_metadata_zmq_sender.hpp"
#include "hailo_analytics/analytics/tiling.hpp"
#include "hailo_analytics/analytics/vision.hpp"
#include "hailo_analytics/pipeline/core/pipeline.hpp"
#include "hailo_analytics/pipeline/core/pipeline_builder.hpp"
#include "hailo_analytics/utils/platform_utils.hpp"
#include "hailo_postprocess_tools/labels/hailo_yolov8n.hpp"
#include "media_library/media_library.hpp"

#include <cxxopts/cxxopts.hpp>

#include <signal.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <iostream>
#include <memory>
#include <optional>
#include <string>
#include <thread>
#include <vector>

using hailo_analytics::pipeline::AppStatus;
using hailo_analytics::pipeline::PipelinePtr;

static constexpr const char *APP_NAME = "h15-hsb-sender";
static constexpr const char *VISION_PIPELINE = "vision_pipeline";
static constexpr const char *TILING_PIPELINE = "tiling_detection_pipeline";
static constexpr const char *METADATA_PIPELINE = "analytic_metadata_sender_pipeline";
static constexpr const char *HSB_STAGE = "hsb_sink";
static constexpr const char *DEFAULT_CONFIG = "/run/h15-hsb/medialib_config.json";
static constexpr const char *DEFAULT_INTERFACE = "eth0";
static constexpr const char *DEFAULT_HSB_STREAM = "sink0";
// h15-hsb-make-config --tiled-detection adds this stream; when it exists, detection runs on it in tiles.
static constexpr const char *TILED_DETECTION_STREAM = "sink1";
static constexpr const char *DEFAULT_ZMQ_PORT = "7000";
static constexpr const char *DEFAULT_TRANSPORT = "coe";
// The Ethernet interrupt is served on CPU 0; the send thread gets a core of its own away from it.
static constexpr const char *DEFAULT_SEND_CPU = "3";
// A real-time send thread starves the frontend threads that share its core and makes the camera
// drop frames, so the send thread uses normal scheduling unless asked otherwise.
static constexpr const char *DEFAULT_SEND_PRIORITY = "0";
// One queued frame: when a send runs late, the next send takes the newest frame instead of an
// older one, which keeps the latency on the host low.
static constexpr size_t HSB_QUEUE_SIZE = 1;
static constexpr size_t METADATA_QUEUE_SIZE = 1;
static constexpr int FULL_FRAME_TILES = 1;
static constexpr int GRID_TILES = 5;
static constexpr double BITS_PER_BYTE = 8.0;
static constexpr double MEGA = 1e6;
static constexpr double PERCENT = 100.0;
static constexpr auto STATS_INTERVAL = std::chrono::seconds(1);
static constexpr auto STOP_POLL_INTERVAL = std::chrono::milliseconds(100);
static constexpr int STOP_SIGNALS[] = {SIGINT, SIGTERM};
// NV12 chroma has half the luma rows, so the frame height must be a multiple of this.
static constexpr uint32_t NV12_HEIGHT_ALIGNMENT = 2;
// A single frame normally sends in about 15 ms. A send blocked this long means the network stack
// holds the socket's buffers and will not release them, so only a fresh process recovers.
static constexpr auto SEND_STALL_TIMEOUT = std::chrono::seconds(5);
// Normal sends take up to about two frame periods; a send this long means the network blocked it.
static constexpr auto BLOCKED_SEND_THRESHOLD = std::chrono::milliseconds(100);

struct DetectionInput
{
    frontend_output_stream_t stream;
    int tiles = FULL_FRAME_TILES;
};

struct AppOptions
{
    std::string config_path;
    HsbTransport transport = HsbTransport::COE;
    std::string interface_name;
    std::string hsb_stream;
    std::string zmq_port;
    int timeout_seconds = 0;
    bool print_stats = false;
    bool detection = true;
    int send_cpu = -1;
    int send_priority = 0;
};

// Written from the signal handler, so it must be lock-free to be async-signal-safe.
static std::atomic<bool> g_stop_requested = false;
static_assert(std::atomic<bool>::is_always_lock_free);

// A second signal of the same kind terminates the process, in case the shutdown hangs.
static void request_stop(int signal_number)
{
    g_stop_requested.store(true);
    struct sigaction default_action = {};
    default_action.sa_handler = SIG_DFL;
    sigemptyset(&default_action.sa_mask);
    sigaction(signal_number, &default_action, nullptr);
}

static bool install_stop_handler()
{
    struct sigaction action = {};
    action.sa_handler = request_stop;
    sigemptyset(&action.sa_mask);
    action.sa_flags = SA_RESTART;
    for (const int signal_number : STOP_SIGNALS)
    {
        if (sigaction(signal_number, &action, nullptr) != 0)
        {
            std::perror("sigaction");
            return false;
        }
    }
    return true;
}

static std::optional<AppOptions> parse_options(int argc, char **argv)
{
    cxxopts::Options parser(APP_NAME, "Hailo-15 object detection + tracking with raw NV12 video over HSB");
    // clang-format off
    parser.add_options()
        ("h,help", "Show this help")
        ("c,config", "Media library configuration", cxxopts::value<std::string>()->default_value(DEFAULT_CONFIG))
        ("t,transport", "HSB transport: coe (Jetson AGX Thor) or roce (RoCEv2 over UDP, development)",
            cxxopts::value<std::string>()->default_value(DEFAULT_TRANSPORT))
        ("i,interface", "Network interface to send from", cxxopts::value<std::string>()->default_value(DEFAULT_INTERFACE))
        ("hsb-stream", "Frontend stream sent over HSB", cxxopts::value<std::string>()->default_value(DEFAULT_HSB_STREAM))
        ("z,zmq-port", "Detection metadata ZMQ publisher port", cxxopts::value<std::string>()->default_value(DEFAULT_ZMQ_PORT))
        ("send-cpu", "CPU the HSB send thread is pinned to (-1: not pinned)",
            cxxopts::value<int>()->default_value(DEFAULT_SEND_CPU))
        ("send-priority", "SCHED_FIFO priority of the HSB send thread (0: normal scheduling)",
            cxxopts::value<int>()->default_value(DEFAULT_SEND_PRIORITY))
        ("s,timeout", "Stop after this many seconds (0: run until interrupted)", cxxopts::value<int>()->default_value("0"))
        ("no-detection", "Send video only: no detection or tracking, the AI accelerator stays idle and "
            "nothing is published on the ZMQ port")
        ("p,print-stats", "Print HSB send statistics every second");
    // clang-format on

    const auto result = parser.parse(argc, argv);
    if (result.count("help"))
    {
        std::cout << parser.help() << std::endl;
        return std::nullopt;
    }

    AppOptions options;
    options.config_path = result["config"].as<std::string>();
    options.interface_name = result["interface"].as<std::string>();
    options.hsb_stream = result["hsb-stream"].as<std::string>();
    options.zmq_port = result["zmq-port"].as<std::string>();
    options.timeout_seconds = result["timeout"].as<int>();
    options.print_stats = result.count("print-stats") > 0;
    options.detection = result.count("no-detection") == 0;
    options.send_cpu = result["send-cpu"].as<int>();
    options.send_priority = result["send-priority"].as<int>();

    const auto transport = result["transport"].as<std::string>();
    if (transport != "coe" && transport != "roce")
    {
        std::cerr << "Unknown transport '" << transport << "'; use coe or roce" << std::endl;
        return std::nullopt;
    }
    options.transport = transport == "coe" ? HsbTransport::COE : HsbTransport::RoCEv2;
    return options;
}

static std::optional<frontend_output_stream_t> find_stream(const std::vector<frontend_output_stream_t> &streams,
                                                           const std::string &stream_id)
{
    const auto match = std::find_if(streams.begin(), streams.end(),
                                    [&stream_id](const auto &stream) { return stream.id == stream_id; });
    if (match == streams.end())
    {
        return std::nullopt;
    }
    return *match;
}

// Detection runs in tiles on the tiled detection stream when the configuration has one, and
// otherwise on the whole HSB frame as one tile.
static DetectionInput select_detection_input(const std::vector<frontend_output_stream_t> &streams,
                                             const frontend_output_stream_t &hsb_stream)
{
    const auto tiled_stream = find_stream(streams, TILED_DETECTION_STREAM);
    if (tiled_stream.has_value())
    {
        return DetectionInput{*tiled_stream, GRID_TILES};
    }
    return DetectionInput{hsb_stream, FULL_FRAME_TILES};
}

static hailo_analytics::analytics::ai_models::model_bundle_t detection_model()
{
    namespace ai_models = hailo_analytics::analytics::ai_models;
    // Same model choice per SoC as the Hailo webserver detection pipeline.
    if (hailo_analytics::utils::get_hailo_architecture() == hailo_analytics::utils::Architecture::Hailo15H)
    {
        return ai_models::YOLOV8S;
    }
    return ai_models::YOLOV8N;
}

static tl::expected<PipelinePtr, AppStatus> create_tiling_pipeline(const DetectionInput &input)
{
    auto tiling_config = hailo_analytics::analytics::tiling::base_config();
    tiling_config.tiling_config.input_width = static_cast<int>(input.stream.width);
    tiling_config.tiling_config.input_height = static_cast<int>(input.stream.height);
    if (input.tiles == FULL_FRAME_TILES)
    {
        tiling_config.tiling_config.bbox_tiles = std::vector<HailoBBox>{HailoBBox(0.0f, 0.0f, 1.0f, 1.0f)};
    }
    hailo_analytics::analytics::ai_models::apply_to(detection_model(), tiling_config.detection_config);
    // One batch per frame: a larger batch makes the accelerator wait for tiles of later frames,
    // which delays the detections and backs up the tiling queue until it drops frames.
    tiling_config.detection_config.ai_config.batch_size = input.tiles;
    tiling_config.detection_config.ai_config.scheduler_threshold = input.tiles;
    tiling_config.tracker_config.enabled = true;
    // The tracker cannot be created without a label map. Hailo's YOLOv8n and YOLOv8s share the
    // person / vehicle / face / license_plate classes.
    tiling_config.tracker_config.labels_map = common::hailo_yolov8n;
    return hailo_analytics::analytics::tiling::generate_tiling_detection_pipeline(TILING_PIPELINE, tiling_config);
}

static tl::expected<PipelinePtr, AppStatus> create_metadata_pipeline(const std::string &zmq_port)
{
    namespace zmq_sender = hailo_analytics::analytics::analytic_metadata_zmq_sender;
    zmq_sender::analytic_metadata_zmq_sender_config_t config;
    config.analytic_metadata_config.queue_size = METADATA_QUEUE_SIZE;
    config.zeromq_config.queue_size = METADATA_QUEUE_SIZE;
    config.zeromq_config.pub_address = "tcp://*:" + zmq_port;
    return zmq_sender::generate_analytic_metadata_zmq_sender_pipeline(METADATA_PIPELINE, config);
}

// Adds the detection and tracking stages and their metadata publisher.
static bool add_detection(hailo_analytics::pipeline::PipelineBuilder &builder, const DetectionInput &input,
                          const std::string &zmq_port)
{
    auto tiling_pipeline = create_tiling_pipeline(input);
    if (!tiling_pipeline.has_value())
    {
        std::cerr << "Failed to create the detection pipeline" << std::endl;
        return false;
    }
    auto metadata_pipeline = create_metadata_pipeline(zmq_port);
    if (!metadata_pipeline.has_value())
    {
        std::cerr << "Failed to create the metadata sender pipeline" << std::endl;
        return false;
    }
    builder.add_stage(tiling_pipeline.value())
        .add_stage(metadata_pipeline.value(), hailo_analytics::pipeline::StageType::SINK);
    builder.connect_frontend(VISION_PIPELINE, input.stream.id, TILING_PIPELINE);
    builder.connect(TILING_PIPELINE, METADATA_PIPELINE);
    return true;
}

static PipelinePtr build_pipeline(MediaLibraryInterfacePtr media_library, const AppOptions &options,
                                  const std::vector<frontend_output_stream_t> &output_streams,
                                  const frontend_output_stream_t &hsb_stream,
                                  const std::optional<DetectionInput> &detection,
                                  std::shared_ptr<HsbSinkStage> &hsb_stage)
{
    // Without any vision outputs no frontend stream is encoded; the HSB and AI streams are
    // connected to their stages below.
    auto vision_config = hailo_analytics::analytics::vision::base_vision_config(output_streams);
    vision_config.outputs.clear();
    auto vision_pipeline =
        hailo_analytics::analytics::vision::generate_vision_pipeline(media_library, VISION_PIPELINE, vision_config);
    if (!vision_pipeline.has_value())
    {
        std::cerr << "Failed to create the vision pipeline" << std::endl;
        return nullptr;
    }

    auto source_ip = h15_hsb::get_interface_ipv4(options.interface_name);
    if (!source_ip.has_value())
    {
        std::cerr << "No IPv4 address on " << options.interface_name << std::endl;
        return nullptr;
    }
    const HsbSinkConfig hsb_config{
        .transport = options.transport,
        .source_ip = *source_ip,
        .width = hsb_stream.width,
        .height = hsb_stream.height,
        .fps = hsb_stream.target_fps,
        .send_cpu = options.send_cpu,
        .send_priority = options.send_priority,
    };
    hsb_stage = std::make_shared<HsbSinkStage>(HSB_STAGE, hsb_config, HSB_QUEUE_SIZE);

    hailo_analytics::pipeline::PipelineBuilder builder;
    builder.add_stage(vision_pipeline.value(), hailo_analytics::pipeline::StageType::SOURCE)
        .add_stage(hsb_stage, hailo_analytics::pipeline::StageType::SINK);
    builder.connect_frontend(VISION_PIPELINE, options.hsb_stream, HSB_STAGE);
    if (detection.has_value() && !add_detection(builder, *detection, options.zmq_port))
    {
        return nullptr;
    }
    return builder.build(APP_NAME, true);
}

static void print_stats(const HsbSinkStats &stats, std::chrono::duration<double> elapsed, double cpu_seconds)
{
    const double seconds = elapsed.count();
    const double average_us =
        stats.frames_sent ? std::chrono::duration<double, std::micro>(stats.send_time_total).count() / stats.frames_sent
                          : 0.0;
    std::printf("fps=%.1f  Mbit/s=%.1f  send_avg_us=%.0f  send_max_us=%.0f  skipped=%llu  not_sent=%llu  "
                "errors=%llu  backoff_drops=%llu  bad_buffers=%llu  cpu=%.0f%%\n",
                stats.frames_sent / seconds, stats.bytes_sent * BITS_PER_BYTE / MEGA / seconds, average_us,
                std::chrono::duration<double, std::micro>(stats.send_time_max).count(),
                static_cast<unsigned long long>(stats.frames_skipped),
                static_cast<unsigned long long>(stats.frames_not_sent),
                static_cast<unsigned long long>(stats.send_errors),
                static_cast<unsigned long long>(stats.frames_dropped_in_backoff),
                static_cast<unsigned long long>(stats.bad_buffers), PERCENT * cpu_seconds / seconds);
    std::fflush(stdout);
}

// Frames the sensor produced, including those dropped before or during sending.
static uint64_t count_sensor_frames(const HsbSinkStats &stats)
{
    return stats.frames_sent + stats.frames_not_sent + stats.send_errors + stats.frames_dropped_in_backoff +
           stats.frames_skipped + stats.bad_buffers;
}

// The send thread cannot be stopped while it is blocked in the kernel, so the process exits
// without the normal shutdown and the service starts a new one.
static void exit_if_send_stalled(const HsbSinkStage &hsb_stage)
{
    const auto send_duration = hsb_stage.current_send_duration();
    if (send_duration < SEND_STALL_TIMEOUT)
    {
        return;
    }
    std::printf("HSB send blocked for %.0f s; exiting so the sender can be restarted\n",
                std::chrono::duration<double>(send_duration).count());
    std::fflush(stdout);
    std::_Exit(EXIT_FAILURE);
}

// While a send is blocked the frame queue drops frames before they are counted, so the frame
// count of that interval does not reflect the camera rate.
static bool send_was_blocked(const HsbSinkStats &stats, const HsbSinkStage &hsb_stage)
{
    return stats.send_time_max >= BLOCKED_SEND_THRESHOLD || hsb_stage.current_send_duration() >= BLOCKED_SEND_THRESHOLD;
}

static void update_frame_rate_guard(SensorFrameRateGuard &frame_rate_guard, const HsbSinkStats &stats,
                                    const HsbSinkStage &hsb_stage, std::chrono::duration<double> elapsed)
{
    if (send_was_blocked(stats, hsb_stage))
    {
        frame_rate_guard.discard_window();
        return;
    }
    frame_rate_guard.update(count_sensor_frames(stats), elapsed);
}

// Returns false if a stop was requested before the deadline.
static bool sleep_until_unless_stopped(std::chrono::steady_clock::time_point deadline)
{
    while (!g_stop_requested.load())
    {
        const auto now = std::chrono::steady_clock::now();
        if (now >= deadline)
        {
            return true;
        }
        const std::chrono::steady_clock::duration remaining = deadline - now;
        std::this_thread::sleep_for(std::min<std::chrono::steady_clock::duration>(remaining, STOP_POLL_INTERVAL));
    }
    return false;
}

static void wait_for_stop(const AppOptions &options, HsbSinkStage &hsb_stage, SensorFrameRateGuard &frame_rate_guard)
{
    const auto start = std::chrono::steady_clock::now();
    auto interval_start = start;
    double interval_cpu_start = h15_hsb::process_cpu_seconds();
    while (sleep_until_unless_stopped(interval_start + STATS_INTERVAL))
    {
        const auto now = std::chrono::steady_clock::now();
        const HsbSinkStats stats = hsb_stage.take_stats();
        const double cpu_now = h15_hsb::process_cpu_seconds();
        update_frame_rate_guard(frame_rate_guard, stats, hsb_stage, now - interval_start);
        exit_if_send_stalled(hsb_stage);
        if (options.print_stats)
        {
            print_stats(stats, now - interval_start, cpu_now - interval_cpu_start);
        }
        interval_start = now;
        interval_cpu_start = cpu_now;
        if (options.timeout_seconds > 0 && now - start >= std::chrono::seconds(options.timeout_seconds))
        {
            break;
        }
    }
}

static bool is_valid_hsb_stream(const frontend_output_stream_t &stream)
{
    return stream.width > 0 && stream.height > 0 && stream.height % NV12_HEIGHT_ALIGNMENT == 0 && stream.target_fps > 0;
}

static int stop_and_shutdown(const PipelinePtr &pipeline, const MediaLibraryInterfacePtr &media_library, int exit_code)
{
    if (pipeline->stop() != AppStatus::SUCCESS)
    {
        std::cerr << "Failed to stop the pipeline cleanly" << std::endl;
        exit_code = EXIT_FAILURE;
    }
    media_library->shutdown();
    return exit_code;
}

int main(int argc, char **argv)
{
    auto options = parse_options(argc, argv);
    if (!options.has_value())
    {
        return EXIT_FAILURE;
    }

    if (!install_stop_handler())
    {
        return EXIT_FAILURE;
    }

    auto media_library_expected = MediaLibrary::create();
    if (!media_library_expected.has_value())
    {
        std::cerr << "Failed to create the media library" << std::endl;
        return EXIT_FAILURE;
    }
    MediaLibraryInterfacePtr media_library = media_library_expected.value();
    if (media_library->initialize(options->config_path) != media_library_return::MEDIA_LIBRARY_SUCCESS)
    {
        std::cerr << "Failed to initialize the media library from " << options->config_path << std::endl;
        return EXIT_FAILURE;
    }

    auto output_streams = media_library->get_frontend_output_streams();
    if (!output_streams.has_value())
    {
        std::cerr << "Failed to read the frontend output streams" << std::endl;
        return EXIT_FAILURE;
    }
    auto hsb_stream = find_stream(output_streams.value(), options->hsb_stream);
    if (!hsb_stream.has_value())
    {
        std::cerr << "Frontend stream '" << options->hsb_stream << "' does not exist in " << options->config_path
                  << std::endl;
        return EXIT_FAILURE;
    }
    if (!is_valid_hsb_stream(*hsb_stream))
    {
        std::cerr << "Frontend stream '" << options->hsb_stream << "' is " << hsb_stream->width << "x"
                  << hsb_stream->height << " @ " << hsb_stream->target_fps
                  << " fps; it needs a non-zero size with an even height and a non-zero frame rate" << std::endl;
        return EXIT_FAILURE;
    }

    std::optional<DetectionInput> detection;
    if (options->detection)
    {
        detection = select_detection_input(output_streams.value(), *hsb_stream);
    }
    std::shared_ptr<HsbSinkStage> hsb_stage;
    PipelinePtr pipeline =
        build_pipeline(media_library, *options, output_streams.value(), *hsb_stream, detection, hsb_stage);
    if (!pipeline)
    {
        return EXIT_FAILURE;
    }

    std::printf("%s: %ux%u NV12 @ %u fps over %s from %s\n", APP_NAME, hsb_stream->width, hsb_stream->height,
                hsb_stream->target_fps, options->transport == HsbTransport::COE ? "COE" : "RoCEv2",
                options->interface_name.c_str());
    if (detection.has_value())
    {
        std::printf("%s: detection on %s (%ux%u) in %d tile(s), results on ZMQ port %s\n", APP_NAME,
                    detection->stream.id.c_str(), detection->stream.width, detection->stream.height, detection->tiles,
                    options->zmq_port.c_str());
    }
    else
    {
        std::printf("%s: detection off\n", APP_NAME);
    }
    SensorFrameRateGuard frame_rate_guard(hsb_stream->target_fps);
    if (pipeline->start() != AppStatus::SUCCESS)
    {
        std::cerr << "Failed to start the pipeline" << std::endl;
        return stop_and_shutdown(pipeline, media_library, EXIT_FAILURE);
    }
    // With gyro stabilization enabled, the media library replaces the SIGINT and SIGTERM handlers when it
    // configures the frontend, so the stop handler is installed again once the pipeline runs.
    if (!install_stop_handler())
    {
        return stop_and_shutdown(pipeline, media_library, EXIT_FAILURE);
    }
    wait_for_stop(*options, *hsb_stage, frame_rate_guard);
    return stop_and_shutdown(pipeline, media_library, EXIT_SUCCESS);
}
