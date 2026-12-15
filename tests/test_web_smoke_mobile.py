"""Offline checks for the physical Chrome smoke path and its actual frame probe."""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from scripts import run_web_smoke as smoke


def settings(*args):
    with patch.object(sys, "argv", ["smoke", *args]):
        return smoke.parse_args()


class DeviceSmokeTests(unittest.IsolatedAsyncioTestCase):
    def test_device_run_cannot_claim_pinned_desktop_evidence(self):
        args = settings("--android-usb")
        self.assertTrue(args.headed)
        self.assertNotEqual(args.evidence_name, settings().evidence_name)
        for extra in (("--browser", "firefox"), ("--browser-toolchain-receipt", "receipt.json"),
                      ("--mode", "rollback")):
            with self.subTest(extra=extra), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                settings("--android-usb", *extra)

    async def test_only_our_tab_and_mappings_are_closed_on_failure(self):
        page = AsyncMock()
        browser = Mock(contexts=[Mock(new_page=AsyncMock(return_value=page))], version="132")
        playwright = Mock()
        playwright.chromium.connect_over_cdp = AsyncMock(return_value=browser)
        with patch.object(smoke, "adb", side_effect=["", "54001", "8", "test", "", ""]) as adb:
            with self.assertRaisesRegex(RuntimeError, "capture failed"):
                async with contextlib.AsyncExitStack() as cleanup:
                    tab, version, device = await smoke.open_page(
                        playwright, settings("--android-usb"), 54002, cleanup
                    )
                    self.assertIs(tab, page)
                    self.assertEqual(version, "132")
                    self.assertEqual(device["transport"], "android_usb")
                    raise RuntimeError("capture failed")
        browser.contexts[0].new_page.assert_awaited_once_with()
        page.close.assert_awaited_once_with()
        browser.close.assert_not_called()
        self.assertEqual(adb.call_args_list[0], call("reverse", "--no-rebind", "tcp:54002", "tcp:54002"))
        self.assertEqual(adb.call_args_list[-2:], [
            call("forward", "--remove", "tcp:54001"), call("reverse", "--remove", "tcp:54002"),
        ])

    async def test_an_occupied_port_is_left_intact(self):
        with patch.object(smoke, "adb", side_effect=OSError("busy")) as adb:
            with self.assertRaises(OSError):
                async with contextlib.AsyncExitStack() as cleanup:
                    await smoke.open_page(Mock(), settings("--android-usb"), 54002, cleanup)
        adb.assert_called_once_with("reverse", "--no-rebind", "tcp:54002", "tcp:54002")

    @unittest.skipUnless(shutil.which("node"), "Node is needed to exercise browser JavaScript")
    def test_frame_probe_counts_geometry_and_excludes_the_status_panel(self):
        # Exercise the browser expression with a bottom-up readback, including
        # the physical phone's backing buffer and a context loss.
        program = "const probe = " + smoke.FRAME_PROBE + ";\n" + r"""
        const requestAnimationFrame = callback => callback();
        const canvas = { getContext: () => gl, toDataURL: () => "" };
        const document = { querySelector: () => canvas, createElement: () => canvas };
        const navigator = { userAgent: "fixture" };
        const gl = {
            getParameter() {}, getExtension() {}, putImageData() {},
            NO_ERROR: 0, getError: () => 0, isContextLost: () => false,
            createImageData: (w, h) => ({ data: new Uint8Array(4*w*h) }),
            readPixels(x, y, w, h, format, type, bytes) {
                const fill = (row, col, width, height) => {
                    for (let i = row; i < row + height; i++) {
                        const start = ((h - i - 1) * w + col) * 4;
                        bytes.fill(255, start, start + 4 * width);
                    }
                };
                fill(238, 18, 456, 104);
                if (this.geometry) fill(h / 2, w / 2, 32, 32);
            },
        };
        (async () => {
            const counts = [];
            for (const [w, h] of [[640, 360], [1440, 2072], [2072, 1440]]) {
                for (const geometry of [false, true]) {
                    Object.assign(gl, { drawingBufferWidth: w, drawingBufferHeight: h, geometry });
                    counts.push((await probe()).terrain_pixel_count);
                }
            }
            gl.isContextLost = () => true;
            counts.push((await probe()).ok);
            console.log(JSON.stringify(counts));
        })();
        """
        result = subprocess.run(["node", "-e", program], check=True, capture_output=True, timeout=15)
        self.assertEqual(json.loads(result.stdout), [0, 1024, 0, 1024, 0, 1024, False])
