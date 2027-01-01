import os
import threading

from ok.core.icons import Icon
from ok.util.config import ConfigOption, Config
from ok.util.file import get_relative_path, read_json_file, write_json_file
from ok.util.logger import Logger

logger = Logger.get_logger("GlobalConfig")

APP_LAUNCHER_OPTION_NAME = 'App Launcher'
APP_LAUNCHER_AUTO_START = 'Auto Start {app_name}'
APP_LAUNCHER_UPDATE_METHOD = 'Auto Update'
APP_LAUNCHER_ACTION = 'Launcher'
APP_LAUNCHER_OPEN = 'Open Launcher'
KILL_LAUNCHER_AFTER_START = 'Kill Launcher After Start'
ENABLE_MCP_SERVER = 'Enable MCP Server'
CREATE_START_MENU_SHORTCUT = 'Create Start Menu Shortcut'
CREATE_DESKTOP_SHORTCUT = 'Create Desktop Shortcut'
NOTIFICATION_OPTION_NAME = 'Notification'
SYSTEM_NOTIFICATION_ENABLED = 'System Notification'
BARK_NOTIFICATION_ENABLED = 'Bark Notification'
BARK_SERVER_URL = 'Bark Server URL'
BARK_DEVICE_KEY = 'Bark Device Key'
BARK_GROUP = 'Bark Group'
BARK_ICON = 'Bark Icon'
BARK_SOUND = 'Bark Sound'
BARK_LEVEL = 'Bark Level'
BARK_URL = 'Bark URL'
BARK_ARCHIVE = 'Bark Archive'
DISCORD_NOTIFICATION_ENABLED = 'Discord Notification'
DISCORD_WEBHOOK = 'Discord Webhook'
QQ_NOTIFICATION_ENABLED = 'QQ Desktop Notification (Not Reliable)'
QQ_NICKNAME = 'QQ Desktop Nickname'
WECHAT_NOTIFICATION_ENABLED = 'WeChat Desktop Notification (Not Reliable)'
WECHAT_NICKNAME = 'WeChat Desktop Nickname'
TELEGRAM_NOTIFICATION_ENABLED = 'Telegram Notification'
TELEGRAM_BOT_TOKEN = 'Telegram Bot Token'
TELEGRAM_CHAT_ID = 'Telegram Chat ID'
WECOM_NOTIFICATION_ENABLED = 'Enterprise WeChat Webhook Notification'
WECOM_WEBHOOK = 'Enterprise WeChat Webhook URL'
QQ_BOT_NOTIFICATION_ENABLED = 'QQ Bot API Notification'
QQ_BOT_APP_ID = 'QQ Bot API App ID'
QQ_BOT_TOKEN = 'QQ Bot API Token'
QQ_BOT_CHANNEL_ID = 'QQ Bot API Channel ID'
PUSHPLUS_NOTIFICATION_ENABLED = 'PushPlus Notification'
PUSHPLUS_TOKEN = 'PushPlus Token'
PUSHPLUS_TOPIC = 'PushPlus Topic'
NTFY_NOTIFICATION_ENABLED = 'ntfy Notification'
NTFY_TOPIC_URL = 'ntfy Topic URL'
NTFY_TOKEN = 'ntfy Access Token'
WXPUSHER_NOTIFICATION_ENABLED = 'WxPusher Notification'
SMTP_NOTIFICATION_ENABLED = 'SMTP Notification'
SMTP_HOST = 'SMTP Host'
SMTP_PORT = 'SMTP Port'
SMTP_USERNAME = 'SMTP Username'
SMTP_PASSWORD = 'SMTP Password'
SMTP_USE_TLS = 'SMTP Use TLS'
SMTP_DEFAULT_SENDER = 'SMTP Default Sender'
SMTP_DEFAULT_RECIPIENT = 'SMTP Default Recipient'

