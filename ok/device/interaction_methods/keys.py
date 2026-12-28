from ok.device.interaction_methods import vk_codes

PYDIRECT_KEY_MAP = {
    'alt_l': 'altleft',
    'alt_r': 'altright',
    'lalt': 'altleft',
    'ralt': 'altright',
    'ctrl_l': 'ctrlleft',
    'ctrl_r': 'ctrlright',
    'lctrl': 'ctrlleft',
    'rctrl': 'ctrlright',
    'lcontrol': 'ctrlleft',
    'rcontrol': 'ctrlright',
    'shift_l': 'shiftleft',
    'shift_r': 'shiftright',
    'lshift': 'shiftleft',
    'rshift': 'shiftright',
    'page_up': 'pageup',
    'page_down': 'pagedown',
    'caps_lock': 'capslock',
    'num_lock': 'numlock',
    'scroll_lock': 'scrolllock',
    'print_screen': 'printscreen',
    'cmd': 'win',
    'cmd_l': 'win',
    'cmd_r': 'win',
    'command': 'win',
    'meta': 'win',
    'windows': 'win',
}



def normalize_pydirect_key(key):
    key = str(key)
    return PYDIRECT_KEY_MAP.get(key.lower(), key)



vk_key_dict = {
    'F1': vk_codes.VK_F1,
    'F2': vk_codes.VK_F2,
    'F3': vk_codes.VK_F3,
    'F4': vk_codes.VK_F4,
    'F5': vk_codes.VK_F5,
    'F6': vk_codes.VK_F6,
    'F7': vk_codes.VK_F7,
    'F8': vk_codes.VK_F8,
    'F9': vk_codes.VK_F9,
    'F10': vk_codes.VK_F10,
    'F11': vk_codes.VK_F11,
    'F12': vk_codes.VK_F12,
    'ESC': vk_codes.VK_ESCAPE,
    'CTRL': vk_codes.VK_CONTROL,
    'CONTROL': vk_codes.VK_CONTROL,
    'LCTRL': vk_codes.VK_LCONTROL,
    'RCTRL': vk_codes.VK_RCONTROL,
    'CTRL_L': vk_codes.VK_LCONTROL,
    'CTRL_R': vk_codes.VK_RCONTROL,
    'LCONTROL': vk_codes.VK_LCONTROL,
    'RCONTROL': vk_codes.VK_RCONTROL,
    'ALT': vk_codes.VK_MENU,
    'LALT': vk_codes.VK_LMENU,
    'RALT': vk_codes.VK_RMENU,
    'ALT_L': vk_codes.VK_LMENU,
    'ALT_R': vk_codes.VK_RMENU,
    'SHIFT': vk_codes.VK_SHIFT,
    'LSHIFT': vk_codes.VK_LSHIFT,
    'RSHIFT': vk_codes.VK_RSHIFT,
    'SHIFT_L': vk_codes.VK_LSHIFT,
    'SHIFT_R': vk_codes.VK_RSHIFT,
    'TAB': vk_codes.VK_TAB,
    'ENTER': vk_codes.VK_RETURN,
    'RETURN': vk_codes.VK_RETURN,
    'SPACE': vk_codes.VK_SPACE,
    'LEFT': vk_codes.VK_LEFT,
    'UP': vk_codes.VK_UP,
    'RIGHT': vk_codes.VK_RIGHT,
    'DOWN': vk_codes.VK_DOWN,
    'BACKSPACE': vk_codes.VK_BACK,
    'PAGEUP': vk_codes.VK_PRIOR,
    'PAGE_UP': vk_codes.VK_PRIOR,
    'PAGEDOWN': vk_codes.VK_NEXT,
    'PAGE_DOWN': vk_codes.VK_NEXT,
    'HOME': vk_codes.VK_HOME,
    'END': vk_codes.VK_END,
    'INSERT': vk_codes.VK_INSERT,
    'DELETE': vk_codes.VK_DELETE,
    'CAPSLOCK': vk_codes.VK_CAPITAL,
    'CAPS_LOCK': vk_codes.VK_CAPITAL,
    'NUMLOCK': vk_codes.VK_NUMLOCK,
    'NUM_LOCK': vk_codes.VK_NUMLOCK,
    **{f'{prefix}{i}': vk_codes.VK_NUMPAD0 + i for prefix in ('NUM', 'NUMPAD') for i in range(10)},
    'SCROLLLOCK': vk_codes.VK_SCROLL,
    'SCROLL_LOCK': vk_codes.VK_SCROLL,
    'PRINTSCREEN': vk_codes.VK_SNAPSHOT,
    'PRINT_SCREEN': vk_codes.VK_SNAPSHOT,
    'WIN': vk_codes.VK_LWIN,
    'WINDOWS': vk_codes.VK_LWIN,
    'COMMAND': vk_codes.VK_LWIN,
    'CMD': vk_codes.VK_LWIN,
    'CMD_L': vk_codes.VK_LWIN,
    'CMD_R': vk_codes.VK_RWIN,
    'META': vk_codes.VK_LWIN,
    # Add more keys as needed
}



