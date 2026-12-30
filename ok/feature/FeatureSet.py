# FeatureSet.py
import glob
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from ok import _native
from ok.feature.Box import Box, sort_boxes
from ok.feature.Feature import Feature
from ok.core.events import communicate
from ok.util.file import get_path_relative_to_exe
from ok.util.logger import Logger


def resize_image(image, frame_height: int, target_height: int) -> tuple:
    """Resizes the image if the original height is significantly larger than the target height."""
    scale_factor = 1.0
    original_height = image.shape[0]

    if target_height > 0 and frame_height >= 1.5 * target_height:
        image_height, image_width = image.shape[:2]
        scale_factor = target_height / frame_height
        new_width = int(round(image_width * scale_factor))
        new_height = int(round(image_height * scale_factor))
        image = cv2.resize(image, (new_width, new_height), interpolation=cv2.INTER_AREA)
    return image, scale_factor

def scale_box(box, scale_factor: float):
    """Scales the box coordinates by the given scale factor."""
    if scale_factor != 1:
        box.x = int(round(box.x / scale_factor))
        box.y = int(round(box.y / scale_factor))
        box.width = int(round(box.width / scale_factor))
        box.height = int(round(box.height / scale_factor))

def join_list_elements(input_object) -> str:
    """Joins the elements of a list into a single string."""
    if input_object is None:
        return ''
    elif isinstance(input_object, list):
        return ''.join(map(str, input_object))
    else:
        return str(input_object)
from ok.util.clazz import generate_label_enum
logger = Logger.get_logger(__name__)


# OpenCV and the optional native score filters release the GIL. Keep a
# process-wide limit on concurrent score maps, including across tasks.
_match_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ok-match")


@dataclass
class _Match:
    name: str
    search: np.ndarray
    template: np.ndarray
    mask: np.ndarray | None
    method: int
    threshold: float
    limit: int
    scale: float
    size: tuple
    bounds: tuple

    def run(self):
        start = time.perf_counter()
        scores = cv2.matchTemplate(self.search, self.template, self.method, mask=self.mask)
        matched = time.perf_counter()
        single = self.limit == 1 and self.method == cv2.TM_CCOEFF_NORMED
        if single and _native.best_match is not None:
            locations = _native.best_match(scores, self.threshold)
        else:
            np.nan_to_num(scores, copy=False, nan=0, posinf=0, neginf=0)
            if single:
                _, value, _, point = cv2.minMaxLoc(scores)
                locations = [(point, value)] if value >= self.threshold else []
            else:
                h, w = self.template.shape[:2]
                locations = filter_and_sort_matches(scores, self.threshold, w, h)
        left, top, _, _ = self.bounds
        boxes = [Box(round(x / self.scale) + left, round(y / self.scale) + top,
                     *self.size, confidence, self.name) for (x, y), confidence in locations]
        if not single:
            sort_boxes(boxes)
        end = time.perf_counter()
        if end - start > 0.1:
            logger.info(f"find_one_feature {self.name} match {(matched - start) * 1000:.2f}ms, "
                        f"post {(end - matched) * 1000:.2f}ms")
        return boxes[:self.limit] if self.limit > 0 else boxes


