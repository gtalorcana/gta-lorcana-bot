"""
GTA Lorcana — Discord Bot
=========================
Features:
  - /etb-discount     — opens the ETB discount form (also a button in #etb-discount)
  - /etb-post          — post or refresh the #etb-discount how-to message (admins only)
  - /league-rules-post — post or refresh the #league-rules messages from the Seasons tab (admins only)
  - /help            — list all commands
  - /recheck         — reprocess missed results threads (admins only)
  - /link            — link a Discord member to a Playhub ID, or post a link suggestion (admins only)
  - /assign-roles-from-registry      — assign every rarity role the registry records (admins only)
  - /where-to-play     — manually push the where-to-play post (admins only)
  - /set-champs      — manually refresh and post the Set Champs update (admins only)
  - /seasons         — show the season calendar and each digest's window (admins only)
  - /prereleases     — manually refresh and post the prerelease update (admins only)
  - /ccqs            — manually refresh and post the CCQ update (admins only)
  - /local-qualifiers — manually refresh and post the local qualifier update (admins only)
  - event_digests_daily — refreshes the Set Champs and prerelease digests each morning
  - season_close_daily — posts/refreshes the end-of-season checklist in the mod channel
  - on_member_join / on_member_update — once a member has accepted the rules: Common,
                       restores a returning member's roles, or suggests a link
  - where_to_play_weekly — refreshes #where-to-play every Sunday evening

Requirements:
  pip install discord.py aiohttp python-dotenv requests
              google-api-python-client google-auth-httplib2 google-auth-oauthlib

Environment variables (required — set as Fly.io secrets):
  DISCORD_BOT_TOKEN
  WORKER_URL
  WORKER_SECRET
  GOOGLE_CREDENTIALS_JSON
  GOOGLE_TOKEN_JSON

Environment variables (optional — override via .env for local dev):
  CURRENT_SEASON              default: S11
  RPH_RETRY_ATTEMPTS          default: 2
  RPH_RETRY_DELAY             default: 300 (seconds)
  WHERE_TO_PLAY_POST_HOUR_ET  default: 23 (11PM ET)
"""

import asyncio
import gc
import json
import os
import re
import traceback

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dataclasses import dataclass
from datetime import datetime, timezone, date, timedelta
from typing import Callable

from clients import gs as _gs, rph_api as _rph_api
from results import process_event_data, remove_event_data
from stores import analyse_stores, get_expected_stores_for_date, load_bot_state, save_bot_state, load_season_config, refresh_set_champs, fetch_prereleases, fetch_ccqs, fetch_local_qualifiers, set_bot_state_key, delete_bot_state_key, create_season_sheets, archive_season_data, get_etb_approval, append_etb_approval, lookup_player_standings, get_current_display_names, _is_missing_sheet

from constants import (
    DISCORD_BOT_TOKEN,
    WORKER_URL,
    WORKER_SECRET,
    WEBSITE_SYNC_ENABLED,
    CHANNELS,
    MOD_CHANNEL_ID,
    SEASON_CLOSE_CHANNEL_ID,
    INVITE_CATEGORY_ID,
    STAFF_ROLE_ID,
    ETB_DISCOUNT_CHANNEL_ID,
    LEAGUE_RULES_CHANNEL_ID,
    SET_CHAMPS_CHANNEL_ID,
    PRERELEASE_CHANNEL_ID,
    CCQ_CHANNEL_ID,
    LOCAL_QUALIFIER_CHANNEL_ID,
    DIGEST_HOUR_ET as _DIGEST_HOUR_ET,
    EVENTS_URL_RE,
    RPH_RETRY_DELAY,
    RPH_RETRY_ATTEMPTS,
    ADMIN_USER_IDS,
    BOT_CONTACT_USER_ID,
    INVITE_TEST_CHANNEL_ID,
    WHERE_TO_PLAY_POST_DAY,
    WHERE_TO_PLAY_POST_HOUR_ET,
    COMMON_ROLE_ID,
    LEAGUE_NEWS_ROLE_ID,
    UNCOMMON_ROLE_ID,
    RARE_ROLE_ID,
    LEGENDARY_ROLE_ID,
    SUPER_RARE_ROLE_ID,
    LEAGUE_SPREADSHEET_ID,
    ARCHIVE_SPREADSHEET_ID,
    BOT_DATABASE_SPREADSHEET_ID,
    DISCORD_GUILD_ID,
    SHOPIFY_CLIENT_ID,
    SHOPIFY_STORE_DOMAIN,
)
import season
import invitational as _inv
from util.shopify_api_utils import ShopifyApi as _ShopifyApi
from roles import (
    fuzzy_match_member,
    fuzzy_top_members,
    suggestion_state,
    mark_link_suggestion,
    get_unlinked_players,
    get_player_registry,
    link_player,
    upsert_player_roles,
    batch_upsert_player_roles,
    compact_and_sort_registry,
    _merge_duplicate_rows,
    _similarity,
    compute_earned_roles,
    RARITY_ROLE_IDS,
    RARITY_ROLE_NAMES,
    FUZZY_HIGH_CONFIDENCE,
    FUZZY_LOW_CONFIDENCE,
)

# ── Bot setup ─────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True  # read message text
intents.members = True  # on_member_join event

class GtaLorcanaBot(commands.Bot):
    async def setup_hook(self):
        # Every button routes by custom_id, so clicks on a message posted
        # before a restart still land.
        self.add_dynamic_items(_SeasonCloseButton, _InvitationalButton, _InviteButton,
                               _LinkButton, _LinkPicker, _EtbButton, _EtbApplyButton)
        if os.getenv("SYNC_COMMANDS_ONLY") == "1":
            guild = discord.Object(id=int(DISCORD_GUILD_ID))
            print(f"  SYNC_COMMANDS_ONLY mode — guild_id={DISCORD_GUILD_ID}, commands registered={len(self.tree.get_commands())}")
            # Copy to guild FIRST, then clear globals
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            print(f"✓ Synced {len(synced)} command(s) to guild {DISCORD_GUILD_ID}:")
            for cmd in synced:
                print(f"  /{cmd.name}")
            # Clear global commands after guild sync
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
            await self.close()

bot = GtaLorcanaBot(
    command_prefix="!",
    intents=intents,
)
tree = bot.tree


@tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
):
    """Surface slash-command crashes back to the invoker so it doesn't hang on 'thinking…'."""
    inner = getattr(error, "original", error)
    cmd = interaction.command.name if interaction.command else "?"
    tb = "".join(traceback.format_exception(type(inner), inner, inner.__traceback__))
    print(f"  ✗ /{cmd} crashed:\n{tb}")

    summary = f"❌ `/{cmd}` crashed: `{type(inner).__name__}: {inner}`"
    tb_block = f"```\n{tb[-1500:]}\n```"  # last ~1.5KB so we stay under Discord's 2000-char limit
    body = summary + "\n" + tb_block
    try:
        if interaction.response.is_done():
            await interaction.followup.send(body, ephemeral=True)
        else:
            await interaction.response.send_message(body, ephemeral=True)
    except discord.HTTPException:
        pass  # interaction expired or message too long — log already captured above

# Serializes all sheet writes — prevents concurrent threads from overwriting each other
_sheet_lock = asyncio.Lock()

# Shopify client — initialized in on_ready if credentials are available.
# Price rule ID for ETBGTALORCANA is fetched once at startup and cached here.
_shopify:             _ShopifyApi | None = None
_etb_price_rule_id:  int | None         = None



# ═══════════════════════════════════════════════════════════════
# HELPERS
# ═══════════════════════════════════════════════════════════════

from zoneinfo import ZoneInfo

_TZ_ET = ZoneInfo("America/Toronto")


def _now_et():
    """Current datetime in Eastern Time (DST-aware)."""
    return datetime.now(_TZ_ET)


async def post_to_worker(payload: dict) -> bool:
    """POST a payload to the Cloudflare Worker. Returns True on success."""
    headers = {
        "Content-Type": "application/json",
        "X-Worker-Secret": WORKER_SECRET,
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(WORKER_URL, json=payload, headers=headers) as resp:
                if resp.status == 200:
                    print(f"  ✓ Worker synced OK")
                    return True
                body = await resp.text()
                print(f"  ✗ Worker {resp.status}: {body}")
                return False
    except Exception as e:
        print(f"  ✗ Worker error: {e}")
        return False


def make_embed(
        title: str,
        description: str,
        colour: discord.Colour = discord.Colour.gold()
) -> discord.Embed:
    """Create a consistently branded embed."""
    embed = discord.Embed(title=title, description=description, colour=colour)
    embed.set_footer(text="GTA Lorcana ✦ Greater Toronto Area")
    return embed


def get_channel_by_id(guild: discord.Guild, channel_id: int):
    """Find a channel by ID."""
    return guild.get_channel(channel_id)


def _ch(key: str) -> str:
    """Return '#channel-name' for a CHANNELS key, resolved live from Discord's cache."""
    ch = bot.get_channel(CHANNELS[key])
    return f"#{ch.name}" if ch else f"#{key.replace('_', '-')}"


def _is_admin(interaction: discord.Interaction) -> bool:
    """True if the user is in ADMIN_USER_IDS or has Manage Guild permission."""
    return interaction.user.id in ADMIN_USER_IDS or interaction.user.guild_permissions.manage_guild


def _last_sunday(d: date) -> date:
    """Return the most recent Sunday on or before d — consistent reference date for store analysis."""
    days_since_sunday = (d.weekday() + 1) % 7  # Mon=1 … Sat=6, Sun=0
    return d - timedelta(days=days_since_sunday)


def _fmt(format_str: str) -> str:
    """Shorten format label — strip ' Constructed' suffix to save characters."""
    return format_str.replace(' Constructed', '')


def _grouped_by_day(entries: list) -> str:
    """Format a list of event entries grouped by day with day headers."""
    if not entries:
        return "*None right now*"
    groups = {}
    for e in entries:
        groups.setdefault(e['day'], []).append(e)
    lines = []
    for day, day_entries in groups.items():
        if lines:
            lines.append("")     # a blank line between days
        lines.append(f"__{day}__")
        for e in day_entries:
            city = f" ({e['city']})" if e.get('city') else ''
            time = f" @ {e['time']}" if e.get('time') else ''
            lines.append(f"• **{e['store_name']}**{city}{time} · {_fmt(e['format'])}")
    return "\n".join(lines)


_WTP_CHAR_LIMIT = 1950  # leave headroom below Discord's 2000-char limit (also used by the event digests)


def _build_where_to_play_messages(store_analysis: dict, as_of: date) -> list[str]:
    """
    Build #where-to-play messages from a store analysis result.
    Returns 3 messages normally, or 4 if the semi-regular section is too long
    to fit in one Discord message (split at a day boundary).
    """
    date_str = as_of.strftime('%B %d, %Y').replace(' 0', ' ')

    regular_msg = "\n".join([
        f"📍 **Where to Play — GTA Lorcana** — *Updated {date_str}*",
        "",
        "✅ Regular Events — *ran every week for 2+ weeks*",
        _grouped_by_day(store_analysis['regular']),
    ])

    # Build semi-regular day blocks individually so we can split if needed
    semi_header = "\u200b\n🔄 Semi-Regular Events — *ran at least twice in the last 8 weeks, once in the last 2*"
    semi_entries = store_analysis.get('semi_regular', [])

    if not semi_entries:
        semi_msgs = [semi_header + "\n*None right now*"]
    else:
        groups = {}
        for e in semi_entries:
            groups.setdefault(e['day'], []).append(e)

        day_blocks = []
        for day, day_entries in groups.items():
            lines = [f"__{day}__"]
            for e in day_entries:
                city = f" ({e['city']})" if e.get('city') else ''
                time = f" @ {e['time']}" if e.get('time') else ''
                lines.append(f"• **{e['store_name']}**{city}{time} · {_fmt(e['format'])}")
            day_blocks.append("\n".join(lines))

        # Greedily pack day blocks into message 1; overflow goes to message 2
        # A blank line between days, as in the Regular message
        msg1 = semi_header
        msg2 = ""
        for block in day_blocks:
            candidate = msg1 + ("\n\n" if msg1 != semi_header else "\n") + block
            if len(candidate) <= _WTP_CHAR_LIMIT and not msg2:
                msg1 = candidate
            else:
                msg2 = (msg2 + "\n\n" + block) if msg2 else ("\u200b\n" + block)

        semi_msgs = [msg1, msg2] if msg2 else [msg1]

    info_msg = "\n".join([
        "\u200b",
        "🏪 Don't see your store?",
        "Ask them to run the same event (same day, same time) two weeks in a row and it'll appear here automatically!",
        "*If something looks off, ask in <#1346159732490240020> and we'll fix it.*",
        "",
        "ℹ️ How this works",
        "Ratings are based on historical RPH event data and update every Sunday.",
        "*~ before a time means the start time varies slightly week to week — e.g. ~7:00 PM could mean anywhere from 7:00–7:30 PM. Arrive a few minutes early to be safe.*",
    ])

    return [regular_msg] + semi_msgs + [info_msg]


# ═══════════════════════════════════════════════════════════════
# EVENTS
# ═══════════════════════════════════════════════════════════════

@tasks.loop(minutes=30)
async def keepalive():
    """Periodic heartbeat to confirm the bot is alive and connected."""
    print(f"  ♥ Heartbeat — bot alive, watching {_ch('results_reporting')}")


# ── Where-to-Play tasks ────────────────────────────────

# Stores the message ID of the current #where-to-play post so we can edit it
# in-place each Sunday rather than posting a new one.
_where_to_play_msg_ids: list[int | None] = [None, None, None, None]  # regular, semi-regular (×1-2), info


async def _post_where_to_play(channel, messages: list[str], loop) -> None:
    """Edit existing where-to-play messages in place, post new ones, delete orphans."""
    global _where_to_play_msg_ids
    new_ids = []
    for i, content in enumerate(messages):
        msg_id = _where_to_play_msg_ids[i] if i < len(_where_to_play_msg_ids) else None
        if msg_id:
            try:
                existing = await channel.fetch_message(msg_id)
                await existing.edit(content=content)
                new_ids.append(msg_id)
                continue
            except discord.NotFound:
                pass
        msg = await channel.send(content)
        new_ids.append(msg.id)

    # Delete any previously-tracked messages beyond the new count (e.g. split collapsed)
    for old_id in _where_to_play_msg_ids[len(messages):]:
        if old_id:
            try:
                old_msg = await channel.fetch_message(old_id)
                await old_msg.delete()
            except discord.NotFound:
                pass

    _where_to_play_msg_ids = new_ids + [None] * (4 - len(new_ids))
    def _save_wtp_ids():
        # strict=True: this reads the whole tab and writes it back, so a quietly
        # failed read would save {} over every other key — see set_bot_state_key.
        state = load_bot_state(strict=True)
        state['wtp_msg_ids'] = '|'.join(str(i) for i in new_ids)
        # Remove legacy per-index keys if present
        for i in range(4):
            state.pop(f'wtp_msg_{i}', None)
        save_bot_state(state)
    await loop.run_in_executor(None, _save_wtp_ids)

@tasks.loop(minutes=1)
async def where_to_play_weekly():
    """
    Posts or edits the #where-to-play messages every Sunday at WHERE_TO_PLAY_POST_HOUR_ET (ET).
    Re-runs store analysis so graduations and relegations are reflected automatically.
    Sends three messages: regular events, semi-regular events, and info/footer.
    """
    global _where_to_play_msg_ids

    now_et = _now_et()
    if now_et.weekday() != WHERE_TO_PLAY_POST_DAY or now_et.hour != WHERE_TO_PLAY_POST_HOUR_ET or now_et.minute != 0:
        return

    print(f"  🗺 where_to_play_weekly: refreshing {_ch('where_to_play')}...")

    loop = asyncio.get_running_loop()
    try:
        store_analysis = await loop.run_in_executor(None, analyse_stores, _last_sunday(now_et.date()))
    except Exception as e:
        print(f"  ✗ where_to_play_weekly: failed to fetch store analysis: {e}")
        return

    gc.collect()  # TODO: remove when upgraded to 1GB RAM — analyse_stores holds a full season of RPH events
    messages = _build_where_to_play_messages(store_analysis, now_et.date())

    for guild in bot.guilds:
        wtp_ch = get_channel_by_id(guild, CHANNELS["where_to_play"])
        if not wtp_ch:
            print(f"  ⚠ where_to_play_weekly: {_ch('where_to_play')} not found in {guild.name}")
            continue

        try:
            await _post_where_to_play(wtp_ch, messages, loop)
            print(f"  ✓ {_ch('where_to_play')} updated ({len(messages)} messages)")
        except Exception as e:
            print(f"  ✗ Failed to update {_ch('where_to_play')}: {e}")


# ── Event digests (Set Championships, Prereleases) ──────────────────────────

def _build_event_digest_messages(title: str, empty_text: str, rows: list, as_of: datetime,
                                 note: str = '') -> list[str]:
    """
    Format digest rows (stores._event_digest_rows) into a list of Discord messages —
    one per unique date, preceded by a header message.

    `note` is a standing disclaimer appended to the header. It rides in the header
    message rather than its own, so the message count — and with it the in-place
    edit of an already-posted digest — is unchanged.

    `as_of` is the refresh time in ET (_now_et()), stamped to the minute: the local
    qualifier digest refreshes every half hour, where a bare date says nothing.
    """
    from collections import defaultdict

    header = (
        f"{title}\n"
        f"*Last updated: {as_of.strftime('%b %-d, %Y, %-I:%M %p')} ET*"
    )
    if note:
        header += f"\n\n{note}"

    if not rows:
        return [header + f"\n\n*{empty_text}*"]

    by_date = defaultdict(list)
    for row in rows:
        by_date[row[0]].append(row)

    messages = [header]
    for date_str in sorted(by_date.keys()):
        event_date = date.fromisoformat(date_str)
        # Year only when it differs from today's: the CCQ digest looks six months
        # ahead, where a bare "Saturday, Feb 6" is ambiguous. Same-year dates keep
        # their existing wording, so the live digests are not rewritten for this.
        day_label  = event_date.strftime('%A, %b %-d')
        if event_date.year != as_of.year:
            day_label += f", {event_date.year}"
        day_header = f"─────────────────────\n\n**{day_label}**"
        current    = day_header
        for row in by_date[date_str]:
            store   = row[3]
            city    = row[4]
            time    = row[1]
            cap     = row[5]
            url     = row[8]
            cap_str = f" · Cap {cap}" if cap else ""
            entry   = f"**{store}** ({city})\n{time}{cap_str} · <{url}>"
            # A busy day overflows one message (Hyperia City prerelease Saturday: 20
            # events, ~2,200 chars) — carry it on in a "(cont.)" message instead.
            if len(current) + 2 + len(entry) > _WTP_CHAR_LIMIT:
                messages.append(current)
                current = f"**{day_label} (cont.)**"
            current += "\n\n" + entry
        messages.append(current)

    return messages


# Digest message IDs, keyed by their Bot State key — restored on ready.
_digest_msg_ids: dict[str, list[int]] = {}


@dataclass(frozen=True)
class _DigestSpec:
    """
    One scheduled digest. Adding a digest is a row in _DIGESTS, not another task:
    the two that existed before were near-identical copies, and the season-overlap
    rule they each got slightly differently now lives in one place.
    """
    key:        str                                 # short name, for logs
    label:      str                                 # human label in messages
    state_key:  str                                 # Bot State key holding '<id>|<id>|…'
    channel_id: int
    minute:     int                                 # minute past _DIGEST_HOUR_ET
    fetch:      Callable[[], tuple[int, list]]      # zero-arg: resolves its own window
    title:      Callable[[], str]
    empty_text: str
    active:     Callable[[date], bool]              # is there anything to post today?
    note:       str = ''                            # standing disclaimer under the header
    hours:      tuple[int, ...] = (_DIGEST_HOUR_ET,)    # ET hours it refreshes in, at :minute
    also_minutes: tuple[int, ...] = ()              # further minutes in each of those hours

    def due(self, now_et: datetime) -> bool:
        """True in the minute(s) this digest is scheduled to refresh."""
        return (now_et.hour in self.hours
                and (now_et.minute == self.minute or now_et.minute in self.also_minutes))


def _set_champs_title() -> str:
    return f"🏆 **GTA Lorcana — {season.CURRENT_SEASON} Set Championships**"


def _prerelease_title() -> str:
    row      = season.active_prerelease()
    set_name = f"{row['set_name']} " if row and row.get('set_name') else ""
    return f"🎁 **GTA Lorcana — {set_name}Prereleases**"


def _set_champs_active(today: date) -> bool:
    """
    Set Champs refresh runs from the season start through the Set Champs end.
    It starts at the season start, not the window start, because stores list their
    Set Championships weeks ahead and the channel is a preview as much as a result.
    """
    if not (season.SEASON_START_DATE and season.SET_CHAMPS_END_DATE):
        print("  ⚠ set_champs digest: season dates not configured — skipping")
        return False
    return date.fromisoformat(season.SEASON_START_DATE) <= today <= date.fromisoformat(season.SET_CHAMPS_END_DATE)


def _prerelease_active(today: date) -> bool:
    """Active whenever some season's prerelease window has not yet ended."""
    return season.active_prerelease(today) is not None


def _ccq_title() -> str:
    return "⚔️ **GTA Lorcana — Upcoming CCQs**"


# The CCQ digest is inferred, not sourced: stores.is_ccq_event matches a pinned RPH
# template UUID or "CCQ" in the store's own event name, and either can miss or
# mis-tag an event. There is no official Ravensburger list to link yet — add the URL
# here when one exists.
_CCQ_NOTE = (
    "⚠️ **Unofficial list.** This is built automatically from Ravensburger Play Hub "
    "listings within about 600 km of Toronto: events using the CCQ event template, or "
    "with \"CCQ\" in the name. It can miss a CCQ or include an event that isn't one."
)


def _lq_title() -> str:
    return "🎯 **GTA Lorcana — Upcoming Local Qualifiers**"


# Name-only, like stores._LQ_NAME_RE: an event lands here only if its store called it
# "LQ" or "Local Qualifier". Most Set Championships are not titled that way, so say so
# — otherwise an empty or short list reads as "there are no Set Championships nearby".
_LQ_NOTE = (
    "⚠️ **Unofficial list.** This is built automatically from Ravensburger Play Hub "
    "listings within about 600 km of Toronto, in Canada and the US: events whose name "
    "says \"LQ\" or \"Local Qualifier\". A store that didn't title its event that way "
    "won't appear here."
)


_DIGESTS: tuple[_DigestSpec, ...] = (
    _DigestSpec('set_champs', 'Set Champs', 'set_champs_msg_ids', SET_CHAMPS_CHANNEL_ID, 0,
                refresh_set_champs, _set_champs_title,
                "No Set Championship events found yet.", _set_champs_active),
    _DigestSpec('prerelease', 'Prerelease', 'prerelease_msg_ids', PRERELEASE_CHANNEL_ID, 5,
                fetch_prereleases, _prerelease_title,
                "No prerelease events found yet.", _prerelease_active),
    # No window to be inside: CCQs are a rolling six-month lookahead, so this one is
    # always active and the only digest that needs no season at all.
    _DigestSpec('ccq', 'CCQ', 'ccq_msg_ids', CCQ_CHANNEL_ID, 10,
                fetch_ccqs, _ccq_title,
                "No CCQs announced in the next six months.", lambda today: True,
                note=_CCQ_NOTE),
    # Same seasonless 600km walk as CCQs, so it takes the next minute rather than
    # sharing :10 — the stagger is what keeps two of these walks out of memory at once.
    _DigestSpec('lq', 'Local Qualifier', 'lq_msg_ids', LOCAL_QUALIFIER_CHANNEL_ID, 15,
                fetch_local_qualifiers, _lq_title,
                "No local qualifiers announced in the next six months.", lambda today: True,
                note=_LQ_NOTE,
                # Every half hour through the day rather than once: stores list their
                # local qualifiers in a burst when a set's Set Championships are
                # announced, and a once-a-day list is a day behind exactly then. :15
                # and :45 are clear of every other digest's minute, so two walks still
                # never overlap. Not tighter than this: each run rewrites Bot State.
                hours=tuple(range(_DIGEST_HOUR_ET, 24)), also_minutes=(45,)),
)


async def _post_event_digest(label: str, channel_id: int, state_key: str,
                             messages: list[str], loop) -> None:
    """Post or edit a digest's messages (header + one per day) in its channel."""
    guild = bot.guilds[0] if bot.guilds else None
    if not guild:
        return
    channel = guild.get_channel(channel_id)
    if not channel:
        print(f"  ⚠ {label} channel {channel_id} not found")
        return

    old_ids = _digest_msg_ids.get(state_key, [])
    if not old_ids:
        # Nothing in memory: either this digest has never posted, or the startup
        # restore was skipped because Bot State could not be read. Re-read the key
        # before posting — guessing "never posted" duplicates the whole digest.
        try:
            raw = (await loop.run_in_executor(None, load_bot_state)).get(state_key, '')
            old_ids = [int(x) for x in raw.split('|') if x]
            if old_ids:
                print(f"  ✓ {label}: recovered {len(old_ids)} message ID(s) from Bot State")
        except Exception as e:
            print(f"  ⚠ {label}: could not re-read {state_key} ({e}) — not posting, "
                  f"to avoid duplicating the digest")
            return

    new_ids = []

    for i, content in enumerate(messages):
        msg_id = old_ids[i] if i < len(old_ids) else None
        if msg_id:
            try:
                existing = await channel.fetch_message(msg_id)
                await existing.edit(content=content, suppress=True)
                new_ids.append(msg_id)
                continue
            except discord.NotFound:
                pass
        msg = await channel.send(content, suppress_embeds=True)
        new_ids.append(msg.id)

    # Delete orphaned messages if day count decreased
    for old_id in old_ids[len(messages):]:
        if old_id:
            try:
                old_msg = await channel.fetch_message(old_id)
                await old_msg.delete()
            except discord.NotFound:
                pass

    _digest_msg_ids[state_key] = new_ids
    ids_str = '|'.join(str(i) for i in new_ids)
    await loop.run_in_executor(None, set_bot_state_key, state_key, ids_str)
    print(f"  ✓ {label} Discord updated ({len(messages)} message(s))")


async def _run_digest(spec: _DigestSpec, loop) -> int:
    """
    Fetch a digest's events and post or edit its messages. Returns the event count.
    Shared by the scheduled loop and each manual command, so a hand-run digest and a
    7 AM one cannot drift apart.
    """
    count, rows = await loop.run_in_executor(None, spec.fetch)
    # TODO: remove when upgraded to 1GB RAM — each fetch pulls a window of RPH events
    gc.collect()
    messages = _build_event_digest_messages(spec.title(), spec.empty_text, rows, _now_et(),
                                            spec.note)
    await _post_event_digest(spec.label, spec.channel_id, spec.state_key, messages, loop)
    return count


@tasks.loop(minutes=1)
async def event_digests_daily():
    """
    Refresh one digest per minute from _DIGEST_HOUR_ET, in spec order. A spec may
    list further hours and minutes (_DigestSpec.hours / .also_minutes) to refresh
    more than once a day; see _DigestSpec.due.

    Staggering by a minute each keeps two RPH window fetches from ever being in
    memory at once, which matters on a 256MB machine. It is a property of the
    schedule rather than a comment repeated in every task.
    """
    now_et = _now_et()
    spec = next((d for d in _DIGESTS if d.due(now_et)), None)
    if spec is None or not spec.active(now_et.date()):
        return

    print(f"  🗓 {spec.key}_digest: refreshing for {now_et.date()}...")
    loop = asyncio.get_running_loop()
    try:
        count = await _run_digest(spec, loop)
        print(f"  ✓ {spec.label} refreshed ({count} event(s))")
    except Exception as e:
        print(f"  ✗ {spec.key}_digest failed: {e}")


# ═══════════════════════════════════════════════════════════════
# SEASON CONFIG
# ═══════════════════════════════════════════════════════════════

_calendar_problems: list[str] = []   # from the last successful Seasons tab read


async def _reload_season(loop) -> tuple[dict, list[str]]:
    """
    Reload Bot State and the Seasons calendar, and rebuild season.py from both.
    Returns (bot_state, problems).

    On a read failure the in-memory calendar is left alone rather than cleared:
    every season window, and with it the results pipeline's date checks, hangs off
    one tab read now, so an outage must not look like "no seasons configured".
    """
    try:
        state, calendar, problems = await loop.run_in_executor(None, load_season_config)
    except Exception as e:
        print(f"  ⚠ Could not load season config: {e} — keeping the calendar already in memory")
        return {}, [f"Could not read the Seasons tab or Bot State: {e}"]

    global _calendar_problems
    _calendar_problems = problems
    season.init(state, calendar)
    return state, problems


@bot.event
async def on_ready():
    global _where_to_play_msg_ids
    print(f"✦ GTA Lorcana Bot online as {bot.user}")
    print(f"  Website sync from {_ch('announcements')}: "
          + ("on" if WEBSITE_SYNC_ENABLED else "off (WEBSITE_SYNC_ENABLED)"))
    print(f"  Watching {_ch('results_reporting')} for results processing")

    # Load Bot State: initialise season config and restore persisted message IDs.
    # Retry a transient Sheets error (a 503 on 2026-11-07) before giving up: one
    # failed read here leaves the season at the constants default with no dates,
    # empties every restored message ID (so the next digest or where-to-play post
    # duplicates instead of editing) and forgets open invitationals, all until
    # the next restart.
    loop = asyncio.get_running_loop()
    for delay in (5, 15, 30, 60, 120, None):
        state, problems = await _reload_season(loop)
        read_failed = not state and any(p.startswith("Could not read") for p in problems)
        if not read_failed or delay is None:
            break
        print(f"  ↻ Season config read failed — retrying in {delay}s")
        await asyncio.sleep(delay)
    boot_state = state   # `state` is reused as a label further down

    if read_failed:
        print(f"  ✗ CRITICAL: Could not read Bot State / Seasons tab at boot — season-dependent tasks will not run.")
        mod_ch = bot.get_channel(MOD_CHANNEL_ID)
        if mod_ch:
            await mod_ch.send(
                "⚠️ **Couldn't read Bot State or the Seasons tab at startup** (Google Sheets "
                "error, retried for about 4 minutes). The bot doesn't know the current season "
                "and won't process results or post digests. Restart it once Sheets is back: "
                f"`flyctl machine restart`.\n• {problems[0][:300]}"
            )
        problems = []
    elif season.SEASON_START_DATE is None:
        print(f"  ✗ CRITICAL: Season dates not configured — season-dependent tasks will not run.")
        mod_ch = bot.get_channel(MOD_CHANNEL_ID)
        if mod_ch:
            await mod_ch.send(
                f"⚠️ **Season dates not configured.** The Seasons tab has no usable row for "
                f"`{season.CURRENT_SEASON}`. Add one, then run `/seasons` to re-check."
            )

    # A hand-edited tab with a bad row has to be loud now, not discovered as a
    # digest that silently posts nothing at 7 AM.
    if problems:
        print(f"  ⚠ Seasons tab problems: {len(problems)}")
        mod_ch = bot.get_channel(MOD_CHANNEL_ID)
        if mod_ch:
            await mod_ch.send("⚠️ **Seasons tab problems**\n"
                              + "\n".join(f"• {p}" for p in problems[:10]))

    # Initialise Shopify client and pre-cache token + price rule ID
    global _shopify, _etb_price_rule_id
    shopify_secret = os.getenv('SHOPIFY_CLIENT_SECRET')
    if SHOPIFY_CLIENT_ID and shopify_secret:
        _shopify = _ShopifyApi(SHOPIFY_CLIENT_ID, shopify_secret, SHOPIFY_STORE_DOMAIN)
        try:
            await loop.run_in_executor(None, _shopify.prefetch_token)
            _etb_price_rule_id = await loop.run_in_executor(None, _shopify.get_price_rule_id, _ETB_DISCOUNT_CODE)
            print(f"  ✓ Shopify token cached, price rule ID: {_etb_price_rule_id}")
        except Exception as e:
            print(f"  ⚠ Shopify init failed: {e} — /etb-discount Shopify steps will be skipped")
            _shopify = None
    else:
        print(f"  ⚠ SHOPIFY_CLIENT_ID / SHOPIFY_CLIENT_SECRET not set — /etb-discount Shopify steps stubbed")

    # Restore persisted where-to-play message IDs so edits work after restarts
    try:
        raw = state.get('wtp_msg_ids', '')
        if not raw:
            # Fall back to legacy per-index keys for one-time migration
            raw_ids = [
                int(state[f'wtp_msg_{i}']) if state.get(f'wtp_msg_{i}') else None
                for i in range(4)
            ]
        else:
            raw_ids = [int(x) for x in raw.split('|') if x]
        _where_to_play_msg_ids = raw_ids + [None] * (4 - len(raw_ids))
        print(f"  ✓ Restored where-to-play message IDs: {_where_to_play_msg_ids}")
    except Exception as e:
        print(f"  ⚠ Could not restore where-to-play message IDs: {e}")

    # Restore persisted digest message IDs so the daily refresh edits in place
    for key in (spec.state_key for spec in _DIGESTS):
        try:
            raw = state.get(key, '')
            _digest_msg_ids[key] = [int(x) for x in raw.split('|') if x] if raw else []
            print(f"  ✓ Restored {key}: {_digest_msg_ids[key]}")
        except Exception as e:
            print(f"  ⚠ Could not restore {key}: {e}")

    if not keepalive.is_running():
        keepalive.start()
        print(f"  ♻ Keepalive task started")
    if not where_to_play_weekly.is_running():
        where_to_play_weekly.start()
        print(f"  ♻ Where-to-play weekly task started (fires Sundays at {WHERE_TO_PLAY_POST_HOUR_ET}:00 ET)")
    if not event_digests_daily.is_running():
        event_digests_daily.start()
        today = _now_et().date()
        for spec in _DIGESTS:
            state = "active" if spec.active(today) else "idle"
            hours = (str(spec.hours[0]) if len(spec.hours) == 1
                     else f"{spec.hours[0]}-{spec.hours[-1]}")
            mins  = "/".join(f":{m:02d}" for m in (spec.minute, *spec.also_minutes))
            print(f"  ♻ {spec.label} digest scheduled for {hours}h at {mins} ET ({state})")
    # Open invitationals, so the watch loop picks their deadlines back up.
    for key, raw in (boot_state or {}).items():
        if key.startswith(_INVITE_PREFIX):
            entry = _parse_season_close(raw)
            if entry.get('sent') and not entry.get('closed'):
                _invite_meta[key.removeprefix(_INVITE_PREFIX)] = entry
    if not invitational_watch.is_running():
        invitational_watch.start()
        print(f"  ♻ Invitational watch started (every {_inv.INVITE_LOOP_MINUTES} min; "
              f"open: {', '.join(_invite_meta) or 'none'})")

    if not season_close_daily.is_running():
        season_close_daily.start()
        print(f"  ♻ Season-close checklist scheduled for {_DIGEST_HOUR_ET}:20 ET")
        # Once after startup too, so a season that ended while the bot was down —
        # or before this shipped — gets its checklist now rather than tomorrow.
        # Two minutes out, not in on_ready itself: every task fires its first Sheets
        # reads in the minute after a restart, and the checklist's timed out in that
        # rush on every deploy it was tried in.
        global _season_close_retry_at
        _season_close_retry_at = _now_et() + timedelta(minutes=2)
        _sc_log(f"· season-close: startup pass scheduled for {_season_close_retry_at:%H:%M}")

    # Auto-recheck any unprocessed results threads from the last 3 days.
    # Catches threads that were mid-flight when the bot last crashed or restarted.
    # startup=True enables crash-loop prevention — see _find_and_reprocess_missed_threads.
    after_date = datetime.now(timezone.utc) - timedelta(days=3)
    print(f"  🔄 Startup recheck: scanning threads since {after_date.date()}...")
    for guild in bot.guilds:
        try:
            missed, total = await _find_and_reprocess_missed_threads(guild, after_date, startup=True)
            if missed:
                print(f"  ✓ Startup recheck: reprocessed {missed} missed thread(s) out of {total} scanned")
            else:
                print(f"  ✓ Startup recheck: all {total} thread(s) already processed")
        except Exception as e:
            print(f"  ⚠ Startup recheck failed for {guild.name}: {e}")


@bot.event
async def on_message(message: discord.Message):
    """Auto-sync any message posted in #announcements to the website."""
    if message.author.bot:
        return
    if message.channel.id != CHANNELS["announcements"] or not WEBSITE_SYNC_ENABLED:
        await bot.process_commands(message)
        return
    if not message.content and not message.embeds:
        return

    print(f"  → Announcement from {message.author.display_name}: {message.content[:60]}...")

    payload = {
        "id": str(message.id),
        "content": message.content,
        "timestamp": message.created_at.isoformat(),
        "channel_name": message.channel.name,
        "author": {
            "username": message.author.display_name,
            "bot": False,
        },
        "embeds": [
            {"title": e.title or "", "description": e.description or ""}
            for e in message.embeds
        ],
    }
    await post_to_worker(payload)
    await bot.process_commands(message)



# ═══════════════════════════════════════════════════════════════
# RESULTS REPORTING — Thread Detection
# ═══════════════════════════════════════════════════════════════

# Tracks thread IDs that have already been processed.
# Never cleared — so any duplicate on_thread_create for the same thread is
# always blocked, regardless of which event arrives first.
_seen_threads: set[int] = set()


async def _run_process_event_data(thread: discord.Thread, rph_url: str) -> list[list]:
    """
    Acquire the sheet lock and run process_event_data in a thread executor.
    Returns the full standing_rows written this run.
    Raises on any error — caller is responsible for handling.
    """
    async with _sheet_lock:
        if _sheet_lock._waiters:
            waiter_count = len(_sheet_lock._waiters)
            print(f"  ⏳ Sheet lock acquired for '{thread.name}' ({waiter_count} thread(s) were waiting)")
        loop = asyncio.get_running_loop()
        standing_rows, warnings = await loop.run_in_executor(None, process_event_data, rph_url, thread.id)
        return standing_rows, warnings


async def process_results_reporting_thread(thread: discord.Thread) -> tuple[list[list], list[str]]:
    """
    Validate the thread starter message URL and run the results processing pipeline.
    Returns (standing_rows, warnings).
    Raises ValueError on bad URL, RuntimeError on API/sheet failure.
    """
    # Reporting cutoff — reject threads created after the season's final day,
    # regardless of whether the event itself is valid. Uses the thread's creation
    # time (not "now") so on-time threads can still be retried/reprocessed later.
    if season.is_past_reporting_cutoff(thread.created_at):
        raise ValueError(
            f"Results reporting closed at the end of {season.SEASON_END_DATE}.\n"
            f"This thread was created after that, so it will not be processed."
        )

    starter = await thread.fetch_message(thread.id)
    rph_url = starter.content.strip()

    print(f"  → Validating results thread: '{thread.name}'")

    if not re.fullmatch(EVENTS_URL_RE, rph_url):
        raise ValueError(
            f"Thread content does not match expected URL format.\n"
            f"Expected: {EVENTS_URL_RE}\n"
            f"Got: {rph_url[:100]}"
        )

    print(f"  → URL validated: {rph_url}")
    return await _run_process_event_data(thread, rph_url)


# The bot's own failure embeds in a results thread. Once the thread imports they
# are wrong — they tell the player to fix a post that is fine, or ping admins for
# a problem that's gone — so a success deletes them. Nothing else is touched.
_STALE_RESULT_TITLES = {"⚠️ Validation Error", "❌ Processing Failed", "⏳ Processing Delayed"}


async def _clear_stale_result_errors(thread: discord.Thread) -> None:
    """Delete the bot's earlier failure embeds from a thread that just succeeded.
    Best-effort: a failed delete is logged and never fails the import."""
    deleted = 0
    try:
        async for msg in thread.history(limit=200):
            if (msg.author.id == thread.guild.me.id and msg.embeds
                    and msg.embeds[0].title in _STALE_RESULT_TITLES):
                try:
                    await msg.delete()
                    deleted += 1
                except Exception as e:
                    print(f"  ⚠ Could not delete a stale error in '{thread.name}': {e}")
    except Exception as e:
        print(f"  ⚠ Could not read '{thread.name}' to clear stale errors: {e}")
    if deleted:
        print(f"  🧹 Cleared {deleted} stale error message(s) from '{thread.name}'")


async def run_results_reporting_pipeline(
        thread: discord.Thread,
        starter_msg: discord.Message,
        is_retry: bool = False,
        auto_retry: bool = False,
):
    """
    Shared processing logic for on_thread_create, on_message_edit, and auto-retries.

    - is_retry:   True when triggered by a user edit (changes wording slightly)
    - auto_retry: True when triggered by the bot's internal retry loop (suppresses
                  the initial status message since one already exists in the thread)

    Returns True if processing completed successfully, False otherwise.
    Used by the startup recheck to decide whether to clear the crash-loop guard.
    """
    # Transient status messages sent during this run — deleted in finally.
    # Success/error messages are NOT added here; earlier errors are cleared on
    # success by _clear_stale_result_errors.
    transient_msgs: list[discord.Message] = []
    success = False

    # Clear any previous result reactions, then add the running indicator.
    try:
        await starter_msg.remove_reaction("✅", thread.guild.me)
    except Exception:
        pass
    try:
        await starter_msg.remove_reaction("❌", thread.guild.me)
    except Exception:
        pass
    try:
        await starter_msg.add_reaction("⏳")
    except Exception:
        pass

    if not auto_retry:
        try:
            status_msg = await thread.send(
                embed=make_embed(
                    title="🔄 Retrying..." if is_retry else "🔄 Processing...",
                    description="Reprocessing your results now..." if is_retry else "Your results are being uploaded...",
                    colour=discord.Colour.blurple()
                )
            )
            transient_msgs.append(status_msg)
        except Exception:
            pass

    try:
        standing_rows, warnings = await process_results_reporting_thread(thread)

        # ── Success ───────────────────────────────────────────
        description = "Your results have been successfully processed!"
        if warnings:
            description += "\n\n" + "\n".join(warnings)
        await thread.send(
            embed=make_embed(
                title="✅ Results Processed",
                description=description,
                colour=discord.Colour.green()
            )
        )
        try:
            await starter_msg.add_reaction("✅")
        except Exception:
            pass
        print(f"  ✓ Results processed OK: '{thread.name}'")
        success = True
        await _clear_stale_result_errors(thread)

        # Trigger linking flow for any new Playhub IDs in this event
        try:
            loop = asyncio.get_running_loop()
            new_players = await loop.run_in_executor(None, get_unlinked_players, standing_rows or [])
            if new_players:
                asyncio.create_task(_post_linking_suggestions(
                    thread.guild, new_players, f"From **{thread.name}**"))
        except Exception as link_err:
            print(f"  ⚠ Linking flow failed after results import: {link_err}")

    except ValueError as e:
        # ── Validation error — user needs to fix their URL ────
        await thread.send(
            embed=make_embed(
                title="⚠️ Validation Error",
                description=(
                    f"{'Still could not' if is_retry else 'Could not'} process your results:\n"
                    f"```{e}```\n"
                    f"Please edit your message {'again ' if is_retry else ''}to fix the issue — I'll retry automatically."
                ),
                colour=discord.Colour.yellow()
            )
        )
        try:
            await starter_msg.add_reaction("❌")
        except Exception:
            pass
        print(f"  ⚠ Validation error in '{thread.name}': {e}")

    except Exception as e:
        # ── API / system error — schedule auto-retries ────────
        print(f"  ✗ Error processing '{thread.name}': {e}")
        await _schedule_auto_retry(thread, starter_msg, error=e)

    finally:
        try:
            await starter_msg.remove_reaction("⏳", thread.guild.me)
        except Exception:
            pass
        for msg in transient_msgs:
            try:
                await msg.delete()
            except Exception:
                pass

    return success


async def _schedule_auto_retry(
        thread: discord.Thread,
        starter_msg: discord.Message,
        error: Exception,
        attempt: int = 1,
):
    """
    Automatically retry process_event_data after a delay when RPH is flaky.
    Posts a countdown message, waits RPH_RETRY_DELAY seconds, then retries.
    Up to RPH_RETRY_ATTEMPTS total retries. If all fail, pings the admin.
    """
    if attempt > RPH_RETRY_ATTEMPTS:
        print(f"  ✗ All auto-retries failed for '{thread.name}' — pinging admin")
        await thread.send(
            embed=make_embed(
                title="❌ Processing Failed",
                description=(
                    f"All {RPH_RETRY_ATTEMPTS} automatic retries failed.\n"
                    f"Last error:\n```{error}```\n"
                    f"{' '.join(f'<@{uid}>' for uid in ADMIN_USER_IDS)} Manual intervention required."
                ),
                colour=discord.Colour.red()
            )
        )
        try:
            await starter_msg.add_reaction("❌")
        except Exception:
            pass
        return

    delay_minutes = RPH_RETRY_DELAY // 60
    print(f"  ⏳ Scheduling auto-retry {attempt}/{RPH_RETRY_ATTEMPTS} for '{thread.name}' in {delay_minutes} min...")

    try:
        await thread.send(
            embed=make_embed(
                title="⏳ Processing Delayed",
                description=(
                    f"An error occurred while processing your results:\n```{error}```\n"
                    f"I'll retry automatically in {delay_minutes} minutes. "
                    f"*(Attempt {attempt}/{RPH_RETRY_ATTEMPTS})*"
                ),
                colour=discord.Colour.orange()
            )
        )
    except Exception:
        pass

    await asyncio.sleep(RPH_RETRY_DELAY)

    print(f"  🔄 Auto-retry {attempt}/{RPH_RETRY_ATTEMPTS} for '{thread.name}'...")

    try:
        standing_rows, warnings = await _run_process_event_data(thread, starter_msg.content.strip())

        description = f"Results successfully processed on retry {attempt}/{RPH_RETRY_ATTEMPTS}!"
        if warnings:
            description += "\n\n" + "\n".join(warnings)
        await thread.send(
            embed=make_embed(
                title="✅ Results Processed",
                description=description,
                colour=discord.Colour.green()
            )
        )
        try:
            await starter_msg.add_reaction("✅")
            await starter_msg.remove_reaction("❌", thread.guild.me)
        except Exception:
            pass
        print(f"  ✓ Auto-retry {attempt} succeeded for '{thread.name}'")
        await _clear_stale_result_errors(thread)

        try:
            loop = asyncio.get_running_loop()
            new_players = await loop.run_in_executor(None, get_unlinked_players, standing_rows or [])
            if new_players:
                asyncio.create_task(_post_linking_suggestions(
                    thread.guild, new_players, f"From **{thread.name}**"))
        except Exception as link_err:
            print(f"  ⚠ Linking flow failed after auto-retry: {link_err}")

    except Exception as retry_error:
        print(f"  ✗ Auto-retry {attempt} failed for '{thread.name}': {retry_error}")
        await _schedule_auto_retry(thread, starter_msg, error=retry_error, attempt=attempt + 1)


@bot.event
async def on_thread_create(thread: discord.Thread):
    """Detect new threads in #results-reporting and process them."""
    if not thread.parent or thread.parent.id != CHANNELS["results_reporting"]:
        return

    if thread.id in _seen_threads:
        print(f"  ↩ [on_thread_create] Duplicate ignored for '{thread.name}'")
        return
    _seen_threads.add(thread.id)

    print(f"  🧵 [on_thread_create] New results thread: '{thread.name}'")

    await thread.join()
    await asyncio.sleep(1)  # wait for Discord to register the starter message

    try:
        starter_msg = await thread.fetch_message(thread.id)
    except Exception as e:
        print(f"  ✗ Could not fetch starter message: {e}")
        return

    await run_results_reporting_pipeline(thread, starter_msg, is_retry=False)


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    """Re-process a results thread if the user edits the starter message after a validation error."""
    if not isinstance(after.channel, discord.Thread):
        return
    if not after.channel.parent or after.channel.parent.id != CHANNELS["results_reporting"]:
        return
    if after.id != after.channel.id:
        return
    if after.author.bot:
        return
    if before.content == after.content:
        return  # URL embed preview or reaction update — not a real user edit

    print(f"  ✏️  [on_message_edit] Results thread edited: '{after.channel.name}' — retrying...")

    await run_results_reporting_pipeline(after.channel, after, is_retry=True)


@bot.event
async def on_message_delete(message: discord.Message):
    """Sync announcement deletion to the website."""
    if message.author.bot:
        return
    if message.channel.id != CHANNELS["announcements"] or not WEBSITE_SYNC_ENABLED:
        return

    print(f"  🗑 Announcement deleted by {message.author.display_name}: {message.content[:60]}...")

    payload = {
        "id": str(message.id),
        "action": "delete",
        "channel_name": message.channel.name,
    }
    await post_to_worker(payload)


@bot.event
async def on_thread_delete(thread: discord.Thread):
    """Remove event data from the sheet when a results thread is deleted."""
    if not thread.parent or thread.parent.id != CHANNELS["results_reporting"]:
        return
    if thread.id in _bulk_deleting:
        # A past season's thread removed by the clean-up: its row lives in an
        # archived Events tab, and must not be looked for in the current one.
        _bulk_deleting.discard(thread.id)
        return

    print(f"  🗑 Results thread deleted: '{thread.name}'")

    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, remove_event_data, thread.id)
        print(f"  ✓ Event data removed for thread '{thread.name}'")
    except ValueError as e:
        print(f"  ↩ No event data to remove for thread '{thread.name}': {e}")
    except Exception as e:
        print(f"  ✗ Failed to remove event data for thread '{thread.name}': {e}")


