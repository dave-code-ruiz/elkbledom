import asyncio
import datetime
import traceback
import logging
from typing import Any, TypeVar, cast, Tuple, Optional, Dict, List
from collections.abc import Callable
from homeassistant.exceptions import ConfigEntryNotReady

from bleak.backends.device import BLEDevice
from bleak.backends.service import BleakGATTServiceCollection
from bleak.exc import BleakDBusError
from bleak_retry_connector import BLEAK_RETRY_EXCEPTIONS as BLEAK_EXCEPTIONS
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    BleakNotFoundError,
    establish_connection,
)
from homeassistant.components.bluetooth import async_discovered_service_info, async_ble_device_from_address
from home_assistant_bluetooth import BluetoothServiceInfo

from .model import Model

LOGGER = logging.getLogger(__name__)

DEFAULT_ATTEMPTS = 3
#DISCONNECT_DELAY = 120
BLEAK_BACKOFF_TIME = 0.25
# Connection timeouts need the same retry treatment as explicit Bluetooth
# transport errors.  Previously a timeout was swallowed by _ensure_connected,
# which allowed the caller to continue with no usable client.
RETRY_BACKOFF_EXCEPTIONS = (BleakDBusError, asyncio.TimeoutError)

# ELK-BLEDOB commands are sent without a GATT response.  A short gap gives the
# controller time to consume one command before another is queued.
ELK_BLEDOB_COMMAND_SETTLE_TIME = 0.1
# ELK-BLEDDM controllers also drop a command that arrives too soon after the
# previous one: "turn on" followed at once by a color write leaves the strip
# off, and an effect followed at once by its speed keeps the old color (#157).
# The same writes 250-500 ms apart are all applied.
ELK_BLEDDM_COMMAND_SETTLE_TIME = 0.3
WrapFuncType = TypeVar("WrapFuncType", bound=Callable[..., Any])

def retry_bluetooth_connection_error(func: WrapFuncType) -> WrapFuncType:
    """Define a wrapper to retry on bleak error.

    The accessory is allowed to disconnect us any time so
    we need to retry the operation.
    """

    async def _async_wrap_retry_bluetooth_connection_error(
        self: "BLEDOMInstance", *args: Any, **kwargs: Any
    ) -> Any:
        # LOGGER.debug("%s: Starting retry loop", self.name)
        attempts = DEFAULT_ATTEMPTS
        max_attempts = attempts - 1

        for attempt in range(attempts):
            try:
                return await func(self, *args, **kwargs)
            except BleakNotFoundError:
                # The lock cannot be found so there is no
                # point in retrying.
                raise
            except RETRY_BACKOFF_EXCEPTIONS as err:
                if attempt >= max_attempts:
                    LOGGER.error(
                        "%s: %s failed after %s attempts",
                        self.name,
                        func.__name__,
                        attempts,
                        exc_info=True,
                    )
                    raise
                LOGGER.warning(
                    "%s: %s failed with %s; retrying in %ss (%s/%s)",
                    self.name,
                    func.__name__,
                    type(err).__name__,
                    BLEAK_BACKOFF_TIME,
                    attempt + 1,
                    attempts,
                )
                await asyncio.sleep(BLEAK_BACKOFF_TIME)
            except BLEAK_EXCEPTIONS as err:
                if attempt >= max_attempts:
                    LOGGER.error(
                        "%s: %s failed after %s attempts: %s",
                        self.name,
                        func.__name__,
                        attempts,
                        err,
                        exc_info=True,
                    )
                    raise
                LOGGER.warning(
                    "%s: %s failed with %s; retrying in %ss (%s/%s)",
                    self.name,
                    func.__name__,
                    type(err).__name__,
                    BLEAK_BACKOFF_TIME,
                    attempt + 1,
                    attempts,
                )
                await asyncio.sleep(BLEAK_BACKOFF_TIME)

    return cast(WrapFuncType, _async_wrap_retry_bluetooth_connection_error)

class CharacteristicMissingError(Exception):
    """Raised when a characteristic is missing."""
class DeviceData():
    def __init__(self, hass, discovery_info):
        self._discovery = discovery_info
        model_manager = Model(hass)
        detected_model = model_manager.detect_model(self._discovery.name or "")
        self._supported = detected_model is not None
        self._address = self._discovery.address
        self._name = self._discovery.name
        self._rssi = self._discovery.rssi
        self._hass = hass
        self._bledevice = async_ble_device_from_address(hass, self._address)
        
    @property
    def is_supported(self) -> bool:
        return self._supported

    @property
    def address(self):
        return self._address

    @property
    def get_device_name(self):
        return self._name

    @property
    def name(self):
        return self._name

    @property
    def rssi(self):
        return self._rssi
    
    def bledevice(self) -> BLEDevice:
        return self._bledevice
    
    def update_device(self) -> None:
        #TODO for discovery_info in async_last_service_info(self._hass, self._address):
        for discovery_info in async_discovered_service_info(self._hass):
            if discovery_info.address == self._address:
                self._rssi = discovery_info.rssi
                ##TODO SOMETHING WITH DEVICE discovery_info
        return

    def _start_update(self, service_info: BluetoothServiceInfo) -> None:
        """Update from BLE advertisement data."""
        LOGGER.debug("Parsing Govee BLE advertisement data: %s", service_info)