class FeatureSet:
    width: int
    height: int
    default_threshold: float
    default_horizontal_variance: float
    default_vertical_variance: float
    coco_json: str
    template_folder: str
    debug: bool
    load_success: bool
    feature_dict: dict
    box_dict: dict
    lock: object
    feature_processor: object
    hcenter_features: list
    vcenter_features: list

    def __init__(self, debug, coco_json: str, default_horizontal_variance,
                 default_vertical_variance, default_threshold=0.95, feature_processor=None,
                 hcenter_features: list = None, vcenter_features: list = None,
                 template_folder: str = None) -> None:
        self.coco_json = get_path_relative_to_exe(coco_json)
        self.template_folder = get_path_relative_to_exe(template_folder)
        self.debug = debug
        self.feature_dict = {}
        self.box_dict = {}
        self.load_success = False
        self.feature_processor = feature_processor
        self.hcenter_features = hcenter_features if hcenter_features is not None else []
        self.vcenter_features = vcenter_features if vcenter_features is not None else []
        self._processed_images = set()
        # feature name -> source signature at the lookup that did not find it
        self._missing = {}

        logger.debug(f'Loading features from {self.coco_json}')

        self.width = 0
        self.height = 0
        if default_threshold == 0:
            default_threshold = 0.95
        self.default_threshold = default_threshold
        self.default_horizontal_variance = default_horizontal_variance
        self.default_vertical_variance = default_vertical_variance
        self.lock = threading.Lock()

    def feature_exists(self, feature_name: str) -> bool:
        self.ensure_feature(feature_name)
        return feature_name in self.feature_dict

    def empty(self) -> bool:
        return len(self.feature_dict) == 0 and len(self.box_dict) == 0

    def check_size(self, frame) -> bool:
        height, width = frame.shape[:2]
        return self._check_dimensions(width, height)

    def _check_dimensions(self, width, height) -> bool:
        if self.width == width and self.height == height:
            return self.load_success
        with self.lock:
            if (self.width != width or self.height != height) and height > 0 and width > 0:
                logger.info(f"FeatureSet: Width and height changed from {self.width}x{self.height} to {width}x{height}")
                self.width = width
                self.height = height
                self.feature_dict = {}
                self.box_dict = {}
                self._processed_images = set()
                self._missing = {}
                self.load_success = any(feature_source_exists(coco, folder)
                                        for coco, folder, _ in self._feature_sources())
        return self.load_success

    def _merge_features(self, features, boxes, image_keys=None, namespace=None, overwrite=False):
        if image_keys:
            self._processed_images.update(image_keys)
        for k, v in features.items():
            feature_name = f"{namespace}/{k}" if namespace else k
            existing_box = self.box_dict.get(feature_name)
            new_box = boxes[k]
            if existing_box is not None:
                if not overwrite:
                    continue
            if overwrite or feature_name not in self.feature_dict:
                self.feature_dict[feature_name] = v
                self.box_dict[feature_name] = Box(new_box.x, new_box.y, new_box.width, new_box.height,
                                                  new_box.confidence, feature_name)
                if self.feature_processor:
                    self.feature_processor(feature_name, v)

    def _feature_sources(self):
        yield self.coco_json, self.template_folder, None
        yield os.path.join('ok_tasks', 'assets', 'coco_annotations.json'), os.path.join('ok_tasks', 'assets', 'templates'), None
        import_dir = os.path.join(os.getcwd(), 'ok_import')
        if os.path.isdir(import_dir):
            for entry in sorted(os.listdir(import_dir)):
                yield (os.path.join(import_dir, entry, 'assets', 'coco_annotations.json'),
                       os.path.join(import_dir, entry, 'assets', 'templates'), entry)

    def process_data(self, feature_name=None) -> bool:
        if feature_name is None:
            self.feature_dict = {}
            self.box_dict = {}
            self._processed_images = set()
            self._missing = {}
        self.load_success = False
        for index, (coco, folder, namespace) in enumerate(self._feature_sources()):
            if not feature_source_exists(coco, folder):
                continue
            self.load_success = True
            target = feature_name
            if namespace and target:
                if not target.startswith(f'{namespace}/'):
                    continue
                target = target[len(namespace) + 1:]
            try:
                features, boxes, keys = {}, {}, set()
                if coco and os.path.isfile(coco):
                    features, boxes, _, _, keys = read_from_json(
                        coco, self.width, self.height, self.hcenter_features, self.vcenter_features,
                        target_category_name=target, processed_images=self._processed_images,
                        image_key_prefix=namespace)
                if folder and os.path.isdir(folder):
                    # COCO loads every feature sharing a source image. Also load their
                    # split replacements so a cached COCO feature cannot mask a crop.
                    targets = set(features) | {target} if target else None
                    crops, crop_boxes, _, _, crop_keys = read_feature_crops(
                        folder, self.width, self.height, self.hcenter_features, self.vcenter_features,
                        target_category_name=targets, processed_images=self._processed_images,
                        image_key_prefix=namespace)
                    features.update(crops)
                    boxes.update(crop_boxes)
                    keys.update(crop_keys)
                self._merge_features(features, boxes, keys, namespace=namespace,
                                     overwrite=namespace is not None)
            except Exception as e:
                if index == 0 or isinstance(e, TemplateFormatError):
                    raise
                logger.error(f'Failed to merge features from {folder or coco}: {e}')
        return self.load_success

    def _source_signature(self):
        return tuple((path, _mtime_ns(path)) for coco, folder, _ in self._feature_sources()
                     for path in (coco, folder, folder and os.path.join(folder, 'manifest.json')) if path)

    def ensure_feature(self, feature_name):
        if feature_name is None or feature_name in self.feature_dict:
            return
        with self.lock:
            if feature_name in self.feature_dict:
                return
            # Polling an absent name must not reparse every source each frame.
            signature = self._source_signature()
            if self._missing.get(feature_name) == signature:
                return
            self.process_data(feature_name)
            if feature_name not in self.feature_dict:
                self._missing[feature_name] = signature

    def get_box_by_name(self, mat, category_name):
        if mat is None:
            return None
        return self.get_box_for_size(mat.shape[1], mat.shape[0], category_name)

    def get_box_for_size(self, width, height, category_name):
        """Resolve a named feature without requiring a full frame of pixels."""
        self._check_dimensions(width, height)
        self.ensure_feature(category_name)
        return self.box_dict.get(category_name)

    def save_images(self, target_folder: str):
        os.makedirs(target_folder, exist_ok=True)

        for category_name, image in self.feature_dict.items():
            file_name = f"{category_name}.jpg"
            file_path = os.path.join(target_folder, file_name)

            cv2.imwrite(file_path, image.mat)

    def get_feature_by_name(self, mat, name):
        if mat is None:
            return None
        self.check_size(mat)
        self.ensure_feature(name)
        return self.feature_dict.get(name)

    def find_one_feature(self, mat: np.ndarray, category_name, horizontal_variance: float = 0,
                         vertical_variance: float = 0, threshold: float = 0, use_gray_scale: bool = False, x=-1, y=-1,
                         to_x=-1, to_y=-1, width=-1, height=-1, box=None, canny_lower=0, canny_higher=0,
                         frame_processor=None, template=None, mask_function=None, match_method=cv2.TM_CCOEFF_NORMED,
                         screenshot=False, limit=0, target_height=0):
        job = self._prepare_match(mat, category_name, horizontal_variance, vertical_variance,
                                  threshold, use_gray_scale, x, y, to_x, to_y, width, height, box,
                                  canny_lower, canny_higher, frame_processor, template, mask_function,
                                  match_method, screenshot, limit, target_height)
        if job is None:
            return []
        boxes = job.run()
        self._draw_matches(job, boxes)
        return boxes

    def _prepare_match(self, mat, category_name, horizontal_variance, vertical_variance,
                       threshold, use_gray_scale, x, y, to_x, to_y, width, height, box,
                       canny_lower, canny_higher, frame_processor, template, mask_function,
                       match_method, screenshot, limit, target_height, cache=None):
        if mat is None:
            return None
        self.check_size(mat)

        if horizontal_variance == 0:
            horizontal_variance = self.default_horizontal_variance
        if vertical_variance == 0:
            vertical_variance = self.default_vertical_variance
        if template is None:
            self.ensure_feature(category_name)
        if template is None and category_name not in self.feature_dict:
            raise ValueError(f"FeatureSet: {category_name} not found in featureDict")
        if template is None:
            feature = self.feature_dict[category_name]
            template = feature.mat
            if box is None and (x == -1 or y == -1):
                box = feature.search_box
            if threshold == 0 and feature.threshold is not None:
                threshold = feature.threshold
        else:
            feature = None
        if threshold == 0:
            threshold = self.default_threshold
        if box is not None:
            search_x1 = max(box.x, 0)
            search_y1 = max(box.y, 0)
            search_x2 = min(box.x + box.width, mat.shape[1])
            search_y2 = min(box.y + box.height, mat.shape[0])
        elif x != -1 and y != -1:
            frame_height, frame_width, *_ = mat.shape
            if width == -1:
                width = to_x - x
            if height == -1:
                height = to_y - y
            search_x1 = round(x * frame_width)
            search_y1 = round(y * frame_height)
            search_x2 = round((x + width) * frame_width)
            search_y2 = round((y + height) * frame_height)
        elif feature is None:
            search_x1 = 0
            search_y1 = 0
            search_y2, search_x2 = mat.shape[:2]
        else:
            x_offset = self.width * horizontal_variance
            y_offset = self.height * vertical_variance
            if feature.scaling != 1:
                if horizontal_variance == 0:
                    x_offset = 1
                if vertical_variance == 0:
                    y_offset = 1

            search_x1 = max(0, round(feature.x - x_offset))
            search_y1 = max(0, round(feature.y - y_offset))
            feature_width, feature_height = feature.width, feature.height
            search_x2 = min(self.width, round(feature.x + feature_width + x_offset))
            search_y2 = min(self.height, round(feature.y + feature_height + y_offset))

        search_area = mat[search_y1:search_y2, search_x1:search_x2, :3]

        feature_height, feature_width = template.shape[:2]
        preprocess_key = None
        if use_gray_scale or (canny_lower != 0 and canny_higher != 0):
            preprocess_key = (bool(use_gray_scale), canny_lower, canny_higher)
            cached_template = feature.template_cache.get(preprocess_key) if feature is not None else None
        else:
            cached_template = None

        if cached_template is not None:
            template = cached_template
        bounds = (search_x1, search_y1, search_x2, search_y2)
        # One cache lives only for this invocation, where all options and
        # the source frame are shared. Different search rectangles stay separate.
        if preprocess_key is not None:
            if cache is not None and bounds in cache:
                search_area = cache[bounds]
            else:
                search_area = cv2.cvtColor(search_area, cv2.COLOR_BGR2GRAY)
                if canny_lower and canny_higher:
                    search_area = cv2.Canny(search_area, canny_lower, canny_higher)
                if cache is not None:
                    cache[bounds] = search_area
            if cached_template is None and len(template.shape) != 2:
                template = cv2.cvtColor(template, cv2.COLOR_BGR2GRAY)
            if cached_template is None and canny_lower and canny_higher:
                template = cv2.Canny(template, canny_lower, canny_higher)
        if feature is not None and preprocess_key is not None and cached_template is None:
            feature.template_cache[preprocess_key] = template
        if feature is not None and feature.mask is None:
            if mask_function is not None:
                feature.mask = mask_function(feature.mat)
        mask = None
        if feature is not None:
            mask = feature.mask
        elif mask_function is not None:
            mask = mask_function(template)

        if frame_processor is not None:
            search_area = frame_processor(search_area)

        if template.shape[1] > search_area.shape[1] or template.shape[0] > search_area.shape[0]:
            logger.error(
                f'feature template {category_name} {box.name if box else ""} size greater than search area {template.shape} > {search_area.shape}')
            return None

        scale_factor = 1.0
        if target_height > 0:
            key = ('scaled', bounds)
            if cache is not None and key in cache:
                search_area, scale_factor = cache[key]
            else:
                search_area, scale_factor = resize_image(search_area, mat.shape[0], target_height)
                if cache is not None:
                    cache[key] = search_area, scale_factor
            if scale_factor != 1:
                resize_key = ('resize', preprocess_key, scale_factor, mask is not None)
                cached = feature.template_cache.get(resize_key) if feature is not None else None
                if cached is None:
                    template = cv2.resize(template, (0, 0), fx=scale_factor, fy=scale_factor,
                                          interpolation=cv2.INTER_AREA)
                    if mask is not None:
                        mask = cv2.resize(mask, (template.shape[1], template.shape[0]),
                                          interpolation=cv2.INTER_NEAREST)
                    if feature is not None:
                        feature.template_cache[resize_key] = template, mask
                else:
                    template, mask = cached

        # Ensure type compatibility before matchTemplate
        if search_area.dtype != template.dtype or search_area.ndim != template.ndim:
            logger.warning(
                f'Type mismatch for {category_name}: search_area={search_area.shape} {search_area.dtype}, '
                f'template={template.shape} {template.dtype}')
            if search_area.dtype != template.dtype:
                template = template.astype(search_area.dtype)
            if search_area.ndim == 3 and template.ndim == 2:
                template = cv2.cvtColor(template, cv2.COLOR_GRAY2BGR)
            elif search_area.ndim == 2 and template.ndim == 3:
                search_area = cv2.cvtColor(search_area, cv2.COLOR_GRAY2BGR)

        if screenshot:
            communicate.screenshot.emit(mat, "mat", True, None)
            communicate.screenshot.emit(search_area, "search_area", False, box)
            communicate.screenshot.emit(template, "template", False, None)
        return _Match(category_name, search_area, template, mask, match_method, threshold,
                      limit, scale_factor, (feature_width, feature_height), bounds)

    def _draw_matches(self, job, boxes):
        if job.name and self._draw_boxes_enabled():
            communicate.emit_draw_box(job.name, boxes, "red")
            name = "search_" + job.name
            x, y, right, bottom = job.bounds
            communicate.emit_draw_box(name, Box(x, y, right - x, bottom - y, name=name), "blue")

    def _draw_boxes_enabled(self):
        if self.debug:
            return True
        try:
            from ok import og
            app = getattr(og, 'app', None)
            ok_config = getattr(app, 'ok_config', None)
            if ok_config is not None and ok_config.get('use_overlay', False):
                return True
            config = getattr(og, 'config', None) or {}
            return bool(config.get('screenshots_folder') or config.get('click_screenshots_folder'))
        except Exception:
            return False

    def find_feature(self, mat: np.ndarray, category_name, horizontal_variance: float = 0,
                     vertical_variance: float = 0, threshold: float = 0, use_gray_scale: bool = False, x=-1, y=-1,
                     to_x=-1, to_y=-1, width=-1, height=-1, box=None, canny_lower=0, canny_higher=0,
                     frame_processor=None, template=None, mask_function=None, match_method=cv2.TM_CCOEFF_NORMED,
                     screenshot=False, limit=0, target_height=0):
        if mat is None:
            return []
        is_list = type(category_name) is list
        names = category_name if is_list else [category_name]
        options = dict(horizontal_variance=horizontal_variance, vertical_variance=vertical_variance,
                       threshold=threshold, use_gray_scale=use_gray_scale, x=x, y=y, to_x=to_x, to_y=to_y,
                       width=width, height=height, box=box, canny_lower=canny_lower, canny_higher=canny_higher,
                       frame_processor=frame_processor, template=template, mask_function=mask_function,
                       match_method=match_method, screenshot=screenshot, limit=limit, target_height=target_height)
        results = []
        if (len(names) > 1 and frame_processor is None and mask_function is None and not screenshot
                and type(self).find_one_feature is FeatureSet.find_one_feature):
            cache = {}
            jobs = [job for name in names
                    if (job := self._prepare_match(mat, name, **options, cache=cache)) is not None]
            # Tiny searches cost less than dispatching a worker. Resolve feature
            # metadata and emit overlays on the caller thread in input order.
            if len(jobs) > 1 and sum(job.search.size for job in jobs) >= 32768:
                matches = _match_workers.map(_Match.run, jobs)
            else:
                matches = map(_Match.run, jobs)
            for job, boxes in zip(jobs, matches):
                self._draw_matches(job, boxes)
                results.extend(boxes)
        else:
            for name in names:
                results.extend(self.find_one_feature(mat, name, **options))
        return sort_boxes(results) if is_list else results

