"""Offscreen Qt Quick tests for the QML Fleet Manager shell."""

import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "1")
os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import QMetaObject, QPoint, QPointF, QSettings, Qt, QUrl
from PySide6.QtGui import QColor, QFontDatabase, QGuiApplication
from PySide6.QtQuick import QQuickItem
from PySide6.QtQml import QQmlComponent
from PySide6.QtTest import QTest

from DroneBridgeCommercialSupportSuite import DBDLSERelease
from ui.app import (
    BUNDLED_FONTS,
    GEIST_FONT,
    GEIST_FONT_ROOT,
    GEIST_MONO_FONT,
    _load_fonts,
    create_engine,
)
from ui.controller import (
    DEFAULT_BULK_EXCLUSIONS,
    DEFAULT_INSPECTOR_WIDTH,
    MAX_INSPECTOR_WIDTH,
    MAX_COLUMN_WIDTH,
    MIN_INSPECTOR_WIDTH,
    MIN_COLUMN_WIDTH,
    SETTINGS_REFRESH_DELAY_MS,
    FleetController,
    _parse_unifi_gateway_url,
)
from ui.models import DeviceRecord, DeviceTableModel


class TestFleetUI(unittest.TestCase):
    """Verify the QML shell and controller contract without visible windows."""

    QML_ROOT = Path(__file__).resolve().parents[1] / "ui" / "qml"

    @classmethod
    def setUpClass(cls):
        """Create one QGuiApplication and isolated persistent settings path."""
        cls.temp_settings = tempfile.TemporaryDirectory()
        QSettings.setDefaultFormat(QSettings.IniFormat)
        QSettings.setPath(
            QSettings.IniFormat,
            QSettings.UserScope,
            cls.temp_settings.name,
        )
        cls.app = QGuiApplication.instance() or QGuiApplication([])

    @classmethod
    def tearDownClass(cls):
        """Release the temporary QSettings directory."""
        cls.temp_settings.cleanup()

    def setUp(self):
        """Load a fresh QML engine while suppressing the startup server check."""
        settings_path = Path(self.temp_settings.name) / f"{self.id()}.ini"
        self._test_settings = QSettings(str(settings_path), QSettings.IniFormat)
        with (
            patch("ui.controller.QSettings", return_value=self._test_settings),
            patch("ui.controller.QTimer.singleShot"),
        ):
            self.engine, self.controller = create_engine()
        self.controller.license_timer.stop()
        self.controller.scan_timer.stop()
        self.controller.stats_timer.stop()
        self.controller.unifi_timer.stop()
        self.root = self.engine.rootObjects()[0]
        self._standalone_components = []

    def tearDown(self):
        """Destroy the QML root and process deferred deletion."""
        self.root.close()
        self.engine.clearComponentCache()
        self.app.processEvents()
        self._standalone_components.clear()

    def _create_qml_component(self, name):
        """Create a standalone QML component or fail with its load errors."""
        component = QQmlComponent(
            self.engine,
            QUrl.fromLocalFile(str(self.QML_ROOT / name)),
        )
        instance = component.create()
        self.assertIsNotNone(
            instance,
            "\n".join(error.toString() for error in component.errors()),
        )
        self._standalone_components.append((component, instance))
        return instance

    def _enter_main_screen(self):
        """Navigate from the start page to the fleet manager screen."""
        start = self.root.findChild(object, "startScreen")
        self.assertTrue(
            QMetaObject.invokeMethod(
                start,
                "directStandaloneRequested",
                Qt.DirectConnection,
            )
        )
        self.app.processEvents()

    def _click_item(self, item, modifiers=Qt.NoModifier):
        """Click the center of an offscreen QML item with optional key modifiers."""
        scene_position = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
        QTest.mouseClick(
            self.root,
            Qt.LeftButton,
            modifiers,
            QPoint(round(scene_position.x()), round(scene_position.y())),
        )
        self.app.processEvents()

    @staticmethod
    def _color_name(value, alpha=False):
        """Return a stable lowercase RGB or ARGB string for a Qt color value."""
        color = QColor(value)
        mode = QColor.HexArgb if alpha else QColor.HexRgb
        return color.name(mode).lower()

    def test_shell_contains_start_and_fleet_pages(self):
        """The application loads both exported-design screens under App.qml."""
        self.assertIsNotNone(self.root.findChild(object, "startScreen"))
        self.assertIsNotNone(self.root.findChild(object, "mainScreen"))
        self.assertIsNotNone(self.root.findChild(object, "fleetTable"))
        self.assertIsNotNone(self.root.findChild(object, "fleetMatrix"))
        self.assertEqual(1298, self.root.width())
        self.assertEqual(804, self.root.height())

    def test_direct_standalone_navigation_signal_is_live(self):
        """The start-screen Direct Standalone signal navigates without widgets."""
        self._enter_main_screen()
        self.assertIsNotNone(self.root.findChild(object, "configPanel"))

    def test_standalone_mode_badge_returns_to_start(self):
        """Standalone Mode, not the logo, navigates back to the start screen."""
        self._enter_main_screen()
        main_screen = self.root.findChild(QQuickItem, "mainScreen")
        standalone_button = self.root.findChild(QQuickItem, "standaloneModeButton")
        self.assertTrue(main_screen.isVisible())
        self.assertIsNotNone(standalone_button)

        self._click_item(standalone_button)

        self.assertFalse(main_screen.isVisible())

    def test_scan_toolbar_uses_serial_flasher_buttons(self):
        """The scan toolbar uses the shared AppButton style with bundled icons."""
        self._enter_main_screen()
        scan_button = self.root.findChild(QQuickItem, "scanButton")
        scan_settings = self.root.findChild(QQuickItem, "scanSettingsButton")

        self.assertIsNotNone(scan_button)
        self.assertIsNotNone(scan_settings)
        self.assertEqual("Scan for Devices", scan_button.property("text"))
        self.assertFalse(scan_button.property("busy"))
        self.assertTrue(scan_button.property("emphasized"))
        self.assertTrue(scan_button.property("iconSource").endswith("radar_24dp.svg"))
        self.assertTrue(scan_settings.property("iconSource").endswith("settings_24dp.svg"))
        self.assertEqual(36, scan_settings.width())
        self.assertEqual(34, scan_button.height())
        self.assertEqual(34, scan_settings.height())
        self.assertIsNotNone(self.root.findChild(QQuickItem, "clearFleetButton"))
        for asset_name in ("radar_24dp.svg", "settings_24dp.svg"):
            self.assertIn(
                'fill="#e2d5c8"',
                (self.QML_ROOT.parent / "resources" / "images" / asset_name).read_text(encoding="utf-8"),
            )

    def test_scan_button_toggles_discovery(self):
        """Stop cancels the worker and a quick restart waits for stale results to drain."""
        self._enter_main_screen()
        self.controller.pool.start = Mock()
        scan_button = self.root.findChild(QQuickItem, "scanButton")

        self._click_item(scan_button)

        self.assertTrue(self.controller.scanning)
        self.controller.pool.start.assert_called_once()
        self.assertEqual("Stop Scanning", scan_button.property("text"))
        self.assertTrue(scan_button.property("busy"))
        self.assertTrue(scan_button.findChild(QQuickItem, "busyIndicator").isVisible())
        self.assertTrue(self.controller.scan_timer.isActive())
        worker = self.controller.pool.start.call_args.args[0]
        retained = DeviceRecord(identity="retained", ip="192.168.1.2")
        pending = DeviceRecord(identity="pending", ip="192.168.1.3")
        self.controller.source_model.upsert_many([retained])
        worker.signals.progress.emit(pending)
        self.assertTrue(self.controller.discovery_update_timer.isActive())

        self._click_item(scan_button)

        self.assertFalse(self.controller.scanning)
        self.assertTrue(worker.cancel_event.is_set())
        self.assertEqual("STOPPED", self.controller.discoveryStatus)
        self.assertFalse(self.controller.scan_timer.isActive())
        self.assertFalse(self.controller.discovery_update_timer.isActive())
        self.assertEqual([], self.controller._pending_discovery)
        self.assertEqual("Scan for Devices", scan_button.property("text"))
        self.assertFalse(scan_button.property("busy"))
        self.assertFalse(scan_button.findChild(QQuickItem, "busyIndicator").isVisible())

        self._click_item(scan_button)
        self.controller.pool.start.assert_called_once()
        worker.signals.progress.emit(pending)
        worker.signals.finished.emit([pending])
        self.assertEqual(2, self.controller.pool.start.call_count)
        self.assertEqual("SCANNING", self.controller.discoveryStatus)
        self.assertEqual([], self.controller._pending_discovery)
        self.assertEqual(1, self.controller.source_model.rowCount())
        self.assertEqual(retained.ip, self.controller.source_model.record_by_identity(retained.identity).ip)

    def test_scan_settings_exported_button_opens_dialog(self):
        """Clicking the exported settings segment opens scan settings."""
        self._enter_main_screen()
        scan_settings = self.root.findChild(QQuickItem, "scanSettingsButton")
        scan_dialog = self.root.findChild(object, "scanDialog")
        self.assertFalse(scan_dialog.property("opened"))

        self._click_item(scan_settings)

        self.assertTrue(scan_dialog.property("opened"))
        source = (self.QML_ROOT / "FleetDialogs.qml").read_text(encoding="utf-8")
        self.assertIn("SYSTEM STATS POLLING  /api/system/stats", source)
        self.assertIn("statsEnabledCheck.checked", source)
        self.assertIn("statsFailureThresholdField", source)
        self.assertIsNotNone(self.root.findChild(QQuickItem, "unifiEnabledCheck"))
        self.assertIsNotNone(self.root.findChild(QQuickItem, "unifiGatewayField"))
        self.assertIsNotNone(self.root.findChild(QQuickItem, "unifiTokenField"))
        self.assertIn("UNIFI AP OBSERVATIONS", source)

    def test_operation_toolbar_uses_serial_flasher_buttons(self):
        """Fleet operations render as icon AppButtons with their original labels."""
        self._enter_main_screen()
        expected = {
            "rebootButton": ("Reboot Devices", "restart_alt_24dp.svg"),
            "assignStaticIpButton": ("Manage Static IPs", "format_list_numbered.svg"),
            "alignSysIdsButton": ("Align SYS IDs", "sync_alt.svg"),
            "otaFirmwareButton": ("OTA Firmware Upgrade", "computer_arrow_up_24dp.svg"),
            "otaActivationButton": ("OTA DLSE Activation", "key_24dp.svg"),
            "applySettingsButton": ("Apply Settings", "upload_file_24dp.svg"),
        }
        for name, (label, icon) in expected.items():
            button = self.root.findChild(QQuickItem, name)
            self.assertIsNotNone(button, name)
            self.assertEqual(label, button.property("text"))
            self.assertEqual(34, button.height())
            self.assertTrue(button.property("iconSource").endswith(icon), name)
            self.assertFalse(button.property("emphasized"), name)

        for asset in (
            self.QML_ROOT.parent / "resources" / "images" / "restart_alt_24dp.svg",
            self.QML_ROOT.parent / "resources" / "images" / "format_list_numbered.svg",
            self.QML_ROOT.parent / "resources" / "images" / "computer_arrow_up_24dp.svg",
            self.QML_ROOT.parent / "resources" / "images" / "key_24dp.svg",
            self.QML_ROOT.parent / "resources" / "images" / "upload_file_24dp.svg",
            self.QML_ROOT / "sync_alt.svg",
        ):
            self.assertIn('fill="#e2d5c8"', asset.read_text(encoding="utf-8"), asset.name)

    def test_footer_activity_fuses_discovery_and_operation_state(self):
        """One footer ACTIVITY field replaces the banner and DISCOVERY/SCAN fields."""
        self._enter_main_screen()
        source = (self.QML_ROOT / "MainScreen.qml").read_text(encoding="utf-8")
        self.assertNotIn("Current activity", source)
        self.assertNotIn('"DISCOVERY:"', source)
        self.assertNotIn('"SCAN:"', source)
        self.assertIsNone(self.root.findChild(QQuickItem, "fleetActivityBanner"))
        self.assertIsNone(self.root.findChild(QQuickItem, "discoveryFooterStatus"))

        main_screen = self.root.findChild(object, "mainScreen")
        activity = self.root.findChild(QQuickItem, "activityFooterStatus")
        self.assertIsNone(self.root.findChild(QQuickItem, "fleetBusyIndicator"))
        self.assertIn("ACTIVITY:", activity.property("text"))
        self.assertEqual("IDLE", main_screen.property("activityLabel"))

        self.controller._discovery_status = "SCANNING"
        self.controller.stateChanged.emit()
        self.app.processEvents()
        self.assertEqual("SCANNING", main_screen.property("activityLabel"))

        self.controller._discovery_status = "WAITING"
        self.controller.stateChanged.emit()
        self.app.processEvents()
        self.assertEqual("WAITING", main_screen.property("activityLabel"))

        self.controller._active_operation = "reboot"
        self.controller._status_text = "REBOOT"
        self.controller.stateChanged.emit()
        self.app.processEvents()
        self.assertEqual("REBOOTING DEVICES", main_screen.property("activityLabel"))

        self.controller._status_text = "CANCELLING QUEUED WORK..."
        self.controller.stateChanged.emit()
        self.app.processEvents()
        self.assertEqual("CANCELLING QUEUED WORK", main_screen.property("activityLabel"))

        self.controller._active_operation = ""
        self.controller._discovery_status = "ERROR"
        self.controller._status_text = "SCAN ERROR"
        self.controller.stateChanged.emit()
        self.app.processEvents()
        self.assertEqual("ERROR", main_screen.property("activityLabel"))

    def test_static_ip_assignment_button_opens_documented_dialog(self):
        """The static-IP toolbar action opens its eligible selected-device dialog."""
        self._enter_main_screen()
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="10.0.0.2",
                activation_status="ACTIVATED",
                selected=True,
            )
        ])
        self.app.processEvents()

        button = self.root.findChild(QQuickItem, "assignStaticIpButton")
        dialog = self.root.findChild(object, "staticIpAssignmentDialog")
        self.assertIsNotNone(button)
        self.assertIsNotNone(dialog)
        self.assertTrue(button.isEnabled())
        self.assertFalse(dialog.property("opened"))

        self._click_item(button)

        self.assertTrue(dialog.property("opened"))
        source = (self.QML_ROOT / "FleetDialogs.qml").read_text(encoding="utf-8")
        self.assertIn("Addresses are assigned in the current table order", source)
        self.assertIn("after .254, the third octet increases", source)
        self.assertIn('title: "Manage Static IPs"', source)
        self.assertIn('text: "Clear All Static IPs"', source)
        self.assertIn("fleetController.clearStaticIpAssignments()", source)
        self.assertIn("function confirmStaticIpAssignment()", source)
        self.assertIn("function confirmStaticIpClear()", source)
        self.assertIn("function confirmSysIdAlignment()", source)
        self.assertIn('onClicked: dialogs.confirmStaticIpAssignment()', source)
        self.assertIn('onClicked: dialogs.confirmStaticIpClear()', source)
        self.assertIn('onClicked: dialogs.confirmSysIdAlignment()', source)
        self.assertIn('placeholderText: "e.g. 255.255.255.0"', source)
        self.assertIn('objectName: "staticIpAssignmentDialog"', source)
        dialog.close()

    def test_apply_settings_toolbar_uses_selected_only_csv_import(self):
        """The toolbar settings action imports CSV files for selected devices only."""
        self._enter_main_screen()
        button = self.root.findChild(QQuickItem, "applySettingsButton")

        self.assertIsNotNone(button)

        source = (self.QML_ROOT / "FleetDialogs.qml").read_text(encoding="utf-8")
        self.assertIn("function openApplyCsvToSelected()", source)
        self.assertIn("csvSelectedOnly = true", source)
        self.assertIn(
            'dialogs.csvSelectedOnly || csvScope.currentIndex === 0 ? "selected" : "visible"',
            source,
        )
        self.assertIn('objectName: "importCsvDialog"', source)

    def test_operation_exported_buttons_open_dialogs(self):
        """Clicking restored operation buttons opens the existing QML dialogs."""
        self._enter_main_screen()
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2", activation_key="A")
        ])
        self.app.processEvents()

        for button_name, dialog_name in (
            ("rebootButton", "rebootDialog"),
            ("otaFirmwareButton", "otaDialog"),
            ("otaActivationButton", "activationDialog"),
        ):
            button = self.root.findChild(QQuickItem, button_name)
            dialog = self.root.findChild(object, dialog_name)
            self.assertFalse(dialog.property("opened"), dialog_name)
            self._click_item(button)
            self.assertTrue(dialog.property("opened"), dialog_name)
            dialog.close()
            self.app.processEvents()

    def test_align_sys_ids_button_opens_selected_only_dialog(self):
        """The SYS ID alignment toolbar button opens its selected-device dialog."""
        self._enter_main_screen()
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="192.168.1.2",
                activation_key="A",
                activation_status="ACTIVATED",
                selected=True,
            )
        ])
        self.app.processEvents()
        button = self.root.findChild(QQuickItem, "alignSysIdsButton")
        dialog = self.root.findChild(object, "sysIdAlignmentDialog")

        self.assertTrue(button.isEnabled())
        self.assertTrue(button.property("iconSource").endswith("sync_alt.svg"))
        icon_source = (self.QML_ROOT / "sync_alt.svg").read_text(encoding="utf-8")
        self.assertIn("M280-120 80-320", icon_source)
        self.assertIn('fill="#e2d5c8"', icon_source)
        self.assertFalse(dialog.property("opened"))
        self._click_item(button)

        self.assertTrue(dialog.property("opened"))
        source = (self.QML_ROOT / "FleetDialogs.qml").read_text(encoding="utf-8")
        self.assertIn("Only EVALUATION and ACTIVATED devices are processed.", source)
        self.assertIn("Based on DLSE IP address", source)
        self.assertIn("Based on FC SYS ID", source)
        self.assertIn("Based on manual DLSE SYS ID", source)

    def test_view_mode_uses_segmented_list_matrix_control(self):
        """The List/Matrix toggle is a labelled segmented control that changes views."""
        self._enter_main_screen()
        main_screen = self.root.findChild(object, "mainScreen")
        view_switch = self.root.findChild(QQuickItem, "viewModeSwitch")
        list_button = self.root.findChild(QQuickItem, "listViewButton")
        matrix_button = self.root.findChild(QQuickItem, "gridViewButton")

        self.assertIsNotNone(view_switch)
        self.assertIsNotNone(list_button)
        self.assertIsNotNone(matrix_button)
        self.assertEqual(0, main_screen.property("viewMode"))

        list_icon = view_switch.findChild(QQuickItem, "listViewIcon")
        matrix_icon = view_switch.findChild(QQuickItem, "gridViewIcon")
        self.assertIsNotNone(list_icon)
        self.assertIsNotNone(matrix_icon)
        self.assertEqual(16, list_icon.width())
        self.assertEqual(16, matrix_icon.height())
        for asset_name in ("list_24dp.svg", "grid_view.svg"):
            asset = (self.QML_ROOT.parents[1] / "ui" / "resources" / "images" / asset_name).read_text(
                encoding="utf-8"
            )
            self.assertIn('fill="#e2d5c8"', asset)

        self._click_item(matrix_button)
        self.assertEqual(1, main_screen.property("viewMode"))

        self._click_item(list_button)
        self.assertEqual(0, main_screen.property("viewMode"))

    def test_header_settings_uses_exported_settings_tab(self):
        """The header settings control uses the exported SettingsTab component."""
        self._enter_main_screen()
        settings_tab = self.root.findChild(QQuickItem, "headerSettingsTab")
        scan_dialog = self.root.findChild(object, "scanDialog")

        self.assertIsNotNone(settings_tab)
        self.assertEqual(48, settings_tab.width())
        self.assertEqual(63, settings_tab.height())
        self.assertEqual(0, settings_tab.property("eigenschaft_2"))

        self._click_item(settings_tab)

        self.assertTrue(scan_dialog.property("opened"))

    def test_fleet_table_uses_horizontal_separators_only(self):
        """Table cells avoid vertical grid lines and headers have no dividers."""
        source = (self.QML_ROOT / "MainScreen.qml").read_text(encoding="utf-8")
        header_block = source[
            source.index("HorizontalHeaderView {"):
            source.index("TableView {")
        ]
        table_block = source[
            source.index("TableView {"):
            source.index("GridView {")
        ]

        self.assertIn("border.width: 0", header_block)
        self.assertNotIn("border.color: theme.border", header_block)
        self.assertIn("border.width: 0", table_block)
        self.assertNotIn("border.color: theme.border", table_block)
        self.assertIn("anchors.bottom: parent.bottom", table_block)
        self.assertIn("height: 1", table_block)

    def test_fleet_table_text_and_rows_match_design(self):
        """Table body uses fixed monospace text and no alternating row colors."""
        source = (self.QML_ROOT / "MainScreen.qml").read_text(encoding="utf-8")
        table_block = source[
            source.index("TableView {"):
            source.index("GridView {")
        ]

        self.assertIn("font.family: theme.dataFont", table_block)
        self.assertIn("font.pixelSize: theme.smallTextSize", table_block)
        self.assertIn('color: selected ? "#12304d"', table_block)
        self.assertIn('identity === fleetController.inspectedIdentity ? "#0f253a"', table_block)
        self.assertIn(': "transparent"', table_block)
        self.assertNotIn("row %", table_block)
        self.assertNotIn("#091a2a", table_block)

    def test_fleet_headers_match_flasher_style_and_keep_sorting(self):
        """Fleet headers use the flasher typography and retain clickable sorting."""
        self._enter_main_screen()
        QTest.qWait(100)
        def visual_item(name):
            """Find a virtualized header by visual parent; return None if absent."""
            items = [self.root.contentItem()]
            while items:
                item = items.pop()
                if item.objectName() == name:
                    return item
                items.extend(item.childItems())
            return None

        hostname = visual_item("fleetHeaderText_1")
        ip = visual_item("fleetHeaderText_2")
        activation = visual_item("fleetHeaderText_3")
        self.assertIsNotNone(hostname)
        self.assertEqual("Geist", hostname.property("font").family())
        self.assertEqual(12, hostname.property("font").pixelSize())
        self.assertTrue(hostname.property("font").bold())
        self.assertEqual("#deceb9", self._color_name(hostname.property("color")))
        self.assertTrue(hostname.property("text").startswith("Hostname"))
        self.assertEqual("IP", ip.property("text"))
        self.assertEqual("Activation\nstatus", activation.property("text"))
        header_cell = visual_item("fleetHeaderCell_2")
        self._click_item(header_cell)
        main_screen = self.root.findChild(QQuickItem, "mainScreen")
        self.assertEqual(2, main_screen.property("sortColumn"))
        self.assertTrue(main_screen.property("sortAscending"))
        self._click_item(header_cell)
        self.assertFalse(main_screen.property("sortAscending"))

    def test_fleet_column_headers_follow_content_alignment(self):
        """Text, numeric, and status columns keep matching header alignment after reorder."""
        self.controller._apply_visible_columns(["rssi", "activation_status", "hostname"])
        self._enter_main_screen()
        QTest.qWait(100)

        def visual_item(name):
            """Return the visible item named by the table header, or None."""
            items = [self.root.contentItem()]
            while items:
                item = items.pop()
                if item.objectName() == name:
                    return item
                items.extend(item.childItems())
            return None

        for index, alignment in ((1, Qt.AlignRight), (2, Qt.AlignHCenter), (3, Qt.AlignLeft)):
            header = visual_item(f"fleetHeaderText_{index}")
            self.assertIsNotNone(header)
            self.assertEqual(alignment, header.property("columnAlignment"))

    def test_readable_text_uses_three_theme_font_sizes(self):
        """All QML text sizes use the three semantic typography tokens."""
        theme_source = (self.QML_ROOT / "Theme.qml").read_text(encoding="utf-8")
        expected_sizes = {
            "smallTextSize": 12,
            "bodyTextSize": 14,
            "headingTextSize": 18,
        }
        for token, size in expected_sizes.items():
            self.assertIn(f"readonly property int {token}: {size}", theme_source)

        allowed_tokens = {
            f"theme.{token}" for token in expected_sizes
        } | {
            "theme.checkIconGlyphSize",
            "theme.smallIconGlyphSize",
            "theme.iconGlyphSize",
        }
        for qml_path in self.QML_ROOT.glob("*.qml"):
            source = qml_path.read_text(encoding="utf-8")
            assignments = re.findall(r"font\.pixelSize:\s*([^\s;}]+)", source)
            self.assertTrue(
                set(assignments).issubset(allowed_tokens),
                f"Unexpected font size in {qml_path.name}: {assignments}",
            )

    def test_geist_fonts_and_license_are_bundled(self):
        """Bundled typography assets register both named theme families."""
        license_path = GEIST_FONT_ROOT / "OFL.txt"
        self.assertEqual((GEIST_FONT, GEIST_MONO_FONT), BUNDLED_FONTS)
        self.assertTrue(GEIST_FONT.is_file())
        self.assertTrue(GEIST_MONO_FONT.is_file())
        self.assertIn("SIL OPEN FONT LICENSE", license_path.read_text(encoding="utf-8"))

        _load_fonts()

        families = set(QFontDatabase.families())
        self.assertIn("Geist", families)
        self.assertIn("Geist Mono", families)

    def test_table_inspection_highlight_differs_from_selection(self):
        """Clicked inspection rows use a highlight distinct from selected rows."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2"),
            DeviceRecord(identity="B", ip="192.168.1.3"),
        ])
        self.controller.inspectDevice("A")
        self.assertEqual("A", self.controller.inspectedIdentity)

        source = (self.QML_ROOT / "MainScreen.qml").read_text(encoding="utf-8")
        table_block = source[
            source.index("TableView {"):
            source.index("GridView {")
        ]
        self.assertIn('selected ? "#12304d"', table_block)
        self.assertIn('identity === fleetController.inspectedIdentity ? "#0f253a"', table_block)

    def test_table_shift_click_selects_the_range_in_display_order(self):
        """Exercise row and checkbox clicks on a sorted and filtered table."""
        self._enter_main_screen()
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity=identity, activation_key=identity,
                ip=f"192.168.1.{host}", hostname=hostname,
            )
            for identity, host, hostname in (
                ("B", 11, "fleet-b"), ("A", 2, "fleet-a"), ("E", 20, "fleet-e"),
                ("D", 3, "hidden"), ("C", 5, "fleet-c"),
            )
        ])
        self.controller.setSearchText("fleet-")
        self.controller.sortByColumn(2, True)
        QTest.qWait(100)

        table = self.root.findChild(QQuickItem, "fleetTable")
        cells = {
            (item.property("identity"), item.property("column")): item
            for item in table.property("contentItem").childItems()
            if item.property("identity") is not None
        }
        checkboxes = {
            identity: next(child for child in cell.childItems() if child.property("checkable"))
            for (identity, column), cell in cells.items()
            if column == 0
        }

        self._click_item(checkboxes["E"])
        self._click_item(cells["B", 1])
        self.assertEqual(1, self.controller.selectedCount)
        self.assertEqual("B", self.controller.inspectedIdentity)

        self._click_item(checkboxes["A"], Qt.ShiftModifier)
        self.assertEqual("A", self.controller.inspectedIdentity)
        self.assertEqual(4, self.controller.selectedCount)
        self.assertFalse(self.controller.source_model.record_by_identity("D").selected)
        for identity in ("A", "B", "C", "E"):
            self.assertTrue(checkboxes[identity].property("checked"))
            self.assertEqual("#12304d", self._color_name(cells[identity, 1].property("color")))

        self._click_item(checkboxes["C"])
        self.assertFalse(checkboxes["C"].property("checked"))
        self._click_item(cells["B", 1], Qt.ShiftModifier)
        self.assertTrue(checkboxes["C"].property("checked"))
        self.assertEqual(4, self.controller.selectedCount)

    def test_settings_view_uses_editable_table_rows(self):
        """Settings render as parameter/value rows with editable value cells."""
        self._enter_main_screen()
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="KEY",
                ip="192.168.1.42",
                activation_key="KEY",
                settings={"wifi_chan": 6, "wifi_enabled": True},
            )
        ])
        self.controller.inspectDevice("KEY")
        self.app.processEvents()

        self.assertIsNotNone(self.root.findChild(QQuickItem, "settingsTable"))

        source = (self.QML_ROOT / "Config.qml").read_text(encoding="utf-8")
        self.assertIn('text: "PARAMETER"', source)
        self.assertIn('text: "VALUE"', source)
        self.assertIn("objectName: \"settingsTable\"", source)
        self.assertIn("fleetController.setSettingValue(modelData.key", source)
        self.assertIn("echoMode: TextInput.Normal", source)
        self.assertNotIn("TextInput.Password", source)
        self.assertNotIn("id: settingsList", source)

    def test_mixed_boolean_setting_shows_a_neutral_choice(self):
        """Mixed booleans do not default to enabled or disabled in the editor."""
        self._enter_main_screen()
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="192.168.1.2",
                activation_key="A",
                settings={"wifi_enabled": True},
            ),
            DeviceRecord(
                identity="B",
                ip="192.168.1.3",
                activation_key="B",
                settings={"wifi_enabled": False},
            ),
        ])
        self.controller.toggleSelection("A")
        self.controller.toggleSelection("B")
        self.app.processEvents()

        settings_table = self.root.findChild(QQuickItem, "settingsTable")

        def descendants(item):
            for child in item.childItems():
                yield child
                yield from descendants(child)

        editor = next(
            (
                item
                for item in descendants(settings_table)
                if item.objectName() == "mixedBooleanSettingsEditor"
            ),
            None,
        )

        self.assertIsNotNone(editor)
        self.assertEqual(0, editor.property("currentIndex"))
        self.assertEqual("Mixed values", editor.property("displayText"))

    def test_settings_empty_state_is_centered_in_the_tab(self):
        """The placeholder is centered while Settings actions remain at the bottom."""
        self._enter_main_screen()
        empty_state = self.root.findChild(QQuickItem, "settingsEmptyState")
        apply_button = self.root.findChild(QQuickItem, "configApplySettingsButton")
        config_panel = self.root.findChild(QQuickItem, "configPanel")
        self.assertIsNotNone(empty_state)
        self.assertIsNotNone(apply_button)
        self.assertTrue(empty_state.isVisible())

        parent = empty_state.parentItem()
        self.assertAlmostEqual(
            parent.width() / 2,
            empty_state.x() + empty_state.width() / 2,
            delta=1,
        )
        self.assertAlmostEqual(
            parent.height() / 2,
            empty_state.y() + empty_state.height() / 2,
            delta=1,
        )
        apply_bottom = apply_button.mapToItem(
            config_panel,
            QPointF(0, apply_button.height()),
        ).y()
        self.assertAlmostEqual(config_panel.height() - 12, apply_bottom, delta=1)

    def test_metrics_are_grouped_formatted_and_forward_compatible(self):
        """The inspector exposes curated cards plus an unknown-field fallback."""
        record = DeviceRecord(
            identity="KEY",
            ip="192.168.1.42",
            hostname="dlse-c5",
            activation_key="KEY",
            activation_status="EVALUATION",
            firmware_version="1.0.0-(BETA7) DroneShow Edition",
            chip="ESP32C5",
            dronebridge_version="28",
            mac="D0:CF:13:E3:6D:F4",
            sources={"REST"},
            system_info={
                "idf_version": "v5.5.4",
                "major_version": 1,
                "minor_version": 0,
                "patch_version": 0,
                "maturity_version": "(BETA7) DroneShow Edition",
                "license_type": "EVALUATION",
                "expiration_date": "2026-10-09 20:39:26",
                "activation_key": "KEY",
                "esp_chip_model": 23,
                "has_rf_switch": 1,
                "serial_via_JTAG": 0,
                "future_system_value": "supported",
            },
            stats={
                "read_bytes": 1048576,
                "serial_bytes_sent": 2048,
                "serial_mav_msgs_received": 99,
                "serial_mav_msgs_lost": 1,
                "tcp_connected": 0,
                "udp_connected": 1,
                "udp_clients": ["192.168.1.231:14550"],
                "esp_rssi": -72,
                "fc_pw_state": -1,
                "fc_armed_state": -2,
                "fc_sysid": -1,
                "battery_voltage": 65535,
                "battery_current": 0,
                "cpu_load": 409,
                "future_runtime_value": [1, 2],
            },
            stats_rates={"read_bytes": 1024.0, "serial_bytes_sent": 512.0},
        )
        self.controller.source_model.upsert_many([record])
        self.controller.inspectDevice("KEY")

        groups = self.controller.metrics
        self.assertEqual(
            [
                "connection",
                "serial",
                "flight_controller",
                "health",
                "firmware",
                "license",
                "other",
            ],
            [group["id"] for group in groups],
        )
        items = {
            item["key"]: item
            for group in groups
            for item in group["items"]
        }
        self.assertEqual("1.00 MiB", items["read_bytes"]["value"])
        self.assertEqual("1.00 KiB/s", items["read_rate"]["value"])
        self.assertEqual("1 (1.00%)", items["serial_mav_msgs_lost"]["value"])
        self.assertEqual("4.09%", items["cpu_load"]["value"])
        self.assertEqual(
            "1.0.0 (BETA7) DroneShow Edition",
            items["firmware"]["value"],
        )
        self.assertEqual("ESP32-C5", items["esp_chip_model"]["value"])
        self.assertEqual("Unavailable", items["battery_voltage"]["value"])
        self.assertEqual("Disabled", items["fc_pw_state"]["value"])
        self.assertEqual("Not received", items["fc_armed_state"]["value"])
        self.assertEqual("Not received", items["fc_sysid"]["value"])
        self.assertEqual("supported", items["system.future_system_value"]["value"])
        self.assertEqual("[1, 2]", items["runtime.future_runtime_value"]["value"])

    def test_metrics_qml_uses_scrollable_grouped_cards(self):
        """The Metrics tab renders grouped cards rather than the flat list."""
        self._enter_main_screen()
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="KEY",
                ip="192.168.1.42",
                activation_key="KEY",
                stats={"read_bytes": 0, "serial_bytes_sent": 0},
            )
        ])
        self.controller.inspectDevice("KEY")
        tabs = self.root.findChild(QQuickItem, "configTabs")
        tabs.setProperty("currentIndex", 2)
        self.controller.inspectorChanged.emit()
        self.app.processEvents()

        self.assertIsNotNone(self.root.findChild(QQuickItem, "metricsScroll"))
        metrics_scroll = self.root.findChild(QQuickItem, "metricsScroll")
        inspector = self.root.findChild(QQuickItem, "inspectorShell")
        cards = self.root.findChild(QQuickItem, "metricsCards")
        groups_repeater = self.root.findChild(object, "metricsGroups")
        self.assertEqual(2, tabs.property("currentIndex"))
        self.assertTrue(metrics_scroll.isVisible())
        self.assertEqual(6, groups_repeater.property("count"))
        for width in (MIN_INSPECTOR_WIDTH, DEFAULT_INSPECTOR_WIDTH, MAX_INSPECTOR_WIDTH):
            self.controller.setInspectorWidth(width)
            self.app.processEvents()
            self.assertEqual(width, round(inspector.width()))
            self.assertGreater(cards.width(), 0)
            self.assertLessEqual(cards.width(), inspector.width())

        source = (self.QML_ROOT / "Config.qml").read_text(encoding="utf-8")
        self.assertIn("model: metricCard.modelData.items", source)
        self.assertIn("Layout.columnSpan: modelData.wide ? 2 : 1", source)
        self.assertIn("function statusColor(tone)", source)
        metric_delegate = source[
            source.index("id: metricItem"):
            source.index("function statusColor(tone)")
        ]
        self.assertIn("delegate: Item", source)
        self.assertNotIn("border.", metric_delegate)
        self.assertNotIn("statusBackground", source)
        self.assertNotIn("modelData.group + \" / \" + modelData.key", source)

    def test_license_server_poll_interval_and_overlap_guard(self):
        """License checks run every 30 seconds and cannot overlap."""
        self.assertEqual(30_000, self.controller.license_timer.interval())
        self.controller.pool.start = Mock()
        self.controller.checkLicenseServer()
        self.controller.checkLicenseServer()
        self.controller.pool.start.assert_called_once()

    def test_license_server_check_recovers_after_offline_result(self):
        """Both screens receive the next successful check after an offline result."""
        self.controller.pool.start = Mock()
        self.controller.checkLicenseServer()
        worker = self.controller.pool.start.call_args.args[0]
        worker.signals.finished.emit(False)
        self.assertEqual("offline", self.controller.licenseStatus)
        self.controller.checkLicenseServer()
        worker = self.controller.pool.start.call_args.args[0]
        worker.signals.finished.emit(True)
        self.assertEqual("online", self.controller.licenseStatus)

    def test_stats_poll_interval_and_overlap_guard(self):
        """Stats rounds target two seconds and cannot overlap."""
        self.assertEqual(2_000, self.controller.stats_timer.interval())
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2"),
            DeviceRecord(identity="B", ip="192.168.1.3"),
        ])
        self.controller.pool.start = Mock()

        self.controller.startStatsPolling()
        self.controller.startStatsPolling()

        self.controller.pool.start.assert_called_once()
        worker = self.controller.pool.start.call_args.args[0]
        self.assertEqual(2, len(worker.records))
        self.assertEqual(1.0, worker.timeout)
        self.assertEqual(20, worker.workers)

    def test_stats_settings_are_independent_and_persisted(self):
        """Stats cadence and load controls persist separately from discovery."""
        self.controller.pool.start = Mock()

        saved = self.controller.saveScanSettings(
            "192.168.1.0/24",
            True,
            True,
            14555,
            14550,
            7,
            2.5,
            12,
            True,
            9,
            0.7,
            6,
            5,
        )

        self.assertTrue(saved)
        values = self.controller.scanSettings
        self.assertEqual(7, values["interval"])
        self.assertEqual(2.5, values["http_timeout"])
        self.assertEqual(12, values["workers"])
        self.assertEqual(9, values["stats_interval"])
        self.assertEqual(0.7, values["stats_timeout"])
        self.assertEqual(6, values["stats_workers"])
        self.assertEqual(5, values["stats_failure_threshold"])

    def test_stats_settings_are_bounded(self):
        """Stats values are clamped to documented safe ranges."""
        self.controller.pool.start = Mock()

        self.controller.saveScanSettings(
            "192.168.1.0/24",
            True,
            True,
            14555,
            14550,
            5,
            1.0,
            20,
            True,
            0,
            99.0,
            500,
            99,
        )

        values = self.controller.scanSettings
        self.assertEqual(1, values["stats_interval"])
        self.assertEqual(30.0, values["stats_timeout"])
        self.assertEqual(64, values["stats_workers"])
        self.assertEqual(20, values["stats_failure_threshold"])

    def test_unifi_settings_persist_and_start_a_connection_check(self):
        """Gateway, token, site, and TLS choices are persisted as UI settings."""
        self.controller.pool.start = Mock()

        saved = self.controller.saveScanSettings(
            "192.168.1.0/24",
            True,
            True,
            14555,
            14550,
            5,
            1.0,
            20,
            True,
            2,
            1.0,
            20,
            3,
            True,
            "192.168.1.1",
            "test-token",
            "default",
            False,
        )

        self.assertTrue(saved)
        values = self.controller.scanSettings
        self.assertTrue(values["unifi_enabled"])
        self.assertEqual("https://192.168.1.1", values["unifi_gateway_url"])
        self.assertEqual("test-token", values["unifi_api_token"])
        self.assertEqual("default", values["unifi_site"])
        self.assertFalse(values["unifi_verify_tls"])
        self.assertEqual("CHECKING", self.controller.unifiStatus)
        worker = self.controller.pool.start.call_args.args[0]
        self.assertIs(worker, self.controller._unifi_worker)
        self.assertEqual("192.168.1.1", worker.host)
        self.assertEqual(443, worker.port)
        self.assertEqual("test-token", worker.api_token)

    def test_unifi_gateway_url_validation_accepts_origin_only(self):
        """UniFi URLs normalize HTTPS defaults and reject paths or credentials."""
        self.assertEqual(
            ("https://192.168.1.1", "192.168.1.1", 443),
            _parse_unifi_gateway_url("192.168.1.1"),
        )
        self.assertEqual(
            ("https://gateway.local:8443", "gateway.local", 8443),
            _parse_unifi_gateway_url("https://gateway.local:8443/"),
        )
        with self.assertRaises(ValueError):
            _parse_unifi_gateway_url("http://192.168.1.1")
        with self.assertRaises(ValueError):
            _parse_unifi_gateway_url("https://user:secret@192.168.1.1/path")

    def test_disabling_stats_polling_preserves_device_state(self):
        """Disabling polling cancels work without clearing cached health or stats."""
        record = DeviceRecord(
            identity="A",
            ip="192.168.1.2",
            activation_key="A",
            stats={"esp_rssi": -51},
        )
        self.controller.source_model.upsert_many([record])
        self.controller.pool.start = Mock()
        self.controller.startStatsPolling()
        worker = self.controller.pool.start.call_args.args[0]

        self.controller.saveScanSettings(
            "192.168.1.0/24",
            True,
            True,
            14555,
            14550,
            5,
            1.0,
            20,
            False,
            2,
            1.0,
            20,
            3,
        )

        retained = self.controller.source_model.record_by_identity("A")
        self.assertTrue(worker.cancel_event.is_set())
        self.assertEqual("DISABLED", self.controller.statsPollingStatus)
        self.assertTrue(retained.online)
        self.assertEqual({"esp_rssi": -51}, retained.stats)

    def test_reenabling_stats_polling_starts_immediately(self):
        """Changing stats polling from disabled to enabled starts one round."""
        self._test_settings.setValue("scan/stats_enabled", False)
        self.controller.pool.start = Mock()
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2"),
        ])

        self.controller.saveScanSettings(
            "192.168.1.0/24",
            True,
            True,
            14555,
            14550,
            5,
            1.0,
            20,
            True,
            2,
            1.0,
            20,
            3,
        )

        self.controller.pool.start.assert_called_once()
        self.assertEqual("POLLING", self.controller.statsPollingStatus)

    def test_late_stats_results_are_ignored_after_disable(self):
        """Results from a cancelled generation cannot mutate retained devices."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="192.168.1.2",
                activation_key="A",
            ),
        ])
        generation = self.controller._fleet_generation
        self.controller.pool.start = Mock()
        self.controller.startStatsPolling()

        self.controller.saveScanSettings(
            "192.168.1.0/24",
            True,
            True,
            14555,
            14550,
            5,
            1.0,
            20,
            False,
            2,
            1.0,
            20,
            1,
        )
        self.controller._stats_progress(
            {
                "identity": "A",
                "success": False,
                "error": "late failure",
            },
            generation,
        )

        record = self.controller.source_model.record_by_identity("A")
        self.assertTrue(record.online)
        self.assertEqual(0, record.consecutive_stats_failures)

    def test_clear_fleet_cancels_queued_stats_polling(self):
        """Clearing retained devices cancels the active polling round."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2"),
        ])
        self.controller.pool.start = Mock()
        self.controller.startStatsPolling()
        worker = self.controller.pool.start.call_args.args[0]

        self.controller.clearFleet()

        self.assertTrue(worker.cancel_event.is_set())
        self.assertEqual(0, self.controller.source_model.rowCount())

    def test_stats_updates_do_not_notify_unchanged_web_url(self):
        """Runtime stats refresh the inspector without reloading its web page."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="192.168.1.2",
                activation_key="A",
            ),
        ])
        web_url_changes = []
        inspector_changes = []
        self.controller.webUrlChanged.connect(lambda: web_url_changes.append(True))
        self.controller.inspectorChanged.connect(lambda: inspector_changes.append(True))
        self.controller.inspectDevice("A")
        self.assertEqual("http://192.168.1.2", self.controller.webUrl)
        web_url_changes.clear()
        inspector_changes.clear()

        self.controller.source_model.apply_stats_result(
            "A",
            True,
            {"esp_rssi": -51},
        )

        self.assertEqual([], web_url_changes)
        self.assertTrue(inspector_changes)
        self.assertEqual("http://192.168.1.2", self.controller.webUrl)

    def test_web_url_notifies_when_selected_device_goes_offline(self):
        """The web panel unloads only after health changes its effective URL."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="192.168.1.2",
                activation_key="A",
            ),
        ])
        self.controller.inspectDevice("A")
        web_url_changes = []
        self.controller.webUrlChanged.connect(lambda: web_url_changes.append(True))

        for _ in range(3):
            self.controller.source_model.apply_stats_result(
                "A",
                False,
                error="offline",
            )

        self.assertEqual([True], web_url_changes)
        self.assertEqual("", self.controller.webUrl)

    @patch("ui.controller.monotonic")
    def test_stats_round_cadence_is_scheduled_from_round_start(self, monotonic):
        """Long rounds restart immediately while short rounds wait to two seconds."""
        self._test_settings.setValue("scan/stats_interval", 2)
        self.controller._stats_round_started_at = 10.0
        monotonic.return_value = 11.0
        self.controller._schedule_next_stats_round()
        self.assertEqual(1_000, self.controller.stats_timer.interval())

        monotonic.return_value = 13.0
        self.controller._schedule_next_stats_round()
        self.assertEqual(0, self.controller.stats_timer.interval())
        self.controller.stats_timer.stop()

    def test_footer_exposes_independent_scan_indicators(self):
        """The footer contains separate activity, stats, and UniFi states."""
        self._enter_main_screen()
        activity = self.root.findChild(QQuickItem, "activityFooterStatus")
        stats = self.root.findChild(QQuickItem, "statsPollingFooterStatus")
        unifi = self.root.findChild(QQuickItem, "unifiFooterStatus")

        self.assertIsNotNone(activity)
        self.assertIsNotNone(stats)
        self.assertIsNotNone(unifi)
        self.assertIn("IDLE", activity.property("text"))
        self.assertIn("WAITING", stats.property("text"))
        self.assertIn("DISABLED", unifi.property("text"))

    def test_discovery_and_stats_status_transitions_are_independent(self):
        """Starting discovery does not overwrite the stats polling indicator."""
        self.controller.pool.start = Mock()
        self.assertEqual("STOPPED", self.controller.discoveryStatus)
        self.assertEqual("WAITING", self.controller.statsPollingStatus)

        self.controller.toggleScanning()

        self.assertEqual("SCANNING", self.controller.discoveryStatus)
        self.assertEqual("WAITING", self.controller.statsPollingStatus)

    def test_discovery_continues_when_stats_polling_is_disabled(self):
        """Disabling stats does not disable or block device discovery."""
        self.controller.pool.start = Mock()
        self.controller.saveScanSettings(
            "192.168.1.0/24",
            True,
            True,
            14555,
            14550,
            5,
            1.0,
            20,
            False,
            2,
            1.0,
            20,
            3,
        )
        self.controller.pool.start.reset_mock()

        self.controller.toggleScanning()

        self.controller.pool.start.assert_called_once()
        self.assertEqual("SCANNING", self.controller.discoveryStatus)
        self.assertEqual("DISABLED", self.controller.statsPollingStatus)

    def test_device_stats_failure_does_not_set_global_polling_error(self):
        """Ordinary unreachable devices remain device-level failures."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2"),
        ])
        generation = self.controller._fleet_generation

        self.controller._stats_progress(
            {
                "identity": "192.168.1.2",
                "ip": "192.168.1.2",
                "success": False,
                "error": "offline",
            },
            generation,
        )

        self.assertEqual("WAITING", self.controller.statsPollingStatus)

    def test_pending_stats_are_batched_and_discarded_after_clear(self):
        """Polling updates notify the inventory once and cannot restore a cleared fleet."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2", activation_key="A"),
            DeviceRecord(identity="B", ip="192.168.1.3", activation_key="B"),
        ])
        changes = []
        self.controller.source_model.inventoryChanged.connect(lambda: changes.append(True))
        generation = self.controller._fleet_generation
        for identity in ("A", "B"):
            self.controller._stats_progress({
                "identity": identity, "success": True, "stats": {"esp_rssi": -63},
            }, generation)
        self.assertEqual([], changes)
        self.controller._flush_stats()
        self.assertEqual(1, len(changes))
        self.assertEqual("-63", self.controller.source_model.record_by_identity("B").rssi)
        self.controller._stats_progress({"identity": "A", "success": False}, generation)
        self.controller.clearFleet()
        self.controller._flush_stats()
        self.assertEqual(0, self.controller.source_model.rowCount())

    def test_worker_failures_set_only_the_matching_footer_error(self):
        """Discovery and stats worker failures update independent indicators."""
        self.controller._scan_failed("discovery failed")
        self.assertEqual("ERROR", self.controller.discoveryStatus)
        self.assertEqual("WAITING", self.controller.statsPollingStatus)

        self.controller._stats_failed(
            "polling failed",
            self.controller._fleet_generation,
        )
        self.assertEqual("ERROR", self.controller.discoveryStatus)
        self.assertEqual("ERROR", self.controller.statsPollingStatus)

    def test_offline_footer_count_tracks_device_health_and_ignores_filter(self):
        """The offline count follows polling health for all retained devices."""
        self._enter_main_screen()
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2", activation_key="A"),
            DeviceRecord(identity="B", ip="192.168.1.3", activation_key="B"),
        ])
        self.controller.setSearchText("192.168.1.2")
        self.app.processEvents()
        footer = self.root.findChild(QQuickItem, "offlineFooterStatus")
        self.assertEqual(0, self.controller.offlineCount)
        self.assertIn("0</font>", footer.property("text"))
        for _ in range(3):
            self.controller.source_model.apply_stats_result("B", False)
        self.app.processEvents()
        self.assertEqual(1, self.controller.offlineCount)
        self.assertIn("1</font>", footer.property("text"))
        self.controller.source_model.apply_stats_result("B", True, {})
        self.app.processEvents()
        self.assertEqual(0, self.controller.offlineCount)
        self.assertIn("0</font>", footer.property("text"))

    def test_footer_indicators_fit_minimum_window_width(self):
        """All status indicators remain within the 1180-pixel minimum window."""
        self._enter_main_screen()
        self.root.setWidth(1180)
        self.app.processEvents()
        license_status = self.root.findChild(QQuickItem, "licenseServerFooterStatus")
        right_edge = license_status.mapToScene(
            QPointF(license_status.width(), 0)
        ).x()

        self.assertLessEqual(right_edge, self.root.width())

    def test_footer_groups_stay_at_opposite_edges(self):
        """Extra width separates the left fleet indicators from right service indicators."""
        self._enter_main_screen()
        self.root.setWidth(2200)
        QTest.qWait(50)
        left = self.root.findChild(QQuickItem, "statsPollingFooterStatus")
        right = self.root.findChild(QQuickItem, "unifiFooterStatus")
        last = self.root.findChild(QQuickItem, "licenseServerFooterStatus")
        left_edge = left.mapToScene(QPointF(left.width(), 0)).x()
        right_edge = right.mapToScene(QPointF(0, 0)).x()
        last_edge = last.mapToScene(QPointF(last.width(), 0)).x()
        self.assertGreater(right_edge - left_edge, 100)
        self.assertAlmostEqual(self.root.width() - 16, last_edge, delta=2)

    def test_unifi_counter_deltas_become_live_throughput(self):
        """Consecutive cumulative UniFi byte samples are exposed as a rate."""
        first = [{
            "mac": "aa:bb:cc:dd:ee:ff",
            "ip": "192.168.1.20",
            "rssi": -60,
            "rx_bytes": 1_000_000,
            "tx_bytes": 2_000_000,
        }]
        second = [{**first[0], "rx_bytes": 1_125_000, "tx_bytes": 2_025_000}]
        with patch("ui.controller.monotonic", side_effect=[100.0, 105.0]):
            self.assertIsNone(self.controller._decorate_unifi_clients(first)[0].get("rx_bytes_rate"))
            decorated = self.controller._decorate_unifi_clients(second)[0]
        self.assertEqual(25_000, decorated["rx_bytes_rate"])
        self.assertEqual(5_000, decorated["tx_bytes_rate"])

    def test_default_columns_match_requirements(self):
        """The required fields are the default table projection."""
        self.assertEqual(
            list(DeviceTableModel.DEFAULT_COLUMN_KEYS),
            self.controller.source_model.visible_column_keys(),
        )
        self.assertIn("operation", DeviceTableModel.DEFAULT_COLUMN_KEYS)
        self.assertNotIn("operation_progress", DeviceTableModel.DEFAULT_COLUMN_KEYS)
        self.assertEqual(
            len(DeviceTableModel.DEFAULT_COLUMN_KEYS) + 1,
            self.controller.source_model.columnCount(),
        )

    def test_legacy_progress_column_migrates_to_operation(self):
        """Saved progress-only layouts retain the combined column on restore."""
        self._test_settings.setValue("columns/visible", "hostname,operation_progress")
        self.controller._restore_columns()
        self.assertEqual(
            ["hostname", "operation"], self.controller.source_model.visible_column_keys()
        )
        self.assertEqual("hostname,operation", self._test_settings.value("columns/visible"))

    def test_sys_id_mismatch_uses_critical_status_badges(self):
        """Known FC/DLSE SYS ID mismatches highlight exactly the two ID cells."""
        screen = (self.QML_ROOT / "MainScreen.qml").read_text(encoding="utf-8")
        badge = (self.QML_ROOT / "StatusBadge.qml").read_text(encoding="utf-8")

        self.assertIn("required property bool fcSysIdMismatch", screen)
        self.assertIn('columnKey === "mavlink_sys_id"', screen)
        self.assertIn('columnKey === "fc_sys_id"', screen)
        self.assertIn("critical: fcSysIdMismatch", screen)
        self.assertIn("property bool critical: false", badge)
        self.assertIn('return "#52141e"', badge)

    def test_saved_column_layout_adds_fc_sys_id_only_once(self):
        """Existing layouts receive the new default column without overriding a later hide."""
        self._test_settings.setValue(
            "columns/visible",
            "hostname,ip,mavlink_sys_id,wifi_ssid",
        )
        self._test_settings.remove("columns/fc_sys_id_default_added")
        self._test_settings.remove("columns/ap_rssi_default_added")
        self._test_settings.remove("columns/ap_metrics_default_added")
        self._test_settings.remove("columns/ap_channel_band_default_added")
        with (
            patch("ui.controller.QSettings", return_value=self._test_settings),
            patch("ui.controller.QTimer.singleShot"),
        ):
            migrated = FleetController()
        migrated.license_timer.stop()
        migrated.scan_timer.stop()
        migrated.stats_timer.stop()
        migrated.unifi_timer.stop()

        self.assertEqual(
            [
                "hostname",
                "ip",
                "mavlink_sys_id",
                "fc_sys_id",
                "wifi_ssid",
                "ap_rssi",
                "ap_channel",
                "ap_band",
                "ap_wifi_standard",
                "ap_live_throughput",
                "ap_rx_rate",
                "ap_tx_rate",
            ],
            migrated.source_model.visible_column_keys(),
        )

        migrated.setColumnVisible("fc_sys_id", False)
        with (
            patch("ui.controller.QSettings", return_value=self._test_settings),
            patch("ui.controller.QTimer.singleShot"),
        ):
            restored = FleetController()
        restored.license_timer.stop()
        restored.scan_timer.stop()
        restored.stats_timer.stop()
        restored.unifi_timer.stop()

        self.assertNotIn("fc_sys_id", restored.source_model.visible_column_keys())

    def test_column_order_can_be_moved_and_persisted(self):
        """The column dialog can reorder visible data columns across sessions."""
        self.controller.moveColumn("rssi", -10)

        self.assertEqual(
            [
                "rssi",
                *[
                    key
                    for key in DeviceTableModel.DEFAULT_COLUMN_KEYS
                    if key != "rssi"
                ],
            ],
            self.controller.source_model.visible_column_keys(),
        )
        self.assertEqual(
            "rssi,hostname,ip,activation_status,firmware_version,"
            "chip,dronebridge_version,mavlink_sys_id,fc_sys_id,wifi_ssid,wifi_channel,"
            "ap_rssi,ap_channel,ap_band,ap_wifi_standard,ap_live_throughput,"
            "ap_rx_rate,ap_tx_rate,dlse_mode,operation",
            self._test_settings.value("columns/visible"),
        )
        columns = self.controller.columns
        self.assertEqual("rssi", columns[0]["key"])
        self.assertFalse(columns[0]["canMoveUp"])
        self.assertTrue(columns[0]["canMoveDown"])

    def test_column_order_can_be_set_absolutely(self):
        """Drag/drop column ordering can persist the final visible key order."""
        self.controller.setColumnOrder([
            "rssi",
            "ip",
            "ip",
            "unknown",
            "hostname",
        ])

        self.assertEqual(
            [
                "rssi",
                "ip",
                "hostname",
                "activation_status",
                "firmware_version",
                "chip",
                "dronebridge_version",
                "mavlink_sys_id",
                "fc_sys_id",
                "wifi_ssid",
                "wifi_channel",
                "ap_rssi",
                "ap_channel",
                "ap_band",
                "ap_wifi_standard",
                "ap_live_throughput",
                "ap_rx_rate",
                "ap_tx_rate",
                "dlse_mode",
                "operation",
            ],
            self.controller.source_model.visible_column_keys(),
        )
        self.assertEqual(
            "rssi,ip,hostname,activation_status,firmware_version,"
            "chip,dronebridge_version,mavlink_sys_id,fc_sys_id,wifi_ssid,wifi_channel,"
            "ap_rssi,ap_channel,ap_band,ap_wifi_standard,ap_live_throughput,"
            "ap_rx_rate,ap_tx_rate,dlse_mode,operation",
            self._test_settings.value("columns/visible"),
        )

    def test_column_visibility_preserves_custom_order(self):
        """Newly shown columns are appended instead of resetting prior order."""
        self.controller.moveColumn("rssi", -10)
        self.controller.setColumnVisible("activation_key", True)

        self.assertEqual(
            [
                "rssi",
                *[
                    key
                    for key in DeviceTableModel.DEFAULT_COLUMN_KEYS
                    if key != "rssi"
                ],
                "activation_key",
            ],
            self.controller.source_model.visible_column_keys(),
        )

    def test_column_width_can_be_changed_and_persisted(self):
        """Manual table column widths are stored by stable column key."""
        applied = self.controller.setColumnWidth(2, 188)

        self.assertEqual(188, applied)
        self.assertEqual(188, self.controller.columnWidth(2))
        self.assertEqual(188, int(self._test_settings.value("columns/width/ip")))
        columns = self.controller.columns
        self.assertEqual(
            188,
            next(column["width"] for column in columns if column["key"] == "ip"),
        )

    def test_column_width_follows_key_after_reorder(self):
        """Persisted widths stay with the column key, not the visible index."""
        self.controller.setColumnWidth(2, 188)
        self.controller.moveColumn("ip", 4)
        ip_column = self.controller.source_model.visible_column_keys().index("ip") + 1

        self.assertEqual(188, self.controller.columnWidth(ip_column))

    def test_column_widths_are_bounded_and_resettable(self):
        """Custom widths are clamped and can be reset to defaults."""
        self.assertEqual(MIN_COLUMN_WIDTH, self.controller.setColumnWidth(2, -5))
        self.assertEqual(MAX_COLUMN_WIDTH, self.controller.setColumnWidth(2, 9999))

        self.assertEqual(112, self.controller.resetColumnWidth(2))
        self.assertIsNone(self._test_settings.value("columns/width/ip"))

        self.controller.setColumnWidth(2, 188)
        self.controller.setColumnWidth(3, 190)
        self.controller.resetColumnWidths()
        self.assertIsNone(self._test_settings.value("columns/width/ip"))
        self.assertIsNone(self._test_settings.value("columns/width/activation_status"))

    def test_columns_dialog_exposes_drag_reorder_controls(self):
        """Configure Columns includes drag/drop column ordering controls."""
        source = (self.QML_ROOT / "FleetDialogs.qml").read_text(encoding="utf-8")

        self.assertIn("ListModel {", source)
        self.assertIn("id: columnOrderModel", source)
        self.assertIn("function updateDraggedColumnTarget(targetIndex)", source)
        self.assertIn("function finishDraggedColumn()", source)
        self.assertIn("columnOrderModel.move", source)
        self.assertIn("onPositionChanged:", source)
        self.assertIn("columnList.indexAt(center.x, center.y)", source)
        self.assertIn("property real dragContentY", source)
        self.assertIn("Timer {", source)
        self.assertIn("running: columnList.dragStartIndex >= 0", source)
        self.assertIn("viewportY < margin && columnList.contentY > 0", source)
        self.assertIn("enabled: columnOrderModel.count > 1", source)
        self.assertIn("Drag.active: dragHandle.drag.active", source)
        self.assertIn("fleetController.setColumnOrder(keys)", source)
        self.assertNotIn("id: moveColumnUp", source)
        self.assertNotIn("id: moveColumnDown", source)
        self.assertIn("fleetController.resetColumnWidths()", source)

        modal_source = (self.QML_ROOT / "ModalDialog.qml").read_text(encoding="utf-8")
        self.assertIn("function centerInParent()", modal_source)
        self.assertIn("onOpened: centerTimer.restart()", modal_source)
        self.assertIn("onHeightChanged:", modal_source)

    def test_table_header_exposes_resize_controls(self):
        """The table header includes a drag handle for manual column widths."""
        source = (self.QML_ROOT / "MainScreen.qml").read_text(encoding="utf-8")
        header_block = source[
            source.index("HorizontalHeaderView {"):
            source.index("TableView {")
        ]

        self.assertIn("id: resizeHandle", header_block)
        self.assertIn("fleetController.setColumnWidth", header_block)
        self.assertIn("fleetController.resetColumnWidth(index)", header_block)
        self.assertIn("Qt.SplitHCursor", header_block)
        self.assertIn("preventStealing: true", header_block)
        self.assertIn("mainScreen.resizingColumn = true", header_block)
        self.assertIn("mainScreen.resizingColumn = false", header_block)
        self.assertIn("resizableColumns: false", header_block)
        self.assertIn(
            "interactive: !mainScreen.resizingColumn && !mainScreen.resizingInspector",
            source,
        )

    def test_inspector_width_can_be_changed_and_persisted(self):
        """The right-side configuration panel width is bounded and stored."""
        self.assertEqual(DEFAULT_INSPECTOR_WIDTH, self.controller.inspectorWidth)

        self.assertEqual(420, self.controller.setInspectorWidth(420))
        self.assertEqual(420, self.controller.inspectorWidth)
        self.assertEqual(420, int(self._test_settings.value("inspector/width")))

        self.assertEqual(MIN_INSPECTOR_WIDTH, self.controller.setInspectorWidth(-1))
        self.assertEqual(MAX_INSPECTOR_WIDTH, self.controller.setInspectorWidth(9999))
        self.assertEqual(DEFAULT_INSPECTOR_WIDTH, self.controller.resetInspectorWidth())
        self.assertIsNone(self._test_settings.value("inspector/width"))

    def test_configuration_panel_exposes_resize_handle(self):
        """The inspector wrapper includes a mouse-driven left-edge resize handle."""
        source = (self.QML_ROOT / "MainScreen.qml").read_text(encoding="utf-8")

        self.assertIn('objectName: "inspectorShell"', source)
        self.assertIn('objectName: "inspectorResizeHandle"', source)
        self.assertIn(
            "Layout.preferredWidth: inspectorExpanded ? fleetController.inspectorWidth : 0",
            source,
        )
        self.assertIn("fleetController.setInspectorWidth", source)
        self.assertIn("fleetController.resetInspectorWidth()", source)
        self.assertIn("mainScreen.resizingInspector = true", source)
        self.assertIn("mainScreen.resizingInspector = false", source)
        self.assertIn("anchors.left: parent.left", source)

    def test_bulk_template_defaults_depend_on_target_scope(self):
        """The five unique fields are excluded only for multi-device application."""
        self.controller._csv_template = {
            key: "value" for key in DEFAULT_BULK_EXCLUSIONS
        }
        self.controller._csv_template["wifi_chan"] = 6
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2"),
            DeviceRecord(identity="B", ip="192.168.1.3"),
        ])

        self.assertEqual(
            DEFAULT_BULK_EXCLUSIONS,
            set(self.controller.defaultCsvExclusions("visible")),
        )
        self.controller.source_model.set_selected("A", True)
        self.assertEqual([], self.controller.defaultCsvExclusions("selected"))

    def test_sys_id_alignment_filters_selected_devices_by_license_status(self):
        """Only selected Evaluation and Activated records enter SYS ID alignment."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="EVAL", ip="192.168.1.2", activation_status="evaluation", selected=True),
            DeviceRecord(identity="ACTIVE", ip="192.168.1.3", activation_status="ACTIVATED", selected=True),
            DeviceRecord(identity="OTHER", ip="192.168.1.4", activation_status="discovered", selected=True),
        ])
        self.controller._launch_sys_id_alignment = Mock()

        self.controller.startSysIdAlignment("ip")

        records, mode = self.controller._launch_sys_id_alignment.call_args.args[:2]
        self.assertEqual(["192.168.1.2", "192.168.1.3"], [record.identity for record in records])
        self.assertEqual("ip", mode)
        self.assertEqual(2, self.controller.eligibleSysIdAlignmentCount)
        self.assertEqual(1, self.controller.ineligibleSysIdAlignmentCount)

    def test_sys_id_alignment_rejects_empty_eligible_selection(self):
        """A selected unlicensed device does not create an alignment operation."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="OTHER", ip="192.168.1.4", activation_status="discovered", selected=True)
        ])
        self.controller._launch_sys_id_alignment = Mock()
        toast = []
        self.controller.toastRequested.connect(lambda level, message: toast.append((level, message)))

        self.controller.startSysIdAlignment("manual")

        self.controller._launch_sys_id_alignment.assert_not_called()
        self.assertEqual("info", toast[-1][0])
        self.assertIn("Evaluation or Activated", toast[-1][1])

    def test_static_ip_assignment_uses_visible_table_order_and_license_filter(self):
        """Static IP targets follow the filtered table order and eligible licenses only."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="B",
                ip="10.0.0.3",
                hostname="B",
                activation_status="ACTIVATED",
                activation_key="B",
                selected=True,
            ),
            DeviceRecord(
                identity="A",
                ip="10.0.0.2",
                hostname="A",
                activation_status="EVALUATION",
                activation_key="A",
                selected=True,
            ),
            DeviceRecord(
                identity="OTHER",
                ip="10.0.0.4",
                hostname="Other",
                activation_status="DISCOVERED",
                activation_key="OTHER",
                selected=True,
            ),
        ])
        self.controller.sortByColumn(1, True)
        self.controller._launch_static_ip_assignment = Mock()

        self.assertTrue(
            self.controller.startStaticIpAssignment(
                "192.168.20.1",
                "255.255.255.0",
                "192.168.20.254",
            )
        )

        records, assignments = self.controller._launch_static_ip_assignment.call_args.args[:2]
        self.assertEqual(["A", "B"], [record.identity for record in records])
        self.assertEqual(
            {"A": "192.168.20.1", "B": "192.168.20.2"},
            assignments,
        )
        self.assertEqual(2, self.controller.eligibleStaticIpCount)
        self.assertEqual(1, self.controller.ineligibleStaticIpCount)
        self.assertEqual(0, self.controller.filteredStaticIpCount)

    def test_static_ip_assignment_excludes_selected_rows_hidden_by_search(self):
        """Selected rows hidden by the search filter are excluded and reported separately."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="VISIBLE",
                ip="10.0.0.2",
                activation_status="ACTIVATED",
                activation_key="VISIBLE",
                selected=True,
            ),
            DeviceRecord(
                identity="HIDDEN",
                ip="10.0.0.3",
                activation_status="EVALUATION",
                activation_key="HIDDEN",
                selected=True,
            ),
        ])
        self.controller.setSearchText("VISIBLE")
        self.controller._launch_static_ip_assignment = Mock()

        self.assertTrue(
            self.controller.startStaticIpAssignment(
                "192.168.20.1",
                "255.255.255.0",
                "192.168.20.254",
            )
        )

        records = self.controller._launch_static_ip_assignment.call_args.args[0]
        self.assertEqual(["VISIBLE"], [record.identity for record in records])
        self.assertEqual(1, self.controller.eligibleStaticIpCount)
        self.assertEqual(1, self.controller.filteredStaticIpCount)

    def test_clear_static_ips_queues_empty_static_network_values(self):
        """Clearing eligible devices sends empty IP, netmask, and gateway values."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="10.0.0.2",
                activation_status="ACTIVATED",
                activation_key="A",
                selected=True,
            )
        ])
        self.controller._launch_static_ip_assignment = Mock()

        self.assertTrue(self.controller.clearStaticIpAssignments())

        records, assignments, netmask, gateway = (
            self.controller._launch_static_ip_assignment.call_args.args[:4]
        )
        self.assertEqual(["A"], [record.identity for record in records])
        self.assertEqual({"A": ""}, assignments)
        self.assertEqual("", netmask)
        self.assertEqual("", gateway)

    def test_static_ip_assignment_rejects_invalid_preflight_without_launching(self):
        """Invalid static network input reports an error before creating a worker."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="10.0.0.2",
                activation_status="ACTIVATED",
                activation_key="A",
                selected=True,
            )
        ])
        self.controller._launch_static_ip_assignment = Mock()
        toast = []
        self.controller.toastRequested.connect(lambda level, message: toast.append((level, message)))

        self.assertFalse(
            self.controller.startStaticIpAssignment(
                "192.168.20.1",
                "255.255.255.0",
                "192.168.21.1",
            )
        )

        self.controller._launch_static_ip_assignment.assert_not_called()
        self.assertEqual("error", toast[-1][0])
        self.assertIn("gateway", toast[-1][1].lower())

    def test_static_ip_success_updates_cached_address_and_reboot_grace(self):
        """An accepted static-IP result updates the table address before reboot polling resumes."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="10.0.0.2",
                activation_key="A",
                activation_status="ACTIVATED",
            )
        ])
        self.controller._active_worker = Mock()
        self.controller._active_operation = "static_ip"
        self.controller._active_targets = {"A"}

        self.controller._operation_finished(
            "static_ip",
            [{
                "identity": "A",
                "target_ip": "192.168.20.1",
                "settings": {
                    "ip_sta": "192.168.20.1",
                    "ip_sta_netmsk": "255.255.255.0",
                    "ip_sta_gw": "192.168.20.254",
                },
                "success": True,
            }],
        )

        record = self.controller.source_model.record_by_identity("A")
        self.assertEqual("192.168.20.1", record.ip)
        self.assertEqual("255.255.255.0", record.settings["ip_sta_netmsk"])
        self.assertIsNotNone(record.offline_grace_until)

    def test_static_ip_clear_success_keeps_current_address_and_caches_empty_settings(self):
        """A clear result retains the current address until DHCP discovery updates it."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="10.0.0.2",
                activation_status="ACTIVATED",
                activation_key="A",
            )
        ])
        self.controller._active_worker = Mock()
        self.controller._active_operation = "static_ip"
        self.controller._active_targets = {"A"}

        self.controller._operation_finished(
            "static_ip",
            [{
                "identity": "A",
                "target_ip": "",
                "settings": {"ip_sta": "", "ip_sta_netmsk": "", "ip_sta_gw": ""},
                "success": True,
            }],
        )

        record = self.controller.source_model.record_by_identity("A")
        self.assertEqual("10.0.0.2", record.ip)
        self.assertEqual("", record.settings["ip_sta"])
        self.assertEqual("", record.settings["ip_sta_netmsk"])
        self.assertEqual("", record.settings["ip_sta_gw"])

    @patch("ui.controller.SystemInfoRefreshWorker")
    def test_ota_and_activation_refresh_only_devices_with_results(self, refresh_worker):
        """OTA and activation refresh workers receive only processed result identities."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="10.0.0.2", activation_key="A"),
            DeviceRecord(identity="B", ip="10.0.0.3", activation_key="B"),
            DeviceRecord(
                identity="SKIPPED",
                ip="10.0.0.4",
                activation_key="SKIPPED",
            ),
        ])
        worker = Mock()
        refresh_worker.return_value = worker

        for kind in ("ota", "activation"):
            self.controller._active_worker = Mock()
            self.controller._active_operation = kind
            self.controller._active_targets = {"A", "B", "SKIPPED"}
            self.controller._operation_finished(
                kind,
                [
                    {"identity": "A", "success": True},
                    {"identity": "B", "success": False, "message": "failed"},
                ],
            )

        self.assertEqual(2, refresh_worker.call_count)
        for call in refresh_worker.call_args_list:
            self.assertEqual(
                ["A", "B"],
                [record.identity for record in call.args[0]],
            )

    def test_starting_ota_stops_active_discovery(self):
        """OTA cancels discovery and discards results arriving after cancellation."""
        self.controller.pool.start = Mock()
        record = DeviceRecord(identity="A", ip="192.168.1.2")
        self.controller.source_model.upsert_many([record])
        self.controller.toggleScanning()
        scan = self.controller.pool.start.call_args.args[0]
        self.controller._launch_ota([record], Path("release"), None, None, 1, "", True)

        self.assertFalse(self.controller.scanning)
        self.assertFalse(self.controller.scan_timer.isActive())
        self.assertTrue(scan.cancel_event.is_set())
        scan.signals.finished.emit([DeviceRecord(identity="late", ip="192.168.1.3")])
        self.assertIsNone(self.controller.source_model.record_by_identity("late"))
        self.assertEqual(2, self.controller.pool.start.call_count)

    def test_ota_release_preparation_stops_active_discovery(self):
        """Release preparation cancels the active scan before resolving a release."""
        self.controller.pool.start = Mock()
        self.controller.source_model.upsert_many([DeviceRecord(identity="A", ip="192.168.1.2")])
        self.controller._ota_release_lookup["release"] = {"id": "release"}
        self.controller.toggleScanning()
        scan = self.controller.pool.start.call_args.args[0]

        self.controller.startOtaFromRelease("release", "", "", 1, "visible")

        self.assertFalse(self.controller.scanning)
        self.assertTrue(scan.cancel_event.is_set())
        self.assertFalse(self.controller.scan_timer.isActive())
        self.assertEqual("ota release", self.controller.activeOperation)

    def test_ota_status_strip_batches_progress_and_retains_cancelled_summary(self):
        """The strip expands, cancels queued targets, and persists until dismissed."""
        self._enter_main_screen()
        self.controller.pool.start = Mock()
        records = [
            DeviceRecord(identity=f"device-{index}", activation_key=f"device-{index}", ip=f"10.0.0.{index + 2}")
            for index in range(4)
        ]
        self.controller.source_model.upsert_many(records)
        self.controller._launch_ota(records, Path("release"), None, None, 1, "", remember=True)
        self.app.processEvents()
        worker = self.controller.pool.start.call_args.args[0]
        strip = self.root.findChild(QQuickItem, "otaStatusStrip")
        details = self.root.findChild(QQuickItem, "otaDeviceDetails")
        self.assertTrue(strip.isVisible())
        self.assertFalse(details.isVisible())
        self._click_item(self.root.findChild(QQuickItem, "otaDetailsButton"))
        self.assertTrue(details.isVisible())
        self.assertEqual(4, details.property("count"))

        with patch.object(self.controller.source_model, "update_operations",
                          wraps=self.controller.source_model.update_operations) as update_rows:
            for percent in range(50):
                worker.signals.progress.emit({
                    "identity": "device-0", "status": "uploading_www", "percent": percent,
                })
            worker.signals.progress.emit({"identity": "device-1", "status": "skipped version"})
            update_rows.assert_not_called()
            QTest.qWait(140)
            update_rows.assert_called_once_with({
                "device-0": ("uploading_www", 49), "device-1": ("skipped version", 0),
            })

        summary = self.root.findChild(QQuickItem, "otaBatchSummary")
        self.assertIn("1 active", summary.property("text"))
        self.assertIn("2 queued", summary.property("text"))
        cancel = self.root.findChild(QQuickItem, "otaCancelQueuedButton")
        self._click_item(cancel)
        self.assertTrue(worker.cancel_event.is_set())
        self.assertFalse(cancel.property("enabled"))

        worker.signals.finished.emit([{
            "identity": "device-0", "status": "complete", "success": True,
        }])
        self.app.processEvents()
        self.assertFalse(self.controller.ota_update_timer.isActive())
        self.assertIn("4 of 4 processed", summary.property("text"))
        self.assertIn("1 accepted", summary.property("text"))
        self.assertIn("1 skipped", summary.property("text"))
        self.assertIn("2 cancelled", summary.property("text"))
        self.assertTrue(details.isVisible())
        self.assertEqual("cancelled", self.controller.source_model.record_by_identity("device-2").operation)

        self._click_item(self.root.findChild(QQuickItem, "otaDismissButton"))
        self.assertFalse(strip.isVisible())
        self.assertFalse(details.isVisible())

    def test_ota_failed_details_sort_first_and_retry_only_failed_targets(self):
        """Final failure detail is sanitized and its retry preserves the batch options."""
        self.controller.pool.start = Mock()
        records = [
            DeviceRecord(identity=key, activation_key=key, ip=ip)
            for key, ip in [("a", "10.0.0.2"), ("b", "10.0.0.3")]
        ]
        self.controller.source_model.upsert_many(records)
        self.controller._launch_ota(records, Path("release"), None, None, 2, "", remember=True)
        worker = self.controller.pool.start.call_args.args[0]
        with patch.dict(os.environ, {"DRONEBRIDGE_SECRET_TOKEN": "test-token"}):
            worker.signals.finished.emit([
                {"identity": "a", "success": True},
                {"identity": "b", "success": False, "message": "Upload failed: test-token"},
            ])
        model = self.controller.otaDetails
        first = model.data(model.index(0, 0), self.controller._ota_devices.DeviceRole)
        self.assertEqual("b", first["identity"])
        self.assertNotIn("test-token", first["message"])
        self.assertEqual(1, self.controller.otaProgress["accepted"])
        self.assertEqual(1, self.controller.otaProgress["failed"])
        self.controller.retryOtaFailures()
        retry = self.controller.pool.start.call_args.args[0]
        self.assertEqual(["b"], [record.identity for record in retry.records])
        self.assertEqual(Path("release"), retry.release_path)

    @patch("ui.controller.SettingsRefreshWorker")
    def test_settings_operation_delays_targeted_settings_refresh(self, refresh_worker):
        """Accepted settings changes wait for reboot before refreshing affected rows."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="10.0.0.2", activation_key="A"),
        ])
        active_worker = Mock()
        active_worker.settings = {"wifi_chan": 7}
        self.controller._active_worker = active_worker
        self.controller._active_operation = "settings"
        self.controller._active_targets = {"A"}

        self.controller._operation_finished(
            "settings",
            [{"identity": "A", "success": True}],
        )

        refresh_worker.assert_not_called()
        self.assertTrue(self.controller.settings_refresh_timer.isActive())
        self.assertEqual(
            SETTINGS_REFRESH_DELAY_MS,
            self.controller.settings_refresh_timer.interval(),
        )

        worker = Mock()
        refresh_worker.return_value = worker
        with patch.object(self.controller.pool, "start") as start:
            self.controller._start_settings_refresh()

        refresh_worker.assert_called_once_with(
            [self.controller.source_model.record_by_identity("A")],
            target_ips={"A": "10.0.0.2"},
            timeout=1.0,
            workers=20,
        )
        start.assert_called_once_with(worker)

    def test_settings_refresh_progress_updates_inspected_device_and_clears_edits(self):
        """A successful delayed refresh updates the inspector's settings source."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="10.0.0.2",
                activation_key="A",
                settings={"wifi_chan": 6},
            )
        ])
        self.controller.inspectDevice("A")
        self.controller.setSettingValue("wifi_chan", 7)

        self.controller._settings_refresh_progress(
            {
                "identity": "A",
                "ip": "10.0.0.2",
                "success": True,
                "settings": {"wifi_chan": 7},
            },
            self.controller._fleet_generation,
        )

        self.assertEqual(7, self.controller.source_model.record_by_identity("A").settings["wifi_chan"])
        self.assertEqual(1, len(self.controller.settingsFields))
        self.assertEqual(7, self.controller.settingsFields[0]["value"])
        self.assertFalse(self.controller.settingsFields[0]["dirty"])

    def test_settings_operation_queues_only_successful_devices_for_refresh(self):
        """Failed settings requests are excluded from the delayed refresh queue."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="10.0.0.2", activation_key="A"),
            DeviceRecord(identity="B", ip="10.0.0.3", activation_key="B"),
        ])
        active_worker = Mock()
        active_worker.settings = {"wifi_chan": 7}
        self.controller._active_worker = active_worker
        self.controller._active_operation = "settings"
        self.controller._active_targets = {"A", "B"}

        self.controller._operation_finished(
            "settings",
            [
                {"identity": "A", "success": True},
                {"identity": "B", "success": False, "message": "rejected"},
            ],
        )

        self.assertEqual({"A": "10.0.0.2"}, self.controller._pending_settings_refresh)

    def test_system_info_refresh_updates_inspected_device_status(self):
        """A successful UI info refresh updates the inspected-device property."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="10.0.0.2",
                activation_key="A",
                activation_status="EVALUATION",
            )
        ])
        self.controller.inspectDevice("A")

        self.controller._system_info_refresh_progress(
            {
                "identity": "A",
                "success": True,
                "system_info": {"license_type": "ACTIVATED"},
            },
            self.controller._fleet_generation,
        )

        self.assertEqual("ACTIVATED", self.controller.selectedDevice["activationStatus"])
        self.assertEqual(
            "ACTIVATED",
            self.controller.source_model.record_by_identity("A").activation_status,
        )

    def test_settings_preflight_rejects_invalid_network_values(self):
        """High-risk settings fail validation before worker creation."""
        self.assertIn(
            "not a valid IP",
            FleetController._validate_settings({"ip_sta": "999.1.1.1"}),
        )
        self.assertIsNone(
            FleetController._validate_settings({
                "ip_sta": "192.168.1.42",
                "ip_sta_netmsk": "255.255.255.0",
                "ip_sta_gw": "192.168.1.1",
                "udp_local_port": 14555,
            })
        )

    def test_settings_submission_contains_only_dirty_values(self):
        """Inspector application submits only converted changed parameters."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="KEY",
                ip="192.168.1.42",
                activation_key="KEY",
                settings={"wifi_chan": 6, "wifi_hostname": "Drone"},
            )
        ])
        self.controller.inspectDevice("KEY")
        self.controller.setSettingValue("wifi_chan", "7")
        self.controller.setSettingValue("wifi_hostname", "Drone")
        self.controller._start_settings = Mock()

        self.controller.applyEditedSettings()

        records, settings = self.controller._start_settings.call_args.args[:2]
        self.assertEqual(["KEY"], [record.identity for record in records])
        self.assertEqual({"wifi_chan": 7}, settings)
        self.assertEqual(1, self.controller.settingsTargetCount)
        self.assertFalse(self.controller.settingsUsesSelection)

    def test_bulk_settings_fields_aggregate_checked_devices(self):
        """Bulk fields expose common keys, consensus values, and mixed blanks."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="192.168.1.2",
                activation_key="A",
                hostname="Alpha",
                settings={
                    "wifi_chan": 6,
                    "wifi_hostname": "Drone",
                    "only_a": 1,
                    "type_mismatch": 1,
                },
            ),
            DeviceRecord(
                identity="B",
                ip="192.168.1.3",
                activation_key="B",
                hostname="Bravo",
                settings={
                    "wifi_chan": 11,
                    "wifi_hostname": "Drone",
                    "only_b": 2,
                    "type_mismatch": "1",
                },
            ),
        ])
        self.controller.toggleSelection("A")
        self.controller.toggleSelection("B")
        self.controller.fleet_model.setFilterText("Alpha")

        fields = {field["key"]: field for field in self.controller.settingsFields}

        self.assertEqual(1, self.controller.fleet_model.rowCount())
        self.assertEqual(2, self.controller.settingsTargetCount)
        self.assertTrue(self.controller.settingsUsesSelection)
        self.assertEqual({"wifi_chan", "wifi_hostname"}, set(fields))
        self.assertEqual("", fields["wifi_chan"]["value"])
        self.assertTrue(fields["wifi_chan"]["mixed"])
        self.assertFalse(fields["wifi_chan"]["dirty"])
        self.assertEqual("Drone", fields["wifi_hostname"]["value"])
        self.assertFalse(fields["wifi_hostname"]["mixed"])

    def test_bulk_settings_are_unavailable_when_any_target_lacks_settings(self):
        """Do not silently omit selected devices with unavailable settings."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="192.168.1.2",
                activation_key="A",
                settings={"wifi_chan": 6},
            ),
            DeviceRecord(
                identity="B",
                ip="192.168.1.3",
                activation_key="B",
                errors={"settings": "request failed"},
            ),
        ])
        self.controller.toggleSelection("A")
        self.controller.toggleSelection("B")

        self.assertEqual([], self.controller.settingsFields)
        self.assertIn("1 of 2 target device(s)", self.controller.settingsAvailabilityMessage)

    def test_changing_checked_targets_discards_drafts_with_notice(self):
        """Changing the target set clears pending edits and notifies the operator."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2", activation_key="A", settings={"wifi_chan": 6}),
            DeviceRecord(identity="B", ip="192.168.1.3", activation_key="B", settings={"wifi_chan": 11}),
        ])
        self.controller.toggleSelection("A")
        self.controller.toggleSelection("B")
        toasts = []
        self.controller.toastRequested.connect(
            lambda level, message: toasts.append((level, message))
        )
        self.controller.setSettingValue("wifi_chan", "7")
        self.assertEqual(1, self.controller.settingsDirtyCount)

        self.controller.toggleSelection("B")

        self.assertEqual(0, self.controller.settingsDirtyCount)
        self.assertIn("Pending settings edits were cleared", toasts[-1][1])

    def test_bulk_settings_submission_sends_edited_common_fields_only(self):
        """Bulk submission converts edited values and preserves untouched mixed fields."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="192.168.1.2",
                activation_key="A",
                settings={"wifi_chan": 6, "wifi_hostname": "Alpha"},
            ),
            DeviceRecord(
                identity="B",
                ip="192.168.1.3",
                activation_key="B",
                settings={"wifi_chan": 11, "wifi_hostname": "Bravo"},
            ),
        ])
        self.controller.toggleSelection("A")
        self.controller.toggleSelection("B")
        self.controller.setSettingValue("wifi_chan", "7")
        self.controller._start_settings = Mock(return_value=True)

        self.controller.applyEditedSettings()

        records, settings = self.controller._start_settings.call_args.args[:2]
        self.assertEqual(["A", "B"], [record.identity for record in records])
        self.assertEqual({"wifi_chan": 7}, settings)
        self.assertEqual(0, self.controller.settingsDirtyCount)

    def test_bulk_settings_can_explicitly_clear_a_text_value(self):
        """Explicitly editing a mixed text field to blank submits an empty string."""
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="192.168.1.2",
                activation_key="A",
                settings={"wifi_hostname": "Alpha"},
            ),
            DeviceRecord(
                identity="B",
                ip="192.168.1.3",
                activation_key="B",
                settings={"wifi_hostname": "Bravo"},
            ),
        ])
        self.controller.toggleSelection("A")
        self.controller.toggleSelection("B")
        self.controller.setSettingValue("wifi_hostname", "")
        self.controller._start_settings = Mock(return_value=True)

        self.controller.applyEditedSettings()

        records, settings = self.controller._start_settings.call_args.args[:2]
        self.assertEqual(2, len(records))
        self.assertEqual({"wifi_hostname": ""}, settings)

    def test_bulk_settings_confirmation_names_setting_and_device_counts(self):
        """The existing confirmation reports the pending payload and target counts."""
        self._enter_main_screen()
        self.controller.source_model.upsert_many([
            DeviceRecord(
                identity="A",
                ip="192.168.1.2",
                activation_key="A",
                settings={"wifi_chan": 6, "wifi_hostname": "Alpha"},
            ),
            DeviceRecord(
                identity="B",
                ip="192.168.1.3",
                activation_key="B",
                settings={"wifi_chan": 11, "wifi_hostname": "Bravo"},
            ),
        ])
        self.controller.toggleSelection("A")
        self.controller.toggleSelection("B")
        self.controller.setSettingValue("wifi_chan", "7")
        self.controller.setSettingValue("wifi_hostname", "Fleet")
        self.app.processEvents()

        dialogs = self.root.findChild(QQuickItem, "fleetDialogs")
        confirm_dialog = self.root.findChild(object, "confirmDialog")
        confirm_text = self.root.findChild(QQuickItem, "confirmText")
        self.assertIsNotNone(dialogs)
        self.assertIsNotNone(confirm_dialog)
        self.assertIsNotNone(confirm_text)

        self.assertTrue(QMetaObject.invokeMethod(dialogs, "openApplySettings"))

        self.assertTrue(confirm_dialog.property("opened"))
        text = confirm_text.property("text")
        self.assertIn("2 changed setting(s) to 2 selected device(s)", text)
        self.assertIn("reboot automatically", text)
        confirm_dialog.close()

    def test_csv_application_respects_custom_exclusions(self):
        """User-selected exclusions are removed before bulk submission."""
        self.controller._csv_template = {
            "ip_sta": "192.168.1.42",
            "wifi_hostname": "Drone",
            "wifi_chan": 6,
        }
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2", activation_key="A"),
            DeviceRecord(identity="B", ip="192.168.1.3", activation_key="B"),
        ])
        self.controller._start_settings = Mock()

        self.controller.applyCsvTemplate(["ip_sta", "wifi_chan"], "visible")

        records, settings = self.controller._start_settings.call_args.args[:2]
        self.assertEqual(2, len(records))
        self.assertEqual({"wifi_hostname": "Drone"}, settings)

    def test_activation_uses_environment_token_without_persisting_it(self):
        """An empty dialog token falls back to the environment for this session."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2", activation_key="A")
        ])
        self.controller._launch_activation = Mock()
        with patch.dict(os.environ, {"DRONEBRIDGE_SECRET_TOKEN": "session-secret"}):
            self.controller.startActivation("", "visible", "evaluation")

        self.assertEqual(
            "session-secret",
            self.controller._launch_activation.call_args.args[1],
        )
        self.assertNotIn("session-secret", str(self._test_settings.allKeys()))

    @patch("ui.workers.db_list_offline_dlse_releases", return_value=[])
    @patch("ui.workers.db_api_get_dlse_releases", return_value=[])
    def test_ota_release_refresh_uses_environment_token_without_persisting_it(
        self,
        get_releases,
        _offline,
    ):
        """An empty release refresh token falls back to the session environment only."""
        self.controller.pool.start = lambda worker: worker.run()
        with patch.dict(os.environ, {"DRONEBRIDGE_SECRET_TOKEN": "session-secret"}):
            self.controller.refreshOtaReleases("")

        get_releases.assert_called_once_with("session-secret")
        self.assertNotIn("session-secret", str(self._test_settings.allKeys()))

    @patch("ui.workers.db_check_release_binaries_present", return_value=True)
    @patch("ui.workers.db_find_extracted_dlse_release_root")
    @patch("ui.workers.db_download_and_extract_dlse_release")
    def test_online_ota_release_preflight_launches_existing_ota_worker(
        self,
        download_release,
        find_root,
        _check_release,
    ):
        """Downloaded account releases are validated before launching OTA uploads."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2", activation_key="A")
        ])
        release = DBDLSERelease("2026-06-01", "DLSE v1.1.0", "/new.zip")
        option = {
            "id": "online:1:test",
            "source": "online",
            "label": "[download] 2026-06-01 - DLSE v1.1.0",
            "release": release,
        }
        self.controller._ota_releases_loaded({"options": [option], "status": "1 online"})
        self.controller.pool.start = lambda worker: worker.run()
        self.controller._launch_ota = Mock()

        with tempfile.TemporaryDirectory(dir=".") as directory:
            download_release.return_value = directory
            find_root.return_value = Path(directory)
            self.controller.startOtaFromRelease(
                "online:1:test",
                "token",
                "1.0.0-beta.5",
                20,
                "visible",
            )

            download_release.assert_called_once_with(release, "token")
            args = self.controller._launch_ota.call_args.args
            self.assertEqual(Path(directory), args[1])
            self.assertEqual("1.0.0-beta.5", args[5])

    @patch("ui.workers.db_download_and_extract_dlse_release", return_value=None)
    def test_failed_ota_release_preflight_does_not_queue_devices(self, _download_release):
        """Release download failure stops before any device operation is marked queued."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2", activation_key="A")
        ])
        release = DBDLSERelease("2026-06-01", "DLSE v1.1.0", "/new.zip")
        self.controller._ota_releases_loaded({
            "options": [{
                "id": "online:1:test",
                "source": "online",
                "label": "[download] 2026-06-01 - DLSE v1.1.0",
                "release": release,
            }],
            "status": "1 online",
        })
        self.controller.pool.start = lambda worker: worker.run()
        self.controller._launch_ota = Mock()

        self.controller.startOtaFromRelease("online:1:test", "token", "", 20, "visible")

        record = self.controller.source_model.record_by_identity("A")
        self.controller._launch_ota.assert_not_called()
        self.assertEqual("", record.operation)

    @patch("ui.controller.db_check_release_binaries_present", return_value=True)
    def test_manual_ota_release_folder_path_still_launches_directly(self, _check_release):
        """The existing manual release folder OTA path remains available."""
        self.controller.source_model.upsert_many([
            DeviceRecord(identity="A", ip="192.168.1.2", activation_key="A")
        ])
        self.controller._launch_ota = Mock()
        with tempfile.TemporaryDirectory(dir=".") as directory:
            self.controller.startOta(directory, "", "", "", 20, "visible")

            args = self.controller._launch_ota.call_args.args
            self.assertEqual(Path(directory), args[1])
            self.assertIsNone(args[2])
            self.assertIsNone(args[3])

    def test_python_ui_contains_no_widget_layer(self):
        """No UI Python module may import or construct Qt Widgets."""
        ui_root = Path(__file__).resolve().parents[1] / "ui"
        forbidden = (
            "PySide6.QtWidgets",
            "QtWebEngineWidgets",
            "QWidget",
            "QDialog",
            "QMainWindow",
            "QApplication",
        )
        for path in ui_root.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            for token in forbidden:
                self.assertNotIn(token, text, f"{token} found in {path.name}")

    def test_main_screen_theme_uses_reference_text_colors(self):
        """Semantic text colors match the updated MainScreen reference exactly."""
        theme = self._create_qml_component("Theme.qml")
        self.assertEqual("#e2d5c8", self._color_name(theme.property("primaryText")))
        self.assertEqual("#deceb9", self._color_name(theme.property("secondaryText")))
        self.assertEqual(
            "#87deceb9",
            self._color_name(theme.property("mutedText"), alpha=True),
        )
        self.assertEqual("#ff8e00", self._color_name(theme.property("accent")))
        self.assertEqual("#34d399", self._color_name(theme.property("success")))
        self.assertEqual("#ffa00a", self._color_name(theme.property("warning")))
        self.assertEqual("#ffaeae", self._color_name(theme.property("error")))
        theme.deleteLater()

    def test_status_badges_use_reference_palette(self):
        """Evaluation, activated, and expired badges use screenshot colors."""
        badge = self._create_qml_component("StatusBadge.qml")
        expected = {
            "evaluation": ("#43361b", "#ffa00a"),
            "activated": ("#16554a", "#34d399"),
            "expired": ("#52141e", "#ffaeae"),
        }
        for status, (background, foreground) in expected.items():
            badge.setProperty("status", status)
            self.app.processEvents()
            self.assertEqual(
                background,
                self._color_name(badge.property("backgroundColor")),
            )
            self.assertEqual(
                foreground,
                self._color_name(badge.property("foregroundColor")),
            )
        badge.deleteLater()

    def test_operational_text_does_not_use_link_blue(self):
        """Buttons and device addresses reserve blue for genuine hyperlinks."""
        button = self._create_qml_component("AppButton.qml")
        self.assertEqual(
            "#e2d5c8",
            self._color_name(button.property("foregroundColor")),
        )
        button.deleteLater()

        for name in ("AppButton.qml", "MainScreen.qml", "OTA_Button.qml",
                     "OTA_Button_1.qml"):
            source = (self.QML_ROOT / name).read_text(encoding="utf-8").lower()
            self.assertNotIn("#d0edff", source, name)
            self.assertNotIn("theme.link", source, name)


if __name__ == "__main__":
    unittest.main()
