"""Stable identity for each TV.

Device and entity unique IDs are built from the entry's ``device_id``. That used
to be whatever the TV reported as ``network_type``, which older firmware fills
with the MAC of the active interface. Newer firmware puts the interface NAME
there instead ("wlan"), so every updated TV reported the same "unique" ID: two
TVs collided, and Home Assistant let whichever loaded first own the entities.

So: take a MAC when a TV is first added, never replace it afterwards, and repair
entries that were already saved with an interface name.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import CONF_DEVICE_ID, CONF_HW_MAC, DOMAIN

_LOGGER = logging.getLogger(__name__)

# Values newer firmware reports as network_type. None of them identify a TV.
_INTERFACE_NAMES = frozenset(
    {"wlan", "wlan0", "wifi", "wireless", "eth", "eth0", "ethernet", "lan", "wired"}
)


def bare_mac(value: Any) -> str | None:
    """Return 12 lowercase hex digits for anything that is a MAC, else None."""
    bare = str(value or "").replace(":", "").replace("-", "").strip().lower()
    if len(bare) == 12 and all(c in "0123456789abcdef" for c in bare):
        # All-zero is what a missing interface reports, not an address.
        return bare if bare.strip("0") else None
    return None


def is_shared_id(value: Any) -> bool:
    """Whether this is an interface name rather than something unique to a TV."""
    return str(value or "").strip().lower() in _INTERFACE_NAMES


def device_id_from_info(info: dict[str, Any] | None) -> str | None:
    """Pick a unique ID for a NEW TV from its getdeviceinfo reply.

    eth0 before wlan0, always in the same order, so the choice does not depend
    on how the TV happens to be connected on the day it is added.
    """
    info = info or {}
    for key in ("network_type", "eth0", "wlan0", "wifi_mac", "mac"):
        if mac := bare_mac(info.get(key)):
            return mac
    other = info.get("network_type")
    return None if is_shared_id(other) else (other or None)


@callback
def async_repair_identity(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Move an entry off a shared ID such as "wlan", keeping its entities.

    Must run before the platforms are set up. Only registry rows that belong to
    THIS entry are touched. Entity IDs, names, areas and history are kept.
    """
    old_id = entry.data.get(CONF_DEVICE_ID)
    if not is_shared_id(old_id):
        return

    # The entry's own unique_id first: a re-pair overwrote device_id but not
    # that, so it still holds the ID the TV was originally added with.
    new_id = (
        bare_mac(entry.unique_id)
        or bare_mac(entry.data.get(CONF_HW_MAC))
        or entry.entry_id
    )
    _LOGGER.warning(
        "%s was identified as %r, which is not unique to one TV; now using %s",
        entry.title, old_id, new_id,
    )

    entities = er.async_get(hass)
    prefix = f"{old_id}_"
    for reg in er.async_entries_for_config_entry(entities, entry.entry_id):
        if not reg.unique_id.startswith(prefix):
            continue
        unique_id = f"{new_id}_{reg.unique_id[len(prefix):]}"
        clash = entities.async_get_entity_id(reg.domain, DOMAIN, unique_id)
        if clash:
            _LOGGER.warning(
                "Leaving %s as it is: %s already has its ID", reg.entity_id, clash
            )
            continue
        entities.async_update_entity(reg.entity_id, new_unique_id=unique_id)

    devices = dr.async_get(hass)
    own = dr.async_entries_for_config_entry(devices, entry.entry_id)
    if not any((DOMAIN, new_id) in device.identifiers for device in own):
        for device in own:
            if (DOMAIN, old_id) in device.identifiers:
                devices.async_update_device(
                    device.id,
                    new_identifiers=(device.identifiers - {(DOMAIN, old_id)})
                    | {(DOMAIN, new_id)},
                )
                break

    updates: dict[str, Any] = {"data": {**entry.data, CONF_DEVICE_ID: new_id}}
    if is_shared_id(entry.unique_id):
        # Otherwise adding another TV aborts as "already configured".
        updates["unique_id"] = new_id
    hass.config_entries.async_update_entry(entry, **updates)