# ═══════════════════════════════════════════════════════════════
# MEMBER JOIN — auto-assign Common role
# ═══════════════════════════════════════════════════════════════

@bot.event
async def on_member_join(member: discord.Member):
    """
    Welcome a new member — unless rules screening is on and they haven't accepted
    yet. Discord counts any role given to a pending member as passing screening,
    so Common (and any restored role) waits for on_member_update.
    """
    if member.bot:
        return
    if member.pending:
        print(f"  ⏸ {member.display_name} joined — waiting for them to accept the rules")
        return
    await _welcome_member(member)


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    """The moment a member accepts the server rules (pending → not pending)."""
    if after.bot or not before.pending or after.pending:
        return
    print(f"  ✓ {after.display_name} accepted the rules")
    await _welcome_member(after)


async def _welcome_member(member: discord.Member) -> None:
    """
    Common and League News for everyone. A returning linked member gets their earned
    roles back; anyone else is checked against the unlinked players, since a player
    skipped for want of a matching member may be exactly who just joined.

    League News is opt-out: @everyone is kept for emergencies, so a member who skipped
    the Onboarding question would otherwise never hear a season start. They untick it
    in Channels & Roles. It's granted only here, so an untick sticks until they rejoin.
    """
    give = [r for r in (member.guild.get_role(i) for i in (COMMON_ROLE_ID, LEAGUE_NEWS_ROLE_ID) if i)
            if r and r not in member.roles]
    if give:
        try:
            await member.add_roles(*give, reason="Accepted the rules")
            print(f"  ✦ Assigned {', '.join(r.name for r in give)} to new member {member.display_name}")
        except discord.HTTPException as e:
            print(f"  ⚠ Failed to assign {', '.join(r.name for r in give)} to {member.display_name}: {e}")

    try:
        if not await _restore_roles_on_rejoin(member):
            await _suggest_for_new_member(member)
    except Exception as e:
        print(f"  ⚠ new-member registry check failed for {member.display_name}: {e}")


# ═══════════════════════════════════════════════════════════════
# PLAYER LINKING — suggestion messages with buttons
# ═══════════════════════════════════════════════════════════════
#
# Each unlinked player gets one mod-channel message: a button per close Discord
# match, a member picker for anyone else, and Skip. The buttons are DynamicItems
# routed by custom_id — lk:<playhub id>:<discord id | skip> and lks:<playhub id>
# — so they keep working across restarts with nothing held in memory, and every
# click re-reads the registry, so a stale message can't undo a link made since.
#
# A player is suggested once, not after every event: registry column F holds the
# open message's ID or the Skip (roles.suggestion_state). A suggestion whose
# message was deleted is posted again, and a member who joins is checked against
# everyone still unlinked — skipped players included, since the right member may
# simply not have been on the server yet.

_link_busy: set[str] = set()   # Playhub IDs with a link click in flight


async def _message_exists(channel, message_id: int) -> bool:
    """False only when Discord says the message is gone; any other error counts as present."""
    try:
        await channel.fetch_message(message_id)
        return True
    except discord.NotFound:
        return False
    except discord.HTTPException:
        return True


def _unlinked_members(guild: discord.Guild, registry: list[dict]) -> list[discord.Member]:
    """Members no registry row links to — the only ones a suggestion offers as a match.
    A second Playhub account can still go to a linked member through the picker."""
    linked = {r['discord_id'] for r in registry if r['discord_id']}
    return [m for m in guild.members if not m.bot and m.id not in linked]


async def _post_linking_suggestions(guild: discord.Guild, new_players: list[tuple[str, str]],
                                    context: str = ""):
    """Post a suggestion for each (playhub_id, display_name) not already suggested or skipped."""
    mod_ch = get_channel_by_id(guild, MOD_CHANNEL_ID) if MOD_CHANNEL_ID else None
    if not mod_ch:
        print("  ⚠ Mod channel not found — skipping linking suggestions")
        return
    loop = asyncio.get_running_loop()
    try:
        registry = await loop.run_in_executor(None, get_player_registry)
    except Exception as e:
        # Nothing is lost: the players come round again at their next event.
        print(f"  ⚠ Linking suggestions skipped — registry read failed: {e}")
        return
    by_pid  = {r['playhub_id']: r for r in registry if r['playhub_id']}
    members = _unlinked_members(guild, registry)

    for playhub_id, display_name in new_players:
        state, msg_id = suggestion_state(by_pid.get(playhub_id))
        if state == 'skipped':
            continue
        if state == 'suggested' and msg_id and await _message_exists(mod_ch, msg_id):
            continue
        await _post_link_suggestion(mod_ch, playhub_id, display_name,
                                    fuzzy_top_members(display_name, members), context)


async def _post_link_suggestion(mod_ch, playhub_id: str, name: str,
                                matches: list[tuple], context: str = "") -> None:
    """Post one player's suggestion and record it in the registry. matches: [(member, score)]."""
    lines = [f"**Playhub:** {name} (ID `{playhub_id}`)"]
    if context:
        lines.append(context)
    if matches:
        lines.append("**Closest Discord matches:** "
                     + " · ".join(f"{m.mention} {score:.0%}" for m, score in matches))
    else:
        lines.append("No close Discord match.")
    lines.append("\nPick a match, choose anyone else from the menu, or Skip.")

    msg = await mod_ch.send(
        embed=make_embed(title="🔗 Unlinked Player", description="\n".join(lines),
                         colour=discord.Colour.yellow() if matches else discord.Colour.orange()),
        view=_link_view(playhub_id, matches),
    )
    loop = asyncio.get_running_loop()
    try:
        async with _sheet_lock:
            await loop.run_in_executor(None, mark_link_suggestion,
                                       playhub_id, name, f"suggested:{msg.id}")
    except Exception as e:
        # The message still works; the player may just be suggested again next event.
        print(f"  ⚠ Link suggestion for {name}: registry write failed: {e}")


def _link_view(playhub_id: str, matches: list[tuple]) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for member, _score in matches:
        view.add_item(_LinkButton(playhub_id, str(member.id),
                                  f"Link {member.display_name}"[:80], discord.ButtonStyle.success))
    view.add_item(_LinkButton(playhub_id, 'skip', "Skip", discord.ButtonStyle.secondary))
    view.add_item(_LinkPicker(playhub_id))
    return view


class _LinkButton(discord.ui.DynamicItem[discord.ui.Button],
                  template=r'lk:(?P<pid>\d+):(?P<target>\d+|skip)'):
    """A one-click link to a suggested member, or Skip. Routed by custom_id."""

    def __init__(self, playhub_id: str, target: str, label: str = "…",
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary):
        super().__init__(discord.ui.Button(label=label, style=style,
                                           custom_id=f"lk:{playhub_id}:{target}"))
        self.playhub_id = playhub_id
        self.target     = target

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction,
                             item: discord.ui.Button, match: re.Match, /):
        return cls(match['pid'], match['target'], item.label, item.style)

    async def callback(self, interaction: discord.Interaction):
        await _link_action(interaction, self.playhub_id,
                           None if self.target == 'skip' else int(self.target))


class _LinkPicker(discord.ui.DynamicItem[discord.ui.UserSelect], template=r'lks:(?P<pid>\d+)'):
    """Member picker, for linking to someone who isn't among the suggested matches."""

    def __init__(self, playhub_id: str):
        super().__init__(discord.ui.UserSelect(placeholder="Link to someone else…",
                                               custom_id=f"lks:{playhub_id}"))
        self.playhub_id = playhub_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction,
                             item: discord.ui.UserSelect, match: re.Match, /):
        return cls(match['pid'])

    async def callback(self, interaction: discord.Interaction):
        await _link_action(interaction, self.playhub_id, self.item.values[0].id)


async def _link_action(interaction: discord.Interaction, playhub_id: str,
                       discord_id: int | None) -> None:
    """A click on a suggestion: link playhub_id to discord_id, or Skip when None."""
    if not _is_admin(interaction):
        await interaction.response.send_message("⚠️ Mods only.", ephemeral=True)
        return
    # Two mods clicking at once must not link the player twice, or to two people.
    if playhub_id in _link_busy:
        await interaction.response.send_message("⏳ Still working on the last click.", ephemeral=True)
        return

    _link_busy.add(playhub_id)
    try:
        await interaction.response.defer()
        try:
            reply = await _apply_link_action(interaction, playhub_id, discord_id)
        except Exception as e:
            print(f"  ✗ link button {playhub_id} failed:\n{traceback.format_exc()}")
            reply = f"❌ Link failed: `{type(e).__name__}: {e}`"
    finally:
        _link_busy.discard(playhub_id)
    if reply:
        await interaction.followup.send(reply, ephemeral=True)


def _suggestion_name(message: discord.Message, playhub_id: str) -> str:
    """The Playhub name shown on a suggestion message — for a row the registry lost."""
    desc = message.embeds[0].description if message.embeds else ""
    m = re.search(r"\*\*Playhub:\*\* (.+) \(ID `", desc or "")
    return m.group(1) if m else f"Playhub {playhub_id}"


async def _close_link_suggestion(interaction: discord.Interaction, name: str,
                                 playhub_id: str, outcome: str,
                                 colour: discord.Colour) -> None:
    """Shrink a handled suggestion to its outcome and drop its buttons."""
    await interaction.message.edit(
        embed=make_embed(title=f"🔗 {name}", description=f"Playhub `{playhub_id}` — {outcome}",
                         colour=colour),
        view=None,
    )


async def _apply_link_action(interaction: discord.Interaction, playhub_id: str,
                             discord_id: int | None) -> str | None:
    """Returns an ephemeral reply for the clicker, or None when the message says it all."""
    loop  = asyncio.get_running_loop()
    guild = interaction.guild
    mod   = interaction.user

    registry = await loop.run_in_executor(None, get_player_registry)
    row  = next((e for e in registry if e['playhub_id'] == playhub_id), None)
    name = (row['playhub_name'] if row else '') or _suggestion_name(interaction.message, playhub_id)

    # Linked since the message went up — by /link, a newer suggestion, or a click.
    if row and row['discord_id']:
        await _close_link_suggestion(interaction, name, playhub_id,
                                     f"already linked to <@{row['discord_id']}>.",
                                     discord.Colour.green())
        return None

    if discord_id is None:
        async with _sheet_lock:
            await loop.run_in_executor(None, mark_link_suggestion, playhub_id, name,
                                       f"skipped:{mod.display_name}")
        await _close_link_suggestion(
            interaction, name, playhub_id,
            f"⏭ skipped by {mod.mention}. Not suggested again unless a matching member joins.",
            discord.Colour.light_grey())
        return None

    member = guild.get_member(discord_id) if guild else None
    if not member:
        return "⚠️ That member isn't in the server any more."
    if member.bot:
        return "⚠️ That's a bot — pick a person."

    async with _sheet_lock:
        role_seasons = await loop.run_in_executor(
            None, link_player, member.id, member.display_name,
            f"button:{mod.display_name}", playhub_id, name,
        )
    added, _failed = await _assign_recorded_roles(guild, member, role_seasons, "link-button")
    roles_str = f"\nRoles assigned: {_fmt_roles(added)}" if added else ""
    await _close_link_suggestion(interaction, name, playhub_id,
                                 f"✅ linked to {member.mention} by {mod.mention}.{roles_str}",
                                 discord.Colour.green())
    return None