_LEGACY_NOTIFICATION_KEYS = {
    'QQ Notification': QQ_NOTIFICATION_ENABLED,
    'QQ Desktop Notification': QQ_NOTIFICATION_ENABLED,
    'QQ Nickname': QQ_NICKNAME,
    'WeChat Notification': WECHAT_NOTIFICATION_ENABLED,
    'WeChat Desktop Notification': WECHAT_NOTIFICATION_ENABLED,
    'WeChat Nickname': WECHAT_NICKNAME,
}
UPDATE_METHOD_LABELS = {
    'Manual Update': 'MANUAL_UPDATE',
    'Automatic Update(Release Only)': 'AUTO_UPDATE',
    'Automatic Update (Pre-release)': 'AUTO_UPDATE_PRE_RELEASE',
}
UPDATE_METHOD_VALUES = {value: label for label, value in UPDATE_METHOD_LABELS.items()}

# Settings show Basic Options in these groups, ordered by each group's first key.
BASIC_GROUP_GAME = 'Game'
BASIC_GROUP_TASKS = 'Tasks'
BASIC_GROUP_APPLICATION = 'Application'
BASIC_GROUP_SHORTCUTS = 'Shortcuts'
BASIC_GROUP_DEVELOPER = 'Developer'
BASIC_GROUP_BLUR = 'Blur'
RESIZE_GAME_WINDOW_TO = 'Resize Game Window To'
RESIZE_WHEN_UNSUPPORTED = 'Only When Unsupported'

_basic_options_default = {
    'Auto Start Game When App Starts': False,
    'Exit App when Game Exits': False,
    'Auto Resize Game Window': True,
    'Mute Game while in Background': False,
    'Launch with DX11': False,
    'Start/Stop': 'F9',
    'Trigger Interval': 1,
    'Minimize Window to System Tray when Closing': False,
    KILL_LAUNCHER_AFTER_START: True,
    CREATE_START_MENU_SHORTCUT: True,
    CREATE_DESKTOP_SHORTCUT: True,
    ENABLE_MCP_SERVER: False,
}
_basic_options_group = {
    'Auto Start Game When App Starts': BASIC_GROUP_GAME,
    'Exit App when Game Exits': BASIC_GROUP_GAME,
    'Auto Resize Game Window': BASIC_GROUP_GAME,
    RESIZE_GAME_WINDOW_TO: BASIC_GROUP_GAME,
    'Mute Game while in Background': BASIC_GROUP_GAME,
    'Launch with DX11': BASIC_GROUP_GAME,
    'Start/Stop': BASIC_GROUP_TASKS,
    'Trigger Interval': BASIC_GROUP_TASKS,
    'Minimize Window to System Tray when Closing': BASIC_GROUP_APPLICATION,
    KILL_LAUNCHER_AFTER_START: BASIC_GROUP_APPLICATION,
    CREATE_START_MENU_SHORTCUT: BASIC_GROUP_SHORTCUTS,
    CREATE_DESKTOP_SHORTCUT: BASIC_GROUP_SHORTCUTS,
    ENABLE_MCP_SERVER: BASIC_GROUP_DEVELOPER,
    'Enable Blur': BASIC_GROUP_BLUR,
    'Blur Algorithm': BASIC_GROUP_BLUR,
    'Blur Interval': BASIC_GROUP_BLUR,
}
_shortcut_options_default = {
    CREATE_START_MENU_SHORTCUT: True,
    CREATE_DESKTOP_SHORTCUT: True,
}
_shortcut_options_description = {
    CREATE_START_MENU_SHORTCUT: 'Create or update the Start Menu shortcut when the app starts',
    CREATE_DESKTOP_SHORTCUT: 'Create or update the Desktop shortcut when the app starts',
}
_basic_options_type = {ENABLE_MCP_SERVER: {'type': 'mcp_server'},
                       'Start/Stop': {'type': "drop_down", 'options': ['None', 'F9', 'F10', 'F11', 'F12']}}
_basic_options_description = {ENABLE_MCP_SERVER: 'Allow local coding agents to control this app and run Python code',
                              'Start/Stop': 'HotKey',
                              'Trigger Interval': 'Increase Delay between Trigger Tasks to Reduce CPU/GPU Usage(Milliseconds)',
                              **_shortcut_options_description}


def shortcut_supported():
    """Whether this launch allows PyAppify to create shortcuts."""
    if os.name != 'nt' or os.environ.get('OK_DISABLE_PYAPPIFY') == '1':
        return False
    try:
        import pyappify
    except ImportError:
        return False
    return callable(getattr(pyappify, 'create_shortcut', None)) and not is_http_setup(pyappify)


