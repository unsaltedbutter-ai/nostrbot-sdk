"""NostrBot: high-level bot runtime.

Wraps client lifecycle, profile publishing (kind 0 / 10002 / 10050),
subscriptions tuned for NIP-17's randomized timestamps, event dispatch
with dedup and per-user locks, protocol-matched DM reply, NIP-57 zap
validation, system push routing, periodic heartbeats, and graceful
shutdown.

Usage:

    cfg = NostrBotConfig(
        nsec="nsec1...",
        relays=["wss://relay.damus.io"],
        profile={"name": "Notible", "lud16": "notible@unsaltedbutter.ai"},
        zap_provider_pubkey="<hex>",
        accept_pushes_from={"<vps_bot_hex>": "vps"},
    )
    bot = NostrBot(cfg)

    @bot.on_dm
    async def dm(ctx, text): await ctx.reply("got it")

    @bot.on_zap
    async def zap(z, ctx): await ctx.reply(f"thanks for {z.amount_sats}")

    @bot.on_push("vps")
    async def push(content): ...

    @bot.on_heartbeat(interval=300)
    async def hb(uptime_s): ...

    await bot.run()
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from nostr_sdk import (
    Authenticator,
    ClientBuilder,
    ClientNotification,
    Event,
    EventBuilder,
    Filter,
    Keys,
    Kind,
    KindStandard,
    Metadata,
    PublicKey,
    RelayStatus,
    RelayUrl,
    ReqTarget,
    SendEventTarget,
    Tag,
    Timestamp,
    UnwrappedGift,
    nip04_decrypt,
    nip59_make_gift_wrap_async,
    uniffi_set_event_loop,
)

from nostrbot_sdk.context import SenderContext
from nostrbot_sdk.dedup import Dedup
from nostrbot_sdk.expiration import dm_expiration_tag, expiration_tag
from nostrbot_sdk.identity import IdentityResolver
from nostrbot_sdk.locks import UserLockManager
from nostrbot_sdk.nip17_support import Nip17Support
from nostrbot_sdk.publishing import PublishResult, send_article, send_note
from nostrbot_sdk.zap_verify import ValidatedZap, validate_zap_receipt

log = logging.getLogger(__name__)

# Relay statuses that mean the pool is still trying to deliver. DISCONNECTED,
# BANNED, SHUTDOWN and TERMINATED are terminal; SLEEPING sits between retry
# attempts and the SDK wakes it on its own, so it counts as alive.
_CONNECTABLE_RELAY_STATUSES = frozenset({
    RelayStatus.CONNECTED,
    RelayStatus.CONNECTING,
    RelayStatus.PENDING,
    RelayStatus.INITIALIZED,
    RelayStatus.SLEEPING,
})

# Pause between tearing down and reconnecting during restart(). Keeps the OS
# from immediately reusing just-closed sockets (TIME_WAIT) and gives the Rust
# relay pool a moment to finish teardown.
RESTART_SETTLE_SECONDS = 1.0


DmHandler = Callable[[SenderContext, str], Awaitable[None]]
ZapHandler = Callable[[ValidatedZap, SenderContext], Awaitable[None]]
PushHandler = Callable[[str], Awaitable[None]]
HeartbeatHandler = Callable[[int], Awaitable[None]]


class _Nip42Authenticator(Authenticator):
    """Answers relay NIP-42 AUTH challenges with a signed kind-22242 event.

    Relays that restrict reads to the authenticated recipient -- private DM
    inboxes -- issue a challenge on connect. This implementation signs the
    challenge with the bot's own key; relays that never challenge are
    unaffected (the client simply never authenticates to them).
    """

    def __init__(self, keys: Keys) -> None:
        self._keys = keys

    async def make_auth_event(
        self, relay_url: RelayUrl, challenge: str,
    ) -> Event | None:
        return await (
            EventBuilder(Kind(22242), "")
            .tags([
                Tag.parse(["relay", str(relay_url)]),
                Tag.parse(["challenge", challenge]),
            ])
            .finalize_async(self._keys)
        )


@dataclass
class NostrBotConfig:
    """Configuration for NostrBot. Required vs optional documented per-field."""

    # -- Required --
    nsec: str
    """Bot's secret key in bech32 form (`nsec1...`) or 64-char hex."""

    relays: list[str]
    """Relays to connect to. First N (see inbox_relay_count) are advertised
    in the kind 10050 DM inbox list."""

    # -- Profile --
    profile: dict[str, Any] = field(default_factory=dict)
    """Kind 0 metadata as a dict. Keys: name, about, picture, lud16, nip05,
    website, banner, etc. If empty, kind 0 publish is skipped."""

    # -- Zap support --
    zap_provider_pubkey: str | None = None
    """Hex pubkey of your LNURL provider's signer. Required if you register
    an on_zap handler; without it NostrBot has no way to validate receipts."""

    # -- Push routing --
    accept_pushes_from: dict[str, str] = field(default_factory=dict)
    """Map of sender_hex -> route tag. DMs from these senders are routed to
    the matching `@bot.on_push("tag")` handler instead of the normal DM
    handler. The DM is NOT decrypted or transformed; the raw plaintext is
    passed to the push handler."""

    # -- Publishing knobs --
    inbox_relay_count: int = 2
    """How many of `relays` to advertise in kind 10050 as your DM inbox."""

    publish_kind_0: bool = True
    publish_kind_10002: bool = True
    publish_kind_10050: bool = True

    # -- Behavior --
    dm_expiry_seconds: int = 7 * 24 * 3600
    """NIP-40 expiration on outbound DMs. Default 7 days."""

    dedup_event_ttl_seconds: float = 50 * 3600.0
    """How long an event_id is remembered to suppress relay redelivery.

    Must cover the gift-wrap replay window (49 h by default), not just the
    seconds a relay takes to redeliver: with a real `gift_wrap_replay_limit`
    every reconnect replays up to 49 h of stored wraps, and anything the
    dedup has forgotten would be handled a second time.
    """

    dedup_state_path: str | None = None
    """Optional JSON file that persists the event-id dedup across restarts.

    Without it the replay window is only safe for the lifetime of the
    process: a cold start re-reads 49 h of wraps with an empty dedup set and
    re-answers them. Set this to a per-bot file to make replay idempotent.
    """

    dedup_content_ttl_seconds: float = 30.0
    """How long a (sender, content) pair is remembered to suppress the same
    DM arriving via both NIP-04 and NIP-17. Short, so genuine retries get
    through."""

    zap_dedup_ttl_seconds: float = 24 * 3600.0
    """How long a validated zap receipt's event id is remembered so a
    replayed kind 9735 (e.g., from a malicious or buggy relay) can't
    re-trigger on_zap. This is in-memory only: handlers that credit
    balances should additionally persist processed event ids so replays
    across bot restarts are also rejected."""

    user_protocol_ttl_seconds: float = 24 * 3600.0
    """How long the per-sender "last protocol seen" hint is kept. After it
    expires, send_dm falls back to the kind 10050 lookup. Also bounds the
    memory used to track senders in a long-running bot."""

    shutdown_grace_seconds: float = 10.0
    """How long stop() waits for in-flight DM/zap handler tasks to finish
    before cancelling them."""

    user_lock_idle_seconds: float = 300.0
    """How long a per-user lock can sit idle before cleanup."""

    nip17_cache_ttl_seconds: float = 3600.0
    """TTL for the kind 10050 (NIP-17 inbox) cache."""

    identity_cache_ttl_seconds: float = 3600.0
    """TTL for the kind 0 (Metadata) cache."""

    lock_cleanup_interval_seconds: float = 300.0
    """How often the background loop reaps idle locks and expired caches."""

    watchdog_stall_seconds: float | None = None
    """Maximum seconds without consuming a notification frame (events, EOSE,
    NOTICE, anything the notification loop yields) before health_check()
    reports the bot unhealthy. None (the default) disables stall detection,
    preserving the pre-0.6.0 behavior. An idle-but-healthy bot trips this too,
    so the check probes the relays with a REQ/EOSE round-trip before failing."""

    probe_timeout_seconds: float = 15.0
    """How long the liveness probe waits for the EOSE that proves the socket
    still round-trips a REQ. Only used when `watchdog_stall_seconds` trips."""

    nip42_auth: bool = True
    """Answer NIP-42 AUTH challenges from relays with a signed kind-22242
    event. Required for private DM inboxes that serve gift wraps only to the
    authenticated recipient; a no-op on relays that never challenge."""

    gift_wrap_lookback_seconds: int = 49 * 3600
    """Lookback window (`.since`) on the kind-1059 gift-wrap subscription
    filter. NIP-59 randomizes gift-wrap created_at up to 48 hours back, so
    the window must be at least that or backdated DMs are dropped — the
    default adds one hour of boundary slack. This window only does anything
    when the relay actually runs the query, i.e. when
    `gift_wrap_replay_limit` is non-zero."""

    gift_wrap_replay_limit: int = 500
    """`.limit()` on the kind-1059 gift-wrap subscription filter.

    Must be a real number, never 0. nostr-rs-relay skips the database
    entirely when every filter in a REQ carries `limit: 0`
    (`subscription.rs: needs_historical_events` returns false), so a
    limit-0 subscription is live-frames-only: anything that arrives while
    the socket is down, reconnecting, or zombie is stored by the relay and
    then never delivered, and the `.since()` lookback above buys nothing
    because the query never runs. 500 comfortably covers 49 hours of a
    personal inbox; the relay's `max_limit` is unset, so it is honored.
    """