ADB_KEY_MAP = {
    'esc': 'KEYCODE_ESCAPE',
    'enter': 'KEYCODE_ENTER',
    'return': 'KEYCODE_ENTER',
    'space': 'KEYCODE_SPACE',
    'backspace': 'KEYCODE_DEL',
    'delete': 'KEYCODE_FORWARD_DEL',
    'tab': 'KEYCODE_TAB',
    'home': 'KEYCODE_HOME',
    'pageup': 'KEYCODE_PAGE_UP',
    'page_up': 'KEYCODE_PAGE_UP',
    'pagedown': 'KEYCODE_PAGE_DOWN',
    'page_down': 'KEYCODE_PAGE_DOWN',
    'up': 'KEYCODE_DPAD_UP',
    'down': 'KEYCODE_DPAD_DOWN',
    'left': 'KEYCODE_DPAD_LEFT',
    'right': 'KEYCODE_DPAD_RIGHT',
    'alt': 'KEYCODE_ALT_LEFT',
    'lalt': 'KEYCODE_ALT_LEFT',
    'alt_l': 'KEYCODE_ALT_LEFT',
    'ralt': 'KEYCODE_ALT_RIGHT',
    'alt_r': 'KEYCODE_ALT_RIGHT',
    'alt_gr': 'KEYCODE_ALT_RIGHT',
    'ctrl': 'KEYCODE_CTRL_LEFT',
    'control': 'KEYCODE_CTRL_LEFT',
    'lctrl': 'KEYCODE_CTRL_LEFT',
    'lcontrol': 'KEYCODE_CTRL_LEFT',
    'ctrl_l': 'KEYCODE_CTRL_LEFT',
    'rctrl': 'KEYCODE_CTRL_RIGHT',
    'rcontrol': 'KEYCODE_CTRL_RIGHT',
    'ctrl_r': 'KEYCODE_CTRL_RIGHT',
    'shift': 'KEYCODE_SHIFT_LEFT',
    'lshift': 'KEYCODE_SHIFT_LEFT',
    'shift_l': 'KEYCODE_SHIFT_LEFT',
    'rshift': 'KEYCODE_SHIFT_RIGHT',
    'shift_r': 'KEYCODE_SHIFT_RIGHT',
    'capslock': 'KEYCODE_CAPS_LOCK',
    'caps_lock': 'KEYCODE_CAPS_LOCK',
    'numlock': 'KEYCODE_NUM_LOCK',
    'num_lock': 'KEYCODE_NUM_LOCK',
    'scrolllock': 'KEYCODE_SCROLL_LOCK',
    'scroll_lock': 'KEYCODE_SCROLL_LOCK',
    'printscreen': 'KEYCODE_SYSRQ',
    'print_screen': 'KEYCODE_SYSRQ',
}

XBUTTON1 = 0x0001
XBUTTON2 = 0x0002
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100

WM_XBUTTONDOWN = 0x020B
WM_XBUTTONUP = 0x020C
MK_XBUTTON1 = 0x0020
MK_XBUTTON2 = 0x0040

MOUSE_BUTTON_MAP = {
    'mouse4': XBUTTON1,
    'xbutton1': XBUTTON1,
    'mouse5': XBUTTON2,
    'xbutton2': XBUTTON2,
}


def is_mouse_button(key) -> bool:
    if not isinstance(key, str):
        return False
    return key.strip().lower() in MOUSE_BUTTON_MAP


def get_mouse_button(key) -> int:
    if not isinstance(key, str):
        return 0
    return MOUSE_BUTTON_MAP.get(key.strip().lower(), 0)

