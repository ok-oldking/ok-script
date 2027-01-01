# Input back ends. Methods that work on every OS are imported unconditionally;
# Win32 window input (PostMessage, SendInput, pydirectinput) is only imported on
# Windows. Add another OS's input methods in its own block.
from ok.util.os_support import IS_WINDOWS, IS_MACOS

from ok.device.interaction_methods.adb import ADBInteraction
from ok.device.interaction_methods.base import BaseInteraction
from ok.device.interaction_methods.browser import BrowserInteraction
from ok.device.interaction_methods.do_nothing import DoNothingInteraction
from ok.device.interaction_methods.keys import ADB_KEY_MAP, PYDIRECT_KEY_MAP, normalize_pydirect_key, vk_key_dict
from ok.device.interaction_methods.pynput import PynputInteraction
from ok.device.interaction_methods.swipe import insert_swipe

if IS_WINDOWS:
    from ok.device.interaction_methods.foreground_post_message import ForegroundPostMessageInteraction
    from ok.device.interaction_methods.genshin import GenshinInteraction, INPUT, MOUSEINPUT, SendInput
    from ok.device.interaction_methods.post_message import PostMessageInteraction
    from ok.device.interaction_methods.pydirect import PyDirectInteraction
else:
    from ok.util.os_support import unsupported_class

    # Stand-ins keep imports and isinstance checks working; using them raises
    # PlatformNotSupportedError.
    ForegroundPostMessageInteraction = unsupported_class('ForegroundPostMessageInteraction')
    GenshinInteraction = unsupported_class('GenshinInteraction')
    PostMessageInteraction = unsupported_class('PostMessageInteraction')
    PyDirectInteraction = unsupported_class('PyDirectInteraction')

if IS_MACOS:
    from ok.device.interaction_methods.quartz import QuartzForegroundInteraction
