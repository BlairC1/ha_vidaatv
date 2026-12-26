"""Config flow for Hisense TV integration."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components import ssdp
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.selector import (
    ActionSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .coordinator import normalize_mac
from .identity import device_id_from_info
from .const import (
    DOMAIN,
    CONF_DEVICE_ID,
    CONF_MAC,
    CONF_MODEL,
    CONF_BRAND,
    CONF_SW_VERSION,
    CONF_CERTFILE,
    CONF_ARC_VOLUME_ENTITY,
    CONF_HW_MAC,
    CONF_KEYFILE,
    CONF_TURN_OFF_ACTION,
    CONF_TURN_ON_ACTION,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DEFAULT_CERT_DIR,
    DEFAULT_CERT_FILENAME,
    DEFAULT_KEY_FILENAME,
    TIMEOUT_CONNECT,
    SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

# How long to wait for the TV to confirm the PIN dialog is actually on screen.
TIMEOUT_PIN_DIALOG = 10.0


def _delete_saved_token(host: str, port: int) -> None:
    """Remove pyvidaa's saved token for this TV (blocking file I/O).

    Keyword arguments matter: TokenStorage.delete_token's first parameter is
    device_id, so a positional host would match nothing and delete nothing.
    """
    from pyvidaa.config import get_storage

    try:
        removed = get_storage().delete_token(host=host, port=port)
    except Exception as err:  # noqa: BLE001 - pairing can still be attempted
        _LOGGER.warning("Could not clear the saved token for %s: %s", host, err)
        return
    _LOGGER.debug(
        "Saved token for %s:%s %s", host, port,
        "cleared before pairing" if removed else "not found (nothing to clear)",
    )


def generate_random_mac() -> str:
    """Generate a random MAC address."""
    return ":".join(f"{random.randint(0, 255):02x}" for _ in range(6))

# Import library
import sys
from pathlib import Path

lib_path = Path(__file__).parent.parent.parent
if str(lib_path) not in sys.path:
    sys.path.insert(0, str(lib_path))

from pyvidaa import AsyncVidaaTV
from pyvidaa.discovery import probe_ip


def get_default_cert_paths(hass: HomeAssistant) -> tuple[str, str]:
    """Get default certificate paths in HA config directory."""
    config_dir = Path(hass.config.config_dir)
    cert_dir = config_dir / DEFAULT_CERT_DIR
    certfile = cert_dir / DEFAULT_CERT_FILENAME
    keyfile = cert_dir / DEFAULT_KEY_FILENAME
    return str(certfile), str(keyfile)


def check_certs_exist(certfile: str, keyfile: str) -> bool:
    """Check if certificate files exist and are readable."""
    return (
        os.path.isfile(certfile)
        and os.path.isfile(keyfile)
        and os.access(certfile, os.R_OK)
        and os.access(keyfile, os.R_OK)
    )


async def validate_connection(
    hass: HomeAssistant,
    host: str,
    port: int,
    certfile: str | None = None,
    keyfile: str | None = None,
    mac_address: str | None = None,
    brand: str = "his",
) -> dict[str, Any]:
    """Validate we can connect to the TV."""
    # Use provided MAC or generate a random one for dynamic auth
    mac = mac_address or generate_random_mac()

    tv = AsyncVidaaTV(
        host=host,
        port=port,
        certfile=certfile,
        keyfile=keyfile,
        use_dynamic_auth=True,
        mac_address=mac,
        brand=brand,
        enable_persistence=False,
    )

    try:
        connected = await tv.async_connect(timeout=TIMEOUT_CONNECT)
        if not connected:
            raise CannotConnect("Failed to connect")

        # Get device info
        device_info = await tv.async_get_device_info(timeout=5)
        tv_info = await tv.async_get_tv_info(timeout=5)

        await tv.async_disconnect()

        result = {
            "name": DEFAULT_NAME,
            "model": None,
            "device_id": None,
            "sw_version": None,
        }

        if device_info:
            result["name"] = device_info.get("tv_name", DEFAULT_NAME)
            result["model"] = device_info.get("model_name")
            result["device_id"] = (
                device_id_from_info(device_info)
                or (tv_info or {}).get("deviceid")
                or device_info.get("wifi_mac")
                or device_info.get("mac")
                # `host` is the module-level function's parameter; this said
                # `self._host`, which raised NameError whenever every earlier
                # fallback was empty (validate_connection is not a method).
                or host
            )
            result["sw_version"] = device_info.get("tv_version")

        if tv_info:
            result["device_id"] = result["device_id"] or tv_info.get("deviceid")

        return result

    except Exception as err:
        _LOGGER.error("Error validating connection: %s", err)
        try:
            await tv.async_disconnect()
        except Exception:
            pass
        raise CannotConnect(str(err)) from err


class VidaaTVConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Hisense TV."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._host: str | None = None
        self._port: int = DEFAULT_PORT
        self._name: str = DEFAULT_NAME
        self._device_id: str | None = None
        self._mac: str = generate_random_mac()  # Random MAC for dynamic auth
        self._model: str | None = None
        self._brand: str | None = None
        self._sw_version: str | None = None
        self._discovery_info: ssdp.SsdpServiceInfo | None = None
        self._certfile: str | None = None
        self._keyfile: str | None = None
        # The connected client that triggered the PIN dialog. The TV ties the
        # pairing session to this one MQTT connection, so authenticate() must
        # run on it - reconnecting with a fresh client loses the session.
        self._pairing_tv: AsyncVidaaTV | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step (manual IP entry)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._host = user_input[CONF_HOST]
            self._port = user_input.get(CONF_PORT, DEFAULT_PORT)
            supplied_mac = (user_input.get(CONF_MAC) or "").strip()
            if supplied_mac:
                self._mac = supplied_mac
                _LOGGER.debug("Pairing as supplied MAC %s", supplied_mac)

            # Check for certificates before connecting
            return await self.async_step_certs()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST): str,
                    vol.Optional(CONF_PORT, default=DEFAULT_PORT): int,
                    # Optional: the client identity to pair as. Normally left
                    # blank and a random one is generated. Supply a specific MAC
                    # when a TV has revoked the previous identity - it rejects
                    # that client_id before pairing can even be requested, so
                    # re-pairing cannot recover it and only a different identity
                    # will connect.
                    vol.Optional(CONF_MAC): str,
                }
            ),
            errors=errors,
        )

    async def async_step_certs(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle certificate configuration step."""
        errors: dict[str, str] = {}

        # Get default paths
        default_certfile, default_keyfile = get_default_cert_paths(self.hass)

        if user_input is not None:
            self._certfile = user_input.get(CONF_CERTFILE) or default_certfile
            self._keyfile = user_input.get(CONF_KEYFILE) or default_keyfile

            # Validate cert paths
            if not check_certs_exist(self._certfile, self._keyfile):
                errors["base"] = "certs_not_found"
            else:
                # Try to connect with certs
                try:
                    info = await validate_connection(
                        self.hass,
                        self._host,
                        self._port,
                        certfile=self._certfile,
                        keyfile=self._keyfile,
                    )
                    self._name = info.get("name", DEFAULT_NAME)
                    self._device_id = info.get("device_id")
                    self._model = info.get("model")
                    self._sw_version = info.get("sw_version")

                    # Set unique ID if we got device_id
                    if self._device_id:
                        await self.async_set_unique_id(self._device_id)
                        self._abort_if_unique_id_configured(
                            updates={CONF_HOST: self._host, CONF_PORT: self._port}
                        )

                    return await self.async_step_pair()

                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except Exception:
                    _LOGGER.exception("Unexpected exception")
                    errors["base"] = "unknown"
        else:
            # First time - check if default certs exist
            if check_certs_exist(default_certfile, default_keyfile):
                # Default certs found, use them automatically
                self._certfile = default_certfile
                self._keyfile = default_keyfile
                try:
                    info = await validate_connection(
                        self.hass,
                        self._host,
                        self._port,
                        certfile=self._certfile,
                        keyfile=self._keyfile,
                    )
                    self._name = info.get("name", DEFAULT_NAME)
                    self._device_id = info.get("device_id")
                    self._model = info.get("model")
                    self._sw_version = info.get("sw_version")

                    if self._device_id:
                        await self.async_set_unique_id(self._device_id)
                        self._abort_if_unique_id_configured(
                            updates={CONF_HOST: self._host, CONF_PORT: self._port}
                        )

                    return await self.async_step_pair()
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except Exception:
                    _LOGGER.exception("Unexpected exception")
                    errors["base"] = "unknown"

        # Show certificate configuration form
        cert_dir = Path(self.hass.config.config_dir) / DEFAULT_CERT_DIR
        return self.async_show_form(
            step_id="certs",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_CERTFILE, default=default_certfile): str,
                    vol.Optional(CONF_KEYFILE, default=default_keyfile): str,
                }
            ),
            errors=errors,
            description_placeholders={
                "cert_dir": str(cert_dir),
                "cert_file": DEFAULT_CERT_FILENAME,
                "key_file": DEFAULT_KEY_FILENAME,
            },
        )

    async def async_step_ssdp(
        self, discovery_info: ssdp.SsdpServiceInfo
    ) -> FlowResult:
        """Handle SSDP discovery."""
        _LOGGER.debug("SSDP discovery: %s", discovery_info)

        # Check for vidaa_support=1 in modelDescription to filter non-Hisense devices
        model_desc = discovery_info.upnp.get("modelDescription", "")
        vidaa_support = False
        for line in model_desc.split('\n'):
            if '=' in line:
                key, _, value = line.partition('=')
                key = key.strip()
                value = value.strip()
                if key == 'vidaa_support' and value == '1':
                    vidaa_support = True
                elif key == 'brand' and value:
                    # brand is an auth input (part of client_id/credentials)
                    self._brand = value

        if not vidaa_support:
            _LOGGER.debug("SSDP device does not have vidaa_support=1, ignoring: %s",
                         discovery_info.ssdp_headers.get("_host"))
            return self.async_abort(reason="not_vidaa_tv")

        # Extract host from discovery
        self._host = discovery_info.ssdp_headers.get("_host") or discovery_info.ssdp_location
        if self._host and "://" in self._host:
            # Extract host from URL
            from urllib.parse import urlparse
            parsed = urlparse(self._host)
            self._host = parsed.hostname

        if not self._host:
            return self.async_abort(reason="no_host")

        self._discovery_info = discovery_info
        self._name = discovery_info.upnp.get("friendlyName", DEFAULT_NAME)

        # Deduplicate against already-configured TVs by HOST first. The SSDP USN
        # (a UPnP uuid) is NOT the same identity the manual/reconfigure flows use
        # as the unique_id - those key on the gettvinfo `deviceid`. Setting the
        # unique_id from the USN here would never match an existing entry, so the
        # TV would be surfaced as "new" even though it is already added. So we
        # abort on matching host (which every entry stores) BEFORE connecting, and
        # only set the real unique_id once we have the device_id below.
        for entry in self._async_current_entries():
            if entry.data.get(CONF_HOST) == self._host:
                return self.async_abort(reason="already_configured")

        # Check for certificates
        default_certfile, default_keyfile = get_default_cert_paths(self.hass)
        if not check_certs_exist(default_certfile, default_keyfile):
            # No certs found, show cert config form
            return await self.async_step_certs()

        self._certfile = default_certfile
        self._keyfile = default_keyfile

        # Validate connection and get device info
        try:
            info = await validate_connection(
                self.hass,
                self._host,
                self._port,
                certfile=self._certfile,
                keyfile=self._keyfile,
                brand=self._brand or "his",
            )
            self._name = info.get("name", self._name)
            self._device_id = info.get("device_id")
            self._model = info.get("model")
            self._sw_version = info.get("sw_version")

            if self._device_id:
                await self.async_set_unique_id(self._device_id)
                self._abort_if_unique_id_configured(updates={CONF_HOST: self._host})

        except CannotConnect:
            return self.async_abort(reason="cannot_connect")

        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm the discovered device."""
        if user_input is not None:
            return await self.async_step_pair()

        return self.async_show_form(
            step_id="confirm",
            description_placeholders={
                "name": self._name,
                "host": self._host,
            },
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> FlowResult:
        """Handle reauthentication."""
        self._host = entry_data[CONF_HOST]
        self._port = entry_data.get(CONF_PORT, DEFAULT_PORT)
        self._certfile = entry_data.get(CONF_CERTFILE)
        self._keyfile = entry_data.get(CONF_KEYFILE)
        self._device_id = entry_data.get(CONF_DEVICE_ID)
        self._name = entry_data.get(CONF_NAME) or self._name
        self._mac = generate_random_mac()  # New MAC for new auth
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm reauth and trigger pairing."""
        if user_input is not None:
            return await self.async_step_pair()

        return self.async_show_form(
            step_id="reauth_confirm",
            description_placeholders={"host": self._host},
        )

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle pairing step (PIN entry)."""
        errors: dict[str, str] = {}

        if user_input is not None and self._pairing_tv is not None:
            pin = user_input.get("pin", "")

            # Authenticate on the SAME connection that triggered the PIN. The TV
            # binds the pairing session to that MQTT connection, so a fresh
            # client here would just time out (the session would be gone).
            tv = self._pairing_tv

            try:
                # Time the auth so we can tell a rejected PIN (the TV answers
                # quickly) from no response at all (the PIN screen likely
                # expired or the TV stopped answering).
                auth_start = time.monotonic()
                success = await tv.async_authenticate(pin, timeout=10)
                auth_elapsed = time.monotonic() - auth_start

                if success:
                    # The PIN-authed connection usually won't answer
                    # getdeviceinfo (the TV only serves it on a token-authed
                    # session). Reconnect with the token we just persisted -
                    # the same session the coordinator uses - and fetch there.
                    #
                    # Capturing device_id HERE matters: the entity unique_ids
                    # and the device registry identifier are derived from it.
                    # If the entry is created without it they fall back to the
                    # entry_id, and backfilling device_id later would change
                    # those identifiers and orphan the device/entities. A miss
                    # is still not fatal - we fall back to entry_id and the
                    # coordinator surfaces model/firmware from its own fetch.
                    device_info = None
                    try:
                        await tv.async_reset()
                        if await tv.async_connect(timeout=TIMEOUT_CONNECT):
                            for _attempt in range(3):
                                device_info = await tv.async_get_device_info(timeout=5)
                                if device_info:
                                    break
                                await asyncio.sleep(1)
                    except Exception as err:  # noqa: BLE001 - best effort
                        _LOGGER.debug("Post-auth device info fetch failed: %s", err)
                    await tv.async_disconnect()
                    self._pairing_tv = None

                    if device_info:
                        # Never replace an ID we already have. A firmware
                        # update can change what the TV reports here (a MAC
                        # became "wlan"), and re-pairing after one then moved
                        # this TV onto another TV's entities.
                        self._device_id = self._device_id or device_id_from_info(
                            device_info
                        )
                        self._model = device_info.get("model_name") or self._model
                        self._sw_version = device_info.get("tv_version") or self._sw_version
                        if device_info.get("tv_name"):
                            self._name = device_info.get("tv_name")
                    else:
                        _LOGGER.warning(
                            "Auth succeeded but device info was not returned yet; "
                            "continuing - the integration will fetch it after setup"
                        )

                    new_data = {
                        CONF_HOST: self._host,
                        CONF_PORT: self._port,
                        CONF_NAME: self._name,
                        CONF_DEVICE_ID: self._device_id,
                        CONF_MAC: self._mac,  # New MAC used for auth
                        CONF_MODEL: self._model,
                        CONF_BRAND: self._brand or "his",
                        CONF_SW_VERSION: self._sw_version,
                        CONF_CERTFILE: self._certfile,
                        CONF_KEYFILE: self._keyfile,
                    }

                    # Handle reauth - update existing entry
                    if self.source == config_entries.SOURCE_REAUTH:
                        # Merge, so what the flow doesn't know (the learned
                        # Wake-on-LAN MAC) or couldn't fetch (None) is kept.
                        return self.async_update_reload_and_abort(
                            self._get_reauth_entry(),
                            data_updates={
                                key: value
                                for key, value in new_data.items()
                                if value is not None
                            },
                        )

                    # Set unique ID to prevent duplicates
                    if self._device_id:
                        await self.async_set_unique_id(self._device_id)
                        self._abort_if_unique_id_configured(
                            updates={CONF_HOST: self._host, CONF_PORT: self._port}
                        )

                    # Create the config entry
                    return self.async_create_entry(
                        title=self._name,
                        data=new_data,
                    )

                # Auth failed. Drop the (now stale) session; the block below
                # re-triggers a fresh PIN so the user can try again.
                # is_authenticated distinguishes "PIN accepted but no token"
                # from a plain rejection; timing distinguishes a rejection
                # (fast) from no response (~full timeout).
                authed = tv.is_authenticated
                await tv.async_disconnect()
                self._pairing_tv = None
                if not authed and auth_elapsed < 8:
                    _LOGGER.warning("TV rejected the PIN")
                    errors["base"] = "invalid_pin"
                else:
                    _LOGGER.warning(
                        "No authentication response from TV after %.1fs "
                        "(PIN may have expired or the TV stopped responding)",
                        auth_elapsed,
                    )
                    errors["base"] = "no_auth_response"

            except Exception as err:
                _LOGGER.exception("Error during pairing: %s", err)
                errors["base"] = "pairing_failed"
                try:
                    await tv.async_disconnect()
                except Exception:
                    pass
                self._pairing_tv = None

        # Trigger the PIN dialog and KEEP the connection open so authenticate()
        # (on the next form submission) runs on the same session. We only do
        # this when there's no live pairing session - i.e. on first entry or
        # after a failed attempt that needs a fresh PIN.
        if self._pairing_tv is None:
            # brand is an auth input. SSDP discovery already captured it from
            # the descriptor; for the manual entry path, probe the TV's UPnP
            # descriptor before connecting.
            if not self._brand and self._host:
                try:
                    device = await self.hass.async_add_executor_job(
                        probe_ip, self._host
                    )
                    if device and device.brand:
                        self._brand = device.brand
                except Exception as err:  # noqa: BLE001 - best effort, falls back to "his"
                    _LOGGER.debug("Could not probe brand for %s: %s", self._host, err)

            # Discard any saved token BEFORE the client exists. pyvidaa loads
            # saved credentials (client_id, username, password) when it builds
            # its client, and replays them on connect. Re-pairing exists because
            # those credentials are no longer accepted, so replaying them gets
            # CONNACK 4 and pyvidaa then refuses to send the pairing request -
            # the PIN never appears. tv.clear_saved_token() can't be used for
            # this: AsyncVidaaTV builds its client lazily, so before connect it
            # silently does nothing, and after connect it is too late.
            await self.hass.async_add_executor_job(
                _delete_saved_token, self._host, self._port
            )

            tv = AsyncVidaaTV(
                host=self._host,
                port=self._port,
                certfile=self._certfile,
                keyfile=self._keyfile,
                use_dynamic_auth=True,
                mac_address=self._mac,
                brand=self._brand or "his",
                enable_persistence=True,
            )

            pin_shown = False
            try:
                connected = await tv.async_connect(timeout=TIMEOUT_CONNECT)

                # Request pairing even if the connect was REFUSED. A TV whose
                # saved credentials have gone stale rejects the MQTT connection
                # (CONNACK 4, "bad username or password") - which is precisely
                # when re-pairing is needed. Gating the pairing request behind a
                # successful connect made that unrecoverable: you could not pair
                # because you were not authenticated, and could not authenticate
                # without pairing, so the PIN never appeared.
                #
                # async_start_pairing() publishes on its own and the TV shows the
                # PIN regardless, so try it either way and only give up if it
                # actually raises.
                if not connected:
                    _LOGGER.debug(
                        "Connect refused (stale credentials?); requesting "
                        "pairing anyway - this is the case re-pairing is for"
                    )
                try:
                    # wait_for_pin makes the TV confirm the dialog is actually on
                    # screen, rather than assuming it appeared.
                    started = await tv.async_start_pairing(
                        wait_for_pin=TIMEOUT_PIN_DIALOG
                    )
                    # Hold the connection for the authenticate step.
                    self._pairing_tv = tv
                    pin_shown = bool(started)
                except Exception as pair_err:  # noqa: BLE001
                    _LOGGER.warning(
                        "Pairing request failed on %s: %s", self._host, pair_err
                    )
                    pin_shown = False
                    self._pairing_tv = None
                    errors["base"] = "cannot_connect"
                    await tv.async_disconnect()
                else:
                    if not started:
                        # start_pairing() returns False (and logs "Not connected
                        # to TV") rather than raising, so a bare call looks like
                        # success. Asking for a PIN the TV never displayed is
                        # worse than reporting the failure.
                        _LOGGER.warning(
                            "TV did not confirm the PIN dialog on %s", self._host
                        )
                        pin_shown = False
                        self._pairing_tv = None
                        errors["base"] = "tv_not_responding"
                        await tv.async_disconnect()
            except Exception as err:
                _LOGGER.warning("Could not trigger PIN dialog: %s", err)
                errors["base"] = "cannot_connect"
                try:
                    await tv.async_disconnect()
                except Exception:
                    pass

            # Only show PIN form if we successfully triggered the dialog
            if not pin_shown and not user_input:
                # Can't show PIN on TV - abort with helpful message
                return self.async_abort(reason="tv_not_responding")

        return self.async_show_form(
            step_id="pair",
            data_schema=vol.Schema(
                {
                    vol.Required("pin"): str,
                }
            ),
            errors=errors,
            description_placeholders={
                "name": self._name,
                "host": self._host,
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Create the options flow."""
        return VidaaTVOptionsFlow()


