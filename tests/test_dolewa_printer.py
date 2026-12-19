import asyncio
import binascii
import base64
import io
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

import dolewa_printer as dolewa
import orgbro_x3_studio as studio


class Characteristic:
    max_write_without_response_size = 100
    properties = ["write-without-response"]


class FakePrinter:
    def __init__(self, retry=False, bad_challenge=False, bad_footer=False, darkness_supported=True):
        self.services = self
        self.characteristic = Characteristic()
        self.handler = None
        self.connected = False
        self.writes = []
        self.retry = retry
        self.bad_challenge = bad_challenge
        self.bad_footer = bad_footer
        self.darkness_supported = darkness_supported
        self.total = 0
        self.received = 0
        self.mtu_size = 103

    def get_characteristic(self, uuid):
        assert uuid == dolewa.CHAR_TX
        return self.characteristic

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def start_notify(self, char, handler):
        assert char == dolewa.CHAR_RX
        self.handler = handler

    def notify(self, data):
        self.handler(None, data)

    async def write_gatt_char(self, char, data, response=False):
        assert char is self.characteristic
        assert response == ("write-without-response" not in self.characteristic.properties)
        data = bytes(data)
        self.writes.append(data)
        if data == b"\x5a\x01\x00":
            self.notify(b"\x5a\x01\x00" + (b"\x03" if self.darkness_supported else b"\x00") +
                        bytes.fromhex("c0 00 00 00 04 60"))
        elif data.startswith(b"\x5a\x0a"):
            low = bytes(binascii.crc_hqx(bytes([x]) + bytes.fromhex("c00000000460"), 0) & 255 for x in data[2:])
            self.notify(b"\x5a\x0a" + (bytes(len(low)) if self.bad_challenge else low))
        elif data.startswith(b"\x5a\x0b"):
            self.notify(b"\x5a\x0b\x01")
        elif data.startswith(b"\x5a\x04") and len(data) == 6:
            self.total = int.from_bytes(data[2:4], "big")
        elif data.startswith(b"\x55"):
            self.received += 1
            if self.retry:
                self.retry = False
                self.received = 0
                self.notify(b"\x5a\x05\x00\x01")
            elif self.received == self.total:
                self.notify(b"\x5a\x06\x00")
        elif data.startswith(b"\x5a\x04") and len(data) == 5:
            self.notify(data if not self.bad_footer else b"\x5a\x04\x00\x00\x01")