def read_from_json(coco_json, width=-1, height=-1, hcenter_features=None, vcenter_features=None, adjust=True,
                   target_category_name=None, processed_images=None, image_key_prefix=None):
    feature_dict = {}
    box_dict = {}
    ok_compressed = None
    loaded_image_keys = set()
    data = _cached(coco_json, load_json)
    coco_folder = os.path.dirname(coco_json)
    logger.info(f"read_from_json {coco_folder} {coco_json}")

    image_map = {image['id']: image['file_name'] for image in data['images']}
    category_map = {category['id']: category['name'] for category in data['categories']}
    annotations_by_image = {}
    target_image_ids = set()
    for annotation in data['annotations']:
        annotations_by_image.setdefault(annotation['image_id'], []).append(annotation)
        if target_category_name and category_map[annotation['category_id']] == target_category_name:
            target_image_ids.add(annotation['image_id'])

    if target_category_name and not target_image_ids:
        return feature_dict, box_dict, ok_compressed, True, loaded_image_keys

    for image_id, file_name in image_map.items():
        if target_category_name and image_id not in target_image_ids:
            continue
        image_key = (image_key_prefix, os.path.abspath(coco_json), image_id)
        if processed_images and image_key in processed_images:
            loaded_image_keys.add(image_key)
            continue
        image_path = str(os.path.join(coco_folder, file_name))
        if ok_compressed is None:
            with Image.open(image_path) as img:
                ok_compressed = 'ok_compressed' in img.info.keys()
        whole_image = cv2.imread(image_path)
        if whole_image is None:
            logger.error(f'Could not read image {image_path}')
            raise ValueError(f'Could not read image {image_path}')
        image_height, image_width = whole_image.shape[:2]
        loaded_image_keys.add(image_key)

        for annotation in annotations_by_image.get(image_id, []):
            category_id = annotation['category_id']
            bbox = annotation['bbox']
            x, y, w, h = bbox

            image = whole_image[round(y):round(y + h), round(x):round(x + w), :3]

            x, y = round(x), round(y)
            h, w, _ = image.shape

            category_name = category_map[category_id]

            is_hcenter = 'hcenter' in category_name or (hcenter_features and category_name in hcenter_features)
            is_vcenter = 'vcenter' in category_name or (vcenter_features and category_name in vcenter_features)

            if adjust and width > 0 and height > 0:
                x, y, w, h, scale = adjust_coordinates(x, y, w, h, width, height, image_width, image_height,
                                                       hcenter=is_hcenter, vcenter=is_vcenter)

                w = max(1, w)
                h = max(1, h)
                image = cv2.resize(image, (w, h))
            else:
                scale = 1

            if category_name in feature_dict:
                existing_box = box_dict[category_name]
                if existing_box.x == x and existing_box.y == y and existing_box.width == image.shape[
                    1] and existing_box.height == image.shape[0]:
                    continue
                raise ValueError(f"Multiple boxes found for category {category_name}")
            feature_dict[category_name] = Feature(image, x, y, scale)
            box_dict[category_name] = Box(x, y, image.shape[1], image.shape[0], name=category_name)

    return feature_dict, box_dict, ok_compressed, True, loaded_image_keys


