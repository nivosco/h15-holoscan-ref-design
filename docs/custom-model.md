# Running your own detection model

The sender ships with Hailo's YOLOv8 detector (YOLOv8s on Hailo-15H, YOLOv8n on Hailo-15L),
trained on four classes: `person`, `vehicle`, `face` and `license_plate`. It is there to show
the data path. For a robot, replace it with a model trained on the objects the robot has to
find, such as pallets, tools, docking markers or parts.

The steps follow the Hailo Media Library 1.13.0 sources. They have not been validated end to
end with a custom model in this design.

## What the model must look like

| Property | Requirement |
|---|---|
| Format | HEF compiled for the board's SoC: Hailo-15H and Hailo-15L need separate files |
| Input | NV12, 640x384. The sender scales the whole 720p frame to this size |
| Output | Detections from HailoRT's built-in NMS (an output whose name contains `nms_postprocess`) |

Train the model, then compile it with the Hailo Dataflow Compiler or the
[Hailo Model Zoo](https://github.com/hailo-ai/hailo_model_zoo).

## Same network and classes, new weights

If you retrained the shipped network and kept its name, input size and four classes, no
rebuild is needed:

1. Copy the HEF to the board, keeping the original file name:
   `/home/root/custom/shared/resources/hailo_yolov8s_384_640.hef` on Hailo-15H, or
   `hailo_yolov8n_384_640.hef` on Hailo-15L.
2. Add this line to `/etc/default/h15-hsb-sender`:

   ```sh
   export HAILO_HEF_ROOT=/home/root/custom
   ```

3. Run `/etc/init.d/h15-hsb-sender restart`.

The network name inside the HEF must also be unchanged, because the post-processing looks
the output up by that name.

## New classes or a different network

1. Copy the HEF and a label file to the board, for example to `/home/root/apps/custom/`. The
   label file is JSON. Class numbers start at 1, so the first label is a placeholder:

   ```json
   {
       "detection_threshold": 0.4,
       "max_boxes": 200,
       "labels": ["unlabeled", "pallet", "forklift", "dock_marker"]
   }
   ```

   Keep `max_boxes`: the detection threshold is applied only when it is set.

2. In `h15/app/hsb_od_sender/main.cpp`, return your model from `detection_model()`. Paths are
   relative to `/home/root/apps`. The `filter` function is the generic post-processing: it
   reads the labels from the JSON file and accepts any output with HailoRT NMS.

   ```cpp
   static constexpr hailo_analytics::analytics::ai_models::model_bundle_t CUSTOM_MODEL = {
       .hef_relative = "custom/my_model.hef",
       .post_so_relative = hailo_analytics::analytics::ai_models::YOLO_HAILORTPP_POST_SO,
       .post_function_name = "filter",
       .post_config_relative = "custom/my_model.json",
   };
   ```

3. In `create_tiling_pipeline()`, give the tracker the same classes. It takes the published
   class names from this map, not from the JSON file:

   ```cpp
   tiling_config.tracker_config.labels_map =
       std::map<uint8_t, std::string>{{1, "pallet"}, {2, "forklift"}, {3, "dock_marker"}};
   ```

4. Rebuild the image and flash it, as in [building.md](building.md). Flashing replaces
   `/home/root`, so copy the model files again afterwards or add them to the image.

If the model has another input size, also set `tiling_config.tiling_config.output_width` and
`output_height` in `create_tiling_pipeline()`.

## On the host

Nothing changes. Each detection message carries the class name as text, so the viewer shows
new classes without an update. To give a class its own box color, add it to `LABEL_COLORS` in
`thor/frame_overlay.py`.

A slower model raises the detection latency. If it cannot keep up with 30 inferences per
second, some frames are skipped by the detector. The video is sent through its own queue.
