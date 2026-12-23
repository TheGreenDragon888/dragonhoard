"""
cogs/shares.py

Implements server shares (1.5.2):
  - /shares status                     - this server's shares, sale, best prices
  - /shares buy <quantity> [max_price] - from players' listings and the government's sale
  - /shares sell <quantity> [min_price] - into players' bids
  - /shares list <quantity> <price>    - offer yours to other members
  - /shares order <quantity> <price>   - bid for shares, the currency held
  - /shares cancel <entry>             - withdraw one of your listings or orders
  - /shares holdings                   - your shares in every server

The Treasurer's and Mayor's side (/treasurer shares, /mayor shares, /mayor
buyback) is in cogs/government.py, with the rest of their commands. Every rule
and every currency movement is utils/shares.py; the design is docs/shares.md.

Every command but /shares holdings trades the shares of the server it is run
in, with no server parameter, at the owner's rule that you may only trade
shares in a server you are in - Discord lets only members run a command there,
so that is the check.

THE HOURLY LOOP pays dividends (servers with revenue set aside) and clears
expired share entries (servers with any), each server guarded on its own as the
government loop is.

The government's sky blue (docs/stylization.md): shares are sold by the
government, the way bonds are.
"""
import logging

import discord
from discord import app_commands
from discord.ext import commands, tasks

from data.materials import PLAYER_PRICE_SCALE
from database.db import InsufficientQuantity
from utils.betting import from_cents, to_cents
from utils.db_helpers import get_currency_balance
from utils.embeds import GOVERNMENT_COLOR, add_multi_field, footer_with, make_embed
from utils.formatting import format_currency, plural
from utils.government import SHARE_REVENUE_PERCENT, GovernmentError, format_percent, market_tax_rate
from utils.guild_helpers import count_if_due
from utils.notifications import post_user_notification
from utils.receipts import after_tax_field, build_action_receipt, currency_line
from utils.responses import respond
from utils.shares import (
    GOVERNMENT,
    LISTING,
    MAX_SHARE_PRICE,
    MAX_SHARES,
    ORDER,
    available_shares,
    buy_shares,
    cancel_share_entry,
    expire_share_entries,
    guilds_with_dividends,
    guilds_with_expired_share_entries,
    held_shares,
    holdings_of,
    list_shares,
    order_shares,
    own_share_entries,
    pay_dividends,
    sell_shares,
    share_status,
)
from utils.market_book import MARKET_ENTRY_LIFETIME_DAYS

log = logging.getLogger("dragonhoard")

# Unicode for titles and author lines, which render no custom emoji.
SHARES_EMOJI = "\U0001F4C8"

NOT_IN_A_SERVER = "Shares belong to a server. Use this in the server whose shares you want."
RACE_MESSAGE = "Something changed while that was going through - nothing was traded. Try again."

# The most holdings /shares holdings lists before summing up the rest, for the
# embed-size reason cogs/government.py: BOND_LINES_SHOWN gives.
HOLDING_LINES_SHOWN = 20

# What a player may type. No server ever has more than MAX_SHARES shares.
Quantity = app_commands.Range[int, 1, MAX_SHARES]
Price = app_commands.Range[float, 0.01, MAX_SHARE_PRICE]


def _money(cents: int, emoji: str | None) -> str:
    return format_currency(from_cents(cents), emoji)


def _fill_lines(fills, emoji: str | None) -> list[str]:
    """Who a trade was with, one line each, for a receipt's description."""
    lines = []
    for fill in fills:
        who = "the government" if fill.source == GOVERNMENT else f"<@{fill.counterparty}>"
        lines.append(f"· **{fill.quantity:,}** with {who} at {_money(fill.price_cents, emoji)} each")
    return lines


def _best_price(cents: int | None, quantity: int, emoji: str | None) -> str:
    """The best price on one side of the book and how many shares are at it."""
    if cents is None:
        return "—"
    return f"{_money(cents, emoji)} · {quantity:,} {plural('share', quantity)}"


