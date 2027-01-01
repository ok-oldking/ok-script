import io
import hashlib
import base64
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import urlsplit, urlunsplit

import cv2
import requests
from PIL import Image

from ok.util.logger import Logger

logger = Logger.get_logger(__name__)


def _png_bytes(frame):
    image = frame
    if len(image.shape) == 2:
        image = cv2.cvtColor(image, cv2.COLOR_GRAY2RGB)
    else:
        image = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
    buffer = io.BytesIO()
    Image.fromarray(image).save(buffer, format='PNG')
    return buffer.getvalue()


def _content(title, message):
    return f'{title}\n{message}' if title else message


class BarkProvider:
    """Bark HTTP API provider for text notifications."""

    def send(self, server_url, device_key, title, message, images=None,
             group='', sound='', level='active', archive='App Default', icon='', url=''):
        # Images are deliberately not uploaded to Bark or an image hosting service.
        server_url = server_url.strip().rstrip('/')
        payload = {
            'device_key': device_key.strip(),
            'title': title,
            'body': message,
            'level': level,
            'group': group,
            'icon': icon,
            'sound': sound,
            'url': url,
        }
        if archive != 'App Default':
            payload['isArchive'] = '1' if archive == 'Save' else '0'
        try:
            response = requests.post(
                f'{server_url}/push', json=payload, timeout=(2, 2), allow_redirects=False)
            if not 200 <= response.status_code < 300:
                logger.warning(f'Bark notification failed (HTTP {response.status_code})')
                return False
            result = response.json()
            if not isinstance(result, dict) or result.get('code') != 200:
                logger.warning('Bark notification rejected by the server')
                return False
            return True
        except requests.Timeout:
            logger.warning('Bark notification timed out')
        except requests.ConnectionError:
            logger.warning('Bark notification connection failed')
        except ValueError:
            logger.warning('Bark notification response is not valid JSON')
        except Exception as error:
            # HTTP exception text can contain URLs, credentials or response bodies.
            logger.warning(f'Bark notification failed ({type(error).__name__})')
        return False


class DiscordProvider:
    def send(self, webhook, title, message, images, sender=None, sender_icon=None):
        webhook = (webhook or '').strip()
        if not webhook:
            logger.warning('Discord notification is enabled but its webhook is empty')
            return False

        content = f'**{title}**\n{message}' if title else message
        files = []
        buffers = []
        try:
            for index, frame in enumerate(images or []):
                image = frame
                if len(image.shape) == 2:
                    image = cv2.cvtColor(image, cv2.COLOR_GRAY2RGB)
                else:
                    image = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
                buffer = io.BytesIO()
                Image.fromarray(image).save(buffer, format='PNG')
                buffer.seek(0)
                buffers.append(buffer)
                files.append(('files', (f'notification_{index + 1}.png', buffer, 'image/png')))
            data = {'content': content}
            if sender:
                data['username'] = str(sender)[:80]
            if sender_icon and str(sender_icon).lower().startswith(('https://', 'http://')):
                data['avatar_url'] = str(sender_icon)
            response = requests.post(webhook, data=data, files=files or None, timeout=30)
            response.raise_for_status()
            return True
        except Exception as e:
            logger.error('Discord notification failed', e)
            return False
        finally:
            for buffer in buffers:
                buffer.close()


class TelegramBotProvider:
    """Telegram Bot API provider using sendMessage/sendPhoto."""

    def send(self, token, chat_id, title, message, images):
        token = (token or '').strip()
        chat_id = str(chat_id or '').strip()
        if not token or not chat_id:
            logger.warning('Telegram notification is enabled but token or chat ID is empty')
            return False
        base_url = f'https://api.telegram.org/bot{token}'
        text = _content(title, message)
        try:
            if text:
                response = requests.post(
                    f'{base_url}/sendMessage',
                    json={'chat_id': chat_id, 'text': text}, timeout=30)
                response.raise_for_status()
                if response.json().get('ok') is False:
                    raise RuntimeError(response.text)
            for frame in images or []:
                response = requests.post(
                    f'{base_url}/sendPhoto',
                    data={'chat_id': chat_id},
                    files={'photo': ('notification.png', io.BytesIO(_png_bytes(frame)), 'image/png')},
                    timeout=30)
                response.raise_for_status()
                if response.json().get('ok') is False:
                    raise RuntimeError(response.text)
            return True
        except Exception as e:
            logger.error('Telegram notification failed', e)
            return False


