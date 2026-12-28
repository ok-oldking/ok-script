"""macOS Child Session page inside the official OK-WW Qt UI.

Matches the visual language, layout, typography, and theme tokens of the official
Windows ``ChildSessionTab`` while streaming a smooth JPEG live preview (~24 FPS)
from the secondary Aqua session agent (e.g. ``wwbot``) and keeping the adaptive
``MacOSHostMouseGuard`` active on the host desktop.
"""

from __future__ import annotations

import subprocess
import threading
import time

from PySide6.QtCore import QCoreApplication, QEvent, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget

from ok.child_session.client import AgentClient
from ok.child_session.protocol import AgentError, project_dir
from ok.core.events import communicate
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import SettingGroup, SettingRow
from ok.ui.qt.kit.feedback import Pill, show_toast
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.switch import Switch
from ok.ui.qt.kit.theme import theme
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

REFRESH_MS = 2000
PREVIEW_TARGET_FPS = 24
PREVIEW_BACKGROUND_FPS = 8
PREVIEW_MAX_WIDTH = 1280
PREVIEW_JPEG_QUALITY = 80
SCREEN_SHARING_BUNDLE = "com.apple.ScreenSharing"


def _tr(text: str) -> str:
    return QCoreApplication.translate("ChildSessionTab", text)


