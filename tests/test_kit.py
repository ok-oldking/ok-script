import ast
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QAbstractAnimation, QEvent, QObject, QPoint, QPointF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QImage, QMouseEvent, QPalette, QRegion
from qt_helpers import key_click, mouse_click, wait
from PySide6.QtWidgets import QApplication, QComboBox, QHBoxLayout, QLabel, QListView, QScrollArea, QWidget

from ok.ui.qt.kit import (Button, ComboBox, Dialog, FlowLayout, ICON_NAMES, Label, NumberBox, OptionCard, Pill, ProgressRing,
                          SettingGroup, SettingRow, StatusDot, Switch, TabStrip, Table, Theme, Toast, icon, load_icon,
                          set_toast_anchor, show_toast, theme)
from ok.ui.qt.kit.theme import contrast_ratio, readable_accent
from ok.ui.qt.kit.icons import tinted_icon

ROOT = Path(__file__).resolve().parents[1]
KIT_DIR = ROOT / "ok" / "ui" / "qt" / "kit"
# The Qt modules ok-pyside-minimal ships; everything else is absent at runtime.
MINIMAL_MODULES = {"QtCore", "QtGui", "QtWidgets", "QtSvg"}

SAMPLE_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
              '<rect width="10" height="10" fill="#FF0000"/></svg>')


def center_color(qicon: QIcon, size: int = 24) -> QColor:
    image = qicon.pixmap(QSize(size, size)).toImage()
    return image.pixelColor(size // 2, size // 2)


class KitTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._mode = theme.mode
        self._accent = theme._accent
        theme.set_theme(Theme.DARK)

    def tearDown(self):
        theme.set_theme(self._mode)
        theme.set_accent(self._accent)
        # Delete windows now rather than during interpreter teardown, after QApplication.
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def dispose(self, widget: QWidget) -> None:
        widget.close()
        widget.deleteLater()

    def host(self, widget: QWidget = None) -> QWidget:
        host = QWidget()
        host.resize(800, 600)
        if widget is not None:
            widget.setParent(host)
        theme.install(host)
        host.show()
        QApplication.processEvents()
        self.addCleanup(self.dispose, host)
        return host


class TestMinimalQtOnly(unittest.TestCase):
    def test_code_and_tests_import_only_ok_pyside_minimal_modules(self):
        used = {}
        for folder in (ROOT / "ok", ROOT / "tests"):
            for path in folder.rglob("*.py"):
                if path.name == "resources.py":
                    continue
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                    names = []
                    if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("PySide6."):
                        names = [node.module]
                    elif isinstance(node, ast.ImportFrom) and node.module == "PySide6":
                        names = ["PySide6." + alias.name for alias in node.names]
                    elif isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names if alias.name.startswith("PySide6.")]
                    for name in names:
                        used.setdefault(name.split(".")[1], set()).add(path.relative_to(ROOT).as_posix())
        self.assertTrue(used)
        extra = {module: files for module, files in used.items() if module not in MINIMAL_MODULES}
        self.assertEqual({}, extra)

    def test_kit_does_not_import_qfluentwidgets(self):
        for path in KIT_DIR.glob("*.py"):
            self.assertNotIn("qfluentwidgets", path.read_text(encoding="utf-8"), path.name)


class TestTheme(KitTestCase):
    def test_tokens_follow_mode(self):
        dark_window = theme.color("window")
        theme.set_theme(Theme.LIGHT)
        self.assertFalse(theme.is_dark())
        self.assertNotEqual(dark_window, theme.color("window"))
        self.assertGreater(theme.color("window").lightness(), dark_window.lightness())

    def test_set_theme_emits_changed_and_restyles_installed_roots(self):
        root = QWidget()
        theme.install(root)
        seen = []
        theme.changed.connect(lambda: seen.append(True))
        theme.set_theme(Theme.LIGHT)
        self.assertEqual([True], seen)
        self.assertIn(theme.color("window").name().upper(), root.styleSheet().upper())

    def test_accent_reaches_stylesheet(self):
        theme.set_accent("#2F81F7")
        self.assertIn("#2f81f7", theme.stylesheet().lower())

    def test_light_theme_accent_keeps_white_text_readable(self):
        theme.set_theme(Theme.LIGHT)
        for color in ("#7C5CFF", "#4ADE80", "#F5B83D"):
            theme.set_accent(color)
            self.assertGreaterEqual(contrast_ratio(theme.accent(), QColor("#FFFFFF")), 4.5, color)

    def test_readable_accent_keeps_dark_colors(self):
        self.assertEqual(QColor("#123456"), readable_accent(QColor("#123456")))

    def test_uninstalled_roots_are_left_alone(self):
        root = QWidget()
        theme.install(root)
        theme.uninstall(root)
        before = root.styleSheet()
        theme.set_theme(Theme.LIGHT)
        self.assertEqual(before, root.styleSheet())

    def test_palette_link_colors_follow_theme_and_accent(self):
        theme.set_theme(Theme.DARK)
        theme.set_accent("#7C5CFF")
        dark_palette = theme.palette()
        self.assertEqual(theme.accent().lighter(125), dark_palette.color(QPalette.ColorRole.Link))
        self.assertEqual(dark_palette.color(QPalette.ColorRole.Link),
                         dark_palette.color(QPalette.ColorRole.LinkVisited))

        theme.set_theme(Theme.LIGHT)
        light_palette = theme.palette()
        self.assertEqual(theme.accent(), light_palette.color(QPalette.ColorRole.Link))
        self.assertEqual(light_palette.color(QPalette.ColorRole.Link),
                         light_palette.color(QPalette.ColorRole.LinkVisited))

    def test_deleted_roots_are_skipped(self):
        root = QWidget()
        theme.install(root)
        root.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        theme.set_theme(Theme.LIGHT)

    def test_unknown_token_raises(self):
        with self.assertRaises(KeyError):
            theme.color("nope")


