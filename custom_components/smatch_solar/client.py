"""Catch Power Monocle API + Socket.IO client.

HA-agnostic. Uses aiohttp + python-socketio. Returns plain dicts/data so it can
be reused directly by the Home Assistant integration later.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections import deque
from typing import Any, Awaitable, Callable

import aiohttp
import socketio

logger = logging.getLogger(__name__)

DEFAULT_HOST = "https://monocle0.edde.world"

# Event callback type: async fn(event_name, data)
EventCallback = Callable[[str, Any], Awaitable[None]]
# WS state callback: async fn(connected: bool)
WsStateCallback = Callable[[bool], Awaitable[None] | None]


def default_headers() -> dict[str, str]:
    """Headers that mimic the Android Monocle webview app.

    The server appears to gate on several of these (origin, referer,
    x-requested-with, UA). Keep them. accept-encoding is forced to
    gzip/deflate only — aiohttp decodes those natively; br/zstd would arrive
    undecoded.
    """
    return {
        "Authorization": "",
        "sec-ch-ua-platform": "Android",
        "sec-ch-ua": 'Chromium";v="134", "Not:A-Brand";v="24", "Android WebView";v="134"',
        "sec-ch-ua-mobile": "?1",
        "origin": "https://themonocleapp.catchpower.com.au",
        "x-requested-with": "au.com.catchpower.monocle",
        "sec-fetch-site": "cross-site",
        "sec-fetch-mode": "cors",
        "sec-fetch-dest": "empty",
        "referer": "https://themonocleapp.catchpower.com.au/",
        "accept-encoding": "gzip, deflate",
        "accept-language": "en-US,en;q=0.9",
        "priority": "u=1, i",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 16; sdk_gphone64_x86_64 "
            "Build/BE4B.251210.005; wv) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Version/4.0 Chrome/134.0.6998.135 Mobile Safari/537.36"
        ),
        "Content-Type": "application/json",
    }


class CatchAuthError(Exception):
    """Authentication failed (bad creds / expired token that re-login couldn't fix)."""


class CatchApiError(Exception):
    """Generic API error."""


class CatchMonocleClient:
    """Wraps the Monocle REST API + Socket.IO live feed.

    Owns an aiohttp ClientSession and a socketio.AsyncClient. Auth is handled
    internally: login on first use, re-login once on 401 then retry.
    """

    LOGIN_COOLDOWN: float = 60.0  # seconds before re-attempting login after a failure

    # Bounded socketio connect budget for initial connect (in
    # client's built-in reconnect (reconnection=False) because:
    # 1. It's opaque — retries run at reconnection_delay cadence
    #    (1s+) until success or we flip its ``reconnection`` flag.
    #    In production we've seen 15+ retries per minute against a
    #    known-bad token (mock restart with lost in-memory token
    #    table) before the 60s poller cycles and refreshes.
    # 2. We have more information than the engineio client does
    #    (the poller's 401 detection, ``requires_reauth`` state,
    #    login cooldown) and can apply our own retry policy.
    # 3. Bounded retries + a long-term safety net (the 60s poller)
    #    is simpler to reason about than infinite retries with a
    #    post-hoc flag flip.
    #
    # The short-term retry (this budget) covers transient blips
    # (server restarting, brief network outage). The long-term
    # safety net (poller's 60s cycle) covers anything that outlives
    # the budget (genuine stale token needing a re-login).
    #
    # Same backoff tuple feeds both the initial connect (in
    # ``_start_socketio_locked``) and the connection manager loop
    # reconnect.  Max attempts is always len(backoffs) + 1.
    CONNECT_BACKOFFS: tuple[float, ...] = (2.0, 4.0)

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        on_event: EventCallback | None = None,
        on_ws_state: WsStateCallback | None = None,
        session: aiohttp.ClientSession | None = None,
        *,
        connect_backoffs: tuple[float, ...] | None = None,
    ) -> None:
        self.host = host.rstrip("/")
        self.username = username
        self.password = password
        self.on_event = on_event
        self.on_ws_state = on_ws_state

        # Instance-level overrides shadow the class-level constant
        # so the runtime code can read ``self.CONNECT_BACKOFFS``
        # directly and both constructor overrides (mock fixture) and
        # monkeypatch-style overrides (unit tests) work the same way.
        if connect_backoffs is not None:
            self.CONNECT_BACKOFFS = connect_backoffs

        self._session: aiohttp.ClientSession | None = session
        self._owns_session = session is None

        self.access_token: str | None = None
        self.location_id: int | str | None = None
        self.token_obtained_at: float | None = None
        self._login_failed_at: float | None = None

        self._sio: socketio.AsyncClient | None = None
        self._ws_task: asyncio.Task | None = None
        # Set by ``stop_socketio()`` to signal the connection
        # manager loop to exit cleanly. Cleared in the ``finally``
        # so a fresh ``start_socketio()`` after teardown is allowed
        # to spawn a new loop.
        self._shutdown: bool = False
        # Persistent background task running the connection
        # manager loop (see ``_connection_manager_loop``). One
        # task per connection, started in
        # ``_start_socketio_locked`` and cancelled in
        # ``stop_socketio``. The loop reuses ``self._sio`` (the
        # one created in ``_start_socketio_locked``) and only
        # calls ``sio.connect()`` / ``sio.wait()`` on it — it
        # does NOT call back into ``start_socketio()`` (which
        # would create a fresh sio and cancel the current loop,
        # self-deadlocking).
        self._connection_task: asyncio.Task | None = None
        # Set True when the connection manager loop exhausts its
        # 3-reconnect budget and returns. Cleared by
        # ``_start_socketio_locked`` (fresh loop start) and
        # ``stop_socketio`` (teardown). Read by
        # ``_socketio_needs_kick()`` and the energy poller to
        # trigger a full restart when the REST path is healthy
        # but the websocket gave up.
        self._conn_loop_exhausted: bool = False
        # Set True in ``login()`` when a background
        # ``start_socketio()`` restart is scheduled. Suppresses
        # the poller's ``_socketio_needs_kick()`` check so a
        # 401-retry-then-restart and the happy-path kick don't
        # both fire in the same poller cycle (double-bounce).
        # Cleared by ``_start_socketio_locked`` (restart
        # actually happened) and the ``_safe_start()`` except
        # handler (failed restart — don't suppress kicks forever).
        self._restart_pending: bool = False
        # actor_id -> latest OverrideSchema seen in the live event feed
        self._schemas: dict[str, Any] = {}

        # Energy poller — matches the app's ~60s /data/datakwh poll.
        self._energy_task: asyncio.Task | None = None
        self._energy_cache: dict[str, Any] | None = None
        # Timezone offset for computing today's window (updated from locations).
        self._energy_tz_offset_sec: int = 36000  # default AEST

        # Diagnostic ring buffers (available via diagnostics download).
        # _diag_events: last 100 raw Socket.IO events (hits from
        #   every "event" push, not just the "event" one).
        # _diag_energy: last 10 raw /data/datakwh responses.
        self._diag_events: deque[dict[str, Any]] = deque(maxlen=100)
        self._diag_energy: deque[dict[str, Any]] = deque(maxlen=10)

        # Static data — fetched once after login (names don't change).
        self._locations: Any = None
        self._devices: Any = None
        self._actors: Any = None

        # Sticky flag flipped to True on any auth failure (bad creds,
        # 401-after-relogin, login-cooldown block). Only a *successful*
        # ``await client.login()`` clears it. Read by the HA integration
        # to drive ConfigEntryAuthFailed → reauth flow. See
        # .ai-docs/PLAN-ha-integration.md §2b.
        self.requires_reauth: bool = False

        # Serialises concurrent ``login()`` calls. Without this, two
        # callers (e.g. the energy poller + a user-triggered button press)
        # that both hit a 401 can race on the four state mutations in
        # ``login()`` — the failure branch nulls ``self.access_token`` and
        # flips ``self.requires_reauth``, which clobbers whatever a
        # concurrent successful login just set. Login is rare (initial
        # setup or 401 retry) and fast, so lock contention is negligible.
        self._login_lock: asyncio.Lock = asyncio.Lock()
        # Serialises ``start_socketio()`` invocations. Without this, a
        # 401 → re-login → restart sequence triggered while a previous
        # restart is still tearing down the old sio can interleave:
        # both restarts see ``_sio is not None`` mid-stop, both call
        # ``stop_socketio()`` racing on the same ``_ws_task.cancel()``,
        # and one of them can end up blocked inside ``sio.disconnect()``
        # forever while the other waits on the same underlying
        # transport. The poller's HTTP retry is held in the same
        # await chain as the restart, so the whole loop stalls and HA
        # goes "stuck". Login itself is rare and fast; socketio
        # restart is also fast in the happy path — the lock only
        # matters when the interleave happens.
        self._socketio_lock: asyncio.Lock = asyncio.Lock()

    # ---- session lifecycle ---------------------------------------------

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        await self.stop_energy_poller()
        await self.stop_socketio()
        if self._session and not self._session.closed and self._owns_session:
            await self._session.close()
            self._session = None

    # ---- auth -----------------------------------------------------------

    async def login(self) -> dict[str, Any]:
        """POST /auth/login. Stores token + locationId. Returns full response.

        Serialised by ``self._login_lock`` so concurrent callers (e.g. the
        energy poller + a user-triggered REST call) cannot race on the
        ``access_token`` / ``requires_reauth`` / ``_login_failed_at``
        mutations. Without the lock, a transient 401-then-failed-relogin
        in one caller can clobber a valid token just set by a concurrent
        successful login, driving the client (and the HA integration)
        into a spurious reauth state.

        After a successful login, if a Socket.IO live-feed task is
        running, restart it so the new token is used. The socketio
        ``connect()`` call captures the auth dict at connect time and
        does not re-read ``self.access_token`` on reconnect, so a stale
        token would loop in the auto-reconnect cycle indefinitely. The
        restart is done outside the login lock to avoid re-entrancy.
        """
        async with self._login_lock:
            result = await self._login_locked()
        # If a socket exists (alive wait task, OR a sio we recently
        # disconnected via the §4c hang-proof path or the §4d
        # auth-error stop, OR we've ever created one and the last
        # restart failed and cleared ``_sio``), restart it with
        # the fresh token. Done as a *background task* — NOT
        # awaited inline — so the caller (e.g. the energy
        # poller's ``_post()`` retry) doesn't stall on the
        # socketio teardown (which involves a client-initiated
        # DISCONNECT, an engineio transport close, and a fresh
        # connect handshake — all of which can take hundreds of
        # ms and can in pathological cases hang on a slow
        # server). ``self._socketio_lock`` inside
        # ``start_socketio`` ensures any other in-flight restart
        # is serialised with this one. The push coordinator's
        # 30s stale watchdog covers the gap if the new socket
        # doesn't come up.
        #
        # The flag ``_socket_ever_created`` handles the
        # post-failed-restart state: the previous restart nulled
        # ``self._sio`` (the sio.connect() failed) but we want
        # the NEXT login() to retry. Without the flag, the
        # never-started state and the post-failed-restart state
        # are indistinguishable and the next login() would skip
        # the retry. The poller's ``_socketio_needs_kick()``
        # sees ``_sio is None`` and returns True, so the poller
        # will call login() again on the next tick — and the
        # flag ensures login() actually schedules a restart.
        socket_exists = (
            self._sio is not None
            or getattr(self, "_socket_ever_created", False)
        )
        token_prefix = (
            (self.access_token or "")[:8] + "..."
            if self.access_token else "<none>"
        )
        logger.debug(
            "Login succeeded; restart trigger: socket_exists=%s token_prefix=%s",
            socket_exists, token_prefix,
        )
        if socket_exists:
            # Always do a full ``start_socketio()`` restart after
            # getting a fresh token, in the background so the
            # caller (e.g. the poller's ``_post()`` retry) isn't
            # blocked by socketio teardown (sio.disconnect() +
            # new sio.connect() handshake). The full restart
            # clears ``_conn_loop_exhausted`` and gives a fresh
            # 3-attempt budget (in both
            # ``_start_socketio_locked``'s bounded retry and the
            # connection manager loop).
            #
            # ``self._socketio_lock`` inside ``start_socketio``
            # serialises any concurrent restart attempt. The
            # push coordinator's 30s stale watchdog covers the
            # gap while the new socket is coming up.
            logger.debug(
                "Login succeeded; socket_exists=%s — scheduling "
                "background start_socketio()", socket_exists,
            )
            async def _safe_start() -> None:
                try:
                    await self.start_socketio()
                except Exception as e:
                    # Clear the latch on failure too, so a
                    # failed restart doesn't suppress kicks
                    # forever.
                    self._restart_pending = False
                    logger.warning(
                        "SocketIO restart via login() failed (will "
                        "retry on next datakwh poll): %s: %s",
                        type(e).__name__, e,
                    )
            asyncio.create_task(_safe_start())
            self._restart_pending = True
        return result

    async def _login_locked(self) -> dict[str, Any]:
        # All state mutations live in this helper so the lock in login()
        # wraps them as one atomic critical section. Callers must use
        # ``await self.login()`` — never this private helper.
        if self._login_failed_at is not None:
            elapsed = time.monotonic() - self._login_failed_at
            if elapsed < self.LOGIN_COOLDOWN:
                # Cooldown still active — credentials are provably bad;
                # mark the client for deauth so the integration layer can
                # surface a reauth flow rather than spinning uselessly.
                self.requires_reauth = True
                raise CatchAuthError(
                    f"login cooling down ({elapsed:.0f}s since last failure, "
                    f"retry after {self.LOGIN_COOLDOWN - elapsed:.0f}s)"
                )
        session = await self._ensure_session()
        url = f"{self.host}/auth/login"
        async with session.post(url, headers=default_headers(),
                                json={"username": self.username,
                                      "password": self.password}) as resp:
            if resp.status not in (200, 201):
                body = await resp.text()
                self.access_token = None
                self._login_failed_at = time.monotonic()
                # Any 4xx login response is an auth failure (bad creds,
                # account locked, etc.) — flag the client for deauth.
                self.requires_reauth = True
                raise CatchAuthError(f"login failed: {resp.status} {body[:200]}")
            data = await resp.json()
        self.access_token = data.get("accessToken")
        self.location_id = data.get("locationId")
        self.token_obtained_at = time.time()
        if not self.access_token:
            self._login_failed_at = time.monotonic()
            self.requires_reauth = True
            raise CatchAuthError("login response missing accessToken")
        self._login_failed_at = None
        # Successful re-auth clears the sticky requires_reauth flag.
        # Without this, the client would never recover from a password
        # rotation + successful re-login.
        if self.requires_reauth:
            logger.debug("Login succeeded after requires_reauth — clearing flag")
        self.requires_reauth = False
        logger.debug("Logged in (locationId=%s)", self.location_id)
        return data

    async def _authed_headers(self) -> dict[str, str]:
        if not self.access_token:
            await self.login()
        h = default_headers()
        h["Authorization"] = f"Token {self.access_token}"
        return h

    # ---- core request with 401 re-login retry --------------------------

    async def _post(self, path: str, payload: dict[str, Any] | None = None,
                    _retried: bool = False) -> Any:
        session = await self._ensure_session()
        url = f"{self.host}{path}"
        headers = await self._authed_headers()
        async with session.post(url, headers=headers,
                                json=payload if payload is not None else {}) as resp:
            if resp.status == 401 and not _retried:
                # Drain the 401 body so the connection can be reused, then retry
                # from the top after re-login (outside this async with).
                await resp.text()
            elif not (200 <= resp.status < 300):
                body = await resp.text()
                if resp.status == 401:
                    # 401 on the *retried* call — token is provably invalid
                    # (re-login didn't help, so creds are bad or revoked).
                    # Flag for deauth so the integration can drive a reauth
                    # flow. Non-401 4xx/5xx is NOT an auth problem; leave
                    # requires_reauth alone so we don't trigger a password
                    # re-prompt on transient server errors.
                    self.requires_reauth = True
                    raise CatchAuthError(f"401 after re-login: {path}")
                raise CatchApiError(f"{path} -> {resp.status}: {body[:200]}")
            else:
                text = await resp.text()
                if not text:
                    logger.debug("POST %s → %s (empty body)", path, resp.status)
                    return None
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    logger.debug("POST %s → %s (non-JSON, %d chars)", path, resp.status, len(text))
                    return text
                # Log response shape at DEBUG so we can help customers with
                # different site setups. Full body available when DEBUG is on.
                if isinstance(data, dict):
                    keys = ", ".join(data.keys())
                    logger.debug("POST %s → %s keys: %s", path, resp.status, keys)
                elif isinstance(data, list):
                    logger.debug("POST %s → %s [%d items]", path, resp.status, len(data))
                else:
                    logger.debug("POST %s → %s (%s)", path, resp.status, type(data).__name__)
                return data
        # If we got a 401 on the first try, re-login and retry once.
        if resp.status == 401 and not _retried:
            logger.warning("401 on %s — re-logging in", path)
            await self.login()
            return await self._post(path, payload, _retried=True)
        return None

    # ---- REST endpoints -------------------------------------------------

    async def locations(self) -> Any:
        return await self._post("/data/locations", {})

    async def devices(self, location_id: int | str | None = None) -> Any:
        loc = location_id if location_id is not None else self.location_id
        return await self._post("/data/devices", {"locationId": loc})

    async def actors(self, location_id: int | str | None = None) -> Any:
        loc = location_id if location_id is not None else self.location_id
        return await self._post("/fleet/get-location-actors", {"locationId": loc})

    async def screen_def(self, actor_id: str,
                         location_id: int | str | None = None) -> Any:
        loc = location_id if location_id is not None else self.location_id
        return await self._post("/data/getScreenDef",
                                {"actorID": actor_id, "locationId": loc})

    async def save_override(
        self,
        actor_id: str,
        values: dict[str, Any],
        valid_until: int | None = None,
        location_id: int | str | None = None,
        schema: Any = None,
    ) -> Any:
        """POST /data/saveOverride with a field-driven override payload.

        ``values`` maps override field ids (controlMode, fixedPower, mode,
        minSOC, ...) to desired values — the set is per actor class.

        ``valid_until``: override duration in **minutes** (max 480); omit for
        an infinite override.

        ``schema``: an ``OverrideSchema`` (or its dict form) to validate/build
        against. If omitted, the most recently seen schema for this actor from
        the live ``event`` is used (requires that the Socket.IO feed has
        delivered at least one event). Raises ``CatchApiError`` if no schema
        is available.
        """
        loc = location_id if location_id is not None else self.location_id
        sch = self._coerce_schema(schema) or self._schemas.get(actor_id)
        if sch is None:
            raise CatchApiError(
                f"no override schema known for {actor_id}; pass schema= or "
                f"wait for a live event"
            )
        override = sch.build_override(values, valid_until=valid_until)
        return await self._post("/data/saveOverride", {
            "actorID": actor_id,
            "locationId": loc,
            "override": override,
        })

    def remember_schema(self, actor_id: str, schema: Any) -> None:
        """Cache the latest override schema seen for an actor (from live events)."""
        coerced = self._coerce_schema(schema)
        if coerced is not None:
            self._schemas[actor_id] = coerced

    @staticmethod
    def _coerce_schema(schema: Any):
        from .models import OverrideSchema
        if isinstance(schema, OverrideSchema):
            return schema
        if isinstance(schema, dict):
            return OverrideSchema.from_dict(schema)
        return None

    async def remove_override(self, actor_id: str,
                              location_id: int | str | None = None) -> Any:
        loc = location_id if location_id is not None else self.location_id
        return await self._post("/data/removeOverride", {
            "actorID": actor_id,
            "locationId": loc,
        })

    async def datakwh(self, date_from: str, date_to: str,
                      summary_level: str = "DAY",
                      location_id: int | str | None = None) -> Any:
        loc = location_id if location_id is not None else self.location_id
        return await self._post("/data/datakwh", {
            "locationId": loc,
            "dateFrom": date_from,
            "dateTo": date_to,
            "summaryLevel": summary_level,
        })

    async def data24(self, date_to: str,
                     location_id: int | str | None = None) -> Any:
        loc = location_id if location_id is not None else self.location_id
        return await self._post("/data/data24", {
            "locationId": loc,
            "dateTo": date_to,
        })

    # ---- static data (fetched once — names don't change) ---------------

    @property
    def locations_data(self) -> Any:
        return self._locations

    @property
    def devices_data(self) -> Any:
        return self._devices

    @property
    def actors_data(self) -> Any:
        return self._actors

    @property
    def tasks(self) -> list[asyncio.Task]:
        """Background tasks (energy poller, websocket).

        The caller may inspect ``.done()`` / ``.cancelled()`` on
        each task; cancellation is done by the appropriate ``stop_*``
        method, not by the consumer.
        """
        return [
            t for t in (self._energy_task, self._ws_task)
            if t is not None
        ]

    def diagnostic_snapshot(self) -> dict[str, Any]:
        """Snapshot of client state for the HA diagnostics download.

        Returns connection health, ring buffers, and cached
        server responses.  Callers must redact PII (addresses,
        coordinates) before exposing to the user.
        """
        return {
            "socketio_connected": (
                self._sio is not None
                and self._ws_task is not None
                and not self._ws_task.done()
            ),
            "conn_loop_exhausted": self._conn_loop_exhausted,
            "energy_poll_running": (
                self._energy_task is not None
                and not self._energy_task.done()
            ),
            "recent_events": list(self._diag_events),
            "recent_energy": list(self._diag_energy),
            "locations": self._locations,
            "devices": self._devices,
            "actors": self._actors,
            "energy_cache": self._energy_cache,
        }

    async def fetch_static_data(self) -> None:
        """Fetch locations, devices, actors once after login.

        These don't change during a session — no need to poll.
        """
        self._locations = await self.locations()
        self._devices = await self.devices()
        self._actors = await self.actors()

    # ---- energy poller (matches app's ~60s /data/datakwh poll) ---------

    @property
    def energy_cache(self) -> dict[str, Any] | None:
        """The most recent datakwh response (today's window), or None."""
        return self._energy_cache

    def set_energy_tz_offset(self, offset_sec: int) -> None:
        self._energy_tz_offset_sec = offset_sec

    async def start_energy_poller(self, tz_offset_sec: int | None = None) -> None:
        """Begin polling ``/data/datakwh`` every ~60s (app cadence).

        The poller auto-computes today's site-local midnight-to-midnight
        window from the timezone offset and caches the raw + parsed response.
        Proxy routes / dashboard read the cache instead of hitting Catch
        directly.
        """
        if self._energy_task is not None:
            return
        if tz_offset_sec is not None:
            self._energy_tz_offset_sec = tz_offset_sec
        self._energy_task = asyncio.create_task(self._energy_poll_loop())

    async def stop_energy_poller(self) -> None:
        if self._energy_task is not None:
            self._energy_task.cancel()
            try:
                await self._energy_task
            except asyncio.CancelledError:
                pass
            self._energy_task = None

    def _socketio_needs_kick(self) -> bool:
        """True if the Socket.IO live feed is in a bad state and
        should be restarted.

        Returns True in any of these cases:

        - ``self.requires_reauth`` is True (set by the
          ``connect_error`` handler when the engineio rejected our
          auth, OR by ``_post()`` when a 401-after-relogin
          confirmed the token is bad). The token may still be
          valid — e.g. the server rejected us for rate-limiting or
          a config change — so we need to re-login AND restart
          the socket.
        - ``self._sio`` is None (no socket client has ever been
          created, or the last one was fully torn down).
        - ``self._ws_task`` is None or already done (the wait
          task completed without us replacing it). This is the
          state after a server-side disconnect or a bounded-retry
          failure on the previous restart: with
          ``reconnection=False`` on the sio, a disconnect just
          stops the engineio and the wait task finishes naturally.
        - ``self._conn_loop_exhausted`` is True (the connection
          manager loop gave up after 3 failed reconnect
          attempts). The REST path is still healthy (datakwh
          returned 200), so a fresh ``start_socketio()`` with a
          new 3-attempt budget can recover.

        The energy poller checks this on every successful
        ``/data/datakwh`` poll and, if True, calls ``login()``
        which both refreshes the token and triggers a full
        socketio restart (fresh sio + fresh loop + fresh
        3-attempt budget). This gives the integration a natural
        60s heartbeat-driven recovery: if the websocket dies for
        any reason (auth rejection, transport failure, server
        restart) and the poller is still healthy, the next
        datakwh poll kicks a reconnect.
        """
        if self._restart_pending:
            # A background ``start_socketio()`` was already
            # scheduled (e.g. from a 401-retry in this same
            # poller cycle). Don't kick — the restart is
            # in-flight and will bring ``_sio`` back momentarily.
            return False
        if self.requires_reauth:
            return True
        if self._sio is None:
            return True
        if self._ws_task is None or self._ws_task.done():
            return True
        if self._conn_loop_exhausted:
            return True
        return False

    async def _energy_poll_loop(self) -> None:
        from .models import datakwh_window, parse_datakwh
        while True:
            # Deauth gate: if a previous login() / _post() marked the client
            # as needing reauth, exit cleanly. This is a safety net — the
            # integration layer should also call stop_energy_poller() when
            # it sees requires_reauth; the gate here just guarantees we
            # stop making /data/datakwh calls regardless.
            if self.requires_reauth:
                logger.debug("Energy poller exiting (requires_reauth=True)")
                return
            try:
                date_from, date_to = datakwh_window(
                    tz_offset_sec=self._energy_tz_offset_sec)
                raw = await self.datakwh(
                    date_from=date_from, date_to=date_to, summary_level="DAY")
                try:
                    parsed = parse_datakwh(raw)
                except Exception:
                    # Parse failure — treat the same as any other error:
                    # clear the cache so the coordinator reports unavailable
                    # rather than carrying forward an old value. (The
                    # raw response is intentionally dropped; the integration
                    # only reads cache["parsed"].)
                    parsed = None
                    self._energy_cache = None
                    logger.warning("Energy poll parse error — cache cleared")
                else:
                    self._energy_cache = {
                        "raw": raw,
                        "parsed": parsed,
                        "window": (date_from, date_to),
                        "fetched_at": time.time(),
                    }
                    # Diagnostic ring buffer: last 10 datakwh responses.
                    self._diag_energy.append({
                        "ts": time.time(), "raw": raw,
                    })
                    # INFO (not DEBUG): useful heartbeat — confirms the
                    # 60s poll cycle is alive and the energy coordinator
                    # has fresh data. Users running with the default
                    # logger level for the client namespace need to see
                    # this to distinguish "poller crashed" from
                    # "poller healthy but cache empty".
                    logger.debug("Energy poll ok (window=%s..%s)", date_from[:10], date_to[:10])
                    # Per-series values for debug. ``parsed.series`` is a
                    # tuple of EnergySeries(name, data, total_wh) — show
                    # the rollup totals so a user with ``catch_proxy.client:
                    # debug`` can verify the cache content without diving
                    # into ``client.energy_cache`` in the Python shell.
                    series_str = ", ".join(
                        f"{s.name}={s.total_wh:.0f}Wh" for s in parsed.series
                    )
                    logger.debug("Energy poll parsed: %s", series_str)
                    # Happy-path socketio kick. The /data/datakwh poll
                    # is our 60s heartbeat against the upstream. If
                    # the WebSocket has died (e.g. auth rejection
                    # from the server, transport failure, server
                    # restart) but the REST path is still healthy
                    # (200 here, token still valid), trigger a
                    # reconnect. ``login()`` refreshes the token
                    # (handles the case where ``requires_reauth`` is
                    # set because the auth-error handler killed the
                    # socket) and the §4.5 ``socket_exists`` branch
                    # schedules ``start_socketio()``. Naturally
                    # rate-limited to once per ~60s by the poll
                    # cadence. NOT in the 401 path — the existing
                    # ``_post()`` 401 retry already calls
                    # ``login()`` and triggers the same restart.
                    if self._socketio_needs_kick():
                        logger.debug(
                            "Energy poll ok but socketio needs a kick; "
                            "calling login() to refresh token + restart "
                            "socket (requires_reauth=%s sio=%s ws_task_done=%s)",
                            self.requires_reauth,
                            "set" if self._sio is not None else "None",
                            (self._ws_task.done()
                             if self._ws_task is not None else "n/a"),
                        )
                        try:
                            await self.login()
                        except Exception as e:
                            # Don't let a kick failure kill the poller.
                            # Worst case: the next 60s poll tries again.
                            # The energy cache is already cached from
                            # this cycle's success, so the coordinator
                            # is fine.
                            logger.warning(
                                "Energy poll: socketio kick via "
                                "login() failed: %s", e,
                            )
            except CatchAuthError:
                # Auth problem (already sticky on the client via the
                # underlying login() / _post(), but set it again here for
                # defence-in-depth — the poller is the most likely surface
                # to *first* detect a credentials issue). Clear the cache
                # so the energy coordinator goes unavailable rather than
                # reporting stale data with today's label.
                self.requires_reauth = True
                self._energy_cache = None
                logger.warning(
                    "Energy poll auth error — requires_reauth=True, "
                    "cache cleared"
                )
            except CatchApiError as e:
                # Transient API error (5xx, 4xx-other, etc.) — NOT an
                # auth problem. Clear the cache (never carry forward) but
                # leave requires_reauth alone.
                self._energy_cache = None
                logger.warning("Energy poll api error: %s — cache cleared", e)
            except aiohttp.ClientConnectorError as e:
                # Server unreachable (refused, DNS, timeout) — routine
                # when the mock or upstream is down. Clear cache, don't
                # blast a traceback.
                self._energy_cache = None
                logger.warning(
                    "Energy poll: cannot reach %s: %s", self.host, e,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                # Unexpected crash — clear cache defensively. Better to
                # report unavailable than risk reporting a value the
                # poller may have partially corrupted.
                self._energy_cache = None
                logger.exception("Energy poll crashed — cache cleared")
            # 60s ± 1s jitter
            jitter = random.uniform(-0.7, 0.7)
            await asyncio.sleep(60 + jitter)

    # ---- Socket.IO ------------------------------------------------------

    async def start_socketio(self) -> None:
        """Start (or restart) the Socket.IO live feed.

        Idempotent and enforces *one* socket at a time. If a previous
        socket is still alive, stop it first so the fresh client is
        created with the current ``self.access_token`` — critical for
        re-auth recovery: the 60s ``/data/datakwh`` poller detects a
        401, re-logins, and a restart is the only way the socketio
        picks up the new token (its ``connect()`` call captures the
        auth dict at connect time and doesn't re-read on reconnect).

        Serialised by ``self._socketio_lock``: two concurrent restarts
        (e.g. the poller's 401 retry overlapping with the integration
        reauth flow) must not both call ``stop_socketio()`` racing on
        the same ``_ws_task.cancel()`` and both try to create fresh
        clients — the interleaving can leave the second one blocked
        inside the old client's ``sio.disconnect()`` while the first
        one has already moved on. See .ai-docs/PLAN-ha-integration.md
        §4c for the full failure mode.
        """
        async with self._socketio_lock:
            await self._start_socketio_locked()

    async def _start_socketio_locked(self) -> None:
        """Implementation of ``start_socketio()`` — caller must hold
        ``self._socketio_lock``. Split out so the lock is acquired
        exactly once per invocation and ``start_socketio()`` can be
        called from any code path (including re-entrancy from inside
        ``login()`` if the access_token has been cleared) without
        deadlocking on the lock.
        """
        # Each sio instance gets a short monotonic label so log lines
        # from the OLD vs NEW socket can be told apart in the same log
        # stream — critical when diagnosing restart races where the
        # OLD socket is still tearing down while the NEW one is
        # connecting (and python-socketio's reconnect loop can keep
        # the old sio logging for a few hundred ms after the
        # user-facing ``Socket.IO disconnected`` line).
        self._sio_seq = getattr(self, "_sio_seq", 0) + 1
        sio_label = f"s#{self._sio_seq}"

        had_old = self._sio is not None or self._ws_task is not None
        if had_old:
            logger.debug(
                "SocketIO restart: stopping old (label=%s old_sio_id=%s "
                "ws_task_done=%s)",
                sio_label,
                id(self._sio) if self._sio is not None else "None",
                self._ws_task.done() if self._ws_task is not None else "n/a",
            )
            await self.stop_socketio()
            logger.debug("SocketIO restart: old stopped (label=%s)", sio_label)
            # Tiny breather for the OS socket layer to finish closing
            # the underlying TCP connection before the new sio tries
            # to open one. Without this, the new ``sio.connect()`` can
            # race the kernel's TIME_WAIT / FIN-ACK processing on the
            # just-closed socket and stall for a few seconds (or fail
            # outright on systems with strict source-port reuse).
            # 0.1s is empirically enough on Linux/macOS dev boxes; on
            # the user's HA setup the previous (un-breathered) version
            # worked too, so this is a small belt-and-braces margin.
            await asyncio.sleep(0.1)
        if not self.access_token:
            logger.debug("SocketIO restart: no token, logging in (label=%s)", sio_label)
            await self.login()

        sio = socketio.AsyncClient(
            # Disable python-socketio's built-in reconnect loop
            # entirely. We manage reconnect ourselves below (see the
            # bounded-retry block around ``sio.connect()``) so we
            # can apply our own retry budget, backoff, and give-up
            # policy. The engineio's built-in loop is opaque, runs
            # at ``reconnection_delay`` cadence (1s+) until either
            # success or we manually flip its ``reconnection`` flag,
            # and has been observed in production to keep firing
            # ``connect_error`` for minutes against a known-bad
            # token (server restart with lost in-memory token
            # table). Our 60s ``/data/datakwh`` poller is the
            # long-term recovery mechanism; the bounded retry
            # below is the short-term one.
            reconnection=False,
            logger=False,
            engineio_logger=False,
            # Share HA's aiohttp.ClientSession so the engineio layer uses
            # the system connection pool (and HA's session lifecycle
            # controls when it's closed). Without this, python-socketio
            # creates its own aiohttp.ClientSession that leaks past the
            # integration's lifetime. Verified by
            # tests/test_client_session_share.py.
            http_session=self._session,
        )
        self._sio = sio
        # Mark that we've ever created a socket. Used by the §4.5
        # restart trigger in login() to know it should fire even
        # when the last restart FAILED (in which case ``self._sio``
        # is None again, but we still need the next login() to
        # retry). Without this flag, the post-failed-restart state
        # looks identical to the never-started state and login()
        # would skip the restart.
        self._socket_ever_created = True
        # Fresh sio + fresh loop trumps any previous exhaustion
        # or pending restart — the new loop gets a clean slate.
        self._conn_loop_exhausted = False
        self._restart_pending = False
        token_prefix = (self.access_token or "")[:8] + "..." if self.access_token else "<none>"
        logger.debug(
            "SocketIO restart: new sio created (label=%s id=%s token_prefix=%s)",
            sio_label, id(sio), token_prefix,
        )

        @sio.on("*")
        async def _catch_all(event, data):
            # The HA coordinator's handle_event logs the FULL event
            # stream at DEBUG (with data_type), so we only need to
            # log non-"event" events at INFO to spot when something
            # weird is being delivered (e.g. an unexpected
            # "override_update" or "device_changed" that the
            # coordinator would filter out silently).
            if event != "event":
                logger.debug(
                    "SocketIO %s received non-event message: name=%r "
                    "data_type=%s",
                    sio_label, event, type(data).__name__,
                )
            # Cache override schemas from the live "event" payload so
            # save_override() can validate without an explicit schema=.
            if event == "event" and isinstance(data, dict):
                try:
                    from .models import parse_event
                    parsed = parse_event(data)
                    for dev in parsed.controllable:
                        if dev.override_schema is not None:
                            self._schemas[dev.id] = dev.override_schema
                except Exception:
                    logger.debug("failed to cache schemas from event", exc_info=True)
            try:
                result = self.on_event(event, data)
                # Support both sync and async callbacks.
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                logger.exception("on_event handler raised for %s", event)
            # Diagnostic ring buffer: every Socket.IO event (not just
            # "event") — up to 100 last seen.
            self._diag_events.append({
                "ts": time.time(), "event": event, "data": data,
            })

        @sio.event
        async def connect():
            logger.info("SocketIO %s connected (token_prefix=%s)", sio_label, token_prefix)
            if self.on_ws_state:
                result = self.on_ws_state(True)
                if asyncio.iscoroutine(result):
                    await result

        @sio.event
        async def disconnect():
            logger.info("SocketIO %s disconnected (token_prefix=%s)", sio_label, token_prefix)
            if self.on_ws_state:
                result = self.on_ws_state(False)
                if asyncio.iscoroutine(result):
                    await result

        @sio.event
        async def connect_error(data):
            # The server's connect handler returned False (auth
            # rejected, namespace failed, etc.) or the transport
            # failed before the CONNECT-ACK. The catch-all @sio.on("*")
            # would normally swallow this silently (and the
            # coordinator's handle_event filters by name != "event"),
            # so we log it explicitly here. Without this log line the
            # "no events after restart" failure mode looks like a
            # silent hang.
            #
            # Two distinct error shapes:
            #   - auth rejected: ``{'message': 'Connection rejected by server'}``
            #     → the server's ``connect`` handler returned False
            #       (our cached ``access_token`` is bad — typically
            #       the upstream server restarted and lost its in-memory
            #       token table, or our token genuinely expired).
            #   - transport error: ``'Connection error'`` (plain string)
            #     → the websocket upgrade itself failed (network blip,
            #       server down, etc.) — the cached token is probably
            #       fine, the next retry may succeed.
            #
            # We do NOT set ``self.requires_reauth = True`` here.
            # That flag is reserved for "the user's password is bad"
            # (the ``_post`` 401-after-retry path), and surfaces to
            # HA as the reauth flow. A socket auth rejection is a
            # stale-token problem, not a bad-password problem — the
            # user's credentials are fine, we just need a fresh
            # token from the upstream. The next datakwh poll's
            # 401-after-retry will only set the flag if ``login()``
            # itself fails (genuine bad password / revoked token).
            #
            # The next datakwh poll will detect the bad token via
            # 401, re-login (which clears the flag on success and
            # schedules a fresh ``start_socketio()`` per §4.5), and
            # the new socket connects with the new token. So the
            # worst case is one reconnect attempt per ~60s poller
            # cycle, which is also a natural rate limit.
            #
            # Note: with the engineio client's built-in reconnect
            # disabled (reconnection=False on the sio above), the
            # sio is NOT going to retry on its own. The bounded
            # retry around ``sio.connect()`` in this method is what
            # handles short-term retries; the poller is the
            # long-term recovery. So we don't need to do anything
            # special here other than log.
            is_auth_rejected = (
                isinstance(data, dict)
                and "rejected" in str(data.get("message", "")).lower()
            )
            if is_auth_rejected:
                logger.warning(
                    "SocketIO %s connect_error: auth rejected — "
                    "next 60s poller cycle will re-login (token_prefix=%s data=%r)",
                    sio_label, token_prefix, data,
                )
            else:
                logger.warning(
                    "SocketIO %s connect_error: %r (token_prefix=%s)",
                    sio_label, data, token_prefix,
                )

        # python-socketio appends EIO/transport params; just give the base host.
        # socketio_path defaults to "socket.io".
        #
        # Bounded retry: the engineio client's built-in reconnect is
        # disabled (reconnection=False on the sio above) and we own
        # the retry policy here. On a transient failure (e.g. the
        # server is just restarting) we retry a few times with
        # exponential backoff. On a permanent failure (e.g. stale
        # token that needs re-login) we give up early and let the
        # 60s ``/data/datakwh`` poller be the long-term recovery
        # mechanism — its 401 → re-login → §4.5 socketio restart
        # flow is the right place to refresh credentials.
        logger.debug(
            "SocketIO restart: calling sio.connect() (label=%s host=%s "
            "transports=websocket)",
            sio_label, self.host,
        )
        last_err: Exception | None = None
        for attempt in range(1, len(self.CONNECT_BACKOFFS) + 2):
            try:
                await sio.connect(
                    self.host,
                    auth={
                        "token": self.access_token,
                        "locationId": self.location_id,
                    },
                    transports=["websocket"],
                    socketio_path="socket.io",
                )
                last_err = None
                break
            except Exception as e:
                last_err = e
                if attempt < len(self.CONNECT_BACKOFFS) + 1:
                    backoff = self.CONNECT_BACKOFFS[attempt - 1]
                    logger.info(
                        "SocketIO %s connect attempt %d/%d failed: %s; "
                        "retrying in %.1fs",
                        sio_label, attempt,
                        len(self.CONNECT_BACKOFFS) + 1, e, backoff,
                    )
                    await asyncio.sleep(backoff)
                else:
                    logger.warning(
                        "SocketIO %s connect failed after %d attempts: %s; "
                        "giving up — next 60s poller cycle will retry",
                        sio_label,
                        len(self.CONNECT_BACKOFFS) + 1, e,
                    )
        if last_err is not None:
            self._sio = None
            raise CatchApiError(
                f"socketio connect failed after "
                f"{len(self.CONNECT_BACKOFFS) + 1} attempts: {last_err}"
            ) from last_err
        logger.debug(
            "SocketIO restart: sio.connect() returned (label=%s); "
            "creating wait task", sio_label,
        )

        # Keep the connection alive in the background.
        self._ws_task = asyncio.create_task(self._ws_wait())
        logger.debug("SocketIO restart: done (label=%s ws_task_id=%s)",
                     sio_label, id(self._ws_task))

        # Spawn the persistent connection manager loop. The loop
        # reuses the sio we just created and runs a simple
        # connect/wait/backoff cycle (see
        # ``_connection_manager_loop``). The loop checks
        # ``_shutdown`` and ``_sio`` so it exits cleanly on
        # teardown or if something else clears the sio. Spawned
        # only if no loop is already running (the outer
        # ``start_socketio()`` early-returns if a loop is alive,
        # so we only ever have one at a time).
        if (
            self._connection_task is None
            or self._connection_task.done()
        ):
            self._connection_task = asyncio.create_task(
                self._connection_manager_loop()
            )
            logger.debug(
                "Connection manager loop started "
                "(label=%s task_id=%s)",
                sio_label, id(self._connection_task),
            )

    async def _ws_wait(self) -> None:
        try:
            await self._sio.wait()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("socketio wait loop crashed")

    async def _connection_manager_loop(self) -> None:
        """Single source of truth for the socketio connection lifecycle.

        Implements the pattern from the linked article (a Home
        Assistant manual-reconnect guide):

          1. ``reconnection=False`` on the sio (set in
             ``_start_socketio_locked``) so the sio doesn't
             auto-retry on its own.
          2. One persistent background task per connection
             (this method). Started in
             ``_start_socketio_locked``, cancelled in
             ``stop_socketio``.
          3. The loop reuses the sio created in
             ``_start_socketio_locked`` and runs a simple
             cycle: ``await sio.connect()`` to (re)establish,
             ``await sio.wait()`` to block until the socket
             disconnects, then ``await asyncio.sleep(backoff)``
             and retry. Backoff doubles each iteration (2s,
             4s, 8s, ..., capped at 60s — the poller cadence,
             so a permanent outage doesn't get hammered more
             than once per datakwh cycle).
          4. The loop NEVER calls ``start_socketio()`` — doing
             so would cancel itself (self-deadlock) because
             ``start_socketio()`` tears down the current
             connection_task. The sio is reused across
             reconnects; the only way to get a fresh sio is
             to call ``stop_socketio()`` + ``start_socketio()``
             from outside the loop (e.g. ``login()`` after a
             401, or initial setup).
          5. The ``disconnect`` event handler does NOTHING
             (just logs and calls ``on_ws_state``) — ``sio.wait()``
             in the loop returns naturally on disconnect,
             which is the loop's signal to retry. Trying to
             reconnect from the event handler would race
             with the loop and lead to pile-up.
          6. The FIRST iteration skips ``sio.connect()`` —
             the sio is already connected (the initial connect
             happened in ``_start_socketio_locked``). Calling
             connect again would raise "Already connected".
             Subsequent iterations (after a disconnect) do call
             connect.

        The poller's 60s ``/data/datakwh`` cycle is the absolute
        backstop: if the loop is stuck (e.g. an unexpected
        exception in ``sio.connect()``), the poller's 401
        detection + ``login()`` triggers a fresh restart via
        a full ``start_socketio()`` (which creates a new sio +
        new loop with a fresh budget derived from ``CONNECT_BACKOFFS``).

        After ``len(CONNECT_BACKOFFS) + 1`` failed reconnect
        attempts, the loop sets
        ``_conn_loop_exhausted = True`` and returns. The
        exhausted state is cleared by ``_start_socketio_locked``
        and ``stop_socketio`` — so the next ``start_socketio()``
        (triggered by ``login()`` or the poller's kick) gets a
        clean slate.
        """
        is_first_iteration = True
        while not self._shutdown:
            # ``sio`` is set by ``_start_socketio_locked`` before
            # spawning this task, so it should be non-None here.
            if self._sio is None:
                logger.debug(
                    "Connection manager loop: _sio is None; exiting"
                )
                return
            try:
                if is_first_iteration:
                    # The initial connect already happened in
                    # ``_start_socketio_locked``; calling connect
                    # again would raise "Already connected".
                    is_first_iteration = False
                else:
                    # (Re)connect with a bounded retry budget.
                    # ``sio.connect()`` captures the auth dict at
                    # connect time. With ``reconnection=False``,
                    # if the server rejects the auth, connect
                    # raises and we retry with the
                    # backoffs below. After exhaustion, give up
                    # and let the poller (or login()) kick a
                    # fresh restart.
                    last_err: Exception | None = None
                    loop_attempts = len(self.CONNECT_BACKOFFS) + 1
                    for attempt in range(1, loop_attempts + 1):
                        try:
                            await self._sio.connect(
                                self.host,
                                auth={
                                    "token": self.access_token,
                                    "locationId": self.location_id,
                                },
                                transports=["websocket"],
                                socketio_path="socket.io",
                            )
                            last_err = None
                            break
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            last_err = e
                            if attempt < loop_attempts:
                                backoff = self.CONNECT_BACKOFFS[attempt - 1]
                                logger.warning(
                                    "Connection manager loop: "
                                    "reconnect attempt %d/%d "
                                    "failed: %s; retrying in %.1fs",
                                    attempt,
                                    loop_attempts,
                                    e, backoff,
                                )
                                await asyncio.sleep(backoff)
                            else:
                                logger.warning(
                                    "Connection manager loop: "
                                    "reconnect failed after "
                                    "%d attempts: %s; giving up — "
                                    "next poller cycle will restart",
                                    loop_attempts,
                                    e,
                                )
                    if last_err is not None:
                        self._conn_loop_exhausted = True
                        return

                logger.info(
                    "Connection manager loop: %s; awaiting "
                    "sio.wait()",
                    "already connected (initial)"
                    if is_first_iteration else "reconnected",
                )
                # Block until the socket disconnects. With
                # ``reconnection=False``, ``sio.wait()`` returns
                # when the transport closes.
                await self._sio.wait()
                logger.warning(
                    "Connection manager loop: sio.wait() "
                    "returned (disconnect or auth rejection); "
                    "will attempt reconnect"
                )
            except asyncio.CancelledError:
                # ``stop_socketio()`` cancelled us. Exit cleanly.
                logger.debug(
                    "Connection manager loop: cancelled "
                    "(shutdown=%s)", self._shutdown,
                )
                return
            # Yield to the event loop so cancellations and other
            # tasks (e.g. ``stop_socketio()``) can be scheduled.
            # Without this, a fake/mock sio where ``connect()``
            # and ``wait()`` return immediately (no real I/O) can
            # spin so tightly that the event loop can't deliver
            # a ``CancelledError`` to this task.
            await asyncio.sleep(0)

    async def _disconnect_sio(self) -> None:
        """Disconnect the current sio + cancel its wait task.

        Does NOT cancel the connection manager loop or set the
        ``_shutdown`` flag. Used for token rotation: an external
        caller (e.g. ``login()`` after a 401) updates
        ``self.access_token`` and calls this method. The sio
        disconnects, ``sio.wait()`` in the connection manager loop
        returns, and the loop's next iteration calls
        ``sio.connect()`` with the new token. The sio object is
        reused (per the linked article's pattern) — no need to
        create a fresh one for a token refresh.

        Compare with ``stop_socketio()`` (full teardown) which
        additionally cancels the connection task and sets
        ``_shutdown = True``.
        """
        if self._sio is None:
            return
        old_sio_id = id(self._sio)
        logger.debug(
            "SocketIO _disconnect_sio: calling sio.disconnect() (id=%s)",
            old_sio_id,
        )
        try:
            # 2.0s bound on the disconnect (see stop_socketio for
            # why — same engineio close-frame-hang risk).
            async with asyncio.timeout(2.0):
                await self._sio.disconnect()
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                "SocketIO _disconnect_sio: sio.disconnect() timed out "
                "after 2.0s; abandoning old sio (id=%s)",
                old_sio_id,
            )
            try:
                rl = self._sio.eio.read_loop_task
                if rl is not None and not rl.done():
                    rl.cancel()
            except Exception:
                pass
        except Exception as e:
            logger.warning(
                "SocketIO _disconnect_sio: sio.disconnect() raised "
                "(id=%s): %s", old_sio_id, e,
            )
        # Cancel the wait task (the one that's awaiting sio.wait()).
        # The sio is now disconnected; the wait task's await
        # returns. Don't cancel the connection manager loop —
        # it's the one that picks up the new token.
        if self._ws_task is not None:
            ws_task_id = id(self._ws_task)
            if not self._ws_task.done():
                current = asyncio.current_task()
                if self._ws_task is not current:
                    self._ws_task.cancel()
                    try:
                        async with asyncio.timeout(3.0):
                            await self._ws_task
                    except (asyncio.TimeoutError, TimeoutError):
                        logger.warning(
                            "SocketIO _disconnect_sio: wait task cancel "
                            "timed out after 3.0s (id=%s)", ws_task_id,
                        )
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        logger.exception(
                            "SocketIO _disconnect_sio: wait task raised "
                            "on cancel (id=%s)", ws_task_id,
                        )
            self._ws_task = None
        # Note: we do NOT set ``_sio = None``. The connection
        # manager loop reuses the sio for reconnects. If the
        # caller wants a fresh sio (full teardown), use
        # ``stop_socketio()`` instead.

    async def stop_socketio(self) -> None:
        """Full teardown of the Socket.IO live feed.

        Disconnects the current sio (via ``_disconnect_sio``) AND
        cancels the connection manager loop. After this returns,
        the client is in a clean post-teardown state — no sio, no
        wait task, no connection task. A subsequent
        ``start_socketio()`` is required to bring the connection
        back up.

        Compare with ``_disconnect_sio()`` (token-rotation helper):
        that method only disconnects the sio, leaving the
        connection manager loop alive to reconnect with the new
        token. ``stop_socketio()`` is the nuclear option — used
        on integration unload, config entry teardown, etc.
        """
        # Signal the connection manager loop to exit at the top
        # of its next iteration. We do this BEFORE the disconnect
        # so the loop doesn't try to call ``sio.connect()`` on a
        # sio that's being torn down.
        self._shutdown = True
        # Disconnect the sio + cancel the wait task. The
        # connection manager loop may still be running (it checks
        # ``_shutdown`` between attempts) — we cancel it below.
        await self._disconnect_sio()
        # Cancel the connection manager loop as a belt-and-braces
        # measure (the ``_shutdown`` flag is the polite signal;
        # ``cancel()`` interrupts any await in progress).
        if self._connection_task is not None and not self._connection_task.done():
            logger.debug("SocketIO stop: cancelling connection manager loop")
            self._connection_task.cancel()
            try:
                await self._connection_task
            except (asyncio.CancelledError, Exception):
                pass
        self._connection_task = None
        # Clear ``_shutdown`` so a subsequent ``start_socketio()``
        # (e.g. after a reauth) is allowed to run normally and
        # spawn a fresh connection manager task.
        self._shutdown = False
        # A full teardown means the connection is gone ; the next
        # restart gets a clean slate regardless of what happened
        # before.
        self._conn_loop_exhausted = False
        # Note: ``_restart_pending`` is NOT cleared here — the
        # 0.1s breather between stopping the old sio and
        # creating the new one (in ``_start_socketio_locked``)
        # is a window where the poller can resume and see
        # ``_sio is None``. Clearing ``_restart_pending`` only
        # when the new sio comes alive prevents the double-kick
        # during that gap.
        # Also clear the sio reference — after a full teardown, a
        # fresh ``start_socketio()`` creates a new sio.
        self._sio = None