async def _restore_roles_on_rejoin(member: discord.Member) -> bool:
    """
    Give a returning member the rarity roles their registry rows record.
    Returns True if they're linked — they need no suggestion then.
    """
    loop = asyncio.get_running_loop()
    registry = await loop.run_in_executor(None, get_player_registry)
    rows = [r for r in registry if r['discord_id'] == member.id]
    if not rows:
        return False

    # Earliest season per role across the member's rows (one per Playhub ID).
    recorded: dict[int, str] = {}
    for r in rows:
        for rid, key in _REGISTRY_ROLE_KEYS:
            if r[key] and (rid not in recorded or _season_num(r[key]) < _season_num(recorded[rid])):
                recorded[rid] = r[key]

    added, failed = await _assign_recorded_roles(member.guild, member, recorded, "rejoin-restore")
    mod_ch = get_channel_by_id(member.guild, MOD_CHANNEL_ID) if MOD_CHANNEL_ID else None
    if mod_ch and (added or failed):
        await mod_ch.send(embed=make_embed(
            title="♻ Roles Restored on Rejoin",
            description=(f"{member.mention}: {_fmt_roles(added) or 'nothing new'}"
                         + (f"\n{len(failed)} role(s) failed — run `/assign-roles-from-registry`."
                            if failed else "")),
            colour=discord.Colour.green(),
        ))
    return True


async def _suggest_for_new_member(member: discord.Member) -> None:
    """Suggest the unlinked player whose Playhub name best matches a member who just joined."""
    loop = asyncio.get_running_loop()
    registry = await loop.run_in_executor(None, get_player_registry)
    best, best_score = None, 0.0
    for r in registry:
        if r['discord_id'] or not r['playhub_id']:
            continue
        _m, score = fuzzy_match_member(r['playhub_name'], [member])
        if score > best_score:
            best, best_score = r, score
    # A high bar: names are short, so nearly every newcomer clears the low one
    # against someone on the whole unlinked list, and every join would post.
    if not best or best_score < FUZZY_HIGH_CONFIDENCE:
        return

    mod_ch = get_channel_by_id(member.guild, MOD_CHANNEL_ID) if MOD_CHANNEL_ID else None
    if not mod_ch:
        return
    # Replace an open suggestion rather than leave two up for the same player.
    _state, old_id = suggestion_state(best)
    if old_id:
        try:
            await (await mod_ch.fetch_message(old_id)).delete()
        except discord.HTTPException:
            pass

    others  = [m for m in _unlinked_members(member.guild, registry) if m.id != member.id]
    matches = [(member, best_score)] + fuzzy_top_members(best['playhub_name'], others, n=2)
    await _post_link_suggestion(mod_ch, best['playhub_id'], best['playhub_name'], matches,
                                f"🆕 {member.mention} just joined the server.")


async def _assign_recorded_roles(guild: discord.Guild,
                                 member: discord.Member | None,
                                 role_seasons: dict[int, str],
                                 reason: str) -> tuple[list, list]:
    """
    Grant `member` every rarity role in role_seasons they don't already hold.

    The single implementation of "make Discord match what the registry records".
    /assign-roles-from-registry calls it for every row; /link, the
    suggestion buttons and a rejoin call it for one member so a freshly linked player gets their
    roles immediately. Recording what a player earned is a separate step — this
    only applies it.

    Purely additive, matching the rule that rarity never downgrades, which makes
    it idempotent and safe to run repeatedly.

    role_seasons: {role_id: season_str}, as returned by link_player().
    Returns (added, failed) — added is [(role_id, season)], failed [(role_id, err)].
    """
    if not guild or not member or not role_seasons:
        return [], []

    rarity_id_set = set(RARITY_ROLE_IDS)
    current = {r.id for r in member.roles if r.id in rarity_id_set}
    added, failed = [], []

    for role_id, season_label in role_seasons.items():
        if role_id in current:
            continue
        role = guild.get_role(role_id)
        if not role:
            print(f"  ⚠ assign-roles: role {role_id} not found in guild")
            continue
        try:
            await member.add_roles(role, reason=reason)
            added.append((role_id, season_label))
        except discord.HTTPException as e:
            print(f"  ⚠ assign-roles: failed {role_id} for {member.display_name}: {e}")
            failed.append((role_id, str(e)))

    return added, failed


def _fmt_roles(pairs: list) -> str:
    """Render [(role_id, season)] as 'Rare (S7), Uncommon (S8)'."""
    return ", ".join(f"**{RARITY_ROLE_NAMES.get(rid, str(rid))}** ({s})" for rid, s in pairs)


# ═══════════════════════════════════════════════════════════════
# SEASON-CLOSE CHECKLIST
# ═══════════════════════════════════════════════════════════════
#
# One mod-channel message per finished season, edited in place, walking the
# end-of-season steps in order: record + assign Rare/Uncommon, record the
# invitational, roll over, archive. Posted the day after the current season's
# end; closed into a one-line summary once every step is done.
#
# A step is ticked by what it produced — the registry, the season pointer, the
# Archive sheet — or by the marker the step writes to Bot State, never by
# remembering which button was pressed. So the slash commands tick it too, and a
# step that got undone un-ticks. The marker is what covers a season whose earners
# all held their roles from an earlier one: earliest-season-wins leaves no trace
# of that season in the registry at all.
#
# State is one Bot State key per season, `season_close:S13`, a JSON object:
#   msg_id, rare_uncommon(+_n), invitational(+_n | 'skipped'), rolled_over,
#   rolled_to, archived, closed — dates as YYYY-MM-DD.
# Buttons are a DynamicItem keyed by custom_id, so they keep working across
# restarts without any in-memory registry of pending prompts.

_SEASON_CLOSE_PREFIX = "season_close:"
_season_close_lock   = asyncio.Lock()   # serialises marker read-modify-writes
_season_close_tick_lock = asyncio.Lock()  # one post/refresh pass at a time
_season_close_busy: set[str] = set()    # seasons with a button action in flight


_season_close_log: list[str] = []      # recent lines, shown by /season-close
_SEASON_CLOSE_RETRY_MINUTES = 10
_season_close_retry_at: datetime | None = None   # set when a post failed


def _sc_log(line: str) -> None:
    """Print a checklist log line and keep it for /season-close, which is how the
    outcome of the startup pass can be seen without the Fly logs."""
    print(f"  {line}")
    _season_close_log.append(f"{_now_et():%b %d %H:%M} {line}")
    del _season_close_log[:-15]


def _season_close_key(season_id: str) -> str:
    return f"{_SEASON_CLOSE_PREFIX}{season_id}"


def _parse_season_close(raw: str) -> dict:
    try:
        entry = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return entry if isinstance(entry, dict) else {}


def _season_close_entry(season_id: str) -> dict:
    """The season's checklist record ({} if none). Raises if Bot State can't be read."""
    return _parse_season_close(load_bot_state(strict=True).get(_season_close_key(season_id), ''))


async def _season_close_mark(season_id: str, **fields) -> bool:
    """
    Merge fields into a season's checklist record. Returns False on failure.

    Logs rather than raises: every caller has already done the real work (recorded,
    rolled over, archived), and a failed marker must not report that as failed.
    """
    season_id = season_id.strip().upper()
    loop = asyncio.get_running_loop()

    def _write():
        # strict=True: read-then-write — see set_bot_state_key
        state = load_bot_state(strict=True)
        key   = _season_close_key(season_id)
        entry = _parse_season_close(state.get(key, ''))
        entry.update(fields)
        state[key] = json.dumps(entry, separators=(',', ':'))
        save_bot_state(state)
        # save_bot_state logs and swallows its own failures, so confirm the write
        # landed — a checklist posted with an unsaved msg_id is posted twice.
        if load_bot_state(strict=True).get(key) != state[key]:
            raise RuntimeError("Bot State write did not persist")

    async with _season_close_lock:
        try:
            await loop.run_in_executor(None, _write)
            return True
        except Exception as e:
            _sc_log(f"✗ season-close: could not save {fields} for {season_id}: {e}")
            return False


def _season_num(season_id: str) -> int | None:
    m = re.fullmatch(r'S(\d+)', (season_id or '').strip())
    return int(m.group(1)) if m else None


def _short_date(iso: str | None) -> str:
    """'2026-10-08' → 'Oct 8'; anything unparseable comes back as-is."""
    if not iso:
        return "—"
    try:
        d = date.fromisoformat(iso)
    except ValueError:
        return iso
    return f"{d:%b} {d.day}"


def _archive_has_season(season_id: str) -> bool:
    """True if the Archive spreadsheet has `<season> Leaderboard`."""
    from googleapiclient.errors import HttpError as _HttpError
    try:
        _gs.get_values(ARCHIVE_SPREADSHEET_ID, f"{season_id} Leaderboard!A1")
        return True
    except _HttpError as e:
        # A missing tab is "Unable to parse range" — a 400, like every other
        # Sheets complaint, so anything that isn't a 400 is a real failure.
        if getattr(e, 'resp', None) is not None and e.resp.status == 400:
            return False
        raise


def _season_close_snapshot(season_id: str) -> dict:
    """
    Everything the checklist reads from the sheets, in one executor call.
    Raises only if Bot State can't be read — without it the checklist cannot
    tell a fresh season from one it already posted, and would post twice.
    """
    snap = {'entry': _season_close_entry(season_id), 'errors': []}
    entry = snap['entry']

    try:
        snap['registry'] = get_player_registry()
    except Exception as e:
        snap['registry'] = None
        snap['errors'].append(f"Player Registry: {e}")

    snap['earners'] = None
    if not entry.get('rare_uncommon'):
        try:
            snap['earners'] = _rare_uncommon_earners(season_id)
        except Exception as e:
            snap['errors'].append(f"{season_id} Leaderboard: {e}")

    snap['invites'] = None
    if entry.get('invites_sent') and not entry.get('invitational'):
        try:
            snap['invites'] = _inv.read_invites(season_id)
        except Exception as e:
            snap['errors'].append(f"{_inv.tab_name(season_id)}: {e}")

    snap['archived_tab'] = None
    if not entry.get('archived'):
        try:
            snap['archived_tab'] = _archive_has_season(season_id)
        except Exception as e:
            snap['errors'].append(f"Archive sheet: {e}")
    return snap


_RARITY_LADDER = ('uncommon', 'rare', 'super_rare', 'legendary')   # low → high
_RARITY_LABEL  = {'uncommon': 'Uncommon', 'rare': 'Rare',
                  'super_rare': 'Super Rare', 'legendary': 'Legendary'}


def _highest(keys: set) -> str:
    """The top rarity among registry keys, or Common for none."""
    return next((_RARITY_LABEL[k] for k in reversed(_RARITY_LADDER) if k in keys), "Common")


def _progression(before: set, new: set) -> str:
    """'Common → Rare', 'Uncommon → Rare (+Uncommon)', or 'Rare (+Uncommon)'."""
    b, a = _highest(before), _highest(before | new)
    extra = sorted((k for k in new if _RARITY_LABEL[k] != a), key=_RARITY_LADDER.index)
    tail  = f" (+{', '.join(_RARITY_LABEL[k] for k in extra)})" if extra else ""
    return f"{b} → {a}{tail}" if a != b else f"{b}{tail}"


def _held_before(reg: dict | None, seq: int) -> set:
    """Registry keys this player already held from a season before `seq`."""
    if not reg:
        return set()
    return {k for k in _RARITY_LADDER if reg[k] and (_season_num(reg[k]) or seq) < seq}


def _season_progression(season_id: str, registry: list[dict], guild: discord.Guild,
                        keys: tuple[str, ...], earners: list[dict] | None = None) -> dict:
    """
    Who moves up a rarity this season, who doesn't, and who isn't on Discord.

    earners given (before recording): reads what each would gain from the
    leaderboard. earners None (after recording): reads it back from the registry,
    where earliest-season-wins means a cell stamped with this season is exactly a
    role first earned in it.

    Returns {'up': [(label, member, missing_keys)], 'unchanged': [names],
             'off': [names with reason], 'missing': n roles a present member lacks}.
    """
    seq      = _season_num(season_id)
    role_for = {key: rid for rid, key in _REGISTRY_ROLE_KEYS}
    by_id    = {r['playhub_id']: r for r in registry if r['playhub_id']}
    by_name  = {r['playhub_name'].lower(): r for r in registry}
    key_for  = {rid: key for rid, key in _REGISTRY_ROLE_KEYS}

    if earners is not None:
        rows = []
        for m in earners:
            reg = (by_id.get(m['id']) if m['id'] else None) or by_name.get(m['name'].lower())
            new = {key_for[r] for r in m['roles']} - _held_before(reg, seq)
            rows.append((m['name'], reg, new))
    else:
        rows = [(r['playhub_name'], r, {k for k in keys if r[k] == season_id})
                for r in registry if any(r[k] == season_id for k in keys)]

    out = {'up': [], 'unchanged': [], 'off': [], 'missing': 0}
    for name, reg, new in rows:
        if not new:
            out['unchanged'].append(name)
            continue
        label  = f"{name}: {_progression(_held_before(reg, seq), new)}"
        member = guild.get_member(reg['discord_id']) if guild and reg and reg['discord_id'] else None
        if not (reg and reg['discord_id']):
            out['off'].append(f"{name} (not linked)")
            continue
        if not member:
            out['off'].append(f"{name} (left the server)")
            continue
        held    = {role.id for role in member.roles}
        missing = {k for k in new if role_for[k] not in held}
        out['missing'] += len(missing)
        out['up'].append((label, member, missing))
    return out


def _progression_lines(prog: dict, pending_only: bool = False, limit: int = 15) -> list[str]:
    """Render _season_progression for the checklist embed."""
    up = [u for u in prog['up'] if u[2]] if pending_only else prog['up']
    lines = []
    if up:
        lines.append(("Still to assign" if pending_only else "⬆️ Moving up") + f" ({len(up)}):")
        for label, member, _missing in up[:limit]:
            lines.append(f"  {member.mention} — {label.split(': ', 1)[1]}")
        if len(up) > limit:
            lines.append(f"  *…and {len(up) - limit} more*")
    if prog['unchanged'] and not pending_only:
        lines.append(f"➖ Already hold theirs ({len(prog['unchanged'])}): {_name_list(prog['unchanged'], 400)}")
    if prog['off']:
        lines.append(f"🔕 Not on Discord ({len(prog['off'])}) — their roles land when linked with "
                     f"`/link`: {_name_list(prog['off'], 400)}")
    return lines


def _name_list(names: list[str], limit: int = 600) -> str:
    out, used = [], 0
    for i, n in enumerate(names):
        if used + len(n) + 2 > limit:
            return ", ".join(out) + f" … +{len(names) - i} more"
        out.append(n)
        used += len(n) + 2
    return ", ".join(out)


class _SeasonCloseButton(discord.ui.DynamicItem[discord.ui.Button],
                         template=r'sc:(?P<season>S\d+):(?P<action>[a-z_]+)'):
    """Every checklist button. Routed by custom_id, so it survives restarts."""

    def __init__(self, season_id: str, action: str, label: str = "…",
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary):
        super().__init__(discord.ui.Button(label=label, style=style,
                                           custom_id=f"sc:{season_id}:{action}"))
        self.season_id = season_id
        self.action    = action

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction,
                             item: discord.ui.Button, match: re.Match, /):
        return cls(match['season'], match['action'], item.label, item.style)

    async def callback(self, interaction: discord.Interaction):
        await _season_close_action(interaction, self.season_id, self.action)


class _InvitationalUrlModal(discord.ui.Modal):
    def __init__(self, season_id: str):
        super().__init__(title=f"{season_id} Invitational", timeout=600)
        self.season_id = season_id
        self.url = discord.ui.TextInput(
            label="RPH event URL or ID",
            placeholder="https://tcg.ravensburgerplay.com/events/123456",
            max_length=200,
        )
        self.add_item(self.url)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        reply = await _post_invitational_preview(
            interaction.guild, self.url.value, self.season_id,
        )
        await interaction.followup.send(reply, ephemeral=True)


async def _render_season_close(season_id: str, snap: dict, guild: discord.Guild,
                               loop) -> tuple[discord.Embed, discord.ui.View | None, dict | None]:
    """
    Build the checklist message. Returns (embed, view, closing) — closing is the
    summary fields to store once every step is done, else None.
    """
    entry    = snap['entry']
    registry = snap['registry']
    seq      = _season_num(season_id)
    nxt      = f"S{seq + 1}"
    row      = season.get_season(season_id) or {}
    set_name = f" ({row['set_name']})" if row.get('set_name') else ""
    view     = discord.ui.View(timeout=None)
    lines    = []

    def button(action, label, style=discord.ButtonStyle.secondary):
        view.add_item(_SeasonCloseButton(season_id, action, label, style))

    assign_shown = False
    inv          = entry.get('invitational')
    stamped2     = [r for r in registry or [] if season_id in (r['legendary'], r['super_rare'])]

    # ── 1. Invitational invites ─────────────────────────────────────
    # First, at season end. Everything below is for after the invitational —
    # ordered, not locked: nothing below reads what the invites write.
    if inv == 'skipped':
        lines.append("**1. ✅ Invites** — no invitational this season")
    elif entry.get('invites_sent'):
        lines.append(f"**1. ✅ Invites** — sent {_short_date(entry['invites_sent'])}"
                     + (f": {_invite_tally(snap['invites'])}" if snap.get('invites') else "")
                     + (f" · <#{entry['invites_channel']}>" if entry.get('invites_channel') else ""))
    elif inv or stamped2:
        lines.append("**1. ✅ Invites** — handled outside the bot")
    else:
        lines.append(f"**1. ⏳ Send invites** — previews the top {_inv.INVITE_SIZE} of the final "
                     f"{season_id} leaderboard first; nothing is sent until you confirm.")
        button('send_invites', "Send invites", discord.ButtonStyle.primary)
    lines += ["", "*After the invitational:*"]

    # ── 2. Rare / Uncommon ──────────────────────────────────────────
    stamped1  = [r for r in registry or [] if season_id in (r['rare'], r['uncommon'])]
    recorded1 = bool(entry.get('rare_uncommon') or stamped1)
    n1        = entry.get('rare_uncommon_n', len(stamped1))
    prog1     = (_season_progression(season_id, registry, guild, ('rare', 'uncommon'))
                 if registry is not None and recorded1 else None)
    missing1  = prog1['missing'] if prog1 else 0
    done1     = recorded1 and missing1 == 0

    if recorded1:
        when  = f" {_short_date(entry['rare_uncommon'])}" if entry.get('rare_uncommon') else ""
        moved = len(prog1['up']) + len(prog1['off']) if prog1 else len(stamped1)
        tally = f"{moved} moved up, {max(n1 - moved, 0)} unchanged"
        if done1:
            lines.append(f"**2. ✅ Rare / Uncommon** — recorded{when}: {tally}, roles on Discord")
            if prog1:
                lines += _progression_lines(prog1)
        else:
            lines.append(f"**2. ⚠️ Rare / Uncommon** — recorded{when}: {tally}; "
                         f"**{missing1}** role(s) still to assign")
            lines += _progression_lines(prog1, pending_only=True)
            button('assign', "Assign roles", discord.ButtonStyle.success)
            assign_shown = True
    else:
        earners = snap['earners']
        if earners is None or registry is None:
            what = f"the `{season_id} Leaderboard`" if earners is None else "the Player Registry"
            lines.append(f"**2. ⏳ Rare / Uncommon** — ⚠️ couldn't read {what}")
        elif not earners:
            lines.append(f"**2. ⏳ Rare / Uncommon** — nobody earned Rare or Uncommon. "
                         f"Approving marks {season_id} as recorded.")
        else:
            prog = _season_progression(season_id, registry, guild, ('rare', 'uncommon'), earners)
            lines.append(f"**2. ⏳ Rare / Uncommon** — {len(earners)} player(s) earned roles "
                         f"on the final {season_id} leaderboard")
            lines += _progression_lines(prog)
            if not prog['up'] and not prog['off']:
                lines.append(f"Nothing new to stamp — approving marks {season_id} as recorded.")
        if earners is not None and registry is not None:
            button('record', "Record & assign roles", discord.ButtonStyle.success)
    lines.append("")

    # ── 3. Invitational ─────────────────────────────────────────────
    recorded2 = bool(inv or stamped2)
    prog2     = (_season_progression(season_id, registry, guild, ('legendary', 'super_rare'))
                 if registry is not None and recorded2 and inv != 'skipped' else None)
    missing2  = prog2['missing'] if prog2 else 0
    done2     = recorded2 and missing2 == 0

    if inv == 'skipped':
        lines.append("**3. ✅ Invitational** — skipped")
    elif recorded2:
        n2    = entry.get('invitational_n', len(stamped2))
        when  = f" {_short_date(inv)}" if inv else ""
        moved = len(prog2['up']) + len(prog2['off']) if prog2 else len(stamped2)
        tally = f"{moved} moved up, {max(n2 - moved, 0)} unchanged"
        if done2:
            lines.append(f"**3. ✅ Invitational** — recorded{when}: {tally}, roles on Discord")
            if prog2:
                lines += _progression_lines(prog2)
        else:
            lines.append(f"**3. ⚠️ Invitational** — recorded{when}: {tally}; "
                         f"**{missing2}** role(s) still to assign")
            lines += _progression_lines(prog2, pending_only=True)
            if not assign_shown:
                button('assign', "Assign roles", discord.ButtonStyle.success)
    else:
        lines.append(f"**3. ⏳ Invitational** — waiting for the {season_id} invitational. "
                     f"Submit its RPH link once it's finished; it doesn't block the rollover.")
        button('invite', "Submit invitational URL", discord.ButtonStyle.primary)
        button('skip_invite', "No invitational")
    lines.append("")

    # ── 4. Rollover ─────────────────────────────────────────────────
    cur_num = _season_num(season.CURRENT_SEASON)
    rolled  = bool(entry.get('rolled_over')) or (cur_num is not None and cur_num > seq)
    nrow    = season.get_season(nxt) or {}
    nname   = f" ({nrow['set_name']})" if nrow.get('set_name') else ""

    if rolled:
        to   = entry.get('rolled_to') or season.CURRENT_SEASON
        when = f" on {_short_date(entry['rolled_over'])}" if entry.get('rolled_over') else ""
        lines.append(f"**4. ✅ Rolled over to {to}**{when}")
    else:
        def row_lines() -> list[str]:
            """The next season's row, with each unusable date marked blank or ignored.
            A filled-in date the calendar rejected is not blank, and saying so sends
            the admin looking at the wrong cell — so the reason is shown under it."""
            nrow = season.get_season(nxt) or {}
            if not nrow:
                return [f"⚠️ No {nxt} row in the Seasons tab yet."]
            why = [p.split(": ", 1)[1] for p in _calendar_problems if p.startswith(f"{nxt}: ")]

            def d(k):
                if nrow.get(k):
                    return _short_date(nrow[k])
                label = 'set champs' if k.startswith('set_champs') else 'season'
                return ("**ignored** ⚠️" if any(w.startswith(f"{label} ") for w in why)
                        else "**blank** ⚠️")
            return ([f"{nxt} row: season {d('season_start')} → {d('season_end')} · "
                     f"Set Champs {d('set_champs_start')} → {d('set_champs_end')}"]
                    + [f"⚠️ {w[0].upper()}{w[1:]}" for w in why])
        if season.CURRENT_SEASON != season_id:
            lines.append(f"**4. ⚠️ Roll over to {nxt}** — the current season is "
                         f"{season.CURRENT_SEASON}, not {season_id}; nothing to roll over from here.")
        elif not recorded1:
            lines.append(f"**4. 🔒 Roll over to {nxt}{nname}** — needs step 2 first.")
            lines.extend(row_lines())
        else:
            plan, err = await _plan_rollover(loop, nxt)
            if plan:
                r = plan.resolved
                lines.append(f"**4. ⏳ Roll over to {nxt}{nname}** — ready")
                lines.append(f"Pointer: {season_id} → {nxt}")
                lines.append(f"Season: {_short_date(r['season_start'])} → {_short_date(r['season_end'])}"
                             f" · Set Champs: {_short_date(r['set_champs_start'])} → "
                             f"{_short_date(r['set_champs_end'])}")
                lines.append("Creates: " + ", ".join(f"{nxt} {t}" for t in _SEASON_TAB_SUFFIXES))
                lines.extend(plan.warnings)
                button('rollover', f"Roll over to {nxt}", discord.ButtonStyle.danger)
            else:
                lines.append(f"**4. ⏳ Roll over to {nxt}{nname}** — not ready")
                lines.extend(row_lines())   # after _plan_rollover's reload, so it is current
                lines.append("Fix the row in the Seasons tab, then press **Reload**.")
        view.add_item(discord.ui.Button(
            label="Seasons tab", style=discord.ButtonStyle.link,
            url=f"https://docs.google.com/spreadsheets/d/{BOT_DATABASE_SPREADSHEET_ID}/edit"))
        button('reload', "Reload")
    lines.append("")

    # ── 5. Announce the new season ──────────────────────────────────
    # Its own step, not part of the rollover: it pings League News, so it gets a
    # preview and goes out when the admin chooses, not whenever the rollover ran.
    announced = entry.get('announced')
    to_season = entry.get('rolled_to') or season.CURRENT_SEASON
    if announced == 'skipped':
        lines.append(f"**5. ✅ Announce {to_season}** — skipped")
    elif announced:
        link = (f" · https://discord.com/channels/{DISCORD_GUILD_ID}/{CHANNELS['announcements']}/"
                f"{entry['announce_msg']}" if entry.get('announce_msg') else "")
        lines.append(f"**5. ✅ Announced {to_season}** on {_short_date(announced)}{link}")
    elif not rolled:
        lines.append(f"**5. 🔒 Announce {nxt}** — unlocks after the rollover")
    else:
        lines.append(f"**5. ⏳ Announce {to_season}** — posts the season start in "
                     f"{_ch('announcements')} and pings League News. Previews it first.")
        button('announce', f"Announce {to_season}", discord.ButtonStyle.primary)
        button('skip_announce', "Don't announce")
    lines.append("")

    # ── 6. Archive ──────────────────────────────────────────────────
    archived = entry.get('archived') or (_now_et().date().isoformat() if snap['archived_tab'] else None)
    if archived:
        when = f" on {_short_date(entry['archived'])}" if entry.get('archived') else ""
        lines.append(f"**6. ✅ Archived {season_id}**{when}")
    elif not rolled:
        lines.append(f"**6. 🔒 Archive {season_id}** — unlocks after the rollover")
    else:
        lines.append(f"**6. ⏳ Archive {season_id}** — copies the {season_id} tabs to the Archive sheet")
        button('archive', f"Archive {season_id}", discord.ButtonStyle.success)
    lines.append("")

    # ── 7. Old results threads ──────────────────────────────────────
    threads = entry.get('threads_deleted')
    if threads:
        lines.append(f"**7. ✅ Deleted {entry.get('threads_deleted_n', 0)} old results thread(s)** "
                     f"on {_short_date(threads)}")
    elif not archived:
        lines.append("**7. 🔒 Delete old results threads** — unlocks after the archive")
    else:
        lines.append(f"**7. ⏳ Delete old results threads** — every {_ch('results_reporting')} "
                     f"thread from before {season.CURRENT_SEASON} started. Previews the count first.")
        button('delete_threads', "Delete old threads", discord.ButtonStyle.danger)

    if snap['errors']:
        lines += ["", "⚠️ **Couldn't read:** " + "; ".join(snap['errors'])[:500]]

    now = _now_et()
    if done1 and done2 and rolled and announced and archived and threads:
        today = now.date().isoformat()
        inv_s = "skipped" if inv == 'skipped' else str(entry.get('invitational_n', len(stamped2)))
        summary = (f"Rare/Uncommon: {n1} · Invitational: {inv_s} · "
                   f"Rolled to {entry.get('rolled_to') or season.CURRENT_SEASON}"
                   f"{' ' + _short_date(entry['rolled_over']) if entry.get('rolled_over') else ''} · "
                   + ("Not announced · " if announced == 'skipped'
                      else f"Announced {_short_date(announced)} · ") +
                   f"Archived {_short_date(entry.get('archived') or today)} · "
                   f"{entry.get('threads_deleted_n', 0)} threads deleted")
        embed = make_embed(title=f"🏁 {season_id} closed — {_short_date(today)}",
                           description=summary, colour=discord.Colour.green())
        return embed, None, {'closed': today, 'summary': summary}

    header = (f"Ended {_short_date(row.get('season_end'))} · "
              f"refreshed {_short_date(now.date().isoformat())}, "
              f"{now.hour % 12 or 12}:{now:%M %p} ET")
    embed = make_embed(
        title=f"🏁 Season {seq}{set_name} is over",
        description=(header + "\n\n" + "\n".join(lines))[:4000],
        colour=discord.Colour.blurple(),
    )
    return embed, view, None


