"""Coordinator for Bluetti integration."""

from __future__ import annotations
import asyncio
from datetime import timedelta
import logging
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from bluetti_bt_lib import build_device

from .device_reader import DeviceReader, DeviceReaderConfig
from .utils import mac_loggable
from .types import FullDeviceConfig

MAX_POLLING_BACKOFF_SECONDS = 15 * 60


def polling_interval_after_failures(
    base_interval: int,
    consecutive_failures: int,
) -> int:
    if consecutive_failures == 0:
        return base_interval
    return min(
        base_interval * (2**consecutive_failures),
        MAX_POLLING_BACKOFF_SECONDS,
    )


class PollingCoordinator(DataUpdateCoordinator):
    """Polling coordinator."""

    def __init__(
        self,
        hass: HomeAssistant,
        config: FullDeviceConfig,
        lock: asyncio.Lock,
    ):
        """Initialize coordinator."""
        self.base_polling_interval = config.polling_interval
        self.consecutive_failures = 0

        super().__init__(
            hass,
            logging.getLogger(
                f"{__name__}.{mac_loggable(config.address).replace(':', '_')}"
            ),
            name="Bluetti polling coordinator",
            update_interval=timedelta(seconds=self.base_polling_interval),
        )

        self.config = config
        self.reader = None

        # Create client
        self.logger.info("Creating client for %s", config.name)
        bluetti_device = build_device(config.name)

        if bluetti_device is None:
            self.logger.error("Device is unknown type: %s", config.name)
            return

        self.reader = DeviceReader(
            config.address,
            bluetti_device,
            self.hass.loop.create_future,
            DeviceReaderConfig(
                config.polling_timeout,
                config.use_encryption,
            ),
            lock,
            ble_device_callback=lambda: bluetooth.async_ble_device_from_address(
                self.hass,
                config.address,
                connectable=True,
            ),
        )

    async def _async_update_data(self):
        """Fetch data from API endpoint.

        This is the place to pre-process the data to lookup tables
        so entities can quickly look up their data.
        """

        # Check if device is connected
        if (
            bluetooth.async_address_present(
                self.hass, self.config.address, connectable=True
            )
            is False
        ):
            self.logger.warning("Device not connected")
            self.last_update_success = False
            return None

        if self.reader is None:
            self.logger.error(
                "Reader not initialized - device type may be unsupported: %s",
                self.config.name,
            )
            self.last_update_success = False
            return None

        data = await self.reader.read()

        if data:
            if self.consecutive_failures:
                self.logger.info(
                    "Polling recovered after %d failures",
                    self.consecutive_failures,
                )
            self.consecutive_failures = 0
        else:
            self.consecutive_failures += 1

        next_interval = polling_interval_after_failures(
            self.base_polling_interval,
            self.consecutive_failures,
        )
        self.update_interval = timedelta(seconds=next_interval)

        if self.consecutive_failures == 1:
            self.logger.warning(
                "Polling failed; backing off to %d seconds",
                next_interval,
            )

        return data
