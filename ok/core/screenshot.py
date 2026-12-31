import os
import queue
import re
import sys
import threading
import time
from datetime import datetime

import cv2
from PIL import Image, ImageFont, ImageDraw
from ok import Box, og
from ok import Logger
from ok.core.events import communicate
from ok.util.blur import apply_blur_areas, get_blur_algorithm
from ok.util.file import find_first_existing_file, clear_folder, sanitize_filename, \
    get_relative_path

logger = Logger.get_logger(__name__)
_CLEANUP_FOLDERS = object()


class Screenshot:

    def __init__(self, exit_event, debug):
        self.queue = []
        self.time_to_expire = 4
        self.ui_dict = {}
        self.color_map = {
            "red": (255, 60, 60, 255),
            "green": (60, 255, 60, 255),
            "blue": (60, 60, 255, 255)
        }
        self.exit_event = exit_event
        self.debug = debug
        communicate.draw_box.connect(self.draw_box)
        communicate.clear_box.connect(self.clear_box)
        communicate.screenshot.connect(self.screenshot)
        self.click_screenshot_folder = get_relative_path(
            og.ok.config.get("click_screenshots_folder")) if og.ok.config.get(
            "click_screenshots_folder") else None
        configured_screenshot_folder = og.ok.config.get("screenshots_folder")
        self.screenshot_folder_configured = bool(configured_screenshot_folder)
        self.screenshot_folder = get_relative_path(configured_screenshot_folder or "screenshots")
        logger.debug(f"init Screenshot {self.screenshot_folder} {self.click_screenshot_folder}")
        if self.click_screenshot_folder is not None or self.screenshot_folder is not None:
            self.task_queue = queue.Queue()
            self.exit_event.bind_queue(self.task_queue)
            self.thread = threading.Thread(target=self._worker, name="screenshot")
            self.thread.start()
            font = None
            if sys.platform == 'darwin':
                font = '/System/Library/Fonts/PingFang.ttc'
            elif os.environ.get('WINDIR'):
                font = find_first_existing_file(
                    ['msyh.ttc', 'msyh.ttf', 'simsun.ttf', 'simsun.ttc', 'arial.ttf', 'arial.ttc'],
                    os.path.join(os.environ['WINDIR'], 'Fonts'))
            if font and os.path.isfile(font):
                logger.debug(f"load font {font}")
                self.pil_font = ImageFont.truetype(font, 30)
            else:
                logger.debug("load default font")
                self.pil_font = ImageFont.load_default(30)

            # Directory walks can be expensive with a large screenshot
            # history. Run cleanup on the existing worker before processing
            # the first screenshot instead of blocking application startup.
            self.task_queue.put(_CLEANUP_FOLDERS)
        else:
            self.task_queue = None

    def screenshot(self, frame, name, show_box, frame_box):
        if self.screenshot_folder is not None and frame is not None:
            folder = self.screenshot_folder
            if name and ('/' in name or '\\' in name):
                name = name.replace('\\', '/')
                sub, name = name.rsplit('/', 1)
                folder = os.path.join(folder, sub)
                if not os.path.exists(folder):
                    os.makedirs(folder, exist_ok=True)
            self.add_task(frame, folder, name, show_box, frame_box)

    def clear_box(self):
        self.ui_dict.clear()

    def draw_box(self, key: str = None, boxes=None, color="red", frame=None, debug=True):
        if boxes is None:
            return
        if isinstance(boxes, Box):
            boxes = [boxes]
        if len(boxes) == 0:
            return
        if key is None:
            key = boxes[0].name
        boxes = boxes[:100]
        timestamp = time.time()
        q_color = self.color_map.get(color, self.color_map.get("red"))
        self.remove_expired()
        if key:
            self.ui_dict[key] = [boxes, timestamp, q_color]
        else:
            for box in boxes:
                self.ui_dict[box.name] = [[box], timestamp, q_color]
        if self.click_screenshot_folder is not None and frame is not None:
            self.add_task(frame, self.click_screenshot_folder, key)

    def remove_expired(self):
        current_time = time.time()
        for key in list(self.ui_dict.keys()):
            if current_time - self.ui_dict[key][1] > self.time_to_expire:
                del self.ui_dict[key]

    def add_task(self, frame, folder, name=None, show_box=False, frame_box=None):
        if self.task_queue is not None:
            self.task_queue.put(
                (frame, self.ui_dict.copy(), folder, screenshot_file_stem(name), show_box, frame_box))

    def _worker(self):
        while True and not self.exit_event.is_set():
            task = self.task_queue.get()
            if task is None:
                logger.debug("Task queue get is None quit")
                break
            if task is _CLEANUP_FOLDERS:
                self._cleanup_folders()
                self.task_queue.task_done()
                continue
            self.generate_screen_shot(task[0], task[1], task[2], task[3], task[4], task[5])
            self.task_queue.task_done()

    def _cleanup_folders(self):
        limit = 300 * 1024 * 1024
        if get_folder_size(self.click_screenshot_folder) > limit:
            clear_folder(self.click_screenshot_folder)
        else:
            remove_old_files(self.click_screenshot_folder, 7)

        if ((self.debug and self.screenshot_folder_configured)
                or get_folder_size(self.screenshot_folder) > limit):
            logger.info(f'clear {self.screenshot_folder}')
            clear_folder(self.screenshot_folder)
        else:
            logger.info(f'remove_old_files {self.screenshot_folder}')
            remove_old_files(self.screenshot_folder, 7)

    def generate_screen_shot(self, frame, ui_dict, folder, name, show_box, frame_box, processor=None):
        if folder is None:
            return
        if show_box:
            # UI captures pass the live mapping, which task events can update
            # while image processing or drawing releases the GIL.
            ui_dict = ui_dict.copy()
        pil_image = self.to_pil_image(frame, processor=processor)
        if pil_image is None:
            return

        if frame_box is None:
            x_offset, y_offset = 0, 0
        else:
            x_offset, y_offset = -frame_box.x, -frame_box.y

        name = unique_screenshot_stem(folder, sanitize_filename(name))
        original_name = self.save_pil_image(name + '_original', folder, pil_image)

        if show_box and len(ui_dict) > 0:
            draw = ImageDraw.Draw(pil_image)

            for key, value in ui_dict.items():
                boxes = value[0]
                color = value[2]
                for box in boxes:
                    width = box.width
                    height = box.height
                    if width <= 0 or height <= 0:
                        logger.error(f"box height and width <=0 {box}")
                        continue
                    x = box.x + x_offset
                    y = box.y + y_offset
                    draw.rectangle([x, y, x + width, y + height], outline=color, width=2)
                    text = f"{box.name or key}"
                    if box.confidence > 0:
                        text += f"_{round(box.confidence * 100)}"
                    draw.multiline_text((x, y + height + 8), text, fill=color,
                                        font=self.pil_font, stroke_width=1, stroke_fill="black")
            self.save_pil_image(name + '_boxed', folder, pil_image)
        return original_name

    @staticmethod
    def save_pil_image(name, folder, pil_image):
        name = sanitize_filename(name)
        file = os.path.join(folder, f"{name}.png")
        try:
            pil_image.save(file)
        except OSError:
            stem = unique_screenshot_stem(folder, get_current_time_formatted(), suffix='')
            file = os.path.join(folder, f"{stem}.png")
            pil_image.save(file)
            logger.error(f'save pil_image failed, use only timestamp as name {pil_image}')
        file = os.path.abspath(file)
        logger.info(f'screenshot saved: {file}')
        return file

    def stop(self):
        logger.debug(f'stop screenshot')
        if self.task_queue is not None:
            self.task_queue.put(None)

    def to_pil_image(self, frame, processor=None):
        if frame is None:
            return None
        frame = apply_blur_areas(frame, og.config.get('blur_area'),
                                 get_blur_algorithm(getattr(og, 'global_config', None)))
        if processor is None:
            processor = og.config.get('screenshot_processor')
        if processor:
            frame = processor(frame.copy())
        if len(frame.shape) == 2:
            frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
        return Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))