def is_http_setup(pyappify_module):
    """NSIS owns both shortcuts for HTTP installs, even though they update like ZIPs."""
    path = getattr(pyappify_module, 'app_json_path', None)
    return bool(path) and os.path.isfile(os.path.join(os.path.dirname(path), 'pyappify-http-setup.json'))


def is_portable_install(pyappify_module):
    """Package and standalone archives can have app.json without a managed launcher."""
    check = getattr(pyappify_module, 'is_package_install', None)
    if callable(check):
        try:
            if check():
                return True
        except Exception as error:
            logger.warning(f'Cannot check PyAppify package state: {error}')

    get_path = getattr(pyappify_module, 'get_app_json_path', None)
    if not callable(get_path):
        return False
    try:
        path = get_path()
        return bool(path) and any(
            os.path.isfile(os.path.join(os.path.dirname(path), marker))
            for marker in ('pyappify-package.json', 'pyappify-portable.json')
        )
    except Exception as error:
        logger.warning(f'Cannot check PyAppify archive markers: {error}')
        return False


def setup_manages_desktop_shortcut(pyappify_module):
    """Respect the 2.x installer's desktop choice without changing saved app preferences."""
    version = getattr(pyappify_module, 'pyappify_version', None)
    return (isinstance(version, str) and version.startswith(('2.', 'v2.'))
            and bool(getattr(pyappify_module, 'pyappify_executable', None))
            and not is_portable_install(pyappify_module))


def _apply_basic_option_groups(config_type, keys):
    """Tag known Basic Options keys with their settings group, copying each type dict."""
    for key in keys:
        group = _basic_options_group.get(key)
        if group is None:
            continue
        the_type = config_type.get(key)
        if isinstance(the_type, dict) and the_type.get('hidden'):
            continue
        config_type[key] = {**(the_type if isinstance(the_type, dict) else {}), 'group': group}


_blur_options_default = {'Enable Blur': False, 'Blur Algorithm': 'Inpaint', 'Blur Interval': 1}
_blur_options_type = {
    'Enable Blur': {'sub_configs': {True: ['Blur Algorithm', 'Blur Interval']}},
    'Blur Algorithm': {'type': 'drop_down', 'options': ['Blur', 'Inpaint']},
    'Blur Interval': {'min': 0}
}
_blur_options_description = {
    'Enable Blur': 'Blur Game UID etc to enhance OLED life',
    'Blur Algorithm': 'Method used to obscure configured areas',
    'Blur Interval': 'Seconds between processed overlay updates'
}


_resize_description = ('Size the game window is resized to and kept at after the game starts. '
                       'The --resize command line argument overrides it')


def resize_size_options(resize_to):
    """``WIDTHxHEIGHT`` labels for the app's ``supported_resolution['resize_to']`` sizes."""
    options = []
    for size in resize_to or ():
        try:
            label = f'{int(size[0])}x{int(size[1])}'
        except (TypeError, ValueError, IndexError):
            continue
        if label not in options:
            options.append(label)
    return options


def _resize_option_type(sizes):
    return {'type': 'drop_down', 'options': [RESIZE_WHEN_UNSUPPORTED] + sizes}


def create_basic_options(enable_blur=False, resize_to=None):
    default = dict(_basic_options_default)
    config_type = dict(_basic_options_type)
    description = dict(_basic_options_description)
    if sizes := resize_size_options(resize_to):
        default[RESIZE_GAME_WINDOW_TO] = RESIZE_WHEN_UNSUPPORTED
        config_type[RESIZE_GAME_WINDOW_TO] = _resize_option_type(sizes)
        config_type['Auto Resize Game Window'] = {'sub_configs': {True: [RESIZE_GAME_WINDOW_TO]}}
        description[RESIZE_GAME_WINDOW_TO] = _resize_description
    if enable_blur:
        default.update(_blur_options_default)
        config_type.update(_blur_options_type)
        description.update(_blur_options_description)
    _apply_basic_option_groups(config_type, default)
    return ConfigOption('Basic Options', default, config_type=config_type,
                        config_description=description, icon=Icon.GAME)


