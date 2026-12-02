import asyncio
import logging
from typing import Any, Callable, List

import async_timeout
from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    establish_connection,
)
from cryptography.exceptions import InvalidSignature
from bluetti_bt_lib import DeviceReader as BaseDeviceReader
from bluetti_bt_lib import DeviceReaderConfig
from bluetti_bt_lib.base_devices import BluettiDevice
from bluetti_bt_lib.bluetooth.encryption import Message, MessageType
from bluetti_bt_lib.const import NOTIFY_UUID, WRITE_UUID
from bluetti_bt_lib.registers import ReadableRegisters

try:
    from bleak_retry_connector import close_stale_connections_by_address
except ImportError:
    close_stale_connections_by_address = None

CONNECT_ATTEMPTS_PER_OPERATION = 1


class DeviceReader(BaseDeviceReader):
    def __init__(
        self,
        mac: str,
        bluetti_device: BluettiDevice,
        future_builder_method: Callable[[], asyncio.Future[Any]],
        config: DeviceReaderConfig = DeviceReaderConfig(),
        lock: asyncio.Lock = asyncio.Lock(),
        ble_client: BleakClient | None = None,
        ble_device_callback: Callable[[], BLEDevice | None] | None = None,
    ):
        super().__init__(
            mac,
            bluetti_device,
            future_builder_method,
            config,
            lock,
            ble_client,
        )
        self.ble_device_callback = ble_device_callback
        self.logger = logging.getLogger(
            f"{__name__}.{self.mac.replace(':', '_')}"
        )

    def _reset_encryption_state(self) -> None:
        self.encryption.reset()
        self.encryption.unsecure_aes_key = None
        self.encryption.unsecure_aes_iv = None
        self.encrypted_buffer.clear()
        self.notify_future = None

    async def read(
        self,
        only_registers: List[ReadableRegisters] | None = None,
        raw: bool = False,
    ) -> dict | None:
        registers = self.bluetti_device.get_polling_registers()
        pack_registers = self.bluetti_device.get_pack_polling_registers()

        if only_registers is not None:
            registers = only_registers
            pack_registers = []

        parsed_data: dict = {}
        read_failed = False

        self.logger.debug("Reading device registers")

        async with self.polling_lock:
            try:
                async with async_timeout.timeout(self.config.timeout):
                    self.logger.debug("Searching for device")

                    if self.ble_client:
                        self.device = None
                    elif self.ble_device_callback:
                        self.device = self.ble_device_callback()
                    else:
                        self.device = await BleakScanner.find_device_by_address(
                            self.mac,
                            timeout=5,
                        )

                    if not self.ble_client and self.device is None:
                        self.logger.error("Device not found")
                        read_failed = True
                    else:
                        self.logger.debug("Connecting to device")

                        if self.ble_client:
                            self.client = self.ble_client
                        else:
                            self.client = await establish_connection(
                                BleakClientWithServiceCache,
                                self.device,
                                self.device.name or "Unknown Device",
                                max_attempts=CONNECT_ATTEMPTS_PER_OPERATION,
                                ble_device_callback=self.ble_device_callback,
                            )

                        self.logger.debug("Connected to device")

                        await self.client.start_notify(
                            NOTIFY_UUID,
                            self._notification_handler,
                        )
                        self.has_notifier = True

                        self.logger.debug("Notification handler setup complete")

                        while (
                            self.config.use_encryption
                            and not self.encryption.is_ready_for_commands
                        ):
                            await asyncio.sleep(5)
                            self.logger.debug(
                                "Encryption handshake not finished yet"
                            )

                        for register in registers:
                            body = register.parse_response(
                                await self._async_send_command(register)
                            )

                            if raw:
                                parsed_data[register.starting_address] = body
                            else:
                                parsed_data.update(
                                    self.bluetti_device.parse(
                                        register.starting_address,
                                        body,
                                    )
                                )

                        for pack in range(
                            1,
                            self.bluetti_device.max_packs + 1,
                        ):
                            await self._async_send_command(
                                self.bluetti_device.get_pack_selector(pack)
                            )
                            await asyncio.sleep(3)

                            for register in pack_registers:
                                body = register.parse_response(
                                    await self._async_send_command(register)
                                )

                                if raw:
                                    parsed_data[
                                        register.starting_address
                                    ] = body
                                else:
                                    parsed_data.update(
                                        self.bluetti_device.parse(
                                            register.starting_address,
                                            body,
                                            pack_num=pack,
                                        )
                                    )
            except TimeoutError:
                self.logger.warning("Timeout")
                read_failed = True
            except BleakError as err:
                self.logger.warning("Bleak error: %s", err)
                read_failed = True
            except Exception as err:
                self.logger.warning("Unknown error: %s", err)
                read_failed = True
            finally:
                if self.has_notifier and self.client:
                    try:
                        await self.client.stop_notify(NOTIFY_UUID)
                    except Exception as err:
                        self.logger.debug(
                            "Failed to stop notifier: %s",
                            err,
                        )
                    self.has_notifier = False

                if self.client:
                    try:
                        await self.client.disconnect()
                    except Exception as err:
                        self.logger.debug(
                            "Failed to disconnect from device: %s",
                            err,
                        )
                    self.client = None

                self._reset_encryption_state()

                if (
                    read_failed
                    and not self.ble_client
                    and close_stale_connections_by_address is not None
                ):
                    try:
                        await close_stale_connections_by_address(self.mac)
                    except Exception as err:
                        self.logger.debug(
                            "Failed to close stale connections: %s",
                            err,
                        )

        if read_failed or not parsed_data:
            return None

        return parsed_data

    async def write(self, field: str, value: Any) -> bool:
        command = self.bluetti_device.build_write_command(field, value)

        if command is None:
            self.logger.error("Field is not writeable: %s", field)
            return False

        write_succeeded = False
        write_failed = False

        async with self.polling_lock:
            try:
                async with async_timeout.timeout(self.config.timeout):
                    if self.ble_client:
                        self.device = None
                    elif self.ble_device_callback:
                        self.device = self.ble_device_callback()
                    else:
                        self.device = await BleakScanner.find_device_by_address(
                            self.mac,
                            timeout=5,
                        )

                    if not self.ble_client and self.device is None:
                        self.logger.error("Device not found")
                        write_failed = True
                    else:
                        if self.ble_client:
                            self.client = self.ble_client
                        else:
                            self.client = await establish_connection(
                                BleakClientWithServiceCache,
                                self.device,
                                self.device.name or "Unknown Device",
                                max_attempts=CONNECT_ATTEMPTS_PER_OPERATION,
                                ble_device_callback=self.ble_device_callback,
                            )

                        await self.client.start_notify(
                            NOTIFY_UUID,
                            self._notification_handler,
                        )
                        self.has_notifier = True

                        while (
                            self.config.use_encryption
                            and not self.encryption.is_ready_for_commands
                        ):
                            await asyncio.sleep(1)

                        response = await self._async_send_command(command)
                        if command.is_exception_response(response):
                            self.logger.error(
                                "Device rejected write to %s",
                                field,
                            )
                        elif not command.is_valid_response(response):
                            self.logger.error(
                                "Invalid write response for %s",
                                field,
                            )
                        elif (
                            len(response) != command.response_size()
                            or response != bytes(command)
                        ):
                            self.logger.error(
                                "Write acknowledgement did not match %s",
                                field,
                            )
                        else:
                            write_succeeded = True
            except TimeoutError:
                self.logger.warning("Write timed out")
                write_failed = True
            except BleakError as err:
                self.logger.warning("Bleak write error: %s", err)
                write_failed = True
            except Exception as err:
                self.logger.warning("Unknown write error: %s", err)
                write_failed = True
            finally:
                if self.has_notifier and self.client:
                    try:
                        await self.client.stop_notify(NOTIFY_UUID)
                    except Exception as err:
                        self.logger.debug(
                            "Failed to stop notifier: %s",
                            err,
                        )
                    self.has_notifier = False

                if self.client:
                    try:
                        await self.client.disconnect()
                    except Exception as err:
                        self.logger.debug(
                            "Failed to disconnect from device: %s",
                            err,
                        )
                    self.client = None

                self._reset_encryption_state()

                if (
                    write_failed
                    and not self.ble_client
                    and close_stale_connections_by_address is not None
                ):
                    try:
                        await close_stale_connections_by_address(self.mac)
                    except Exception as err:
                        self.logger.debug(
                            "Failed to close stale connections: %s",
                            err,
                        )

        return write_succeeded

    async def _notification_handler(self, _: int, data: bytearray):
        self.logger.debug("Got new data (%d bytes)", len(data))

        if self.config.use_encryption is True:
            message = Message(data)

            if message.is_pre_key_exchange:
                message.verify_checksum()

                if message.type == MessageType.CHALLENGE:
                    challenge_response = self.encryption.msg_challenge(message)
                    await self.client.write_gatt_char(
                        WRITE_UUID,
                        challenge_response,
                    )
                    return

                if message.type == MessageType.CHALLENGE_ACCEPTED:
                    self.logger.debug("Challenge accepted")
                    return

                return

            if self.encryption.unsecure_aes_key is None:
                self.logger.error(
                    "Received encrypted message before key initialization"
                )
                return

            self.encrypted_buffer.extend(data)
            expected_len = self._calculate_expected_encrypted_length(
                self.encrypted_buffer
            )

            if expected_len is None:
                return

            if len(self.encrypted_buffer) < expected_len:
                self.logger.debug(
                    "Buffering fragment: %d/%d bytes",
                    len(self.encrypted_buffer),
                    expected_len,
                )
                return

            complete_message = bytes(self.encrypted_buffer[:expected_len])

            if len(self.encrypted_buffer) > expected_len:
                self.encrypted_buffer = self.encrypted_buffer[expected_len:]
            else:
                self.encrypted_buffer.clear()

            key, iv = self.encryption.getKeyIv()

            try:
                decrypted = Message(
                    self.encryption.aes_decrypt(complete_message, key, iv)
                )
            except ValueError as err:
                self.logger.error("Decryption failed: %s", err)
                self.encrypted_buffer.clear()
                return

            if decrypted.is_pre_key_exchange:
                decrypted.verify_checksum()

                try:
                    message_type = decrypted.type
                except ValueError:
                    self.logger.warning("Unknown key exchange message type")
                    return

                if message_type == MessageType.CHALLENGE:
                    challenge_response = self.encryption.msg_challenge(decrypted)
                    if challenge_response is not None:
                        await self.client.write_gatt_char(
                            WRITE_UUID,
                            self.encryption.aes_encrypt(
                                challenge_response,
                                key,
                                None,
                            ),
                        )
                    return

                if message_type == MessageType.CHALLENGE_ACCEPTED:
                    self.logger.debug("Challenge accepted (encrypted)")
                    return

                if message_type == MessageType.PEER_PUBKEY:
                    try:
                        peer_pubkey_response = self.encryption.msg_peer_pubkey(
                            decrypted
                        )
                    except InvalidSignature:
                        self.logger.warning(
                            "Peer pubkey signature rejected; resetting handshake"
                        )
                        self._reset_encryption_state()
                        return
                    await self.client.write_gatt_char(
                        WRITE_UUID,
                        peer_pubkey_response,
                    )
                    return

                if message_type == MessageType.PUBKEY_ACCEPTED:
                    self.encryption.msg_key_accepted(decrypted)
                    return

                return

            data = decrypted.buffer

        self.notify_response.extend(data)

        if self.notify_future is None or self.notify_future.done():
            return

        self.notify_future.set_result(self.notify_response)
