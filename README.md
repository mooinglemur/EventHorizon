# EventHorizon

A Discord bot that binds **forum threads** to running **Archipelago** multiworld rooms and lets
privileged users drive each room's **admin interface** from Discord. Many syncs and asyncs run at
once — each lives in its own forum thread, and all state is tracked per-thread.

## How it works

There is no Archipelago admin REST API. EventHorizon connects to a room's MultiServer over
WebSocket as a `TextOnly` spectator, authenticates with `!admin login <server_password>`, and then
proxies admin actions (`/release`, `/send`, `/hint`, `/option`, …) as `!admin /...` commands. It can
optionally relay the room's activity feed into the thread — off by default. `/ap feed` filters what's
shown, either via a quick `preset` (`all`, `no-filler`, `progression`, `no-commands`, `no-chat`,
`chat-only`) or composable per-category toggles (`items`, `hints`, `chat`, `joins`, `progress`,
`commands`) plus an `item_level` (`all`/`no_filler`/`progression`). This works for both
archipelago.gg-hosted and self-hosted rooms.

Connections are **lazy**: the bot connects to a room on demand (when a command needs it or you
configure the thread), stays connected while the feed flows, and goes dormant when the server drops
it — reconnecting on the next command. On restart it connects to nothing until a command arrives.

Each thread is bound to a room through one of three sources (highest priority first):

1. **`/ap lobby <room_uuid>`** — an [ap-lobby.ionium.us](https://ap-lobby.ionium.us) room. The bot
   reads the current host/port from the lobby's `GET /api/room/<uuid>` API (structured, survives
   port rotation). The room UUID is stable from signup day, so a thread can be bound days before
   the Archipelago room is generated (it sits `pending` until the room goes live).
2. **`/ap room <url>`** (or auto-detect from the earliest privileged-role post) — an
   `archipelago.gg/room/<key>` link. The stable key is scraped for the current host/port.
3. **`/ap bind <host:port>`** — manual coordinates for self-hosted rooms or as an override.

Two more per-thread settings complete a binding:

- **`/ap slot`** — the Archipelago **slot (player) name** the bot connects as. This is required:
  Archipelago has no anonymous spectator, so the bot must join on a real slot that exists in the
  room (multiple clients may share a slot, so it rides alongside the real player). The prompt is a
  modal pre-filled with a suggested slot for lobby-bound rooms, which you confirm or edit.
- **`/ap password`** — the room's passwords, entered in a **private modal** (a popup only the
  submitter sees) so secrets never appear in the channel. Archipelago has two independent settings
  (host.yaml `server_options`): the **admin password** (`server_password`, for `!admin login`) and
  the **connect password** (`password`, only if the room requires one to join). The modal takes
  both; a blank field leaves that one unchanged. Stored encrypted (Fernet).

A thread stays `pending` until it has both a slot name and (if the room needs one) a password.

## Discord application setup (intents & permissions)

**OAuth2 scopes** (invite the bot with both): `bot` and `applications.commands` (the latter lets the
app register slash commands — global and guild).

**Privileged gateway intents** (Developer Portal → your app → Bot → *Privileged Gateway Intents*):

- **Message Content** — enable this. The bot uses it to read message bodies for auto-detecting an
  `archipelago.gg/room/…` link in a thread's posts. If you never use auto-detect, you can leave it
  off (`/ap room` / `/ap bind` don't need it). It does **not** need history — just current posts.
- **Server Members** — not needed by Phase 1 (`interaction.user` already carries the member's roles,
  and the guild owner id comes with the guild object). It is **enabled on the reference app** ahead of
  a future per-multiworld-role feature that will match lobby-YAML Discord IDs to guild members — but
  the bot code doesn't request it yet (`Intents.default()` omits it; a future change sets
  `intents.members = True`).
- **Presence** — **not** needed.