basic_options = create_basic_options()


def create_notification_options():
    default = {
        SYSTEM_NOTIFICATION_ENABLED: True,
        BARK_NOTIFICATION_ENABLED: False,
        BARK_SERVER_URL: 'https://api.day.app',
        BARK_DEVICE_KEY: '',
        BARK_GROUP: '',
        BARK_ICON: '',
        BARK_SOUND: '',
        BARK_LEVEL: 'active',
        BARK_URL: '',
        BARK_ARCHIVE: 'App Default',
        DISCORD_NOTIFICATION_ENABLED: False,
        DISCORD_WEBHOOK: '',
        TELEGRAM_NOTIFICATION_ENABLED: False,
        TELEGRAM_BOT_TOKEN: '',
        TELEGRAM_CHAT_ID: '',
        WECOM_NOTIFICATION_ENABLED: False,
        WECOM_WEBHOOK: '',
        QQ_BOT_NOTIFICATION_ENABLED: False,
        QQ_BOT_APP_ID: '',
        QQ_BOT_TOKEN: '',
        QQ_BOT_CHANNEL_ID: '',
        PUSHPLUS_NOTIFICATION_ENABLED: False,
        PUSHPLUS_TOKEN: '',
        PUSHPLUS_TOPIC: '',
        NTFY_NOTIFICATION_ENABLED: False,
        NTFY_TOPIC_URL: '',
        NTFY_TOKEN: '',
        WXPUSHER_NOTIFICATION_ENABLED: False,
        SMTP_NOTIFICATION_ENABLED: False,
        SMTP_HOST: '',
        SMTP_PORT: 587,
        SMTP_USERNAME: '',
        SMTP_PASSWORD: '',
        SMTP_USE_TLS: True,
        SMTP_DEFAULT_SENDER: '',
        SMTP_DEFAULT_RECIPIENT: '',
        # Desktop automation is intentionally last and marked unreliable.
        QQ_NOTIFICATION_ENABLED: False,
        QQ_NICKNAME: '',
        WECHAT_NOTIFICATION_ENABLED: False,
        WECHAT_NICKNAME: '',
    }
    config_type = {
        BARK_NOTIFICATION_ENABLED: {
            'sub_configs': {True: [BARK_SERVER_URL, BARK_DEVICE_KEY, BARK_GROUP,
                                   BARK_ICON, BARK_SOUND, BARK_LEVEL, BARK_URL, BARK_ARCHIVE]}},
        BARK_SERVER_URL: {'type': 'line_edit', 'minimum_width': 480, 'maximum_width': 640},
        BARK_DEVICE_KEY: {'type': 'line_edit'},
        BARK_GROUP: {'type': 'line_edit'},
        BARK_ICON: {'type': 'line_edit', 'minimum_width': 480, 'maximum_width': 640},
        BARK_SOUND: {'type': 'line_edit'},
        BARK_LEVEL: {'type': 'drop_down', 'options': ['active', 'passive', 'timeSensitive', 'critical']},
        BARK_URL: {'type': 'line_edit', 'minimum_width': 480, 'maximum_width': 640},
        BARK_ARCHIVE: {'type': 'drop_down', 'options': ['App Default', 'Save', 'Do Not Save']},
        DISCORD_NOTIFICATION_ENABLED: {'sub_configs': {True: [DISCORD_WEBHOOK]}},
        DISCORD_WEBHOOK: {
            'type': 'line_edit', 'minimum_width': 480, 'maximum_width': 640},
        QQ_NOTIFICATION_ENABLED: {'sub_configs': {True: [QQ_NICKNAME]}},
        WECHAT_NOTIFICATION_ENABLED: {'sub_configs': {True: [WECHAT_NICKNAME]}},
        TELEGRAM_NOTIFICATION_ENABLED: {
            'sub_configs': {True: [TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID]}},
        WECOM_NOTIFICATION_ENABLED: {'sub_configs': {True: [WECOM_WEBHOOK]}},
        QQ_BOT_NOTIFICATION_ENABLED: {
            'sub_configs': {True: [QQ_BOT_APP_ID, QQ_BOT_TOKEN, QQ_BOT_CHANNEL_ID]}},
        PUSHPLUS_NOTIFICATION_ENABLED: {
            'sub_configs': {True: [PUSHPLUS_TOKEN, PUSHPLUS_TOPIC]}},
        PUSHPLUS_TOKEN: {'type': 'line_edit'},
        PUSHPLUS_TOPIC: {'type': 'line_edit'},
        NTFY_NOTIFICATION_ENABLED: {'sub_configs': {True: [NTFY_TOPIC_URL, NTFY_TOKEN]}},
        NTFY_TOPIC_URL: {'type': 'line_edit', 'minimum_width': 480, 'maximum_width': 640},
        NTFY_TOKEN: {'type': 'line_edit'},
        TELEGRAM_BOT_TOKEN: {'type': 'line_edit'},
        TELEGRAM_CHAT_ID: {'type': 'line_edit'},
        WECOM_WEBHOOK: {'type': 'line_edit', 'minimum_width': 480, 'maximum_width': 640},
        QQ_BOT_APP_ID: {'type': 'line_edit'},
        QQ_BOT_TOKEN: {'type': 'line_edit'},
        QQ_BOT_CHANNEL_ID: {'type': 'line_edit'},
        SMTP_NOTIFICATION_ENABLED: {
            'sub_configs': {True: [SMTP_HOST, SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD,
                                   SMTP_USE_TLS, SMTP_DEFAULT_SENDER, SMTP_DEFAULT_RECIPIENT]}},
        SMTP_HOST: {'type': 'line_edit', 'minimum_width': 480, 'maximum_width': 640},
        SMTP_USERNAME: {'type': 'line_edit'},
        SMTP_PASSWORD: {'type': 'line_edit'},
        SMTP_DEFAULT_SENDER: {'type': 'line_edit'},
        SMTP_DEFAULT_RECIPIENT: {'type': 'line_edit'},
    }
    descriptions = {
        BARK_NOTIFICATION_ENABLED: 'Send notifications through the Bark iOS app',
        BARK_SERVER_URL: 'Bark server URL; do not change unless needed',
        BARK_DEVICE_KEY: 'Device key registered in the Bark app',
        BARK_GROUP: 'Notification group; leave empty to send without a group',
        BARK_ICON: 'Notification icon URL; leave empty to use the app default icon',
        BARK_SOUND: 'Ringtone name; leave empty to use the app default',
        BARK_LEVEL: (
            'Normal: display immediately and wake the screen\n'
            'Passive: notification list only\n'
            'Time Sensitive: show during Focus\n'
            'Critical: sound even in silent mode'),
        BARK_URL: 'Link to open when the notification is tapped',
        BARK_ARCHIVE: 'Whether to save notifications in Bark history',
        SYSTEM_NOTIFICATION_ENABLED: 'Show notifications using the Windows system tray',
        DISCORD_NOTIFICATION_ENABLED: 'Send notifications to a Discord webhook',
        DISCORD_WEBHOOK: 'Discord channel webhook URL',
        QQ_NOTIFICATION_ENABLED: (
            'Requires the local QQ client window to be open and running'),
        QQ_NICKNAME: 'Exact QQ contact nickname',
        WECHAT_NOTIFICATION_ENABLED: (
            'Requires the local WeChat client window to be open and running'),
        WECHAT_NICKNAME: 'Exact WeChat contact nickname',
        TELEGRAM_NOTIFICATION_ENABLED: 'Send notifications through the Telegram Bot API',
        TELEGRAM_BOT_TOKEN: 'Telegram bot token from BotFather',
        TELEGRAM_CHAT_ID: 'Telegram user, group, or channel chat ID',
        WECOM_NOTIFICATION_ENABLED: 'Send notifications through an Enterprise WeChat group bot',
        WECOM_WEBHOOK: 'Enterprise WeChat group bot webhook URL',
        QQ_BOT_NOTIFICATION_ENABLED: 'Send notifications through the QQ Guild Bot API',
        QQ_BOT_APP_ID: 'QQ Bot application ID',
        QQ_BOT_TOKEN: 'QQ Bot application token',
        QQ_BOT_CHANNEL_ID: 'QQ channel ID to receive notifications',
        PUSHPLUS_NOTIFICATION_ENABLED: 'Send notifications through PushPlus (pushplus.plus)',
        PUSHPLUS_TOKEN: 'User or message token from pushplus.plus',
        PUSHPLUS_TOPIC: 'Optional group code; leave empty to send only to yourself',
        NTFY_NOTIFICATION_ENABLED: 'Send notifications through ntfy (ntfy.sh or a self-hosted server)',
        NTFY_TOPIC_URL: 'Full topic URL, e.g. https://ntfy.sh/your-topic',
        NTFY_TOKEN: 'Optional access token; leave empty for public topics',
        WXPUSHER_NOTIFICATION_ENABLED: (
            'Set the OK_SCRIPT_WXPUSHER_SPT environment variable to your personal token before launch. '
            'The fixed reminder does not indicate whether the task succeeded or failed.'),
        SMTP_NOTIFICATION_ENABLED: 'Send notifications through an SMTP email server',
        SMTP_HOST: 'SMTP server address (e.g. smtp.qq.com)',
        SMTP_PORT: 'SMTP server port (587 or 465)',
        SMTP_USERNAME: 'Username for SMTP authentication (your own email address)',
        SMTP_PASSWORD: 'Get an authorization code from your email settings',
        SMTP_USE_TLS: 'Enable TLS encryption (STARTTLS for 587, SMTPS for 465)',
        SMTP_DEFAULT_SENDER: 'Sender email address',
        SMTP_DEFAULT_RECIPIENT: 'Recipient email address(es), comma-separated',
    }
    return ConfigOption(
        NOTIFICATION_OPTION_NAME,
        default,
        description=(
            'Choose where notifications are delivered. Notifications always appear in the app; '
            'enable any additional providers you want to receive them.'),
        config_description=descriptions,
        config_type=config_type,
        icon=Icon.RINGER,
        show_at_tab=True,
    )