class NostrBot:
    """High-level Nostr bot runtime.

    Construct, register handlers with `@bot.on_dm`/`@bot.on_zap`/
    `@bot.on_push(tag)`/`@bot.on_heartbeat(interval)`, then call
    `await bot.run()` (or `start()` + your own loop driver).
    """

    def __init__(self, config: NostrBotConfig) -> None:
        self._config = config
        self._keys = Keys.parse(config.nsec)
        # nostr-sdk >=0.45: Keys implements the signer traits directly and the
        # Client no longer holds a signer -- events are signed before sending.
        self._signer = self._keys
        # Relays that challenge (NIP-42) -- private inboxes that serve gift
        # wraps only to the authenticated recipient -- get a signed kind-22242
        # auth event from this bot's key. No-op on relays that never challenge.
        builder = ClientBuilder()
        if self._config.nip42_auth:
            builder = builder.authenticator(_Nip42Authenticator(self._keys))
        self._client = builder.build()
        self._pubkey_hex = self._keys.public_key().to_hex()

        self._dedup_event: Dedup[str] = Dedup(
            ttl_seconds=config.dedup_event_ttl_seconds,
            state_path=config.dedup_state_path,
        )
        self._dedup_content: Dedup[tuple[str, str]] = Dedup(
            ttl_seconds=config.dedup_content_ttl_seconds,
        )
        self._dedup_zap: Dedup[str] = Dedup(
            ttl_seconds=config.zap_dedup_ttl_seconds,
        )
        self._locks = UserLockManager(idle_seconds=config.user_lock_idle_seconds)
        self._nip17_support = Nip17Support(
            self._client, ttl_seconds=config.nip17_cache_ttl_seconds,
        )
        self._identity = IdentityResolver(
            self._client, ttl_seconds=config.identity_cache_ttl_seconds,
        )

        # Per-user "last protocol seen" used by send_dm to match replies.
        # Values are (protocol, monotonic_timestamp); entries older than
        # user_protocol_ttl_seconds are ignored and pruned by maintenance.
        self._user_protocol: dict[str, tuple[str, float]] = {}

        # start_time gate to drop events older than the bot's startup time.
        # Set in start(), so events before start() are not dropped.
        self._start_time: Timestamp | None = None

        # Handler registry.
        self._dm_handler: DmHandler | None = None
        self._dm_received_handler: DmHandler | None = None
        self._zap_handler: ZapHandler | None = None
        self._push_handlers: dict[str, PushHandler] = {}
        self._heartbeat_handlers: list[tuple[int, HeartbeatHandler]] = []

        # Lifecycle.
        self._tasks: list[asyncio.Task] = []
        self._notification_task: asyncio.Task | None = None
        # Monotonic timestamp of the last notification frame consumed by the
        # notification loop. Refreshed for EVERY frame (not just events), so a
        # hung loop reads as stale even while relay sockets say CONNECTED.
        # Initialized in start().
        self.last_activity_monotonic: float = 0.0
        # Per-event handler tasks spawned by _NotifyBridge. Strong references
        # are required: asyncio keeps only weak refs to tasks, so an untracked
        # fire-and-forget task can be garbage-collected mid-flight. stop()
        # also waits for these so in-flight DMs aren't dropped on shutdown.
        self._inflight: set[asyncio.Task] = set()
        self._shutdown = asyncio.Event()
        self._started = False

    # -- Properties for advanced/escape-hatch use ------------------------------

    @property
    def client(self) -> Client:
        return self._client

    @property
    def keys(self) -> Keys:
        return self._keys

    @property
    def signer(self) -> Keys:
        return self._signer

    @property
    def pubkey_hex(self) -> str:
        return self._pubkey_hex

    @property
    def identity(self) -> IdentityResolver:
        return self._identity

    @property
    def nip17_support(self) -> Nip17Support:
        return self._nip17_support

    # -- Handler registration (decorators) -------------------------------------

    def on_dm(self, fn: DmHandler) -> DmHandler:
        """Register the DM handler. Last call wins."""
        self._dm_handler = fn
        return fn

    def on_dm_received(self, fn: DmHandler) -> DmHandler:
        """Register a pre-handler that runs BEFORE the per-sender lock.

        Called for every user DM that survives dedup, before the turn lock
        is acquired, so work that must not wait for an in-flight turn (an
        acknowledgement, a `/stop`, a status read) can happen immediately.

        Return ``True`` to claim the DM: the main `on_dm` handler is then not
        called and the per-sender lock is never taken. Any other return value
        (including ``None``) lets the DM continue to `on_dm` as usual.

        Exceptions are logged and swallowed: a broken pre-handler must never
        block the turn.
        """
        self._dm_received_handler = fn
        return fn

    def on_zap(self, fn: ZapHandler) -> ZapHandler:
        """Register the zap handler. Last call wins.

        Requires `zap_provider_pubkey` in the config; raises ValueError
        otherwise so misconfiguration fails loudly at startup.
        """
        if not self._config.zap_provider_pubkey:
            raise ValueError(
                "on_zap requires NostrBotConfig.zap_provider_pubkey to be set",
            )
        self._zap_handler = fn
        return fn

    def on_push(self, tag: str) -> Callable[[PushHandler], PushHandler]:
        """Register a push handler for a tag declared in accept_pushes_from."""
        declared_tags = set(self._config.accept_pushes_from.values())
        if tag not in declared_tags:
            raise ValueError(
                f"push tag {tag!r} is not declared in "
                f"NostrBotConfig.accept_pushes_from (known: {sorted(declared_tags)})",
            )

        def decorator(fn: PushHandler) -> PushHandler:
            self._push_handlers[tag] = fn
            return fn

        return decorator

    def on_heartbeat(
        self, interval: int = 300,
    ) -> Callable[[HeartbeatHandler], HeartbeatHandler]:
        """Register a heartbeat callback fired every `interval` seconds.

        The callback receives the bot's uptime in seconds (monotonic clock).
        Multiple heartbeats with different intervals can be registered.
        """
        if interval <= 0:
            raise ValueError("heartbeat interval must be positive")

        def decorator(fn: HeartbeatHandler) -> HeartbeatHandler:
            self._heartbeat_handlers.append((interval, fn))
            return fn

        return decorator

    # -- DM sending ------------------------------------------------------------

    async def send_dm(self, recipient_hex: str, text: str) -> bool:
        """Send a DM to `recipient_hex` using their preferred protocol.

        Priority:
          1. If `recipient_hex` recently sent us a DM via NIP-04, reply
             via NIP-04.
          2. Otherwise consult their kind 10050. If found, NIP-17 to those
             inbox relays (added permanently to the pool to avoid TIME_WAIT
             socket churn). This applies to NIP-17 repliers too: without
             gossip, a plain broadcast would publish only to OUR relay
             pool, which the recipient may never read.
          3. If they reached us via NIP-17 but no 10050 is found right now,
             best-effort NIP-17 to our own pool.
          4. Fall back to NIP-04.

        NIP-17 sends carry a NIP-40 expiration on both the rumor and the gift
        wrap (see `_build_gift_wrap`); NIP-04 sends carry a plain one.

        Returns True if the send succeeded, False if it failed (errors are
        logged, never raised).
        """
        try:
            pk = PublicKey.parse(recipient_hex)
            protocol = self._get_user_protocol(recipient_hex)

            if protocol == "nip04":
                await self._send_nip04(pk, text)
                log.info("Sent nip04 DM to %s (%d chars)", recipient_hex[:16], len(text))
                return True

            dm_relays = await self._nip17_support.check(recipient_hex)
            if dm_relays:
                relay_urls = [RelayUrl.parse(r) for r in dm_relays]
                added: list[RelayUrl] = []
                for ru in relay_urls:
                    if await self._client.add_relay(ru):
                        added.append(ru)
                if added:
                    await self._client.connect()
                wrap = await self._build_gift_wrap(pk, text)
                await self._client.send_event(
                    wrap, target=SendEventTarget.to(relay_urls),
                )
                log.info(
                    "Sent nip17 DM to %s (%d chars, %d inbox relays)",
                    recipient_hex[:16], len(text), len(dm_relays),
                )
            elif protocol == "nip17":
                # They DM'd us via NIP-17 so they do support it, but we can't
                # find their inbox relays right now. Best effort: gift wrap
                # to our own pool and hope for relay overlap.
                wrap = await self._build_gift_wrap(pk, text)
                await self._client.send_event(
                    wrap, target=SendEventTarget.broadcast(),
                )
                log.info(
                    "Sent nip17 DM to %s (%d chars, own pool; no kind 10050 found)",
                    recipient_hex[:16], len(text),
                )
            else:
                await self._send_nip04(pk, text)
                log.info(
                    "Sent nip04 DM to %s (%d chars, fallback)",
                    recipient_hex[:16], len(text),
                )
            return True
        except Exception:
            log.exception("Failed to send DM to %s", recipient_hex[:16])
            return False

    async def _build_gift_wrap(self, pk: PublicKey, text: str) -> Event:
        """Build a NIP-17 gift wrap carrying one expiration tag in both layers.

        The rumor gets the tag so the recipient's client knows when the message
        expires; the outer wrap gets the *same* tag so relays -- which can only
        see the wrap -- garbage-collect it at the same moment. A tag on the
        rumor alone is invisible to relays and collects nothing.

        See `dm_expiration_tag` for why the timestamp is backdated rather than
        being a plain `now + dm_expiry_seconds`.
        """
        exp = dm_expiration_tag(self._config.dm_expiry_seconds)
        rumor = (
            EventBuilder(
                Kind.from_std(KindStandard.PRIVATE_DIRECT_MESSAGE), text,
            )
            .tags([Tag.public_key(pk), exp])
            .finalize_unsigned(self._keys.public_key())
        )
        return await nip59_make_gift_wrap_async(
            self._signer, pk, rumor, expiration=None, extra_tags=[exp],
        )

    def _set_user_protocol(self, sender_hex: str, protocol: str) -> None:
        self._user_protocol[sender_hex] = (protocol, time.monotonic())

    def _get_user_protocol(self, sender_hex: str) -> str | None:
        entry = self._user_protocol.get(sender_hex)
        if entry is None:
            return None
        protocol, ts = entry
        if time.monotonic() - ts > self._config.user_protocol_ttl_seconds:
            self._user_protocol.pop(sender_hex, None)
            return None
        return protocol

    def _prune_user_protocol(self) -> int:
        """Drop expired protocol hints. Returns count removed."""
        now = time.monotonic()
        ttl = self._config.user_protocol_ttl_seconds
        stale = [
            k for k, (_, ts) in self._user_protocol.items() if now - ts > ttl
        ]
        for k in stale:
            del self._user_protocol[k]
        return len(stale)

    async def _send_nip04(self, pk: PublicKey, text: str) -> None:
        # No gift wrap here: a kind 4's created_at is the real send time, so a
        # plain absolute expiry leaks nothing that the event doesn't already say.
        # nostr-sdk >=0.45.1 stable: Keys.nip04_encrypt is synchronous.
        ciphertext = self._signer.nip04_encrypt(pk, text)
        event = await (
            EventBuilder(Kind(4), ciphertext)
            .tags([
                Tag.public_key(pk),
                expiration_tag(self._config.dm_expiry_seconds),
            ])
            .finalize_async(self._signer)
        )
        await self._client.send_event(event)

    # -- Publishing (kind 1 notes and kind 30023 long-form articles) ---------

    async def post_note(self, content: str, **kw) -> PublishResult:
        """Publish a kind 1 note. See nostrbot_sdk.publishing.send_note for kwargs.

        Reuses the bot's connected client (no per-call connect/disconnect).
        Common kwargs: reply_to, reply_root, reply_to_author, quote,
        quote_author, mention_pubkeys, hashtags, expiration_seconds,
        extra_tags.
        """
        return await send_note(self._client, content, signer=self._signer, **kw)

    async def post_article(self, title: str, content: str, **kw) -> PublishResult:
        """Publish a NIP-23 long-form article (kind 30023).

        Required kwarg: identifier (the `d`-tag value).
        Optional: summary, image, hashtags, published_at, extra_tags.
        """
        return await send_article(
            self._client, title, content, signer=self._signer, **kw,
        )

    # -- Lifecycle -------------------------------------------------------------

    async def _publish(self, builder: EventBuilder) -> None:
        """Sign a builder with the bot's keys and broadcast it to the pool.

        nostr-sdk >=0.45 removed Client.send_event_builder; the client has no
        signer of its own, so events are finalized here before sending.
        """
        event = await builder.finalize_async(self._signer)
        await self._client.send_event(event)

    async def _publish_profile_events(self) -> None:
        """Publish kind 0, 10002, and 10050 according to the config flags."""
        # Publish kind 0 (Metadata) if profile is non-empty.
        # nostr-sdk >=0.45 dropped Client.set_metadata and the EventBuilder
        # kind constructors, so these three are built by hand.
        if self._config.publish_kind_0 and self._config.profile:
            metadata = Metadata.from_json(json.dumps(self._config.profile))
            await self._publish(EventBuilder(Kind(0), metadata.as_json()))
            log.info("Published kind 0 profile")

        # Publish kind 10002 (NIP-65 relay list).
        if self._config.publish_kind_10002:
            # NIP-65: ["r", <url>] with no marker means read+write.
            relay_tags = [Tag.parse(["r", r]) for r in self._config.relays]
            await self._publish(EventBuilder(Kind(10002), "").tags(relay_tags))
            log.info(
                "Published kind 10002 relay list (%d relays)", len(relay_tags),
            )

        # Publish kind 10050 (NIP-17 DM inbox list).
        if self._config.publish_kind_10050:
            inbox = self._config.relays[: self._config.inbox_relay_count]
            inbox_tags = [Tag.parse(["relay", r]) for r in inbox]
            await self._publish(EventBuilder(Kind(10050), "").tags(inbox_tags))
            log.info("Published kind 10050 DM inbox list (%d relays)", len(inbox))

    async def _connect_and_subscribe(self, *, publish: bool) -> None:
        """Connect, subscribe, and spawn background tasks.

        Shared by start() and restart(). `publish=False` skips the kind
        0/10002/10050 publishes: relays already hold those events and a
        reconnect must not fan out duplicate metadata (relay-storm concern).
        """
        # 1. Add relays + connect.
        #    NIP-42: AUTH challenges arrive on Rust relay threads during
        #    connect(); uniffi dispatches the async make_auth_event callback
        #    onto the event loop recorded here. Refresh on every start so a
        #    recreated loop is always the one used — and do it BEFORE
        #    connect(), which is when the first challenge can arrive.
        uniffi_set_event_loop(asyncio.get_running_loop())
        for relay in self._config.relays:
            await self._client.add_relay(RelayUrl.parse(relay))
        await self._client.connect()
        log.info("Connected to %d relay(s)", len(self._config.relays))

        # 2. Identity events on a cold start only.
        if publish:
            await self._publish_profile_events()

        # 3. Subscribe.
        #    Kind 4 + 9735: .since(now) is safe.
        #    Kind 1059: NIP-17 (NIP-59) randomizes created_at up to 48h back,
        #    so .since(now) drops real DMs. The filter therefore needs the
        #    full lookback window AND a real limit: nostr-rs-relay does not
        #    query the database at all when every filter has limit:0
        #    (subscription.rs: needs_historical_events), so limit:0 makes the
        #    subscription live-frames-only and every reconnect silently loses
        #    whatever arrived while the socket was down. The dedup set (now
        #    persisted via dedup_state_path) absorbs the replay.
        self._start_time = Timestamp.now()
        bot_pk = self._keys.public_key()

        f_legacy = (
            Filter()
            .pubkey(bot_pk)
            .kinds([Kind(4), Kind.from_std(KindStandard.ZAP_RECEIPT)])
            .since(self._start_time)
        )
        gift_wrap_since = Timestamp.from_secs(
            int(time.time()) - self._config.gift_wrap_lookback_seconds
        )
        f_giftwrap = (
            Filter()
            .pubkey(bot_pk)
            .kind(Kind.from_std(KindStandard.GIFT_WRAP))
            .since(gift_wrap_since)
            .limit(self._config.gift_wrap_replay_limit)
        )
        # Open the notification stream BEFORE subscribing: notifications()
        # only delivers what arrives after the call, so subscribing first
        # would race and drop the earliest events.
        self.last_activity_monotonic = time.monotonic()
        notifications = self._client.notifications()
        self._notification_task = asyncio.create_task(
            self._notification_loop(notifications),
            name="nostrbot_notifications",
        )
        self._tasks.append(self._notification_task)
        await self._client.subscribe(ReqTarget.auto([f_legacy]))
        await self._client.subscribe(ReqTarget.auto([f_giftwrap]))
        log.info("Subscribed to kind 4, 1059, 9735")

        # 4. Background tasks.
        start_mono = time.monotonic()
        self._tasks.append(asyncio.create_task(
            self._maintenance_loop(),
            name="nostrbot_maintenance",
        ))
        for interval, handler in self._heartbeat_handlers:
            self._tasks.append(asyncio.create_task(
                self._heartbeat_loop(interval, handler, start_mono),
                name=f"nostrbot_heartbeat_{interval}s",
            ))

    async def start(self) -> None:
        """Connect to relays, publish profile/relay lists, subscribe.

        After start() returns, the bot is processing events. Call stop() to
        shut down or use run() which manages the full lifecycle including
        signal handling.
        """
        if self._started:
            raise RuntimeError("NostrBot already started")
        # Allow start() after a prior stop(): background loops and run()
        # watch this event, so a stale set() would make them exit instantly.
        self._shutdown = asyncio.Event()
        await self._connect_and_subscribe(publish=True)
        self._started = True
        log.info(
            "NostrBot running (pubkey: %s)", self._keys.public_key().to_bech32(),
        )

    async def _cancel_background_tasks(self) -> None:
        """Cancel and reap every task this bot owns, leaving none behind."""
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("Task error during teardown")
        self._tasks.clear()
        self._notification_task = None

    async def _disconnect_client(self) -> None:
        try:
            await self._client.disconnect()
        except Exception:
            log.exception("Error disconnecting client")

    async def stop(self) -> None:
        """Cancel background tasks, drain in-flight handlers, disconnect.

        In-flight DM/zap handler tasks get `shutdown_grace_seconds` to
        finish (the client is still connected, so they can reply); whatever
        is left after the grace period is cancelled.
        """
        if not self._started:
            return
        self._shutdown.set()
        # Cancel background loops first: this stops the notification bridge,
        # so no NEW handler tasks are spawned while we drain.
        await self._cancel_background_tasks()

        pending = [t for t in self._inflight if not t.done()]
        if pending:
            log.info(
                "Waiting up to %.0fs for %d in-flight handler(s)",
                self._config.shutdown_grace_seconds, len(pending),
            )
            _, still_pending = await asyncio.wait(
                pending, timeout=self._config.shutdown_grace_seconds,
            )
            if still_pending:
                log.warning(
                    "Cancelling %d handler(s) still running after grace period",
                    len(still_pending),
                )
                for t in still_pending:
                    t.cancel()
                await asyncio.gather(*still_pending, return_exceptions=True)
        self._inflight.clear()

        await self._disconnect_client()
        self._started = False
        log.info("NostrBot stopped")

    async def health_check(self) -> bool:
        """True when the bot looks able to receive events right now.

        Healthy means: a client exists, the notification loop task is alive,
        at least one relay is in a connectable status, and -- when
        `watchdog_stall_seconds` is set -- a notification frame has been
        consumed within that window.

        Inspection errors are reported as unhealthy (False), never raised:
        callers treat them as "ambiguously unhealthy" rather than crashing a
        supervisor on a transient SDK glitch.
        """
        try:
            if self._client is None:
                return False

            task = self._notification_task
            if task is None or task.done():
                return False

            relays = await self._client.relays()
            if not relays:
                return False
            if not any(
                relay.status() in _CONNECTABLE_RELAY_STATUSES
                for relay in relays.values()
            ):
                return False

            stall_seconds = self._config.watchdog_stall_seconds
            if stall_seconds is not None:
                idle_for = time.monotonic() - self.last_activity_monotonic
                if idle_for > stall_seconds:
                    # Idle is not the same as stalled. A relay with no traffic
                    # sends no frames, so an idle timer alone restarts healthy
                    # bots forever (and each restart is a no-backfill window).
                    # Prove the socket still round-trips a REQ first.
                    if await self._probe_relays():
                        self.last_activity_monotonic = time.monotonic()
                    else:
                        log.warning(
                            "Notification loop stalled: no frame consumed for "
                            "%.0fs (limit %.0fs) and the liveness probe failed",
                            idle_for, stall_seconds,
                        )
                        return False
            return True
        except Exception:
            log.exception("health_check inspection failed; reporting unhealthy")
            return False

    async def _probe_relays(self) -> bool:
        """True when a REQ/EOSE round-trip completes within the probe timeout.

        The filter matches nothing (the bot's own kind-4 events since now), so
        the only frame it can produce is EOSE -- which the notification loop
        records as a MESSAGE notification, refreshing
        `last_activity_monotonic`. A zombie socket accepts the REQ locally and
        never answers, so the wait times out and the bot is reported unhealthy.
        """
        if self._client is None:
            return False
        before = self.last_activity_monotonic
        sub_id: str | None = None
        try:
            out = await self._client.subscribe(ReqTarget.auto([
                Filter()
                .pubkey(self._keys.public_key())
                .kind(Kind(4))
                .since(Timestamp.now()),
            ]))
            sub_id = getattr(out, "id", None)
            if not getattr(out, "success", None):
                return False
            deadline = time.monotonic() + self._config.probe_timeout_seconds
            while time.monotonic() < deadline:
                if self.last_activity_monotonic > before:
                    return True
                await asyncio.sleep(0.25)
            return False
        except Exception:
            log.debug("Liveness probe failed", exc_info=True)
            return False
        finally:
            if sub_id is not None:
                try:
                    await self._client.unsubscribe(sub_id)
                except Exception:
                    log.debug("Probe unsubscribe failed", exc_info=True)

    async def restart(self) -> None:
        """Soft reconnect: tear down the loop/client, settle, then reconnect.

        Republishes the kind 0/10002/10050 metadata after reconnecting so
        relay lists always reflect current config (owner decision
        2026-11-01: stale DM-relay lists strand senders that read them;
        replaceable events make the republish idempotent). Safe to call
        while stopped -- it performs a clean start instead. In-flight
        handler tasks are left to finish (they share this bot's client, so
        replies during the settle window may fail harmlessly).
        """
        if not self._started:
            await self.start()
            return

        log.info("Restarting NostrBot (soft reconnect)")
        self._started = False
        self._shutdown.set()
        await self._cancel_background_tasks()
        await self._disconnect_client()
        # Let closed sockets move toward TIME_WAIT and the Rust pool finish
        # teardown before we ask it to open new ones.
        await asyncio.sleep(RESTART_SETTLE_SECONDS)
        self._shutdown = asyncio.Event()
        try:
            await self._connect_and_subscribe(publish=True)
        except BaseException:
            # A half-started reconnect must not leave the notification loop
            # (or any background task) running behind an unstarted bot.
            await self._cancel_background_tasks()
            self._shutdown.set()
            raise
        self._started = True
        log.info(
            "NostrBot restarted (pubkey: %s)",
            self._keys.public_key().to_bech32(),
        )

    async def republish_metadata(self) -> None:
        """Re-broadcast kind 0/10002/10050 to the pool, on demand.

        Use after changing relays/profile, or to repair silently dropped
        publishes (relay per-IP rate limits reject bursts without feedback —
        a multi-personality startup lost a DM relay list this way).
        """
        await self._publish_profile_events()

    async def run(self) -> None:
        """Start, install signal handlers for SIGINT/SIGTERM, run until signal.

        Convenience wrapper. If you need to interleave with other async
        services, use start() + your own shutdown trigger + stop() instead.

        If the bot is already started (e.g., you called start() to publish
        something before handing control to run()), start() is skipped and
        run() just attaches signal handling and blocks until shutdown.
        """
        if not self._started:
            await self.start()
        loop = asyncio.get_running_loop()
        handlers_installed: list[int] = []
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._shutdown.set)
                handlers_installed.append(sig)
            except (NotImplementedError, RuntimeError):
                # Windows or non-main thread: handler skipped.
                pass
        try:
            await self._shutdown.wait()
            log.info("Shutdown signal received")
        finally:
            for sig in handlers_installed:
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError):
                    pass
            await self.stop()

    # -- Event dispatch --------------------------------------------------------

    async def _handle_event(self, event: Event) -> None:
        """Route an inbound event. Called by _notification_loop per event."""
        eid = event.id().to_hex()
        if self._dedup_event.check_and_add(eid):
            log.debug("Skipping duplicate event %s", eid[:16])
            return

        kind = event.kind()
        try:
            if kind == Kind(4):
                await self._handle_nip04_dm(event)
            elif kind.as_std() == KindStandard.GIFT_WRAP:
                await self._handle_nip17_dm(event)
            elif kind.as_std() == KindStandard.ZAP_RECEIPT:
                await self._handle_zap_receipt(event)
        except Exception:
            log.exception(
                "Error handling event %s (kind %s)", eid[:16], kind.as_u16(),
            )

    async def _handle_nip04_dm(self, event: Event) -> None:
        if self._start_time and event.created_at().as_secs() < self._start_time.as_secs():
            return
        sender_pk = event.author()
        sender_hex = sender_pk.to_hex()
        try:
            plaintext = nip04_decrypt(
                self._keys.secret_key(), sender_pk, event.content(),
            )
        except Exception:
            log.warning(
                "Failed to decrypt NIP-04 DM from %s", sender_hex[:16],
            )
            return
        await self._route_inbound(
            sender_pk, sender_hex, plaintext, "nip04",
            event_id=event.id().to_hex(),
        )

    async def _handle_nip17_dm(self, event: Event) -> None:
        try:
            unwrapped = await UnwrappedGift.from_gift_wrap_async(
                self._signer, event,
            )
        except Exception:
            log.warning("Failed to unwrap NIP-17 gift wrap")
            return

        sender_pk: PublicKey = unwrapped.sender()
        rumor = unwrapped.rumor()

        # Replay gate. A persistent dedup that was actually rehydrated from
        # disk already makes replay idempotent, so anything inside the
        # gift-wrap window is fair game -- including DMs that arrived while the
        # process was down, whose rumor timestamps necessarily predate the
        # restart. On a first run (no state file yet) or without persistence,
        # keep the startup gate so a cold start cannot answer the whole replay
        # window.
        if self._dedup_event.restored_from_disk:
            cutoff = int(time.time()) - self._config.gift_wrap_lookback_seconds
            if rumor.created_at().as_secs() < cutoff:
                return
        elif (
            self._start_time
            and rumor.created_at().as_secs() < self._start_time.as_secs()
        ):
            return
        if rumor.kind().as_std() != KindStandard.PRIVATE_DIRECT_MESSAGE:
            return

        sender_hex = sender_pk.to_hex()
        # The recipient-facing event id is the outer gift wrap: that is what
        # relays delivered and what a consumer can use as an idempotency key.
        await self._route_inbound(
            sender_pk, sender_hex, rumor.content(), "nip17",
            event_id=event.id().to_hex(),
        )

    async def _route_inbound(
        self,
        sender_pk: PublicKey,
        sender_hex: str,
        content: str,
        protocol: str,
        event_id: str = "",
    ) -> None:
        """Route an inbound DM to a push handler or the user DM handler.

        `event_id` is the hex id of the event that produced the DM (the outer
        gift wrap for NIP-17, the kind-4 event for NIP-04). It is exposed on
        SenderContext for consumers that need an idempotency key.
        """
        content_key = (sender_hex, content.strip())

        # System push (sender is a known backend)?
        push_tag = self._config.accept_pushes_from.get(sender_hex)
        if push_tag is not None:
            handler = self._push_handlers.get(push_tag)
            if handler is None:
                log.warning(
                    "Push DM from %s (tag %r) but no handler registered",
                    sender_hex[:16], push_tag,
                )
                return
            # Backends sending via both NIP-04 and NIP-17 for compat need
            # the same content dedup as user DMs.
            if self._dedup_content.check_and_add(content_key):
                log.debug(
                    "Duplicate push content from %s, skipping", sender_hex[:16],
                )
                return
            try:
                await handler(content)
            except Exception:
                self._dedup_content.forget(content_key)
                log.exception(
                    "Push handler %r failed for sender %s",
                    push_tag, sender_hex[:16],
                )
            return

        # User DM.
        self._set_user_protocol(sender_hex, protocol)

        if self._dedup_content.check_and_add(content_key):
            log.debug("Duplicate content from %s, skipping", sender_hex[:16])
            return

        if self._dm_handler is None:
            log.debug(
                "No on_dm handler registered; dropping DM from %s",
                sender_hex[:16],
            )
            return

        ctx = SenderContext(
            sender_hex=sender_hex,
            sender_npub=sender_pk.to_bech32(),
            protocol=protocol,  # type: ignore[arg-type]
            _bot=self,
            event_id=event_id,
        )

        # Pre-handler runs OUTSIDE the per-sender lock. The lock below is
        # held for the whole turn, so anything that must reach the sender
        # promptly (an ack, a /stop, a status read) has to happen here or it
        # waits for the turn. Returning True claims the DM outright.
        if self._dm_received_handler is not None:
            claimed: Any = False
            try:
                claimed = await self._dm_received_handler(ctx, content)
            except Exception:
                log.exception(
                    "DM pre-handler failed for %s; continuing to the turn",
                    sender_hex[:16],
                )
            if claimed is True:
                return

        lock = self._locks.get(sender_hex)
        try:
            async with lock:
                await self._dm_handler(ctx, content)
        except Exception:
            # Roll back the content dedup so the user can retry.
            self._dedup_content.forget(content_key)
            log.exception(
                "DM handler failed for %s; content dedup cleared so retry works",
                sender_hex[:16],
            )

    async def _handle_zap_receipt(self, event: Event) -> None:
        if self._start_time and event.created_at().as_secs() < self._start_time.as_secs():
            return
        if self._zap_handler is None or not self._config.zap_provider_pubkey:
            return

        zap = validate_zap_receipt(
            event,
            bot_pubkey_hex=self._pubkey_hex,
            zap_provider_pubkey_hex=self._config.zap_provider_pubkey,
        )
        if zap is None:
            return

        # Long-TTL replay guard: the general event dedup (10 min) is too
        # short for payment-grade idempotency; a relay redelivering a valid
        # receipt later must not credit the sender twice.
        if self._dedup_zap.check_and_add(zap.event_id):
            log.warning(
                "Replayed zap receipt %s from %s ignored",
                zap.event_id[:16], zap.sender_hex[:16],
            )
            return

        try:
            sender_pk = PublicKey.parse(zap.sender_hex)
        except Exception:
            log.warning("Validated zap has unparseable sender %s", zap.sender_hex)
            return

        ctx = SenderContext(
            sender_hex=zap.sender_hex,
            sender_npub=sender_pk.to_bech32(),
            protocol="zap",
            _bot=self,
        )
        try:
            await self._zap_handler(zap, ctx)
        except Exception:
            log.exception("Zap handler failed for %s", zap.sender_hex[:16])

    # -- Background loops ------------------------------------------------------

    async def _heartbeat_loop(
        self,
        interval: int,
        handler: HeartbeatHandler,
        start_mono: float,
    ) -> None:
        try:
            while not self._shutdown.is_set():
                try:
                    await asyncio.wait_for(
                        self._shutdown.wait(), timeout=interval,
                    )
                    return  # shutdown received
                except asyncio.TimeoutError:
                    pass
                try:
                    uptime = int(time.monotonic() - start_mono)
                    await handler(uptime)
                except Exception:
                    log.exception("Heartbeat handler error")
        except asyncio.CancelledError:
            raise

    async def _maintenance_loop(self) -> None:
        """Periodic cleanup: idle locks, expired caches."""
        try:
            while not self._shutdown.is_set():
                try:
                    await asyncio.wait_for(
                        self._shutdown.wait(),
                        timeout=self._config.lock_cleanup_interval_seconds,
                    )
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    self._locks.cleanup_idle()
                    self._nip17_support.cleanup_expired()
                    self._identity.cleanup_expired()
                    self._prune_user_protocol()
                except Exception:
                    log.exception("Maintenance loop error")
        except asyncio.CancelledError:
            raise


    async def _notification_loop(self, notifications) -> None:
        """Drain the client notification stream into _handle_event.

        Replaces the HandleNotification trait that nostr-sdk dropped in 0.45.
        Spawns a task per event so unrelated events process in parallel;
        same-user events serialize via the per-user lock. Tasks are tracked in
        _inflight: asyncio holds only weak references to tasks, so an untracked
        one could be garbage-collected mid-flight, and stop() needs the set to
        drain handlers gracefully.
        """
        try:
            while True:
                notification = await notifications.next()
                if notification is None:
                    # Stream terminated (client shut down).
                    return
                # Any frame -- NEW_EVENT *or* MESSAGE (EOSE/NOTICE/...) --
                # proves the loop is still consuming, so refresh the heartbeat
                # used by health_check(). A hung loop stops yielding frames
                # even while relay sockets read CONNECTED.
                self.last_activity_monotonic = time.monotonic()
                if not isinstance(notification, ClientNotification.NEW_EVENT):
                    continue
                task = asyncio.create_task(
                    self._handle_event(notification.event),
                )
                self._inflight.add(task)
                task.add_done_callback(self._inflight.discard)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Notification loop terminated unexpectedly")
