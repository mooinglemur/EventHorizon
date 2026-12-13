# EventHorizon

A Discord bot that binds **forum threads** to running **Archipelago** multiworld rooms and lets
privileged users drive each room's **admin interface** from Discord. Many syncs and asyncs run at
once - each lives in its own forum thread, and all state is tracked per-thread.

## How it works

There is no Archipelago admin REST API. EventHorizon connects to a room's MultiServer over
WebSocket as a `TextOnly` spectator, authenticates with `!admin login <server_password>`, and then
proxies admin actions (`/release`, `/send`, `/hint`, `/option`, …) as `!admin /...` commands. It can
optionally relay the room's activity feed into the thread - off by default. `/ap feed` filters what's
shown, either via a quick `preset` (`all`, `no-commands`, `no-chat`, `chat-only`, `progress-only`)
or composable per-category toggles (`chat`, `joins`, `progress`, `commands`). This works for both
archipelago.gg-hosted and self-hosted rooms.

**Items and hints are never relayed** - unselectable rather than off by default, since both are
reachable through the `other` catch-all that whole-feed presets include. Each has its own reason:

- **items** - one event per check. A busy multiworld emits thousands over a run, well past Discord's
  rate limits and unreadable in a thread even if they fit.
- **hints** - the server sends hint messages only to the slots a hint *concerns*, so a spectator
  sees whichever slice happens to belong to the slot it rides on. Seeing them all would mean
  subscribing to `_read_hints_<team>_<slot>` for every slot, re-subscribing on every connect (the
  server holds those registrations weakly, per connection) and de-duplicating whole-list snapshots.
  An arbitrary partial subset is worse than none, so the bot relays neither.