notification_options = create_notification_options()


def register_notification_options(global_config):
    # Preserve settings written before API providers were added, when the
    # desktop clients were labelled simply "QQ" and "WeChat".
    path = get_relative_path(Config.config_folder, f'{NOTIFICATION_OPTION_NAME}.json')
    existing = read_json_file(path)
    if isinstance(existing, dict):
        migrated = False
        for old_key, new_key in _LEGACY_NOTIFICATION_KEYS.items():
            if old_key in existing and new_key not in existing:
                existing[new_key] = existing.pop(old_key)
                migrated = True
        if migrated:
            write_json_file(path, existing)
    return global_config.get_config(create_notification_options())


class GlobalConfig:
    def __init__(self, config_options):
        self.configs = {}
        self.config_options = {}
        self.lock = threading.Lock()
        if config_options:
            for config_option in config_options:
                self.get_config(config_option)

    def get_config(self, option):
        with self.lock:
            if isinstance(option, str):
                if config := self.configs.get(option):
                    return config
                for config in self.configs.values():
                    if option in config:
                        return config
                raise RuntimeError(f'Can not find global config {option}')
            config = self.configs.get(option.name)
            if config is None:
                config = Config(option.name, option.default_config, validator=option.validator)
                self.configs[option.name] = config
                self.config_options[option.name] = option
            return config

    def register_config(self, option, config):
        """Register a config whose storage is managed outside the normal config folder."""
        with self.lock:
            existing = self.configs.get(option.name)
            if existing is not None:
                return existing
            self.configs[option.name] = config
            self.config_options[option.name] = option
            return config

    def get_config_desc(self, key):
        for config_option in self.config_options.values():
            desc_s = config_option.config_description
            if key in desc_s:
                return desc_s

    def get_all_visible_configs(self):
        with self.lock:
            configs = []
            # Filter out keys that start with '_'
            for k, v in self.configs.items():
                if not k.startswith('_'):
                    configs.append((k, v, self.config_options.get(k)))
            return sorted(configs, key=lambda x: x[0])