async def _refresh_season_close(season_id: str, post_if_missing: bool = False) -> None:
    """
    Re-render a season's checklist in place. post_if_missing posts it when there
    is no message yet (or it was deleted). Raises if Bot State can't be read.
    """
    guild  = bot.get_guild(int(DISCORD_GUILD_ID)) or (bot.guilds[0] if bot.guilds else None)
    mod_ch = guild.get_channel(SEASON_CLOSE_CHANNEL_ID) if guild else None
    if not mod_ch:
        _sc_log(f"⚠ season-close: channel {SEASON_CLOSE_CHANNEL_ID} not found")
        return

    loop  = asyncio.get_running_loop()
    snap  = await loop.run_in_executor(None, _season_close_snapshot, season_id)
    entry = snap['entry']
    if entry.get('closed'):
        return
    msg_id = int(entry['msg_id']) if entry.get('msg_id') else None
    if not msg_id and not post_if_missing:
        return

    embed, view, closing = await _render_season_close(season_id, snap, guild, loop)

    msg = None
    if msg_id:
        try:
            msg = await mod_ch.fetch_message(msg_id)
            await msg.edit(embed=embed, view=view)
        except discord.NotFound:
            msg = None
            _sc_log(f"⚠ season-close: {season_id} checklist message {msg_id} is gone — reposting")

    if msg is None:
        msg = await mod_ch.send(embed=embed, view=view)
        if not await _season_close_mark(season_id, msg_id=str(msg.id)):
            # Unsaved, tomorrow's pass would post a second copy — take this one back.
            await msg.delete()
            return
        _sc_log(f"✓ season-close: posted the {season_id} checklist")

    if closing:
        await _season_close_mark(season_id, **closing)
        _sc_log(f"✓ season-close: {season_id} closed")


async def _refresh_season_close_quietly(season_id: str) -> bool:
    """Refresh after a slash command or reaction did a step. Never raises; False on failure."""
    try:
        await _refresh_season_close(season_id)
        return True
    except Exception as e:
        _sc_log(f"⚠ season-close: refresh of {season_id} failed: {type(e).__name__}: {e}")
        return False


async def _refresh_open_season_closes() -> None:
    """Refresh every open checklist — for steps that aren't tied to one season."""
    loop = asyncio.get_running_loop()
    try:
        state = await loop.run_in_executor(None, lambda: load_bot_state(strict=True))
    except Exception as e:
        _sc_log(f"⚠ season-close: could not read Bot State: {e}")
        return
    for key, raw in state.items():
        if key.startswith(_SEASON_CLOSE_PREFIX) and not _parse_season_close(raw).get('closed'):
            await _refresh_season_close_quietly(key.removeprefix(_SEASON_CLOSE_PREFIX))


async def _season_close_tick() -> None:
    """
    Daily pass: refresh open checklists, and post one for the current season once
    its season end has passed. Never raises — it runs inside a tasks.loop.
    """
    global _season_close_retry_at
    async with _season_close_tick_lock:
        loop = asyncio.get_running_loop()
        try:
            state = await loop.run_in_executor(None, lambda: load_bot_state(strict=True))
        except Exception as e:
            # Without Bot State a posted checklist looks unposted — skip, don't duplicate.
            _sc_log(f"⚠ season-close: could not read Bot State ({e}) — skipping")
            return

        seen, failed = set(), False
        for key, raw in state.items():
            if key.startswith(_SEASON_CLOSE_PREFIX):
                entry = _parse_season_close(raw)
                if entry.get('msg_id') and not entry.get('closed'):
                    sid = key.removeprefix(_SEASON_CLOSE_PREFIX)
                    seen.add(sid)
                    failed |= not await _refresh_season_close_quietly(sid)

        cur, end = season.CURRENT_SEASON, season.SEASON_END_DATE
        if cur in seen:
            _sc_log(f"· season-close: refreshed open checklist(s): {', '.join(sorted(seen))}")
        elif not (cur and end):
            _sc_log(f"· season-close: {cur} has no season end in the Seasons tab — nothing to post")
        elif _now_et().date() <= date.fromisoformat(end):
            _sc_log(f"· season-close: {cur} runs to {end} — checklist posts the day after")
        elif _parse_season_close(state.get(_season_close_key(cur), '')).get('closed'):
            _sc_log(f"· season-close: {cur} is already closed")
        else:
            try:
                await _refresh_season_close(cur, post_if_missing=True)
            except Exception as e:
                # Usually a Sheets read timing out in the startup rush. Waiting for
                # tomorrow's pass would leave the season with no checklist all day.
                _season_close_retry_at = _now_et() + timedelta(minutes=_SEASON_CLOSE_RETRY_MINUTES)
                _sc_log(f"⚠ season-close: could not post the {cur} checklist: "
                        f"{type(e).__name__}: {e} — retrying at {_season_close_retry_at:%H:%M}")
                print(traceback.format_exc())
                return
        _season_close_retry_at = (_now_et() + timedelta(minutes=_SEASON_CLOSE_RETRY_MINUTES)
                                  if failed else None)


@tasks.loop(minutes=1)
async def season_close_daily():
    """
    Run _season_close_tick once a day, after the digests have had their minutes —
    and again whenever a failed post scheduled a retry.
    """
    now_et = _now_et()
    retry_due = _season_close_retry_at is not None and now_et >= _season_close_retry_at
    if retry_due or (now_et.hour == _DIGEST_HOUR_ET and now_et.minute == 20):
        await _season_close_tick()


# ── Button actions ──────────────────────────────────────────────────

async def _sc_record(interaction, season_id, loop) -> str:
    result = await _record_rare_and_uncommon(interaction.guild, season_id, loop, SEASON_CLOSE_CHANNEL_ID)
    registry = await loop.run_in_executor(None, get_player_registry)
    assigned, failed, _gone, _unlinked = await _assign_all_from_registry(
        interaction.guild, registry, SEASON_CLOSE_CHANNEL_ID)
    msg = (f"✅ Recorded {result['recorded']} player(s) for {season_id}"
           if result['recorded'] else f"✅ Nobody earned roles in {season_id} — marked as recorded")
    if result['unlinked']:
        msg += f", {len(result['unlinked'])} not yet linked (their roles land on link)"
    msg += f". {len(assigned)} Discord role(s) granted"
    return msg + (f", {len(failed)} failed." if failed else ".")


async def _sc_assign(interaction, season_id, loop) -> str:
    registry = await loop.run_in_executor(None, get_player_registry)
    assigned, failed, gone, _unlinked = await _assign_all_from_registry(
        interaction.guild, registry, SEASON_CLOSE_CHANNEL_ID)
    msg = f"✅ {len(assigned)} Discord role(s) granted"
    if failed:
        msg += f", {len(failed)} failed"
    if gone:
        msg += f", {len(gone)} linked player(s) no longer in the server"
    return msg + "."


async def _sc_skip_invite(interaction, season_id, loop) -> str:
    await _season_close_mark(season_id, invitational='skipped')
    return f"✅ Marked {season_id} as having no invitational."


async def _sc_reload(interaction, season_id, loop) -> str:
    _, problems = await _reload_season(loop)
    return "🔄 Reloaded the Seasons tab." + (
        "\n" + "\n".join(f"• {p}" for p in problems[:5]) if problems else "")


async def _sc_rollover(interaction, season_id, loop) -> str:
    if season.CURRENT_SEASON != season_id:
        return f"⚠️ The current season is {season.CURRENT_SEASON}, not {season_id} — nothing rolled over."
    nxt = f"S{_season_num(season_id) + 1}"
    # Checked again at click time: the preview may be days old.
    plan, err = await _plan_rollover(loop, nxt)
    if not plan:
        return err
    ok, detail = await _outgoing_roles_recorded(loop, season_id)
    if not ok:
        return detail
    try:
        created = await _execute_rollover(loop, plan)
    except RuntimeError as e:
        return str(e)
    # The rollover has happened; a #league-rules failure is reported, never undone.
    try:
        rules = await _refresh_league_rules(interaction.guild, repost=False)
    except Exception as e:
        print(f"  ⚠ season-close {season_id}: #league-rules refresh failed: {e}")
        rules = f"⚠️ **#league-rules still shows {season_id}:** `{e}`"
    r = plan.resolved
    return (f"✅ **Rolled over to {nxt}.** Season {r['season_start']} → {r['season_end']}, "
            f"Set Champs {r['set_champs_start']} → {r['set_champs_end']}.\n"
            f"Tabs created: {', '.join(created) or 'none (all existed)'}\n{rules}"
            + "".join(f"\n\n{w}" for w in plan.warnings))


async def _sc_skip_announce(interaction, season_id, loop) -> str:
    await _season_close_mark(season_id, announced='skipped')
    return "✅ Marked the new season as not announced by the bot."


async def _sc_archive(interaction, season_id, loop) -> str:
    archived = await loop.run_in_executor(None, archive_season_data, season_id)
    if not archived:
        return f"⚠️ Nothing was archived for {season_id} — all tabs were empty or missing."
    await _season_close_mark(season_id, archived=_now_et().date().isoformat())
    return f"✅ Archived {len(archived)} tab(s): {', '.join(archived)}."


_SEASON_CLOSE_ACTIONS = {
    'record':      _sc_record,
    'assign':      _sc_assign,
    'skip_invite': _sc_skip_invite,
    'reload':      _sc_reload,
    'rollover':    _sc_rollover,
    'skip_announce': _sc_skip_announce,
    'archive':     _sc_archive,
}


# ── Step 6: delete past seasons' results threads ─────────────────────
# Once a season is archived, its Events tab holds every reported RPH URL and
# Standings is rebuilt from those, so the forum threads carry nothing the sheets
# don't. "Old" means created before the *current* season started — so this only
# makes sense after the rollover, and it sweeps up any earlier season too.
#
# Deleting a results thread normally fires on_thread_delete, which clears that
# thread's row from the current Events tab (one Sheets read each). Each ID goes
# into _bulk_deleting first so the handler skips it.

_bulk_deleting: set[int] = set()
_thread_cleanup_running = False
_THREAD_CLEANUP_PROGRESS_EVERY = 25


async def _old_results_threads(guild: discord.Guild) -> tuple[list[discord.Thread], date]:
    """
    Results-forum threads created before the current season started, oldest first.
    Pinned posts (the forum's how-to) and any thread the current Events tab still
    references are kept. Raises if the forum or the Events tab can't be read —
    better to delete nothing than to delete without the safety check.
    """
    if not season.SEASON_START_DATE:
        raise RuntimeError(f"{season.CURRENT_SEASON} has no season start in the Seasons tab")
    start  = date.fromisoformat(season.SEASON_START_DATE)
    cutoff = datetime.combine(start, datetime.min.time(), tzinfo=_TZ_ET)

    forum = guild.get_channel(CHANNELS["results_reporting"])
    if forum is None:
        raise RuntimeError(f"can't find {_ch('results_reporting')}")
    threads = {t.id: t for t in forum.threads}
    async for t in forum.archived_threads(limit=None):
        threads.setdefault(t.id, t)

    loop = asyncio.get_running_loop()
    rows = (await loop.run_in_executor(
        None, _gs.get_values, LEAGUE_SPREADSHEET_ID, season.EVENTS_RANGE_NAME)).get('values', [])
    live = {r[1] for r in rows if len(r) > 1 and r[1]}

    # snowflake_time, not created_at: created_at is None for pre-2022 threads.
    old = [t for t in threads.values()
           if discord.utils.snowflake_time(t.id) < cutoff
           and not t.flags.pinned and str(t.id) not in live]
    return sorted(old, key=lambda t: t.id), start


async def _thread_cleanup_preview(interaction: discord.Interaction, season_id: str) -> None:
    """Count what would go and ask to confirm. Nothing is deleted from here."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    if _thread_cleanup_running:
        await interaction.followup.send("⏳ A thread clean-up is already running.", ephemeral=True)
        return
    try:
        old, start = await _old_results_threads(interaction.guild)
    except Exception as e:
        await interaction.followup.send(f"❌ Couldn't list the old threads: `{e}`", ephemeral=True)
        return

    if not old:
        await _season_close_mark(season_id, threads_deleted=_now_et().date().isoformat(),
                                 threads_deleted_n=0)
        await _refresh_season_close_quietly(season_id)
        await interaction.followup.send(
            f"✅ No threads in {_ch('results_reporting')} from before {season.CURRENT_SEASON} "
            f"started ({_short_date(start.isoformat())}). Nothing to delete.", ephemeral=True)
        return

    def day(t):   # spans years, so unlike _short_date it keeps the year
        d = discord.utils.snowflake_time(t.id).astimezone(_TZ_ET)
        return f"{d:%b} {d.day}, {d.year}"
    recent = "\n".join(f"• {t.name[:80]}" for t in old[-5:])
    body = (f"**{len(old)}** thread(s) in {_ch('results_reporting')} were created before "
            f"{season.CURRENT_SEASON} started ({_short_date(start.isoformat())}), "
            f"{day(old[0])} → {day(old[-1])}.\n\n"
            f"Most recent:\n{recent}\n\n"
            f"Their results are already in the archived Events tabs, and deleting them doesn't "
            f"touch any sheet. Pinned posts and anything the {season.CURRENT_SEASON} Events tab "
            f"links to are kept. Thread links in the archived tabs will stop working.\n"
            f"**This can't be undone.**")
    await interaction.followup.send(body[:1990], ephemeral=True,
                                    view=_ThreadCleanupView(interaction.user.id, season_id, old))


class _ThreadCleanupView(discord.ui.View):
    """Delete/Cancel under the preview. In-memory like _InviteSendView: after a
    restart the admin runs the preview again."""

    def __init__(self, admin_id: int, season_id: str, threads: list[discord.Thread]):
        super().__init__(timeout=900)
        self.admin_id, self.season_id, self.threads = admin_id, season_id, threads
        self.delete.label = f"Delete {len(threads)} thread(s)"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.admin_id

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def delete(self, interaction: discord.Interaction, _b: discord.ui.Button):
        global _thread_cleanup_running
        self.stop()
        if _thread_cleanup_running:
            await interaction.response.edit_message(content="⏳ A clean-up is already running.", view=None)
            return
        await interaction.response.edit_message(
            content=f"🗑 Deleting {len(self.threads)} thread(s)…", view=None)
        # Claimed here, not in the task, so a second confirm can't start a second run.
        _thread_cleanup_running = True
        # A task, not an await: hundreds of deletes can outlast the click.
        asyncio.create_task(_delete_old_threads(interaction, self.season_id, self.threads))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _b: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="✖ Nothing deleted.", view=None)


async def _delete_old_threads(interaction: discord.Interaction, season_id: str,
                              threads: list[discord.Thread]) -> None:
    """Delete each thread, reporting progress on the admin's ephemeral reply.
    discord.py waits out rate limits itself; a permission error stops the run,
    since every later delete would fail the same way."""
    global _thread_cleanup_running   # set by the confirm click; cleared here
    deleted, failed, stopped = 0, [], None
    try:
        for i, t in enumerate(threads, 1):
            _bulk_deleting.add(t.id)
            try:
                await t.delete()
                deleted += 1
            except discord.NotFound:
                _bulk_deleting.discard(t.id)
                deleted += 1                      # already gone — the goal either way
            except discord.Forbidden as e:
                _bulk_deleting.discard(t.id)
                stopped = (f"the bot lacks **Manage Threads** in {_ch('results_reporting')} "
                           f"(`{e.text}`)")
                break
            except discord.HTTPException as e:
                _bulk_deleting.discard(t.id)
                failed.append(f"{t.name[:60]}: {e.status}")
            if i % _THREAD_CLEANUP_PROGRESS_EVERY == 0:
                try:
                    await interaction.edit_original_response(
                        content=f"🗑 Deleting… {i}/{len(threads)}")
                except discord.HTTPException:
                    pass                          # token expired after 15 min — keep going
    except Exception as e:
        print(f"  ✗ thread clean-up crashed:\n{traceback.format_exc()}")
        stopped = f"`{type(e).__name__}: {e}`"
    finally:
        _thread_cleanup_running = False

    print(f"  🗑 Thread clean-up: {deleted} deleted, {len(failed)} failed"
          + (f", stopped: {stopped}" if stopped else ""))
    msg = f"✅ Deleted **{deleted}** of {len(threads)} old thread(s) from {_ch('results_reporting')}."
    if failed:
        msg += f"\n⚠️ {len(failed)} failed:\n" + "\n".join(f"• {f}" for f in failed[:10])
    if stopped:
        msg = f"⚠️ Stopped after {deleted} of {len(threads)}: {stopped}. Run it again once fixed."
    elif not failed:
        await _season_close_mark(season_id, threads_deleted=_now_et().date().isoformat(),
                                 threads_deleted_n=deleted)
    await _refresh_season_close_quietly(season_id)

    try:
        await interaction.edit_original_response(content=msg[:1990])
    except discord.HTTPException:
        # Past the 15-minute interaction window — say it where admins will see it.
        ch = interaction.guild.get_channel(SEASON_CLOSE_CHANNEL_ID)
        if ch:
            await ch.send(f"<@{interaction.user.id}> {msg}"[:1990],
                          allowed_mentions=discord.AllowedMentions(users=True))


# ── Step 5: announce the new season ─────────────────────────────────
# One post in #announcements that pings League News — the role every member gets
# with Common and can untick, which carries what @everyone used to. A preview,
# then Send; the `announced` marker is re-read under the lock at send time, so a
# stale preview or a second click can't ping everyone twice.

_season_announce_lock = asyncio.Lock()


def _season_announcement(row: dict) -> str:
    """The season-start post for a Seasons tab row. Raises ValueError without dates."""
    if not row or not row.get('season_start') or not row.get('season_end'):
        raise ValueError(f"{(row or {}).get('season') or '?'} has no season start/end in the Seasons tab")
    n     = row['season'].lstrip('S')
    title = f"Season {n}" + (f": {row['set_name']}" if row.get('set_name') else "")
    when  = _long_date(row.get('invitational_date'), weekday=True)
    venue = row.get('invitational_venue')
    invit = (f"The top {_inv.INVITE_SIZE} are invited to the Season {n} Invitational"
             + (f" at {venue}" if venue else "")
             + (f" on {when}, {_INVITATIONAL_TIME}" if when else "") + ".")
    sc_start = row.get('set_champs_start')
    sc_note  = ("\n\nThis season runs into Set Champs season. Locals and weeklies during it still "
                "count; Set Champs events themselves don't."
                if sc_start and sc_start <= row['season_end'] else "")
    # The rollover often runs before the next season starts (S14 ends Jan 13, S15
    # starts Feb 7), so the headline follows the date, not the click.
    started = _now_et().date() >= date.fromisoformat(row['season_start'])
    head    = (f"🎉 **{title} is live!**" if started
               else f"🎉 **{title} starts {_long_date(row['season_start'], weekday=True)}!**")
    return (f"<@&{LEAGUE_NEWS_ROLE_ID}>\n\n"
            f"{head}\n"
            f"📅 {_long_date(row['season_start'])} → {_long_date(row['season_end'])}\n\n"
            f"Play league events at your local store{'' if started else ' once it starts'}, and report them in "
            f"<#{CHANNELS['results_reporting']}>. 🏆 {invit}{sc_note}\n\n"
            f"Dates, scoring and tiebreakers: <#{LEAGUE_RULES_CHANNEL_ID}>. Good luck! 💜")


async def _season_announce_preview(interaction: discord.Interaction, season_id: str) -> None:
    """Show the post and ask to confirm. Nothing is sent from here."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    loop = asyncio.get_running_loop()
    try:
        entry = await loop.run_in_executor(None, _season_close_entry, season_id)
    except Exception as e:
        await interaction.followup.send(f"❌ Couldn't read Bot State: `{e}`", ephemeral=True)
        return
    if entry.get('announced'):
        await interaction.followup.send("✅ Already announced (or skipped).", ephemeral=True)
        return
    new_id = entry.get('rolled_to') or season.CURRENT_SEASON
    try:
        text = _season_announcement(season.get_season(new_id) or {})
    except ValueError as e:
        await interaction.followup.send(f"❌ {e}", ephemeral=True)
        return
    await interaction.followup.send(
        f"**Preview:** this goes to {_ch('announcements')} and pings League News "
        f"(shown here without pinging).\n\n{text}"[:1990],
        ephemeral=True, allowed_mentions=_NO_PINGS,
        view=_SeasonAnnounceView(interaction.user.id, season_id, new_id))


class _SeasonAnnounceView(discord.ui.View):
    """Send/Cancel under the preview. In-memory like _ThreadCleanupView: after a
    restart the admin presses Announce again. The text is rebuilt at send time,
    so a Seasons-tab fix between preview and send goes out."""

    def __init__(self, admin_id: int, season_id: str, new_id: str):
        super().__init__(timeout=900)
        self.admin_id, self.season_id, self.new_id = admin_id, season_id, new_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.admin_id

    @discord.ui.button(label="Send and ping League News", style=discord.ButtonStyle.danger)
    async def send(self, interaction: discord.Interaction, _b: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="📣 Posting…", view=None)
        msg = await _send_season_announcement(interaction.guild, self.season_id, self.new_id)
        await _refresh_season_close_quietly(self.season_id)
        await interaction.edit_original_response(content=msg[:1990])

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _b: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="✖ Nothing posted.", view=None)


async def _send_season_announcement(guild: discord.Guild, season_id: str, new_id: str) -> str:
    """Post it once. Returns the outcome line for the admin."""
    loop = asyncio.get_running_loop()
    async with _season_announce_lock:
        try:
            entry = await loop.run_in_executor(None, _season_close_entry, season_id)
        except Exception as e:
            return f"❌ Couldn't read Bot State, so nothing was posted: `{e}`"
        if entry.get('announced'):
            return "✅ Already announced (or skipped). Nothing posted."
        channel = guild.get_channel(CHANNELS['announcements'])
        if channel is None:
            return f"❌ Can't find {_ch('announcements')}."
        try:
            text = _season_announcement(season.get_season(new_id) or {})
            msg  = await channel.send(text, allowed_mentions=discord.AllowedMentions(
                everyone=False, users=False, roles=[discord.Object(LEAGUE_NEWS_ROLE_ID)]))
        except ValueError as e:
            return f"❌ {e}"
        except discord.Forbidden as e:
            return (f"❌ The bot can't post in {_ch('announcements')} (`{e.text}`). It needs View "
                    f"Channel, Send Messages and Mention All Roles there — League News isn't "
                    f"mentionable by everyone.")
        print(f"  📣 Announced {new_id} in #{channel.name} ({msg.id})")
        if not await _season_close_mark(season_id, announced=_now_et().date().isoformat(),
                                        announce_msg=str(msg.id)):
            return (f"⚠️ Posted {msg.jump_url}, but couldn't save that it was — **don't press "
                    f"Announce again**; press **Don't announce** to tick the step instead.")
        return f"✅ Announced {new_id}: {msg.jump_url}"


async def _season_close_action(interaction: discord.Interaction, season_id: str, action: str) -> None:
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message("⚠️ Admins only.", ephemeral=True)
        return
    if action == 'invite':
        await interaction.response.send_modal(_InvitationalUrlModal(season_id))
        return
    if action == 'send_invites':
        await _invite_preview(interaction, season_id)
        return
    if action == 'delete_threads':
        await _thread_cleanup_preview(interaction, season_id)
        return
    if action == 'announce':
        await _season_announce_preview(interaction, season_id)
        return
    handler = _SEASON_CLOSE_ACTIONS.get(action)
    if not handler:
        await interaction.response.send_message(f"⚠️ Unknown action `{action}`.", ephemeral=True)
        return
    # One action per season at a time — a double-click must not record or roll twice.
    if season_id in _season_close_busy:
        await interaction.response.send_message("⏳ Still working on the last click.", ephemeral=True)
        return

    _season_close_busy.add(season_id)
    try:
        await interaction.response.defer(ephemeral=True, thinking=True)
        loop = asyncio.get_running_loop()
        try:
            reply = await handler(interaction, season_id, loop)
        except Exception as e:
            print(f"  ✗ season-close {season_id}:{action} failed:\n{traceback.format_exc()}")
            reply = f"❌ `{action}` failed: `{type(e).__name__}: {e}`"
        await _refresh_season_close_quietly(season_id)
    finally:
        _season_close_busy.discard(season_id)
    await interaction.followup.send(reply[:1990], ephemeral=True)


# ═══════════════════════════════════════════════════════════════
# INVITATIONAL INVITES (#3)
# ═══════════════════════════════════════════════════════════════
#
# Step 1 of the season-close checklist. The rules and the sheet live in
# invitational.py; this is the Discord side. Send invites previews the top 32
# privately and sends nothing until confirmed. Confirming:
#   1. creates `#s##-top-32-invites` in the league category (staff, the bot and
#      each invitee by per-member overwrite — no per-season role)
#   2. snapshots the invitees into the `S## Invitational` tab
#   3. posts one message mentioning them, and the roster, pinned and edited in place
#
# Nothing pending is held in memory. Each click reads its row from the tab, the
# panel's buttons carry the row's token so a stale panel refuses, and
# _invite_lock serialises every change — two declines must not both invite the
# same replacement. Bot State `invitational:S##` holds channel_id,
# roster_msg_id, sent and closed. The live set of seasons is cached here only to
# keep the loop idle when nothing is open.

_INVITE_PREFIX = "invitational:"
_invite_lock   = asyncio.Lock()
_invite_meta: dict[str, dict] = {}            # open seasons → Bot State record
_invite_last_ok: datetime | None = None       # last successful watch pass
_BOT_STARTED_AT = datetime.now(timezone.utc)
_NO_PINGS = discord.AllowedMentions.none()

_INVITE_ICON = {'accepted': '✅', 'pending': '⏳', 'deferred': '🕓'}


def _invite_key(season_id: str) -> str:
    return f"{_INVITE_PREFIX}{season_id}"


def _ts(dt: datetime, style: str = 'R') -> str:
    return f"<t:{int(dt.timestamp())}:{style}>"


async def _invite_mark(season_id: str, **fields) -> dict:
    """Merge fields into the season's Bot State record and the cache. Raises on
    failure: a record that didn't save means a channel or roster posted twice."""
    loop = asyncio.get_running_loop()

    def _write():
        state = load_bot_state(strict=True)   # read-then-write — see set_bot_state_key
        entry = _parse_season_close(state.get(_invite_key(season_id), ''))
        entry.update(fields)
        state[_invite_key(season_id)] = json.dumps(entry, separators=(',', ':'))
        save_bot_state(state)
        if load_bot_state(strict=True).get(_invite_key(season_id)) != state[_invite_key(season_id)]:
            raise RuntimeError("Bot State write did not persist")
        return entry

    async with _season_close_lock:
        entry = await loop.run_in_executor(None, _write)
    if entry.get('closed'):
        _invite_meta.pop(season_id, None)
    else:
        _invite_meta[season_id] = entry
    return entry


def _invitational_date(season_id: str) -> str | None:
    return (season.get_season(season_id) or {}).get('invitational_date')


def _invite_when(season_id: str) -> str:
    """'📅 Saturday, December 5 at 12:00 PM ET · Venue' from the Seasons tab, or ''
    while the date isn't set. One line for the announcement, roster and panel."""
    row = season.get_season(season_id) or {}
    when = _long_date(row.get('invitational_date'), weekday=True)
    if not when:
        return ""
    venue = row.get('invitational_venue')
    return f"📅 {when} at {_INVITATIONAL_TIME}" + (f" · {venue}" if venue else "")


def _invite_tally(invites: list) -> str:
    n = lambda *s: sum(i.status in s for i in invites)
    return (f"{n('accepted')} accepted · {n('pending', 'deferred')} waiting · "
            f"{n('declined', 'withdrawn')} declined")


def _invite_rows(guild: discord.Guild, picks: list[tuple[int, str, str]], registry: list[dict],
                 first_row: int, now: datetime, inv_date: str | None) -> list:
    """Invite rows for leaderboard picks, matched to Discord by Playhub ID (name only
    for a pre-S12 row with no ID). Only a member still in the server gets a Discord
    ID; anyone else is a qualifier staff reach by hand."""
    by_id   = {r['playhub_id']: r for r in registry if r['playhub_id']}
    by_name = {r['playhub_name'].lower(): r for r in registry if not r['playhub_id']}
    out = []
    for i, (rank, pid, name) in enumerate(picks):
        reg = by_id.get(pid) if pid else None
        reg = reg or by_name.get(name.lower())
        did = reg['discord_id'] if reg and reg['discord_id'] else None
        note = ''
        if did and not guild.get_member(did):
            note, did = f"linked to {did}, not in the server", None
        out.append(_inv.Invite(
            row=first_row + i, rank=rank, playhub_id=pid, name=name, discord_id=did,
            deadline=_inv.first_deadline(now, inv_date) if did else None,
            invited=now, note=note))
    return out


def _invite_roster(season_id: str, invites: list) -> discord.Embed:
    """The live roster: every holder by rank, decliners on one line, then the
    qualifiers staff must reach. An embed, so its mentions never ping."""
    holding  = [i for i in invites if i.status in _inv.HOLDING]
    lines    = [f"**{_invite_tally(invites)}** · {len(holding)}/{_inv.INVITE_SIZE} spots", ""]
    if not any(i.on_discord for i in holding):
        lines.append("*Nobody on Discord holds a spot right now.*")
    for i in holding:
        if not i.on_discord:
            continue
        who  = f"<@{i.discord_id}> · {i.name}"
        line = f"`{i.rank:>2}` {_INVITE_ICON[i.status]} {who}"
        if i.status in _inv.OPEN and i.deadline:
            line += f" — {_ts(i.deadline)}"
            if i.defers:
                line += f" (deferred ×{i.defers})"
        if i.reminded == 'failed':
            line += " · ⚠️ DM failed"
        lines.append(line)

    gone = [i for i in invites if i.status in _inv.GONE]
    if gone:
        lines += ["", "❌ **Declined:** " + ", ".join(f"{i.name} (#{i.rank})" for i in gone)]

    off = [i for i in holding if not i.on_discord]
    if off:
        lines += ["", "📋 **Not on Discord** — staff, reach them and record with `/invite-set`:"]
        lines += [f"`{i.rank:>2}` {_INVITE_ICON[i.status]} {i.name}" for i in off]

    lines += ["", f"Press **My invite** to accept, decline or defer. You have "
                  f"{_inv.INVITE_DEADLINE_HOURS} {_inv.UNIT}; each defer adds "
                  f"{_inv.INVITE_DEFER_HOURS} (up to {_inv.INVITE_MAX_DEFERS})."]
    title = f"🏆 {season_id} Invitational — Top {_inv.INVITE_SIZE}"
    if when := _invite_when(season_id):
        lines.append(when)
    return make_embed(title=title, description="\n".join(lines)[:4096],
                      colour=discord.Colour.gold())