def get_folder_size(folder):
    total = 0
    if folder and os.path.exists(folder):
        for dirpath, _, filenames in os.walk(folder):
            for f in filenames:
                fp = os.path.join(dirpath, f)
                if not os.path.islink(fp):
                    total += os.path.getsize(fp)
    return total


def remove_old_files(folder, days):
    if folder:
        if os.path.exists(folder):
            cutoff = time.time() - (days * 86400)
            for dirpath, _, filenames in os.walk(folder):
                for f in filenames:
                    fp = os.path.join(dirpath, f)
                    try:
                        if os.path.getmtime(fp) < cutoff:
                            os.remove(fp)
                    except OSError:
                        pass
        else:
            logger.info('mkdirs {}'.format(folder))
            os.makedirs(folder)


def get_current_time_formatted(now=None):
    # Date first and zero padded so names sort chronologically across days.
    now = now or datetime.now()
    return now.strftime("%Y-%m-%d_%H-%M-%S-") + str(now.microsecond // 1000).zfill(3)


def screenshot_file_stem(name=None, now=None):
    """Build ``<YYYY-MM-DD_HH-MM-SS-mmm>_<name>`` for a screenshot file.

    The ``_original.png`` / ``_boxed.png`` suffix is added when saving, so a
    capture named ``foo`` can be found with a ``*_foo_original.png`` glob.
    """
    name = re.sub(r'\s+', '_', str(name).strip()) if name else 'screenshot'
    return f'{get_current_time_formatted(now)}_{name}'


def unique_screenshot_stem(folder, stem, suffix='_original'):
    """Append ``_2``, ``_3``... to ``stem`` while ``<stem><suffix>.png`` exists.

    Only the original is checked so the ``_original`` / ``_boxed`` pair keeps
    the same stem.
    """
    candidate = stem
    index = 2
    while os.path.exists(os.path.join(folder, f'{candidate}{suffix}.png')):
        candidate = f'{stem}_{index}'
        index += 1
    return candidate
