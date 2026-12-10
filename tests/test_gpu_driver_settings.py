import unittest
from unittest.mock import MagicMock, patch

from ok.util import gpu_driver_settings as gpu_settings
from ok.util.gpu_driver_settings import GpuDriverPostProcessing


class TestGpuDriverSettings(unittest.TestCase):
    def test_auto_hdr_resolves_global_inheritance_and_game_overrides(self):
        target = r"C:\Game\game.exe"
        cases = [
            ("AutoHDREnable=1;", "AutoHDREnable=2096;", False),
            ("AutoHDREnable=1;", "AutoHDREnable=48;", False),
            ("AutoHDREnable=0;", "AutoHDREnable=2097;", False),
            ("AutoHDREnable=0;", "AutoHDREnable=49;", False),
            ("AutoHDREnable=1;", "AutoHDREnable=2097;", True),
            ("AutoHDREnable=1;", "AutoHDREnable=49;", True),
            ("AutoHDREnable=0;SwapEffectUpgradeEnable=1;",
             "GpuPreference=2;AutoHDREnable=2097;", False),
            ("AutoHDREnable=0;SwapEffectUpgradeEnable=1;",
             "SwapEffectUpgradeEnable=1;AutoHDREnable=6193;GpuPreference=2;", True),
            ("AutoHDREnable=1;", "AutoHDREnable=6192;", False),
            ("AutoHDREnable=0;", "AutoHDREnable=6192;", False),
            ("AutoHDREnable=1;", "GpuPreference=2;", True),
            ("AutoHDREnable=0;", "GpuPreference=2;", False),
            ("AutoHDREnable=1;", None, True),
            ("AutoHDREnable=0;", None, False),
            (None, "AutoHDREnable=1;", False),
            (None, "AutoHDREnable=6193;", True),
            (None, None, False),
            ("AutoHDREnable=invalid;", "AutoHDREnable=2097;", None),
        ]
        for global_settings, game_settings, expected in cases:
            with self.subTest(global_settings=global_settings, game_settings=game_settings):
                values = {"DirectXUserGlobalSettings": global_settings, target: game_settings}
                registry = MagicMock()

                def query_value(key, name):
                    if values[name] is None:
                        raise FileNotFoundError(name)
                    return values[name], 1

                registry.QueryValueEx.side_effect = query_value
                with patch.dict('sys.modules', winreg=registry), \
                        patch.object(gpu_settings, 'os') as fake_os:
                    fake_os.name = 'nt'
                    self.assertIs(expected, gpu_settings.is_auto_hdr_enabled('C:/Game/game.exe'))

    def test_auto_hdr_without_executable_checks_only_global_setting(self):
        registry = MagicMock()
        registry.QueryValueEx.return_value = ("SwapEffectUpgradeEnable=1;AutoHDREnable=1;", 1)
        with patch.dict('sys.modules', winreg=registry), \
                patch.object(gpu_settings, 'os') as fake_os:
            fake_os.name = 'nt'
            self.assertIs(True, gpu_settings.is_auto_hdr_enabled())
        self.assertEqual('DirectXUserGlobalSettings', registry.QueryValueEx.call_args.args[1])
        self.assertEqual(1, registry.QueryValueEx.call_count)

    def test_auto_hdr_missing_registry_and_read_failure_are_non_fatal(self):
        for error, expected in ((FileNotFoundError(), False), (PermissionError(), None)):
            with self.subTest(error=type(error).__name__):
                registry = MagicMock()
                registry.OpenKey.side_effect = error
                with patch.dict('sys.modules', winreg=registry), \
                        patch.object(gpu_settings, 'os') as fake_os:
                    fake_os.name = 'nt'
                    self.assertIs(expected, gpu_settings.is_auto_hdr_enabled(r'C:\Game\game.exe'))

    def test_auto_hdr_preference_ignores_invalid_values(self):
        for settings in (None, 1, '', 'AutoHDREnable=invalid;', 'AutoHDREnable=-1;'):
            with self.subTest(settings=settings):
                self.assertIsNone(gpu_settings._auto_hdr_flags(settings))

    def test_auto_hdr_is_unknown_on_other_platforms(self):
        with patch.object(gpu_settings, 'os') as fake_os:
            fake_os.name = 'posix'
            self.assertIsNone(gpu_settings.is_auto_hdr_enabled())

    def test_rtx_hdr_reports_drs_hit_without_precondition_checks(self):
        drs_hit = GpuDriverPostProcessing("NVIDIA", "RTX HDR", True, "Global Profile: value=1")

        with patch.object(gpu_settings, "_detect_nvidia_drs_flags", return_value=drs_hit), \
                patch.object(gpu_settings, "_nvidia_filter_profile_in_use_state", return_value=(True, "slot=1")), \
                patch.object(gpu_settings, "_windows_hdr_enabled_state") as hdr_state:
            result = gpu_settings.is_nvidia_rtx_hdr_enabled(r"C:\Game\game.exe")

        self.assertEqual(drs_hit, result)
        hdr_state.assert_not_called()

    def test_rtx_hdr_does_not_use_saved_setting_without_active_filter_profile(self):
        for active in (False, None):
            with self.subTest(active=active), \
                    patch.object(gpu_settings, "_nvidia_filter_profile_in_use_state",
                                 return_value=(active, "slot unavailable or off")), \
                    patch.object(gpu_settings, "_detect_nvidia_drs_flags") as detect_flags:
                self.assertIsNone(gpu_settings.is_nvidia_rtx_hdr_enabled(r"C:\Game\game.exe"))
                detect_flags.assert_not_called()

    def test_rtx_hdr_does_not_fall_back_to_unscoped_database_or_driver_flags(self):
        with patch.object(gpu_settings, "_nvidia_filter_profile_in_use_state", return_value=(True, "slot=1")), \
                patch.object(gpu_settings, "_scan_nvapi_profiles", return_value=[]), \
                patch.object(gpu_settings, "_read_nv_drs_db_values", return_value=[1, 1]) as read_db:
            self.assertIsNone(gpu_settings.is_nvidia_rtx_hdr_enabled(r"C:\Game\game.exe"))
        read_db.assert_not_called()

    def test_rtx_dynamic_vibrance_does_not_fall_back_to_unscoped_database(self):
        with patch.object(gpu_settings, "_scan_nvapi_profiles", return_value=[]), \
                patch.object(gpu_settings, "_read_nv_drs_db_values", return_value=[1, 1, 1, 1]) as read_db:
            self.assertIsNone(gpu_settings.is_nvidia_rtx_dynamic_vibrance_enabled())
        read_db.assert_not_called()

    def test_unknown_nvidia_filter_profile_does_not_block_detected_features(self):
        with patch.object(gpu_settings, "os") as fake_os, \
                patch.object(gpu_settings, "is_windows_hdr_enabled", return_value=None), \
                patch.object(gpu_settings, "_nvidia_filter_profile_in_use_state",
                             return_value=(None, "profile unavailable")), \
                patch.object(gpu_settings, "is_nvidia_image_sharpening_enabled", return_value=None), \
                patch.object(gpu_settings, "is_nvidia_rtx_dynamic_vibrance_enabled", return_value=None) as vibrance_enabled, \
                patch.object(gpu_settings, "is_nvidia_rtx_hdr_enabled") as rtx_hdr_enabled, \
                patch.object(gpu_settings, "is_amd_image_sharpening_enabled", return_value=None):
            fake_os.name = "nt"
            result = gpu_settings.get_enabled_gpu_driver_post_processing(r"C:\Game\game.exe", 100)

        self.assertEqual([], result)
        vibrance_enabled.assert_called_once_with()
        rtx_hdr_enabled.assert_not_called()

    def test_get_enabled_does_not_report_configured_rtx_hdr_when_filter_profile_is_unknown(self):
        rtx_hdr = GpuDriverPostProcessing("NVIDIA", "RTX HDR", True, "Global Profile: value=1")

        with patch.object(gpu_settings, "os") as fake_os, \
                patch.object(gpu_settings, "is_windows_hdr_enabled",
                             return_value=GpuDriverPostProcessing("Windows", "HDR", True)), \
                patch.object(gpu_settings, "_nvidia_filter_profile_in_use_state",
                             return_value=(None, "profile unavailable")), \
                patch.object(gpu_settings, "is_nvidia_image_sharpening_enabled", return_value=None), \
                patch.object(gpu_settings, "is_nvidia_rtx_dynamic_vibrance_enabled", return_value=None), \
                patch.object(gpu_settings, "is_nvidia_rtx_hdr_enabled", return_value=rtx_hdr) as rtx_hdr_enabled, \
                patch.object(gpu_settings, "is_amd_image_sharpening_enabled", return_value=None):
            fake_os.name = "nt"
            result = gpu_settings.get_enabled_gpu_driver_post_processing(r"C:\Game\game.exe", 100)

        self.assertEqual([], result)
        rtx_hdr_enabled.assert_not_called()

    def test_get_enabled_checks_rtx_hdr_when_windows_hdr_and_filter_profile_are_on(self):
        rtx_hdr = GpuDriverPostProcessing("NVIDIA", "RTX HDR", True)
        with patch.object(gpu_settings, "os") as fake_os, \
                patch.object(gpu_settings, "is_windows_hdr_enabled",
                             return_value=GpuDriverPostProcessing("Windows", "HDR", True)), \
                patch.object(gpu_settings, "_nvidia_filter_profile_in_use_state", return_value=(True, "slot=1")), \
                patch.object(gpu_settings, "is_nvidia_image_sharpening_enabled", return_value=None), \
                patch.object(gpu_settings, "is_nvidia_rtx_dynamic_vibrance_enabled", return_value=None), \
                patch.object(gpu_settings, "is_nvidia_rtx_hdr_enabled", return_value=rtx_hdr) as rtx_hdr_enabled, \
                patch.object(gpu_settings, "is_amd_image_sharpening_enabled", return_value=None):
            fake_os.name = "nt"
            result = gpu_settings.get_enabled_gpu_driver_post_processing(r"C:\Game\game.exe", 100)
        self.assertIn(rtx_hdr, result)
        rtx_hdr_enabled.assert_called_once_with(r"C:\Game\game.exe")

    def test_get_enabled_reports_nvidia_filter_profile_when_in_use(self):
        with patch.object(gpu_settings, "os") as fake_os, \
                patch.object(gpu_settings, "is_windows_hdr_enabled", return_value=None), \
                patch.object(gpu_settings, "_nvidia_filter_profile_in_use_state",
                             return_value=(True, "slot=1")), \
                patch.object(gpu_settings, "is_nvidia_image_sharpening_enabled", return_value=None), \
                patch.object(gpu_settings, "is_nvidia_rtx_dynamic_vibrance_enabled", return_value=None), \
                patch.object(gpu_settings, "is_nvidia_rtx_hdr_enabled") as rtx_hdr_enabled, \
                patch.object(gpu_settings, "is_amd_image_sharpening_enabled", return_value=None):
            fake_os.name = "nt"
            result = gpu_settings.get_enabled_gpu_driver_post_processing(r"C:\Game\game.exe", 100)

        self.assertEqual(
            [GpuDriverPostProcessing("NVIDIA", "Filter Profile", True, "slot=1")],
            result,
        )
        rtx_hdr_enabled.assert_not_called()

    def test_get_enabled_skips_rtx_hdr_when_windows_hdr_is_off(self):
        dynamic_vibrance = GpuDriverPostProcessing("NVIDIA", "RTX Dynamic Vibrance", True)

        with patch.object(gpu_settings, "os") as fake_os, \
                patch.object(gpu_settings, "is_windows_hdr_enabled", return_value=None), \
                patch.object(gpu_settings, "_nvidia_filter_profile_in_use_state",
                             return_value=(None, "profile unavailable")), \
                patch.object(gpu_settings, "is_nvidia_image_sharpening_enabled", return_value=None), \
                patch.object(gpu_settings, "is_nvidia_rtx_dynamic_vibrance_enabled",
                             return_value=dynamic_vibrance), \
                patch.object(gpu_settings, "is_nvidia_rtx_hdr_enabled") as rtx_hdr_enabled, \
                patch.object(gpu_settings, "is_amd_image_sharpening_enabled", return_value=None):
            fake_os.name = "nt"
            result = gpu_settings.get_enabled_gpu_driver_post_processing(r"C:\Game\game.exe", 100)

        self.assertEqual([dynamic_vibrance], result)
        rtx_hdr_enabled.assert_not_called()

    def test_get_enabled_skips_rtx_filters_when_filter_profile_is_known_inactive(self):
        with patch.object(gpu_settings, "os") as fake_os, \
                patch.object(gpu_settings, "is_windows_hdr_enabled",
                             return_value=GpuDriverPostProcessing("Windows", "HDR", True)), \
                patch.object(gpu_settings, "_nvidia_filter_profile_in_use_state",
                             return_value=(False, "slot=0")), \
                patch.object(gpu_settings, "is_nvidia_image_sharpening_enabled", return_value=None), \
                patch.object(gpu_settings, "is_nvidia_rtx_dynamic_vibrance_enabled") as vibrance_enabled, \
                patch.object(gpu_settings, "is_nvidia_rtx_hdr_enabled") as rtx_hdr_enabled, \
                patch.object(gpu_settings, "is_amd_image_sharpening_enabled", return_value=None):
            fake_os.name = "nt"
            result = gpu_settings.get_enabled_gpu_driver_post_processing(r"C:\Game\game.exe", 100)

        self.assertEqual([], result)
        vibrance_enabled.assert_not_called()
        rtx_hdr_enabled.assert_not_called()

    def test_nvidia_filter_profile_slot_parser_uses_latest_target_slot(self):
        text = (
            'drsName":"g:/game/game.exe"\n'
            "GameFilter  current active slot =  1\n"
            '{"name":"ProcessingFilter","parameters":{"action":"FiltersSlotChanged",'
            '"newSlotID":0,"drsName":"g:/game/game.exe"}}\n'
        )

        slot, detail = gpu_settings._nvidia_filter_profile_slot_from_text(
            text,
            r"g:\game\game.exe",
            "console.log",
        )

        self.assertEqual(0, slot)
        self.assertIn("slot=0", detail)

    def test_nvidia_filter_profile_is_unknown_without_target_exe(self):
        with patch.object(gpu_settings, "os") as fake_os, \
                patch.object(gpu_settings, "_fresh_nvidia_overlay_log_paths") as log_paths:
            fake_os.name = "nt"
            result = gpu_settings._nvidia_filter_profile_in_use_state(None)

        self.assertEqual((None, "target exe unavailable"), result)
        log_paths.assert_not_called()

    def test_nvidia_filter_profile_matches_basename_metadata_and_escaped_game_path(self):
        for metadata in (
                '"drsName": "game.exe",',
                r'"procPath": "C:\\Game\\game.exe",'):
            with self.subTest(metadata=metadata):
                slot, detail = gpu_settings._nvidia_filter_profile_slot_from_text(
                    metadata + '\nGameFilter  current active slot =  0\n', r'C:\Game\game.exe',
                )
                self.assertEqual(0, slot)
                self.assertIn('slot=0', detail)

    def test_nvidia_filter_profile_does_not_associate_other_games_slot_with_target(self):
        text = (
            '"drsName": "game.exe"\n'
            '"drsName": "othergame.exe"\n'
            'GameFilter  current active slot =  1\n'
        )
        slot, _ = gpu_settings._nvidia_filter_profile_slot_from_text(text, r'C:\Game\game.exe')
        self.assertIsNone(slot)

    def test_nvidia_filter_profile_requires_exact_basename(self):
        slot, _ = gpu_settings._nvidia_filter_profile_slot_from_text(
            '"drsName": "othergame.exe"\nGameFilter  current active slot =  1\n', r'C:\Game\game.exe',
        )
        self.assertIsNone(slot)

    def test_get_enabled_skips_in_remote_session(self):
        with patch.object(gpu_settings, "os") as fake_os, \
                patch.object(gpu_settings, "_is_remote_session", return_value=True), \
                patch.object(gpu_settings, "is_windows_hdr_enabled") as hdr_enabled, \
                patch.object(gpu_settings, "is_nvidia_image_sharpening_enabled") as nv_sharpening, \
                patch.object(gpu_settings, "is_amd_image_sharpening_enabled") as amd_sharpening:
            fake_os.name = "nt"
            result = gpu_settings.get_enabled_gpu_driver_post_processing(r"C:\Game\game.exe", 100)

        self.assertEqual([], result)
        hdr_enabled.assert_not_called()
        nv_sharpening.assert_not_called()
        amd_sharpening.assert_not_called()

    def test_is_remote_session_detects_rdp_env_and_system_metrics(self):
        with patch.object(gpu_settings, "os") as fake_os, \
                patch.object(gpu_settings.ctypes, "WinDLL") as windll:
            fake_os.name = "nt"
            fake_os.environ = {"SESSIONNAME": "RDP-Tcp#3"}
            self.assertTrue(gpu_settings._is_remote_session())
            windll.assert_not_called()

        for metric_value, expected in ((1, True), (0, False)):
            with self.subTest(metric_value=metric_value):
                fake_user32 = MagicMock()
                fake_user32.GetSystemMetrics.return_value = metric_value
                with patch.object(gpu_settings, "os") as fake_os, \
                        patch.object(gpu_settings.ctypes, "WinDLL", return_value=fake_user32):
                    fake_os.name = "nt"
                    fake_os.environ = {"SESSIONNAME": "Console"}
                    self.assertIs(expected, gpu_settings._is_remote_session())
                fake_user32.GetSystemMetrics.assert_called_once_with(gpu_settings.SM_REMOTESESSION)

    def test_nvapi_drs_session_skips_in_remote_session(self):
        with patch.object(gpu_settings, "_is_remote_session", return_value=True), \
                patch.object(gpu_settings, "_NvApi") as nvapi_cls:
            with self.assertRaises(gpu_settings.NvApiUnavailable):
                with gpu_settings._nvapi_drs_session():
                    pass
        nvapi_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main()