class WeComWebhookProvider:
    """Enterprise WeChat (WeCom) group robot webhook provider."""

    def send(self, webhook, title, message, images):
        webhook = (webhook or '').strip()
        if not webhook:
            logger.warning('WeCom notification is enabled but webhook is empty')
            return False
        text = _content(title, message)
        try:
            if text:
                response = requests.post(
                    webhook,
                    json={'msgtype': 'markdown', 'markdown': {'content': text}},
                    timeout=30)
                response.raise_for_status()
                self._check_response(response)
            for frame in images or []:
                payload = base64.b64encode(_png_bytes(frame)).decode('ascii')
                response = requests.post(
                    webhook,
                    json={'msgtype': 'image', 'image': {
                        'base64': payload,
                        'md5': hashlib.md5(base64.b64decode(payload)).hexdigest(),
                    }}, timeout=30)
                response.raise_for_status()
                self._check_response(response)
            return True
        except Exception as e:
            logger.error('WeCom notification failed', e)
            return False

    @staticmethod
    def _check_response(response):
        data = response.json()
        if data.get('errcode', 0) != 0:
            raise RuntimeError(data.get('errmsg', response.text))


class QQBotProvider:
    """QQ Guild Bot API provider for channel messages."""

    def send(self, app_id, token, channel_id, title, message, images=None):
        app_id = str(app_id or '').strip()
        token = str(token or '').strip()
        channel_id = str(channel_id or '').strip()
        if not app_id or not token or not channel_id:
            logger.warning('QQ Bot notification is enabled but credentials are incomplete')
            return False
        text = _content(title, message)
        if images:
            text = f'{text}\n[{len(images)} image(s) attached]' if text else f'[{len(images)} image(s) attached]'
        try:
            response = requests.post(
                f'https://api.sgroup.qq.com/channels/{channel_id}/messages',
                headers={'Authorization': f'Bot {app_id}.{token}'},
                json={'content': text}, timeout=30)
            response.raise_for_status()
            return True
        except Exception as e:
            logger.error('QQ Bot notification failed', e)
            return False


class PushPlusProvider:
    """PushPlus (pushplus.plus) message push provider."""

    URL = 'https://www.pushplus.plus/send'

    def send(self, token, topic, title, message, images=None):
        token = str(token or '').strip()
        topic = str(topic or '').strip()
        if not token:
            logger.warning('PushPlus notification is enabled but its token is empty')
            return False
        text = str(message or '')
        if images:
            suffix = f'[{len(images)} image(s) attached]'
            text = f'{text}\n{suffix}' if text else suffix
        payload = {
            'token': token,
            'title': str(title or ''),
            'content': text or str(title or ''),
            'template': 'txt',
        }
        if topic:
            payload['topic'] = topic
        try:
            response = requests.post(self.URL, json=payload, timeout=30)
            response.raise_for_status()
            data = response.json()
            if data.get('code') != 200:
                raise RuntimeError(data.get('msg', response.text))
            return True
        except Exception as e:
            logger.error('PushPlus notification failed', e)
            return False


class NtfyProvider:
    """ntfy (ntfy.sh or self-hosted) publish provider for text notifications."""

    @staticmethod
    def _destination(topic_url):
        url = str(topic_url or '').strip()
        if '\\' in url or not url.isprintable() or any(c.isspace() for c in url):
            return None
        try:
            parts = urlsplit(url)
            # Accessing port also validates its syntax and range.
            if not parts.hostname or parts.port == 0 or parts.username is not None:
                return None
        except ValueError:
            return None
        prefix, _, topic = parts.path.rstrip('/').rpartition('/')
        if parts.scheme not in ('http', 'https') or not topic:
            return None
        if any(segment in ('.', '..') for segment in parts.path.split('/')):
            return None
        return urlunsplit((parts.scheme, parts.netloc, f'{prefix}/', '', '')), topic

    def send(self, topic_url, token, title, message, images=None):
        destination = self._destination(topic_url)
        if destination is None:
            logger.warning('ntfy notification needs a topic URL such as https://ntfy.sh/your-topic')
            return False
        server, topic = destination
        text = str(message or '')
        if images:
            # This provider publishes text only, so say plainly that screenshots were dropped.
            suffix = f'[{len(images)} image(s) not sent: ntfy notifications are text only]'
            text = f'{text}\n{suffix}' if text else suffix
        # JSON publishing to the server root keeps non-ASCII titles out of HTTP headers.
        payload = {'topic': topic, 'message': text or str(title or '')}
        if title:
            payload['title'] = str(title)
        token = str(token or '').strip()
        headers = {}
        if token:
            headers['Authorization'] = token if ' ' in token else f'Bearer {token}'
        try:
            response = requests.post(server, json=payload, headers=headers, timeout=30, allow_redirects=False)
            if not 200 <= response.status_code < 300:
                logger.warning(f'ntfy notification failed (HTTP {response.status_code})')
                return False
            return True
        except Exception as error:
            # HTTP exception text can contain URLs or credentials.
            logger.warning(f'ntfy notification failed ({type(error).__name__})')
            return False