def register_basic_options(global_config, enable_blur=False, resize_to=None):
    """Register Basic Options; ``resize_to`` is the app's ``supported_resolution['resize_to']``,
    whose sizes become the choices of "Resize Game Window To" (hidden when there are none)."""
    options = create_basic_options(enable_blur=enable_blur, resize_to=resize_to)
    config = global_config.get_config(options)
    # Applications may provide their own Basic Options; always add the MCP opt-in.
    config.default[ENABLE_MCP_SERVER] = False
    if ENABLE_MCP_SERVER not in config:
        config[ENABLE_MCP_SERVER] = False
    registered = global_config.config_options[options.name]
    registered.default_config[ENABLE_MCP_SERVER] = False
    if registered.config_type is None:
        registered.config_type = {}
    registered.config_type[ENABLE_MCP_SERVER] = options.config_type[ENABLE_MCP_SERVER]
    registered.config_description.setdefault(ENABLE_MCP_SERVER, options.config_description[ENABLE_MCP_SERVER])
    # Shortcut options are hidden when pyappify cannot create shortcuts.
    supported = shortcut_supported()
    for key, value in _shortcut_options_default.items():
        config.default[key] = value
        if key not in config:
            config[key] = value
        registered.default_config[key] = value
        registered.config_description.setdefault(key, _shortcut_options_description[key])
        if not supported:
            registered.config_type[key] = {'hidden': True}
    if enable_blur:
        for key, value in _blur_options_default.items():
            if key not in config:
                config.default[key] = value
                config[key] = value
        registered = global_config.config_options.get(options.name)
        if registered:
            for key, value in _blur_options_default.items():
                registered.default_config.setdefault(key, value)
            registered.config_description.update({
                key: registered.config_description.get(key, value)
                for key, value in _blur_options_description.items()
            })
            if registered.config_type is None:
                registered.config_type = {}
            registered.config_type.update(_blur_options_type)
    if sizes := resize_size_options(resize_to):
        _register_resize_option(config, global_config.config_options[options.name], sizes)
    # Group the known keys last, after the updates above replaced their type dicts.
    _apply_basic_option_groups(global_config.config_options[options.name].config_type, list(config.keys()))
    return config