class VidaaTVOptionsFlow(config_entries.OptionsFlow):
    """Handle options flow for Hisense TV."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage the options."""
        if user_input is not None:
            # Store only a real MAC; drop anything else so the learned hardware
            # MAC is used instead.
            cleaned = dict(user_input)
            mac = normalize_mac(cleaned.pop("wol_mac", None))
            if mac:
                cleaned["wol_mac"] = mac
            return self.async_create_entry(title="", data=cleaned)

        options = self.config_entry.options
        current_interval = options.get("scan_interval", SCAN_INTERVAL)
        # WoL target shown in the form: the saved option if it is a real MAC,
        # else the hardware MAC learned from the TV, else device_id if THAT is
        # a MAC. Never a non-MAC: on newer firmware device_id is "wlan", and
        # pre-filling it meant simply saving this form stored "wlan" as the
        # Wake-on-LAN address.
        data = self.config_entry.data
        current_wol_mac = next(
            (
                mac
                for mac in map(
                    normalize_mac,
                    (
                        options.get("wol_mac"),
                        data.get(CONF_HW_MAC),
                        data.get(CONF_DEVICE_ID),
                    ),
                )
                if mac
            ),
            "",
        )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "scan_interval",
                        default=current_interval,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=10,
                            max=300,
                            step=5,
                            mode=NumberSelectorMode.SLIDER,
                            unit_of_measurement="seconds",
                        )
                    ),
                    vol.Optional(
                        "wol_mac",
                        default=current_wol_mac,
                    ): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    # suggested_value (not default) so clearing the field
                    # actually removes the action instead of restoring it.
                    vol.Optional(
                        CONF_TURN_ON_ACTION,
                        description={
                            "suggested_value": options.get(CONF_TURN_ON_ACTION)
                        },
                    ): ActionSelector(),
                    vol.Optional(
                        CONF_TURN_OFF_ACTION,
                        description={
                            "suggested_value": options.get(CONF_TURN_OFF_ACTION)
                        },
                    ): ActionSelector(),
                    vol.Optional(
                        CONF_ARC_VOLUME_ENTITY,
                        description={
                            "suggested_value": options.get(CONF_ARC_VOLUME_ENTITY)
                        },
                    ): EntitySelector(EntitySelectorConfig(domain="media_player")),
                }
            ),
        )


class CannotConnect(Exception):
    """Error to indicate we cannot connect."""
