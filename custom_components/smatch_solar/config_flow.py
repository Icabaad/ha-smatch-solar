"""Config flow for Smatch Solar.

See .ai-docs/PLAN-ha-integration.md §2a (Initial Setup) and §2b
(Long-term Durability & Password Rotation).

``async_step_user`` (§2a):
  1. Show the form (username / password / optional host).
  2. On submit, instantiate a ``CatchMonocleClient`` with HA's
     shared aiohttp session and the form's values, then
     ``await client.login()``:
     - ``CatchAuthError`` → ``errors={"base": "invalid_auth"}``
       (bad creds; user retypes).
     - ``CatchApiError`` / ``asyncio.TimeoutError`` / ``OSError`` →
       ``errors={"base": "cannot_connect"}`` (transient; user can
       retry).
  3. On success: ``self.async_create_entry(title=..., data=user_input)``.
     The client is closed before the entry is created — the
     integration's ``async_setup_entry`` builds its own client from
     the stored creds; we don't want to leak the validation client
     by handing its session over.

``async_step_reauth`` (§2b):
  Triggered by ``ConfigEntryAuthFailed`` in ``async_setup_entry``
  (the stored creds are bad or expired). Standard HA two-step
  pattern: ``reauth`` immediately delegates to ``reauth_confirm``,
  which shows a password-only form (the existing username is
  preserved). On successful login, ``async_update_entry`` swaps the
  password in and ``async_reload`` the entry so setup re-runs with
  the new creds. On ``CatchAuthError`` the form is re-shown with
  ``invalid_auth``; the entry is not modified, no reload.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import ConfigFlow
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client import (
    CatchApiError,
    CatchAuthError,
    CatchMonocleClient,
)

from .const import DEFAULT_HOST, DOMAIN

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required("username"): str,
        vol.Required("password"): str,
        vol.Optional("host", default=DEFAULT_HOST): str,
    }
)


STEP_REAUTH_DATA_SCHEMA = vol.Schema(
    {vol.Required("password"): str}
)


class CatchSolarConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Smatch Solar."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        """Handle the initial user step (§2a)."""
        if user_input is None:
            _LOGGER.debug("Config flow: showing initial user form")
            return self.async_show_form(
                step_id="user", data_schema=STEP_USER_DATA_SCHEMA,
            )

        host = user_input.get("host", DEFAULT_HOST)
        username = user_input.get("username", "<unknown>")
        _LOGGER.debug(
            "Config flow: validating credentials (username=%s host=%s)",
            username, host,
        )

        # Validate the credentials by trying to log in. This is the
        # single source of truth for "are these creds valid?" — we
        # don't want to silently create an entry that will fail on
        # the next refresh.
        session = async_get_clientsession(self.hass)
        client = CatchMonocleClient(
            host=host,
            username=username,
            password=user_input["password"],
            session=session,
        )
        _LOGGER.debug(
            "Config flow: attempting login (POST /auth/login) "
            "host=%s username=%s",
            host, username,
        )
        try:
            await client.login()
        except CatchAuthError as err:
            # Bad creds. Close the client (releases the aiohttp
            # session if we own it) and re-show the form.
            _LOGGER.warning(
                "Config flow: invalid credentials (username=%s host=%s): %s",
                username, host, err,
            )
            await client.close()
            return self.async_show_form(
                step_id="user",
                data_schema=STEP_USER_DATA_SCHEMA,
                errors={"base": "invalid_auth"},
            )
        except (CatchApiError, asyncio.TimeoutError, OSError, aiohttp.ClientError) as err:
            # Transient failure (network down, 5xx, timeout). The
            # user can retry; we close the client either way.
            _LOGGER.warning(
                "Config flow: cannot connect (username=%s host=%s): %s",
                username, host, err,
            )
            await client.close()
            return self.async_show_form(
                step_id="user",
                data_schema=STEP_USER_DATA_SCHEMA,
                errors={"base": "cannot_connect"},
            )

        # Login succeeded. Close the validation client — the
        # integration's ``async_setup_entry`` builds its own from
        # the stored creds (with the same shared session).
        _LOGGER.info(
            "Config flow: login successful, creating entry "
            "(username=%s host=%s location_id=%s)",
            username, host, client.location_id,
        )
        await client.close()

        # Use the location ID as the unique identifier to prevent
        # duplicate entries for the same Catch site.
        await self.async_set_unique_id(client.location_id)
        self._abort_if_unique_id_configured()

        return self.async_create_entry(
            title="Smatch Solar", data=user_input,
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any],
    ) -> FlowResult:
        """Handle the reauth step (§2b).

        The framework passes the existing entry's data so the user
        can be told which account is being re-authed. We immediately
        delegate to ``reauth_confirm`` (standard HA two-step
        pattern).
        """
        _LOGGER.debug(
            "Config flow: reauth triggered (entry username=%s host=%s)",
            entry_data.get("username"),
            entry_data.get("host", DEFAULT_HOST),
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        """Confirm the reauth step with the new password.

        The form is password-only — the username is the existing
        one (taken from ``self._get_reauth_entry().data``).
        """
        if user_input is None:
            _LOGGER.debug("Config flow: showing reauth form (password-only)")
            # The reauth form's description string contains
            # ``{username}`` (see strings.json) — the frontend
            # renders this as "The saved credentials for
            # <username> are no longer valid. Enter the new
            # password." Without ``description_placeholders`` HA's
            # formatjs errors out with MISSING_VALUE and the form
            # doesn't render. Pull the username from the entry
            # being re-authed (set in ``async_step_reauth``).
            reauth_entry = self._get_reauth_entry()
            username = reauth_entry.data.get("username", "<unknown>")
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=STEP_REAUTH_DATA_SCHEMA,
                description_placeholders={"username": username},
            )

        # Validate the new password with the existing username +
        # host from the entry being re-authed.
        entry = self._get_reauth_entry()
        host = entry.data.get("host", DEFAULT_HOST)
        username = entry.data.get("username", "<unknown>")
        _LOGGER.debug(
            "Config flow: validating new password for reauth "
            "(username=%s host=%s)",
            username, host,
        )
        session = async_get_clientsession(self.hass)
        client = CatchMonocleClient(
            host=host,
            username=username,
            password=user_input["password"],
            session=session,
        )
        _LOGGER.debug(
            "Config flow: attempting reauth login (POST /auth/login) "
            "username=%s host=%s",
            username, host,
        )
        try:
            await client.login()
        except CatchAuthError as err:
            _LOGGER.warning(
                "Config flow: reauth failed, invalid password "
                "(username=%s host=%s): %s",
                username, host, err,
            )
            await client.close()
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=STEP_REAUTH_DATA_SCHEMA,
                errors={"base": "invalid_auth"},
            )
        except (CatchApiError, asyncio.TimeoutError, OSError, aiohttp.ClientError) as err:
            _LOGGER.warning(
                "Config flow: reauth failed, cannot connect "
                "(username=%s host=%s): %s",
                username, host, err,
            )
            await client.close()
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=STEP_REAUTH_DATA_SCHEMA,
                errors={"base": "cannot_connect"},
            )

        _LOGGER.info(
            "Config flow: reauth successful, updating entry and "
            "reloading (username=%s host=%s)",
            username, host,
        )
        await client.close()

        # Update the entry: keep everything, swap in the new
        # password. ``async_update_entry`` is a ``@callback`` (sync)
        # in real HA — don't ``await`` it.
        self.hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, "password": user_input["password"]},
        )
        # Reload the entry so ``async_setup_entry`` re-runs with the
        # new creds. This is async.
        await self.hass.config_entries.async_reload(entry.entry_id)
        _LOGGER.debug(
            "Config flow: reauth entry updated and reload triggered "
            "(entry_id=%s)",
            entry.entry_id,
        )
        return self.async_abort(reason="reauth_successful")