def _register_resize_option(config, registered, sizes):
    """Add "Resize Game Window To" also to Basic Options an application provides itself."""
    choices = [RESIZE_WHEN_UNSUPPORTED] + sizes
    config.default[RESIZE_GAME_WINDOW_TO] = RESIZE_WHEN_UNSUPPORTED
    if config.get(RESIZE_GAME_WINDOW_TO) not in choices:
        # Also when the app no longer offers the saved size.
        config[RESIZE_GAME_WINDOW_TO] = RESIZE_WHEN_UNSUPPORTED
    registered.default_config[RESIZE_GAME_WINDOW_TO] = RESIZE_WHEN_UNSUPPORTED
    if registered.config_type is None:
        registered.config_type = {}
    registered.config_type[RESIZE_GAME_WINDOW_TO] = _resize_option_type(sizes)
    registered.config_description.setdefault(RESIZE_GAME_WINDOW_TO, _resize_description)
    if 'Auto Resize Game Window' in config:
        auto_type = registered.config_type.get('Auto Resize Game Window')
        registered.config_type['Auto Resize Game Window'] = {
            **(auto_type if isinstance(auto_type, dict) else {}),
            'sub_configs': {True: [RESIZE_GAME_WINDOW_TO]},
        }


class AppLauncherConfig(dict):
    """Config adapter that persists launcher preferences through PyAppify."""

    def __init__(self, pyappify_module, launcher_config, basic_config=None):
        self.pyappify_module = pyappify_module
        self.basic_config = basic_config
        self.default = {
            APP_LAUNCHER_AUTO_START: False,
            APP_LAUNCHER_UPDATE_METHOD: UPDATE_METHOD_VALUES['AUTO_UPDATE'],
        }
        super().__init__(self._to_display_config(launcher_config))

    def _to_display_config(self, launcher_config):
        display_config = {
            APP_LAUNCHER_AUTO_START: launcher_config['auto_start'],
            APP_LAUNCHER_UPDATE_METHOD: UPDATE_METHOD_VALUES[launcher_config['update_method']],
        }
        if self.basic_config is not None and KILL_LAUNCHER_AFTER_START in self.basic_config:
            display_config[KILL_LAUNCHER_AFTER_START] = self.basic_config[KILL_LAUNCHER_AFTER_START]
        return display_config

    def get_default(self, key):
        if key == KILL_LAUNCHER_AFTER_START and self.basic_config is not None:
            return self.basic_config.get_default(key)
        return self.default.get(key)

    def has_user_config(self):
        return True

    def reset_to_default(self):
        self._update_launcher(
            auto_start=self.default[APP_LAUNCHER_AUTO_START],
            update_method=UPDATE_METHOD_LABELS[self.default[APP_LAUNCHER_UPDATE_METHOD]],
        )

    def __setitem__(self, key, value):
        if value == self.get(key):
            return
        if key == APP_LAUNCHER_AUTO_START and isinstance(value, bool):
            self._update_launcher(auto_start=value)
        elif key == APP_LAUNCHER_UPDATE_METHOD and value in UPDATE_METHOD_LABELS:
            self._update_launcher(update_method=UPDATE_METHOD_LABELS[value])
        elif key == KILL_LAUNCHER_AFTER_START and isinstance(value, bool) and self.basic_config is not None:
            self.basic_config[key] = value
            super().__setitem__(key, self.basic_config[key])

    def _update_launcher(self, **changes):
        try:
            launcher_config = self.pyappify_module.update_app_config(**changes)
            display_config = self._to_display_config(launcher_config)
        except Exception as e:
            logger.error('Failed to update app launcher config', e)
            return False
        super().clear()
        super().update(display_config)
        return True