class TestIcons(KitTestCase):
    def test_bundled_icon_is_tinted(self):
        color = center_color(icon("play", "#FF0000"))
        self.assertEqual((255, 0, 0, 255), (color.red(), color.green(), color.blue(), color.alpha()))

    def test_token_icon_follows_theme(self):
        qicon = icon("stop", "text")
        dark = center_color(qicon)
        theme.set_theme(Theme.LIGHT)
        self.assertNotEqual(dark, center_color(qicon))

    def test_high_dpi_pixmap(self):
        pixmap = icon("play").pixmap(QSize(16, 16), 2.0)
        self.assertEqual(QSize(32, 32), pixmap.size())

    def test_every_bundled_icon_renders(self):
        for name in ICON_NAMES:
            image = icon(name, "#FFFFFF").pixmap(QSize(24, 24)).toImage()
            painted = any(image.pixelColor(x, y).alpha() for x in range(24) for y in range(24))
            self.assertTrue(painted, name)

    def test_unknown_icon_raises(self):
        with self.assertRaises(KeyError):
            icon("missing")

    def test_load_svg_icon_keeps_its_colors(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "task.svg"
            path.write_text(SAMPLE_SVG, encoding="utf-8")
            color = center_color(load_icon("task.svg", base_dir=folder), 32)
        self.assertEqual("#ff0000", color.name())

    def test_load_png_icon(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "task.png"
            image = QImage(32, 32, QImage.Format.Format_ARGB32)
            image.fill(QColor("#00FF00"))
            image.save(str(path))
            self.assertEqual("#00ff00", center_color(load_icon(path), 16).name())

    def test_file_tint_follows_theme_and_preserves_transparency(self):
        shades = {'light': '#2668AA', 'dark': '#8ABCF0'}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'symbol.svg'
            path.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
                            '<rect x="4" y="4" width="16" height="16" fill="#FF0000"/></svg>')
            source = load_icon(path)
            tinted = tinted_icon(source, shades)
            for mode, shade in ((Theme.LIGHT, shades['light']), (Theme.DARK, shades['dark'])):
                theme.set_theme(mode)
                for dpr in (1.0, 2.0):
                    image = tinted.pixmap(QSize(24, 24), dpr).toImage()
                    self.assertEqual(QSize(round(24 * dpr), round(24 * dpr)), image.size())
                    self.assertEqual(shade.lower(), image.pixelColor(image.width() // 2,
                                                                    image.height() // 2).name())
                    self.assertEqual(0, image.pixelColor(0, 0).alpha())
            self.assertEqual('#ff0000', center_color(source).name())
            disabled = tinted.pixmap(QSize(24, 24), QIcon.Mode.Disabled).toImage()
            self.assertLess(disabled.pixelColor(12, 12).alpha(), 128)

    def test_trimmed_pngs_render_equally_despite_different_padding(self):
        with tempfile.TemporaryDirectory() as folder:
            results = []
            for size, offset in ((32, 6), (128, 80)):
                path = Path(folder) / f"padded-{size}.png"
                image = QImage(size, size, QImage.Format.Format_ARGB32)
                image.fill(Qt.GlobalColor.transparent)
                for y in range(offset, offset + 16):
                    for x in range(offset, offset + 8):
                        image.setPixelColor(x, y, QColor("#00FF00"))
                image.save(str(path))
                original = path.read_bytes()
                qicon = load_icon(path, trim_transparent=True)
                rendered = qicon.pixmap(QSize(28, 28), 2.0).toImage()
                self.assertEqual(QSize(56, 56), rendered.size())
                self.assertEqual(255, rendered.pixelColor(28, 0).alpha())
                self.assertEqual(0, rendered.pixelColor(0, 28).alpha())
                self.assertEqual(original, path.read_bytes())
                results.append(rendered)
            self.assertEqual(results[0], results[1])

    def test_trimmed_png_scales_up_at_high_dpi_and_supports_disabled_state(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "small.png"
            image = QImage(8, 8, QImage.Format.Format_ARGB32)
            image.fill(QColor("#00FF00"))
            image.save(str(path))
            qicon = load_icon(path, trim_transparent=True)
            for dpr in (1.0, 1.5, 2.0, 3.0):
                pixmap = qicon.pixmap(QSize(28, 28), dpr)
                self.assertEqual(QSize(round(28 * dpr), round(28 * dpr)), pixmap.size())
                self.assertEqual(dpr, pixmap.devicePixelRatio())
            disabled = qicon.pixmap(QSize(28, 28), QIcon.Mode.Disabled).toImage()
            self.assertLess(disabled.pixelColor(14, 14).alpha(), 128)

    def test_load_icon_errors(self):
        self.assertTrue(load_icon(None).isNull())
        with self.assertRaises(FileNotFoundError):
            load_icon("does-not-exist.svg")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "broken.svg"
            path.write_text("not svg", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_icon(path)


class TestWidgets(KitTestCase):
    def test_table_clips_selection_at_the_bottom_corners(self):
        table = Table(20, 2)
        table.resize(450, 200)
        table.verticalHeader().hide()
        table.horizontalHeader().setStretchLastSection(True)
        self.host(table)
        table.scrollToBottom()
        viewport = table.viewport()
        QApplication.sendEvent(viewport, QEvent(QEvent.Type.Leave))
        bounds = viewport.geometry()

        def sample_colors():
            image = table.grab().toImage()
            scale = image.devicePixelRatio()
            points = (bounds.bottomLeft(), bounds.bottomRight(), bounds.bottomRight() - QPoint(40, 3))
            return [image.pixelColor(round(point.x() * scale), round(point.y() * scale)) for point in points]

        idle = sample_colors()
        table.selectRow(table.rowCount() - 1)
        selected = sample_colors()

        self.assertEqual(idle[:2], selected[:2])
        self.assertNotEqual(idle[2], selected[2])

    def test_table_draws_only_inner_dividers(self):
        table = Table(3, 2)
        table.resize(450, 200)
        table.verticalHeader().hide()
        self.host(table)
        QApplication.sendEvent(table.viewport(), QEvent(QEvent.Type.Leave))
        image = table.grab().toImage()
        scale = image.devicePixelRatio()

        def pixel(x, y):
            return image.pixelColor(round(x * scale), round(y * scale))

        body = table.viewport().geometry()
        row_y = body.top() + table.rowViewportPosition(1) + table.rowHeight(1) // 2
        first_edge = body.left() + table.columnViewportPosition(0) + table.columnWidth(0) - 1
        last_edge = body.left() + table.columnViewportPosition(1) + table.columnWidth(1) - 1
        self.assertNotEqual(pixel(first_edge + 4, row_y), pixel(first_edge, row_y))
        self.assertEqual(pixel(last_edge + 4, row_y), pixel(last_edge, row_y))

        header = table.horizontalHeader().geometry()
        header_y = header.top() + header.height() // 2
        header_edge = header.left() + table.columnWidth(0) - 1
        self.assertEqual(pixel(header_edge + 4, header_y), pixel(header_edge, header_y))

    def test_table_overlay_scrollbar_follows_the_view(self):
        table = Table(50, 2)
        table.resize(450, 200)
        table.horizontalHeader().setStretchLastSection(True)
        self.host(table)
        scroll = table.verticalScrollBar()
        overlay = table._scrollbar_overlay

        self.assertTrue(overlay.isVisible())
        self.assertEqual((scroll.minimum(), scroll.maximum()), (overlay.minimum(), overlay.maximum()))
        overlay.setValue(overlay.maximum() // 2)
        self.assertEqual(overlay.value(), scroll.value())
        scroll.setValue(0)
        self.assertEqual(0, overlay.value())
        last = table.visualRect(table.model().index(0, 1))
        self.assertEqual(overlay.width(), table._overlay_inset(last))

        table.setRowCount(1)
        QApplication.processEvents()
        self.assertFalse(overlay.isVisible())
        self.assertEqual(0, table._overlay_inset(last))

    def test_table_tracks_the_hovered_row(self):
        table = Table(5, 2)
        table.resize(450, 300)
        self.host(table)
        viewport = table.viewport()
        y = table.rowViewportPosition(2) + table.rowHeight(2) // 2
        QApplication.sendEvent(viewport, QMouseEvent(
            QEvent.Type.MouseMove, QPointF(20, y), viewport.mapToGlobal(QPointF(20, y)),
            Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
        self.assertEqual(2, table._hovered_row)
        QApplication.sendEvent(viewport, QEvent(QEvent.Type.Leave))
        self.assertEqual(-1, table._hovered_row)

    def test_kit_class_names_are_visible_to_stylesheets(self):
        self.assertEqual("Button", Button("x").metaObject().className())
        self.assertEqual("SettingRow", SettingRow("x").metaObject().className())

    def test_translucent_borders_do_not_overlap_at_rounded_corners(self):
        checked = Button("Checked")
        checked.setCheckable(True)
        checked.setChecked(True)
        card = OptionCard("Selected")
        card.set_selected(True)
        for widget in (checked, Button("Start", variant="tonal"), Button("Stop", variant="danger"), card):
            with self.subTest(widget=widget):
                self.host(widget)
                widget.resize(200, 60)
                # Render at 2x so the two edges of the stroke are distinct.
                image = QImage(widget.size() * 2, QImage.Format.Format_ARGB32_Premultiplied)
                image.setDevicePixelRatio(2)
                image.fill(Qt.GlobalColor.transparent)
                widget.render(image, QPoint(), QRegion(), QWidget.RenderFlag(0))
                edge = max(image.pixelColor(60, y).alpha() for y in range(2))
                corner = max(image.pixelColor(x, y).alpha() for x in range(22) for y in range(22))
                self.assertGreater(edge, image.pixelColor(60, 6).alpha())
                self.assertLessEqual(corner, edge + 1)

    def test_button_text_icon_and_hint(self):
        button = Button("Start", "power", "tonal", hint="F11")
        self.host(button)
        self.assertEqual("Start", button.text())
        self.assertEqual("F11", button.hint())
        self.assertGreater(button.sizeHint().width(), 90)
        clicks = []
        button.clicked.connect(lambda: clicks.append(True))
        mouse_click(button, Qt.MouseButton.LeftButton)
        self.assertEqual([True], clicks)

    def test_icon_only_button_is_square(self):
        button = Button(icon="refresh")
        self.assertEqual(button.height(), button.width())

    def test_button_variant_validation_and_switching(self):
        with self.assertRaises(ValueError):
            Button("x", variant="loud")
        button = Button("Stop")
        button.set_variant("danger")
        self.assertEqual("danger", button.property("variant"))

    def test_section_label_is_upper_case(self):
        self.assertEqual("FARMING", Label("Farming", "section").text())
        with self.assertRaises(ValueError):
            Label("x", "huge")

    def test_switch_toggles_on_click_and_animates_to_end(self):
        switch = Switch()
        self.host(switch)
        mouse_click(switch, Qt.MouseButton.LeftButton)
        self.assertTrue(switch.isChecked())
        wait(250)
        self.assertAlmostEqual(1.0, switch.position)

    def test_switch_checked_with_signals_blocked_draws_on(self):
        switch = Switch()
        self.host(switch)
        switch.blockSignals(True)
        switch.setChecked(True)
        switch.blockSignals(False)
        switch.repaint()
        self.assertEqual(1.0, switch.position)

    def test_hidden_switch_jumps_without_animation(self):
        switch = Switch()
        switch.setChecked(True)
        self.assertEqual(1.0, switch.position)

    def test_number_box_steps_and_clamps(self):
        box = NumberBox(1, 1, 3)
        self.host(box)
        values = []
        box.valueChanged.connect(values.append)
        self.assertFalse(box.minus_button.isEnabled())
        box.plus_button.click()
        box.plus_button.click()
        self.assertEqual([2, 3], values)
        self.assertFalse(box.plus_button.isEnabled())
        self.assertGreater(box.spin_box.lineEdit().width(), 20)

    def test_float_number_box(self):
        box = NumberBox(0.5, 0, 1, 0.1, decimals=1)
        box.plus_button.click()
        self.assertAlmostEqual(0.6, box.value())

    def test_combo_box_items(self):
        combo = ComboBox(["A", "B"])
        self.assertEqual(2, combo.count())

    def test_combo_box_at_preferred_width_displays_every_label(self):
        combo = ComboBox(["Short", "WWWWWW"])
        self.host(combo)
        combo.resize(combo.sizeHint())
        for index in range(combo.count()):
            combo.setCurrentIndex(index)
            self.assertEqual(combo.currentText(), combo._elided_text(combo._label_option()))

    def test_combo_box_popup_centers_and_fits_longest_item(self):
        self.set_combo_animation_enabled(False)
        combo = ComboBox(["Short", "A longer choice with details"])
        self.host(combo)
        combo.setFixedWidth(100)
        screen = combo.screen().availableGeometry()
        combo.move(combo.parentWidget().mapFromGlobal(screen.center()) - QPoint(combo.width() // 2, 50))

        combo.showPopup()
        view = combo.view()
        popup = view.window()
        self.assertEqual(100, combo.width())
        self.assertGreaterEqual(view.viewport().width(), view.sizeHintForColumn(combo.modelColumn()))
        self.assertLessEqual(abs(popup.geometry().center().x() - combo.mapToGlobal(combo.rect().center()).x()), 1)
        self.assertEqual(combo.mapToGlobal(QPoint(0, combo.height())).y() + 2, popup.y())
        key_click(view, Qt.Key.Key_Down)
        key_click(view, Qt.Key.Key_Return)
        self.assertEqual(1, combo.currentIndex())
        self.assertFalse(popup.isVisible())

        combo.setItemText(0, "A")
        combo.setItemText(1, "B")
        combo.showPopup()
        self.assertEqual(combo.width(), popup.width())
        self.assertEqual(combo.mapToGlobal(QPoint()).x(), popup.x())
        combo.hidePopup()

    def test_combo_box_popup_respects_visible_item_limit(self):
        self.set_combo_animation_enabled(False)
        items = [f"Choice {index:02}" for index in range(20)]
        combo = ComboBox(items)
        self.host(combo)
        combo.setMaxVisibleItems(4)
        combo.showPopup()
        view = combo.view()
        capped_height = view.window().height()
        self.assertGreater(view.verticalScrollBar().maximum(), 0)
        combo.hidePopup()

        combo.clear()
        combo.addItems(items[:4])
        combo.showPopup()
        self.assertEqual(capped_height, view.window().height())
        self.assertEqual(0, view.verticalScrollBar().maximum())
        combo.hidePopup()

    def test_combo_box_popup_keeps_generic_theme_for_native_and_replacement_views(self):
        self.set_combo_animation_enabled(False)
        native = QComboBox()
        custom = ComboBox()
        custom.setView(QListView())
        for combo in (native, custom):
            with self.subTest(combo=type(combo).__name__):
                self.host(combo)
                combo.addItem("Choice")
                combo.show()
                combo.showPopup()
                try:
                    highlight = combo.view().palette().color(QPalette.ColorRole.Highlight)
                    self.assertLess(highlight.alpha(), 255)
                    highlight.setAlpha(255)
                    self.assertEqual(theme.accent(), highlight)
                finally:
                    combo.hidePopup()

    def test_combo_box_popup_keeps_last_item_clear_of_bottom_border_in_nested_theme_roots(self):
        self.set_combo_animation_enabled(False)
        scroll = QScrollArea()
        scroll.resize(360, 200)
        self.host(scroll)
        theme.install(scroll)
        content = QWidget()
        scroll.setWidget(content)
        combo = ComboBox(["Short", "A longer route with multiple checkpoints", "Another route"])
        combo.setParent(content)
        combo.setFixedWidth(100)
        combo.setCurrentIndex(combo.count() - 1)
        combo.show()

        combo.showPopup()
        self.addCleanup(combo.hidePopup)
        QApplication.processEvents()
        view = combo.view()
        popup = view.window()
        picture = popup.grab()
        image = picture.toImage()
        scale = picture.devicePixelRatio()
        x = image.width() // 2
        self.assertGreater(popup.width(), combo.width())
        self.assertEqual(theme.color("surface_alt"), image.pixelColor(x, round(4 * scale)))

        row = view.visualRect(view.currentIndex())
        center = view.viewport().mapTo(popup, row.center())
        selected = image.pixelColor(image.width() - round(16 * scale), round(center.y() * scale))
        self.assertEqual(255, selected.alpha())
        self.assertGreater(selected.value(), theme.color("surface_alt").value())
        last_row_bottom = view.viewport().mapTo(popup, row.bottomLeft()).y()
        self.assertGreaterEqual(popup.rect().bottom() - last_row_bottom, 4)
        self.assertEqual(theme.color("surface_alt"), image.pixelColor(x, round((last_row_bottom + 2) * scale)))

    def test_combo_box_popup_clamps_at_screen_edges(self):
        self.set_combo_animation_enabled(False)
        long_text = "A very long route description " * 30
        combo = ComboBox(["Short", long_text])
        self.host(combo)
        combo.setFixedWidth(100)
        screen = combo.screen().availableGeometry()
        combo.move(combo.parentWidget().mapFromGlobal(screen.bottomRight()) - QPoint(combo.width(), combo.height()))
        combo.setCurrentIndex(1)

        combo.showPopup()
        view = combo.view()
        popup = view.window()
        self.assertTrue(screen.contains(popup.geometry()))
        self.assertEqual(screen.width() - 100, popup.width())
        self.assertEqual(combo.mapToGlobal(QPoint()).y() - 3, popup.geometry().bottom())
        self.assertLess(view.viewport().width(), view.sizeHintForColumn(combo.modelColumn()))

        combo.hidePopup()

    def test_combo_box_popup_slides_in_single_window(self):
        combo = ComboBox(["A", "B", "C"])
        self.host(combo)
        self.set_combo_animation_enabled(True)
        popup = combo.view().window()
        self.assertTrue(popup.windowFlags() & Qt.WindowType.FramelessWindowHint)
        self.assertTrue(popup.windowFlags() & Qt.WindowType.NoDropShadowWindowHint)
        self.assertTrue(popup.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground))

        QApplication.setEffectEnabled(Qt.UIEffect.UI_AnimateCombo, False)
        combo.showPopup()
        rest_position = combo.view().pos()
        combo.hidePopup()
        QApplication.setEffectEnabled(Qt.UIEffect.UI_AnimateCombo, True)

        was_animated = QApplication.isEffectEnabled(Qt.UIEffect.UI_AnimateCombo)
        combo.showPopup()
        self.assertEqual(was_animated, QApplication.isEffectEnabled(Qt.UIEffect.UI_AnimateCombo))
        self.assertTrue(popup.isVisible())
        self.assertEqual(QAbstractAnimation.State.Running, combo._popup_animation.state())
        self.assertNotIn("QRollEffect", [w.metaObject().className() for w in QApplication.topLevelWidgets()])

        wait(220)
        self.assertEqual(QAbstractAnimation.State.Stopped, combo._popup_animation.state())
        self.assertEqual(rest_position, combo.view().pos())
        self.assertEqual(1.0, popup.windowOpacity())
        self.assertTrue(popup.layout().isEnabled())

        combo.hidePopup()
        combo.showPopup()
        self.assertEqual(QAbstractAnimation.State.Running, combo._popup_animation.state())
        combo.showPopup()
        self.assertEqual(QAbstractAnimation.State.Running, combo._popup_animation.state())
        combo.hidePopup()
        self.assertEqual(QAbstractAnimation.State.Stopped, combo._popup_animation.state())
        self.assertEqual(rest_position, combo.view().pos())
        self.assertEqual(1.0, popup.windowOpacity())
        self.assertTrue(popup.layout().isEnabled())

    def test_combo_box_respects_disabled_animation(self):
        self.set_combo_animation_enabled(False)
        combo = ComboBox(["A", "B"])
        self.host(combo)
        combo.showPopup()
        popup = combo.view().window()
        self.assertTrue(popup.isVisible())
        self.assertEqual(QAbstractAnimation.State.Stopped, combo._popup_animation.state())
        self.assertEqual(1.0, popup.windowOpacity())
        self.assertTrue(popup.layout().isEnabled())
        combo.hidePopup()

    def test_failed_popup_show_restores_opacity_and_effect(self):
        self.set_combo_animation_enabled(True)
        combo = ComboBox(["A", "B"])
        self.host(combo)
        popup = combo.view().window()
        with mock.patch.object(QComboBox, "showPopup", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                combo.showPopup()
        self.assertTrue(QApplication.isEffectEnabled(Qt.UIEffect.UI_AnimateCombo))
        self.assertEqual(1.0, popup.windowOpacity())
        self.assertIsNone(combo._popup_rest_position)

    def test_popup_over_the_combo_keeps_its_vertical_position(self):
        self.set_combo_animation_enabled(True)
        combo = ComboBox(["A", "B", "C"])
        self.host(combo)
        popup = combo.view().window()
        center = combo.mapToGlobal(combo.rect().center()).y()

        def show_centered_over_combo(_combo):
            popup.show()
            popup.setGeometry(combo.mapToGlobal(combo.rect().topLeft()).x(), center - 20, 120, 40)

        with mock.patch.object(QComboBox, "showPopup", show_centered_over_combo):
            combo.showPopup()
        self.assertEqual(center - 20, popup.y())
        self.assertEqual(QAbstractAnimation.State.Stopped, combo._popup_animation.state())
        combo.hidePopup()

    def test_empty_combo_does_not_start_popup_animation(self):
        self.set_combo_animation_enabled(True)
        combo = ComboBox()
        self.host(combo)
        combo.showPopup()
        popup = combo.view().window()
        self.assertFalse(popup.isVisible())
        self.assertEqual(QAbstractAnimation.State.Stopped, combo._popup_animation.state())
        self.assertEqual(1.0, popup.windowOpacity())

    def set_combo_animation_enabled(self, enabled):
        general = Qt.UIEffect.UI_General
        animate_combo = Qt.UIEffect.UI_AnimateCombo
        self.addCleanup(QApplication.setEffectEnabled, general, QApplication.isEffectEnabled(general))
        QApplication.setEffectEnabled(general, True)
        self.addCleanup(QApplication.setEffectEnabled, animate_combo, QApplication.isEffectEnabled(animate_combo))
        QApplication.setEffectEnabled(animate_combo, enabled)

    def test_setting_group_marks_first_row(self):
        group = SettingGroup("Farming")
        first = group.add_row(SettingRow("One", control=ComboBox(["A"])))
        second = group.add_row(SettingRow("Two", "Description", Switch()))
        self.assertTrue(first.property("first"))
        self.assertFalse(second.property("first"))
        self.assertEqual(240, first.control.width())
        self.assertNotEqual(240, second.control.width())
        self.assertTrue(second.description_label.isVisibleTo(second))
        self.assertFalse(first.description_label.isVisibleTo(first))

    def test_tab_strip_selection_counts_and_separator(self):
        strip = TabStrip()
        strip.add_tab("all", "All", 15)
        strip.add_tab("triggers", "Triggers", 6, "timer")
        strip.add_separator()
        strip.add_tab("daily", "Daily", 3, "calendar")
        self.host(strip)
        self.assertEqual("all", strip.current_key())
        changes = []
        strip.current_changed.connect(changes.append)
        mouse_click(strip.item("daily"), Qt.MouseButton.LeftButton)
        self.assertEqual(["daily"], changes)
        self.assertTrue(strip.item("daily").text_label.property("selected"))
        self.assertFalse(strip.item("all").text_label.property("selected"))
        strip.set_count("daily", 4)
        self.assertEqual("4", strip.item("daily").count_label.text())
        with self.assertRaises(ValueError):
            strip.add_tab("all", "Again")

    def test_tab_strip_short_of_room_elides_labels_instead_of_clipping(self):
        strip = TabStrip()
        texts = {"all": "All", "manual": "On-demand", "daily": "Daily Activities", "echo": "Echo Management"}
        for key, text in texts.items():
            strip.add_tab(key, text, 10, "calendar")
        host = QWidget()
        layout = QHBoxLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(strip)
        layout.addStretch(1)
        theme.install(host)
        width = (strip.sizeHint().width() + strip.minimumSizeHint().width()) // 2
        host.resize(width, 60)
        host.show()
        QApplication.processEvents()
        self.addCleanup(self.dispose, host)
        self.assertLess(strip.minimumSizeHint().width(), strip.sizeHint().width())
        self.assertLessEqual(strip.width(), width)
        elided = 0
        for key, text in texts.items():
            item = strip.item(key)
            label = item.text_label
            self.assertEqual(text, item.text())
            if label.text() == text:
                self.assertEqual("", item.toolTip())
                continue
            elided += 1
            self.assertTrue(label.text().endswith("\u2026"), label.text())
            self.assertEqual(text, item.toolTip())
            shown = label.fontMetrics().horizontalAdvance(label.text())
            self.assertLessEqual(shown, label.contentsRect().width() + 1, key)
        self.assertGreater(elided, 0)
        host.resize(strip.sizeHint().width() + 40, 60)
        QApplication.processEvents()
        for key, text in texts.items():
            self.assertEqual(text, strip.item(key).text_label.text())
            self.assertEqual("", strip.item(key).toolTip())

    def test_pill_and_dot_tones(self):
        pill = Pill("Running", "success")
        pill.set_tone("danger")
        self.assertEqual("danger", pill.property("tone"))
        with self.assertRaises(ValueError):
            StatusDot("purple")

    def test_progress_ring_spins_only_when_indeterminate_and_visible(self):
        ring = ProgressRing()
        self.assertFalse(ring.is_spinning())
        self.host(ring)
        self.assertTrue(ring.is_spinning())
        ring.set_value(150)
        self.assertEqual(100, ring.value())
        self.assertFalse(ring.is_spinning())

    def test_flow_layout_wraps(self):
        holder = QWidget()
        flow = FlowLayout(holder)
        labels = [QLabel("x" * 20) for _ in range(6)]
        for label in labels:
            flow.addWidget(label)
        width = labels[0].sizeHint().width() * 2 + 30
        self.assertGreater(flow.heightForWidth(width), flow.heightForWidth(width * 10))

    def test_flow_layout_repositions_widgets_when_they_show(self):
        holder = QWidget()
        holder.resize(400, 150)
        flow = FlowLayout(holder)
        self.host(holder)
        widgets = [QWidget() for _ in range(3)]
        for widget in widgets:
            widget.setFixedSize(85, 100)
            flow.addWidget(widget)

        QApplication.processEvents()
        QApplication.processEvents()
        first, middle, last = widgets
        self.assertIs(first, holder.childAt(10, 10))
        self.assertGreater(last.x(), middle.x())

        middle.hide()
        QApplication.processEvents()
        self.assertEqual(first.width() + flow.spacing(), last.x())
        middle.show()
        QApplication.processEvents()
        self.assertGreater(last.x(), middle.x())

    def test_flow_layout_repositions_widgets_after_removal(self):
        holder = QWidget()
        holder.resize(400, 150)
        flow = FlowLayout(holder)
        first, middle, last = (QWidget() for _ in range(3))
        for widget in (first, middle, last):
            widget.setFixedSize(85, 100)
            flow.addWidget(widget)
        self.host(holder)

        flow.removeWidget(middle)
        middle.hide()
        QApplication.processEvents()

        self.assertEqual(2, flow.count())
        self.assertEqual(first.width() + flow.spacing(), last.x())
        self.assertIs(last, holder.childAt(last.geometry().center()))

    def test_flow_layout_keeps_space_for_retained_hidden_widget(self):
        holder = QWidget()
        holder.resize(400, 150)
        flow = FlowLayout(holder)
        first, middle, last = (QWidget() for _ in range(3))
        for widget in (first, middle, last):
            widget.setFixedSize(85, 100)
            flow.addWidget(widget)
        policy = middle.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        middle.setSizePolicy(policy)
        self.host(holder)

        middle.hide()
        QApplication.processEvents()

        self.assertEqual(2 * (first.width() + flow.spacing()), last.x())

    def test_flow_layout_minimum_size_ignores_hidden_widgets(self):
        holder = QWidget()
        flow = FlowLayout(holder)
        narrow, wide = QWidget(), QWidget()
        narrow.setFixedSize(80, 20)
        wide.setFixedSize(600, 20)
        flow.addWidget(narrow)
        flow.addWidget(wide)
        self.host(holder)

        wide.hide()
        QApplication.processEvents()

        self.assertEqual(80, flow.minimumSize().width())


class _WindowShowRecorder(QObject):
    def __init__(self):
        super().__init__()
        self.windows = []

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Show and obj.isWidgetType() and obj.isWindow():
            self.windows.append(type(obj).__name__)
        return False


class TestNoStrayWindows(KitTestCase):
    """Building widgets must never show a child as its own top-level window."""

    def test_constructors_do_not_flash_windows(self):
        from ok.ui.qt.kit import NavigationView, OptionCard, SettingGroup
        recorder = _WindowShowRecorder()
        QApplication.instance().installEventFilter(recorder)
        self.addCleanup(QApplication.instance().removeEventFilter, recorder)
        widgets = [
            SettingRow("Title", "A description", Switch()),
            SettingGroup("Group"),
            OptionCard("WGC", "Fast", "Recommended"),
            Toast("Message", "Title", "success"),
        ]
        nav = NavigationView()
        nav.add_section("run", "Run")
        nav.add_item("tasks", "Tasks", "tasks", "run")
        widgets.append(nav)
        host = QWidget()
        widgets.append(Dialog(host, "Title", "Message"))
        widgets.append(host)
        QApplication.processEvents()
        self.assertEqual([], recorder.windows)
        for widget in widgets:
            widget.deleteLater()


class TestFeedback(KitTestCase):
    def test_toasts_stack_and_expire(self):
        host = self.host()
        first = show_toast(host, "First", duration=150)
        second = show_toast(host, "Second", "Title", "success", duration=0)
        QApplication.processEvents()
        self.assertTrue(first.isVisible())
        self.assertLess(first.y(), second.y())
        self.assertEqual(16, first.y())
        self.assertLessEqual(abs(first.geometry().center().x() - host.rect().center().x()), 1)
        wait(300)
        self.assertTrue(second.isVisible())
        second.close_button.click()
        QApplication.processEvents()
        self.assertFalse(second.isVisible())

    def test_toast_actions_run_their_callback_and_close(self):
        host = self.host()
        clicked = []
        toast = show_toast(host, "Version v2 is available.", "New version", "accent", duration=0,
                           actions=[("Update", lambda: clicked.append("update"), "primary"), ("Cancel", None)])
        QApplication.processEvents()
        self.assertEqual(["Update", "Cancel"], [button.text() for button in toast.action_buttons])
        self.assertEqual("primary", toast.action_buttons[0].variant)
        toast.action_buttons[0].click()
        QApplication.processEvents()
        self.assertEqual(["update"], clicked)
        self.assertFalse(toast.isVisible())

        cancelled = show_toast(host, "Message", duration=0, actions=[("Cancel", None)])
        QApplication.processEvents()
        cancelled.action_buttons[0].click()
        QApplication.processEvents()
        self.assertFalse(cancelled.isVisible())

    def test_toasts_sit_below_their_anchor_and_fit_narrow_windows(self):
        host = self.host()
        bar = QWidget(host)
        bar.setGeometry(0, 0, host.width(), 50)
        bar.show()
        set_toast_anchor(host, bar)
        toast = show_toast(host, "Resolution check failed, some tasks might not work correctly", duration=0)
        QApplication.processEvents()
        self.assertEqual(50 + 4, toast.y())
        self.assertEqual(Toast.WIDTH, toast.width())
        host.resize(400, host.height())
        QApplication.processEvents()
        self.assertEqual(400 - 32, toast.width())
        self.assertGreaterEqual(toast.x(), 16)

    def test_dialog_exec_returns_answer(self):
        host = self.host()
        for button, expected in (("ok_button", True), ("cancel_button", False)):
            dialog = Dialog(host, "Delete?", "Really")
            QTimer.singleShot(0, getattr(dialog, button).click)
            self.assertIs(expected, dialog.exec())
            self.assertFalse(dialog.isVisible())

    def test_dialog_covers_window_and_escape_rejects(self):
        host = self.host()
        dialog = Dialog(host, "Title")
        dialog.open()
        QApplication.processEvents()
        self.assertEqual(host.rect(), dialog.geometry())
        key_click(dialog, Qt.Key.Key_Escape)
        self.assertFalse(dialog.result())
        self.assertFalse(dialog.isVisible())

    def test_dialog_elastic_width_fits_between_min_and_max(self):
        host = self.host()

        def open_rich(text: str) -> Dialog:
            dialog = Dialog(host, "Title", width=560, min_width=240)
            dialog.message_label.setTextFormat(Qt.TextFormat.RichText)
            dialog.message_label.setText(text)
            dialog.message_label.show()
            dialog.open()
            QApplication.processEvents()
            return dialog

        short_dialog = open_rich("Short.<br>Two.")
        self.assertEqual(240, short_dialog.panel.width())
        short_dialog.reject()

        medium_dialog = open_rich("Review the settings before running the task. " * 5)
        self.assertGreater(medium_dialog.panel.width(), 240)
        self.assertLess(medium_dialog.panel.width(), 560)
        self.assertEqual(medium_dialog.panel.sizeHint().width(), medium_dialog.panel.width())
        medium_dialog.reject()

        long_dialog = open_rich("W" * 80)
        self.assertEqual(560, long_dialog.panel.width())
        long_dialog.reject()

    def test_multiline_rich_dialog_keeps_confirmation_inside_window(self):
        host = self.host()
        host.resize(1600, 820)
        message = "<br>".join(["Step: follow the instructions shown here for your device."] * 24)
        dialog = Dialog(host, "Instructions", message, width=560, min_width=360)
        dialog.set_cancel_visible(False)
        dialog.message_label.setTextFormat(Qt.TextFormat.RichText)
        dialog.open()
        QApplication.processEvents()

        button_corner = dialog.ok_button.mapTo(dialog, dialog.ok_button.rect().bottomRight())
        self.assertTrue(dialog.rect().contains(button_corner), f"Confirmation button ends at {button_corner}")

    def test_scroll_message_visibility_follows_message_label(self):
        host = self.host()
        dialog = Dialog(host, "Title", scroll_message=True)
        self.assertTrue(dialog._message_scroll.isHidden())
        dialog.open()
        QApplication.processEvents()
        self.assertFalse(dialog._message_scroll.isVisible())
        dialog.reject()

        dialog.message_label.setText("Now visible")
        dialog.message_label.show()
        dialog.open()
        QApplication.processEvents()
        self.assertTrue(dialog._message_scroll.isVisible())
        dialog.reject()


class TestGallery(KitTestCase):
    def test_gallery_builds_in_both_themes(self):
        from ok.ui.qt.kit.gallery import create_window
        for mode in (Theme.DARK, Theme.LIGHT):
            theme.set_theme(mode)
            window = create_window()
            window.show()
            QApplication.processEvents()
            self.assertGreater(len(window.findChildren(Button)), 40)
            self.dispose(window)
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


if __name__ == "__main__":
    unittest.main()
