#!/usr/bin/env python3
"""
Open-vocabulary object detection with NanoOWL (OWL-ViT image encoder in TensorRT).

Subscribes:
    image_rect        sensor_msgs/Image, any encoding cv_bridge can convert to rgb8
    nanoowl/query     std_msgs/String, comma-separated text query, e.g. "a person, a red chair"
    nanoowl/threshold std_msgs/Float32, minimum score of a detection (0.01-0.99)
Publishes:
    nanoowl/active_query      std_msgs/String (transient local), the query in use, comma-separated
    nanoowl/active_threshold  std_msgs/Float32 (transient local), the threshold in use
    detections_output         vision_msgs/Detection2DArray, class_id = query label (text)
    nanoowl_processed_image   sensor_msgs/Image (bgr8), detections drawn into the camera image

Parameters:
    model                 Hugging Face OWL-ViT model name
    image_encoder_engine  TensorRT engine of the image encoder (built by setup_nanoowl_assets.sh)
    query                 initial comma-separated query
    threshold             initial score threshold applied to every label. OWL-ViT gives weak
                          hits of 0.1-0.2 that come and go from frame to frame; real objects
                          scored 0.3-0.5 in tests, so 0.25 removes most of the flicker
    nms_iou               overlapping boxes of the same label above this IoU are merged
                          (OWL-ViT has no NMS of its own), 1.0 disables it
    draw                  publish nanoowl_processed_image
"""

import time

import cv2
import cv_bridge
import PIL.Image
import rclpy
import torch
from nanoowl.owl_predictor import OwlEncodeTextOutput, OwlPredictor
from rclpy.node import Node
from torchvision.ops import batched_nms
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from sensor_msgs.msg import Image
from std_msgs.msg import Float32, String
from vision_msgs.msg import Detection2D, Detection2DArray, ObjectHypothesisWithPose

BOX_COLOR = (0, 255, 0)
TEXT_COLOR = (255, 0, 255)


# Labels that already start with one of these are used as they are
DETERMINERS = {'a', 'an', 'the', 'some', 'two', 'three', 'many', 'my', 'this', 'that'}


def parse_query(query):
    """'a person, a dog,' -> ['a person', 'a dog']"""
    return [label.strip() for label in query.strip('][()').split(',') if label.strip()]


def to_prompt(label):
    """Add an article: 'Person' -> 'a Person', 'apple' -> 'an apple'.

    OWL-ViT learned from image captions. A bare noun scores far lower: on the robot camera
    'Person' scored ~0.11 and 'a person' ~0.36 for the same image (case does not matter, the
    tokenizer lowercases). Labels with a determiner and likely plurals ('chairs') stay unchanged.
    """
    words = label.split()
    if words[0].lower() in DETERMINERS or (len(words) == 1 and label.lower().endswith('s')):
        return label
    return ('an ' if label[0].lower() in 'aeiou' else 'a ') + label


def load_predictor(model, engine_path):
    """Load OWL-ViT with the TensorRT image encoder, using as little GPU memory as possible.

    The image encoder (vision tower + box/class heads) runs entirely in the TensorRT engine, so
    the PyTorch model is only needed for the text encoder, and that only runs when the query
    changes. It stays on the CPU without its vision tower; only the engine and the small
    pre/post-processing tensors go to the GPU. Loading the full model to the GPU first ran out of
    memory next to the RealSense pipeline.

    A failed engine load only logs a TensorRT error and leaves a module without execution
    context, so it is checked here.
    """
    predictor = OwlPredictor(model, device='cpu')
    del predictor.model.owlvit.vision_model
    predictor.device = 'cuda'
    predictor.mesh_grid = predictor.mesh_grid.cuda()
    predictor.box_bias = predictor.box_bias.cuda()
    predictor.image_preprocessor = predictor.image_preprocessor.cuda()
    encoder = OwlPredictor.load_image_encoder_engine(engine_path)
    if getattr(encoder.base_module, 'context', None) is None:
        raise RuntimeError(f'Could not load the TensorRT engine {engine_path}, see the TensorRT '
                           'errors above (usually out of GPU memory)')
    predictor.image_encoder_engine = encoder
    return predictor


def encode_text(predictor, labels):
    """Run the text encoder on the CPU (see load_predictor), return the embeddings on the GPU."""
    inputs = predictor.processor(text=labels, return_tensors='pt')
    text_outputs = predictor.model.owlvit.text_model(inputs['input_ids'],
                                                     inputs['attention_mask'])
    embeds = predictor.model.owlvit.text_projection(text_outputs[1])
    return OwlEncodeTextOutput(text_embeds=embeds.to('cuda'))