def _mtime_ns(path):
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


_source_cache = {}
_source_cache_lock = threading.Lock()


def _cached(path, loader, *, dependency=None):
    """Reuse loader(path) until the file or folder changes. Callers must not mutate the result."""
    key = (os.path.abspath(path), loader)
    mtime = (_mtime_ns(path), _mtime_ns(dependency) if dependency else None)
    with _source_cache_lock:
        entry = _source_cache.get(key)
    if entry is not None and entry[0] == mtime:
        return entry[1]
    value = loader(path)
    with _source_cache_lock:
        _source_cache[key] = (mtime, value)
    return value


def load_json(coco_json):
    with open(coco_json, 'r', encoding='utf-8') as file:
        data = json.load(file)
        for images in data['images']:
            images['file_name'] = un_fk_label_studio_path(images['file_name'])
        return data

def un_fk_label_studio_path(path):
    if os.path.isabs(path):
        match = re.search(r'\\(images\\.*\.(jpg|png)$)', path)
        if match:
            return match.group(1).replace("images\\", "images/")
    return path

def adjust_coordinates(x, y, w, h, screen_width, screen_height, image_width, image_height, hcenter=False,
                       vcenter=False):
    if screen_width != -1 and screen_height != -1 and (screen_width != image_width or screen_height != image_height):
        scale_x = screen_width / image_width
        scale_y = screen_height / image_height
        scale = min(scale_x, scale_y)
    else:
        scale = 1

    w, h = round(w * scale), round(h * scale)
    x = scale_by_anchor(x, image_width, screen_width, scale, center=hcenter)
    y = scale_by_anchor(y, image_height, screen_height, scale, center=vcenter)

    return x, y, w, h, scale