def create_app_launcher_options(pyappify_module, basic_config=None):
    """Return the launcher option and config only when the new API is usable."""
    if is_portable_install(pyappify_module):
        return None
    get_path = getattr(pyappify_module, 'get_app_json_path', None)
    get_config = getattr(pyappify_module, 'get_app_config', None)
    update_config = getattr(pyappify_module, 'update_app_config', None)
    if not all(callable(function) for function in (get_path, get_config, update_config)):
        return None

    try:
        config_path = get_path()
        if not config_path or not os.path.isfile(config_path):
            return None
        launcher_config = get_config()
        if (
            not isinstance(launcher_config, dict)
            or not isinstance(launcher_config.get('auto_start'), bool)
            or launcher_config.get('update_method') not in UPDATE_METHOD_VALUES
        ):
            return None
    except Exception as e:
        logger.error('PyAppify app launcher config is unavailable', e)
        return None

    config_type = {
        APP_LAUNCHER_UPDATE_METHOD: {
            'type': 'drop_down',
            'options': list(UPDATE_METHOD_LABELS),
        },
    }
    show_launcher = getattr(pyappify_module, 'show_pyappify', None)
    if callable(show_launcher):
        config_type[APP_LAUNCHER_ACTION] = {
            'type': 'button',
            'text': APP_LAUNCHER_OPEN,
            'icon': Icon.UPDATE,
            'callback': show_launcher,
        }

    option = ConfigOption(
        APP_LAUNCHER_OPTION_NAME,
        {},
        description='Configure the app launcher',
        config_description={
            APP_LAUNCHER_AUTO_START: 'Start the launcher automatically when you sign in',
            APP_LAUNCHER_UPDATE_METHOD: 'Choose how the launcher installs updates',
            APP_LAUNCHER_ACTION: 'Open the app launcher to manage updates',
        },
        config_type=config_type,
        icon=Icon.APPLICATION,
    )
    return option, AppLauncherConfig(pyappify_module, launcher_config, basic_config)


def register_app_launcher_options(global_config, pyappify_module):
    if os.environ.get('OK_DISABLE_PYAPPIFY') == '1':
        return None
    basic_config = global_config.configs.get('Basic Options')
    launcher_options = create_app_launcher_options(pyappify_module, basic_config)
    basic_option = global_config.config_options.get('Basic Options')
    if basic_option is not None:
        if basic_option.config_type is None:
            basic_option.config_type = {}
        if launcher_options is not None or is_portable_install(pyappify_module):
            basic_option.config_type[KILL_LAUNCHER_AFTER_START] = {'hidden': True}
        if setup_manages_desktop_shortcut(pyappify_module):
            basic_option.config_type[CREATE_DESKTOP_SHORTCUT] = {'hidden': True}
    if launcher_options is None:
        return None
    option, config = launcher_options
    return global_config.register_config(option, config)