class WxPusherProvider:
    """Send a fixed reminder without forwarding notification text or images."""

    URL = 'https://wxpusher.zjiecode.com/api/send/message/simple-push'
    MESSAGE = 'ok-script 有新通知，请打开应用查看。\nNew ok-script notification. Open the app for details.'

    @staticmethod
    def _accepted(result):
        return (isinstance(result, dict) and isinstance(result.get('code'), int)
                and result['code'] == 1000 and result.get('success', True) is True)

    def send(self):
        # Keep the personal token out of saved settings and their debug output.
        token = os.environ.get('OK_SCRIPT_WXPUSHER_SPT', '').strip()
        if not re.fullmatch(r'SPT_[A-Za-z0-9_-]+', token):
            logger.warning('Set OK_SCRIPT_WXPUSHER_SPT to one WxPusher Simple Push Token')
            return False
        try:
            response = requests.post(
                self.URL, json={'spt': token, 'content': self.MESSAGE, 'contentType': 1},
                timeout=(3, 5), allow_redirects=False)
            if response.status_code != 200:
                logger.warning(f'WxPusher notification failed (HTTP {response.status_code})')
                return False
            result = response.json()
        except Exception as error:
            # A transport error or a malformed response can include the token.
            logger.warning(f'WxPusher notification failed ({type(error).__name__})')
            return False

        # A successful envelope can still contain a rejected recipient.
        recipients = result.get('data') if self._accepted(result) else None
        if not isinstance(recipients, list) or len(recipients) != 1 or not self._accepted(recipients[0]):
            logger.warning('WxPusher did not confirm acceptance for the recipient')
            return False
        return True


class SmtpProvider:
    """SMTP email notification provider using Python stdlib."""

    def __init__(self, host, port, username, password, use_tls,
                 default_sender, default_recipient):
        self.host = str(host or '').strip()
        self.port = int(port or 587)
        self.username = str(username or '').strip()
        self.password = str(password or '').strip()
        self.use_tls = bool(use_tls)
        self.default_sender = str(default_sender or '').strip()
        self.default_recipient = str(default_recipient or '').strip()

    def send(self, webhook, title, message, images, sender=None, sender_icon=None):
        # webhook and sender_icon are ignored for SMTP.
        if not self.host or not self.default_sender or not self.default_recipient:
            logger.warning('SMTP notification enabled but host/sender/recipient not configured')
            return False

        msg = EmailMessage()
        msg['Subject'] = str(title or 'ok-script Notification')
        msg['From'] = str(sender or self.default_sender)
        msg['To'] = self.default_recipient
        msg.set_content(str(message or ''))
        self._attach_images(msg, images)

        # Secure default context (TLS 1.2+, certificate verification on).
        # NOSONAR: SonarPython flags create_default_context() as S4423 false positive.
        context = ssl.create_default_context()  # NOSONAR
        try:
            self._deliver(msg, context)
            return True
        except smtplib.SMTPAuthenticationError as e:
            logger.error('SMTP authentication failed', e)
            return False
        except smtplib.SMTPConnectError as e:
            logger.error('SMTP connection failed', e)
            return False
        except Exception as e:
            logger.error('SMTP notification failed', e)
            return False

    def _deliver(self, msg, context):
        """Connect to the SMTP server and send the message."""
        if self.use_tls and self.port == 465:
            server = smtplib.SMTP_SSL(self.host, self.port, timeout=30, context=context)
        else:
            server = smtplib.SMTP(self.host, self.port, timeout=30)
        with server:
            server.ehlo()
            if self.use_tls and self.port != 465:
                server.starttls(context=context)
                server.ehlo()
            if self.username:
                server.login(self.username, self.password)
            server.send_message(msg)

    def _attach_images(self, msg, images):
        """Attach notification images to the message, skipping frames that fail to encode."""
        for index, frame in enumerate(images or []):
            try:
                msg.add_attachment(
                    _png_bytes(frame),
                    maintype='image', subtype='png',
                    filename=f'notification_{index + 1}.png')
            except Exception as e:
                logger.error('SMTP attachment encoding failed', e)