class BLEDOMInstance:
    def __init__(self, address, reset: bool, delay: int, hass, forced_model: str = None) -> None:
        self.loop = asyncio.get_running_loop()
        self._address = address
        self._reset = reset
        self._delay = delay
        self._hass = hass
        self._forced_model = forced_model
        self._device: BLEDevice | None = None
        self._device_data: DeviceData | None = None
        self._connect_lock: asyncio.Lock = asyncio.Lock()
        # Every platform entity shares this instance.  Serialize their writes
        # so light, effect-speed, and microphone commands cannot interleave.
        self._command_lock: asyncio.Lock = asyncio.Lock()
        self._client: BleakClientWithServiceCache | None = None
        self._disconnect_timer: asyncio.TimerHandle | None = None
        self._cached_services: BleakGATTServiceCollection | None = None
        self._expected_disconnect = False
        self._is_on = None
        self._rgb_color = None
        self._rgb_color_base = (255, 255, 255)  # Base RGB without brightness scaling
        self._brightness = 255
        self._effect = None
        # Clamped to the model effect_speed_range after detection (see _detect_model).
        self._effect_speed = 128
        self._color_temp_kelvin = None
        self._mic_effect = None
        self._mic_sensitivity = 50
        self._mic_enabled = False
        self._motor_on = False
        self._motor_mode = None
        self._motor_speed = None
        self._model = None
        self._model_name = None
        self._color_temp = None
        self._read_uuid = None
        self._write_uuid = None
        
        # New: Brightness mode configuration
        self._brightness_mode = "auto"  # auto, rgb, native
        

        try:
            self._device = async_ble_device_from_address(hass, self._address)
        except (Exception) as error:
            LOGGER.error("Error getting device: %s", error)

        for discovery_info in async_discovered_service_info(hass):
            if discovery_info.address == address:
                devicedata = DeviceData(hass, discovery_info)
                #LOGGER.debug("device %s: %s %s",devicedata.name, devicedata.address, devicedata.rssi)
                if devicedata.is_supported:
                    self._device_data = devicedata
        
        if not self._device:
            raise ConfigEntryNotReady(f"You need to add bluetooth integration (https://www.home-assistant.io/integrations/bluetooth) or couldn't find a nearby device with address: {address}")

        # self._adv_data: AdvertisementData | None = None
        self._detect_model()
        LOGGER.debug('Model information for device %s : ModelNo %s, Turn on cmd %s, Turn off cmd %s, rssi %s', 
                     self._device.name, self._model_name, 
                     self._model.get_turn_on_cmd(self._model_name), 
                     self._model.get_turn_off_cmd(self._model_name), 
                     self.rssi)
        
    def _detect_model(self, char_handle: Optional[int] = None):
        """Detect the model using Model manager.
        
        Args:
            char_handle: Optional characteristic handle for refined detection
        """
        if not hasattr(self, '_model') or self._model is None:
            self._model = Model(self._hass)
        
        # Use forced model if provided, otherwise auto-detect
        if self._forced_model:
            self._model_name = self._forced_model
            LOGGER.info("%s: Using forced model: %s", self._device.name, self._forced_model)
        elif char_handle is not None:
            # Use handle-based detection when available
            detected = self._model.detect_model_by_handle(self._device.name or "", char_handle)
            if detected:
                if hasattr(self, '_model_name') and self._model_name and detected != self._model_name:
                    LOGGER.info("%s: Model refined from '%s' to '%s' based on handle 0x%04x", 
                               self._device.name, self._model_name, detected, char_handle)
                self._model_name = detected
            else:
                LOGGER.warning("Unknown model for device %s with handle 0x%04x", self._device.name, char_handle)
                self._model_name = "ELK-BLEDOM"  # Default fallback
        else:
            # Standard name-based detection
            self._model_name = self._model.detect_model(self._device.name or "")
            LOGGER.debug("%s: Auto-detected model: %s", self._device.name, self._model_name)
        
        if not self._model_name:
            LOGGER.warning("Unknown model for device %s", self._device.name)
            self._model_name = "ELK-BLEDOM"  # Default fallback

        # Keep effect speed inside the model range (e.g. ELK-BLEDDM is 0-100;
        # the generic default 128 is out of range and makes effects look static).
        min_speed = self._model.get_min_effect_speed(self._model_name)
        max_speed = self._model.get_max_effect_speed(self._model_name)
        if not min_speed <= self._effect_speed <= max_speed:
            clamped = max(min_speed, min(self._effect_speed, max_speed))
            LOGGER.debug(
                "%s: Clamping effect speed %s -> %s (range %s-%s)",
                self._device.name,
                self._effect_speed,
                clamped,
                min_speed,
                max_speed,
            )
            self._effect_speed = clamped

    async def apply_brightness_mode(self, mode: str) -> None:
        """Apply new brightness mode and reconnect if needed."""
        mode = (mode or "auto").lower()
        if mode not in ("auto", "rgb", "native"):
            mode = "auto"
        if mode == self._brightness_mode:
            return
        self._brightness_mode = mode
        LOGGER.info("%s: Brightness mode changed to: %s", self.name, mode)

    def get_color_base(self):
        return self._rgb_color_base
            
    async def _write(self, data: list[int] | bytearray) -> None:
        """Serialize and pace a command sent without a GATT response."""
        if not data:
            return
        async with self._command_lock:
            await self._ensure_connected()
            await self._write_while_connected(data)
            if self._model_name == "ELK-BLEDOB":
                await asyncio.sleep(ELK_BLEDOB_COMMAND_SETTLE_TIME)
            elif self._model_name == "ELK-BLEDDM":
                await asyncio.sleep(ELK_BLEDDM_COMMAND_SETTLE_TIME)

    async def _write_while_connected(
        self, data: list[int] | bytearray
    ) -> None:
        LOGGER.debug(
            "%s: Sending BLE command: %s",
            self.name,
            " ".join(f"{value:02x}" for value in data),
        )
        await self._client.write_gatt_char(
            self._write_uuid, data, response=False
        )

    @property
    def address(self):
        return self._address

    @property
    def reset(self):
        return self._reset

    @property
    def name(self):
        return self._device.name

    @property
    def rssi(self):
        return 0 if self._device_data is None else self._device_data.rssi

    @property
    def is_on(self):
        return self._is_on

    @property
    def rgb_color(self):
        return self._rgb_color

    @property
    def brightness(self):
        return self._brightness
    
    @property
    def min_color_temp_kelvin(self):
        return self._model.get_min_color_temp_kelvin(self._model_name)
    
    @property
    def max_color_temp_kelvin(self):
        return self._model.get_max_color_temp_kelvin(self._model_name)
    
    @property
    def color_temp_kelvin(self):
        return self._color_temp_kelvin


    @property
    def effect(self):
        return self._effect
    
    @property
    def effect_speed(self):
        return self._effect_speed
    
    @property
    def mic_effect(self):
        return self._mic_effect
    
    @property
    def mic_sensitivity(self):
        return self._mic_sensitivity
    
    @property
    def mic_enabled(self):
        return self._mic_enabled
    
    @property
    def model_name(self):
        return self._model_name
    
    @property
    def model(self):
        return self._model
    
    @retry_bluetooth_connection_error
    async def set_color_temp(self, value: int) -> None:
        if value > 100:
            value = 100
        warm = value
        cold = 100 - value
        color_temp_cmd = self._model.get_color_temp_cmd(self._model_name, warm, cold)
        await self._write(color_temp_cmd)
        self._color_temp = warm

    @retry_bluetooth_connection_error
    async def set_color_temp_kelvin(self, value: int, brightness: int) -> None:
        # White colours are represented by colour temperature percentage from 0x0 to 0x64 from warm to cool
        # Warm (0x0) is only the warm white LED, cool (0x64) is only the white LED and then a mixture between the two
        self._color_temp_kelvin = value
        min_temp = self._model.get_min_color_temp_kelvin(self._model_name)
        max_temp = self._model.get_max_color_temp_kelvin(self._model_name)
        if value < min_temp:
            value = min_temp
        if value > max_temp:
            value = max_temp

        # Ensure brightness is not None before using it
        if brightness is None:
            brightness = self._brightness if self._brightness is not None else 255
        self._brightness = brightness

        # Clamp t to [0, 1]: 0 = warmest (min_temp), 1 = coolest (max_temp)
        t = (value - min_temp) / (max_temp - min_temp) if max_temp > min_temp else 1.0

        # Prefer native color_temp command if the model supports it
        native_ct_cmd = self._model.get_color_temp_cmd(self._model_name, 50, 50)
        if native_ct_cmd:
            # Convert kelvin → warm/cold percentages (0-100)
            # warm=100/cold=0 at min_temp (warmest), warm=0/cold=100 at max_temp (coolest)
            warm_pct = int((1.0 - t) * 100)
            cold_pct = int(t * 100)
            cmd = self._model.get_color_temp_cmd(self._model_name, warm_pct, cold_pct)
            await self._write(cmd)
            # Set brightness via white channel if model supports it
            white_cmd = self._model.get_white_cmd(self._model_name, brightness)
            if white_cmd:
                await self._write(white_cmd)
            return

        # Fallback: RGB emulation for models without native color_temp command
        warm = (255, 138, 18)   # Warm white ~1800K
        cool = (180, 220, 255)  # Cool white ~7000K

        r = int(warm[0] + (cool[0] - warm[0]) * t)
        g = int(warm[1] + (cool[1] - warm[1]) * t)
        b = int(warm[2] + (cool[2] - warm[2]) * t)

        # Save the unscaled color as base color for future brightness adjustments
        self._rgb_color_base = (r, g, b)

        # Apply brightness scaling
        scale = brightness / 255.0
        r_scaled, g_scaled, b_scaled = int(r * scale), int(g * scale), int(b * scale)

        # Send scaled color but mark base color was already saved above
        await self.set_color((r_scaled, g_scaled, b_scaled), is_base_color=False)
        # Note: _rgb_color is set in set_color, but _rgb_color_base is preserved

    @retry_bluetooth_connection_error
    async def set_color(self, rgb: Tuple[int, int, int], is_base_color: bool = False) -> None:
        r, g, b = rgb
        color_cmd = self._model.get_color_cmd(self._model_name, r, g, b)
        await self._write(color_cmd)
        self._rgb_color = rgb
        # If this is a base color (not brightness-scaled), save it
        if is_base_color:
            self._rgb_color_base = rgb

    @retry_bluetooth_connection_error
    async def set_white(self, intensity: int) -> None:
        if intensity is None:
            intensity = 255  # Valor por defecto si no se especifica
        white_cmd = self._model.get_white_cmd(self._model_name, intensity)
        await self._write(white_cmd)
        self._brightness = intensity

    @retry_bluetooth_connection_error
    async def set_brightness(self, intensity: int) -> None:
        """Set brightness with configurable mode (auto/rgb/native)."""
        self._brightness = max(1, min(int(intensity), 255))
        percent = round(self._brightness * 100 / 255)
        mode = (self._brightness_mode or "auto").lower()
        
        # ALWAYS use base RGB color (not already-scaled color) to avoid cumulative scaling
        r, g, b = self._rgb_color_base
        
        async def write_rgb_scaled():
            """Scale RGB values by brightness from base color."""
            scale = self._brightness / 255.0
            rr, gg, bb = int(r * scale), int(g * scale), int(b * scale)
            # Don't save as base color, this is scaled
            await self.set_color((rr, gg, bb), is_base_color=False)
            LOGGER.debug("%s: Brightness set via RGB scaling: %d%% (Base RGB: %d,%d,%d -> Scaled: %d,%d,%d)", self.name, percent, r, g, b, rr, gg, bb)

        async def write_native():
            """Use native brightness command then set base color."""
            # Model command builders accept Home Assistant's native 0-255
            # brightness value and perform the conversion to 0-100 once.
            # Passing ``percent`` here converted it a second time, so a 50%
            # request was transmitted as roughly 19%.
            brightness_cmd = self._model.get_brightness_cmd(
                self._model_name, self._brightness
            )
            await self._write(brightness_cmd)
            LOGGER.debug("%s: Brightness set via native command: %d%%", self.name, percent)

        try:
            if mode == "rgb":
                # Always use RGB scaling
                await write_rgb_scaled()
            elif mode == "native":
                # Always use native brightness command
                await write_native()
            else:  # auto
                # Try native first, fallback to RGB on error
                try:
                    await write_native()
                except Exception as e:
                    LOGGER.warning("%s: Native brightness failed, fallback to RGB: %s", self.name, e)
                    await write_rgb_scaled()
        except Exception as e:
            LOGGER.error("%s: Error setting brightness: %s", self.name, e)  
            
    @retry_bluetooth_connection_error
    async def set_effect_speed(self, value: int) -> None:
        min_speed = self._model.get_min_effect_speed(self._model_name)
        max_speed = self._model.get_max_effect_speed(self._model_name)
        if not min_speed <= value <= max_speed:
            raise ValueError(
                f"Effect speed {value} is outside the supported range "
                f"{min_speed}-{max_speed} for {self._model_name}"
            )
        effect_speed = self._model.get_effect_speed_cmd(self._model_name, value)
        LOGGER.debug("%s: Applying effect speed %d", self.name, value)
        await self._write(effect_speed)
        self._effect_speed = value

    @retry_bluetooth_connection_error
    async def set_effect(self, value: int) -> None:
        effect = self._model.get_effect_cmd(self._model_name, value)
        LOGGER.debug("%s: Applying effect value 0x%02x", self.name, value)
        await self._write(effect)
        self._effect = value

    @retry_bluetooth_connection_error
    async def send_raw(self, commands: list[list[int]], delay: float = 0.0) -> None:
        """Write raw command bytes to the controller.

        Intended for protocol features the integration does not model yet
        (e.g. scenes or custom patterns captured from the vendor app). Each
        command is written as-is, in order, with ``delay`` seconds between them.
        """
        for index, command in enumerate(commands):
            if index and delay:
                await asyncio.sleep(delay)
            LOGGER.debug(
                "%s: Sending raw command %d/%d", self.name, index + 1, len(commands)
            )
            await self._write(command)

    @retry_bluetooth_connection_error
    async def set_mic_effect(self, value: int) -> None:
        """Set microphone effect (0x80-0x87)."""
        if not 0x80 <= value <= 0x87:
            LOGGER.warning("Invalid mic effect value: 0x%02x, must be between 0x80 and 0x87", value)
            return
        await self._write([0x7e, 0x05, 0x03, value, 0x04, 0xff, 0xff, 0x00, 0xef])
        self._mic_effect = value
        LOGGER.debug("Mic effect set to: 0x%02x", value)

    @retry_bluetooth_connection_error
    async def set_mic_sensitivity(self, value: int) -> None:
        """Set microphone sensitivity (0-100)."""
        if not 0 <= value <= 100:
            LOGGER.warning("Invalid mic sensitivity value: %d, must be between 0 and 100", value)
            return
        await self._write([0x7e, 0x04, 0x06, value, 0xff, 0xff, 0xff, 0x00, 0xef])
        self._mic_sensitivity = value
        LOGGER.debug("Mic sensitivity set to: %d", value)

    @retry_bluetooth_connection_error
    async def set_motor_power(self, on: bool) -> None:
        """Turn the motor that moves a star projector's gobo on or off."""
        cmd = self._model.get_motor_power_cmd(self._model_name, on)
        if cmd is None:
            raise ValueError(f"{self._model_name} has no motor")
        await self._write(cmd)
        self._motor_on = on
        LOGGER.debug("%s: Motor %s", self.name, "on" if on else "off")

    @retry_bluetooth_connection_error
    async def set_motor_mode(self, mode: str) -> None:
        """Set the motor mode by name (see motor_modes in models.json)."""
        modes = self._model.get_motor_modes(self._model_name)
        if mode not in modes:
            raise ValueError(f"Motor mode {mode!r} is not supported by {self._model_name}")
        await self._write(self._model.get_motor_mode_cmd(self._model_name, modes[mode]))
        self._motor_mode = mode
        LOGGER.debug("%s: Motor mode %s", self.name, mode)

    @retry_bluetooth_connection_error
    async def set_motor_speed(self, value: int) -> None:
        """Set the motor speed within the model's motor_speed_range."""
        min_speed, max_speed = self._model.get_motor_speed_range(self._model_name)
        if not min_speed <= value <= max_speed:
            raise ValueError(
                f"Motor speed {value} is outside the supported range "
                f"{min_speed}-{max_speed} for {self._model_name}"
            )
        await self._write(self._model.get_motor_speed_cmd(self._model_name, value))
        self._motor_speed = value
        LOGGER.debug("%s: Motor speed %d", self.name, value)

    @retry_bluetooth_connection_error
    async def enable_mic(self) -> None:
        """Enable external microphone."""
        await self._write([0x7e, 0x04, 0x07, 0x01, 0xff, 0xff, 0xff, 0x00, 0xef])
        self._mic_enabled = True
        LOGGER.debug("External microphone enabled")

    @retry_bluetooth_connection_error
    async def disable_mic(self) -> None:
        """Disable external microphone."""
        await self._write([0x7e, 0x04, 0x07, 0x00, 0xff, 0xff, 0xff, 0x00, 0xef])
        self._mic_enabled = False
        LOGGER.debug("External microphone disabled")

    async def _write_power(self, cmd: list[int], is_on: bool) -> None:
        """Record the requested power state before queueing the command.

        Commands wait on _command_lock (connect + login can take seconds).
        A request arriving meanwhile must see the state the queue will end
        in, otherwise light.async_turn_on skips its power-on command.
        """
        previous = self._is_on
        self._is_on = is_on
        try:
            await self._write(cmd)
        except BaseException:
            self._is_on = previous
            raise

    @retry_bluetooth_connection_error
    async def turn_on(self) -> None:
        cmd = self._model.get_turn_on_cmd(self._model_name)
        await self._write_power(cmd, True)

    @retry_bluetooth_connection_error
    async def turn_off(self) -> None:
        cmd = self._model.get_turn_off_cmd(self._model_name)
        await self._write_power(cmd, False)

    @retry_bluetooth_connection_error
    async def set_scheduler_on(self, days: int, hours: int, minutes: int, enabled: bool) -> None:
        if enabled:
            value = days + 0x80
        else:
            value = days
        await self._write([0x7e, 0x00, 0x82, hours, minutes, 0x00, 0x00, value, 0xef])

    @retry_bluetooth_connection_error
    async def set_scheduler_off(self, days: int, hours: int, minutes: int, enabled: bool) -> None:
        if enabled:
            value = days + 0x80
        else:
            value = days
        await self._write([0x7e, 0x00, 0x82, hours, minutes, 0x00, 0x01, value, 0xef])

    @retry_bluetooth_connection_error
    async def sync_time(self) -> None:
        date = datetime.date.today()
        year, week_num, day_of_week = date.isocalendar()
        now = datetime.datetime.now()
        cmd = self._model.get_sync_time_cmd(
            self._model_name,
            int(now.strftime('%H')),
            int(now.strftime('%M')),
            int(now.strftime('%S')),
            day_of_week
        )
        await self._write(cmd)

    @retry_bluetooth_connection_error
    async def custom_time(self, hour: int, minute: int, second: int, day_of_week: int) -> None:
        cmd = self._model.get_custom_time_cmd(self._model_name, hour, minute, second, day_of_week)
        await self._write(cmd)

    async def query_state(self) -> None:
        """Query device state using model-specific command."""
        if not self._client or not self._client.is_connected:
            return
        
        query_cmd = self._model.get_query_cmd(self._model_name)
        if query_cmd:
            try:
                LOGGER.debug("%s: Querying state with model command", self.name)
                await self._write_while_connected(query_cmd)
                await asyncio.sleep(0.2)
            except Exception as e:
                LOGGER.debug("%s: Query command failed: %s", self.name, e)

    @retry_bluetooth_connection_error
    async def update(self) -> None:
        try:
            await self._ensure_connected()

            # Query device state
            # if self._read_uuid and self._client and self._client.is_connected:
            #     try:
            #         await self.query_state()
            #     except Exception as e:
            #         LOGGER.debug("%s: Could not query state: %s", self.name, e)

            # PROBLEMS WITH STATUS VALUE, I HAVE NOT VALUE TO WRITE AND GET STATUS
            if(self._is_on is None):
                self._is_on = False
                self._rgb_color = (0, 0, 0)
                self._color_temp_kelvin = 5000
                self._brightness = 255

            self._device_data.update_device()
            #future = asyncio.get_event_loop().create_future()
            #await self._device.start_notify(self._read_uuid, create_status_callback(future))
            #await self._write([0x7e, 0x00, 0x01, 0xfa, 0x00, 0x00, 0x00, 0x00, 0xef])
            #await self._write([0x7e, 0x00, 0x10])
            #await self._write([0xef, 0x01, 0x77])
            #await self._write([0x10])
            #await self._write([0x25, 0x00])
            #await self._write([0x25, 0x02])
            #await asyncio.wait_for(future, 5.0)
            #await self._device.stop_notify(self._read_uuid)
            #res = future.result()
            #self._is_on = True #if res[2] == 0x23 else False if res[2] == 0x24 else None
            # self._rgb_color = (res[6], res[7], res[8])
            # self._brightness = res[9] if res[9] > 0 else None
            # LOGGER.debug(''.join(format(x, ' 03x') for x in res))
            
        except (Exception) as error:
            self._is_on = False
            LOGGER.error("Error getting status: %s", error)
            track = traceback.format_exc()
            LOGGER.debug(track)
        
    async def _ensure_connected(self) -> None:
        """Ensure connection to device is established."""
        if self._connect_lock.locked():
            LOGGER.debug(
                "%s: Connection already in progress, waiting for it to complete; RSSI: %s",
                self.name,
                self.rssi,
            )
        if self._client and self._client.is_connected:
            self._reset_disconnect_timer()
            return
        async with self._connect_lock:
            # Check again while holding the lock
            if self._client and self._client.is_connected:
                self._reset_disconnect_timer()
                return

            LOGGER.debug("%s: Connecting; RSSI: %s", self.name, self.rssi)
            # Let connection errors reach the command's retry decorator so a
            # transient timeout is retried and logged at the appropriate level.
            client = await establish_connection(
                BleakClientWithServiceCache,
                self._device,
                self.name,
                self._disconnected,
                cached_services=self._cached_services,
                ble_device_callback=lambda: self._device,
            )

            LOGGER.debug("%s: Connected; RSSI: %s", self.name, self.rssi)
            
            # Execute model handshake BEFORE resolving characteristics when
            # models.json defines "handshake" for this model (MELK classic login,
            # MELK-OF21 clock handshake, etc.). No hardcoded login frames here.
            restore_power_after_handshake = False
            now = datetime.datetime.now()
            _, _, day_of_week = datetime.date.today().isocalendar()
            handshake_cmds = self._model.get_handshake_cmds(
                self._model_name,
                int(now.strftime("%H")),
                int(now.strftime("%M")),
                int(now.strftime("%S")),
                day_of_week,
            )
            if handshake_cmds:
                LOGGER.debug(
                    "%s: Executing handshake before service discovery; RSSI: %s",
                    self.name,
                    self.rssi,
                )
                try:
                    temp_services = None
                    try:
                        temp_services = client.services
                    except (AttributeError, Exception):
                        try:
                            temp_services = await client.get_services()
                        except (AttributeError, Exception) as e:
                            LOGGER.error("%s: Failed to get services: %s", self.name, e)
                            raise

                    temp_write_uuid = None
                    write_uuid = self._model.get_write_uuid(self._model_name)
                    if write_uuid and (char := temp_services.get_characteristic(write_uuid)):
                        temp_write_uuid = str(char.uuid)
                        LOGGER.debug(
                            "%s: Found write UUID for handshake: %s",
                            self.name,
                            temp_write_uuid,
                        )

                    if temp_write_uuid:
                        restore_power_after_handshake = (
                            self._model.get_restore_power_after_handshake(
                                self._model_name
                            )
                        )
                        LOGGER.info(
                            "%s: Executing handshake (%s, %d frames)...",
                            self.name,
                            self._model_name,
                            len(handshake_cmds),
                        )
                        for frame in handshake_cmds:
                            await client.write_gatt_char(
                                temp_write_uuid, bytes(frame), response=False
                            )
                            await asyncio.sleep(1)
                        LOGGER.info("%s: Handshake sequence completed", self.name)
                    else:
                        LOGGER.warning(
                            "%s: Could not find write UUID for handshake", self.name
                        )
                except Exception as e:
                    LOGGER.error("%s: Handshake procedure failed: %s", self.name, e)
                    # Continue anyway, might work for some devices

            # Try to get services with fallback
            services_obj = None
            try:
                services_obj = client.services
            except (AttributeError, Exception):
                try:
                    services_obj = await client.get_services()
                except (AttributeError, Exception) as e:
                    LOGGER.error("%s: Failed to get services: %s", self.name, e)
                    await client.disconnect()
                    raise

            resolved = self._resolve_characteristics(services_obj)
            if not resolved:
                # Try to handle services failing to load
                try:
                    # Try alternate method
                    alt_services = None
                    try:
                        alt_services = await client.get_services()
                    except (AttributeError, Exception):
                        try:
                            alt_services = client.services
                        except (AttributeError, Exception) as e:
                            LOGGER.warning("%s: Could not get services with either method: %s", self.name, e)
                            raise

                    if alt_services:
                        resolved = self._resolve_characteristics(alt_services)
                        self._cached_services = alt_services if resolved else None
                except (AttributeError, Exception) as error:
                    LOGGER.warning("%s: Could not resolve characteristics from services; RSSI: %s", self.name, self.rssi)
            else:
                self._cached_services = services_obj if resolved else None

            if not resolved:
                await client.clear_cache()
                await client.disconnect()
                raise CharacteristicMissingError(
                    "Failed to find supported characteristics, device may not be supported"
                )

            LOGGER.debug("%s: Characteristics resolved: %s; RSSI: %s", self.name, resolved, self.rssi)

            self._client = client
            self._reset_disconnect_timer()

            # Some handshakes (classic MELK 7e 04 04) switch the strip off.
            # Restore power only when models.json sets restore_power_after_handshake.
            if self._is_on and restore_power_after_handshake:
                LOGGER.debug(
                    "%s: Restoring power after handshake; RSSI: %s",
                    self.name,
                    self.rssi,
                )
                await self._write_while_connected(
                    self._model.get_turn_on_cmd(self._model_name)
                )

            # Enable notifications (simple method, no manual CCCD)
            try:
                if not self._device.name.lower().startswith("melk") and not self._device.name.lower().startswith("ledble"):
                    if self._read_uuid is not None and isinstance(self._read_uuid, str) and self._read_uuid.lower() != "none":
                        LOGGER.debug("%s: Enabling notifications; RSSI: %s", self.name, self.rssi)
                        await client.start_notify(self._read_uuid, self._notification_handler)
                        LOGGER.info("%s: Notifications enabled", self.name)
                    else:
                        LOGGER.warning("%s: Read UUID not resolved (value: %s), skipping notifications", self.name, self._read_uuid)
            except Exception as e:
                LOGGER.warning("%s: Notifications could not be enabled: %s", self.name, e)



    def _notification_handler(self, _sender: int, data: bytearray) -> None:
        """Handle notification responses."""
        self._notification_received = True  # Mark that we got a response

        # ELK-BLEDOB uses command type 0x01 for brightness traffic and places a
        # fixed 0x01 in byte seven.  Its notifications cannot currently be
        # distinguished from command echoes, so retain optimistic command
        # state rather than incorrectly reporting one percent brightness.
        if self._model_name == "ELK-BLEDOB":
            LOGGER.debug(
                "%s: Notification received (%d bytes, state parsing disabled): %s",
                self.name,
                len(data),
                " ".join(f"{value:02x}" for value in data),
            )
            return

        LOGGER.info(
            "%s: Notification received (%d bytes): %s",
            self.name,
            len(data),
            " ".join(f"{value:02x}" for value in data),
        )

        # Preserve the existing state parser for other controller models.
        if len(data) >= 9 and data[0] == 0x7e and data[8] == 0xef:
            cmd_type = data[2]

            if cmd_type == 0x01:
                power_state = data[3]
                if power_state in [0x23, 0xf0, 0x01]:
                    self._is_on = True
                    LOGGER.debug("%s: Parsed power state: ON", self.name)
                elif power_state in [0x24, 0x00]:
                    self._is_on = False
                    LOGGER.debug("%s: Parsed power state: OFF", self.name)

                r, g, b = data[4], data[5], data[6]
                if r != 0xff or g != 0xff or b != 0xff:
                    self._rgb_color = (r, g, b)
                    self._rgb_color_base = (r, g, b)
                    LOGGER.debug(
                        "%s: Parsed RGB color: (%d, %d, %d)",
                        self.name,
                        r,
                        g,
                        b,
                    )

                if data[7] != 0xff:
                    brightness_percent = data[7]
                    self._brightness = int(brightness_percent * 255 / 100)
                    LOGGER.debug(
                        "%s: Parsed brightness: %d%%",
                        self.name,
                        brightness_percent,
                    )

    def _resolve_characteristics(self, services: BleakGATTServiceCollection) -> bool:
        """Resolve characteristics."""
        if not services:
            LOGGER.debug("%s: No services provided to resolve characteristics, dont should works", self.name)
        
        # Log all available characteristics for debugging
        LOGGER.debug("%s: Available services and characteristics:", self.name)
        for service in services:
            LOGGER.debug("%s: Service %s", self.name, service.uuid)
            for char in service.characteristics:
                LOGGER.debug("%s:   Characteristic %s (properties: %s)", self.name, char.uuid, char.properties)
        
        # Try to find read characteristic
        read_uuid = self._model.get_read_uuid(self._model_name)
        if read_uuid and (char := services.get_characteristic(read_uuid)):
            self._read_uuid = str(char.uuid)  # Ensure it's a string
            LOGGER.debug("%s: Found read UUID: %s with handle %s", self.name, self._read_uuid, char.handle if hasattr(char, 'handle') else 'Unknown')
        else:
            self._read_uuid = None
            LOGGER.warning("%s: Could not find read characteristic: %s", self.name, read_uuid)
        
        # Try to find write characteristic
        write_uuid = self._model.get_write_uuid(self._model_name)
        if write_uuid and (char := services.get_characteristic(write_uuid)):
            self._write_uuid = str(char.uuid)  # Ensure it's a string
            char_handle = char.handle if hasattr(char, 'handle') else None
            LOGGER.debug("%s: Found write UUID: %s with handle %s", self.name, self._write_uuid, f"0x{char_handle:04x}" if char_handle else 'Unknown')
            
            # Re-detect model based on handle if available
            if char_handle is not None:
                self._detect_model(char_handle)
                # Update write_uuid in case model changed
                write_uuid = self._model.get_write_uuid(self._model_name)
                if write_uuid:
                    self._write_uuid = str(write_uuid)
        else:
            self._write_uuid = None
            LOGGER.error("%s: Could not find write characteristic: %s", self.name, write_uuid)
        
        # Write-only controllers (MELK/MODELX, and LEDBLE strips with no
        # notify/ffe2 characteristic) only need the write UUID to connect.
        device_name_lower = (self._device.name or "").lower()
        write_only = (
            device_name_lower.startswith("melk")
            or device_name_lower.startswith("modelx")
            or device_name_lower.startswith("ledble")
            or (
                self._model.get_read_uuid(self._model_name) or ""
            ).lower()
            in ("", "none")
        )
        if write_only:
            result = bool(self._write_uuid)
            LOGGER.debug(
                "%s: Device doesn't require read UUID, resolved: %s",
                self.name,
                result,
            )
            return result

        return bool(self._read_uuid and self._write_uuid)

    def _reset_disconnect_timer(self) -> None:
        """Reset disconnect timer."""
        if self._disconnect_timer:
            self._disconnect_timer.cancel()
        self._expected_disconnect = False
        if self._delay is not None and self._delay != 0:
            LOGGER.debug("%s: Configured disconnect from device in %s seconds; RSSI: %s", self.name, self._delay, self.rssi)
            self._disconnect_timer = self.loop.call_later(
                self._delay, self._disconnect
            )

    def _disconnected(self, client: BleakClientWithServiceCache) -> None:
        """Disconnected callback."""
        if self._expected_disconnect:
            LOGGER.debug("%s: Disconnected from device; RSSI: %s", self.name, self.rssi)
            return
        LOGGER.warning("%s: Device unexpectedly disconnected; RSSI: %s",self.name,self.rssi,)

    def _disconnect(self) -> None:
        """Disconnect from device."""
        self._disconnect_timer = None
        asyncio.create_task(self._execute_timed_disconnect())

    async def stop(self) -> None:
        """Stop the LEDBLE."""
        LOGGER.debug("%s: Stop", self.name)
        await self._execute_disconnect()

    async def _execute_timed_disconnect(self) -> None:
        """Execute timed disconnection."""
        LOGGER.debug(
            "%s: Disconnecting after timeout of %s",
            self.name,
            self._delay,
        )
        await self._execute_disconnect()
    async def _execute_disconnect(self) -> None:
        """Execute disconnection."""
        async with self._connect_lock:
            read_char = self._read_uuid if hasattr(self, '_read_uuid') else None
            client = self._client
            LOGGER.debug("Disconnecting: READ_UUID=%s, CLIENT_CONNECTED=%s", read_char, client.is_connected if client else "No Client")
            self._expected_disconnect = True
            self._client = None
            self._write_uuid = None
            self._read_uuid = None
            if client and client.is_connected:
                try:
                    if read_char and not self._device.name.lower().startswith("melk") and not self._device.name.lower().startswith("ledble"):
                        await client.stop_notify(read_char)
                    await client.disconnect()
                except Exception as e:
                    LOGGER.error("Error during disconnection: %s", e)