class NanoOwlDetector(Node):

    def __init__(self):
        super().__init__('nanoowl_detector')
        self.declare_parameter('model', 'google/owlvit-base-patch32')
        self.declare_parameter('image_encoder_engine', '')
        self.declare_parameter('query', 'a person, a dog, a potted plant')
        self.declare_parameter('threshold', 0.25)
        self.declare_parameter('draw', True)
        self.declare_parameter('nms_iou', 0.5)

        model = self.get_parameter('model').value
        engine = self.get_parameter('image_encoder_engine').value
        self._draw = bool(self.get_parameter('draw').value)
        self._nms_iou = float(self.get_parameter('nms_iou').value)

        # Latched, so late subscribers (the feature manager web UI) see the current settings
        latched = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        self._active_query_pub = self.create_publisher(String, 'nanoowl/active_query', latched)
        self._active_threshold_pub = self.create_publisher(
            Float32, 'nanoowl/active_threshold', latched)
        self._set_threshold(self.get_parameter('threshold').value)

        self.get_logger().info(f'Loading {model} with image encoder engine {engine}')
        self._predictor = load_predictor(model, engine)
        self._set_query(self.get_parameter('query').value)

        self._bridge = cv_bridge.CvBridge()
        self._detections_pub = self.create_publisher(Detection2DArray, 'detections_output', 10)
        if self._draw:
            self._image_pub = self.create_publisher(Image, 'nanoowl_processed_image', 10)
        self.create_subscription(String, 'nanoowl/query', self._query_callback, 10)
        self.create_subscription(Float32, 'nanoowl/threshold',
                                 lambda msg: self._set_threshold(msg.data), 10)
        # Depth 1: inference is slower than the camera, always work on the newest image
        self.create_subscription(Image, 'image_rect', self._image_callback,
                                 QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT))

        self._frames = 0
        self._busy_time = 0.0
        self.create_timer(10.0, self._log_rate)
        self.get_logger().info('NanoOWL detector ready')

    def _set_query(self, query):
        labels = parse_query(query)
        if not labels:
            self.get_logger().warn(f'Ignoring empty query {query!r}')
            return
        with torch.inference_mode():
            prompts = [to_prompt(label) for label in labels]
            self._text_encodings = encode_text(self._predictor, prompts)
        self._labels = labels
        self._active_query_pub.publish(String(data=', '.join(labels)))
        self.get_logger().info(f'Query: {labels}, encoded as {prompts}')

    def _set_threshold(self, threshold):
        threshold = float(threshold)
        if not 0.01 <= threshold <= 0.99:
            self.get_logger().warn(f'Ignoring threshold {threshold}, must be within 0.01-0.99')
            return
        self._threshold = round(threshold, 3)
        self._active_threshold_pub.publish(Float32(data=self._threshold))
        self.get_logger().info(f'Threshold: {self._threshold}')

    def _query_callback(self, msg):
        self._set_query(msg.data)

    def _image_callback(self, msg):
        start = time.monotonic()
        rgb = self._bridge.imgmsg_to_cv2(msg, desired_encoding='rgb8')
        labels, text_encodings = self._labels, self._text_encodings

        with torch.inference_mode():
            output = self._predictor.predict(
                image=PIL.Image.fromarray(rgb),
                text=labels,
                text_encodings=text_encodings,
                threshold=[self._threshold] * len(labels),
                pad_square=True,  # keeps the aspect ratio, boxes are in input pixel coordinates
            )
            keep = batched_nms(output.boxes.float(), output.scores.float(), output.labels,
                               self._nms_iou)
        # Boxes of objects cut off by the image border reach beyond it, which also put their
        # label outside the drawn image
        height, width = rgb.shape[:2]
        boxes = output.boxes[keep].cpu()
        boxes[:, 0::2] = boxes[:, 0::2].clamp(0, width - 1)
        boxes[:, 1::2] = boxes[:, 1::2].clamp(0, height - 1)
        boxes = boxes.tolist()
        label_ids = output.labels[keep].cpu().tolist()
        scores = output.scores[keep].cpu().tolist()

        detections = Detection2DArray(header=msg.header)
        for (x0, y0, x1, y1), label_id, score in zip(boxes, label_ids, scores):
            det = Detection2D(header=msg.header)
            det.bbox.center.position.x = (x0 + x1) / 2.0
            det.bbox.center.position.y = (y0 + y1) / 2.0
            det.bbox.size_x = abs(x1 - x0)
            det.bbox.size_y = abs(y1 - y0)
            hyp = ObjectHypothesisWithPose()
            hyp.hypothesis.class_id = labels[label_id]
            hyp.hypothesis.score = float(score)
            det.results.append(hyp)
            detections.detections.append(det)
        self._detections_pub.publish(detections)

        if self._draw:
            self._publish_image(rgb, msg.header, boxes, label_ids, scores, labels)

        self._frames += 1
        self._busy_time += time.monotonic() - start

    def _publish_image(self, rgb, header, boxes, label_ids, scores, labels):
        img = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        lw = max(round((img.shape[0] + img.shape[1]) / 2 * 0.003), 2)
        tf = max(lw - 1, 1)
        for (x0, y0, x1, y1), label_id, score in zip(boxes, label_ids, scores):
            p0, p1 = (round(x0), round(y0)), (round(x1), round(y1))
            text = f'{labels[label_id]} {score:.2f}'
            h = cv2.getTextSize(text, 0, fontScale=lw / 3, thickness=tf)[0][1]
            cv2.rectangle(img, p0, p1, BOX_COLOR, 2)
            cv2.putText(img, text, (p0[0], p0[1] - 2 if p0[1] - h >= 3 else p0[1] + h + 2),
                        0, lw / 3, TEXT_COLOR, thickness=tf, lineType=cv2.LINE_AA)
        out = self._bridge.cv2_to_imgmsg(img, encoding='bgr8')
        out.header = header
        self._image_pub.publish(out)

    def _log_rate(self):
        if self._frames:
            self.get_logger().info(
                f'{self._frames / 10.0:.1f} Hz, {1000.0 * self._busy_time / self._frames:.0f} ms '
                'per image')
        else:
            self.get_logger().info('No images received on image_rect in the last 10 s')
        self._frames, self._busy_time = 0, 0.0


def main():
    rclpy.init()
    rclpy.spin(NanoOwlDetector())
    rclpy.shutdown()


if __name__ == '__main__':
    main()
