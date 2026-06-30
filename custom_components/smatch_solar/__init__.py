"""The Smatch Solar integration.

See .ai-docs/PLAN-ha-integration.md §3 (Integration Lifecycle)
and §4 (Double-Coordinator Architecture).

Step 3 wires the ``CatchMonocleClient`` to HA:

* login (raises ``ConfigEntryAuthFailed`` on bad creds)
* ``fetch_static_data()`` (once — names don't change)
* extract the site's timezone offset from locations
* start the energy poller (immediate-fire, then 60s ± 7s — app cadence)
* start the Socket.IO live feed
* store the client + tasks in ``hass.data[DOMAIN][entry_id]`` so
  platforms (Step 5) and ``async_unload_entry`` can find them
* forward to the sensor platform (others come in Step 6)

Step 4 adds the two coordinators:

* the **push coordinator** is created first; its ``handle_event``
  is passed to the client as ``on_event`` so the socketio handler
  can push live ``LiveEvent`` updates into it. The client is then
  bound back to the push coordinator via ``push_coordinator.bind_client(client)``
  (chicken-and-egg: the client needs the callback; the coordinator
  needs the client to check ``requires_reauth``).
* the **energy coordinator** is created after the client (it just
  reads the client's cache, no callback wiring needed).

On unload, the tasks in ``hass.data[...]["tasks"]`` are cancelled
explicitly (belt-and-braces alongside ``client.close()``), the
client is closed, the per-entry data is popped, and the
coordinators are ``None``'d out so any stale references can be
GC'd.
"""
from __future__ import annotations

import asyncio
import logging

import aiohttp

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
)
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client import (
    CatchApiError,
    CatchAuthError,
    CatchMonocleClient,
)

