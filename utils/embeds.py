"""
utils/embeds.py

Shared embed-building helpers used by multiple cogs, plus the bot's embed
color palette and standard footer (see docs/stylization.md).
"""
import discord

import config
from utils.formatting import format_currency, format_duration, plural
from data.materials import effective_max_queue, enhancement_speed

# Fully saturated brand colors - one per feature area (docs/stylization.md).
DEFAULT_COLOR = discord.Color(0x00FF3C)    # bot settings, manual, and fallback
MINING_COLOR = discord.Color(0x8C00FF)     # purple
INVENTORY_COLOR = discord.Color(0xFF8C00)  # orange (also /balance)
MARKET_COLOR = discord.Color(0xFFE600)     # yellow
FURNACE_COLOR = discord.Color(0xFF0059)    # purple-red
BLAST_FURNACE_COLOR = discord.Color(0xFF0000)  # pure red
FACTORY_COLOR = discord.Color(0xFF4000)    # red-orange
RECIPE_COLOR = discord.Color(0x00FFEA)     # cyan
PRESS_COLOR = discord.Color(0x0066FF)       # blue
SCRAPPER_COLOR = discord.Color(0x9EFF00)   # chartreuse
JOBBOARD_COLOR = discord.Color(0xFF00AA)   # magenta
BET_COLOR = discord.Color(0xC800FF)         # violet
GOVERNMENT_COLOR = discord.Color(0x00AAFF)  # sky blue
# The three kinds of notice (utils/notifications.py). They get separate colors
# because they carry different authority - the bot announcing something about
# itself to everybody, one server's own business, or something that happened to
# you personally - and a player should be able to tell which without reading a
# word.
GLOBAL_NOTICE_COLOR = discord.Color(0x00FF00)    # green
SERVER_NOTICE_COLOR = discord.Color(0xFFFF00)    # yellow
PERSONAL_NOTICE_COLOR = discord.Color(0x2200FF)  # indigo

FOOTER_TEXT = f"Dragonhoard by Isaac Day · Version {config.VERSION}"

# How each machine is shown to players: the unicode emoji and the proper name
# its own status page's author line carries. One table, so a machine named in
# /government status or on /economy status's queue reads exactly as it does on
# its own page - they used to disagree ("Press" beside "Hydraulic Press").
# Unicode rather than custom emoji because author lines render no custom emoji
# (docs/stylization.md). Keyed on utils/db_helpers.py: MACHINES, which
# tests/test_production_ledger.py pins it to.
MACHINE_DISPLAY: dict[str, tuple[str, str]] = {
    "furnace": ("\U0001F525", "Furnace"),
    "blast_furnace": ("\u2668\ufe0f", "Blast Furnace"),
    "factory": ("\U0001F3ED", "Factory"),
    "press": ("\u2699\ufe0f", "Hydraulic Press"),
    "scrapper": ("\u267B\ufe0f", "Scrapper"),
}


def machine_display(machine: str) -> str:
    """A machine's emoji and name, as a line leads with it."""
    emoji, name = MACHINE_DISPLAY[machine]
    return f"{emoji} {name}"


def footer_with(note: str) -> str:
    """The standard footer with one short note appended.

    The one place the footer is extended, which is the rule docs/stylization.md
    states: the alternative is every caller pasting FOOTER_TEXT into an f-string
    of its own, and a release that changes the footer then has to find all of
    them. Two commands used to share cogs/mining.py: unlock_footer for this
    because they were the only callers; /bet made a third with nothing to do
    with unlocks.

    NO EMOJI - footer text renders none, custom or unicode. A note that needs to
    refer to something has to name it.
    """
    return f"{FOOTER_TEXT} · {note}"


def make_embed(title: str, color: discord.Color = DEFAULT_COLOR, **kwargs) -> discord.Embed:
    """Every embed the bot sends should be built through this, so the brand
    footer and a palette color are never forgotten."""
    embed = discord.Embed(title=title, color=color, **kwargs)
    embed.set_footer(text=FOOTER_TEXT)
    return embed


def make_infrastructure_embed(
    *,
    machine: str,
    color: discord.Color,
    level: int,
    speed_text: str,
    fees_collected: float,
    upgrade_cost: float,
    currency_emoji: str | None,
) -> discord.Embed:
    """The shared shell of the /furnace, /blast, /factory, /press and
    /scrapper status embeds.

    All three used to open with six inline fields - Level, Speed, Queue Limit,
    Fee, Pending, Queue Finishes - four of which were one number each. The
    embed's own furniture holds those for free: what the machine IS goes in the
    author line, what it DOES goes in the title, and how close it is to the
    next level is one sentence of description. That leaves the fields for the
    two settings a server manager actually changes, and the queue.

    The author line is MACHINE_DISPLAY's emoji and name, which is why that
    table's emoji are unicode: Discord renders custom <:Name:ID> emoji in
    descriptions and field values but not in author lines. Same constraint
    rules out a relative timestamp in the title.
    """
    embed = discord.Embed(title=speed_text, color=color)
    embed.set_author(name=f"{machine_display(machine)} • Level {level}")
    # Levels are unbounded - each threshold is UPGRADE_THRESHOLD_STEP times the
    # last, which is what keeps them in check - so there is always a next one to
    # show. The collected
    # total is clamped so a machine that has banked far past the threshold reads
    # as "5.00 / 5.00" rather than overshooting its own progress bar.
    embed.description = (
        f"{format_currency(min(fees_collected, upgrade_cost), currency_emoji)} / "
        f"{format_currency(upgrade_cost, currency_emoji)} to level {level + 1}"
    )
    embed.set_footer(text=FOOTER_TEXT)
    return embed


