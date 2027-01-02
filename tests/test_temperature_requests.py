"""Regression tests at the connection layer with a simulated kettle."""
import asyncio
import unittest
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from custom_components.skykettle.const import DISPATCHER_UPDATE
from custom_components.skykettle.kettle_connection import KettleConnection


class TemperatureRequests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dispatcher = patch("custom_components.skykettle.kettle_connection.async_dispatcher_send")
        self.notify = dispatcher.start()
        self.addCleanup(dispatcher.stop)
        hass = SimpleNamespace()
        # Home Assistant accepts the task name positionally.
        hass.async_create_background_task = lambda coro, name: asyncio.create_task(coro, name=name)
        self.kettle = k = KettleConnection("", b"", hass=hass, model="RK-M216S")
        self.device = SimpleNamespace(mode=k.MODE_HEAT, is_on=False, target_temp=40, boil_time=0)
        k._last_connect_ok = k._last_auth_ok = True
        k._last_get_stats = monotonic()
        k._connect_if_need = AsyncMock()
        k.get_status = AsyncMock(return_value=self.device)
        k._status = self.device
        k.turn_on = AsyncMock(side_effect=lambda: setattr(self.device, "is_on", True))
        k.turn_off = AsyncMock(side_effect=lambda: setattr(self.device, "is_on", False))
        k.set_main_mode = AsyncMock(side_effect=self.set_mode)

    def set_mode(self, mode, temp, boil_time):
        self.device.mode = mode
        self.device.target_temp = temp

    async def test_all_operation_modes(self):
        k = self.kettle
        for mode, name in k.MODE_NAMES.items():
            with self.subTest(mode=name):
                await k.set_target_mode(name)
                self.assertEqual(self.device.mode, mode)
                self.assertTrue(self.device.is_on)
                await k.set_target_mode("off")
                self.assertFalse(self.device.is_on)

    async def test_burst_during_write(self):
        k = self.kettle
        targets = []
        self.notify.side_effect = lambda hass, signal: targets.append(self.device.target_temp)
        entered, release = asyncio.Event(), asyncio.Event()

        async def write(mode, temp, boil_time):
            entered.set()
            await release.wait()
            self.set_mode(mode, temp, boil_time)

        k.set_main_mode.side_effect = write
        await k.set_target_temp(45, defer_update=True)
        await asyncio.wait_for(entered.wait(), 2)
        for temp in (50, 55, 60, 65):
            await k.set_target_temp(temp, defer_update=True)
            self.assertEqual(k.target_temp, temp)
        release.set()
        await asyncio.wait_for(k._temperature_task, 3)
        self.assertEqual([call.args[1] for call in k.set_main_mode.await_args_list], [45, 65])
        self.assertEqual(self.device.target_temp, 65)
        self.assertEqual(targets, [45, 65])

    async def test_off_supersedes_pending_heat(self):
        k = self.kettle
        await k.set_target_temp(70, defer_update=True)
        await k.set_target_mode("off")
        await k._temperature_task
        k.turn_on.assert_not_awaited()

    async def test_unload_cancels_pending_heat(self):
        k = self.kettle
        await k.set_target_temp(70, defer_update=True)
        await k.stop()
        self.assertTrue(k._temperature_task.done())
        k.turn_on.assert_not_awaited()
        self.notify.assert_not_called()

    async def test_failed_background_connect_notifies_entities(self):
        k = self.kettle
        del k._connect_if_need  # Exercise the real connection failure handling.
        k._connect = AsyncMock(side_effect=OSError("test disconnect"))
        availability = []
        self.notify.side_effect = lambda hass, signal: availability.append(k.available)
        await k.set_target_temp(60, defer_update=True)
        await k._temperature_task
        self.notify.assert_called_once_with(k.hass, DISPATCHER_UPDATE)
        self.assertEqual(availability, [False])
        self.assertEqual(k.target_temp, 60)

    async def test_poll_retries_after_connection_failure(self):
        k = self.kettle
        k._connect_if_need.side_effect = [OSError("test disconnect")] * 3 + [None]
        await k.set_target_temp(60, defer_update=True)
        await k._temperature_task
        self.assertFalse(self.device.is_on)
        self.assertTrue(await k.update())
        self.assertTrue(self.device.is_on)
        self.assertEqual(self.device.target_temp, 60)

    async def check_off_during_write(self, initially_on):
        k = self.kettle
        self.device.is_on = initially_on
        entered, release = asyncio.Event(), asyncio.Event()

        async def write(mode, temp, boil_time):
            entered.set()
            await release.wait()
            self.set_mode(mode, temp, boil_time)

        k.set_main_mode.side_effect = write
        await k.set_target_temp(70, defer_update=True)
        await asyncio.wait_for(entered.wait(), 2)
        off = asyncio.create_task(k.set_target_mode("off"))
        try:
            await asyncio.sleep(0)
            self.assertEqual(k.target_mode_str, "off")
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(off, k._temperature_task), 3)
        k.turn_on.assert_not_awaited()
        self.assertFalse(self.device.is_on)

    async def test_off_during_start_write(self):
        await self.check_off_during_write(initially_on=False)

    async def test_off_during_restart_write(self):
        await self.check_off_during_write(initially_on=True)

    async def test_mode_change_at_same_pending_temperature(self):
        k = self.kettle
        await k.set_target_temp(60, "heat", defer_update=True)
        await k.set_target_temp(60, "boil_heat", defer_update=True)
        await asyncio.wait_for(k._temperature_task, 3)
        k.set_main_mode.assert_awaited_once_with(k.MODE_BOIL_HEAT, 60, 0)
        self.assertTrue(self.device.is_on)