def _invite_roster_view(season_id: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(_InviteButton(season_id))
    return view


async def _invite_channel(guild: discord.Guild, season_id: str):
    """The season's invites channel, created on first use. Looks it up by the saved
    ID, then by name, so a retry after a failed send never makes a second one."""
    meta = _invite_meta.get(season_id, {})
    if meta.get('channel_id') and (ch := guild.get_channel(int(meta['channel_id']))):
        return ch
    name = f"{season_id.lower()}-top-{_inv.INVITE_SIZE}-invites"
    ch = (guild.get_channel(INVITE_TEST_CHANNEL_ID) if INVITE_TEST_CHANNEL_ID
          else discord.utils.get(guild.text_channels, name=name))
    if ch is None and INVITE_TEST_CHANNEL_ID:
        raise RuntimeError(f"INVITE_TEST_CHANNEL_ID {INVITE_TEST_CHANNEL_ID} not found")
    if ch is None:
        staff = guild.get_role(STAFF_ROLE_ID)
        see   = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                            read_message_history=True)
        overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                      guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                            embed_links=True,
                                                            read_message_history=True)}
        if staff:
            overwrites[staff] = see
        ch = await guild.create_text_channel(
            name, category=guild.get_channel(INVITE_CATEGORY_ID), overwrites=overwrites,
            topic=f"{season_id} Invitational invites — press My invite on the pinned roster.",
            reason=f"{season_id} Invitational invites")
    if meta.get('channel_id') != str(ch.id):
        await _invite_mark(season_id, channel_id=str(ch.id))
    return ch


async def _invite_grant(ch, guild: discord.Guild, inv) -> None:
    member = guild.get_member(inv.discord_id) if inv.discord_id else None
    if member:
        await ch.set_permissions(member, view_channel=True, send_messages=True,
                                 read_message_history=True,
                                 reason=f"Invited to the Invitational (#{inv.rank})")


async def _invite_revoke(ch, inv) -> None:
    """By raw ID, so a member who has left the server is handled too."""
    try:
        await bot.http.delete_channel_permissions(ch.id, inv.discord_id,
                                                  reason="Declined the Invitational")
    except discord.NotFound:
        pass


async def _invite_write(season_id: str, rows: list) -> None:
    loop = asyncio.get_running_loop()
    async with _sheet_lock:
        for inv in rows:
            await loop.run_in_executor(None, _inv.write_invite, season_id, inv)


async def _invite_refresh_roster(guild: discord.Guild, season_id: str, invites: list,
                                 repost_only: bool = False) -> None:
    """Edit the roster in place, or post and pin a new one if it's gone.
    repost_only: just make sure it exists (the watch loop's check)."""
    ch = await _invite_channel(guild, season_id)
    meta = _invite_meta.get(season_id, {})
    embed, view = _invite_roster(season_id, invites), _invite_roster_view(season_id)
    if meta.get('roster_msg_id'):
        try:
            msg = await ch.fetch_message(int(meta['roster_msg_id']))
            if not repost_only:
                await msg.edit(embed=embed, view=view, allowed_mentions=_NO_PINGS)
            return
        except discord.NotFound:
            print(f"  ⚠ invites {season_id}: roster message is gone — reposting")
    msg = await ch.send(embed=embed, view=view, allowed_mentions=_NO_PINGS)
    try:
        await msg.pin(reason="Invitational roster")
    except discord.HTTPException as e:
        print(f"  ⚠ invites {season_id}: couldn't pin the roster ({e}) — needs Pin Messages")
    await _invite_mark(season_id, roster_msg_id=str(msg.id))


async def _invite_fill(guild: discord.Guild, season_id: str, invites: list,
                       now: datetime) -> list:
    """Invite the next leaderboard player into every open spot. Caller holds
    _invite_lock. Returns the new rows (already appended to invites)."""
    need = _inv.open_spots(invites)
    inv_date = _invitational_date(season_id)
    if not need or not _inv.can_invite(now, inv_date):
        return []
    loop = asyncio.get_running_loop()
    leaderboard = await loop.run_in_executor(None, _inv.read_leaderboard, season_id)
    picks = _inv.next_candidates(invites, leaderboard, need)
    if not picks:
        return []
    registry = await loop.run_in_executor(None, get_player_registry)
    first = max((i.row for i in invites), default=1) + 1
    new = _invite_rows(guild, picks, registry, first, now, inv_date)
    await _invite_write(season_id, new)
    invites.extend(new)

    ch = await _invite_channel(guild, season_id)
    for inv in new:
        if inv.on_discord:
            await _invite_grant(ch, guild, inv)
            await ch.send(
                f"🏆 <@{inv.discord_id}>, a spot opened up in the **{season_id} Invitational** "
                f"and it's yours (#{inv.rank} on the leaderboard)! Press **My invite** on the "
                f"pinned roster by {_ts(inv.deadline, 'F')} to accept or decline.",
                allowed_mentions=discord.AllowedMentions(users=[discord.Object(inv.discord_id)]))
        else:
            sc = guild.get_channel(INVITE_TEST_CHANNEL_ID or SEASON_CLOSE_CHANNEL_ID)
            if sc:
                await sc.send(f"📋 {season_id} invites: next up is **{inv.name}** (#{inv.rank}), "
                              f"who isn't on Discord{f' ({inv.note})' if inv.note else ''}. "
                              f"Reach them and record the answer with `/invite-set`.")
    return new


# ── Send invites (checklist step 1) ─────────────────────────────────

async def _invite_preview(interaction: discord.Interaction, season_id: str) -> None:
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild, loop = interaction.guild, asyncio.get_running_loop()
    try:
        leaderboard = await loop.run_in_executor(None, _inv.read_leaderboard, season_id)
        registry    = await loop.run_in_executor(None, get_player_registry)
    except Exception as e:
        await interaction.followup.send(f"❌ Couldn't read the sheets: `{e}`", ephemeral=True)
        return
    if not leaderboard:
        await interaction.followup.send(f"❌ `{season_id} Leaderboard` is empty.", ephemeral=True)
        return

    now  = datetime.now(timezone.utc)
    rows = _invite_rows(guild, leaderboard[:_inv.INVITE_SIZE], registry, 2, now,
                        _invitational_date(season_id))
    lines = []
    for r in rows:
        who = f"<@{r.discord_id}>" if r.on_discord else f"— not on Discord{f' ({r.note})' if r.note else ''}"
        lines.append(f"`{r.rank:>2}` {r.name} {who}")

    warnings = []
    dids = [r.discord_id for r in rows if r.discord_id]
    for did in {d for d in dids if dids.count(d) > 1}:
        ranks = ", ".join(f"#{r.rank}" for r in rows if r.discord_id == did)
        warnings.append(f"<@{did}> holds {ranks} (two Playhub accounts). After sending, "
                        f"decline the extra one with `/invite-set` to free the spot.")
    perms = guild.me.guild_permissions
    # Pin Messages is bit 51, newer than discord.py 2.4's named flags; Manage Messages also pins.
    can_pin = perms.manage_messages or bool(perms.value >> 51 & 1)
    missing = [p for p, ok in (("Manage Channels", perms.manage_channels or INVITE_TEST_CHANNEL_ID),
                               ("Manage Roles", perms.manage_roles),
                               ("Pin Messages", can_pin)) if not ok]
    if missing:
        warnings.append(f"The bot is missing **{', '.join(missing)}** — sending will fail. "
                        f"Server Settings → Roles → GTA Lorcana Bot.")
    if not guild.get_role(STAFF_ROLE_ID):
        warnings.append(f"Staff role `{STAFF_ROLE_ID}` not found — staff won't see the channel.")
    if not INVITE_TEST_CHANNEL_ID and not guild.get_channel(INVITE_CATEGORY_ID):
        warnings.append(f"League category `{INVITE_CATEGORY_ID}` not found — the channel will "
                        f"be created outside any category.")
    if not _invitational_date(season_id):
        warnings.append(f"No invitational date in the Seasons tab for {season_id} — replacements "
                        f"won't stop the day before.")

    test = INVITE_TEST_CHANNEL_ID or _inv.INVITE_SPREADSHEET_ID != LEAGUE_SPREADSHEET_ID or _inv._MINUTES
    off = sum(not r.on_discord for r in rows)
    desc = "\n".join(lines)
    if test:
        desc += (f"\n\n🧪 **Test mode** — {_inv.INVITE_SIZE} spot(s), "
                 f"{'minutes' if _inv._MINUTES else 'hours'}, "
                 f"{'test' if _inv.INVITE_SPREADSHEET_ID != LEAGUE_SPREADSHEET_ID else 'League'} sheet.")
    if warnings:
        desc += "\n\n" + "\n".join(f"⚠️ {w}" for w in warnings)
    where = (f"posts in <#{INVITE_TEST_CHANNEL_ID}>" if INVITE_TEST_CHANNEL_ID
             else "creates the channel")
    desc += (f"\n\n**Send** {where} and mentions the {len(rows) - off} on Discord. "
             f"{off} not on Discord are listed on the roster for staff.")
    embed = make_embed(title=f"Preview — {season_id} Invitational invites",
                       description=desc[:4096], colour=discord.Colour.blurple())
    await interaction.followup.send(embed=embed, ephemeral=True,
                                    view=_InviteSendView(interaction.user.id, season_id))


class _InviteSendView(discord.ui.View):
    """Send/Cancel under the preview. In-memory like _LinkConfirmView: it hangs off
    the admin's own ephemeral reply, and after a restart they press Send invites again."""

    def __init__(self, admin_id: int, season_id: str):
        super().__init__(timeout=900)
        self.admin_id, self.season_id = admin_id, season_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.admin_id

    @discord.ui.button(label="Send invites", style=discord.ButtonStyle.success)
    async def send(self, interaction: discord.Interaction, _b: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="⏳ Sending…", embed=None, view=None)
        try:
            reply = await _send_invites(interaction.guild, self.season_id)
        except Exception as e:
            print(f"  ✗ invites {self.season_id}: send failed:\n{traceback.format_exc()}")
            reply = (f"❌ Sending failed: `{type(e).__name__}: {e}`\nPress **Send invites** "
                     f"again once it's fixed — it picks up where it stopped.")
        await interaction.edit_original_response(content=reply[:1990])
        await _refresh_season_close_quietly(self.season_id)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _b: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="✖ Nothing sent.", embed=None, view=None)


async def _send_invites(guild: discord.Guild, season_id: str) -> str:
    """Create the channel, snapshot the tab, mention the invitees, post the roster.
    Each step is safe to repeat, so a retry after a failure resumes."""
    from googleapiclient.errors import HttpError as _HttpError
    from stores import _is_already_exists
    loop = asyncio.get_running_loop()
    async with _invite_lock:
        meta = await loop.run_in_executor(
            None, lambda: _parse_season_close(load_bot_state(strict=True).get(_invite_key(season_id), '')))
        _invite_meta[season_id] = meta
        if meta.get('sent'):
            return f"ℹ️ {season_id} invites already went out on {_short_date(meta['sent'])}."

        now = datetime.now(timezone.utc)
        leaderboard = await loop.run_in_executor(None, _inv.read_leaderboard, season_id)
        registry    = await loop.run_in_executor(None, get_player_registry)
        invites = _invite_rows(guild, leaderboard[:_inv.INVITE_SIZE], registry, 2, now,
                               _invitational_date(season_id))
        if not invites:
            return f"❌ `{season_id} Leaderboard` is empty — nothing sent."

        ch = await _invite_channel(guild, season_id)
        try:
            async with _sheet_lock:
                await loop.run_in_executor(None, _inv.create_tab, season_id, invites)
        except _HttpError as e:
            if not _is_already_exists(e):
                raise
            # A retry: the snapshot that's already there is the one people were told about.
            invites = await loop.run_in_executor(None, _inv.read_invites, season_id)

        for inv in invites:
            if inv.on_discord and inv.status in _inv.HOLDING:
                await _invite_grant(ch, guild, inv)

        on = [i for i in invites if i.on_discord and i.status in _inv.OPEN]
        deadline = min((i.deadline for i in on if i.deadline), default=None)
        when = _invite_when(season_id)
        text = (f"🏆 **{season_id} Invitational — you finished in the top {_inv.INVITE_SIZE}!**\n"
                + " ".join(f"<@{i.discord_id}>" for i in on) + "\n\n"
                + (when + "\n" if when else "")
                + f"Press **My invite** on the pinned roster to accept or decline"
                + (f" by {_ts(deadline, 'F')}" if deadline else "")
                + f". Need more time? **Defer** adds {_inv.INVITE_DEFER_HOURS} {_inv.UNIT}, up to "
                  f"{_inv.INVITE_MAX_DEFERS} times. A declined spot goes straight to the next "
                  f"player on the leaderboard.")
        if not meta.get('announced'):     # a resumed send must not ping all 32 again
            msg = await ch.send(text[:2000], allowed_mentions=discord.AllowedMentions(
                users=[discord.Object(i.discord_id) for i in on]))
            await _invite_mark(season_id, announced=str(msg.id))
        await _invite_refresh_roster(guild, season_id, invites)
        await _invite_mark(season_id, sent=now.date().isoformat())

    await _season_close_mark(season_id, invites_sent=_now_et().date().isoformat(),
                             invites_channel=str(ch.id))
    off = sum(not i.on_discord for i in invites)
    return (f"✅ Invites sent in {ch.mention}: {len(on)} mentioned"
            + (f", {off} not on Discord (listed on the roster)." if off else "."))


# ── My invite (players) ─────────────────────────────────────────────

class _InviteButton(discord.ui.DynamicItem[discord.ui.Button],
                    template=r'inv:(?P<season>S\d+):open'):
    """The roster's one button. Opens a private panel for whoever pressed it."""

    def __init__(self, season_id: str):
        super().__init__(discord.ui.Button(label="My invite", emoji="✉️",
                                           style=discord.ButtonStyle.primary,
                                           custom_id=f"inv:{season_id}:open"))
        self.season_id = season_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match, /):
        return cls(match['season'])

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            content, view = await _invite_panel(interaction.user.id, self.season_id)
        except Exception as e:
            print(f"  ⚠ invites {self.season_id}: My invite failed: {e}")
            content, view = (f"⚠️ Something went wrong — message <@{BOT_CONTACT_USER_ID}>. "
                             f"(`{e}`)"), None
        # followup.send rejects view=None outright, so a reply without buttons omits it
        kwargs = {'view': view} if view else {}
        await interaction.followup.send(content, ephemeral=True,
                                        allowed_mentions=_NO_PINGS, **kwargs)


def _invite_find(invites: list, user_id: int):
    """The member's row — an open one first, should they hold two (two accounts)."""
    mine = [i for i in invites if i.discord_id == user_id]
    return next((i for i in mine if i.status in _inv.OPEN), None) or (mine[0] if mine else None)


async def _invite_panel(user_id: int, season_id: str) -> tuple[str, discord.ui.View | None]:
    loop = asyncio.get_running_loop()
    try:
        invites = await loop.run_in_executor(None, _inv.read_invites, season_id)
    except Exception as e:
        # The tab was deleted (a finished test season) — that's an answer, not an outage
        if _is_missing_sheet(e):
            return f"The {season_id} Invitational invite list is closed.", None
        return f"⚠️ Couldn't read the invite list right now — try again in a minute. (`{e}`)", None
    inv = _invite_find(invites, user_id)
    if not inv:
        return f"You're not on the {season_id} Invitational invite list.", None

    when = _invite_when(season_id)
    when = f"\n{when}" if when else ""
    if inv.status in _inv.OPEN:
        view = _InvitePanelView(season_id, inv.playhub_id, inv.token())
        new = _inv.defer_deadline(inv, _invitational_date(season_id))
        left = _inv.INVITE_MAX_DEFERS - inv.defers
        text = f"**{season_id} Invitational** — you're #{inv.rank}.{when}"
        if inv.deadline:
            text += f"\nAnswer by {_ts(inv.deadline, 'F')} ({_ts(inv.deadline)})."
        text += "\n\nAccepting asks for your name, pronouns and Playhub email."
        view.add('accept', "Accept", discord.ButtonStyle.success)
        if new:
            view.add('defer', f"Defer +{_inv.INVITE_DEFER_HOURS}{_inv.UNIT[0]} ({left} left)",
                     discord.ButtonStyle.secondary)
        view.add('decline', "Decline", discord.ButtonStyle.danger)
        return text, view
    if inv.status == 'accepted':
        try:
            rsvp = (await loop.run_in_executor(None, _inv.read_rsvps, season_id)).get(inv.playhub_id)
        except Exception as e:
            return f"⚠️ Couldn't read your RSVP right now — try again in a minute. (`{e}`)", None
        rsvp = rsvp or _inv.Rsvp()
        view = _InvitePanelView(season_id, inv.playhub_id, inv.token(), rsvp)
        text = f"✅ You've accepted your spot (#{inv.rank}) in the {season_id} Invitational.{when}\n\n"
        if rsvp.complete:
            text += (f"**Name:** {rsvp.name}\n**Pronouns:** {rsvp.pronouns}\n"
                     f"**Playhub email:** {rsvp.email}\n\n")
            view.add('rsvp', "Update RSVP", discord.ButtonStyle.secondary)
        else:
            text += "⚠️ **Your RSVP isn't complete** — we still need your name, pronouns and Playhub email.\n\n"
            view.add('rsvp', "Complete your RSVP", discord.ButtonStyle.success)
        text += "Can't make it after all? Withdraw so the next player gets it."
        view.add('withdraw', "Withdraw", discord.ButtonStyle.danger)
        return text, view
    return (f"You {inv.status} your {season_id} Invitational spot. If that was a mistake, "
            f"message <@{BOT_CONTACT_USER_ID}>."), None


class _InvitePanelView(discord.ui.View):
    """The private panel. Short-lived: pressing My invite again makes a fresh one.
    Decline and Withdraw ask once more, since the spot goes at once."""

    def __init__(self, season_id: str, playhub_id: str, token: str, rsvp=None):
        super().__init__(timeout=900)
        self.season_id, self.playhub_id, self.token = season_id, playhub_id, token
        self.rsvp = rsvp     # current details, to prefill Update RSVP

    def add(self, action: str, label: str, style: discord.ButtonStyle) -> None:
        button = discord.ui.Button(label=label, style=style)

        async def cb(interaction: discord.Interaction):
            if action in ('accept', 'rsvp'):
                # Accepting *is* submitting the form — closing it changes nothing
                await interaction.response.send_modal(
                    _RsvpModal(self.season_id, self.playhub_id, self.token, self.rsvp))
                return
            if action in ('decline', 'withdraw'):
                confirm = _InvitePanelView(self.season_id, self.playhub_id, self.token)
                confirm.add(f"{action}_yes", f"Yes, {action}", discord.ButtonStyle.danger)
                confirm.add('back', "Back", discord.ButtonStyle.secondary)
                await interaction.response.edit_message(
                    content=("Are you sure? Your spot goes to the next player on the "
                             "leaderboard right away."), view=confirm)
                return
            if action == 'back':
                await interaction.response.defer()     # two sheet reads can outrun 3s
                content, view = await _invite_panel(interaction.user.id, self.season_id)
                await interaction.edit_original_response(content=content, view=view)
                return
            await interaction.response.edit_message(content="⏳ Saving…", view=None)
            reply = await _invite_act(interaction, self.season_id, self.playhub_id,
                                      self.token, action.removesuffix('_yes'))
            await interaction.edit_original_response(content=reply)

        button.callback = cb
        self.add_item(button)


class _RsvpModal(discord.ui.Modal):
    """Name, pronouns and Playhub email (#10). Submitting it from an open invite
    is what accepts; from an accepted one it updates the details."""

    def __init__(self, season_id: str, playhub_id: str, token: str, current=None):
        super().__init__(title=f"{season_id} Invitational RSVP", timeout=900)
        self.season_id, self.playhub_id, self.token = season_id, playhub_id, token
        cur = current or _inv.Rsvp()
        self.name = discord.ui.TextInput(
            label="First and last name", placeholder="How we'd call you out on stream",
            default=cur.name or None, max_length=100)
        self.pronouns = discord.ui.TextInput(
            label="Pronouns", placeholder="e.g. she/her", default=cur.pronouns or None,
            max_length=40)
        self.email = discord.ui.TextInput(
            label="Playhub email", placeholder="The email on your Ravensburger Play Hub account",
            default=cur.email or None, max_length=254)
        for field in (self.name, self.pronouns, self.email):
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction):
        rsvp = _inv.Rsvp(str(self.name.value).strip(), str(self.pronouns.value).strip(),
                         str(self.email.value).strip())
        if not _inv.valid_email(rsvp.email):
            # Keep what they typed, so trying again is one fix, not three fields
            again = _InvitePanelView(self.season_id, self.playhub_id, self.token, rsvp)
            again.add('rsvp', "Try again", discord.ButtonStyle.primary)
            await interaction.response.edit_message(
                content=f"⚠️ `{rsvp.email}` doesn't look like an email address. Nothing was saved.",
                view=again)
            return
        await interaction.response.edit_message(content="⏳ Saving…", view=None)
        reply = await _invite_rsvp(interaction, self.season_id, self.playhub_id, self.token, rsvp)
        await interaction.edit_original_response(content=reply)


async def _rsvp_sync(season_id: str, invites: list, edit=None) -> set | None:
    """Rewrite the RSVP tab from the invite rows, after applying edit(rsvps) to a
    fresh read of it. Caller holds _invite_lock. Returns the ETB sign-ups, or None
    if ETB Approvals couldn't be read (the ETB column is left blank then)."""
    loop = asyncio.get_running_loop()

    def _do():
        rsvps = _inv.read_rsvps(season_id)
        if edit:
            edit(rsvps)
        try:
            etb = _inv.etb_discord_ids()
        except Exception as e:
            print(f"  ⚠ invites {season_id}: couldn't read ETB Approvals: {e}")
            etb = None
        _inv.write_rsvps(season_id, _inv.rsvp_rows(invites, rsvps, etb))
        return etb

    async with _sheet_lock:
        return await loop.run_in_executor(None, _do)


async def _invite_rsvp(interaction: discord.Interaction, season_id: str, playhub_id: str,
                       token: str, rsvp) -> str:
    loop = asyncio.get_running_loop()
    try:
        async with _invite_lock:
            invites = await loop.run_in_executor(None, _inv.read_invites, season_id)
            inv = next((i for i in invites if i.playhub_id == playhub_id), None)
            if not inv or inv.discord_id != interaction.user.id:
                return "⚠️ That isn't your invite."
            if inv.token() != token:
                return "⚠️ Your invite changed since you opened this — press **My invite** again."
            now = datetime.now(timezone.utc)
            first = inv.status in _inv.OPEN
            if not first and inv.status != 'accepted':
                return "⚠️ That can't be done any more — press **My invite** again."
            if first:
                inv.status, inv.responded = 'accepted', now
                await _invite_write(season_id, [inv])
            rsvp.updated = _inv.iso(now)
            saved, etb = True, None
            try:
                etb = await _rsvp_sync(season_id, invites,
                                       lambda rsvps: rsvps.__setitem__(playhub_id, rsvp))
            except Exception:
                saved = False
                print(f"  ✗ invites {season_id}: RSVP write failed:\n{traceback.format_exc()}")
            if first:
                await _invite_refresh_roster(interaction.guild, season_id, invites)
    except Exception as e:
        print(f"  ✗ invites {season_id}: RSVP failed:\n{traceback.format_exc()}")
        return f"❌ Something went wrong saving that — please try again. (`{type(e).__name__}`)"

    if not first:
        return ("✅ RSVP updated." if saved else
                "❌ Couldn't save your details — please try again in a minute.")
    when = _invite_when(season_id)
    reply = f"✅ You're in! See you at the {season_id} Invitational." + (f"\n{when}" if when else "")
    if not saved:
        reply += ("\n\n⚠️ Your spot is saved, but your details didn't — press **My invite**, "
                  "then **Complete your RSVP**.")
    if etb is not None and inv.discord_id not in etb:
        reply += f"\n\nNot on the ETB discount yet? Sign up in <#{ETB_DISCOUNT_CHANNEL_ID}>."
    return reply


async def _invite_act(interaction: discord.Interaction, season_id: str, playhub_id: str,
                      token: str, action: str) -> str:
    loop = asyncio.get_running_loop()
    try:
        async with _invite_lock:
            invites = await loop.run_in_executor(None, _inv.read_invites, season_id)
            inv = next((i for i in invites if i.playhub_id == playhub_id), None)
            if not inv or inv.discord_id != interaction.user.id:
                return "⚠️ That isn't your invite."
            if inv.token() != token:
                return "⚠️ Your invite changed since you opened this — press **My invite** again."
            now = datetime.now(timezone.utc)
            if action == 'defer' and (new := _inv.defer_deadline(inv, _invitational_date(season_id))):
                inv.status, inv.deadline, inv.defers = 'deferred', new, inv.defers + 1
                inv.reminded = ''          # a fresh day, so a fresh reminder
                reply = f"🕓 Deferred — your new deadline is {_ts(new, 'F')}."
            elif action == 'decline' and inv.status in _inv.OPEN:
                inv.status, inv.responded = 'declined', now
                reply = "Declined — thanks for letting us know." + (f" Your spot goes to the next player. You'll lose access to this channel in "
                         f"{_inv.INVITE_ACCESS_GRACE_HOURS} {_inv.UNIT}; changed your mind before "
                         f"then? Message <@{BOT_CONTACT_USER_ID}>.")
            elif action == 'withdraw' and inv.status == 'accepted':
                inv.status, inv.responded = 'withdrawn', now
                reply = "Withdrawn — thanks for letting us know." + (f" Your spot goes to the next player. You'll lose access to this channel in "
                         f"{_inv.INVITE_ACCESS_GRACE_HOURS} {_inv.UNIT}; changed your mind before "
                         f"then? Message <@{BOT_CONTACT_USER_ID}>.")
            else:
                return "⚠️ That can't be done any more — press **My invite** again."
            await _invite_write(season_id, [inv])
            if action == 'withdraw':
                try:    # move them below the accepted block staff copy from
                    await _rsvp_sync(season_id, invites)
                except Exception as e:
                    print(f"  ⚠ invites {season_id}: RSVP tab not updated after withdraw: {e}")
            if inv.status in _inv.GONE:
                await _invite_fill(interaction.guild, season_id, invites, now)
            await _invite_refresh_roster(interaction.guild, season_id, invites)
        return reply
    except Exception as e:
        print(f"  ✗ invites {season_id}: {action} failed:\n{traceback.format_exc()}")
        return f"❌ Something went wrong saving that — please try again. (`{type(e).__name__}`)"


# ── Watch loop ──────────────────────────────────────────────────────

@tasks.loop(minutes=_inv.INVITE_LOOP_MINUTES)
async def invitational_watch():
    """Deadlines, the reminder DM, access removal and replacements for every open
    invitational. Idle when none is open. Never raises — an exception escaping a
    tasks.loop body stops the loop until the next restart."""
    global _invite_last_ok
    if not _invite_meta:
        return
    guild = bot.get_guild(int(DISCORD_GUILD_ID)) or (bot.guilds[0] if bot.guilds else None)
    if not guild:
        return
    ok = True
    for season_id in list(_invite_meta):
        if not _invite_meta[season_id].get('sent'):
            continue   # a send that failed partway — pressing Send invites again resumes it
        try:
            await _invite_tick(guild, season_id)
        except Exception:
            ok = False
            print(f"  ✗ invites {season_id}: watch pass failed:\n{traceback.format_exc()}")
    if ok:
        _invite_last_ok = datetime.now(timezone.utc)


async def _invite_tick(guild: discord.Guild, season_id: str) -> None:
    loop, now = asyncio.get_running_loop(), datetime.now(timezone.utc)
    inv_date = _invitational_date(season_id)
    if inv_date and _now_et().date() > date.fromisoformat(inv_date):
        await _invite_mark(season_id, closed=_now_et().date().isoformat())
        print(f"  ✓ invites {season_id}: the invitational has passed — watch closed")
        return

    async with _invite_lock:
        invites = await loop.run_in_executor(None, _inv.read_invites, season_id)
        plan = _inv.plan_tick(invites, now, _invite_last_ok or _BOT_STARTED_AT, inv_date)
        ch = await _invite_channel(guild, season_id)

        for inv in plan.remind:
            user = guild.get_member(inv.discord_id)
            inv.reminded = 'failed'
            if user:
                try:
                    await user.send(
                        f"⏳ Reminder: your **{season_id} Invitational** spot (#{inv.rank}) needs "
                        f"an answer by {_ts(inv.deadline, 'F')}. Press **My invite** in {ch.mention}.")
                    inv.reminded = _inv.iso(now)
                except discord.HTTPException:   # DMs closed — shown on the roster
                    pass
        for inv in plan.revoke:
            await _invite_revoke(ch, inv)
            inv.access_removed = now

        touched = plan.changed + plan.remind + plan.revoke
        if touched:
            await _invite_write(season_id, list({i.row: i for i in touched}.values()))
        new = await _invite_fill(guild, season_id, invites, now)
        for inv in plan.declined:
            print(f"  ✓ invites {season_id}: auto-declined #{inv.rank} {inv.name}")
        for inv in plan.extended:
            print(f"  ⚠ invites {season_id}: #{inv.rank} {inv.name}'s deadline passed while the "
                  f"bot was down — extended to {inv.deadline:%b %d %H:%M} UTC")
        await _invite_refresh_roster(guild, season_id, invites,
                                     repost_only=not (plan.changed or new or
                                                      any(i.reminded == 'failed' for i in plan.remind)))