def queue_field_name(items: int, jobs: int, wait_hours: float, unit: str = "item") -> str:
    """The queue field's heading, which carries the counts and the total wait
    that used to be their own "Pending" and "Queue Finishes" fields.

    format_duration rather than a relative timestamp: this is a field NAME, and
    Discord doesn't render <t:...> markup there.

    `unit` is what the machine counts in - "batch" for the blast furnace, whose
    queue is measured in batches of BLAST_FURNACE_BATCH_SIZE rather than in
    single items."""
    if not jobs:
        return "Queue • empty"
    item_word = plural(unit, items)
    job_word = plural("job", jobs)
    return f"Queue • {items:,} {item_word} / {jobs:,} {job_word} ({format_duration(wait_hours)} wait)"


def queue_limit_field_value(
    default: int, level: int, unit: str = "item", enhancement: int = 0, multiplier: int = 1,
) -> str:
    """The "Queue Limit" field on every infrastructure status embed.

    Shows the cap that is actually enforced, with the arithmetic underneath it.
    The multiplication is otherwise invisible - a player who knows the default
    is 5 and is being allowed 15 has no way to tell that from a bug - and
    spelling it out is also what advertises that levelling a machine buys queue
    room as well as speed. Since 1.5 an Infrastructure Enhancement multiplies
    it too (effective_max_queue), and since 1.5.2 so does the Mayor's
    multiplier on the default; each gets its own factor here."""
    effective = effective_max_queue(default * multiplier, level, enhancement)
    factors = [f"{default:,}"]
    if multiplier > 1:
        factors.append(f"{multiplier:,} from the Mayor")
    if level > 1:
        factors.append(f"level {level:,}")
    if enhancement > 0:
        factors.append(f"{int(enhancement_speed(enhancement)):,} enhanced")
    if len(factors) == 1:
        return f"**{effective:,}** {plural(unit)} per user"
    return f"**{effective:,}** {plural(unit)} per user\n({' × '.join(factors)})"


def job_owner_label(user_id: int) -> str:
    """Who queued a job. A raw mention: embeds never fire a notification, and
    the client resolves it whether or not that member happens to be cached."""
    return f"<@{user_id}>"


def add_multi_field(embed: discord.Embed, name: str, lines: list[str], inline: bool = False, empty_text: str = "None"):
    """Adds a list of lines to an embed as a field, splitting across
    multiple fields if the combined text would exceed Discord's 1024
    character-per-field limit."""
    if not lines:
        embed.add_field(name=name, value=empty_text, inline=inline)
        return

    chunk_lines: list[str] = []
    chunk_len = 0
    first = True
    for line in lines:
        added_len = len(line) + (1 if chunk_lines else 0)  # +1 accounts for the newline joining lines
        if chunk_lines and chunk_len + added_len > 1024:
            embed.add_field(name=name if first else f"{name} (cont.)", value="\n".join(chunk_lines), inline=inline)
            first = False
            chunk_lines = [line]
            chunk_len = len(line)
        else:
            chunk_lines.append(line)
            chunk_len += added_len
    if chunk_lines:
        embed.add_field(name=name if first else f"{name} (cont.)", value="\n".join(chunk_lines), inline=inline)


# Pads a table's cells. No-break spaces, as in utils/drills.py: drill_grid_cell.
_TABLE_PAD = "\u00a0"
# Leads a table's heading row, where the other rows have an emoji of their own.
TABLE_HEADING_EMOJI = "▫️"


def table_lines(rows: list[tuple[str, tuple[str, ...]]]) -> list[str]:
    """Rows of (emoji, cells) as lines whose columns line up: the emoji, then
    every cell in one code span. The first cell is a name and is left-aligned;
    the rest are figures and are right-aligned.

    Aligned the way /inventory's drill grid is (docs/stylization.md): emoji
    render at one fixed size and a code span is monospace. A heading row is an
    ordinary row led by TABLE_HEADING_EMOJI."""
    widths = [max(len(cell) for cell in column) for column in zip(*(cells for _, cells in rows))]
    lines = []
    for emoji, (name, *figures) in rows:
        padded = [name.ljust(widths[0], _TABLE_PAD)]
        padded += [figure.rjust(width, _TABLE_PAD) for figure, width in zip(figures, widths[1:])]
        lines.append(f"{emoji}`{_TABLE_PAD.join(padded)}`")
    return lines


def word_count(text: str | None) -> int:
    """How many words a player reads in `text`. A token with no letter or digit
    in it - the ` · ` between a command and what it does, a list's leading dash
    - isn't a word. The length caps in tests/test_manual.py,
    tests/test_changelog.py and tests/test_player_text.py all count with this,
    so they agree on what a word is."""
    return sum(1 for token in (text or "").split() if any(c.isalnum() for c in token))


def embed_word_count(embed: discord.Embed) -> int:
    """The words on one embed's page: its description and every field's name
    and value. The title and the standard footer are left out."""
    parts = [embed.description or ""]
    for field in embed.fields:
        parts += [field.name, field.value]
    return word_count(" ".join(parts))