def scale_by_anchor(val, image_dim, screen_dim, scale, center=False):
    if center:
        return round(screen_dim * 0.5 + (val - image_dim * 0.5) * scale)
    if val > image_dim / 2:
        return screen_dim - round((image_dim - val) * scale)
    return round(val * scale)

def filter_and_sort_matches(result, threshold, w, h):
    """Greedy non-maximum suppression: keep the best matches whose w*h boxes do not overlap."""
    if (_native.filter_matches is not None and result.dtype == np.float32
            and result.flags.c_contiguous and w > 0 and h > 0):
        return _native.filter_matches(result, threshold, w, h)
    ys, xs = np.nonzero(result >= threshold)
    if xs.size == 0:
        return []
    confidences = result[ys, xs]
    # Stable descending order keeps row-major order among equal confidences.
    order = np.argsort(-confidences, kind='stable')
    # A position is covered when its box would overlap a selected match.
    covered = np.zeros(result.shape, dtype=bool)
    selected_matches = []
    for i in order:
        x, y = int(xs[i]), int(ys[i])
        if covered[y, x]:
            continue
        selected_matches.append(((x, y), confidences[i]))
        covered[max(0, y - h + 1):y + h, max(0, x - w + 1):x + w] = True
    return selected_matches


def compress_copy_x_anylabeling(x_anylabeling_folder, target_folder, generate_label_enmu=None, use_exe=None):
    """Obsolete packed export; convert annotations to COCO, then use generate_templates."""
    warnings.warn('compress_copy_x_anylabeling is obsolete; use generate_templates with COCO annotations',
                  DeprecationWarning, stacklevel=2)
    classes_path = os.path.join(x_anylabeling_folder, "classes.txt")
    output_dir = os.path.join(x_anylabeling_folder, "coco_output")

    if use_exe is None:
        cli_tool = "xanylabeling"
    else:
        try:
            cli_tool = os.path.abspath(use_exe)
        except Exception:
            cli_tool = "xanylabeling"

    if os.path.exists(output_dir):
        shutil.rmtree(output_dir)

    labels = set()
    json_files = glob.glob(os.path.join(x_anylabeling_folder, "*.json"))
    if not json_files:
        raise ValueError(f"No JSON files found in {x_anylabeling_folder}")

    for jf in json_files:
        with open(jf, 'r', encoding='utf-8') as f:
            data = json.load(f)
            for shape in data.get('shapes', []):
                labels.add(shape['label'])

    sorted_labels = sorted(list(labels))

    print(f'sorted_labels {sorted_labels}')

    with open(classes_path, 'w', encoding='utf-8') as f:
        f.write("\n".join(sorted_labels))

    cmd = [
        cli_tool, "convert",
        "--task", "xlabel2coco",
        "--mode", "detect",
        "--images", x_anylabeling_folder,
        "--labels", x_anylabeling_folder,
        "--output", output_dir,
        "--classes", classes_path
    ]
    subprocess.check_call(cmd)

    generated_jsons = glob.glob(os.path.join(output_dir, "**", "*.json"), recursive=True)
    if not generated_jsons:
        raise FileNotFoundError("COCO conversion failed, no JSON found in output directory.")

    coco_json_path = generated_jsons[0]
    with open(coco_json_path, 'r', encoding='utf-8') as f:
        data = json.load(f)

    seen = set()
    new_annotations = []
    for annotation in data['annotations']:
        key = (annotation['category_id'], tuple(annotation['bbox']))
        if key in seen:
            continue
        seen.add(key)
        new_annotations.append(annotation)

    data['annotations'] = new_annotations
    
    with open(coco_json_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=4)

    compress_copy_coco(coco_json_path, target_folder, x_anylabeling_folder, generate_label_enmu=generate_label_enmu)

# Parse geometry from the right so underscores and resolution-like text in the
# original feature name remain intact.
_CROP_PATTERN = re.compile(r'(.+)_([0-9]+)x([0-9]+)_([0-9]+)_([0-9]+)\.png')
_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_FILENAME = re.compile(r'(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])', re.IGNORECASE)


class TemplateFormatError(ValueError):
    """A split template cannot be interpreted without changing its identity."""


def _parse_crop_filename(filename):
    match = _CROP_PATTERN.fullmatch(filename)
    if (not match or _INVALID_FILENAME_CHARS.search(filename) or
            _RESERVED_FILENAME.fullmatch(filename.split('.')[0])):
        raise TemplateFormatError(
            f'Invalid template filename {filename!r}; expected '
            '<original_name>_<width>x<height>_<x>_<y>.png using filename-safe characters')
    name, iw, ih, x, y = match.groups()
    iw, ih, x, y = map(int, (iw, ih, x, y))
    if iw <= 0 or ih <= 0 or x >= iw or y >= ih:
        raise TemplateFormatError(f'Invalid reference resolution or position in template filename {filename!r}')
    return name, iw, ih, x, y


def _template_files(folder, exclude=()):
    files = []
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.is_file() and os.path.normcase(entry.name) not in exclude:
                files.append(entry.name)
    return [(filename, _parse_crop_filename(filename)) for filename in sorted(files)]


@dataclass(frozen=True)
class _Crop:
    filename: str
    name: str
    iw: int
    ih: int
    x: int
    y: int
    region: tuple[int, int] | None = None
    threshold: float | None = None
    color: tuple[int, int, int] | None = None


def _int_vector(values, length):
    return isinstance(values, list) and len(values) == length and all(type(v) is int for v in values)