**Names, not numbers.** A room's messages identify players, items and locations by id, so a raw
relay reads `1 said …` or `3 → 7: 60022`. The bot resolves those: slots come from the `Connected`
handshake (preferring a player's **alias**), and item/location tables come from the server's
**data package**, cached by `(game, checksum)` - a content address, so a cache hit is always current.
One store is shared by every room and persisted under the data dir, so a game's tables are fetched
once for the whole bot and survive restarts. Anything unresolvable keeps its number rather than
costing the line. With items and hints dropped, the slot names carry chat/joins/progress, and the
item and location tables are what make `!admin` output (`/send`, `/hint`, `/release`) readable.

Connections are **lazy**: the bot connects to a room on demand, stays connected while the feed
flows, and goes dormant when the server drops it. **Both edges are announced in the thread**, so a
room going quiet is visible rather than silent.

What makes it (re)connect:

- a **binding change** - a rebind (`/ap lobby`/`/ap room`/`/ap bind`), or a new archipelago.gg URL
  appearing on the lobby room, which is where an auto-thread's host and port come from;
- any **`/ap` command that talks to the room**, which brings a dormant thread up first;
- **`/ap connect`** - no arguments, and deliberately open to **anyone in the thread** rather than
  just privileged roles. It's a low-stakes "please retry" signal: it can only ask the bot to do what
  the next privileged command would make it do anyway, and it can't change a binding or touch the
  room.

What does not: **the disconnect itself** (no auto-reconnect, no retry storms), and **restarting the
bot** - it connects to nothing until asked. A binding that changed while the bot was down still
comes up, but via the first rule: the watcher notices the new URL on its first poll.

Each thread is bound to a room through one of three sources (highest priority first):

1. **`/ap lobby <room_uuid>`** - an [ap-lobby.ionium.us](https://ap-lobby.ionium.us) room. The room
   UUID is stable from signup day, so a thread can be bound days before the Archipelago room is
   generated (it sits `pending` until then). Coordinates come from the lobby's
   `GET /api/room/<uuid>`: its structured `server_info` when there is one, which covers rooms hosted
   on the lobby itself, and otherwise the room's **archipelago.gg URL**, scraped as in (2). The
   lobby doesn't talk to archipelago.gg's webhost, so for an archipelago.gg room that URL - set by
   the organizer, and found either on the binding or on the room endpoint - is the only route to a
   host and port.
2. **`/ap room <url>`** (or auto-detect from the earliest privileged-role post) - an
   `archipelago.gg/room/<key>` link, with or without the `https://` (a link pasted the way a
   browser shows it works). The stable key is scraped for the current host/port.
3. **`/ap bind <host:port>`** - manual coordinates for self-hosted rooms or as an override.

Two more per-thread settings complete a binding:

- **`/ap slot`** - the Archipelago **slot (player) name** the bot connects as. This is required:
  Archipelago has no anonymous spectator, so the bot must join on a real slot that exists in the
  room (multiple clients may share a slot, so it rides alongside the real player). The prompt is a
  modal pre-filled with a suggested slot for lobby-bound rooms, which you confirm or edit. Changing
  it on a thread that is already connected **rejoins the room** - the slot rides in the `Connect`
  handshake, so unlike the admin password it can't be swapped on an open session.
- **`/ap password`** - the room's passwords, entered in a **private modal** (a popup only the
  submitter sees) so secrets never appear in the channel. Archipelago has two independent settings
  (host.yaml `server_options`): the **admin password** (`server_password`, for `!admin login`) and
  the **connect password** (`password`, only if the room requires one to join). The modal takes
  both; a blank field leaves that one unchanged. Stored encrypted (Fernet).

**The admin password is optional.** Joining the room is what makes the feed relay work, and a room
is worth following even when nobody has the admin password - so the bot connects anyway, says so in
the thread, and refuses only the `!admin` commands, with the reason. `/ap status` shows the same
thing. A **connect** password, by contrast, is required whenever the room asks for one: without it
there's no joining at all.

Setting the admin password later **upgrades the live session in place** - `!admin login` is only a
chat line, so the bot logs in on the connection it already has. The feed never stops, nobody sees a
reconnect, and the thread just gets a 🔑 note that admin commands now work. A password the room
rejects costs nothing either: it stays in the room, still relaying.

A thread stays `pending` until it has a slot name and (if the room requires one) a connect password.

**Nothing connects until a thread is set up explicitly.** The slot is never guessed - the modal only
*suggests* one (a YAML owned by the person running the command, else the room creator's, else the
first submission), and someone has to confirm it. Until then the bot doesn't keep trying: an
unconfigured thread stops after one attempt rather than retrying every minute for the life of the
room, which matters because the watcher opens threads on its own and most of them may never be
configured. The pending **poll** is reserved for the one state the world can leave by itself - a
room that exists but isn't hosted yet. Nothing is lost by stopping, since every action that could
make a thread connectable starts a bring-up itself.

## Discord application setup (intents & permissions)

**OAuth2 scopes** (invite the bot with both): `bot` and `applications.commands` (the latter lets the
app register slash commands - global and guild).

**Privileged gateway intents** (Developer Portal → your app → Bot → *Privileged Gateway Intents*):

- **Message Content** - enable this. The bot uses it to read message bodies for auto-detecting an
  `archipelago.gg/room/…` link in a thread's posts. If you never use auto-detect, you can leave it
  off (`/ap room` / `/ap bind` don't need it). It does **not** need history - just current posts.
- **Server Members** - **enable this.** The bot requests it (`intents.members = True`), and Discord
  refuses the login if it isn't also enabled in the Portal. With it, every new gateway session
  downloads each server's member list, and joins, leaves and member updates keep that list current,
  so the lobby YAML review's membership checks and the room-organizer lookup are answered from the
  cache instead of one REST call each. The cost is that download: startup waits for it, and the
  member lists stay in memory.
- **Presence** - **not** needed.

**Bot permissions** (grant to the bot's role in the forum channels it manages):

| Permission | Why |
|---|---|
| View Channel | See the forum channel and its threads |
| Send Messages in Threads | Post the feed relay and non-ephemeral replies into threads |
| Send Messages | Replies in non-thread channels (most `/ap` replies are ephemeral; included for safety) |
| Read Message History | Auto-detect: scan a thread's earliest posts for a room URL (optional - only with auto-detect) |
| Manage Threads | Edit a thread's name/state (e.g. set the thread title) |
| Manage Channels | Edit the forum **channel's** topic/post-guidelines (broad permission - omit if you only edit thread titles) |
| Manage Messages | Delete users' command messages (optional - wired for, but may go unused) |
| Mention @everyone, @here and All Roles | **Ping a watch rule's role.** Needed only when that role isn't itself marked mentionable - without one or the other the mention renders but notifies nobody |
| View Audit Log | Read the `bot_add` entry to make **whoever invited the bot** that server's initial admin (falls back to the server owner if absent) |

No permission is needed to pop up **modals** (`/ap password`, `/ap slot`) - that's part of the
interaction flow.

The table above is what EventHorizon actually uses today. The reference instance, however, is
invited with a broader forward-looking set (voice, events, extra thread/moderation perms) so new
features won't need re-authorization - see **Permissive Discord bot permissions** below for the full
breakdown. That set is integer `7729013027499984`:

```
https://discord.com/oauth2/authorize?client_id=<YOUR_APP_ID>&scope=bot+applications.commands&permissions=7729013027499984
```

To invite with only the minimal, currently-used set instead, use `permissions=292057984144`.
Regenerate either via Developer Portal → OAuth2 → URL Generator if you change the set.

Both integers include **Mention @everyone, @here and All Roles** (bit `1 << 17`). Earlier revisions
of this file omitted it from both while claiming the permissive set had it, which is worth knowing
because the symptom is quiet: an announcement's role mention *renders* correctly and simply
notifies no one. Already invited with an older link? Either re-invite with the integer above, grant
the bot's role that permission in Server Settings, or tick "Allow anyone to @mention this role" on
the role being pinged - any one of the three is enough.

## Commands

Binding: `/ap lobby`, `/ap room`, `/ap bind`, `/ap slot`, `/ap password`, `/ap feed`, `/ap status`, `/ap connect`, `/ap close`, `/ap open`, `/ap unbind`.

`/ap close` deactivates a room (disconnect + stop reconnecting) while keeping its binding and config;
`/ap open` reverses it. `/ap unbind` deletes the binding entirely. **`/ap connect` is the one command
anyone in the thread may run** - everything else needs a privileged role. It still respects
`/ap close` and the channel allowlist.
Admin: `/ap players`, `/ap release`, `/ap send`, `/ap hint`, `/ap option`, `/ap collect`, `/ap say`.

Access control (admins only, under the `/ap access` subgroup): `/ap access admin_add`,
`/ap access admin_remove`, `/ap access admins` manage this server's bot admins; `/ap access grant`,
`/ap access revoke`, `/ap access roles` manage which roles may use `/ap`; `/ap access channel_add`,
`/ap access channel_remove`, `/ap access channels` control which channels `/ap` works in.

Lobby hashtag watch (admins only, under the `/ap watch` subgroup): **each hashtag is mapped to its
own channel** - `/ap watch add #tag #channel [@role]` watches a hashtag, says where its threads open
(forum **or** text), and optionally which role to ping for it. Several hashtags may point at the same
channel, and each carries its own ping role. `/ap watch remove #tag` drops one; `/ap watch ping #tag
[@role]` changes or clears just that hashtag's ping; `/ap watch announce [#channel]` routes new-room
announcements (and their pings) to one channel; `/ap watch date_prefix on|off` toggles the
thread-name date prefix (below, on by default); `/ap watch list` shows the whole config. Watching is active as soon
as one hashtag is mapped - there is no separate channel step to complete.

The watcher opens threads wherever a rule points, **independently of the `/ap` channel allowlist** -
the two settings answer different questions. But pointing a rule at a channel outside a non-empty
allowlist yields bot-managed threads in which every `/ap` command is refused, so the mismatch is
surfaced in three places: `/ap watch add` warns when you create one, `/ap access channel_remove`
warns about the rules a removal strands, and `/ap watch list` marks each stranded rule with a ⚠️.
All three are warnings, never refusals - the rule is still created, the channel still removed.

Forum tag mapping (admins only, under the `/ap tags` subgroup): map a forum channel's **Discord tags**
to words the bot looks for in the lobby room. `/ap tags set #forum <tag> <keywords>` (the tag name
autocompletes from the channel), `/ap tags clear #forum <tag>`, `/ap tags list #forum`. Keywords are
comma-separated, or space-separated when there's no comma (`sync async`, or `weekly sync, sync` for a
multi-word one). A keyword matches case-insensitively on a **word boundary** in the room's **name or
description**, and **the `#` you type decides how strict it is**:

- `medium` matches both `medium` and `#medium` - the hash is optional when you didn't ask for it;
- `#ioniumsync` matches **only** `#ioniumsync`, never the bare word.

Either way the boundary holds, so `sync` never fires on the "sync" inside "async" or `#async`.
Keywords are stored exactly as typed - the `#` is meaningful and the case is yours - though two
spellings of one keyword are deduplicated (`#sync` and `sync` are *not* the same keyword, and both
are kept). Tags are applied when the thread is created (Discord allows at most 5) and kept in step
when the room is edited - **without fighting anyone**. The bot records the tags it applied itself
and only ever touches those: a tag the room newly earns is added, a tag the bot added that is no
longer earned is removed, a tag a human added is left alone, and a tag a human *removed* is never
re-added (the bot already claimed it, so its absence is read as a decision).

Once active, the bot polls the lobby (`GET /api/rooms`, ~once a minute) for open rooms and, per
server, **opens a thread** for each room carrying a watched hashtag, in that hashtag's channel, with a
bot-maintained **top-of-thread post** carrying a link to the lobby room (`LOBBY_API_BASE/room/<uuid>`,
wrapped in `<…>` so Discord doesn't attach a preview embed), its tags, and the closing time. It
**re-edits that post** when the closing time changes and marks it closed when the room closes or drops
the tag. Threads are keyed to the lobby room UUID (`UNIQUE(guild_id, lobby_room_id)`), so a restart or
re-poll never double-creates - and a room matching *two* mapped hashtags still gets one thread, opened
in the alphabetically-first matching hashtag's channel (logged at WARNING so the overlap is visible).
Needs `LOBBY_API_KEY` (the listing endpoint is admin-guarded); tune the cadence with
`AP_LOBBY_POLL_SECONDS` (0 disables). Pinging a role needs **Mention @everyone, @here and All
Roles** unless that role is itself mentionable - lacking both, the mention renders and notifies
nobody; creating threads needs **Create Public Threads** + **Send Messages in Threads**; pinning
the post needs **Pin Messages** (a refused pin is logged, not fatal); keeping forum tags in step
needs **Manage Threads**.

**Announcements.** `/ap watch announce #channel` sets one announcement channel per server (an
announcement/news channel or a plain text channel - both are text channels to Discord); omit the
channel to clear it. When set, each new tracked room gets one compact line there instead of a ping
in its own thread:

```
[2026-08-15] [Room Name](<link to the thread>) closes in 9 days organized by @them - @Role
```

It states the **thread's title**, not the bare room name, so the announcement carries the same
`[YYYY-MM-DD]` prefix the thread does - but the date sits **outside** the masked link deliberately.
Discord does not process backslash escapes inside link text, so an escaped `\[2026-08-15\]` in there
renders its backslashes visibly, and leaving the brackets unescaped risks the `]` closing the link
text early. Outside the link they are plain text and need neither. It says `closes` until the close time passes and
`closed` after - and back to `closes` if the room is reopened, the same as the thread post, since
the wording is re-rendered from the room every poll rather than latched.

The role pinged is the one on the matching hashtag's watch rule. **The ping happens in exactly one
place**: with an announcement channel set the thread post carries no role mention, and without one
the ping stays in the thread as before. If the configured channel has gone missing the bot falls
back to pinging in the thread rather than dropping the notification. The organizer is *mentioned*
but deliberately not notified here - the thread's own post already pings them for the same room.

That announcement is **edited in place** when the title, closing time, or closed-ness changes - never
re-posted, so the channel keeps one line per room and nobody is notified twice (Discord does not
notify on edits). The bot does **not** auto-publish (crosspost) in an announcement/news channel:
publishing is capped at ~10 messages per hour per channel, and editing an already-published message
is rate-limited far more aggressively than editing a normal one - which would make exactly the
name/closing-time upkeep above slow and failure-prone. Publish by hand if a room warrants it. The thread's own role mention is rendered *into* the maintained post rather than
prepended once at creation, so re-editing the post on a room change can't silently drop it.

**The room's creator** (the lobby's `author_id`) is `@`-mentioned in the post and added to the
thread. If they are **not a member of the guild**, the bot opens nothing and pings nobody - it logs
the skip at INFO and defers the room, so a later poll picks it up if they join. (Deferral is
explicit: the watcher only records a room as handled when the handler accepts it, otherwise
`entered` would fire once and never again.)

**The archipelago.gg room** is announced once it exists: the bot posts a short "the room is up"
message in the thread *and* folds the link into the maintained post - one announcement, no second
pinned message. If the URL changes (a regeneration), the old announcement is deleted and re-posted.
The link is read from the lobby's dedicated **Room URL** setting when the API serializes it
(`room_url`), and until then from an `archipelago.gg/room/…` link in the room's description.

Seeing it at all depends on **the lobby closing a room before generation runs**, which would put
the URL beyond the poll's reach. The bot therefore polls with `?closed_within=86400`, so a room
stays in the listing for a **day past its close date** and its URL, a rename, or a regeneration
onto a different URL all arrive as ordinary `updated` events. After that day the room leaves for
good.

Because closed rooms are in the listing, **closure is read from the room's own close date**
(`close_date <= now`) rather than inferred from the room disappearing — absence conflates "closed",
"deleted" and "aged out". Crossing that date emits an `updated` (no field changes at that moment,
only the clock, so the watcher compares the two poll times to spot it), and the post is marked
closed from then on while upkeep continues. The one thing closure does change is that a room which
is *already* closed never gets a **new** thread opened for it — there'd be nothing to join — though
a thread that already exists goes on being maintained.

Every upkeep step compares against stored state and no-ops when nothing changed, including the
maintained post, which is only edited when its rendered content actually differs. That matters
because a closed room is refreshed every poll for a day.

**Untrusted room text.** A lobby room's name and description are written by whoever created the
room, and the bot repeats them into Discord, so both are treated as hostile input:

- The client is constructed with `allowed_mentions=AllowedMentions.none()`, so **nothing the bot
  posts notifies anyone** unless that message opts in explicitly (the role ping, the organizer
  mention). This matters because discord.py's per-message default is the unsafe one: an
  `AllowedMentions` built without `everyone=` leaves it a *truthy* sentinel, which would let an
  `@everyone` in a room name ping the server.
- **Room names are rendered as literal text** wherever they appear in a message - markdown and
  mentions both escaped. Escaping the brackets is what stops `x](https://evil) [y` breaking out of
  the announcement's `[Room Name](<link>)` into a forged link; discord.py's `escape_markdown` only
  matches a *complete* `[x](y)` and leaves bare brackets alone.
- **Descriptions keep their markdown**, including `[label](url)` links - organizers are meant to be
  able to format them - but mentions are escaped there too. A description can therefore link
  anywhere, which is accepted: it's the organizer's own text shown to their own players.
- Relayed Archipelago chat gets the same mention escaping, for the same reason.

Thread *names* are deliberately not escaped: a thread's name is plain text to Discord, so escaping
would just show the backslashes.

**Room descriptions** are appended to the maintained post as a trailing block quote, trimmed to 500
characters with an ellipsis. It goes last because `>>>` quotes everything after it.

**Thread names** track the lobby room's name, and are **kept in step** - if the room is renamed the
thread follows. Renaming works without *Manage Threads* - Discord lets a thread's creator edit its
name, and the bot created it.

Names are prefixed `[YYYY-MM-DD]`. This is **on by default**; `/ap watch date_prefix off` turns it
off per guild. Which date it states is read off the room name where the organizer already put one
there - the first of these steps to yield a real date wins:

1. a date at the **very start** of the room name, as `YYYY-MM-DD`, `YYYY/MM/DD` or `YYYY.MM.DD`,
   optionally in square brackets. That one is the bot's to own: it is **taken out of the thread
   name** (with its brackets and any `-`/`:` after it) and restated as the prefix;
2. the same forms written **further into** the name - used, but left exactly where they are;
3. the same forms with the **leading zeros left off** (`2026-8-9`) - used, left in place;
4. a bare **day/month pair** (`9-8`, `8/9`, `9-8-26`, `9-8-2026`), read day-first or month-first,
   whichever lands nearest the close. `Seed 3-1` reads like a date too, so a pair is only believed
   when it falls **within two days** of the room's close;
5. otherwise the room's own **close date in UTC**.

If the room's closing time is later moved, a prefix that came from step 5 is recomputed so it never
states a date that is no longer true. The room name inside the post body is never rewritten by any
of this - only the thread's name.

The same anti-fighting rule as tags applies: the bot records the name it set and only renames while
the thread still carries it. **Rename a thread by hand and the bot backs off permanently** - it
adopts your name as the current one and stops touching the title, even when the room or its close
date later changes.

**Channel scoping:** the bot works in **any** kind of thread - forum posts *and* threads inside a
text/announcement channel. By default `/ap` is allowed in any thread. Once an admin adds one or more
channels with `/ap access channel_add #channel` (forum or text), `/ap` is restricted to threads in
those channels (binding and admin commands elsewhere are refused). Removing the last allowed channel
returns to the "any thread" default. (Access-control is nested under `/ap access` to stay within
Discord's 25-subcommand-per-command limit.)

## Lobby YAML review: is the uploader in the server?

A lobby room can name a Discord server (`discord_guild_id`), and its review tab then flags YAMLs
whose uploader isn't a member of it. The lobby can't see who is in a server, so the bot answers for
it ([eventhorizon/guild_checks.py](eventhorizon/guild_checks.py)). On the same loop and cadence as
the room poll (`AP_LOBBY_POLL_SECONDS`, needs `LOBBY_API_KEY`), it fetches
`GET /api/guild_checks`, looks each uploader up, and sends the answers to `POST /api/guild_checks`.
A full page is followed by another fetch in the same tick, at most 4 pages. The lobby lists YAMLs
never checked first, then re-lists each one hourly while its room is open or closed less than 7
days. A lobby without the endpoint answers 404, which is logged once and is otherwise harmless.

| answer | when | the review shows |
|---|---|---|
| `member` | in the server, screening passed | nothing |
| `not_member` | Discord says 404 Unknown Member | red "Not in the Discord server" |
| `pending` | a member who hasn't passed Membership Screening | amber "Hasn't passed screening" |
| `bot_not_in_guild` | the bot isn't in that server | a notice: someone has to add the bot |
| `author_not_in_guild` | the room's creator isn't in that server | a notice |

Three rules keep this safe:

- **Bot not in the server** is read from the gateway's guild list and never asked of the API.
  Discord answers 403 there, and 401/403/429 responses count toward the 10,000-per-10-minutes
  invalid-request limit that gets the bot's IP banned by Cloudflare.
- **The room's creator is checked first.** If they aren't in the server, every YAML of the room is
  `author_not_in_guild` and no uploader is looked up. Otherwise anyone could create a room naming
  some server and learn who is in it.
- **A lookup that fails is never reported.** A 5xx, timeout or other error leaves that YAML out of
  the POST, and the lobby lists it again next tick. Reporting it as `not_member` would flag a player
  for Discord's outage.

For this the bot only has to be **in** the server. Inviting it with `permissions=0` is enough:
looking up a member needs no permission bits. Thanks to the Server Members intent, nearly every
check is a cache hit. A miss still gets one REST lookup before anyone is reported `not_member`.

## Bootstrap & permissions

Only `DISCORD_TOKEN` is required to run. Permissions form three tiers:

1. **Super-admins** - *optional*, global, from `AP_SUPER_ADMIN_IDS` (numeric user ids). They may use
   `/ap` in every guild. Set these only if you want cross-guild operators; most installs don't.
2. **Per-guild bot admins** - stored in the database, one list per server. When the bot is added to
   a server, **whoever invited it becomes that server's initial admin automatically** (determined
   from the audit log's bot-add entry, falling back to the server owner if the bot lacks the
   *View Audit Log* permission). Admins manage the server's admins and roles: `/ap access admin_add`,
   `/ap access admin_remove`, `/ap access admins`.
3. **Privileged roles** - per-guild; members may run operational `/ap` commands. Admins manage them
   with `/ap access grant @Role`, `/ap access revoke @Role`, `/ap access roles`.

So a fresh server needs no config: the inviter is the admin and grants roles from there. Removing
the last admin is blocked when there are no super-admins, to avoid locking a server out.

Commands are registered **globally**, so `/ap` works in every guild the bot is invited to - there
is no guild id to configure. The set of active guilds is just wherever the bot has been added
(tracked from the gateway, logged on startup / join / leave). Invite the bot with the *View Audit
Log* permission so it can auto-detect who added it.

## Persistent state

- **Durable state** (thread bindings, per-guild roles/admins) lives in EventHorizon's **own
  PostgreSQL** database (`DATABASE_URL`). It is dedicated to the bot - there is no connection to the
  lobby's database; the bot talks to the lobby only via the lobby API. The bundled compose runs a
  Postgres sidecar with data under `./pgdata`.
- **Encryption key** (`fernet.key`, for stored room passwords) lives in `EVENTHORIZON_DATA_DIR`
  (default `./data`), generated on first run (mode `0600`). Set `FERNET_KEY` in the environment to
  hold it outside that directory instead.
- **Data package cache** (`datapackage/`, under the same data dir) holds each game's item and
  location tables keyed by `(game, checksum)`. Pure cache - safe to delete, and refilled from the
  servers on the next connect; it exists so a restart doesn't refetch tables that never change.

Back up both `./pgdata` and `./data` (or the DB + the key). Schema is created automatically on
startup from `_SCHEMA`. There are **no migrations** while this is pre-deployment: schema changes go
into `_SCHEMA` alone and a fresh database gets them whole. `BindingStore._migrate` is the hook for
the first change made once real data exists (it runs on every connect, after `_SCHEMA`); it is
deliberately empty until then.

## Logging

Logs go to stdout (so `docker compose logs -f eventhorizon` is the whole story) at **INFO** by
default. Set `LOG_LEVEL` (`CRITICAL`/`ERROR`/`WARNING`/`INFO`/`DEBUG`) to change it; an unknown
value fails at startup rather than silently staying at INFO. `DEBUG` also unmutes discord.py's own
gateway chatter, which is verbose.

Every `/ap` invocation is audited on one INFO line - the command, its options, who ran it, and
where:

```
2026-08-02 12:00:00,000 INFO    eventhorizon.cogs.ap: /ap release player=Foo | by moo(1234) guild=55 channel=99
2026-08-02 12:00:00,000 INFO    eventhorizon.cogs.ap: !admin thread=99 line=/release Foo | by moo(1234) guild=55 channel=99
2026-08-02 12:00:01,000 INFO    eventhorizon.cogs.ap: /ap access grant role=Runners(77) | by moo(1234) guild=55 channel=99
2026-08-02 12:00:02,000 INFO    eventhorizon.cogs.ap: /ap status | by nobody(9) guild=55 channel=99 | denied: not privileged
```

Refusals (not privileged, not a bot admin, channel not on the `/ap` allowlist) are logged with a
`denied:` outcome, and the `!admin` line the bot actually sends to the room is logged separately
from the slash command that produced it. The modal-collected commands (`/ap password`, `/ap slot`)
log which fields changed - **never** the password values. Secrets are also redacted when they'd
otherwise ride along in an option (`/ap option name=server_password value=***`) or in free text
(`/ap say /option server_password ***`); the formatting is pure and unit-tested in
[eventhorizon/audit.py](eventhorizon/audit.py).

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
fake Archipelago server) and require a **dedicated test database** - the fixtures `TRUNCATE` tables.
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

Integer: **7729013027499984**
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
- Mention @everyone, @here and All Roles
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
