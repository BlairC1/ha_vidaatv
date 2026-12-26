"""Tests for the stable per-TV identity and the repair of shared "wlan" IDs."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.vidaa_tv.const import DOMAIN
from custom_components.vidaa_tv.identity import device_id_from_info

BEDROOM_MAC = "4c24ce8c6147"
LOUNGE_MAC = "bc5c17cdb67e"
SUFFIXES = {
    "media_player": ["media_player"],
    "remote": ["remote"],
    "switch": ["audio_only", "debug_logging"],
    "sensor": ["channel_num", "channel_name", "audio_output", "source_detail"],
}


def _entry(hass, title, host, device_id, unique_id, hw_mac):
    entry = MockConfigEntry(
        domain=DOMAIN, title=title, unique_id=unique_id,
        data={"host": host, "port": 36669, "mac": "02:11:22:33:44:55",
              "device_id": device_id, "hw_mac": hw_mac, "name": title,
              "certfile": "/c.pem", "keyfile": "/c.key", "brand": "his"},
    )
    entry.add_to_hass(hass)
    return entry


def _unreachable():
    return patch(
        "custom_components.vidaa_tv.coordinator."
        "VidaaTVDataUpdateCoordinator._async_is_reachable",
        AsyncMock(return_value=False),
    )


def _tv():
    tv = MagicMock(is_connected=False, state={}, is_muted=False, _init_kwargs={})
    for name in ("async_connect", "async_disconnect", "async_reset"):
        setattr(tv, name, AsyncMock(return_value=False))
    return tv


@pytest.fixture
def collided(hass: HomeAssistant):
    """Both TVs saved as "wlan"; the bedroom entry owns the entities."""
    bedroom = _entry(hass, "Bedroom TV", "192.0.2.242", "wlan", BEDROOM_MAC, BEDROOM_MAC)
    lounge = _entry(hass, "Lounge TV", "192.0.2.244", "wlan", "wlan", LOUNGE_MAC)
    devices, entities = dr.async_get(hass), er.async_get(hass)
    bed_dev = devices.async_get_or_create(
        config_entry_id=bedroom.entry_id, identifiers={(DOMAIN, "wlan")}, name="Bedroom TV")
    lounge_dev = devices.async_get_or_create(
        config_entry_id=lounge.entry_id, identifiers={(DOMAIN, "wlan")}, name="Lounge TV")
    for domain, suffixes in SUFFIXES.items():
        for suffix in suffixes:
            entities.async_get_or_create(
                domain, DOMAIN, f"wlan_{suffix}", config_entry=bedroom,
                device_id=bed_dev.id, suggested_object_id=f"bedroom_bedroom_tv_{suffix}")
    for suffix in ("statetype", "chipplatform"):
        entities.async_get_or_create(
            "sensor", DOMAIN, f"wlan_{suffix}", config_entry=lounge,
            device_id=lounge_dev.id, suggested_object_id=f"lounge_lounge_tv_{suffix}",
            disabled_by=er.RegistryEntryDisabler.USER)
    return bedroom, lounge, bed_dev, lounge_dev


@pytest.mark.parametrize("bedroom_first", [True, False])
async def test_collided_tvs_are_separated(hass, collided, caplog, bedroom_first):
    bedroom, lounge, bed_dev, _ = collided
    entities, devices = er.async_get(hass), dr.async_get(hass)
    before = {e.entity_id: e.id for e in er.async_entries_for_config_entry(
        entities, bedroom.entry_id)}
    with _unreachable(), patch(
        "custom_components.vidaa_tv.AsyncVidaaTV", side_effect=lambda **k: _tv()):
        order = (bedroom, lounge) if bedroom_first else (lounge, bedroom)
        assert await hass.config_entries.async_setup(order[0].entry_id)
        await hass.async_block_till_done()
        if order[1].state is config_entries.ConfigEntryState.NOT_LOADED:
            await hass.config_entries.async_setup(order[1].entry_id)
        await hass.async_block_till_done()

    assert "does not generate unique IDs" not in caplog.text
    assert bedroom.data["device_id"] == BEDROOM_MAC
    assert lounge.data["device_id"] == LOUNGE_MAC == lounge.unique_id
    assert bedroom.unique_id == BEDROOM_MAC

    bed = er.async_entries_for_config_entry(entities, bedroom.entry_id)
    lou = er.async_entries_for_config_entry(entities, lounge.entry_id)
    now = {e.entity_id: e.id for e in bed}
    assert before.items() <= now.items()          # same rows, same entity_ids
    assert all(e.unique_id.startswith(f"{BEDROOM_MAC}_") for e in bed)
    assert all(e.unique_id.startswith(f"{LOUNGE_MAC}_") for e in lou)
    assert {e.unique_id.split("_", 1)[1] for e in lou} == {
        e.unique_id.split("_", 1)[1] for e in bed}
    assert entities.async_get("sensor.lounge_lounge_tv_statetype").disabled_by
    assert {e.device_id for e in bed} == {bed_dev.id}
    assert (DOMAIN, BEDROOM_MAC) in devices.async_get(bed_dev.id).identifiers
    for e in (bedroom, lounge):
        assert len(dr.async_entries_for_config_entry(devices, e.entry_id)) == 1
    print("LOUNGE IDS", sorted(e.entity_id for e in lou))


async def test_good_id_is_left_alone(hass):
    entry = _entry(hass, "TV", "192.0.2.1", BEDROOM_MAC, BEDROOM_MAC, BEDROOM_MAC)
    data = dict(entry.data)
    with _unreachable(), patch(
        "custom_components.vidaa_tv.AsyncVidaaTV", side_effect=lambda **k: _tv()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert dict(entry.data) == data


async def test_reauth_keeps_identity_after_firmware_change(hass):
    """The 16 Dec failure: re-pairing a TV that now reports "wlan"."""
    entry = _entry(hass, "Bedroom TV", "192.0.2.242", BEDROOM_MAC, BEDROOM_MAC, BEDROOM_MAC)
    tv = _tv()
    tv.async_connect = AsyncMock(return_value=True)
    tv.async_start_pairing = AsyncMock(return_value=True)
    tv.async_authenticate = AsyncMock(return_value=True)
    tv.async_get_device_info = AsyncMock(return_value={
        "network_type": "wlan", "eth0": "aa:aa:aa:aa:aa:aa", "wlan0": BEDROOM_MAC,
        "model_name": "40A33EXVT_0002", "tv_version": "V0000.09.62W.Q1002",
        "tv_name": "Bedroom TV"})
    base = "custom_components.vidaa_tv"
    with patch(f"{base}.config_flow.AsyncVidaaTV", return_value=tv), patch(
        f"{base}.config_flow.probe_ip", return_value=None), patch(
        f"{base}.config_flow._delete_saved_token"), patch(
        f"{base}.async_setup_entry", return_value=True):
        flow = await entry.start_reauth_flow(hass)
        flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
        assert flow["step_id"] == "pair"
        flow = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {"pin": "1234"})
        await hass.async_block_till_done()
    assert flow["type"] == "abort" and flow["reason"] == "reauth_successful"
    assert entry.data["device_id"] == BEDROOM_MAC
    assert entry.data["hw_mac"] == BEDROOM_MAC
    assert entry.data["sw_version"] == "V0000.09.62W.Q1002"
    assert entry.data["mac"] != "02:11:22:33:44:55"


@pytest.mark.parametrize(("info", "expected"), [
    ({"network_type": BEDROOM_MAC, "eth0": "11:22:33:44:55:66"}, BEDROOM_MAC),
    ({"network_type": "wlan", "eth0": "88:B8:63:EB:73:B1", "wlan0": LOUNGE_MAC}, "88b863eb73b1"),
    ({"network_type": "wlan", "eth0": "00:00:00:00:00:00", "wlan0": LOUNGE_MAC}, LOUNGE_MAC),
    ({"network_type": "wlan"}, None),
    ({"network_type": "opaque-id"}, "opaque-id"),
    (None, None),
])
def test_device_id_from_info(info, expected):
    assert device_id_from_info(info) == expected