**Bot permissions** (grant to the bot's role in the forum channels it manages):

| Permission | Why |
|---|---|
| View Channel | See the forum channel and its threads |
| Send Messages in Threads | Post the feed relay and non-ephemeral replies into threads |
| Send Messages | Replies in non-thread channels (most `/ap` replies are ephemeral; included for safety) |
| Read Message History | Auto-detect: scan a thread's earliest posts for a room URL (optional — only with auto-detect) |
| Manage Threads | Edit a thread's name/state (e.g. set the thread title) |
| Manage Channels | Edit the forum **channel's** topic/post-guidelines (broad permission — omit if you only edit thread titles) |
| Manage Messages | Delete users' command messages (optional — wired for, but may go unused) |
| View Audit Log | Read the `bot_add` entry to make **whoever invited the bot** that server's initial admin (falls back to the server owner if absent) |

No permission is needed to pop up **modals** (`/ap password`, `/ap slot`) — that's part of the
interaction flow.

The table above is what EventHorizon actually uses today. The reference instance, however, is
invited with a broader forward-looking set (voice, events, extra thread/moderation perms) so new
features won't need re-authorization — see **Permissive Discord bot permissions** below for the full
breakdown. That set is integer `7729013027368912`:

```
https://discord.com/oauth2/authorize?client_id=<YOUR_APP_ID>&scope=bot+applications.commands&permissions=7729013027368912
```

To invite with only the minimal, currently-used set instead, use `permissions=292057853072`.
Regenerate either via Developer Portal → OAuth2 → URL Generator if you change the set.

*Phase 2 (deferred) will additionally need **Mention Everyone** (to ping a non-mentionable role);
**Create Public Threads** is already included in the permissive set above.*

## Commands

Binding: `/ap lobby`, `/ap room`, `/ap bind`, `/ap slot`, `/ap password`, `/ap feed`, `/ap status`, `/ap close`, `/ap open`, `/ap unbind`.

`/ap close` deactivates a room (disconnect + stop reconnecting) while keeping its binding and config;
`/ap open` reverses it. `/ap unbind` deletes the binding entirely.
Admin: `/ap players`, `/ap release`, `/ap send`, `/ap hint`, `/ap option`, `/ap collect`, `/ap say`.

Access control (admins only, under the `/ap access` subgroup): `/ap access admin_add`,
`/ap access admin_remove`, `/ap access admins` manage this server's bot admins; `/ap access grant`,
`/ap access revoke`, `/ap access roles` manage which roles may use `/ap`; `/ap access channel_add`,
`/ap access channel_remove`, `/ap access channels` control which channels `/ap` works in.

Lobby hashtag watch (admins only, under the `/ap watch` subgroup): `/ap watch add #tag` /
`/ap watch remove #tag` set which ap-lobby hashtags this server tracks; `/ap watch channel #channel`
sets where auto-threads are opened (forum **or** text); `/ap watch ping @role` sets an optional role
to ping on new rooms (omit the role to clear); `/ap watch list` shows the whole config and whether
it's active. Watching activates only once **both** a hashtag and a target channel are set.

Once active, the bot polls the lobby (`GET /api/rooms`, ~once a minute) for open rooms and, per
server, **opens a thread** for each room carrying a watched hashtag (titled from the room name, once)
with a bot-maintained **top-of-thread post** showing the closing time. It **re-edits that post** when
the closing time changes and marks it closed when the room closes or drops the tag. Threads are keyed
to the lobby room UUID (`UNIQUE(guild_id, lobby_room_id)`), so a restart or re-poll never
double-creates. Needs `LOBBY_API_KEY` (the listing endpoint is admin-guarded); tune the cadence with
`AP_LOBBY_POLL_SECONDS` (0 disables). Pinging a role needs **Mention Everyone** (in the permissive
perm set); creating threads needs **Create Public Threads** + **Send Messages in Threads**.

**Channel scoping:** the bot works in **any** kind of thread — forum posts *and* threads inside a
text/announcement channel. By default `/ap` is allowed in any thread. Once an admin adds one or more
channels with `/ap access channel_add #channel` (forum or text), `/ap` is restricted to threads in
those channels (binding and admin commands elsewhere are refused). Removing the last allowed channel
returns to the "any thread" default. (Access-control is nested under `/ap access` to stay within
Discord's 25-subcommand-per-command limit.)

## Bootstrap & permissions

Only `DISCORD_TOKEN` is required to run. Permissions form three tiers:

1. **Super-admins** — *optional*, global, from `AP_SUPER_ADMIN_IDS` (numeric user ids). They may use
   `/ap` in every guild. Set these only if you want cross-guild operators; most installs don't.
2. **Per-guild bot admins** — stored in the database, one list per server. When the bot is added to
   a server, **whoever invited it becomes that server's initial admin automatically** (determined
   from the audit log's bot-add entry, falling back to the server owner if the bot lacks the
   *View Audit Log* permission). Admins manage the server's admins and roles: `/ap access admin_add`,
   `/ap access admin_remove`, `/ap access admins`.
3. **Privileged roles** — per-guild; members may run operational `/ap` commands. Admins manage them
   with `/ap access grant @Role`, `/ap access revoke @Role`, `/ap access roles`.

So a fresh server needs no config: the inviter is the admin and grants roles from there. Removing
the last admin is blocked when there are no super-admins, to avoid locking a server out.

Commands are registered **globally**, so `/ap` works in every guild the bot is invited to — there
is no guild id to configure. The set of active guilds is just wherever the bot has been added
(tracked from the gateway, logged on startup / join / leave). Invite the bot with the *View Audit
Log* permission so it can auto-detect who added it.

## Persistent state

- **Durable state** (thread bindings, per-guild roles/admins) lives in EventHorizon's **own
  PostgreSQL** database (`DATABASE_URL`). It is dedicated to the bot — there is no connection to the
  lobby's database; the bot talks to the lobby only via the lobby API. The bundled compose runs a
  Postgres sidecar with data under `./pgdata`.
- **Encryption key** (`fernet.key`, for stored room passwords) lives in `EVENTHORIZON_DATA_DIR`
  (default `./data`), generated on first run (mode `0600`). Set `FERNET_KEY` in the environment to
  hold it outside that directory instead.

Back up both `./pgdata` and `./data` (or the DB + the key). Schema is created automatically on
startup; additive migrations live in `BindingStore._migrate`.

## Setup (local)

Requires a reachable PostgreSQL. Point `DATABASE_URL` at it (e.g. a local Postgres or the compose
`db` service), then:

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e .
cp .env.example .env   # set DISCORD_TOKEN and DATABASE_URL
python -m eventhorizon # creates tables on first connect; writes fernet.key under ./data
```

## Setup (Docker)

The compose file runs the bot plus its dedicated Postgres sidecar.

```bash
cp docker-compose.yaml.example docker-compose.yaml
cp .env.example .env    # set DISCORD_TOKEN and POSTGRES_PASSWORD
docker compose up -d --build
```

## Tests

```bash
pip install -e ".[dev]"
pytest                 # unit tests run; Postgres integration tests skip without DATABASE_URL
DATABASE_URL=postgresql://eventhorizon:pw@localhost:5432/eventhorizon_test pytest  # full suite
```

Unit tests (crypto, protocol/feed parsing, filters, resolver, config) need nothing external.
Integration tests exercise the real Postgres `BindingStore` and the connection supervisor (against a
fake Archipelago server) and require a **dedicated test database** — the fixtures `TRUNCATE` tables.
`scripts/verify_pg.py` is a standalone (no-pytest) smoke test for the same DB paths.

CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs `ruff` + the full `pytest` suite on
every push and PR, with a Postgres service container providing `DATABASE_URL`.

## Status

Phase 1 (per-thread binding + admin control) is implemented here. Phase 2 (hashtag-driven
auto-thread creation + role ping) is now largely built: the lobby exposes an admin-guarded
`GET /api/rooms` listing (open rooms + hashtags parsed from each room's description; `close_date` as
a Unix timestamp), and the bot polls it (`/ap watch`, `AP_LOBBY_POLL_SECONDS`) to **open, ping, and
lifecycle-maintain** a thread per watched room (see the `/ap watch` notes above). Still to come: the
graceful-degradation connection flow (auto-binding the room's slot so the bot participates without a
privileged user) and organizer-level permissions over a room's binding.

## Permissive Discord bot permissions

These are the permissions that EventHorizon may end up using as it gets developed, so the reference instance of the bot has been created with this set of permissions.

Integer: **7729013027368912**
General Permissions:
- View Audit Log
- Manage Roles
- Manage Channels
- View Channels
- Manage Events
- Create Events
- Moderate Members
Text Permissions:
- Send Messages
- Create Public Threads
- Create Private Threads
- Send Messages in Threads
- Manage Messages
- Pin Messages
- Manage Threads
- Embed Links
- Attach Files
- Read Message History
- Use External Emojis
- Use External Stickers
- Add Reactions
- Create Polls
- Bypass Slowmode
- Send Voice Messages
Voice Permissions:
- Connect
- Speak
- Video
- Mute Members
- Deafen Members
- Move Members
- Use Voice Activity
- Priority Speaker
- Request To Speak
- Use Soundboard
- Use External Sounds
- Set Voice Channel Status