def read_feature_manifest(path):
    """Index independent PNGs without decoding them until their feature is requested."""
    path = Path(path)
    root = path.parent.resolve()
    if not path.resolve().is_relative_to(root):
        raise TemplateFormatError(f'Manifest outside template folder: {path}')
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except ValueError as exc:
        raise TemplateFormatError(f'Invalid template manifest {path}: {exc}') from exc
    if not isinstance(data, dict) or not isinstance(data.get('features'), dict):
        raise TemplateFormatError(f'Expected a features object in {path}')
    size = data.get('size')
    if not _int_vector(size, 2) or min(size) <= 0:
        raise TemplateFormatError(f'Invalid reference size in {path}')
    iw, ih = size
    entries = []
    for name, spec in data['features'].items():
        if not name or not isinstance(spec, dict):
            raise TemplateFormatError(f'Invalid feature {name!r} in {path}')
        file = spec.get('file')
        if (not isinstance(file, str) or not file.lower().endswith('.png') or Path(file).anchor
                or not (root / file).resolve().is_relative_to(root)):
            raise TemplateFormatError(f'Invalid PNG path for {name!r}: {file!r}')
        roi = spec.get('roi', [0, 0, iw, ih])
        if not _int_vector(roi, 4):
            raise TemplateFormatError(f'Invalid ROI for {name!r}')
        x, y, w, h = roi
        if x < 0:
            x += iw
        if y < 0:
            y += ih
        if min(x, y) < 0 or min(w, h) <= 0 or x + w > iw or y + h > ih:
            raise TemplateFormatError(f'ROI outside reference image for {name!r}')
        threshold = spec.get('threshold')
        if threshold is not None and (type(threshold) not in (float, int) or not 0 < threshold <= 1):
            raise TemplateFormatError(f'Invalid threshold for {name!r}')
        color = spec.get('mask_color')
        if color is not None and (not _int_vector(color, 3) or min(color) < 0 or max(color) > 255):
            raise TemplateFormatError(f'Invalid mask color for {name!r}')
        entries.append(_Crop(file, name, iw, ih, x, y, (w, h), threshold, tuple(color) if color else None))
    return entries


def _crop_sources(folder):
    manifest = Path(folder) / 'manifest.json'
    entries, declared = [], set()
    if manifest.is_file():
        entries = read_feature_manifest(manifest)
        declared = {os.path.normcase(os.path.normpath(c.filename)) for c in entries}
        declared.add('manifest.json')
    entries.extend(_Crop(f, *geometry) for f, geometry in _template_files(folder, declared))
    return entries


def feature_source_exists(coco_json, template_folder=None):
    return bool((coco_json and os.path.isfile(coco_json)) or
                (template_folder and os.path.isdir(template_folder)))


def crop_filename(name, width, height, x, y):
    filename = f'{name}_{width}x{height}_{x}_{y}.png'
    _parse_crop_filename(filename)
    return filename


def read_feature_crops(folder, width=-1, height=-1, hcenter_features=None, vcenter_features=None,
                       adjust=True, target_category_name=None, processed_images=None, image_key_prefix=None):
    features, boxes, keys = {}, {}, set()
    if not os.path.isdir(folder):
        return features, boxes, None, False, keys
    for crop in _cached(folder, _crop_sources, dependency=Path(folder) / 'manifest.json'):
        filename, name = crop.filename, crop.name
        iw, ih, x, y = crop.iw, crop.ih, crop.x, crop.y
        if target_category_name and name not in (
                {target_category_name} if isinstance(target_category_name, str) else target_category_name):
            continue
        key = (image_key_prefix, os.path.abspath(folder), filename)
        if crop.region:
            key += (name,)  # The same PNG can back multiple named searches.
        if processed_images and key in processed_images:
            keys.add(key)
            continue
        # OpenCV's filename reader cannot handle all Unicode paths on Windows.
        try:
            encoded_image = np.fromfile(os.path.join(folder, filename), dtype=np.uint8)
            image = cv2.imdecode(encoded_image, cv2.IMREAD_COLOR) if encoded_image.size else None
        except (OSError, cv2.error) as exc:
            raise TemplateFormatError(f'Could not read template image {filename!r}') from exc
        if image is None:
            raise TemplateFormatError(f'Could not read template image {filename!r}')
        h, w = image.shape[:2]
        rw, rh = crop.region or (w, h)
        if w > rw or h > rh or x + rw > iw or y + rh > ih:
            raise TemplateFormatError(f'Invalid feature geometry: {filename}')
        mask = None
        if crop.color is not None:
            mask = cv2.bitwise_not(cv2.inRange(image, crop.color, crop.color))
        scale = 1
        if adjust and width > 0 and height > 0:
            x, y, w, h, scale = adjust_coordinates(
                x, y, w, h, width, height, iw, ih,
                hcenter='hcenter' in name or bool(hcenter_features and name in hcenter_features),
                vcenter='vcenter' in name or bool(vcenter_features and name in vcenter_features))
            image = cv2.resize(image, (max(1, w), max(1, h)))
            if mask is not None:
                mask = cv2.resize(mask, (image.shape[1], image.shape[0]), interpolation=cv2.INTER_NEAREST)
        if name in features:
            raise TemplateFormatError(f'Multiple boxes found for category {name}')
        feature = Feature(image, x, y, scale)
        feature.threshold = crop.threshold
        feature.mask = mask
        box = Box(x, y, max(1, round(rw * scale)), max(1, round(rh * scale)), name=name)
        if crop.region:
            feature.search_box = box
        features[name] = feature
        boxes[name] = box
        keys.add(key)
    return features, boxes, True, True, keys