from .const import DEFAULT_HOST, DOMAIN
from .data import SmatchSolarData
from .coordinator import (
    CatchEnergyCoordinator,
    CatchPowerPushCoordinator,
)
from .helpers import extract_location_label, extract_tz_offset_sec, get_actor_ids

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Smatch Solar from a config entry.

    See .ai-docs/PLAN-ha-integration.md §3 for the full sequence and
    the rationale for each error path.
    """
    host = entry.data.get("host", DEFAULT_HOST)
    username = entry.data.get("username", "<unknown>")
    _LOGGER.debug(
        "Smatch Solar setup starting: entry_id=%s host=%s username=%s",
        entry.entry_id, host, username,
    )

    # 1. HA's shared aiohttp session — passed to the client so the
    #    engineio layer (Step 1.5) doesn't leak its own session.
    session = async_get_clientsession(hass)
    _LOGGER.debug(
        "Got shared aiohttp session: present=%s", session is not None,
    )

    # 2. Create the push coordinator FIRST so we can pass its
    #    ``handle_event`` to the client as the ``on_event`` callback
    #    (chicken-and-egg: the client needs the callback, the
    #    coordinator needs the client to check ``requires_reauth`` —
    #    we break it by creating the coordinator first and then
    #    binding the client to it once it exists).
    push_coordinator = CatchPowerPushCoordinator(hass, _LOGGER)
    _LOGGER.debug("Created push coordinator (push_name=%s)", push_coordinator.name)

    # 3. Instantiate the client from the entry's stored creds.
    client = CatchMonocleClient(
        host=host,
        username=username,
        password=entry.data["password"],
        session=session,
        on_event=push_coordinator.handle_event,
    )
    push_coordinator.bind_client(client)
    _LOGGER.debug(
        "Created client (host=%s username=%s on_event_callback=bound)",
        host, username,
    )

    # 4. Login. Any ``CatchAuthError`` here means the stored creds are
    #    bad or expired — surface as ``ConfigEntryAuthFailed`` so HA
    #    kicks off the reauth flow (§2b).
    _LOGGER.debug(
        "Login: starting POST /auth/login (host=%s username=%s)",
        host, username,
    )
    try:
        await client.login()
    except CatchAuthError as err:
        _LOGGER.warning(
            "Login failed: invalid credentials or expired token "
            "(host=%s username=%s): %s",
            host, username, err,
        )
        await client.close()
        raise ConfigEntryAuthFailed(str(err)) from err
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
        _LOGGER.warning(
            "Login failed: server unreachable (host=%s username=%s): %s",
            host, username, err,
        )
        await client.close()
        raise ConfigEntryNotReady("Cannot connect") from err
    _LOGGER.info(
        "Login successful: location_id=%s host=%s username=%s",
        client.location_id, host, username,
    )

    # 5. From here login succeeded; if anything else fails we still own
    #    a client with a valid token. Catch ``CatchAuthError`` separately
    #    (token expired between login and the next call) so the user
    #    reauths; catch everything else as transient and let HA retry.
    _LOGGER.debug(
        "Fetch static data: starting (locations, devices, actors)",
    )
    try:
        await client.fetch_static_data()
        actor_ids = get_actor_ids(client.actors_data)
        location_info = extract_location_label(client.locations_data)
        _LOGGER.info(
            "Fetched static data: locations=%d devices=%d actors=%d; "
            "actor_ids=%s; location=%s",
            len(client.locations_data or []),
            len(client.devices_data or []),
            len(client.actors_data or []),
            actor_ids,
            location_info,
        )
        tz_offset = extract_tz_offset_sec(client.locations_data)
        if tz_offset is not None:
            client.set_energy_tz_offset(tz_offset)
            _LOGGER.info(
                "Timezone offset extracted from locations: %d sec "
                "(applied to energy poller)",
                tz_offset,
            )
        else:
            _LOGGER.debug(
                "No timezone offset in locations; client default "
                "applies (36000 sec = AEST)",
            )
        _LOGGER.debug("Starting energy poller (immediate-fire, then 60s)")
        await client.start_energy_poller()
        _LOGGER.info("Energy poller started")
        _LOGGER.debug("Starting Socket.IO connection to %s", host)
        await client.start_socketio()
        _LOGGER.info("Socket.IO connection started")
    except CatchAuthError as err:
        _LOGGER.warning(
            "Post-login auth error during setup (host=%s username=%s): %s",
            host, username, err,
        )
        await client.close()
        raise ConfigEntryAuthFailed(str(err)) from err
    except (CatchApiError, asyncio.TimeoutError, OSError) as err:
        _LOGGER.warning(
            "Transient setup failure (host=%s username=%s): %s",
            host, username, err,
        )
        await client.close()
        raise ConfigEntryNotReady("Cannot connect") from err

    # 6. Create the energy coordinator (it just reads the client's
    #    cache, so it can be constructed after the client is up).
    energy_coordinator = CatchEnergyCoordinator(hass, _LOGGER, client)
    _LOGGER.debug(
        "Created energy coordinator (update_interval=%s)",
        energy_coordinator.update_interval,
    )

    # 7. Persist the client + coordinators + long-running tasks so
    #    the platforms (Step 5) can find them and
    #    ``async_unload_entry`` can clean them up. The task list
    #    is the canonical belt-and-braces store: ``client.close()``
    #    cancels both internally, but iterating the list here
    #    future-proofs us when a third long-running task is added.
    tasks = client.tasks
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = SmatchSolarData(
        client=client,
        push_coordinator=push_coordinator,
        energy_coordinator=energy_coordinator,
        tasks=tasks,
    )
    _LOGGER.debug(
        "Stored entry data in hass.data[DOMAIN][entry_id] (tasks=%d)",
        len(tasks),
    )

    # 8. Forward to the sensor platform (others come in Step 6).
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _LOGGER.info(
        "Smatch Solar entry %s set up successfully (platforms=%s)",
        entry.entry_id, list(PLATFORMS),
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry.

    Cancels the tracked tasks (belt-and-braces — ``client.close()``
    also cancels them), closes the client, unloads platforms, and
    pops the per-entry data.
    """
    _LOGGER.debug("Smatch Solar unload starting: entry_id=%s", entry.entry_id)
    data: SmatchSolarData | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)

    # Belt-and-braces task cancellation. The client's close() cancels
    # both internally, but the explicit list is the canonical place
    # to add new long-running tasks in the future.
    cancelled = 0
    for task in (data.tasks if data is not None else []):
        if not task.done():
            task.cancel()
            cancelled += 1
    _LOGGER.debug("Cancelled %d tracked task(s)", cancelled)

    # Shut down coordinators' periodic timers so they don't keep
    # firing stale-check warnings after the entry is gone.
    for coord in (
        data.push_coordinator if data is not None else None,
        data.energy_coordinator if data is not None else None,
    ):
        if coord is not None:
            await coord.async_shutdown()

    # Close the client: stops the energy poller, disconnects the
    # websocket, releases the aiohttp session if we own it.
    client = data.client if data is not None else None
    if client is not None:
        _LOGGER.debug(
            "Closing Catch client (stops poller, disconnects socketio, "
            "releases aiohttp session)",
        )
        await client.close()
    else:
        _LOGGER.debug("No client to close (entry was partially set up)")

    # Unload platforms. Returns True if all platforms unloaded cleanly.
    unloaded = await hass.config_entries.async_unload_platforms(
        entry, PLATFORMS,
    )
    _LOGGER.debug("Platforms unloaded: %s", unloaded)

    # Pop the per-entry data only on a clean unload; if platforms
    # couldn't unload, leave the data in place for HA to retry.
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        _LOGGER.info("Smatch Solar entry %s unloaded", entry.entry_id)
    else:
        _LOGGER.warning(
            "Smatch Solar entry %s unload incomplete; keeping data for "
            "HA to retry",
            entry.entry_id,
        )

    return unloaded