class DolewaTests(unittest.TestCase):
    def image(self):
        image = Image.new("1", (384, 3), 1)
        image.putpixel((0, 0), 0)
        image.putpixel((1, 1), 0)
        return image

    def test_packets_preserve_msb_order_and_pad_odd_height(self):
        packets = dolewa.image_packets(self.image())
        self.assertEqual(len(packets), 2)
        self.assertEqual(packets[0][:4], b"\x55\x00\x00\x80")
        self.assertEqual(packets[0][51], 0x40)
        self.assertEqual(packets[1], b"\x55\x00\x01" + bytes(97))
        self.assertTrue(dolewa.KNOWN_NAME.fullmatch("LX-D8"))
        self.assertFalse(dolewa.KNOWN_NAME.fullmatch("LX-D80"))

    def test_handshake_retry_and_completion(self):
        printer = FakePrinter(retry=True)
        with patch.object(dolewa.secrets, "randbelow", return_value=0):
            done = asyncio.run(dolewa.print_image("AA:BB:CC:DD:EE:FF", self.image(),
                                                  client_factory=lambda _: printer))
        self.assertTrue(done)
        self.assertFalse(printer.connected)
        packets = [p for p in printer.writes if p.startswith(b"\x55")]
        self.assertEqual([p[1:3] for p in packets], [b"\0\0", b"\0\0", b"\0\1"])
        self.assertEqual(printer.writes[-1], bytes.fromhex("5a 04 00 02 01"))

    def test_writes_are_split_for_small_ble_payloads(self):
        class SmallMtuPrinter(FakePrinter):
            def __init__(self):
                super().__init__()
                self.characteristic.max_write_without_response_size = 20
                self.partial = bytearray()
                self.chunks = []

            async def write_gatt_char(self, char, data, response=False):
                self.chunks.append(bytes(data))
                if self.partial or data.startswith(b"\x55"):
                    self.partial.extend(data)
                    if len(self.partial) < 100:
                        return
                    data = bytes(self.partial)
                    self.partial.clear()
                await super().write_gatt_char(char, data, response)

        printer = SmallMtuPrinter()
        done = asyncio.run(dolewa.print_image("C0:00:00:00:04:60", self.image(),
                                              client_factory=lambda _: printer))
        self.assertTrue(done)
        self.assertTrue(all(len(chunk) <= 20 for chunk in printer.chunks))
        self.assertEqual(len([p for p in printer.writes if p.startswith(b"\x55")]), 2)

    def test_write_with_response_characteristic(self):
        printer = FakePrinter()
        printer.characteristic.properties = ["write"]
        done = asyncio.run(dolewa.print_image("C0:00:00:00:04:60", self.image(),
                                              client_factory=lambda _: printer))
        self.assertTrue(done)

    def test_scan_uses_lx_name_matching_not_cat_service_matching(self):
        with patch.object(dolewa.cat, "scan", new_callable=AsyncMock, return_value=[]) as scan:
            asyncio.run(dolewa.scan(6))
        self.assertEqual(scan.await_args.kwargs["name_pattern"], dolewa.KNOWN_NAME)
        self.assertFalse(scan.await_args.kwargs["use_cat_services"])

    def test_api_routes_dolewa_separately_from_x3_and_cat(self):
        with tempfile.TemporaryDirectory() as data_dir:
            api = studio.StudioApi(data_dir=data_dir)
            with patch.object(api, "_print_dolewa", return_value={"ok": True}) as send:
                self.assertEqual(api.print({"printer": "dolewa"}), {"ok": True})
            send.assert_called_once_with({"printer": "dolewa"})

    def test_darkness_capability_and_packet_delay_hint(self):
        class HintPrinter(FakePrinter):
            async def write_gatt_char(self, char, data, response=False):
                await super().write_gatt_char(char, data, response)
                if data.startswith(b"\x55") and self.received == 1:
                    self.notify(b"\x5a\x07\x78")

        printer = HintPrinter()
        with patch.object(dolewa.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            asyncio.run(dolewa.print_image("C0:00:00:00:04:60", self.image(),
                                           client_factory=lambda _: printer, darkness=5, delay=0.07))
        self.assertIn(b"\x5a\x0c\x06", printer.writes)
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [0.07, 0.12])

        printer = FakePrinter(darkness_supported=False)
        log = []
        asyncio.run(dolewa.print_image("C0:00:00:00:04:60", self.image(),
                                       client_factory=lambda _: printer, darkness=1, log=log.append))
        self.assertFalse(any(packet.startswith(b"\x5a\x0c") for packet in printer.writes))
        self.assertTrue(any("darkness was not applied" in line for line in log))

    def test_retry_behind_status_notifications_is_handled_before_next_packet(self):
        class BusyPrinter(FakePrinter):
            def __init__(self):
                super().__init__()
                self.requested = False

            async def write_gatt_char(self, char, data, response=False):
                await super().write_gatt_char(char, data, response)
                if data.startswith(b"\x55") and not self.requested:
                    self.requested = True
                    self.received = 0
                    self.notify(b"\x5a\x02\x00")
                    self.notify(b"\x5a\x02\x00")
                    self.notify(b"\x5a\x05\x00\x01")

        printer = BusyPrinter()
        done = asyncio.run(dolewa.print_image("C0:00:00:00:04:60", self.image(),
                                              client_factory=lambda _: printer, delay=0))
        self.assertTrue(done)
        packets = [packet[1:3] for packet in printer.writes if packet.startswith(b"\x55")]
        self.assertEqual(packets, [b"\0\0", b"\0\0", b"\0\1"])

    def test_header_delay_hint_is_applied_before_first_image_packet(self):
        class SlowStartPrinter(FakePrinter):
            async def write_gatt_char(self, char, data, response=False):
                await super().write_gatt_char(char, data, response)
                if data.startswith(b"\x5a\x04") and len(data) == 6:
                    self.notify(b"\x5a\x07\x78")

        printer = SlowStartPrinter()
        with patch.object(dolewa.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            asyncio.run(dolewa.print_image("C0:00:00:00:04:60", self.image(),
                                           client_factory=lambda _: printer, delay=0.03))
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [0.12, 0.12])

    def test_retry_queued_after_ready_is_processed_before_footer(self):
        class LateRetryPrinter(FakePrinter):
            def __init__(self):
                super().__init__()
                self.requested = False

            async def write_gatt_char(self, char, data, response=False):
                await super().write_gatt_char(char, data, response)
                if data.startswith(b"\x55") and self.received == self.total and not self.requested:
                    self.requested = True
                    self.received = 0
                    self.notify(b"\x5a\x05\x00\x01")

        printer = LateRetryPrinter()
        done = asyncio.run(dolewa.print_image("C0:00:00:00:04:60", self.image(),
                                              client_factory=lambda _: printer, delay=0))
        self.assertTrue(done)
        packets = [packet[1:3] for packet in printer.writes if packet.startswith(b"\x55")]
        self.assertEqual(packets, [b"\0\0", b"\0\1", b"\0\0", b"\0\1"])

    def test_pacing_hint_during_delay_is_respected_without_status_starvation(self):
        printer = FakePrinter()
        delays = []

        async def sleep(delay):
            delays.append(delay)
            if len(delays) > 3:
                self.fail("Status notifications prevented image packets from being sent")
            printer.notify(b"\x5a\x01\x00\x03")
            if len(delays) == 1:
                printer.notify(b"\x5a\x07\x78")

        with patch.object(dolewa.asyncio, "sleep", side_effect=sleep):
            done = asyncio.run(dolewa.print_image("C0:00:00:00:04:60", self.image(),
                                                  client_factory=lambda _: printer, delay=0.03))
        self.assertTrue(done)
        self.assertEqual(delays, [0.03, 0.12, 0.12])

    def test_retry_arriving_during_delay_is_processed_before_next_write(self):
        printer = FakePrinter()
        calls = 0

        async def sleep(_delay):
            nonlocal calls
            calls += 1
            if calls == 2:
                printer.received = 0
                printer.notify(b"\x5a\x05\x00\x01")

        with patch.object(dolewa.asyncio, "sleep", side_effect=sleep):
            done = asyncio.run(dolewa.print_image("C0:00:00:00:04:60", self.image(),
                                                  client_factory=lambda _: printer))
        self.assertTrue(done)
        packets = [packet[1:3] for packet in printer.writes if packet.startswith(b"\x55")]
        self.assertEqual(packets, [b"\0\0", b"\0\0", b"\0\1"])

    def test_api_passes_settings_to_printer_and_rejects_invalid_values(self):
        data = io.BytesIO()
        self.image().save(data, format="PNG")
        image = "data:image/png;base64," + base64.b64encode(data.getvalue()).decode()
        with tempfile.TemporaryDirectory() as data_dir:
            api = studio.StudioApi(data_dir=data_dir)
            for field, value in (("darkness", 6), ("delay", -1), ("delay", float("nan"))):
                result = api.print({"printer": "dolewa", "address": "test", "image": image, field: value})
                self.assertIn("error", result)

            completed = threading.Event()
            class Worker:
                def run(self, coro):
                    try:
                        return asyncio.run(coro)
                    finally:
                        completed.set()
            with patch.object(api, "_ble_worker", return_value=Worker()), \
                    patch.object(dolewa, "print_image", new_callable=AsyncMock, return_value=True) as send:
                result = api.print({"printer": "dolewa", "address": "test", "image": image,
                                    "darkness": 4, "delay": 0.08})
                self.assertTrue(result["ok"])
                self.assertTrue(completed.wait(2))
                self.assertEqual(send.await_args.kwargs["darkness"], 4)
                self.assertEqual(send.await_args.kwargs["delay"], 0.08)

    def test_wrong_challenge_and_footer_fail(self):
        async def fast_wait_for(awaitable, timeout):
            return await original_wait_for(awaitable, min(timeout, 0.01))

        original_wait_for = asyncio.wait_for
        for kwargs in ({"bad_challenge": True}, {"bad_footer": True}):
            printer = FakePrinter(**kwargs)
            with self.subTest(kwargs=kwargs), patch.object(dolewa.asyncio, "wait_for", fast_wait_for):
                with self.assertRaisesRegex(RuntimeError, "Timed out"):
                    asyncio.run(dolewa.print_image("C0:00:00:00:04:60", self.image(),
                                                    client_factory=lambda _: printer))
            self.assertFalse(printer.connected)
            if kwargs.get("bad_challenge"):
                self.assertFalse(any(p.startswith(b"\x55") for p in printer.writes))

    def test_cancel_does_not_send_footer(self):
        printer = FakePrinter()
        cancel = threading.Event()
        cancel.set()
        done = asyncio.run(dolewa.print_image("C0:00:00:00:04:60", self.image(),
                                              cancel_event=cancel, client_factory=lambda _: printer))
        self.assertFalse(done)
        self.assertFalse(any(p.startswith(b"\x55") for p in printer.writes))
        self.assertNotIn(bytes.fromhex("5a 04 00 02 01"), printer.writes)


if __name__ == "__main__":
    unittest.main()
