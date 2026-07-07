# EventHorizon

A Discord bot that binds **forum threads** to running **Archipelago** multiworld rooms and lets
privileged users drive each room's **admin interface** from Discord. Many syncs and asyncs run at
once — each lives in its own forum thread, and all state is tracked per-thread.

## How it works

There is no Archipelago admin REST API. EventHorizon connects to a room's MultiServer over
WebSocket as a `TextOnly` spectator, authenticates with `!admin login <server_password>`, and then
proxies admin actions (`/release`, `/send`, `/hint`, `/option`, …) as `!admin /...` commands,
relaying the room's output back into the thread. This works for both archipelago.gg-hosted and
self-hosted rooms.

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
- **`/ap password`** — the server/admin password, entered in a **private modal** (a popup only the
  submitter sees) so the secret never appears in the channel. Stored encrypted (Fernet).

A thread stays `pending` until it has both a slot name and (if the room needs one) a password.

## Commands

Binding: `/ap lobby`, `/ap room`, `/ap bind`, `/ap slot`, `/ap password`, `/ap status`, `/ap unbind`.
Admin: `/ap players`, `/ap release`, `/ap send`, `/ap hint`, `/ap option`, `/ap collect`, `/ap say`.

Access control (admins only): `/ap admin_add`, `/ap admin_remove`, `/ap admins` manage this
server's bot admins; `/ap grant`, `/ap revoke`, `/ap roles` manage which roles may use `/ap`.

## Bootstrap & permissions

Only `DISCORD_TOKEN` is required to run. Permissions form three tiers:

1. **Super-admins** — *optional*, global, from `AP_SUPER_ADMIN_IDS` (numeric user ids). They may use
   `/ap` in every guild. Set these only if you want cross-guild operators; most installs don't.
2. **Per-guild bot admins** — stored in the database, one list per server. When the bot is added to
   a server, **whoever invited it becomes that server's initial admin automatically** (determined
   from the audit log's bot-add entry, falling back to the server owner if the bot lacks the
   *View Audit Log* permission). Admins manage the server's admins and roles: `/ap admin_add`,
   `/ap admin_remove`, `/ap admins`.
3. **Privileged roles** — per-guild; members may run operational `/ap` commands. Admins manage them
   with `/ap grant @Role`, `/ap revoke @Role`, `/ap roles`.

So a fresh server needs no config: the inviter is the admin and grants roles from there. Removing
the last admin is blocked when there are no super-admins, to avoid locking a server out.

Commands are registered **globally**, so `/ap` works in every guild the bot is invited to — there
is no guild id to configure. The set of active guilds is just wherever the bot has been added
(tracked from the gateway, logged on startup / join / leave). Invite the bot with the *View Audit
Log* permission so it can auto-detect who added it.

## Persistent state

All state lives under a single data directory (`EVENTHORIZON_DATA_DIR`, default `./data`, gitignored):

- `eventhorizon.sqlite3` — the per-thread bindings.
- `fernet.key` — the encryption key for stored passwords, generated on first run (mode `0600`).

There's no config file to edit for state, and nothing to regenerate between restarts — back up the
data directory to preserve bindings and the key. Set `FERNET_KEY` in the environment only if you
want the key held outside the data volume.

## Setup (local)

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e .
cp .env.example .env   # fill in DISCORD_TOKEN (+ roles, lobby key, …)
python -m eventhorizon # creates ./data with the sqlite DB and fernet.key on first run
```

## Setup (Docker)

Persistent state is a single mount at `/data`.

```bash
cp docker-compose.yaml.example docker-compose.yaml
cp .env.example .env    # compose reads this for ${...} substitution
docker compose up -d --build
```

## Status

Phase 1 (per-thread binding + admin control) is implemented here. Phase 2 (hashtag-driven
auto-thread creation + role ping) is deferred and depends on a new privileged lobby API endpoint.