class AspectView(QWidget):
    """Keeps the preview surface at the game's aspect ratio, centered in available space."""

    def __init__(self, view: QWidget, width: int = 1920, height: int = 1080, parent=None):
        super().__init__(parent)
        self.view = view
        self.ratio = width / height if height else 16 / 9
        view.setParent(self)
        self.setMinimumSize(320, 180)

    def set_ratio(self, width: int, height: int) -> None:
        if width > 0 and height > 0:
            new_ratio = width / height
            if abs(new_ratio - self.ratio) > 0.01:
                self.ratio = new_ratio
                self._layout_child()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_child()

    def _layout_child(self) -> None:
        width, height = self.width(), self.height()
        if width / max(height, 1) > self.ratio:
            fit_width, fit_height = round(height * self.ratio), height
        else:
            fit_width, fit_height = width, round(width / self.ratio)
        self.view.setGeometry(
            QRect((width - fit_width) // 2, (height - fit_height) // 2, fit_width, fit_height)
        )


class LivePreviewCanvas(QWidget):
    """Hardware-friendly QPainter surface matching official kit tokens (no layout thrashing)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pixmap: QPixmap | None = None
        self._placeholder = "等待副桌面游戏画面…"
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        theme.changed.connect(self.update)

    def set_frame_pixmap(self, pixmap: QPixmap | None, placeholder: str | None = None) -> None:
        self._pixmap = pixmap
        if placeholder is not None:
            self._placeholder = placeholder
        self.update()

    def set_placeholder(self, text: str) -> None:
        if self._pixmap is None and self._placeholder == text:
            return
        self._pixmap = None
        self._placeholder = text
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = 10.0
        clip = QPainterPath()
        clip.addRoundedRect(rect, radius, radius)

        painter.fillPath(clip, theme.color("surface"))

        if self._pixmap is not None and not self._pixmap.isNull():
            painter.save()
            painter.setClipPath(clip)
            painter.drawPixmap(self.rect(), self._pixmap)
            painter.restore()
        else:
            painter.setPen(theme.color("text_secondary"))
            painter.drawText(
                self.rect().adjusted(24, 24, -24, -24),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                self._placeholder,
            )

        painter.setPen(QPen(theme.color("border"), 1.0))
        painter.drawPath(clip)


class MacOSChildSessionTab(QWidget):
    status_ready = Signal(dict)
    frame_ready = Signal(object, int, int, float)
    launch_done = Signal(bool, str)

    def __init__(self, config, device_manager, parent=None):
        super().__init__(parent)
        self.setObjectName("child_session_page")
        self.setProperty("skip_transition", True)
        self.app_config = config
        self.device_manager = device_manager
        child_cfg = config.get("child_session") or {}
        res = child_cfg.get("resolution") or (1920, 1080)
        self.resolution = (int(res[0]), int(res[1]))

        self._busy_poll = False
        self._preview_enabled = True
        self._settings_user_toggled = False
        self._last_connected = False
        self._last_game_exists = False
        self._last_perms_ok = False
        self._disposed = False

        # Dedicated preview streaming thread (isolated from task AgentClient lock).
        self._stream_stop = threading.Event()
        self._stream_thread: threading.Thread | None = None
        self._preview_client: AgentClient | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 16)
        root.setSpacing(10)

        # Header — matches official ChildSessionTab: Display title + status Pill + Primary button
        header = QHBoxLayout()
        header.setSpacing(10)
        header.addWidget(Label("独立会话", "display", self))
        self.state_pill = Pill("未连接", "neutral", self)
        header.addWidget(self.state_pill)
        header.addStretch(1)
        self.primary_button = Button("启动 1080p 鸣潮", "play", "primary", parent=self)
        self.primary_button.clicked.connect(self._on_primary_clicked)
        header.addWidget(self.primary_button)
        root.addLayout(header)

        root.addWidget(
            Label(
                "在独立副账户（如 wwbot）中运行《鸣潮》，自动化任务不占用主桌面键鼠，并由自适应守护保持主桌面鼠标流畅。切换到其他页面后预览自动暂停以节省资源。",
                "secondary",
                self,
                word_wrap=True,
            )
        )
        self.info_label = Label("", "body", self, word_wrap=True)
        self.info_label.setVisible(False)
        root.addWidget(self.info_label)

        # Main 16:9 live preview area — fills available space just like Windows RdpView
        self.canvas = LivePreviewCanvas(self)
        self.aspect_view = AspectView(self.canvas, *self.resolution, parent=self)
        root.addWidget(self.aspect_view, 1)

        # Bottom control bar — matches official ChildSessionTab bar
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.settings_button = Button("设置与状态", "gear", "subtle", size="small", parent=self)
        self.settings_button.clicked.connect(self._toggle_settings)
        bar.addWidget(self.settings_button)

        self.open_share_btn = Button("打开副桌面", "monitor", "subtle", size="small", parent=self)
        self.open_share_btn.clicked.connect(self._open_screen_sharing)
        bar.addWidget(self.open_share_btn)

        self.hide_share_btn = Button("断开副桌面", "window-minimize", "subtle", size="small", parent=self)
        self.hide_share_btn.clicked.connect(self._hide_screen_sharing)
        bar.addWidget(self.hide_share_btn)

        self.quit_game_btn = Button("关闭游戏", "stop", "subtle", size="small", parent=self)
        self.quit_game_btn.clicked.connect(self._quit_game)
        self.quit_game_btn.setVisible(False)
        bar.addWidget(self.quit_game_btn)

        bar.addStretch(1)
        self.fps_label = Label("", "secondary", self)
        bar.addWidget(self.fps_label)
        bar.addWidget(Label("实时预览", "secondary", self))
        self.preview_switch = Switch(True, self)
        self.preview_switch.toggled.connect(self._toggle_preview)
        bar.addWidget(self.preview_switch)
        root.addLayout(bar)

        # Collapsible details & controls group — official SettingGroup / SettingRow style
        self.settings_group = SettingGroup(parent=self)

        self.refresh_btn = Button("刷新", "refresh", "subtle", size="small", parent=self)
        self.refresh_btn.clicked.connect(self._poll_status)
        self.agent_row = self.settings_group.add_row(
            SettingRow("副桌面代理", "等待「OK-WW 独立会话代理.app」连接…", self.refresh_btn)
        )

        self.launch_game_btn = Button("启动 1080p 鸣潮", "play", "subtle", size="small", parent=self)
        self.launch_game_btn.clicked.connect(self._launch_game)
        self.window_row = self.settings_group.add_row(
            SettingRow("游戏窗口", "未检测到游戏窗口", self.launch_game_btn)
        )

        self.use_session_btn = Button("切换为独立会话", "link", "subtle", size="small", parent=self)
        self.use_session_btn.clicked.connect(self._select_child_session)
        self.mode_row = self.settings_group.add_row(
            SettingRow("当前捕获模式", "切换后全部任务将自动运行在副桌面", self.use_session_btn)
        )

        self.perm_pill = Pill("待检测", "neutral", self)
        self.perm_row = self.settings_group.add_row(
            SettingRow("副桌面权限", "需要「录屏与系统录音」与「辅助功能」授权", self.perm_pill)
        )

        self.guard_pill = Pill("待命", "neutral", self)
        self.guard_row = self.settings_group.add_row(
            SettingRow("主桌面鼠标守护", "自适应 20Hz / 50Hz / 200Hz 防冻结", self.guard_pill)
        )

        self.settings_group.setVisible(False)
        root.addWidget(self.settings_group)

        theme.install(self)
        self.status_ready.connect(self._apply_status)
        self.frame_ready.connect(self._apply_frame)
        self.launch_done.connect(self._on_launch_done)
        communicate.child_session_connect.connect(self._on_connect_requested)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(REFRESH_MS)
        self._poll_timer.timeout.connect(self._poll_status)
        self._poll_timer.start()

        QTimer.singleShot(200, self._poll_status)

    # --- lifecycle & preview stream ------------------------------------------

    def showEvent(self, event):
        super().showEvent(event)
        self._poll_status()
        self._sync_stream_state()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._stop_stream()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._sync_stream_state()

    def closeEvent(self, event):
        self._disposed = True
        self._poll_timer.stop()
        self._stop_stream()
        super().closeEvent(event)

    def _should_stream(self) -> bool:
        if self._disposed or not self._preview_enabled or not self.isVisible():
            return False
        win = self.window()
        if win is not None and win.isMinimized():
            return False
        return self._last_connected and self._last_game_exists and self._last_perms_ok

    def _sync_stream_state(self) -> None:
        if self._should_stream():
            self._start_stream()
        else:
            self._stop_stream()

    def _start_stream(self) -> None:
        if self._stream_thread is not None and self._stream_thread.is_alive():
            return
        self._stream_stop.clear()
        self._stream_thread = threading.Thread(
            target=self._stream_loop, name="MacOSChildPreviewStream", daemon=True
        )
        self._stream_thread.start()

    def _stop_stream(self) -> None:
        self._stream_stop.set()
        client = self._preview_client
        self._preview_client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        self.fps_label.setText("")

    def _stream_loop(self) -> None:
        client = AgentClient(project_dir())
        self._preview_client = client
        use_jpeg = True
        last_seq = 0
        fps_window: list[float] = []
        try:
            while not self._stream_stop.is_set():
                t0 = time.monotonic()
                win = self.window()
                active_win = bool(win is not None and win.isActiveWindow())
                target_fps = PREVIEW_TARGET_FPS if active_win else PREVIEW_BACKGROUND_FPS
                interval = 1.0 / target_fps

                payload_obj = None
                unchanged = False
                w = h = 0
                try:
                    shm_res = client.frame_shm_preview(
                        max_width=PREVIEW_MAX_WIDTH,
                        last_seq=last_seq,
                    )
                    if shm_res is not None:
                        frame_bgr, seq, orig_w, orig_h, is_unchanged = shm_res
                        if is_unchanged:
                            unchanged = True
                        elif frame_bgr is not None:
                            if seq > 0:
                                last_seq = seq
                            payload_obj = ("bgr", frame_bgr)
                            w, h = orig_w, orig_h
                    elif use_jpeg:
                        reply, data = client.request(
                            "preview_frame",
                            max_width=PREVIEW_MAX_WIDTH,
                            quality=PREVIEW_JPEG_QUALITY,
                            last_seq=last_seq,
                        )
                        if reply.get("ok"):
                            seq = int(reply.get("seq") or 0)
                            if reply.get("unchanged"):
                                unchanged = True
                            elif data:
                                if seq > 0:
                                    last_seq = seq
                                payload_obj = ("jpeg", bytes(data))
                                w, h = int(reply.get("w") or 0), int(reply.get("h") or 0)
                    else:
                        frame = client.frame()
                        if frame is not None:
                            payload_obj = ("bgr", frame)
                            h, w = frame.shape[:2]
                except AgentError as exc:
                    if use_jpeg and "unknown command" in str(exc).lower():
                        use_jpeg = False
                        continue
                    last_seq = 0
                    self._stream_stop.wait(0.35)
                    continue
                except Exception:
                    last_seq = 0
                    self._stream_stop.wait(0.35)
                    continue

                now = time.monotonic()
                if payload_obj is not None:
                    fps_window.append(now)
                    cutoff = now - 1.5
                    while fps_window and fps_window[0] < cutoff:
                        fps_window.pop(0)
                    fps = (
                        (len(fps_window) - 1) / max(fps_window[-1] - fps_window[0], 0.001)
                        if len(fps_window) >= 2
                        else 0.0
                    )
                    if not self._stream_stop.is_set():
                        self.frame_ready.emit(payload_obj, w, h, fps)
                elif unchanged and not self._stream_stop.is_set():
                    pass

                elapsed = time.monotonic() - t0
                sleep_for = max(0.004, interval - elapsed)
                self._stream_stop.wait(sleep_for)
        finally:
            try:
                client.close()
            except Exception:
                pass
            if self._preview_client is client:
                self._preview_client = None

    def _apply_frame(self, payload, w: int, h: int, fps: float) -> None:
        if not self._preview_enabled or not self.isVisible():
            return
        kind, data = payload
        pix = QPixmap()
        if kind == "jpeg":
            if not pix.loadFromData(data, "JPG"):
                return
        elif kind == "bgr":
            ih, iw, _ = data.shape
            if hasattr(QImage.Format, "Format_BGR888"):
                qimg = QImage(data.data, iw, ih, int(data.strides[0]), QImage.Format.Format_BGR888)
            else:
                rgb = data[:, :, ::-1].copy()
                qimg = QImage(rgb.data, iw, ih, iw * 3, QImage.Format.Format_RGB888)
            pix = QPixmap.fromImage(qimg)
        else:
            return
        if w > 0 and h > 0:
            self.aspect_view.set_ratio(w, h)
        self.canvas.set_frame_pixmap(pix)
        if fps >= 1.0:
            self.fps_label.setText(f"{fps:.0f} FPS")

    # --- user actions ---------------------------------------------------------

    def _toggle_settings(self) -> None:
        self._settings_user_toggled = True
        self.settings_group.setVisible(not self.settings_group.isVisible())

    def _toggle_preview(self, checked: bool) -> None:
        self._preview_enabled = bool(checked)
        if not self._preview_enabled:
            self._stop_stream()
            self.canvas.set_placeholder("预览已关闭（不影响后台任务运行）")
        else:
            self.canvas.set_placeholder("正在连接实时画面…")
            self._sync_stream_state()

    def _on_connect_requested(self) -> None:
        show_toast(self.window(), "请在副桌面（wwbot）启动「OK-WW 独立会话代理.app」", "warning")
        self._poll_status()

    def _on_primary_clicked(self) -> None:
        if not self.device_manager.uses_child_session():
            self._select_child_session()
            return
        if not self._last_connected or not self._last_perms_ok:
            self._open_screen_sharing()
            return
        if not self._last_game_exists:
            self._launch_game()
            return
        self._open_screen_sharing()

    def _select_child_session(self) -> None:
        self.device_manager.set_capture("ChildSession")
        self.device_manager.refresh()
        show_toast(self.window(), "已切换为 macOS 独立会话（ChildSession）模式", "success")
        self._poll_status()

    def _open_screen_sharing(self) -> None:
        try:
            subprocess.Popen(
                ["/usr/bin/open", "-b", SCREEN_SHARING_BUNDLE],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            show_toast(self.window(), f"打开屏幕共享失败：{exc}", "danger")

    def _hide_screen_sharing(self) -> None:
        try:
            subprocess.Popen(
                [
                    "/usr/bin/osascript",
                    "-e",
                    'if application id "com.apple.ScreenSharing" is running then tell application id "com.apple.ScreenSharing" to quit',
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            guard = getattr(self.device_manager, "_macos_mouse_guard", None)
            if guard is not None:
                QTimer.singleShot(250, guard.pulse_unlock)
            show_toast(self.window(), "已断开屏幕共享窗口（副桌面后台会话保持运行）", "info")
        except OSError as exc:
            show_toast(self.window(), f"断开屏幕共享失败：{exc}", "danger")

    def _quit_game(self) -> None:
        self.quit_game_btn.setEnabled(False)
        self._stop_stream()

        def _worker():
            try:
                client = self.device_manager.child_session_client()
                res = client.call("quit_game", force=True)
                if res.get("terminated"):
                    logger.info("macOS child session terminated game to release RAM/CPU")
                    set_game = getattr(self.device_manager, "set_macos_guard_game_active", None)
                    if callable(set_game):
                        set_game(False)
                    self.launch_done.emit(True, "已关闭副桌面《鸣潮》，释放约 1+ GB 内存与后台 CPU（代理保持待机）")
                elif res.get("reason") == "not_running":
                    self.launch_done.emit(True, "副桌面当前未运行《鸣潮》")
                else:
                    self.launch_done.emit(False, "副桌面《鸣潮》未能在超时内退出，请稍后重试")
            except AgentError as exc:
                logger.warning(f"quit_game in macOS child session failed: {exc}")
                self.launch_done.emit(False, f"关闭游戏失败：{exc}")

        threading.Thread(target=_worker, name="MacOSChildQuitGame", daemon=True).start()

    def _launch_game(self) -> None:
        self.launch_game_btn.setEnabled(False)
        self.primary_button.setEnabled(False)

        def _worker():
            try:
                client = self.device_manager.child_session_client()
                res = client.call("launch", width=self.resolution[0], height=self.resolution[1])
                if res.get("ok"):
                    logger.info("macOS child session requested 1080p game launch")
                    self.launch_done.emit(True, "已请求副桌面启动 1920×1080《鸣潮》，请稍候窗口就绪")
                else:
                    msg = str(res.get("error") or "未知错误")
                    logger.warning(f"launch game in macOS child session returned error: {msg}")
                    self.launch_done.emit(False, f"启动游戏失败：{msg}")
            except AgentError as exc:
                logger.warning(f"launch game in macOS child session failed: {exc}")
                self.launch_done.emit(False, f"启动游戏失败：{exc}")

        threading.Thread(target=_worker, name="MacOSChildLaunch", daemon=True).start()

    def _on_launch_done(self, ok: bool, message: str) -> None:
        self.launch_game_btn.setEnabled(True)
        self.quit_game_btn.setEnabled(True)
        self.primary_button.setEnabled(True)
        show_toast(self.window(), message, "success" if ok else "danger")
        QTimer.singleShot(1200, self._poll_status)

    # --- status polling -------------------------------------------------------

    def _poll_status(self) -> None:
        if self._busy_poll or self._disposed:
            return
        self._busy_poll = True

        def _worker():
            payload = {"connected": False}
            try:
                client = self.device_manager.child_session_client()
                info = client.try_call("window_info")
                if info is not None:
                    payload = {"connected": True, "info": info}
            except Exception as exc:
                payload = {"connected": False, "error": str(exc)}
            finally:
                self._busy_poll = False
                if not self._disposed:
                    self.status_ready.emit(payload)

        threading.Thread(target=_worker, name="MacOSChildStatus", daemon=True).start()

    def _apply_status(self, payload: dict) -> None:
        using = self.device_manager.uses_child_session()
        self.use_session_btn.setText("已启用" if using else "切换为独立会话")
        self.use_session_btn.setEnabled(not using)
        self.mode_row.description_label.setText(
            "当前已使用独立会话（ChildSession），所有任务均在副桌面运行"
            if using
            else "当前未启用独立会话，点击右侧按钮一键切换"
        )

        connected = bool(payload.get("connected"))
        info = payload.get("info") or {}
        screen_ok = bool(info.get("screen_access"))
        input_ok = bool(info.get("input_access"))
        game_exists = bool(info.get("exists"))

        set_game = getattr(self.device_manager, "set_macos_guard_game_active", None)
        if callable(set_game):
            set_game(connected and game_exists)

        guard = getattr(self.device_manager, "_macos_mouse_guard", None)
        if guard is not None and guard.running:
            if guard.cadence == "standby":
                self.guard_pill.setText("休眠（未运行游戏）")
                self.guard_pill.set_tone("neutral")
            else:
                self.guard_pill.setText(f"{guard.cadence} · {guard.unlock_count}")
                self.guard_pill.set_tone("success")
        else:
            self.guard_pill.setText("待命")
            self.guard_pill.set_tone("neutral")

        self._last_connected = connected
        self._last_game_exists = game_exists
        self._last_perms_ok = screen_ok and input_ok
        self.quit_game_btn.setVisible(connected and game_exists)

        if not connected:
            self.state_pill.setText("未连接")
            self.state_pill.set_tone("neutral")
            self.agent_row.description_label.setText("未检测到副桌面代理，请在 wwbot 中启动「OK-WW 独立会话代理.app」")
            self.window_row.description_label.setText("等待代理连接")
            self.perm_pill.setText("未连接")
            self.perm_pill.set_tone("neutral")
            self.primary_button.setText("打开副桌面" if using else "切换为独立会话")
            self.info_label.setText("请在副桌面（wwbot）启动「OK-WW 独立会话代理.app」。")
            self.info_label.setVisible(True)
            if not self._settings_user_toggled:
                self.settings_group.setVisible(True)
            if self._preview_enabled:
                self.canvas.set_placeholder("副桌面代理未连接，点击右上角「打开副桌面」启动代理")
            self._sync_stream_state()
            return

        user = info.get("user") or f"uid={info.get('uid')}"
        impl = "原生 Swift · mmap 零拷贝" if info.get("impl") == "swift-native" else "Python 代理"
        stream_state = ""
        if "stream_active" in info:
            stream_state = " · 捕帧运行中" if info.get("stream_active") else " · 空闲休眠中"
        self.agent_row.description_label.setText(f"已连接 · 账户 {user}（{impl}{stream_state}）")

        if screen_ok and input_ok:
            self.perm_pill.setText("已就绪")
            self.perm_pill.set_tone("success")
        else:
            missing = []
            if not screen_ok:
                missing.append("录屏")
            if not input_ok:
                missing.append("辅助功能")
            self.perm_pill.setText(f"缺少 {'/'.join(missing)}")
            self.perm_pill.set_tone("warning")

        if not (screen_ok and input_ok):
            self.state_pill.setText("等待权限")
            self.state_pill.set_tone("warning")
            self.window_row.description_label.setText("权限未就绪，暂无法捕获窗口")
            self.primary_button.setText("打开副桌面")
            self.info_label.setText("请在系统设置 → 隐私与安全性中为「OK-WW 独立会话代理」开启录屏与辅助功能，然后重启副桌面代理。")
            self.info_label.setVisible(True)
            if not self._settings_user_toggled:
                self.settings_group.setVisible(True)
            if self._preview_enabled:
                self.canvas.set_placeholder("请先开启「录屏与系统录音」和「辅助功能」权限并重启副桌面代理")
        elif game_exists:
            w, h = int(info.get("width") or 0), int(info.get("height") or 0)
            fg = "前台" if info.get("foreground") else "后台"
            self.state_pill.setText(f"已就绪 {w}×{h}")
            self.state_pill.set_tone("success")
            self.window_row.description_label.setText(f"{info.get('title', '鸣潮')}（{w}×{h}，{fg}）")
            self.primary_button.setText("打开副桌面" if using else "切换为独立会话")
            self.info_label.setVisible(False)
            if not self._settings_user_toggled:
                self.settings_group.setVisible(False)
        else:
            self.state_pill.setText("等待游戏")
            self.state_pill.set_tone("accent")
            self.window_row.description_label.setText("副桌面暂未运行《鸣潮》，点击右侧按钮一键以 1920×1080 启动")
            self.primary_button.setText("启动 1080p 鸣潮" if using else "切换为独立会话")
            self.info_label.setText("副桌面代理已就绪，点击右上角「启动 1080p 鸣潮」即可拉起游戏。")
            self.info_label.setVisible(True)
            if self._preview_enabled:
                self.canvas.set_placeholder("副桌面未运行《鸣潮》，点击右上角「启动 1080p 鸣潮」开始")

        self._sync_stream_state()