def _shares_line(quantity: int, after: int, *, gained: bool) -> str:
    return f"{SHARES_EMOJI} **{quantity:,}** ({after:,} {'total' if gained else 'remaining'})"


class SharesCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db = bot.db
        self.shares_loop.start()

    def cog_unload(self):
        self.shares_loop.cancel()

    shares_group = app_commands.Group(name="shares", description="Own a slice of this server's revenue")

    async def _refuse(self, interaction: discord.Interaction, message: str):
        await interaction.response.send_message(message, ephemeral=True)

    async def _currency_emoji(self, guild_id: int) -> str | None:
        row = await self.db.fetchone(
            "SELECT currency_emoji FROM server_config WHERE guild_id = ?", (guild_id,)
        )
        return row["currency_emoji"] if row else None

    # -----------------------------------------------------------------------
    # /shares status
    # -----------------------------------------------------------------------

    @shares_group.command(name="status", description="This server's shares: how many, the sale, prices and yours")
    async def shares_status(self, interaction: discord.Interaction):
        if interaction.guild_id is None:
            await self._refuse(interaction, NOT_IN_A_SERVER)
            return
        guild_id, user_id = interaction.guild_id, interaction.user.id
        # A sale ends with its Mayor (end_mayor_sales), so a finished vote is
        # counted before one is shown.
        await count_if_due(self.db, interaction.guild, guild_id)
        status = await share_status(self.db, guild_id)
        emoji = status.currency_emoji
        held = await held_shares(self.db, guild_id, user_id)
        free = await available_shares(self.db, guild_id, user_id)
        listings, orders = await own_share_entries(self.db, guild_id, user_id)

        embed = make_embed(
            f"{status.outstanding:,} of {status.ceiling:,} shares · {SHARE_REVENUE_PERCENT:g}% of revenue each",
            GOVERNMENT_COLOR,
        )
        if interaction.guild is not None:
            embed.set_author(name=f"{SHARES_EMOJI} Shares • {interaction.guild.name}")
        if status.sale_quantity:
            embed.description = (
                f"**Government sale:** {status.sale_quantity:,} at "
                f"{_money(status.sale_price_cents, emoji)} each · `/shares buy`"
            )
        elif status.sale_paused:
            embed.description = (
                f"**Government sale paused:** its price, {_money(status.sale_price_cents, emoji)}, "
                "is under the price floor."
            )
        else:
            embed.description = "No government sale right now."

        per_share = status.week_revenue * SHARE_REVENUE_PERCENT / 100
        embed.add_field(
            name="Revenue · 7d",
            value=f"{format_currency(status.week_revenue, emoji)}\n"
                  f"{format_currency(per_share, emoji)} per share",
            inline=True,
        )
        embed.add_field(
            name="Best price",
            value=(
                f"Ask {_best_price(status.best_ask_cents, status.best_ask_quantity, emoji)}\n"
                f"Bid {_best_price(status.best_bid_cents, status.best_bid_quantity, emoji)}"
            ),
            inline=True,
        )
        embed.add_field(name="Price floor", value=_money(status.floor_cents, emoji), inline=True)
        embed.add_field(
            name="You hold",
            value=f"**{held:,}** {plural('share', held)}" + (f" · {held - free:,} listed" if held != free else ""),
            inline=True,
        )
        entry_lines = [
            f"`L{row['listing_id']}` selling **{row['quantity']:,}** at {_money(row['price_cents'], emoji)}"
            for row in listings
        ] + [
            f"`O{row['order_id']}` buying **{row['quantity']:,}** at {_money(row['price_cents'], emoji)}"
            for row in orders
        ]
        if entry_lines:
            add_multi_field(embed, "Your listings and orders", entry_lines)
        embed.set_footer(text=footer_with("/help shares"))
        await respond(interaction, self.db, embed=embed)

    # -----------------------------------------------------------------------
    # /shares buy and /shares sell
    # -----------------------------------------------------------------------

    @shares_group.command(name="buy", description="Buy this server's shares, cheapest first")
    @app_commands.describe(
        quantity="How many shares",
        max_price="The most to pay per share. Needed only to buy at more than one price",
    )
    async def shares_buy(
        self, interaction: discord.Interaction, quantity: Quantity, max_price: Price | None = None,
    ):
        if interaction.guild_id is None:
            await self._refuse(interaction, NOT_IN_A_SERVER)
            return
        max_cents = to_cents(max_price) if max_price is not None else None
        await count_if_due(self.db, interaction.guild, interaction.guild_id)
        try:
            async with self.db.transaction() as tx:
                trade = await buy_shares(tx, interaction.guild_id, interaction.user.id, quantity, max_cents)
        except GovernmentError as exc:
            await self._refuse(interaction, str(exc))
            return
        except InsufficientQuantity:
            await self._refuse(interaction, RACE_MESSAGE)
            return
        emoji = await self._currency_emoji(interaction.guild_id)
        embed = build_action_receipt(
            f"{SHARES_EMOJI} Shares Bought", GOVERNMENT_COLOR,
            "\n".join(
                [f"Bought **{quantity:,}** {plural('share', quantity)} of this server."]
                + _fill_lines(trade.fills, emoji)
            ),
            [
                ("Spent", currency_line(from_cents(trade.total_cents), trade.balance_after, emoji, gained=False)),
                ("Shares", _shares_line(quantity, trade.shares_after, gained=True)),
            ],
            footer_note="dividends are paid into your balance hourly",
        )
        await respond(interaction, self.db, embed=embed)

    @shares_group.command(name="sell", description="Sell your shares here to the highest bids")
    @app_commands.describe(
        quantity="How many shares",
        min_price="The least to take per share, before Market Tax. Needed only to sell at more than one price",
    )
    async def shares_sell(
        self, interaction: discord.Interaction, quantity: Quantity, min_price: Price | None = None,
    ):
        if interaction.guild_id is None:
            await self._refuse(interaction, NOT_IN_A_SERVER)
            return
        min_cents = to_cents(min_price) if min_price is not None else None
        try:
            async with self.db.transaction() as tx:
                trade = await sell_shares(tx, interaction.guild_id, interaction.user.id, quantity, min_cents)
        except GovernmentError as exc:
            await self._refuse(interaction, str(exc))
            return
        except InsufficientQuantity:
            await self._refuse(interaction, RACE_MESSAGE)
            return
        emoji = await self._currency_emoji(interaction.guild_id)
        total = from_cents(trade.total_cents)
        lines = [
            f"Sold **{quantity:,}** {plural('share', quantity)} of this server for {format_currency(total, emoji)}."
        ] + _fill_lines(trade.fills, emoji)
        if trade.tax > 0:
            lines.append(
                f"· {format_currency(trade.tax, emoji)} of that was {format_percent(trade.tax_percent)} Market Tax"
            )
        embed = build_action_receipt(
            f"{SHARES_EMOJI} Shares Sold", GOVERNMENT_COLOR, "\n".join(lines),
            [
                ("Sold", _shares_line(quantity, trade.shares_after, gained=False)),
                ("Received", currency_line(total - trade.tax, trade.balance_after, emoji, gained=True)),
            ],
        )
        await respond(interaction, self.db, embed=embed)

    # -----------------------------------------------------------------------
    # /shares list, /shares order, /shares cancel
    # -----------------------------------------------------------------------

    @shares_group.command(name="list", description="Offer your shares here at your price")
    @app_commands.describe(quantity="How many shares", price="Price per share, to the nearest 0.01")
    async def shares_list(self, interaction: discord.Interaction, quantity: Quantity, price: Price):
        if interaction.guild_id is None:
            await self._refuse(interaction, NOT_IN_A_SERVER)
            return
        price_cents = to_cents(price)
        try:
            async with self.db.transaction() as tx:
                listing_id = await list_shares(tx, interaction.guild_id, interaction.user.id, quantity, price_cents)
                tax_rate = await market_tax_rate(tx, interaction.guild_id)
        except GovernmentError as exc:
            await self._refuse(interaction, str(exc))
            return
        emoji = await self._currency_emoji(interaction.guild_id)
        embed = build_action_receipt(
            f"{SHARES_EMOJI} Shares Listed", GOVERNMENT_COLOR,
            f"Listed **{quantity:,}** {plural('share', quantity)} at {_money(price_cents, emoji)} each as `L{listing_id}`. "
            f"They keep earning until sold, for up to {MARKET_ENTRY_LIFETIME_DAYS} days.",
            after_tax_field(quantity * price_cents * PLAYER_PRICE_SCALE // 100, tax_rate, emoji),
            footer_note="/shares cancel takes it back",
        )
        await respond(interaction, self.db, embed=embed)

    @shares_group.command(name="order", description="Bid for this server's shares at your price")
    @app_commands.describe(quantity="How many shares", price="Price per share, to the nearest 0.01")
    async def shares_order(self, interaction: discord.Interaction, quantity: Quantity, price: Price):
        if interaction.guild_id is None:
            await self._refuse(interaction, NOT_IN_A_SERVER)
            return
        price_cents = to_cents(price)
        try:
            async with self.db.transaction() as tx:
                order_id = await order_shares(tx, interaction.guild_id, interaction.user.id, quantity, price_cents)
                after = await get_currency_balance(tx, interaction.guild_id, interaction.user.id)
        except GovernmentError as exc:
            await self._refuse(interaction, str(exc))
            return
        emoji = await self._currency_emoji(interaction.guild_id)
        embed = build_action_receipt(
            f"{SHARES_EMOJI} Order Placed", GOVERNMENT_COLOR,
            f"Bidding for **{quantity:,}** {plural('share', quantity)} at {_money(price_cents, emoji)} each as `O{order_id}`, "
            f"for up to {MARKET_ENTRY_LIFETIME_DAYS} days.",
            [("Held", currency_line(from_cents(quantity * price_cents), after, emoji, gained=False))],
            footer_note="/shares cancel returns what it holds",
        )
        await respond(interaction, self.db, embed=embed)

    async def _entry_choices(self, interaction: discord.Interaction, current: str):
        if interaction.guild_id is None:
            return []
        listings, orders = await own_share_entries(self.db, interaction.guild_id, interaction.user.id)
        choices = [
            app_commands.Choice(
                name=f"L{row['listing_id']} · selling {row['quantity']:,} at {row['price_cents'] / 100:,.2f}",
                value=f"{LISTING}:{row['listing_id']}",
            )
            for row in listings
        ] + [
            app_commands.Choice(
                name=f"O{row['order_id']} · buying {row['quantity']:,} at {row['price_cents'] / 100:,.2f}",
                value=f"{ORDER}:{row['order_id']}",
            )
            for row in orders
        ]
        needle = current.lower()
        return [choice for choice in choices if needle in choice.name.lower()][:25]

    @shares_group.command(name="cancel", description="Withdraw one of your share listings or orders here")
    @app_commands.describe(entry="Which listing or order")
    @app_commands.autocomplete(entry=_entry_choices)
    async def shares_cancel(self, interaction: discord.Interaction, entry: str):
        if interaction.guild_id is None:
            await self._refuse(interaction, NOT_IN_A_SERVER)
            return
        kind, _, raw_id = entry.partition(":")
        if kind not in (LISTING, ORDER) or not raw_id.isdigit():
            await self._refuse(interaction, "Pick one of your listings or orders from the list.")
            return
        try:
            async with self.db.transaction() as tx:
                row, refund = await cancel_share_entry(
                    tx, interaction.guild_id, interaction.user.id, kind, int(raw_id)
                )
                after = await get_currency_balance(tx, interaction.guild_id, interaction.user.id)
        except GovernmentError as exc:
            await self._refuse(interaction, str(exc))
            return
        emoji = await self._currency_emoji(interaction.guild_id)
        what = "listing" if kind == LISTING else "order"
        fields = [("Returned", currency_line(from_cents(refund), after, emoji, gained=True))] if refund else []
        embed = build_action_receipt(
            f"{SHARES_EMOJI} {what.title()} Withdrawn", GOVERNMENT_COLOR,
            f"Withdrew your {what} for **{row['quantity']:,}** {plural('share', row['quantity'])} at "
            f"{_money(row['price_cents'], emoji)} each.",
            fields,
        )
        await respond(interaction, self.db, embed=embed)

    # -----------------------------------------------------------------------
    # /shares holdings
    # -----------------------------------------------------------------------

    @shares_group.command(name="holdings", description="Your shares in every server, and the dividends they've paid")
    async def shares_holdings(self, interaction: discord.Interaction):
        rows = await holdings_of(self.db, interaction.user.id)
        total = sum(row["shares"] for row in rows)
        embed = make_embed(
            f"{total:,} {plural('share', total)} in {len(rows):,} {plural('server', len(rows))}" if rows
            else "No shares yet",
            GOVERNMENT_COLOR,
        )
        embed.set_author(name=f"{SHARES_EMOJI} {interaction.user.display_name}'s Shares")
        if rows:
            lines = []
            for row in rows[:HOLDING_LINES_SHOWN]:
                guild = self.bot.get_guild(row["guild_id"]) if self.bot else None
                name = guild.name if guild else (row["currency_name"] or f"Server {row['guild_id']}")
                lines.append(
                    f"**{name}** · {row['shares']:,} {plural('share', row['shares'])} · "
                    f"{format_currency(row['dividends_paid'], row['currency_emoji'])} in dividends"
                )
            if len(rows) > HOLDING_LINES_SHOWN:
                lines.append(f"and {len(rows) - HOLDING_LINES_SHOWN} more")
            add_multi_field(embed, "Holdings", lines)
        embed.set_footer(text=footer_with("/help shares"))
        await respond(interaction, self.db, embed=embed)

    # -----------------------------------------------------------------------
    # The hourly loop
    # -----------------------------------------------------------------------

    @tasks.loop(hours=1)
    async def shares_loop(self):
        for guild_id in await guilds_with_dividends(self.db):
            await self._guarded("paying dividends", guild_id, self._pay, guild_id)
        for guild_id in await guilds_with_expired_share_entries(self.db):
            await self._guarded("expiring share entries", guild_id, self._expire, guild_id)

    async def _guarded(self, what: str, guild_id: int, step, *args):
        try:
            await step(*args)
        except Exception:
            log.exception("Shares loop: %s in guild %s failed.", what, guild_id)

    async def _pay(self, guild_id: int):
        async with self.db.transaction() as tx:
            await pay_dividends(tx, guild_id)

    async def _expire(self, guild_id: int):
        """One server's sweep, with one personal notice per owner naming what
        ended - committed with the sweep, so it never describes one that rolled
        back."""
        async with self.db.transaction() as tx:
            listings, orders = await expire_share_entries(tx, guild_id)
            cfg = await tx.fetchone("SELECT currency_emoji FROM server_config WHERE guild_id = ?", (guild_id,))
            emoji = cfg["currency_emoji"] if cfg else None
            lines: dict[int, list[str]] = {}
            keys: dict[int, str] = {}
            for row in listings:
                keys.setdefault(row["seller_id"], f"share_expired:listing:{row['listing_id']}")
                lines.setdefault(row["seller_id"], []).append(
                    f"Your listing of **{row['quantity']:,}** {plural('share', row['quantity'])} ended. You still have them."
                )
            for row, refund in orders:
                keys.setdefault(row["buyer_id"], f"share_expired:order:{row['order_id']}")
                lines.setdefault(row["buyer_id"], []).append(
                    f"Your bid for **{row['quantity']:,}** {plural('share', row['quantity'])} ended: {_money(refund, emoji)} back."
                )
            for owner, ended in lines.items():
                await post_user_notification(
                    tx, owner, keys[owner], "⏳ Share entries expired", "\n".join(ended),
                )

    @shares_loop.before_loop
    async def before_shares_loop(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(SharesCog(bot))
