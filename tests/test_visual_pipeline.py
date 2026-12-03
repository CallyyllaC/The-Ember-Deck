"""Audio/visual pipeline contracts: Echo -> Foxfire -> Will-o'-Wisp, with Aurora colour.

No audio device, BlinkStick or display is touched. The tests check the pure
signal and colour logic plus the Synapse shapes that couple these workers.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np


sys.path.insert(0, str(Path(__file__).resolve().parent))

from _support import FakeBus, capture_whisper, has_module, import_engine_module  # noqa: E402
import whisper_daemon  # noqa: E402

aurora = import_engine_module("aurora")
foxfire = import_engine_module("foxfire")
echo = import_engine_module("echo")
willo_wisp = import_engine_module("willo_wisp")
blinkstick_rgbw = import_engine_module("blinkstick_rgbw")
artwork_palette = import_engine_module("artwork_palette")
runtime_config = import_engine_module("runtime_config")


def use_bus(test, *modules) -> FakeBus:
    bus = FakeBus()
    for module in modules:
        patcher = mock.patch.object(module, "bus", bus)
        patcher.start()
        test.addCleanup(patcher.stop)
    return bus


def solid_art(rgb, size=48):
    return list(rgb) * (size * size)


# --------------------------------------------------------------------------- Echo


class EchoTests(unittest.TestCase):
    def test_waveform_is_decimated_to_the_configured_bus_length(self):
        out = echo.decimate_waveform(np.sin(np.linspace(0, 6.28, 2048)), 160)
        self.assertEqual(out.shape, (160,))
        self.assertEqual(out.dtype, np.float32)
        self.assertEqual(echo.decimate_waveform(np.array([]), 160).tolist(), [0.0] * 160)

    def test_stereo_is_mixed_to_mono(self):
        stereo = np.array([[1.0, -1.0], [0.5, 0.5]], dtype=np.float32)
        self.assertEqual(echo.mix_to_mono(stereo).tolist(), [0.0, 0.5])

    def test_numeric_device_id_stays_an_index_and_names_stay_text(self):
        self.assertEqual(echo.stream_device(3), 3)
        self.assertIsInstance(echo.stream_device(0), int)
        self.assertEqual(echo.stream_device("default"), "default")
        self.assertEqual(echo.stream_device("USB Audio"), "USB Audio")
        self.assertEqual(echo.stream_device("3"), "3", "a quoted YAML value is still a name")

    def opened_device(self, device_yaml):
        """Run Echo's main loop until it opens its capture stream; return ``device=``."""
        class Opened(BaseException):
            pass

        seen = []

        def input_stream(**kwargs):
            seen.append(kwargs["device"])
            raise Opened()

        use_bus(self, echo)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "echo.yaml")
            path.write_text(f"device: {device_yaml}\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"CONFIG_PATH": str(path)}), \
                    mock.patch.object(echo.sd, "InputStream", input_stream, create=True), \
                    mock.patch.object(echo.signal, "signal"), capture_whisper(), \
                    mock.patch("builtins.print"):
                with self.assertRaises(Opened):
                    echo.main()
        return seen[0]

    @unittest.skipUnless(has_module("yaml"), "PyYAML is required to load worker YAML")
    def test_capture_stream_is_opened_with_the_configured_device(self):
        self.assertEqual(self.opened_device("3"), 3)
        self.assertIsInstance(self.opened_device("3"), int)
        self.assertEqual(self.opened_device("default"), "default")
        self.assertEqual(self.opened_device("'hw:CARD=Loopback'"), "hw:CARD=Loopback")

    def test_capture_outage_is_reported_once_and_recovered_on_reconnect(self):
        class Done(BaseException):
            pass

        class Stream:
            active = False  # connects, then PortAudio drops it on the same pass

            def start(self):
                pass

            def close(self):
                pass

        attempts = []

        def input_stream(**kwargs):
            attempts.append(kwargs)
            if len(attempts) <= 2:
                raise OSError("PortAudio: device unavailable")
            if len(attempts) == 3:
                return Stream()
            raise Done()

        clock = [0.0]

        def monotonic():
            clock[0] += 5.0  # past audio_reconnect_s on every loop pass
            return clock[0]

        use_bus(self, echo)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "echo.yaml")
            path.write_text("device: default\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"CONFIG_PATH": str(path)}), \
                    mock.patch.object(echo.sd, "InputStream", input_stream, create=True), \
                    mock.patch.object(echo.signal, "signal"), \
                    mock.patch.object(echo.time, "monotonic", monotonic), \
                    mock.patch.object(echo.time, "sleep"), \
                    mock.patch("builtins.print"), capture_whisper() as messages:
                with self.assertRaises(Done):
                    echo.main()
        errors = [m for m in messages if m.kind == "error"]
        recoveries = [m for m in messages if m.kind == "recovery"]
        self.assertEqual([m.event for m in errors][:1], ["audio_capture_unavailable"])
        self.assertEqual({m.dedupe_key for m in errors}, {"echo:audio_capture"})
        self.assertEqual([(m.event, m.metadata["recovers_key"]) for m in recoveries],
                         [("audio_stream_recovered", "echo:audio_capture")])
        # Whisper's mood follows: wounded during the outage, not after it.
        scheduler = whisper_daemon.WhisperScheduler(dict(whisper_daemon.DEFAULTS), now=0.0)
        scheduler.enqueue(errors[0], now=1.0)
        self.assertEqual(scheduler.mood(now=1.0), "wounded")
        scheduler.enqueue(recoveries[0], now=2.0)
        self.assertNotEqual(scheduler.mood(now=2.0), "wounded")

    def test_invalid_device_values_are_rejected(self):
        defaults = dict(echo.DEFAULTS)
        for bad in (True, -1, 2.5, "", "  ", ["default"], None):
            with self.subTest(device=bad):
                with self.assertRaisesRegex(runtime_config.ConfigError, "echo: device"):
                    runtime_config.validate_echo(dict(defaults, device=bad))
        for good in (0, 3, "default", "USB Audio"):
            runtime_config.validate_echo(dict(defaults, device=good))

    @unittest.skipUnless(has_module("yaml"), "PyYAML is required to load worker YAML")
    def test_invalid_yaml_stops_echo_with_a_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "echo.yaml")
            path.write_text("fft_size: lots\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"CONFIG_PATH": str(path)}):
                with self.assertRaisesRegex(runtime_config.ConfigError, "echo: fft_size"):
                    echo.load_cfg()


# --------------------------------------------------------------------------- Foxfire


class FoxfireTests(unittest.TestCase):
    def test_animation_changes_only_while_tape_source_is_engaged(self):
        self.assertEqual(foxfire.resolve_selector_mode(3, 2, 0, 3), (2, True))
        self.assertEqual(foxfire.resolve_selector_mode(1, 3, 2, 3), (2, False))
        self.assertEqual(foxfire.resolve_selector_mode(3, -1, 1, 3), (1, False))
        self.assertEqual(foxfire.valid_mode("junk", 9), 0)

    def test_semantic_gain_midpoint_preserves_normal_level(self):
        self.assertAlmostEqual(foxfire.map_semantic_gain(0.0, 0.08, 1.0, 2.0), 0.08)
        self.assertAlmostEqual(foxfire.map_semantic_gain(0.5, 0.08, 1.0, 2.0), 1.0)
        self.assertAlmostEqual(foxfire.map_semantic_gain(1.0, 0.08, 1.0, 2.0), 2.0)
        self.assertAlmostEqual(foxfire.map_semantic_gain(7.0, 0.08, 1.0, 2.0), 2.0)

    def test_spectrum_is_reduced_to_one_band_per_led(self):
        spectrum = np.ones(1025, dtype=np.float32)
        bands, centres = foxfire.downbin_log(spectrum, 48000.0, 2048, 24, fmin=10.0)
        self.assertEqual(bands.shape, (24,))
        self.assertTrue(np.all(np.diff(centres) > 0))

    def test_frame_uses_palette_tiers_for_colour_and_alpha_for_level(self):
        bus = use_bus(self, foxfire)
        dark, mid1, mid2, light = ([0.1, 0.0, 0.0, 1.0], [0.0, 0.4, 0.0, 1.0],
                                   [0.0, 0.0, 0.9, 1.0], [1.0, 1.0, 1.0, 1.0])
        levels = np.array([0.0, 0.3, 0.6, 1.0], dtype=np.float32)
        rgba = foxfire.apply_quartile_palette(levels, light, mid2, dark, mid1, out_rgba_key="/leds/main/frame_rgba")
        self.assertEqual(len(bus.values["/leds/main/frame_rgba"]), 4 * 4)
        np.testing.assert_allclose(rgba[:, 3], levels)
        np.testing.assert_allclose(rgba[0, :3], dark[:3])
        np.testing.assert_allclose(rgba[3, :3], light[:3])

    def test_every_mode_returns_one_level_per_led(self):
        levels = np.linspace(0.0, 1.0, 24, dtype=np.float32)
        for index, mode in foxfire.MODES.items():
            with self.subTest(mode=index):
                state = {}
                out = mode(levels, 1.0, state)
                out = mode(levels, 1.02, state)
                self.assertEqual(np.asarray(out).shape, (24,))

    @unittest.skipUnless(has_module("yaml"), "PyYAML is required to load worker YAML")
    def test_invalid_strip_length_stops_foxfire_with_a_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "foxfire.yaml")
            path.write_text("led_count: 0\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"CONFIG_PATH": str(path)}):
                with self.assertRaisesRegex(runtime_config.ConfigError, "foxfire: led_count"):
                    foxfire.load_cfg()


# --------------------------------------------------------------------------- Will-o'-Wisp


class WilloWispTests(unittest.TestCase):
    def test_blinkstick_faults_are_recovered_when_the_strip_reconnects(self):
        class Done(BaseException):
            pass

        connects = [False, True, True]  # missing at start, found, found again after a write error
        shows = [OSError("USB write timeout"), None, Done()]

        class Strip:
            def __init__(self, **kwargs):
                pass

            def connect(self):
                return connects.pop(0)

            def set_brightness(self, value):
                pass

            def set_pixel(self, index, rgbw):
                pass

            def show(self):
                outcome = shows.pop(0)
                if outcome is not None:
                    raise outcome

            def close(self):
                pass

            def off(self):
                pass

        bus = use_bus(self, willo_wisp)
        bus.set_array(willo_wisp.LED_FRAME_KEY, [0.5] * 8, "f32")
        # The scripted show() outcomes are for the frame loop, not the start-up ignition.
        with mock.patch.dict(os.environ, {"CONFIG_PATH": ""}), \
                mock.patch.dict(willo_wisp.DEFAULTS, {"ignition": False}), \
                mock.patch.object(willo_wisp, "BlinkstickProRGBW", Strip), \
                mock.patch.object(willo_wisp, "wait_for_led_config", lambda *a: (2, 50.0)), \
                mock.patch.object(willo_wisp.signal, "signal"), \
                mock.patch.object(willo_wisp.time, "sleep"), capture_whisper() as messages:
            with self.assertRaises(Done):
                willo_wisp.main()
        opened = [m.dedupe_key for m in messages if m.kind == "error"]
        closed = [m.metadata["recovers_key"] for m in messages if m.kind == "recovery"]
        self.assertEqual(opened, ["willo_wisp:blinkstick_unavailable", "willo_wisp:blinkstick_write"])
        self.assertEqual(closed, opened, "every reported fault is recovered, in order")

    def test_rgba_alpha_scales_and_neutral_light_moves_to_white_channel(self):
        rgbw = willo_wisp.rgba_to_rgbw(np.array([[1.0, 1.0, 1.0, 0.5], [1.0, 0.0, 0.0, 1.0]], dtype=np.float32))
        self.assertEqual(rgbw.tolist(), [[0, 0, 0, 128], [255, 0, 0, 0]])

    def test_waiting_for_foxfire_keeps_heartbeating_and_honours_stop(self):
        bus = use_bus(self, willo_wisp)
        stop_after = iter([False, False, True])
        with capture_whisper(), mock.patch.object(willo_wisp.time, "sleep"):
            result = willo_wisp.wait_for_led_config("willo_wisp", lambda: next(stop_after))
        self.assertIsNone(result)
        self.assertEqual(bus.get_int("/proc/willo_wisp/hb_seq"), 1)

    def test_led_shape_is_taken_from_foxfire_advertisement(self):
        bus = use_bus(self, willo_wisp)
        bus.values.update({"/leds/main/led_count": 24, "/leds/main/fps": 50.0})
        with capture_whisper():
            self.assertEqual(willo_wisp.wait_for_led_config("willo_wisp", lambda: False), (24, 50.0))


class _Clock:
    """Fake monotonic clock: sleeping advances it."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, seconds)


class _BusyBlinkStick:
    """Behaves like the Deck's BlinkStick Pro: a write that arrives while the
    previous request is still being processed is stalled (measured on the Pi:
    ~1 ms after a frame, over 5 ms after a mode change, which rewrites EEPROM)."""

    FRAME_BUSY_S = 0.001
    MODE_BUSY_S = 0.010

    def __init__(self, clock, mode=0):
        self.clock = clock
        self.mode = mode
        self.busy_until = 0.0
        self.frames = []
        self.mode_writes = 0
        self.stalls = 0
        self.fail_next = 0

    def _request(self, busy_s):
        if self.clock.now < self.busy_until or self.fail_next:
            self.fail_next = max(0, self.fail_next - 1)
            self.stalls += 1
            raise OSError("[Errno 32] Pipe error")
        self.busy_until = self.clock.now + busy_s

    def get_mode(self):
        return self.mode

    def set_mode(self, mode):
        self._request(self.MODE_BUSY_S)
        self.mode = mode
        self.mode_writes += 1

    def set_led_data(self, channel, data):
        self._request(self.FRAME_BUSY_S)
        self.frames.append(list(data))


class BlinkstickWriteTimingTests(unittest.TestCase):
    def strip_with(self, device):
        clock = device.clock
        for name in ("monotonic", "sleep"):
            patcher = mock.patch.object(blinkstick_rgbw.time, name, getattr(clock, name))
            patcher.start()
            self.addCleanup(patcher.stop)
        finder = mock.patch.object(blinkstick_rgbw, "blinkstick", mock.Mock(find_first=lambda: device))
        finder.start()
        self.addCleanup(finder.stop)
        strip = blinkstick_rgbw.BlinkstickProRGBW(led_count=2, usb_ma_budget=1e9)
        self.assertTrue(strip.connect())
        return strip

    def test_first_frame_after_a_mode_change_waits_for_the_device(self):
        # The fault seen on the Deck: reconnect set the mode and wrote a frame
        # straight away, which was stalled every time, forever.
        device = _BusyBlinkStick(_Clock(), mode=0)
        strip = self.strip_with(device)
        strip.show()
        self.assertEqual(device.mode, 2)
        self.assertEqual(device.stalls, 0)
        self.assertEqual(len(device.frames), 1)

    def test_mode_is_not_rewritten_when_already_addressable(self):
        device = _BusyBlinkStick(_Clock(), mode=2)
        self.strip_with(device)
        self.assertEqual(device.mode_writes, 0)

    def test_back_to_back_frames_are_spaced(self):
        device = _BusyBlinkStick(_Clock(), mode=2)
        strip = self.strip_with(device)
        for _ in range(5):
            strip.show()
        self.assertEqual((len(device.frames), device.stalls), (5, 0))

    def test_one_stalled_frame_is_retried_without_reconnecting(self):
        device = _BusyBlinkStick(_Clock(), mode=2)
        strip = self.strip_with(device)
        device.fail_next = 1
        strip.show()
        self.assertEqual((len(device.frames), device.stalls), (1, 1))

    def test_a_frame_that_fails_twice_is_raised_for_the_reconnect_path(self):
        device = _BusyBlinkStick(_Clock(), mode=2)
        strip = self.strip_with(device)
        device.fail_next = 2
        with self.assertRaises(OSError):
            strip.show()
        strip.show()  # the next frame, after the gap, goes through
        self.assertEqual(len(device.frames), 1)


# --------------------------------------------------------------------------- Aurora and palettes


class AuroraTests(unittest.TestCase):
    def setUp(self):
        self.bus = use_bus(self, aurora)
        aurora._generated_palette_cache.clear()
        self.addCleanup(aurora._generated_palette_cache.clear)

    def publish_art(self, prefix, rgb, seq=1):
        self.bus.values.update({
            f"{prefix}/art_valid": 1, f"{prefix}/art_width": 48, f"{prefix}/art_height": 48,
            f"{prefix}/art_seq": seq, f"{prefix}/art_rgb": solid_art(rgb),
        })

    def test_bluetooth_and_unknown_sources_use_the_static_palette(self):
        self.publish_art("/plex", (200, 30, 30))
        self.assertIsNone(aurora.read_dynamic_palette_for_source(aurora.MEDIA_SOURCE_PLEX + 1))
        self.assertIsNone(aurora.read_dynamic_palette_for_source(0))

    def test_plex_prefers_ultrablur_then_falls_back_to_artwork(self):
        self.publish_art("/plex", (200, 30, 30))
        for key in ("tl", "tr", "bl", "br"):
            self.bus.values[f"/album/ultra/{key}_rgba"] = [0.0, 0.0, 1.0, 1.0]
        self.bus.values["/album/ultra/valid"] = 1
        self.assertEqual(aurora.read_dynamic_palette_for_source(aurora.MEDIA_SOURCE_PLEX)[0], (0.0, 0.0, 1.0))
        self.bus.values["/album/ultra/valid"] = 0
        red = aurora.read_dynamic_palette_for_source(aurora.MEDIA_SOURCE_PLEX)[0]
        self.assertGreater(red[0], red[2])

    def test_local_media_uses_mpris_artwork(self):
        self.publish_art("/mpris", (20, 180, 40))
        green = aurora.read_dynamic_palette_for_source(aurora.MEDIA_SOURCE_LOCAL)[0]
        self.assertGreater(green[1], green[0])

    def test_missing_or_invalid_artwork_is_not_a_crash(self):
        self.assertIsNone(aurora.read_generated_art_palette("/mpris"))
        self.bus.values.update({"/mpris/art_valid": 1, "/mpris/art_width": 0, "/mpris/art_height": 48})
        self.assertIsNone(aurora.read_generated_art_palette("/mpris"))

    def test_led_lane_dims_with_brightness_but_ui_lane_does_not(self):
        source = [(1.0, 0.0, 0.0)] * 4
        aurora.publish_theme(aurora.transform_dynamic(source, 0.5, 0.0),
                             aurora.transform_dynamic(source, 0.5, 1.0, 0.45), True)
        self.assertEqual(self.bus.values["/theme/ultra/tl_rgba"][:3], [0.0, 0.0, 0.0])
        self.assertGreater(self.bus.values["/theme/ui/tl_rgba"][0], 0.9)
        self.assertEqual(self.bus.get_int("/theme/dynamic_active"), 1)
        self.assertEqual(self.bus.get_int("/theme/palette_seq"), 1)

    def test_static_palette_follows_hue_and_brightness_controls(self):
        palette = aurora.static_palette(0.0, 0.5, 0.5, dict(aurora.DEFAULTS))
        self.assertEqual(len(palette), 4)
        self.assertTrue(all(max(rgb) <= 0.5 + 1e-9 for rgb in palette))

    def test_theme_requires_exactly_four_colours(self):
        with self.assertRaises(ValueError):
            aurora.publish_theme([(0, 0, 0)] * 3, [(0, 0, 0)] * 4, False)


class ArtworkPaletteContractTests(unittest.TestCase):
    def test_solid_cover_yields_its_colour_as_dominant(self):
        palette = artwork_palette.extract_palette(solid_art((10, 120, 200), 8), 8, 8)
        self.assertEqual(palette.dominant, (10, 120, 200))
        self.assertEqual(len(palette.output_colours()), 4)

    def test_short_pixel_buffer_is_rejected(self):
        with self.assertRaises(ValueError):
            artwork_palette.extract_palette([0] * 10, 8, 8)

    def test_output_policy_needs_four_roles(self):
        with self.assertRaises(ValueError):
            artwork_palette.normalise_output_colours([(0.0, 0.0, 0.0)] * 3)


if __name__ == "__main__":
    unittest.main()
