"""Bluetooth LE support for the LX-D8 / BH-01 printer family."""

import asyncio
import binascii
import math
import re
import secrets

import cat_printer as cat

CHAR_TX = "0000ffe1-0000-1000-8000-00805f9b34fb"
CHAR_RX = "0000ffe2-0000-1000-8000-00805f9b34fb"
KNOWN_NAME = re.compile(r"^LX-D0?[1-9]$", re.I)


def image_packets(image):
    if image.mode != "1" or image.width != 384:
        raise ValueError("Dolewa images must be 384 pixels wide and monochrome")
    raster = bytes(value ^ 0xff for value in image.tobytes())
    count = (len(raster) + 95) // 96
    if not 1 <= count <= 65535:
        raise ValueError("Dolewa print must contain between 1 and 65535 image packets")
    return [b"\x55" + index.to_bytes(2, "big") + raster[offset:offset + 96].ljust(96, b"\0") + b"\0"
            for index, offset in enumerate(range(0, len(raster), 96))]


async def scan(timeout=6):
    return await cat.scan(timeout, name_pattern=KNOWN_NAME, use_cat_services=False)


def validate_settings(darkness, delay):
    if isinstance(darkness, bool) or not isinstance(darkness, int) or not 1 <= darkness <= 5:
        raise ValueError("Dolewa darkness must be an integer from 1 to 5.")
    if isinstance(delay, bool) or not isinstance(delay, (int, float)) or not 0 <= delay <= 0.5 or not math.isfinite(delay):
        raise ValueError("Dolewa packet delay must be between 0 and 0.5 seconds.")


async def print_image(address, image, progress=None, log=None, cancel_event=None, client_factory=None,
                      darkness=3, delay=0.02):
    validate_settings(darkness, delay)
    packets = image_packets(image)
    progress = progress or (lambda pct, msg: None)
    log = log or (lambda text: None)
    if client_factory is None:
        from bleak import BleakClient
        client_factory = lambda addr: BleakClient(addr, timeout=20.0)

    client = client_factory(address)
    notifications = asyncio.Queue()

    def receive(_sender, data):
        notifications.put_nowait(bytes(data))

    async def write(data):
        characteristic = client.services.get_characteristic(CHAR_TX)
        if characteristic is None:
            raise RuntimeError("Dolewa write characteristic not found.")
        properties = characteristic.properties
        if "write-without-response" in properties:
            response = False
            size = min(100, characteristic.max_write_without_response_size)
        elif "write" in properties:
            response = True
            size = min(100, max(1, client.mtu_size - 3))
        else:
            raise RuntimeError("Dolewa characteristic does not support writing.")
        if size < 1:
            raise RuntimeError("Dolewa Bluetooth write size is invalid.")
        for offset in range(0, len(data), size):
            await client.write_gatt_char(characteristic, data[offset:offset + size], response=response)

    async def wait_for(predicate, label, timeout=5):
        nonlocal delay
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise RuntimeError(f"Timed out waiting for Dolewa {label}.")
            try:
                message = await asyncio.wait_for(notifications.get(), remaining)
            except asyncio.TimeoutError as exc:
                raise RuntimeError(f"Timed out waiting for Dolewa {label}.") from exc
            if message[:2] == b"\x5a\x07" and len(message) >= 3:
                delay = min(message[2] / 1000, 0.5)
            if predicate(message):
                return message

    async def query(data, predicate, label, timeout=5):
        await write(data)
        return await wait_for(predicate, label, timeout)

    progress(0, "Connecting over Bluetooth LE...")
    await client.connect()
    try:
        await client.start_notify(CHAR_RX, receive)
        status = await query(b"\x5a\x01\x00", lambda m: m.startswith(b"\x5a\x01"), "status")
        try:
            mac = status[4:10] if len(status) >= 10 else bytes.fromhex(address.replace(":", "").replace("-", ""))
        except ValueError as exc:
            raise RuntimeError("Dolewa printer MAC address is unavailable.") from exc
        if len(mac) != 6:
            raise RuntimeError("Dolewa printer MAC address is unavailable.")
        challenge = bytes(secrets.randbelow(254) + 1 for _ in range(10))
        checksums = [binascii.crc_hqx(bytes([value]) + mac, 0) for value in challenge]
        low = bytes(value & 255 for value in checksums)
        high = bytes(value >> 8 for value in checksums)
        await query(b"\x5a\x0a" + challenge, lambda m: m.startswith(b"\x5a\x0a" + low), "challenge")
        await query(b"\x5a\x0b" + high, lambda m: m.startswith(b"\x5a\x0b\x01"), "verification")
        if status[2:4] == b"\x00\x03":
            darkness_code = ((darkness - 1) * 6 + 2) // 4
            await write(b"\x5a\x0c" + bytes([darkness_code]))
        elif darkness != 3:
            log("WARNING: This printer did not report darkness control; the selected darkness was not applied.")
        log("Dolewa printer verified.")
        total = len(packets).to_bytes(2, "big")
        await write(b"\x5a\x04" + total + b"\x00\x00")
        index = 0
        retries = 0
        ready = False

        def handle_transfer_notification(message):
            nonlocal delay, index, retries, ready
            if message[:2] == b"\x5a\x07" and len(message) >= 3:
                delay = min(message[2] / 1000, 0.5)
            elif message[:2] == b"\x5a\x05" and len(message) >= 4:
                retries += 1
                if retries > 10:
                    raise RuntimeError("Dolewa printer requested too many packet retries.")
                requested = int.from_bytes(message[2:4], "big")
                index = min(index, max(0, min(requested - 1, len(packets) - 1)))
                ready = False
                log(f"Printer requested retransmission from packet {index + 1}.")
            elif message.startswith(b"\x5a\x06") and index == len(packets):
                ready = True

        while True:
            if cancel_event is not None and cancel_event.is_set():
                log("Cancelled; part of the image may already have been sent.")
                return False
            while not notifications.empty():
                handle_transfer_notification(notifications.get_nowait())
            if ready and index == len(packets):
                break
            if index < len(packets):
                previous_delay = delay
                await asyncio.sleep(delay)
                while not notifications.empty():
                    handle_transfer_notification(notifications.get_nowait())
                if cancel_event is not None and cancel_event.is_set():
                    continue
                if delay > previous_delay:
                    continue
                await write(packets[index])
                index += 1
                progress(int(index * 100 / len(packets)), f"Sending image packet {index}/{len(packets)}")
            else:
                message = await wait_for(lambda m: (m.startswith(b"\x5a\x05") and len(m) >= 4)
                                         or m.startswith(b"\x5a\x06"),
                                         "image transfer confirmation", 10)
                handle_transfer_notification(message)
        await query(b"\x5a\x04" + total + b"\x01",
                    lambda m: m.startswith(b"\x5a\x04" + total + b"\x01"),
                    "print completion", 10)
        return True
    finally:
        await client.disconnect()