def generate_templates(coco_json, target_folder=os.path.join('assets', 'templates'), image_folder=None,
                       generate_label_enmu=None) -> str:
    """Export cropped PNGs with filename geometry, preserving the source COCO dataset.

    target_folder must contain only PNG files with parseable template filenames.
    Returns the output folder, which can be used as template_matching.template_folder.
    """
    data = load_json(coco_json)
    images = {info['id']: info for info in data['images']}
    categories = {cat['id']: cat['name'] for cat in data['categories']}
    output = os.path.abspath(target_folder)
    os.makedirs(output, exist_ok=True)
    if os.path.isfile(os.path.join(output, 'manifest.json')):
        raise TemplateFormatError('Cannot export split crops into a folder managed by manifest.json')
    existing_files = _template_files(output)
    with tempfile.TemporaryDirectory(dir=output) as stage:
        seen = {}
        filenames = set()
        source_images = {}
        for ann in data['annotations']:
            info = images[ann['image_id']]
            name = categories[ann['category_id']]
            if image_folder is None:
                source = os.path.join(os.path.dirname(coco_json), info['file_name'])
            else:
                source = os.path.join(image_folder, os.path.basename(info['file_name']))
            if source not in source_images:
                source_images.clear()
                source_images[source] = cv2.imread(source)
            image = source_images[source]
            if image is None:
                raise ValueError(f'Could not read image {source}')
            ih, iw = image.shape[:2]
            x, y, w, h = ann['bbox']
            if not all(math.isfinite(value) for value in (x, y, w, h)):
                raise ValueError(f'Invalid feature geometry for {name!r}')
            x1, y1, x2, y2 = round(x), round(y), round(x + w), round(y + h)
            if not name or x1 < 0 or y1 < 0 or x2 > iw or y2 > ih or x2 <= x1 or y2 <= y1:
                raise ValueError(f'Invalid feature geometry or name for {name!r}')
            filename = crop_filename(name, iw, ih, x1, y1)
            crop = image[y1:y2, x1:x2]
            if name.startswith('box_'):
                crop = np.full_like(crop, 255)
            if name in seen:
                prior_filename, prior_crop = seen[name]
                if prior_filename == filename and np.array_equal(prior_crop, crop):
                    continue
                raise ValueError(f'Multiple boxes found for category {name}')
            if filename.casefold() in filenames:
                raise ValueError(f'Feature filename collision for {name!r}')
            filenames.add(filename.casefold())
            seen[name] = (filename, crop.copy())
            save_image_with_metadata(crop, os.path.join(stage, filename), os.path.join(stage, filename))
        if generate_label_enmu:
            generate_label_enum(generate_label_enmu, list(categories.values()))
        for filename in os.listdir(stage):
            # Moving directly from TemporaryDirectory carries its private Windows
            # ACL into the export. Create a file in output so it inherits the
            # destination's permissions, then atomically replace the old crop.
            fd, publish_path = tempfile.mkstemp(dir=output, prefix='.ok-template-', suffix='.tmp')
            os.close(fd)
            try:
                shutil.copyfile(os.path.join(stage, filename), publish_path)
                os.replace(publish_path, os.path.join(output, filename))
            finally:
                if os.path.exists(publish_path):
                    os.remove(publish_path)
        for filename, _ in existing_files:
            if filename.casefold() not in filenames:
                os.remove(os.path.join(output, filename))
    return output


def compress_copy_coco(coco_json, target_folder, image_folder, generate_label_enmu=None) -> str:
    """Obsolete packed export retained for compatibility; use generate_templates."""
    warnings.warn('compress_copy_coco is obsolete; use generate_templates', DeprecationWarning, stacklevel=2)
    target_coco_json = os.path.join(target_folder, os.path.basename(coco_json))
    previous_data = load_json(target_coco_json) if os.path.exists(target_coco_json) else None

    # Clear target folder before writing
    if os.path.exists(target_folder):
        target_image_folder = os.path.join(target_folder, 'images')
        if os.path.exists(target_image_folder):
            shutil.rmtree(target_image_folder)
            logger.info(f'Cleared target image folder: {target_image_folder}')
        # Remove any existing json files in target folder
        for f in os.listdir(target_folder):
            if f.lower().endswith('.json'):
                fp = os.path.join(target_folder, f)
                os.remove(fp)
                logger.info(f'Removed old json: {fp}')

    os.makedirs(target_folder, exist_ok=True)
    target_image_folder = os.path.join(target_folder, 'images')
    os.makedirs(target_image_folder, exist_ok=True)

    data = load_json(coco_json)
    if generate_label_enmu:
        labels = [cat['name'] for cat in data.get('categories', [])]
        generate_label_enum(generate_label_enmu, labels)

    for image_info in data['images']:
        image_filename = os.path.basename(image_info['file_name'])

        source_image_path = os.path.join(image_folder, image_filename)

        new_relative_path = f"images/{image_filename}"

        target_image_path = os.path.join(target_folder, new_relative_path)
        if os.path.exists(source_image_path):
            shutil.copy2(source_image_path, target_image_path)
            logger.info(f'Copied image: {source_image_path} -> {target_image_path}')
        else:
            logger.warning(f'Source image not found: {source_image_path}')

        image_info['file_name'] = new_relative_path

    for annotation in data['annotations']:
        bbox = annotation['bbox']
        w = round(bbox[2])
        h = round(bbox[3])
        annotation['bbox'] = [round(bbox[0]), round(bbox[1]), w, h]
        annotation['area'] = w * h

    with open(target_coco_json, 'w') as json_file:
        json.dump(data, json_file, indent=4)

    logger.info(f'Copied COCO JSON to: {target_coco_json}')

    compress_coco(target_coco_json, previous_data=previous_data)

    return target_coco_json