# ── /invite-send, /invite-set (staff) ───────────────────────────────

@tree.command(name="invite-send", description="Preview and send a season's Invitational invites (admins only)")
@app_commands.describe(season_id="e.g. S14 — normally pressed as Send invites on the checklist")
async def invite_send_command(interaction: discord.Interaction, season_id: str):
    """The checklist's Send invites, for a season with no open checklist — a test
    season, or a checklist that failed to post. Same preview, same confirm."""
    if not _is_admin(interaction):
        await interaction.response.send_message("❌ Admins only.", ephemeral=True)
        return
    sid = season_id.strip().upper()
    if not re.fullmatch(r'S\d+', sid):
        await interaction.response.send_message("⚠️ Season looks like `S14`.", ephemeral=True)
        return
    await _invite_preview(interaction, sid)


@tree.command(name="invite-set", description="Set an Invitational invitee's status (admins only)")
@app_commands.choices(status=[app_commands.Choice(name=s, value=s)
                              for s in ('accepted', 'declined', 'withdrawn', 'pending')])
@app_commands.describe(player="Playhub ID, name, or @mention",
                       status="pending gives a fresh deadline and restores channel access",
                       name="RSVP: first and last name (sets their details; leave out to keep)",
                       pronouns="RSVP: pronouns",
                       email="RSVP: Playhub email",
                       season_id="Defaults to the open invitational, e.g. S14")
async def invite_set_command(interaction: discord.Interaction, player: str,
                               status: app_commands.Choice[str] | None = None,
                               name: str | None = None, pronouns: str | None = None,
                               email: str | None = None, season_id: str | None = None):
    if not _is_admin(interaction):
        await interaction.response.send_message("❌ Admins only.", ephemeral=True)
        return
    details = {k: v.strip() for k, v in (('name', name), ('pronouns', pronouns), ('email', email))
               if v and v.strip()}
    if not status and not details:
        await interaction.response.send_message(
            "⚠️ Give a `status`, or RSVP details (`name`, `pronouns`, `email`).", ephemeral=True)
        return
    if 'email' in details and not _inv.valid_email(details['email']):
        await interaction.response.send_message(
            f"⚠️ `{details['email']}` doesn't look like an email address.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    sid = (season_id or '').strip().upper()
    if not sid:
        if len(_invite_meta) != 1:
            await interaction.followup.send(
                "⚠️ " + ("No invitational is open — pass `season_id`." if not _invite_meta else
                         f"More than one is open ({', '.join(_invite_meta)}) — pass `season_id`."),
                ephemeral=True)
            return
        sid = next(iter(_invite_meta))

    loop, guild, now = asyncio.get_running_loop(), interaction.guild, datetime.now(timezone.utc)
    try:
        async with _invite_lock:
            invites = await loop.run_in_executor(None, _inv.read_invites, sid)
            key = player.strip()
            m = re.fullmatch(r'<@!?(\d+)>', key)
            inv = (_invite_find(invites, int(m[1])) if m else
                   next((i for i in invites if i.playhub_id == key), None) or
                   next((i for i in invites if i.name.lower() == key.lower()), None))
            if not inv:
                await interaction.followup.send(f"⚠️ **{key}** isn't in `{_inv.tab_name(sid)}`.",
                                                ephemeral=True)
                return
            was = s = inv.status
            new, rsvp_err = [], None
            if status:
                s = inv.status = status.value
                if s == 'pending':
                    inv.responded, inv.defers, inv.reminded = None, 0, ''
                    inv.deadline = _inv.first_deadline(now, _invitational_date(sid)) if inv.on_discord else None
                    if inv.on_discord:
                        await _invite_grant(await _invite_channel(guild, sid), guild, inv)
                        inv.access_removed = None
                else:
                    inv.responded = now
                inv.note = _inv.add_note(inv.note, f"{was} → {s} by {interaction.user.display_name}")
                await _invite_write(sid, [inv])
                new = await _invite_fill(guild, sid, invites, now) if s in _inv.GONE else []
                await _invite_refresh_roster(guild, sid, invites)

            def _merge(rsvps):
                if details:
                    r = rsvps.get(inv.playhub_id) or _inv.Rsvp()
                    for k, v in details.items():
                        setattr(r, k, v)
                    r.updated = _inv.iso(now)
                    rsvps[inv.playhub_id] = r
            try:     # any status change can move them in or out of the accepted block
                await _rsvp_sync(sid, invites, _merge)
            except Exception as e:
                print(f"  ✗ /invite-set: RSVP tab write failed:\n{traceback.format_exc()}")
                rsvp_err = f"{type(e).__name__}: {e}"
    except Exception as e:
        print(f"  ✗ /invite-set failed:\n{traceback.format_exc()}")
        await interaction.followup.send(f"❌ `{type(e).__name__}: {e}`", ephemeral=True)
        return

    msg = (f"✅ #{inv.rank} **{inv.name}**: {was} → **{s}**." if status else
           f"✅ #{inv.rank} **{inv.name}** ({s}).")
    if details:
        msg += (f"\n❌ RSVP details not saved: `{rsvp_err}`" if rsvp_err else
                " RSVP: " + ", ".join(f"{k} set" for k in details) + ".")
        if s != 'accepted' and not rsvp_err:
            msg += " They're not accepted, so their row sits below the accepted block."
    elif rsvp_err:
        msg += f"\n⚠️ RSVP tab not updated: `{rsvp_err}`"
    if new:
        msg += " Invited next: " + ", ".join(f"#{i.rank} {i.name}" for i in new) + "."
    held = sum(i.status in _inv.HOLDING for i in invites)
    if held > _inv.INVITE_SIZE:
        msg += f"\n⚠️ {held} players now hold the {_inv.INVITE_SIZE} spots — a replacement already went out."
    await interaction.followup.send(msg, ephemeral=True)


# ═══════════════════════════════════════════════════════════════
# SLASH COMMANDS
# ═══════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════
# ETB DISCOUNT — /etb-discount
# ═══════════════════════════════════════════════════════════════

_ETB_DISCOUNT_CODE    = "ETBGTALORCANA"
_ETB_DISCOUNT_MIN_EVENTS = 3


def _etb_code_message(email: str) -> str:
    """The approval DM. Shared by the instant and mod-confirmed paths."""
    return (
        f"✅ **You're approved for the ETB GTA Lorcana discount!**\n\n"
        f"Discount code: `{_ETB_DISCOUNT_CODE}`\n"
        f"Shop: enterthebattlefield.ca\n\n"
        f"Your account ({email}) has been activated.\n"
        f"The code will work at checkout on your next visit."
    )


async def _apply_etb_approval(discord_id: int, discord_display_name: str,
                              playhub_id: str, rph_username: str, email: str,
                              count: int, customer_id) -> str | None:
    """
    The granting half of /etb-discount: Shopify whitelist, approval row,
    registry link.

    Split out so the instant path (caller already linked, so their Playhub ID is
    authoritative) and the mod-confirmed path (caller was unlinked, so a human
    vouched for the identity) share one implementation.

    Returns an error string if the Shopify whitelist failed, else None. The
    approval-row and registry writes are best-effort and only logged — the
    discount is already live in Shopify by then, so failing the caller would be
    a lie.
    """
    loop = asyncio.get_running_loop()

    if _shopify and _etb_price_rule_id and customer_id is not None:
        try:
            await loop.run_in_executor(
                None, _shopify.add_to_whitelist, _etb_price_rule_id, customer_id
            )
        except Exception as e:
            print(f"  ✗ /etb-discount add_to_whitelist failed for {rph_username}: {e}")
            return str(e)

    try:
        await loop.run_in_executor(
            None, append_etb_approval,
            str(discord_id), playhub_id, rph_username, email,
            datetime.now(timezone.utc).isoformat(), count,
        )
    except Exception as e:
        print(f"  ✗ /etb-discount ETB approval write failed for discord_id={discord_id}: {e}")

    try:
        await loop.run_in_executor(
            None, link_player,
            int(discord_id), discord_display_name, "etb-discount",
            playhub_id, rph_username,
        )
        print(f"  ✓ /etb-discount: linked {rph_username} (playhub_id={playhub_id}) → discord {discord_id}")
    except Exception as e:
        print(f"  ⚠ /etb-discount: Player Registry link failed for {rph_username}: {e}")

    return None


async def _post_etb_approval_request(interaction: discord.Interaction,
                                     playhub_id: str, rph_username: str,
                                     email: str, count: int, customer_id) -> bool:
    """
    Ask the mods to vouch for an unlinked caller before anything is granted.

    An unlinked caller offers nothing but a typed name, and RPH display names are
    public — so the name alone must not buy a discount or, worse, a registry link
    that would hand them another player's earned roles. Attendance is already
    verified by the time we get here; only the granting waits.

    Returns True if the prompt was posted.
    """
    guild  = interaction.guild or bot.get_guild(int(DISCORD_GUILD_ID))
    mod_ch = get_channel_by_id(guild, MOD_CHANNEL_ID) if guild and MOD_CHANNEL_ID else None
    if not mod_ch:
        print("  ⚠ /etb-discount: mod channel unavailable — cannot request approval")
        return False

    # How closely the caller's own Discord name resembles the name they claim.
    # Not a decision, just the first thing a mod would check by eye anyway.
    _member, score = fuzzy_match_member(rph_username, [interaction.user])

    msg = await mod_ch.send(embed=make_embed(
        title="🔐 ETB Discount — Identity Check",
        description=(
            f"**Discord:** {interaction.user.mention} (`{interaction.user.display_name}`)\n"
            f"**Claims to be:** {rph_username} (Playhub `{playhub_id}`)\n"
            f"**Events this season:** {count}\n"
            f"**Email:** {email}\n"
            f"**Name similarity:** {score:.0%}\n\n"
            f"This Discord account isn't linked to a Playhub ID yet. Approving "
            f"links it **and** grants the discount — so the linked player's "
            f"earned roles become theirs."
        ),
        colour=discord.Colour.yellow(),
    ), view=_etb_view())

    req = {
        'discord_id':   interaction.user.id,
        'discord_name': interaction.user.display_name,
        'playhub_id':   playhub_id,
        'rph_username': rph_username,
        'email':        email,
        'count':        count,
        'customer_id':  customer_id,
    }
    try:
        await asyncio.get_running_loop().run_in_executor(
            None, set_bot_state_key, f"{_ETB_PENDING_PREFIX}{msg.id}", json.dumps(req))
    except Exception as e:
        # Buttons with no request behind them would only tell the mod "already
        # handled" — take the prompt down and let the caller retry.
        print(f"  ✗ /etb-discount: couldn't save the pending request: {e}")
        try:
            await msg.delete()
        except discord.HTTPException:
            pass
        return False
    return True


# The pending request lives in Bot State under etb_pending:<message id>, so the
# buttons work across restarts. One custom_id for every prompt — the message ID
# says which request a click is for.
_ETB_PENDING_PREFIX = "etb_pending:"
_etb_busy: set[int] = set()   # prompt message IDs with a click in flight


def _etb_view() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(_EtbButton('approve', "Approve", discord.ButtonStyle.success))
    view.add_item(_EtbButton('deny', "Deny", discord.ButtonStyle.danger))
    return view


class _EtbButton(discord.ui.DynamicItem[discord.ui.Button],
                 template=r'etb:(?P<action>approve|deny)'):
    """Approve / Deny on an ETB identity check. Routed by custom_id."""

    def __init__(self, action: str, label: str = "…",
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary):
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"etb:{action}"))
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction,
                             item: discord.ui.Button, match: re.Match, /):
        return cls(match['action'], item.label, item.style)

    async def callback(self, interaction: discord.Interaction):
        await _etb_decide(interaction, self.action == 'approve')


def _etb_pending_requests(state: dict) -> dict[int, dict]:
    """{prompt message id: request} for every open ETB identity check in Bot State."""
    out = {}
    for key, raw in state.items():
        if not key.startswith(_ETB_PENDING_PREFIX):
            continue
        try:
            out[int(key[len(_ETB_PENDING_PREFIX):])] = json.loads(raw)
        except (ValueError, TypeError):
            print(f"  ⚠ Ignoring unreadable Bot State key {key}")
    return out


async def _etb_decide(interaction: discord.Interaction, approve: bool) -> None:
    if not _is_admin(interaction):
        await interaction.response.send_message("⚠️ Mods only.", ephemeral=True)
        return
    msg_id = interaction.message.id
    if msg_id in _etb_busy:
        await interaction.response.send_message("⏳ Still working on the last click.", ephemeral=True)
        return

    _etb_busy.add(msg_id)
    try:
        await interaction.response.defer()
        loop = asyncio.get_running_loop()
        key  = f"{_ETB_PENDING_PREFIX}{msg_id}"
        state = await loop.run_in_executor(None, lambda: load_bot_state(strict=True))
        req   = _etb_pending_requests(state).get(msg_id)
        if req is None:
            await interaction.message.edit(view=None)
            await interaction.followup.send("This request was already handled.", ephemeral=True)
            return
        # Claimed before acting, so a later click finds nothing to grant twice.
        await loop.run_in_executor(None, delete_bot_state_key, key)
        verdict = await _etb_resolve(req, approve, interaction.channel)
        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        if embed:
            embed.add_field(name="Decision",
                            value=f"{verdict} by {interaction.user.mention}", inline=False)
        await interaction.message.edit(embed=embed, view=None)
    except Exception as e:
        print(f"  ✗ ETB decision failed:\n{traceback.format_exc()}")
        await interaction.followup.send(f"❌ Failed: `{type(e).__name__}: {e}`", ephemeral=True)
    finally:
        _etb_busy.discard(msg_id)


async def _etb_resolve(req: dict, approve: bool, mod_ch) -> str:
    """Grant or deny one ETB request, tell the caller, and log it. Returns the verdict."""
    try:
        user = bot.get_user(req['discord_id']) or await bot.fetch_user(req['discord_id'])
    except Exception:
        user = None

    if not approve:
        if user:
            try:
                await user.send(
                    f"❌ Your ETB discount request for **{req['rph_username']}** "
                    f"wasn't approved.\n\n"
                    f"If that's genuinely your Playhub profile, ask a mod to link "
                    f"your Discord account, then apply again in #etb-discount."
                )
            except discord.Forbidden:
                pass
        if mod_ch:
            await mod_ch.send(embed=make_embed(
                title="❌ ETB Discount Denied",
                description=(
                    f"Denied <@{req['discord_id']}>'s claim on "
                    f"**{req['rph_username']}** (Playhub `{req['playhub_id']}`). "
                    f"Nothing was linked or granted."
                ),
                colour=discord.Colour.red()
            ))
        return "❌ Denied"

    err = await _apply_etb_approval(
        req['discord_id'], req['discord_name'],
        req['playhub_id'], req['rph_username'], req['email'],
        req['count'], req['customer_id'],
    )
    if err:
        if mod_ch:
            await mod_ch.send(embed=make_embed(
                title="⚠️ ETB Approval Failed",
                description=(
                    f"Shopify whitelist failed for <@{req['discord_id']}> "
                    f"(**{req['rph_username']}**).\n`{err}`\n\n"
                    f"Nothing was linked or granted — they'll need to apply again."
                ),
                colour=discord.Colour.red()
            ))
        return "⚠️ Approved, but Shopify failed"

    dm_ok = False
    if user:
        try:
            await user.send(_etb_code_message(req['email']))
            dm_ok = True
        except discord.Forbidden:
            pass

    if mod_ch:
        await mod_ch.send(embed=make_embed(
            title="✅ ETB Discount Approved",
            description=(
                f"**{req['rph_username']}** (Playhub `{req['playhub_id']}`) "
                f"→ <@{req['discord_id']}>\n"
                f"Linked, whitelisted, and "
                + ("DM'd the code."
                   if dm_ok else
                   "**DM failed** — their DMs are closed, so the code needs "
                   "passing on by hand.")
            ),
            colour=discord.Colour.green()
        ))
    return "✅ Approved"


# ── Applying: button / command → form → (pick yourself) → checks ──────────
#
# The #etb-discount how-to is a bot-posted message (text in discord/etb-discount.md,
# ID in Bot State under etb_post_msg_id) carrying a "Get my ETB discount" button.
# The button and /etb-discount both open the same form, so there is no command
# syntax to get wrong. A Play Hub name that doesn't resolve to exactly one player
# — a typo, or two players sharing it — gets a pick-yourself menu of this
# season's players rather than a refusal.

_ETB_POST_KEY   = "etb_post_msg_id"
_ETB_POST_FILE  = os.path.join(os.path.dirname(os.path.abspath(__file__)), "discord", "etb-discount.md")
_ETB_PICK_LIMIT = 10   # pick-yourself options shown for a name that matched nothing


class _EtbApplyButton(discord.ui.DynamicItem[discord.ui.Button], template=r'etb:apply'):
    """The button on the #etb-discount post. Routed by custom_id."""

    def __init__(self):
        super().__init__(discord.ui.Button(label="Get my ETB discount", emoji="🏪",
                                           style=discord.ButtonStyle.primary,
                                           custom_id="etb:apply"))

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction,
                             item: discord.ui.Button, match: re.Match, /):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_EtbModal())