def compress_coco(coco_json, previous_data=None) -> None:
    """Obsolete in-place packed export retained for compatibility; use generate_templates."""
    warnings.warn('compress_coco is obsolete; use generate_templates', DeprecationWarning, stacklevel=2)
    data = load_json(coco_json)
    coco_folder = os.path.dirname(coco_json)
    category_map = {cat['id']: cat['name'] for cat in data.get('categories', [])}

    old_files = set()
    for img in data['images']:
        path = os.path.join(coco_folder, img['file_name'])
        old_files.add(os.path.normpath(path))

    image_ids = []
    image_rects = {}

    for ann in data['annotations']:
        img_id = ann['image_id']
        if img_id not in image_rects:
            image_rects[img_id] = []
            image_ids.append(img_id)

        x, y, w, h = ann['bbox']
        r_x1, r_y1 = round(x), round(y)
        r_x2, r_y2 = round(x + w), round(y + h)
        cat_name = category_map.get(ann['category_id'], "")
        image_rects[img_id].append((r_x1, r_y1, r_x2, r_y2, cat_name))

    valid_image_ids = set(image_ids)
    data['images'] = [img for img in data['images'] if img['id'] in valid_image_ids]

    if not data['images'] or not image_ids:
        return

    image_info_map = {img['id']: img for img in data['images']}

    # IDs survive saves and checkouts; filesystem timestamps do not.
    image_ids.sort()

    previous_pages = {}
    page_global_index = 0
    for info in (previous_data or {}).get('images', []):
        filename = os.path.basename(info['file_name'])
        stem, extension = os.path.splitext(filename)
        if extension.lower() == '.png' and stem.isdecimal():
            index = int(stem)
            page_global_index = max(page_global_index, index + 1)
            previous_pages[info['id']] = (index, info.get('width'), info.get('height'))

    dims_to_img_ids = {}
    
    for img_id in image_ids:
        img_info = image_info_map[img_id]
        img_path = os.path.join(coco_folder, img_info['file_name'])
        
        w = img_info.get('width')
        h = img_info.get('height')
        
        if w is None or h is None:
            tmp_img = cv2.imread(img_path)
            if tmp_img is not None:
                h, w = tmp_img.shape[:2]
                img_info['width'] = w
                img_info['height'] = h
            else:
                logger.error(f"Cannot read image for dimensions: {img_path}")
                continue
                
        dims = (w, h)
        if dims not in dims_to_img_ids:
            dims_to_img_ids[dims] = []
        dims_to_img_ids[dims].append(img_id)

    new_files = []
    
    for dims, group_img_ids in dims_to_img_ids.items():
        W, H = dims
        def fits(page, rects):
            return not any(
                c[0] < p[2] and c[2] > p[0] and c[1] < p[3] and c[3] > p[1]
                for c in rects for p in page['occupancy']
            )

        # Reserve surviving assignments before placing new images. Inserting a
        # page in one resolution group must not renumber later groups.
        unassigned = []
        pages_by_index = {}
        for img_id in group_img_ids:
            previous = previous_pages.get(img_id)
            if previous is None or previous[1:] != dims:
                unassigned.append(img_id)
                continue
            index = previous[0]
            page = pages_by_index.setdefault(index, {
                'index': index, 'image_ids': [], 'occupancy': [],
            })
            if fits(page, image_rects[img_id]):
                page['image_ids'].append(img_id)
                page['occupancy'].extend(image_rects[img_id])
            else:
                unassigned.append(img_id)
        pages = [pages_by_index[index] for index in sorted(pages_by_index)]

        for img_id in unassigned:
            current_rects = image_rects[img_id]
            assigned_page = None

            for page in pages:
                if fits(page, current_rects):
                    assigned_page = page
                    break

            if assigned_page is None:
                assigned_page = {'index': page_global_index, 'image_ids': [], 'occupancy': []}
                page_global_index += 1
                pages.append(assigned_page)

            assigned_page['image_ids'].append(img_id)
            assigned_page['occupancy'].extend(current_rects)

        for page in pages:
            canvas = np.full((H, W, 3), 255, dtype=np.uint8)
            first_id = page['image_ids'][0]
            first_img_info = image_info_map[first_id]
            img_dir_rel = os.path.dirname(first_img_info['file_name'])

            for img_id in page['image_ids']:
                img_info = image_info_map[img_id]
                src_path = os.path.join(coco_folder, img_info['file_name'])
                src_img = cv2.imread(src_path)

                if src_img is None:
                    continue

                anns = image_rects.get(img_id, [])
                for (r_x1, r_y1, r_x2, r_y2, cat_name) in anns:
                    if cat_name.startswith('box_'):
                        continue
                    r_x1_c = max(0, r_x1)
                    r_y1_c = max(0, r_y1)
                    r_x2_c = min(W, r_x2)
                    r_y2_c = min(H, r_y2)

                    if r_x2_c > r_x1_c and r_y2_c > r_y1_c:
                        roi = src_img[r_y1_c:r_y2_c, r_x1_c:r_x2_c]
                        canvas[r_y1_c:r_y2_c, r_x1_c:r_x2_c] = roi
            
            new_fname = f"{page['index']}.png"
            temp_fname = f"temp_packed_{page['index']}.png"

            save_path_abs = os.path.join(coco_folder, img_dir_rel, temp_fname)
            final_path_abs = os.path.join(coco_folder, img_dir_rel, new_fname)

            os.makedirs(os.path.dirname(save_path_abs), exist_ok=True)
            save_image_with_metadata(canvas, save_path_abs, save_path_abs)

            new_rel_path = os.path.join(img_dir_rel, new_fname).replace('\\', '/')

            new_files.append({
                'temp_abs': save_path_abs,
                'final_abs': final_path_abs,
                'final_rel': new_rel_path,
                'image_ids': page['image_ids']
            })

    for item in new_files:
        for img_id in item['image_ids']:
            image_info_map[img_id]['file_name'] = item['final_rel']

    with open(coco_json, 'w') as f:
        json.dump(data, f, indent=4)

    for item in new_files:
        if os.path.exists(item['temp_abs']):
            if os.path.exists(item['final_abs']):
                os.remove(item['final_abs'])
            os.rename(item['temp_abs'], item['final_abs'])

    final_files = set(os.path.normpath(item['final_abs']) for item in new_files)
    
    for old_path in old_files:
        if old_path in final_files: 
            continue
        if os.path.exists(old_path):
            try:
                os.remove(old_path)
            except Exception as e:
                logger.warning(f"Failed to remove {old_path}: {e}")

def replace_extension(i, file_name):
    folder_name = os.path.dirname(file_name)
    new_base_name = f'{i}.png'
    return os.path.join(folder_name, new_base_name)

def save_image_with_metadata(image, image_path, new_path):
    try:
        pil_image = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))

        metadata = PngInfo()

        metadata.add_text('ok_compressed', '1')
        metadata.add_text("Author", "ok_compress")
        metadata.add_text("Description", "This is a sample image")

        if os.path.normpath(image_path) != os.path.normpath(new_path):
            os.remove(image_path)
        pil_image.save(new_path, 'PNG', optimize=True, pnginfo=metadata)
        return image_path
    except Exception as e:
        logger.error(f'save_image_with_metadata error {image} {image_path}', e)
        raise e