class _EtbModal(discord.ui.Modal, title="ETB Community Discount"):
    email = discord.ui.TextInput(
        label="Email at enterthebattlefield.ca",
        placeholder="you@example.com",
        max_length=254,
    )
    rph_username = discord.ui.TextInput(
        label="Play Hub name (blank if already linked)",
        placeholder="As shown on tcg.ravensburgerplay.com",
        required=False,
        max_length=100,
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await _etb_flow(interaction, self.email.value.strip(),
                        self.rph_username.value.strip() or None)


class _EtbPickView(discord.ui.View):
    """
    Pick-yourself menu for a Play Hub name that didn't resolve to one player.

    In-memory with a timeout: it's an ephemeral reply to one person, so a restart
    costs them a re-run, nothing more. Picking still goes through the mod identity
    check for an unlinked caller — choosing a name proves no more than typing it.
    """

    def __init__(self, owner_id: int, email: str, options: list[tuple[str, str]]):
        super().__init__(timeout=600)
        self.owner_id = owner_id
        self.email    = email
        select = discord.ui.Select(
            placeholder="Which one is you?",
            options=[discord.SelectOption(label=f"{name} ({pid})"[:100], value=pid)
                     for pid, name in options],
        )
        select.callback = self._picked
        self.add_item(select)

    async def _picked(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("That menu isn't yours.", ephemeral=True)
            return
        pid = interaction.data['values'][0]
        await interaction.response.edit_message(content="🔎 Checking…", view=None)
        await _etb_flow(interaction, self.email, picked_id=pid)


def _etb_pick_options(name: str | None, candidate_ids: set[str]) -> list[tuple[str, str]]:
    """
    [(playhub_id, name)] to offer as pick-yourself choices: every player sharing
    the name if it matched several, else this season's closest names.
    """
    names = get_current_display_names()
    if candidate_ids:
        return [(pid, names.get(pid, name or pid)) for pid in sorted(candidate_ids)]
    if not name:
        return []
    scored = [(pid, n, _similarity(name, n)) for pid, n in names.items()]
    scored = [s for s in scored if s[2] >= FUZZY_LOW_CONFIDENCE]
    scored.sort(key=lambda s: s[2], reverse=True)
    return [(pid, n) for pid, n, _ in scored[:_ETB_PICK_LIMIT]]


@tree.command(name="etb-discount", description="Unlock the Enter the Battlefield community discount by verifying your GTA Lorcana event attendance")
async def etb_discount(interaction: discord.Interaction):
    await interaction.response.send_modal(_EtbModal())


@tree.command(name="etb-post", description="Post or refresh the #etb-discount how-to message and its button (mods only)")
async def etb_post(interaction: discord.Interaction):
    if not _is_admin(interaction):
        await interaction.response.send_message("⚠️ Mods only.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    loop = asyncio.get_running_loop()

    channel = get_channel_by_id(interaction.guild, ETB_DISCOUNT_CHANNEL_ID)
    if not channel:
        await interaction.followup.send(f"⚠️ Channel `{ETB_DISCOUNT_CHANNEL_ID}` not found.", ephemeral=True)
        return
    try:
        with open(_ETB_POST_FILE, encoding="utf-8") as f:
            text = f.read().strip()
    except OSError as e:
        await interaction.followup.send(f"❌ Couldn't read the post text: `{e}`", ephemeral=True)
        return

    view = discord.ui.View(timeout=None)
    view.add_item(_EtbApplyButton())
    # The text names the mods to contact — show the mentions, never ping them.
    quiet = discord.AllowedMentions.none()

    try:
        state = await loop.run_in_executor(None, lambda: load_bot_state(strict=True))
    except Exception as e:
        # Posting blind could duplicate the message — same rule as the digests.
        await interaction.followup.send(f"❌ Couldn't read Bot State: `{e}`", ephemeral=True)
        return

    old_id = state.get(_ETB_POST_KEY, '')
    if old_id.isdigit():
        try:
            msg = await channel.fetch_message(int(old_id))
            await msg.edit(content=text, view=view, allowed_mentions=quiet)
            await interaction.followup.send(f"✅ Updated the post in {channel.mention}.", ephemeral=True)
            return
        except discord.NotFound:
            pass  # deleted — post a fresh one below

    try:
        msg = await channel.send(text, view=view, allowed_mentions=quiet)
    except discord.Forbidden:
        await interaction.followup.send(_etb_post_forbidden(channel), ephemeral=True)
        return
    try:
        await loop.run_in_executor(None, set_bot_state_key, _ETB_POST_KEY, str(msg.id))
    except Exception as e:
        print(f"  ⚠ /etb-post: couldn't save the message ID: {e}")
        await interaction.followup.send(
            f"⚠️ Posted in {channel.mention}, but couldn't save its ID (`{e}`) — the next "
            f"`/etb-post` will post again instead of updating. Delete the extra one if so.",
            ephemeral=True)
        return
    await interaction.followup.send(
        f"✅ Posted in {channel.mention}. Delete any older how-to message there by hand.",
        ephemeral=True)


def _etb_post_forbidden(channel) -> str:
    return (f"❌ I can't post in {channel.mention}. Give the **GTA Lorcana Bot** role "
            f"View Channel, Send Messages and Embed Links there (Edit Channel → Permissions).")


# ═══════════════════════════════════════════════════════════════
# #LEAGUE-RULES — bot-owned posts, refreshed at rollover
# ═══════════════════════════════════════════════════════════════
#
# Three plain messages — FAQ, the season block, Tiebreakers — from
# discord/league-rules-post.md, split on its "=== next message ===" lines. Only the
# season block has placeholders, filled from the current season's Seasons tab row,
# venue included: the venue is read from column J, never worked out from odd/even
# season numbers, which went wrong in print before.
#
# The IDs live in Bot State (league_rules_msg_ids, '|'-joined, in channel order) so
# a refresh edits in place. Discord has no way to insert a message above another,
# so /league-rules-post reposts all three when any is gone; the rollover refresh
# only ever edits, and reports a missing post rather than reordering the channel.

_LEAGUE_RULES_KEY  = "league_rules_msg_ids"
_LEAGUE_RULES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "discord", "league-rules-post.md")
_LEAGUE_RULES_SPLIT = re.compile(r'^=== next message ===$', re.M)
_INVITATIONAL_TIME  = "12:00 PM ET"


def _long_date(iso: str | None, weekday: bool = False) -> str | None:
    """'2026-10-16' → 'October 16, 2026' (or 'Friday October 16, 2026'); None if blank."""
    if not iso:
        return None
    d = date.fromisoformat(iso)
    return (f"{d:%A} " if weekday else "") + f"{d:%B} {d.day}, {d.year}"


def _render_league_rules(row: dict | None, template: str) -> list[str]:
    """The three #league-rules messages for a Seasons tab row. Raises ValueError on a
    row the season block can't be written from."""
    if not row or not row.get('season_start') or not row.get('season_end'):
        raise ValueError(f"{(row or {}).get('season') or season.CURRENT_SEASON} "
                         f"has no season start/end in the Seasons tab")
    sc_start = row.get('set_champs_start')
    runs_into_sc = bool(sc_start) and sc_start <= row['season_end']
    when = _long_date(row.get('invitational_date'), weekday=True)
    fields = {
        'season_number':      row['season'].lstrip('S'),
        'set_name':           row.get('set_name') or "TBA",
        'season_start':       _long_date(row['season_start']),
        'season_end':         _long_date(row['season_end']),
        'set_champs_note':    ("\nNote: This season runs into Set Champs season. Locals and weeklies "
                               "during that period still count — Set Champs events themselves do not.\n"
                               if runs_into_sc else ""),
        'invitational_venue': row.get('invitational_venue') or "Venue TBA",
        'invitational_when':  f"{when} at {_INVITATIONAL_TIME}" if when else "Date TBA",
    }
    messages = [part.strip().format(**fields) for part in _LEAGUE_RULES_SPLIT.split(template)]
    # Discord runs consecutive messages from one author together, and strips trailing
    # blank lines — a last line holding only a zero-width space survives, as a gap.
    messages = [m + "\n​" for m in messages[:-1]] + messages[-1:]
    too_long = [i + 1 for i, m in enumerate(messages) if len(m) > 2000]
    if too_long:
        raise ValueError(f"message(s) {too_long} over Discord's 2,000 characters")
    return messages


async def _refresh_league_rules(guild: discord.Guild, repost: bool) -> str:
    """
    Bring #league-rules in line with the current season. Returns a one-line outcome.

    repost: when any of the posts is missing, delete the rest and post all three in
    order (/league-rules-post). Without it a missing post is reported, not fixed —
    the rollover path must never reorder the channel on its own.
    Raises on anything that leaves the posts unrefreshed.
    """
    loop = asyncio.get_running_loop()
    channel = get_channel_by_id(guild, LEAGUE_RULES_CHANNEL_ID)
    if not channel:
        raise RuntimeError(f"channel `{LEAGUE_RULES_CHANNEL_ID}` not found")
    with open(_LEAGUE_RULES_FILE, encoding="utf-8") as f:
        messages = _render_league_rules(season.CURRENT, f.read())

    # strict: posting blind could duplicate the posts — same rule as the digests.
    state   = await loop.run_in_executor(None, lambda: load_bot_state(strict=True))
    old_ids = [int(x) for x in state.get(_LEAGUE_RULES_KEY, '').split('|') if x.isdigit()]
    # The text mentions the organiser and a channel — show them, never ping.
    quiet = discord.AllowedMentions.none()

    existing = []
    for mid in old_ids:
        try:
            existing.append(await channel.fetch_message(mid))
        except discord.NotFound:
            pass
    if len(old_ids) == len(messages) and len(existing) == len(messages):
        for msg, text in zip(existing, messages):
            if msg.content != text:
                await msg.edit(content=text, allowed_mentions=quiet)
        return f"✅ #league-rules updated for {season.CURRENT_SEASON}."
    if not repost:
        raise RuntimeError(f"{len(messages) - len(existing)} of its {len(messages)} posts "
                           f"missing — run /league-rules-post to repost them")

    for msg in existing:
        await msg.delete()
    new_ids = [(await channel.send(text, allowed_mentions=quiet)).id for text in messages]
    try:
        await loop.run_in_executor(None, set_bot_state_key, _LEAGUE_RULES_KEY,
                                   '|'.join(str(i) for i in new_ids))
    except Exception as e:
        print(f"  ⚠ league-rules: couldn't save the message IDs {new_ids}: {e}")
        return (f"⚠️ Posted in {channel.mention}, but couldn't save the message IDs (`{e}`) — "
                f"the next refresh will post again. Delete the extra copies if so.")
    return f"✅ Posted {len(new_ids)} messages in {channel.mention} for {season.CURRENT_SEASON}."


@tree.command(name="league-rules-post",
              description="Post or refresh the #league-rules messages from the Seasons tab (mods only)")
async def league_rules_post(interaction: discord.Interaction):
    if not _is_admin(interaction):
        await interaction.response.send_message("⚠️ Mods only.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    # Pick up a venue or date typed into the tab since the last load.
    await _reload_season(asyncio.get_running_loop())
    try:
        reply = await _refresh_league_rules(interaction.guild, repost=True)
    except discord.Forbidden:
        channel = get_channel_by_id(interaction.guild, LEAGUE_RULES_CHANNEL_ID)
        reply = _etb_post_forbidden(channel) if channel else "❌ Missing permissions."
    except Exception as e:
        print(f"  ✗ /league-rules-post failed:\n{traceback.format_exc()}")
        reply = f"❌ #league-rules not updated: `{e}`"
    await interaction.followup.send(reply, ephemeral=True)


async def _etb_flow(interaction: discord.Interaction, email: str,
                    rph_username: str | None = None, picked_id: str | None = None):
    """
    Everything after the form. The interaction has already been responded to —
    every reply here is an ephemeral followup.

    picked_id: the Playhub ID chosen from the pick-yourself menu. It stands in for
    the typed name, not for a link: an unlinked caller still needs a mod.
    """
    loop     = asyncio.get_running_loop()
    discord_id = str(interaction.user.id)

    # ── Step 1: Resolve identity to a Playhub ID ─────────────────────────────────
    #
    # The typed name is only a hint. If this Discord account is already linked,
    # its Playhub ID wins and the name is ignored outright — a linked caller then
    # cannot claim someone else's attendance record no matter what they type.
    registry = []
    known_id = None
    try:
        registry = await loop.run_in_executor(None, get_player_registry)
        known_id = next(
            (e['playhub_id'] for e in registry
             if e['discord_id'] == interaction.user.id and e['playhub_id']),
            None,
        )
    except Exception as e:
        # Non-fatal — fall back to resolving by name below.
        print(f"  ⚠ /etb-discount registry lookup failed, falling back to name: {e}")

    claim_id = known_id or picked_id
    if not claim_id and not rph_username:
        await interaction.followup.send(
            "Your Discord account isn't linked to a Play Hub profile yet, so we need "
            "your **Play Hub name** — apply again and fill in that box too.",
            ephemeral=True,
        )
        return

    try:
        lookup = await loop.run_in_executor(
            None, lookup_player_standings, rph_username, claim_id
        )
    except Exception as e:
        print(f"  ✗ /etb-discount standings lookup failed: {e}")
        await interaction.followup.send(
            "⚠️ Couldn't reach the standings sheet right now — please try again in a moment.",
            ephemeral=True,
        )
        return

    # The name matched no one (usually a typo) or several players: let them pick
    # themselves rather than refuse or guess.
    if not lookup['playhub_id']:
        try:
            options = await loop.run_in_executor(
                None, _etb_pick_options, rph_username, lookup['candidate_ids'])
        except Exception as e:
            print(f"  ⚠ /etb-discount pick options failed: {e}")
            options = []
        if options:
            shared = len(lookup['candidate_ids']) > 1
            await interaction.followup.send(
                (f"More than one player has used **{rph_username}** this season — "
                 if shared else
                 f"We couldn't find **{rph_username}** exactly in {season.CURRENT_SEASON} results — ")
                + "pick yourself:",
                view=_EtbPickView(interaction.user.id, email, options),
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                f"❌ We couldn't find a player named **{rph_username}** in "
                f"{season.CURRENT_SEASON} results.\n"
                f"Check the spelling against your name on tcg.ravensburgerplay.com.",
                ephemeral=True,
            )
        return

    playhub_id   = lookup['playhub_id']
    count        = lookup['count']
    # Canonical name from standings beats whatever was typed.
    rph_username = lookup['display_name'] or rph_username or playhub_id

    # This Playhub ID already belongs to someone else's Discord account.
    owner = next(
        (e for e in registry
         if e['playhub_id'] and e['playhub_id'] == playhub_id and e['discord_id']),
        None,
    )
    if owner and owner['discord_id'] != interaction.user.id:
        print(f"  ⚠ /etb-discount: {interaction.user} claimed playhub_id={playhub_id} "
              f"owned by discord {owner['discord_id']}")
        try:
            ryan = await bot.fetch_user(BOT_CONTACT_USER_ID)
            await ryan.send(
                f"⚠️ /etb-discount ownership conflict — {interaction.user} "
                f"(`{interaction.user.id}`) claimed Playhub `{playhub_id}` "
                f"(**{rph_username}**), already linked to <@{owner['discord_id']}>."
            )
        except Exception:
            pass
        await interaction.followup.send(
            f"⚠️ **{rph_username}** is already linked to a different Discord account.\n"
            f"If that's you, ask a mod to sort it out — we've flagged it for review.",
            ephemeral=True,
        )
        return

    if count < _ETB_DISCOUNT_MIN_EVENTS:
        await interaction.followup.send(
            f'❌ You need at least {_ETB_DISCOUNT_MIN_EVENTS} GTA Lorcana events this season to qualify.\n'
            f'We found {count} event(s) on your record for {season.CURRENT_SEASON}.\n'
            f'Keep playing and try again after your next event!',
            ephemeral=True,
        )
        return

    # ── Step 3: Already approved check (ETB Approvals sheet) ──
    try:
        existing = await loop.run_in_executor(None, get_etb_approval, discord_id)
    except Exception as e:
        print(f"  ✗ /etb-discount ETB approval lookup failed: {e}")
        await interaction.followup.send(
            "⚠️ Couldn't reach the approvals sheet right now — please try again in a moment.",
            ephemeral=True,
        )
        return

    if existing:
        approved_dt  = datetime.fromisoformat(existing['approved_at'])
        approved_str = approved_dt.strftime('%b %-d, %Y')
        await interaction.followup.send(
            f"You're already approved! 🎉\n"
            f"Use code `{_ETB_DISCOUNT_CODE}` at enterthebattlefield.ca\n"
            f"(Approved on {approved_str})",
            ephemeral=True,
        )
        return

    # ── Steps 4 & 5: Shopify customer lookup + whitelist check ─
    customer = None

    if _shopify and _etb_price_rule_id:
        try:
            customer = await loop.run_in_executor(None, _shopify.lookup_customer_by_email, email)
        except Exception as e:
            print(f"  ✗ /etb-discount Shopify lookup failed: {e}")
            await interaction.followup.send(
                "⚠️ Couldn't reach the Shopify API right now — please try again in a moment.",
                ephemeral=True,
            )
            return

        if customer is None:
            await interaction.followup.send(
                f'❌ That email isn\'t registered at enterthebattlefield.ca.\n'
                f'Create an account at enterthebattlefield.ca first, then apply again.',
                ephemeral=True,
            )
            return

        # Step 5: already whitelisted in Shopify — recover Bot State and confirm
        try:
            already = await loop.run_in_executor(
                None, _shopify.is_whitelisted, _etb_price_rule_id, customer['id']
            )
        except Exception as e:
            print(f"  ✗ /etb-discount whitelist check failed: {e}")
            already = False  # safe to proceed — worst case we add them again (no-op)

        if already:
            # Recover the missing Bot State row — but only for a linked caller,
            # whose Playhub ID is authoritative. From an unlinked one the name is
            # still just a claim, and this row is the audit trail. The whitelist
            # is theirs either way: it was found by their own email, not the name.
            if known_id:
                try:
                    await loop.run_in_executor(
                        None, append_etb_approval,
                        discord_id, playhub_id, rph_username, email,
                        datetime.now(timezone.utc).isoformat(), count,
                    )
                except Exception as e:
                    print(f"  ✗ /etb-discount ETB approval write failed (recovery): {e}")
            await interaction.followup.send(
                f"You're already approved! 🎉\n"
                f"Use code `{_ETB_DISCOUNT_CODE}` at enterthebattlefield.ca",
                ephemeral=True,
            )
            return
    else:
        print(f"  ⚠ /etb-discount: Shopify not configured — skipping Steps 4–6 for {rph_username}")

    # ── Identity gate: unlinked callers need a mod to vouch ────
    #
    # Everything above only reads — attendance, Shopify account, prior approval
    # — so nothing has been granted yet. A caller already bound to a Playhub ID
    # proved that identity when they were linked, so they carry straight on.
    # Anyone else has offered nothing but a public display name, and that must
    # buy neither the discount nor a registry link.
    if not known_id:
        try:
            open_requests = _etb_pending_requests(await loop.run_in_executor(None, load_bot_state))
        except Exception:
            open_requests = {}
        if any(r.get('discord_id') == interaction.user.id for r in open_requests.values()):
            await interaction.followup.send(
                "🕓 You already have a request waiting on a mod — hang tight, "
                "you'll get a DM as soon as it's reviewed.",
                ephemeral=True,
            )
            return

        posted = await _post_etb_approval_request(
            interaction, playhub_id, rph_username, email, count,
            customer['id'] if customer else None,
        )
        if posted:
            await interaction.followup.send(
                f"🔎 We found **{count}** {season.CURRENT_SEASON} events for "
                f"**{rph_username}** — nice work.\n\n"
                f"Your Discord account isn't linked to a Playhub profile yet, so a "
                f"mod needs to confirm it's you. You'll get a DM confirming your "
                f"approval as soon as they do.",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                "⚠️ Couldn't reach the mods right now — please try again in a moment.",
                ephemeral=True,
            )
        return

    # ── Steps 6 & 7: Whitelist, record approval, refresh the link ─
    err = await _apply_etb_approval(
        interaction.user.id, interaction.user.display_name,
        playhub_id, rph_username, email, count,
        customer['id'] if customer else None,
    )
    if err:
        try:
            ryan = await bot.fetch_user(BOT_CONTACT_USER_ID)
            await ryan.send(
                f"⚠️ /etb-discount Shopify whitelist failed for {interaction.user} "
                f"(rph: {rph_username})\nError: {err}"
            )
        except Exception:
            pass
        await interaction.followup.send(
            "⚠️ Something went wrong on our end — Ryan has been notified and will\n"
            "approve you manually shortly. Sorry for the inconvenience!",
            ephemeral=True,
        )
        return

    try:
        await interaction.user.send(_etb_code_message(email))
        await interaction.followup.send(
            "✅ You're approved! Check your DMs for the discount code.",
            ephemeral=True,
        )
    except discord.Forbidden:
        # DMs disabled — send the code ephemerally instead
        await interaction.followup.send(_etb_code_message(email), ephemeral=True)


# ── /recheck ──────────────────────────────────────────────────

async def _find_and_reprocess_missed_threads(
        guild: discord.Guild,
        after_date: datetime = None,
        startup: bool = False,
) -> tuple[int, int]:
    """
    Scan all threads in #results-reporting and reprocess any without a ✅ reaction.
    Returns (found, total) — number of missed threads and total threads scanned.

    startup=True enables crash-loop prevention:
      - Threads already attempted this boot (tracked in Bot State as
        'recheck:<thread_id>') are skipped, the bot adds ❌ and pings the admin
        instead of retrying indefinitely.
      - On success, the Bot State entry is cleared.
      - On failure, the entry is left so the next restart also skips it.

    # TODO: When white-labelling, replace Bot State sheet tracking with a proper
    # database (per-guild, per-thread retry counters). The sheet works for a
    # single server but won't handle concurrent multi-server writes safely.
    """
    forum = guild.get_channel(CHANNELS["results_reporting"])
    if not forum:
        return 0, 0

    threads = list(forum.threads)
    async for thread in forum.archived_threads(limit=None):
        if thread not in threads:
            threads.append(thread)

    if after_date:
        threads = [t for t in threads if t.created_at and t.created_at >= after_date]

    # Load existing recheck guard keys once up front (both modes): startup uses
    # them to skip crash-looping threads; manual recheck uses them to clear any
    # lingering guard key on success.
    loop = asyncio.get_running_loop()
    state = await loop.run_in_executor(None, load_bot_state)
    attempted_keys = {k for k in state if k.startswith('recheck:')}

    missed = []
    for thread in threads:
        try:
            starter_msg = await thread.fetch_message(thread.id)
        except Exception:
            continue
        bot_reactions = {r.emoji for r in starter_msg.reactions if r.me}
        if "✅" not in bot_reactions:
            missed.append((thread, starter_msg))

    for thread, starter_msg in missed:
        state_key = f'recheck:{thread.id}'

        if startup and state_key in attempted_keys:
            # Already tried this thread on a previous boot and it crashed us.
            # Skip it, add ❌, ping the admin — don't retry.
            print(f"  ⛔ Startup recheck: skipping '{thread.name}' — previously caused a crash, pinging admin")
            try:
                await starter_msg.add_reaction("❌")
            except Exception:
                pass
            try:
                await thread.send(
                    embed=make_embed(
                        title="❌ Processing Failed",
                        description=(
                            f"This thread failed to process on a previous bot restart and was skipped "
                            f"to prevent a crash loop.\n"
                            f"{' '.join(f'<@{uid}>' for uid in ADMIN_USER_IDS)} Manual intervention required."
                        ),
                        colour=discord.Colour.red()
                    )
                )
            except Exception:
                pass
            continue

        if startup:
            # Mark as attempted before trying — if we OOM mid-process the key
            # will already be set when the bot restarts, preventing a loop.
            # If the guard cannot be written, skip the thread: processing it
            # unguarded is what the guard exists to prevent.
            try:
                await loop.run_in_executor(None, set_bot_state_key, state_key, '1')
            except Exception as e:
                print(f"  ⚠ Startup recheck: could not set the crash-loop guard "
                      f"for '{thread.name}': {e} — skipping this thread")
                continue

        print(f"  🔄 {'Startup recheck' if startup else 'Rechecking'} missed thread: '{thread.name}'")
        await thread.join()
        success = await run_results_reporting_pipeline(thread, starter_msg, is_retry=False)

        if success and (startup or state_key in attempted_keys):
            # Completed cleanly — remove the guard key so it doesn't linger.
            # startup: clears the key we just set. manual: clears a stale key
            # left by a prior failed startup attempt (only when one exists, so
            # ordinary threads don't trigger a needless Bot State write).
            await loop.run_in_executor(None, delete_bot_state_key, state_key)

    return len(missed), len(threads)


@tree.command(name="recheck",
              description="Reprocess any unhandled threads in #results-reporting (admins only)")
@app_commands.describe(
    after="Only recheck threads created on or after this date (YYYY-MM-DD). Leave blank to check all.")
async def recheck(interaction: discord.Interaction, after: str = ""):
    """
    Scans all threads in the results-reporting forum channel.
    Any thread without a ✅ or ❌ reaction from the bot is reprocessed.
    """
    await interaction.response.defer(ephemeral=True)

    if not _is_admin(interaction):
        await interaction.followup.send("⚠️ Admins only.", ephemeral=True)
        return

    after_date = None
    if after:
        try:
            after_date = datetime.strptime(after, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            await interaction.followup.send(
                "⚠️ Invalid date format. Use YYYY-MM-DD (e.g. `2025-01-15`).", ephemeral=True
            )
            return

    forum = interaction.guild.get_channel(CHANNELS["results_reporting"])
    if not forum:
        await interaction.followup.send(
            f"⚠️ Could not find forum channel `{_ch('results_reporting')}`.", ephemeral=True
        )
        return

    await interaction.followup.send(
        embed=make_embed(
            title="🔄 Rechecking...",
            description="Scanning for unprocessed threads...",
            colour=discord.Colour.blurple()
        ),
        ephemeral=True
    )

    missed, total = await _find_and_reprocess_missed_threads(interaction.guild, after_date)

    if missed == 0:
        await interaction.followup.send(
            embed=make_embed(
                title="✅ All caught up!",
                description=f"All {total} thread(s) in `{_ch('results_reporting')}` have already been processed.",
                colour=discord.Colour.green()
            ),
            ephemeral=True
        )
    else:
        await interaction.followup.send(
            embed=make_embed(
                title="✦ Recheck Complete",
                description=f"Finished processing {missed} missed thread(s) out of {total} total.",
                colour=discord.Colour.gold()
            ),
            ephemeral=True
        )


# ── /link ─────────────────────────────────────────────────────
#
# With a member, links directly — after a confirm step if that member is already
# linked to another Playhub ID, so a second account is never added by a slip.
# Without one, posts the player's suggestion message to the mod channel, whose
# buttons only offer unlinked members.
@tree.command(name="link", description="Link a Discord member to a Playhub player (mods only)")
@app_commands.describe(identifier="Playhub ID (preferred) — or a display name, which must match exactly one player",
                       member="Discord member — leave out to post a suggestion with the closest matches")
async def link_command(interaction: discord.Interaction, identifier: str,
                       member: discord.Member | None = None):
    if not _is_admin(interaction):
        await interaction.response.send_message("⚠️ Mods only.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    loop = asyncio.get_running_loop()

    # Strip surrounding quotes in case the name was wrapped in them.
    identifier = identifier.strip().strip('"').strip("'")

    registry = await loop.run_in_executor(None, get_player_registry)

    # ── Resolve the identifier to a Playhub ID ───────────────────────────────
    #
    # The ID is what the link is keyed on; a name is only a lookup convenience
    # and must resolve to exactly one player. Previously an unmatched name fell
    # through to creating a fresh row with no Playhub ID — 14 of the registry's
    # ID-less linked rows came in that way, and none of them can ever be matched
    # by ID afterwards. A name that resolves to nothing is now refused.
    playhub_name = None
    if identifier.isdigit():
        playhub_id = identifier
        # A bare ID is trusted even if unseen — mods read these straight off RPH
        # for a player who has not appeared in standings yet. Prefer the current
        # standings name so linking by ID also carries a rename through to the
        # registry; fall back to whatever the row already holds.
        try:
            found = await loop.run_in_executor(
                None, lookup_player_standings, None, playhub_id
            )
            playhub_name = found['display_name']
        except Exception as e:
            print(f"  ⚠ /link: standings lookup failed for id {playhub_id}: {e}")
        if not playhub_name:
            known = next((e for e in registry if e['playhub_id'] == playhub_id), None)
            playhub_name = (known['playhub_name'] or None) if known else None
    else:
        candidates: dict[str, str] = {}   # playhub_id -> best-known name
        for e in registry:
            if e['playhub_id'] and e['playhub_name'].lower() == identifier.lower():
                candidates[e['playhub_id']] = e['playhub_name']
        try:
            found = await loop.run_in_executor(
                None, lookup_player_standings, identifier, None
            )
            for pid in found['candidate_ids']:
                candidates.setdefault(pid, found['display_name'] or identifier)
        except Exception as e:
            print(f"  ⚠ /link: standings lookup failed for {identifier!r}: {e}")

        if not candidates:
            await interaction.followup.send(
                f"❌ No player found matching **{identifier}**.\n"
                f"Check the spelling against tcg.ravensburgerplay.com, or pass the "
                f"numeric Playhub ID instead — the mod-channel suggestions include it.",
                ephemeral=True,
            )
            return
        if len(candidates) > 1:
            listed = "\n".join(f"• `{pid}` — {nm}" for pid, nm in sorted(candidates.items()))
            await interaction.followup.send(
                f"⚠️ **{identifier}** matches more than one Playhub player:\n{listed}\n\n"
                f"Re-run `/link` with the correct ID.",
                ephemeral=True,
            )
            return

        playhub_id, playhub_name = next(iter(candidates.items()))

    row = next((e for e in registry if e['playhub_id'] == playhub_id), None)

    if member is None:
        await interaction.followup.send(
            await _suggest_for_player(interaction, registry, row, playhub_id, playhub_name),
            ephemeral=True,
        )
        return

    # ── Refuse if that Playhub ID belongs to a different Discord account ─────
    if row and row['discord_id'] and row['discord_id'] != member.id:
        await interaction.followup.send(
            f"⚠️ Playhub ID `{playhub_id}` is already linked to <@{row['discord_id']}>.",
            ephemeral=True
        )
        return

    # ── A second Playhub ID for the same member is allowed, but confirmed ────
    other_ids = [e['playhub_id'] or '(no ID)' for e in registry
                 if e['discord_id'] == member.id and e['playhub_id'] != playhub_id]
    if other_ids:
        listed = ", ".join(f"`{pid}`" for pid in other_ids)
        await interaction.followup.send(
            f"⚠️ {member.mention} is already linked to Playhub {listed}.\n"
            f"Link `{playhub_id}` to them as a **second account**?",
            view=_LinkConfirmView(interaction.user.id, member, playhub_id, playhub_name),
            ephemeral=True,
        )
        return

    await interaction.followup.send(
        await _manual_link(interaction, member, playhub_id, playhub_name), ephemeral=True
    )


async def _suggest_for_player(interaction: discord.Interaction, registry: list[dict],
                              row: dict | None, playhub_id: str,
                              playhub_name: str | None) -> str:
    """/link with no member: (re)post the player's suggestion. Returns the reply for the mod."""
    if row and row['discord_id']:
        return f"ℹ️ Playhub ID `{playhub_id}` is already linked to <@{row['discord_id']}>."
    mod_ch = get_channel_by_id(interaction.guild, MOD_CHANNEL_ID) if MOD_CHANNEL_ID else None
    if not mod_ch:
        return "❌ Mod channel not found."

    # Replace an open suggestion rather than leave two up for the same player.
    _state, old_id = suggestion_state(row)
    if old_id:
        try:
            await (await mod_ch.fetch_message(old_id)).delete()
        except discord.HTTPException:
            pass

    # An ID never seen in standings has no name to match members against.
    matches = (fuzzy_top_members(playhub_name, _unlinked_members(interaction.guild, registry))
               if playhub_name else [])
    await _post_link_suggestion(mod_ch, playhub_id, playhub_name or f"Playhub {playhub_id}",
                                matches, f"Requested by {interaction.user.mention} via `/link`.")
    return f"📨 Suggestion for `{playhub_id}` posted in {mod_ch.mention}."


async def _manual_link(interaction: discord.Interaction, member: discord.Member,
                       playhub_id: str, playhub_name: str | None) -> str:
    """Write a /link to the registry and grant its recorded roles. Returns the mod's reply."""
    loop = asyncio.get_running_loop()
    async with _sheet_lock:
        role_seasons = await loop.run_in_executor(
            None, link_player,
            member.id, member.display_name,
            f'manual:{interaction.user.display_name}',
            playhub_id, playhub_name,
        )

    # Apply whatever the registry already records for them.
    added, _failed = await _assign_recorded_roles(
        interaction.guild, member, role_seasons, "link-command"
    )

    # Always a resolved ID now; the name is shown alongside when we know it.
    id_str = f"ID `{playhub_id}`" + (f" (**{playhub_name}**)" if playhub_name else "")
    roles_str = f"\nRoles assigned: {_fmt_roles(added)}" if added else ""
    mod_ch = get_channel_by_id(interaction.guild, MOD_CHANNEL_ID)
    if mod_ch:
        await mod_ch.send(embed=make_embed(
            title="🔗 Manual Link Added",
            description=(
                f"{member.mention} → Playhub {id_str}\n"
                f"Linked by {interaction.user.mention}"
                + (f"\nRoles assigned: {_fmt_roles(added)}" if added else "")
            ),
            colour=discord.Colour.green()
        ))
    return f"✅ Linked **{member.display_name}** → Playhub {id_str}{roles_str}"


class _LinkConfirmView(discord.ui.View):
    """Confirm/Cancel for /link onto a member who already has a Playhub ID.

    In-memory, unlike the suggestion buttons: it hangs off the mod's own ephemeral
    reply, and if a restart drops it they just run /link again.
    """

    def __init__(self, mod_id: int, member: discord.Member,
                 playhub_id: str, playhub_name: str | None):
        super().__init__(timeout=300)
        self.mod_id       = mod_id
        self.member       = member
        self.playhub_id   = playhub_id
        self.playhub_name = playhub_name

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.mod_id

    @discord.ui.button(label="Link as second account", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="⏳ Linking…", view=None)
        # Someone may have linked this ID while the prompt sat open.
        registry = await asyncio.get_running_loop().run_in_executor(None, get_player_registry)
        row = next((e for e in registry if e['playhub_id'] == self.playhub_id), None)
        if row and row['discord_id'] and row['discord_id'] != self.member.id:
            reply = f"⚠️ Playhub ID `{self.playhub_id}` was linked to <@{row['discord_id']}> meanwhile."
        else:
            reply = await _manual_link(interaction, self.member, self.playhub_id, self.playhub_name)
        await interaction.edit_original_response(content=reply)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="✖ Not linked.", view=None)


# ── Rare / Uncommon recording (season-close checklist) ────────
#
# Recording writes the season into registry columns I and J; granting the
# Discord roles is _assign_all_from_registry, run straight after by the same
# button. The registry stays the single source of truth for who has earned what.
def _rare_uncommon_earners(season_id: str) -> list[dict]:
    """
    Rare/Uncommon earners from a season's leaderboard: [{'id', 'name', 'roles'}].

    Reads `<season_id> Leaderboard` by name rather than season.LEADERBOARD_RANGE_NAME,
    so the season-close checklist can preview a season that is no longer current.
    """
    lb_data = _gs.get_values(LEAGUE_SPREADSHEET_ID, f"{season_id} Leaderboard!A2:E")
    leaderboard_rows = lb_data.get('values', [])

    # Layout: A=rank, B=Player ID, C=Name, D=Points, E=Events Attended.
    # Player ID is the stable key — RPH display names change over time, so we
    # match players to the registry by ID (name only as a fallback).
    earners_meta = []
    seen = set()
    for row in leaderboard_rows:
        if len(row) < 3:
            continue
        try:
            rank = int(row[0])
        except (ValueError, IndexError):
            continue
        playhub_id  = row[1].strip() if len(row) > 1 else ''
        player_name = row[2].strip() if len(row) > 2 else ''
        try:
            events_played = int(row[4]) if len(row) > 4 and row[4] else 0
        except ValueError:
            events_played = 0
        earned = compute_earned_roles(rank, events_played)
        if not earned:
            continue
        key = playhub_id or player_name.lower()   # collapse duplicate rows (e.g. a mid-season rename)
        if key in seen:
            continue
        seen.add(key)
        earners_meta.append({
            'id':    playhub_id,
            'name':  player_name,
            'roles': {r: season_id for r in earned},
        })
    return earners_meta


async def _record_rare_and_uncommon(guild: discord.Guild, season_id: str, loop,
                                    channel_id: int = SEASON_CLOSE_CHANNEL_ID) -> dict:
    """
    Record a season's Rare/Uncommon earners into the registry and mark the season
    recorded. Run by the season-close checklist's Record & assign button.

    Records only — granting the Discord roles is _assign_all_from_registry.
    Returns {'recorded': n, 'unlinked': [names], 'merged': n}. Raises on a failed
    registry write, and nothing is marked in that case.
    """
    earners_meta = await loop.run_in_executor(None, _rare_uncommon_earners, season_id)

    if earners_meta:
        # Batch-upsert all role changes in one registry read + one API write.
        # Pass the Playhub ID so the registry matches by stable ID, not display name.
        #
        # prefer_earliest: running seasons in order, this never fires — the season
        # being recorded is always later than what is stored, so a populated cell
        # is kept either way. It matters when an old season is recorded late, e.g.
        # repointing CURRENT_SEASON to fix data that was missed. Blank-only would
        # keep whatever later season got there first and permanently misattribute
        # the role; earliest-wins corrects it. Same rule the invitational path uses.
        earners = [(m['name'], m['roles'], m['id'] or None) for m in earners_meta]
        await loop.run_in_executor(
            None, lambda: batch_upsert_player_roles(earners, prefer_earliest=True)
        )

    # Marked even when nothing was stamped: a season whose earners all hold their
    # roles from an earlier season leaves no trace in the registry, and this marker
    # is then the only evidence it was recorded at all.
    await _season_close_mark(season_id, rare_uncommon=_now_et().date().isoformat(),
                             rare_uncommon_n=len(earners_meta))

    if not earners_meta:
        return {'recorded': 0, 'unlinked': [], 'merged': 0}

    # Read the registry back to report coverage, and collapse any duplicate
    # rows for the players just recorded (same Playhub account linked twice —
    # two Playhub IDs on one Discord ID are kept apart, see _merge_groups).
    # Only fires where the snapshot already shows a duplicate, so there is no
    # full registry read per player.
    registry = await loop.run_in_executor(None, get_player_registry)
    registry_by_id   = {r['playhub_id']: r for r in registry if r['playhub_id']}
    registry_by_name = {r['playhub_name'].lower(): r for r in registry}

    unlinked = []                            # earners with no Discord link yet
    matched_discord_ids: set[int] = set()
    for m in earners_meta:
        reg_entry = registry_by_id.get(m['id']) if m['id'] else None
        if reg_entry is None:
            reg_entry = registry_by_name.get(m['name'].lower())
        if reg_entry and reg_entry['discord_id']:
            matched_discord_ids.add(reg_entry['discord_id'])
        else:
            unlinked.append(m['name'])

    dup_counts: dict[int, int] = {}
    for r in registry:
        if r['discord_id']:
            dup_counts[r['discord_id']] = dup_counts.get(r['discord_id'], 0) + 1
    merged = 0
    for did in matched_discord_ids:
        if dup_counts.get(did, 0) > 1:
            try:
                merged += await loop.run_in_executor(None, _merge_duplicate_rows, did)
            except Exception as e:
                print(f"  ⚠ record-rare-and-uncommon: dedupe failed for discord_id {did}: {e}")

    mod_ch = get_channel_by_id(guild, channel_id) if guild else None
    if mod_ch:
        lines = [f"Recorded **{len(earners_meta)}** player(s) for **{season_id}**."]
        if unlinked:
            lines.append(f"\n**Earned roles but not yet linked ({len(unlinked)}):**")
            lines.extend(f"• {name}" for name in unlinked[:20])
            if len(unlinked) > 20:
                lines.append(f"  *(and {len(unlinked) - 20} more)*")
        await mod_ch.send(embed=make_embed(
            title=f"Rare/Uncommon Recorded — {season_id}",
            description="\n".join(lines),
            colour=discord.Colour.gold()
        ))

    return {'recorded': len(earners_meta), 'unlinked': unlinked, 'merged': merged}


async def _invitational_finishers(guild: discord.Guild, event_id: str) -> tuple[dict | None, str]:
    """
    An invitational's winner and ranks 2–8, resolved to Discord members.
    Returns ({'event_name', 'legendary', 'super_rare', 'registry'}, '') or (None, error).

    The preview and the Confirm click both call this, so the click records what
    the event and registry say at that moment — nothing is carried in memory
    between them, and a finisher linked in the meantime is recorded as linked.
    legendary is (playhub_id, name, member | None) or None; super_rare a list of them.
    """
    loop = asyncio.get_running_loop()
    try:
        event = await loop.run_in_executor(None, _rph_api.get_event_by_id, event_id)
    except Exception as e:
        return None, f"❌ Failed to fetch event: {e}"

    if not event:
        return None, f"❌ No event found for ID `{event_id}`."

    if not event.get('tournament_phases') or not event['tournament_phases'][-1].get('rounds'):
        return None, "❌ Event has no tournament rounds."

    last_round_id = event['tournament_phases'][-1]['rounds'][-1]['id']
    try:
        standings = await loop.run_in_executor(
            None, _rph_api.get_standings_from_tournament_round_id, str(last_round_id)
        )
    except Exception as e:
        return None, f"❌ Failed to fetch standings: {e}"

    standings.sort(key=lambda s: s['rank'])
    registry_list      = await loop.run_in_executor(None, get_player_registry)
    playhub_to_discord = {r['playhub_id']: r['discord_id'] for r in registry_list if r['playhub_id'] and r['discord_id']}

    def resolve(s):
        pid    = str(s['player']['id'])
        name   = s['user_event_status']['best_identifier']
        did    = playhub_to_discord.get(pid)
        member = guild.get_member(did) if did else None
        return pid, name, member

    rank1 = next((s for s in standings if s['rank'] == 1), None)
    top8  = [s for s in standings if 2 <= s['rank'] <= 8]
    return {
        'event_name': event.get('name', f"Event {event_id}"),
        'legendary':  resolve(rank1) if rank1 else None,
        'super_rare': [resolve(s) for s in top8],
        'registry':   registry_list,
    }, ''


async def _post_invitational_preview(guild: discord.Guild, event_url: str,
                                     season_label: str,
                                     channel_id: int = SEASON_CLOSE_CHANNEL_ID) -> str:
    """
    Fetch an invitational's final standings and post the Confirm / Cancel prompt.
    Called from the season-close checklist; returns the ephemeral reply for
    whoever asked. Confirming records the roles and grants them on Discord.
    """
    event_id = event_url.strip().rstrip("/").split("/")[-1]
    if not event_id.isdigit():
        return f"❌ `{event_id}` isn't an RPH event ID — paste the event's URL."

    found, err = await _invitational_finishers(guild, event_id)
    if not found:
        return err

    seq_label  = _season_num(season_label)
    reg_by_pid = {r['playhub_id']: r for r in found['registry'] if r['playhub_id']}

    def change(pid, key):
        # Before → after, the same progression the season-close checklist shows.
        before = _held_before(reg_by_pid.get(pid), seq_label)
        new    = {key} - before
        return _progression(before, new) if new else f"already {_RARITY_LABEL[key]}"

    lines = []
    if found['legendary']:
        pid, name, member = found['legendary']
        mention = member.mention if member else f"**{name}** *(unlinked — link them first)*"
        lines.append(f"🏆 **Legendary** → {mention} — {change(pid, 'legendary')}")
    for i, (pid, name, member) in enumerate(found['super_rare'], 2):
        mention = member.mention if member else f"**{name}** *(unlinked)*"
        lines.append(f"⭐ **Super Rare** (rank {i}) → {mention} — {change(pid, 'super_rare')}")

    mod_ch = get_channel_by_id(guild, channel_id)
    if not mod_ch:
        return f"⚠️ Channel `{channel_id}` not found."

    embed = make_embed(
        title=f"🏆 Invitational Results — {found['event_name']}",
        description="\n".join(lines)
                    + f"\n\nWill record these as **{season_label}** in the Player Registry"
                    + " and grant the Discord roles.",
        colour=discord.Colour.gold()
    )
    try:
        await mod_ch.send(embed=embed, view=_invitational_view(season_label, event_id))
    except discord.Forbidden:
        return (f"❌ Bot lacks permission to send messages in {mod_ch.mention} (ID: `{channel_id}`). "
                f"Check channel permissions.")
    return f"Check {mod_ch.mention} to confirm."


def _invitational_view(season_label: str, event_id: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(_InvitationalButton(season_label, event_id, 'ok', "Confirm",
                                      discord.ButtonStyle.success))
    view.add_item(_InvitationalButton(season_label, event_id, 'cancel', "Cancel",
                                      discord.ButtonStyle.secondary))
    return view


class _InvitationalButton(discord.ui.DynamicItem[discord.ui.Button],
                          template=r'inv:(?P<season>S\d+):(?P<event>\d+):(?P<action>ok|cancel)'):
    """Confirm / Cancel on an invitational preview. Routed by custom_id."""

    def __init__(self, season_label: str, event_id: str, action: str, label: str = "…",
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary):
        super().__init__(discord.ui.Button(label=label, style=style,
                                           custom_id=f"inv:{season_label}:{event_id}:{action}"))
        self.season_label = season_label
        self.event_id     = event_id
        self.action       = action

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction,
                             item: discord.ui.Button, match: re.Match, /):
        return cls(match['season'], match['event'], match['action'], item.label, item.style)

    async def callback(self, interaction: discord.Interaction):
        await _invitational_action(interaction, self.season_label, self.event_id,
                                   self.action == 'ok')


_invitational_busy: set[str] = set()   # "<season>:<event id>" with a click in flight


async def _invitational_action(interaction: discord.Interaction, season_label: str,
                               event_id: str, confirm: bool) -> None:
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message("⚠️ Admins only.", ephemeral=True)
        return
    busy_key = f"{season_label}:{event_id}"
    if busy_key in _invitational_busy:
        await interaction.response.send_message("⏳ Still working on the last click.", ephemeral=True)
        return

    _invitational_busy.add(busy_key)
    try:
        await interaction.response.defer()
        embed = interaction.message.embeds[0] if interaction.message.embeds else None

        if not confirm:
            if embed:
                embed.add_field(name="Cancelled", value=f"by {interaction.user.mention} — nothing recorded",
                                inline=False)
            await interaction.message.edit(embed=embed, view=None)
            return

        found, err = await _invitational_finishers(interaction.guild, event_id)
        if not found:
            await interaction.followup.send(f"{err}\nNothing was recorded — press Confirm to retry.",
                                            ephemeral=True)
            return
        if await _record_invitational(interaction.guild, interaction.channel, season_label, found):
            if embed:
                embed.add_field(name="Confirmed", value=f"by {interaction.user.mention}", inline=False)
            await interaction.message.edit(embed=embed, view=None)
    except Exception as e:
        print(f"  ✗ invitational {busy_key} failed:\n{traceback.format_exc()}")
        await interaction.followup.send(f"❌ Failed: `{type(e).__name__}: {e}`", ephemeral=True)
    finally:
        _invitational_busy.discard(busy_key)


async def _record_invitational(guild: discord.Guild, channel, season_label: str,
                               found: dict) -> bool:
    """
    Record an invitational's Legendary / Super Rare and grant the Discord roles.
    Returns False if the registry write failed — nothing is recorded then.

    Unlinked finishers are recorded too, so their role lands as soon as they are
    linked. prefer_earliest because a backfilled event can predate what is
    already in the sheet.
    """
    loop = asyncio.get_running_loop()
    all_candidates = []
    if found['legendary']:
        pid, name, member = found['legendary']
        all_candidates.append((pid, name, member, LEGENDARY_ROLE_ID, "Legendary"))
    for pid, name, member in found['super_rare']:
        all_candidates.append((pid, name, member, SUPER_RARE_ROLE_ID, "Super Rare"))

    earners = [
        (name, {role_id: season_label}, pid or None)
        for pid, name, _member, role_id, _role_name in all_candidates
    ]
    try:
        await loop.run_in_executor(
            None, lambda: batch_upsert_player_roles(earners, prefer_earliest=True)
        )
    except Exception as e:
        print(f"  ✗ invitational: registry write failed: {e}")
        if channel:
            await channel.send(embed=make_embed(
                title="❌ Recording Failed",
                description=(f"Nothing was written for **{found['event_name']}**: `{e}`\n"
                             f"Press Confirm again to retry — recording is idempotent."),
                colour=discord.Colour.red()
            ))
        return False

    # Marked whether or not any cell changed — see _record_rare_and_uncommon.
    await _season_close_mark(season_label,
                             invitational=_now_et().date().isoformat(),
                             invitational_n=len(all_candidates))

    try:
        registry = await loop.run_in_executor(None, get_player_registry)
        assigned, failed, _gone, _unlinked = await _assign_all_from_registry(
            guild, registry, channel.id if channel else SEASON_CLOSE_CHANNEL_ID)
        assign_note = (f"\n\n{len(assigned)} Discord role(s) granted"
                       + (f", {len(failed)} failed" if failed else "") + ".")
    except Exception as e:
        print(f"  ✗ invitational: role assignment failed: {e}")
        assign_note = (f"\n\n⚠️ Recorded, but granting roles failed: `{e}` — "
                       f"run `/assign-roles-from-registry`.")

    recorded = [f"**{name}** → {role_name}"
                + ("" if member else " *(unlinked)*")
                for _pid, name, member, _rid, role_name in all_candidates]
    unlinked_n = sum(1 for _p, _n, m, _r, _rn in all_candidates if not m)
    if channel:
        await channel.send(embed=make_embed(
            title=f"🏆 Recorded as {season_label} — {found['event_name']}",
            description="\n".join(recorded)
                        + (f"\n\n{unlinked_n} finisher(s) not yet linked — their role lands on link."
                           if unlinked_n else "")
                        + assign_note,
            colour=discord.Colour.gold()
        ))
    await _refresh_season_close_quietly(season_label)
    return True


# ── Season rollover (season-close checklist) ──────────────────────────────────────────
#
# Split into plan → guard → execute so the season-close checklist can preview a
# rollover before running it. Every one of these checks exists because a
# rollover once went wrong without it.

# The tabs create_season_sheets makes — shown in the checklist's preview.
_SEASON_TAB_SUFFIXES = ("Standings", "Events", "Leaderboard", "Results", "Set Champs")


@dataclass
class _RolloverPlan:
    new_season: str
    outgoing:   str
    resolved:   dict          # the four dates, as YYYY-MM-DD strings
    overridden: dict          # the subset that came from command arguments
    warnings:   list


async def _plan_rollover(loop, new_season: str,
                         overrides: dict | None = None) -> tuple[_RolloverPlan | None, str]:
    """
    Resolve and validate a rollover to new_season without changing anything.
    Returns (plan, '') or (None, a message saying what is wrong).

    Re-reads the calendar first, so a row typed moments ago is picked up without a
    restart — which is exactly when a rollover gets attempted.
    """
    if not re.match(r'^S\d+$', new_season):
        return None, f"⚠️ `new_season` must look like `S12` (got `{new_season}`)."

    _, cal_problems = await _reload_season(loop)
    row = season.get_season(new_season) or {}

    overrides  = overrides or {}
    overridden = {k: v.strip() for k, v in overrides.items() if v and v.strip()}
    fields     = ('season_start', 'season_end', 'set_champs_start', 'set_champs_end')
    resolved   = {k: overridden.get(k) or row.get(k) for k in fields}

    parsed = {}
    for field_name, value in resolved.items():
        if not value:
            continue
        try:
            parsed[field_name] = datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            return None, f"⚠️ `{field_name}` must be YYYY-MM-DD, got `{value}`."

    missing = [k for k, v in resolved.items() if not v]
    if missing:
        problem_note = ("\n\n**Seasons tab problems:**\n"
                        + "\n".join(f"  • {p}" for p in cal_problems[:5])) if cal_problems else ""
        known = ", ".join(r['season'] for r in season.SEASONS) or "none"
        return None, (
            f"❌ **{new_season} is not ready to roll over to.**\n\n"
            f"Missing: {', '.join(f'`{m}`' for m in missing)}\n"
            f"Fill those cells in the **Seasons** tab (rows found there: {known}), then re-run. "
            f"A future season normally has its Set Champs dates blank until they are announced."
            f"{problem_note}"
        )

    # Each window is ordered on its own. The two are independent: the season
    # window gates results reporting, the Set Champs window only scopes the
    # Set Champs digest (S14: season ends Dec 18, Set Champs Jan 1 → Jan 24).
    ordered = (
        parsed["season_start"] <= parsed["season_end"]
        and parsed["set_champs_start"] <= parsed["set_champs_end"]
    )
    if not ordered:
        return None, (
            f"⚠️ Date ordering invalid. Required: "
            f"`season_start` ≤ `season_end` and `set_champs_start` ≤ `set_champs_end`. "
            f"Got start={resolved['season_start']}, end={resolved['season_end']}, "
            f"sc_start={resolved['set_champs_start']}, sc_end={resolved['set_champs_end']}."
        )

    outgoing = season.CURRENT_SEASON
    warnings = []
    # The Set Champs digest and its sheet follow CURRENT_SEASON, so flipping the
    # pointer mid-window stops refreshing the outgoing season's tab.
    if outgoing and outgoing != new_season:
        out_sc = (season.get_season(outgoing) or {}).get('set_champs_end')
        if out_sc and date.fromisoformat(out_sc) >= _now_et().date():
            warnings.append(
                f"⚠️ **{outgoing}'s Set Champs run to {out_sc}**, but the Set Champs digest "
                f"and sheet follow the current season — `{outgoing} Set Champs` will stop "
                f"refreshing. Finish it with `/set-champs` before rolling over, or accept the "
                f"tab as final.")

    return _RolloverPlan(new_season, outgoing, resolved, overridden, warnings), ''


async def _outgoing_roles_recorded(loop, outgoing: str) -> tuple[bool, str]:
    """
    Has the outgoing season's Rare/Uncommon been recorded? Returns (ok, message).

    Rollover is the point of no return for recording: the current-season
    leaderboard and every sheet name move to the new season, so a finished
    season left unrecorded is easy never to notice.

    Either the registry carries the season in columns I/J, or the season-close
    marker says it was recorded. The marker is what covers a season whose
    earners all held their roles from an earlier one: earliest-season-wins
    leaves no trace of it in the registry. G/H come from invitationals, which
    happen after the season ends and so are not expected to be present yet.
    """
    try:
        entry = await loop.run_in_executor(None, _season_close_entry, outgoing)
        if entry.get('rare_uncommon'):
            return True, f"{outgoing} marked recorded on {entry['rare_uncommon']}"
        registry = await loop.run_in_executor(None, get_player_registry)
        recorded = sum(1 for r in registry
                       if r['rare'] == outgoing or r['uncommon'] == outgoing)
    except Exception as e:
        # Can't verify — say so rather than blocking or silently proceeding.
        print(f"  ⚠ season-rollover: registry check failed: {e}")
        return False, (f"⚠️ Couldn't read the registry to check whether **{outgoing}** roles "
                       f"were recorded: `{e}`")

    if recorded == 0:
        return False, (
            f"❌ **No {outgoing} roles are recorded in the Player Registry.**\n\n"
            f"Press **Record & assign roles** on the {outgoing} season-close "
            f"checklist first — it marks the season recorded even if nobody earned "
            f"a role."
        )
    return True, f"{recorded} {outgoing} role record(s) found"


async def _execute_rollover(loop, plan: _RolloverPlan) -> list[str]:
    """
    Create the new season's tabs, move the season pointer, reload in memory, and
    mark the outgoing season rolled over. Returns the tabs created.
    Raises RuntimeError with a user-facing message if a step fails.
    """
    new_season = plan.new_season

    # 1. Create new season tabs in the League spreadsheet
    try:
        created = await loop.run_in_executor(None, create_season_sheets, new_season)
    except Exception as e:
        raise RuntimeError(f"❌ Failed to create sheet tabs: {e}") from e

    # 2. Move the season pointer. Only the pointer: the dates live in the Seasons tab.
    try:
        def _update_state():
            # strict=True: read-then-write — see set_bot_state_key
            state = load_bot_state(strict=True)
            state['season'] = new_season
            save_bot_state(state)
            return state
        new_state = await loop.run_in_executor(None, _update_state)
    except Exception as e:
        raise RuntimeError(f"❌ Sheet tabs created but failed to update Bot State: {e}") from e

    # 3. Reload season in memory, applying any overrides on top of the new row
    calendar = [dict(r) for r in season.SEASONS]
    target   = next((r for r in calendar if r['season'] == new_season), None)
    if target is None:
        target = {'season': new_season, 'set_name': '', 'sheet_row': None, 'source': 'override',
                  'prerelease_start': None, 'prerelease_end': None}
        calendar.append(target)
        calendar.sort(key=lambda r: int(r['season'][1:]))
    target.update(plan.resolved)
    if plan.overridden:
        target['source'] = 'override'
    season.init(new_state, calendar)

    if plan.outgoing and plan.outgoing != new_season:
        await _season_close_mark(plan.outgoing, rolled_over=_now_et().date().isoformat(),
                                 rolled_to=new_season)
    return created


# ── /assign-roles-from-registry ───────────────────────────────
#
# Applies the registry across the whole server. The mirror of the two record
# commands: they decide what a player has earned and write it to columns G–J,
# this reads those columns back and makes Discord match.
#
# Shares _assign_recorded_roles with /link and the ✅ fuzzy-confirm, so there is
# one implementation of role assignment regardless of what triggered it. Being
# additive-only it is idempotent, which makes this the repair path when someone
# loses a role — a rejoin, a manual removal, or an add_roles call that failed.
_REGISTRY_ROLE_KEYS = [
    (LEGENDARY_ROLE_ID,  'legendary'),
    (SUPER_RARE_ROLE_ID, 'super_rare'),
    (RARE_ROLE_ID,       'rare'),
    (UNCOMMON_ROLE_ID,   'uncommon'),
]


async def _assign_all_from_registry(guild: discord.Guild, registry: list[dict],
                                    channel_id: int = MOD_CHANNEL_ID) -> tuple[list, list, list, int]:
    """
    Grant every linked member the rarity roles their registry row records, and
    post a summary to the mod channel. Shared by /assign-roles-from-registry and
    the season-close checklist.

    Returns (assigned, failed, gone, unlinked): assigned is [(mention, role_id,
    season)], failed is display strings, gone is names of linked players no longer
    in the server, unlinked counts rows holding roles with no Discord ID.
    """
    assigned = []
    failed   = []
    gone     = []
    unlinked = 0

    for entry in registry:
        recorded = {rid: entry[key] for rid, key in _REGISTRY_ROLE_KEYS if entry[key]}
        if not recorded:
            continue
        if not entry['discord_id']:
            unlinked += 1
            continue

        member = guild.get_member(entry['discord_id'])
        if not member:
            gone.append(entry['playhub_name'])
            continue
        if member.pending:
            continue   # a role would skip rules screening; theirs land on accepting

        added, errs = await _assign_recorded_roles(
            guild, member, recorded, "assign-roles-from-registry"
        )
        assigned.extend((member.mention, rid, s) for rid, s in added)
        failed.extend(f"{member.mention} — {RARITY_ROLE_NAMES.get(rid, rid)}: {e}" for rid, e in errs)

    mod_ch = get_channel_by_id(guild, channel_id)
    if mod_ch and (assigned or failed):
        lines = [f"{mention}: +{_fmt_roles([(rid, s)])}" for mention, rid, s in assigned[:40]]
        if len(assigned) > 40:
            lines.append(f"*(and {len(assigned) - 40} more)*")
        if failed:
            lines.append("\n**Failed:**")
            lines.extend(f"• {f}" for f in failed[:10])
        await mod_ch.send(embed=make_embed(
            title=f"Roles Assigned — {len(assigned)} applied",
            description="\n".join(lines),
            colour=discord.Colour.gold()
        ))

    return assigned, failed, gone, unlinked


@tree.command(name="assign-roles-from-registry",
              description="Assign every Discord rarity role recorded in the Player Registry (mods only)")
async def assign_roles_from_registry(interaction: discord.Interaction):
    if not _is_admin(interaction):
        await interaction.response.send_message("⚠️ Mods only.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    loop = asyncio.get_running_loop()

    try:
        registry = await loop.run_in_executor(None, get_player_registry)
    except Exception as e:
        print(f"  ✗ assign-roles-from-registry: registry read failed: {e}")
        await interaction.followup.send(f"❌ Couldn't read the registry: `{e}`", ephemeral=True)
        return

    assigned, failed, gone, unlinked = await _assign_all_from_registry(interaction.guild, registry)
    await _refresh_open_season_closes()

    parts = ([f"✅ **{len(assigned)}** role(s) assigned"] if assigned
             else ["✅ Everyone already holds the roles recorded for them — nothing to do"])
    if failed:
        parts.append(f"{len(failed)} failed")
    if gone:
        parts.append(f"{len(gone)} linked player(s) no longer in the server")
    if unlinked:
        parts.append(f"{unlinked} row(s) with roles but no Discord link")
    await interaction.followup.send(", ".join(parts) + ".", ephemeral=True)


# ── /tidy-registry ────────────────────────────────────────────
@tree.command(name="tidy-registry",
              description="Remove blank rows and sort the Player Registry by rarity (admins only)")
async def tidy_registry(interaction: discord.Interaction):
    if not _is_admin(interaction):
        await interaction.response.send_message("⚠️ Mods only.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    # Full-sheet rewrite — hold the sheet lock so it cannot interleave with a
    # results import. Every other registry write touches a single row and is
    # safe unsynchronised; this one is not.
    async with _sheet_lock:
        loop = asyncio.get_running_loop()
        try:
            # Current display names so renames reach rows that nothing has
            # touched by ID. Non-fatal — tidy still works without them.
            try:
                current_names = await loop.run_in_executor(None, get_current_display_names)
            except Exception as e:
                print(f"  ⚠ /tidy-registry: name refresh skipped: {e}")
                current_names = None
            stats = await loop.run_in_executor(
                None, lambda: compact_and_sort_registry(current_names)
            )
        except Exception as e:
            print(f"  ✗ /tidy-registry failed: {e}")
            await interaction.followup.send(
                f"❌ Tidy failed — the registry is unchanged: `{e}`", ephemeral=True
            )
            return

    renamed = stats.get('renamed') or []
    rename_block = ""
    if renamed:
        shown = "\n".join(f"  • {old} → {new}" for old, new in renamed[:15])
        more  = f"\n  *(and {len(renamed) - 15} more)*" if len(renamed) > 15 else ""
        rename_block = f"\n• {len(renamed)} name(s) refreshed from this season:\n{shown}{more}"

    await interaction.followup.send(
        f"✅ **Player Registry tidied**\n"
        f"• {stats['kept']} row(s) kept\n"
        f"• {stats['blanks_removed']} blank row(s) removed\n"
        f"• {stats['moved']} row(s) reordered"
        f"{rename_block}\n\n"
        f"Sorted Legendary → Super Rare → Rare → Uncommon, newest season first, "
        f"unroled players last.",
        ephemeral=True,
    )


# ── /help ─────────────────────────────────────────────────────
@tree.command(name="help", description="Show all GTA Lorcana bot commands")
async def help_command(interaction: discord.Interaction):
    embed = make_embed(
        title="GTA Lorcana Bot — Commands",
        description="**Everyone**"
    )
    embed.add_field(name="/etb-discount", value="Verify your GTA Lorcana event attendance to unlock the Enter the Battlefield community discount", inline=False)
    embed.add_field(name="🧵 Results Threads",
                    value=f"New threads in `{_ch('results_reporting')}` are processed automatically. Edit to retry on bad URL.",
                    inline=False)
    embed.add_field(name="\u200b", value="**Admins only**", inline=False)
    embed.add_field(name="/recheck",
                    value=f"Reprocess any missed threads in `{_ch('results_reporting')}`",
                    inline=False)
    embed.add_field(name="/link", value="Link a Discord member to a Playhub ID — leave out the member to post a suggestion instead", inline=False)
    embed.add_field(name="/etb-post", value="Post or refresh the #etb-discount how-to message and its button", inline=False)
    embed.add_field(name="/league-rules-post", value="Post or refresh the #league-rules messages from the Seasons tab", inline=False)
    embed.add_field(name="/tidy-registry", value="Remove blank rows and sort the Player Registry by rarity", inline=False)
    embed.add_field(name="/assign-roles-from-registry", value="Assign every Discord rarity role the registry records — safe to re-run", inline=False)
    embed.add_field(name="/where-to-play", value="Manually push the Where to Play post", inline=False)
    embed.add_field(name="/invite-send",
                    value="Preview and send a season's Invitational invites — the same as Send "
                          "invites on the season-close checklist, for when there's no checklist",
                    inline=False)
    embed.add_field(name="/invite-set",
                    value="Set an Invitational invitee's status — record an answer from someone "
                          "not on Discord, undo a decline (`pending`), or free a duplicate's spot — "
                          "and/or their RSVP `name`, `pronouns`, `email`. "
                          "Invites themselves are sent from the season-close checklist",
                    inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ═══════════════════════════════════════════════════════════════
# WHERE TO PLAY — MANUAL TRIGGER
# ═══════════════════════════════════════════════════════════════

@tree.command(name="where-to-play", description="Manually push the Where to Play post (admins only)")
async def where_to_play_command(interaction: discord.Interaction):
    if not _is_admin(interaction):
        await interaction.response.send_message("❌ Admins only.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    try:
        loop = asyncio.get_running_loop()
        ref = _last_sunday(date.today())
        store_analysis = await loop.run_in_executor(None, analyse_stores, ref)
        gc.collect()  # TODO: remove when upgraded to 1GB RAM — analyse_stores holds a full season of RPH events

        channel = get_channel_by_id(interaction.guild, CHANNELS["where_to_play"])
        if not channel:
            await interaction.followup.send(f"⚠️ {_ch('where_to_play')} channel not found.", ephemeral=True)
            return

        messages = _build_where_to_play_messages(store_analysis, ref)
        await _post_where_to_play(channel, messages, loop)
        await interaction.followup.send(f"✅ {_ch('where_to_play')} updated ({len(messages)} messages).", ephemeral=True)

    except Exception as e:
        await interaction.followup.send(f"❌ Error: {e}", ephemeral=True)


@tree.command(name="season-close", description="Post or refresh the end-of-season checklist now (admins only)")
async def season_close_command(interaction: discord.Interaction):
    """The daily season-close pass, on demand, with its log shown back."""
    if interaction.user.id not in ADMIN_USER_IDS:
        await interaction.response.send_message("❌ Admins only.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    before = len(_season_close_log)
    earlier = list(_season_close_log)
    await _season_close_tick()
    now_lines = _season_close_log[before:] if len(_season_close_log) > before else _season_close_log[-3:]
    body = "**This run**\n" + ("\n".join(now_lines) or "*(no output)*")
    if earlier:
        body += "\n\n**Earlier (since restart)**\n" + "\n".join(earlier[-8:])
    await interaction.followup.send(body[:1990], ephemeral=True)


@tree.command(name="seasons", description="Show the season calendar and what each digest resolves to (admins only)")
@app_commands.describe(reload="Re-read the Seasons tab first (default true)")
async def seasons_command(interaction: discord.Interaction, reload: bool = True):
    """
    Read-only view of the Seasons tab as the bot understands it.

    The tab is hand-edited, so this is how a season's dates get checked without
    waiting for a 7 AM digest to silently post nothing.
    """
    if not _is_admin(interaction):
        await interaction.response.send_message("❌ Admins only.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    problems: list[str] = []
    if reload:
        _, problems = await _reload_season(asyncio.get_running_loop())

    lines = [f"🗓️ **Season calendar** — current: **{season.CURRENT_SEASON}** "
             f"(source: `{season.CALENDAR_SOURCE}`)", ""]
    # Past seasons stay in the tab (a closing season's row is still read for its
    # invitational and checklist) but aren't worth showing here. A row whose id
    # doesn't parse is kept in view — it's more likely a typo than history.
    cur_num = _season_num(season.CURRENT_SEASON)
    shown   = [r for r in season.SEASONS
               if cur_num is None or (_season_num(r['season']) or cur_num) >= cur_num]
    if shown:
        for row in shown:
            marker   = " ◀ current" if row['season'] == season.CURRENT_SEASON else ""
            set_name = f" — {row['set_name']}" if row.get('set_name') else ""
            lines.append(f"**{row['season']}**{set_name}{marker}")
            lines.append(f"  Prerelease: {row.get('prerelease_start') or '—'} → {row.get('prerelease_end') or '—'}")
            lines.append(f"  Season:     {row.get('season_start') or '—'} → {row.get('season_end') or '—'}")
            lines.append(f"  Set Champs: {row.get('set_champs_start') or '—'} → {row.get('set_champs_end') or '—'}")
    elif season.SEASONS:
        lines.append(f"*No rows for {season.CURRENT_SEASON} or later.*")
    else:
        lines.append("*No rows loaded from the Seasons tab.*")

    pre = season.active_prerelease()
    lines += ["", "**Digest windows now**",
              f"  Set Champs: {season.CURRENT_SEASON} "
              f"{season.SET_CHAMPS_START_DATE or '—'} → {season.SET_CHAMPS_END_DATE or '—'}",
              f"  Prerelease: " + (f"{pre['season']} {pre.get('set_name') or ''} "
                                   f"{pre['prerelease_start']} → {pre['prerelease_end']}"
                                   if pre else "none open")]

    if season.CALENDAR_SOURCE == 'none':
        lines += ["", f"⚠️ `{season.CURRENT_SEASON}` has no row in the Seasons tab — its windows are "
                      f"blank and season-dependent tasks are off. Add the row."]
    elif season.CALENDAR_SOURCE == 'override':
        lines += ["", f"⚠️ `{season.CURRENT_SEASON}`'s dates were overridden on the command line and "
                      f"exist **in memory only** — a restart reverts to the Seasons tab."]
    if problems:
        lines += ["", "**Problems**"] + [f"  • {p}" for p in problems[:10]]

    await interaction.followup.send("\n".join(lines)[:1990], ephemeral=True)


def _spec(key: str) -> _DigestSpec:
    """Look a digest up by key — never by position, so _DIGESTS can be reordered."""
    return next(d for d in _DIGESTS if d.key == key)


async def _digest_command(interaction: discord.Interaction, spec: _DigestSpec) -> None:
    """Manual refresh for one digest — the same path the 7 AM loop takes."""
    if not _is_admin(interaction):
        await interaction.response.send_message("❌ Admins only.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    if not spec.active(_now_et().date()):
        await interaction.followup.send(
            f"ℹ️ Nothing to post: no {spec.label.lower()} window is open. "
            f"Check the **Seasons** tab with `/seasons`.", ephemeral=True)
        return

    loop = asyncio.get_running_loop()
    try:
        count = await _run_digest(spec, loop)
        await interaction.followup.send(f"✅ {spec.label} updated ({count} event(s)).", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"❌ Error: {e}", ephemeral=True)


@tree.command(name="set-champs", description="Manually refresh and post the Set Champs update (admins only)")
async def set_champs_command(interaction: discord.Interaction):
    await _digest_command(interaction, _spec('set_champs'))


@tree.command(name="prereleases", description="Manually refresh and post the prerelease update (admins only)")
async def prereleases_command(interaction: discord.Interaction):
    await _digest_command(interaction, _spec('prerelease'))


@tree.command(name="ccqs", description="Manually refresh and post the CCQ update (admins only)")
async def ccqs_command(interaction: discord.Interaction):
    await _digest_command(interaction, _spec('ccq'))


@tree.command(name="local-qualifiers",
              description="Manually refresh and post the local qualifier update (admins only)")
async def local_qualifiers_command(interaction: discord.Interaction):
    await _digest_command(interaction, _spec('lq'))


if __name__ == "__main__":
    missing = [v for v in ["DISCORD_BOT_TOKEN", "WORKER_URL", "WORKER_SECRET"] if not os.getenv(v)]
    if missing:
        raise ValueError(f"Missing environment variables: {', '.join(missing)}")
    bot.run(DISCORD_BOT_TOKEN)
