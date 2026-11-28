import os
import json
import random
import sqlite3
import asyncio
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("GUILD_ID")  # optional, speeds up slash command sync during testing
VOTE_DURATION_SECONDS = 120
STARTING_ELO = 1000
K_FACTOR = 32
MAPS_FILE = os.path.join(os.path.dirname(__file__), "maps.json")
DB_FILE = os.path.join(os.path.dirname(__file__), "elo.db")

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)


# ---------------------------------------------------------------------------
# Map pool
# ---------------------------------------------------------------------------

def load_maps():
    with open(MAPS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


MAPS = load_maps()


# ---------------------------------------------------------------------------
# ELO storage (sqlite, survives restarts)
# ---------------------------------------------------------------------------

def init_db():
    conn = sqlite3.connect(DB_FILE)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS players (
            user_id INTEGER PRIMARY KEY,
            username TEXT NOT NULL,
            elo INTEGER NOT NULL DEFAULT 1000,
            wins INTEGER NOT NULL DEFAULT 0,
            losses INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.commit()
    conn.close()


def get_or_create_player(user_id: int, username: str):
    conn = sqlite3.connect(DB_FILE)
    cur = conn.execute("SELECT user_id, username, elo, wins, losses FROM players WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO players (user_id, username, elo, wins, losses) VALUES (?, ?, ?, 0, 0)",
            (user_id, username, STARTING_ELO),
        )
        conn.commit()
        row = (user_id, username, STARTING_ELO, 0, 0)
    else:
        # keep displayed username fresh
        conn.execute("UPDATE players SET username = ? WHERE user_id = ?", (username, user_id))
        conn.commit()
    conn.close()
    return {"user_id": row[0], "username": username, "elo": row[2], "wins": row[3], "losses": row[4]}


def update_elo(winner_id: int, winner_name: str, loser_id: int, loser_name: str):
    w = get_or_create_player(winner_id, winner_name)
    l = get_or_create_player(loser_id, loser_name)

    expected_w = 1 / (1 + 10 ** ((l["elo"] - w["elo"]) / 400))
    expected_l = 1 - expected_w

    new_w_elo = round(w["elo"] + K_FACTOR * (1 - expected_w))
    new_l_elo = round(l["elo"] + K_FACTOR * (0 - expected_l))

    conn = sqlite3.connect(DB_FILE)
    conn.execute(
        "UPDATE players SET elo = ?, wins = wins + 1 WHERE user_id = ?",
        (new_w_elo, winner_id),
    )
    conn.execute(
        "UPDATE players SET elo = ?, losses = losses + 1 WHERE user_id = ?",
        (new_l_elo, loser_id),
    )
    conn.commit()
    conn.close()

    return (w["elo"], new_w_elo), (l["elo"], new_l_elo)


def get_leaderboard(limit: int = 10):
    conn = sqlite3.connect(DB_FILE)
    cur = conn.execute(
        "SELECT username, elo, wins, losses FROM players ORDER BY elo DESC LIMIT ?",
        (limit,),
    )
    rows = cur.fetchall()
    conn.close()
    return rows


# ---------------------------------------------------------------------------
# Map vote view
# ---------------------------------------------------------------------------

class MapVoteView(discord.ui.View):
    def __init__(self, candidates):
        super().__init__(timeout=VOTE_DURATION_SECONDS)
        self.candidates = candidates
        self.votes = {}  # user_id -> map_name
        self.message = None

        for m in candidates:
            self.add_item(MapVoteButton(m["name"]))

    async def register_vote(self, interaction: discord.Interaction, map_name: str):
        self.votes[interaction.user.id] = map_name
        tally = self.tally_text()
        await interaction.response.edit_message(embed=self.build_embed(tally), view=self)

    def tally_text(self):
        counts = {m["name"]: 0 for m in self.candidates}
        for v in self.votes.values():
            counts[v] += 1
        return "\n".join(f"**{name}** — {count} vote(s)" for name, count in counts.items())

    def build_embed(self, tally_text, closed=False, winner=None):
        title = "🗺️ Map Vote — CLOSED" if closed else "🗺️ Map Vote — Choose your map!"
        embed = discord.Embed(title=title, color=discord.Color.green() if closed else discord.Color.blurple())
        if closed and winner:
            embed.description = f"**Winner: {winner}**\n\n{tally_text}"
            winner_map = next(m for m in self.candidates if m["name"] == winner)
            embed.set_image(url=winner_map["image"])
        else:
            embed.description = f"Voting closes <t:{self.close_timestamp}:R>\n\n{tally_text}"
        return embed

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True

        if self.votes:
            counts = {}
            for v in self.votes.values():
                counts[v] = counts.get(v, 0) + 1
            top = max(counts.values())
            winners = [name for name, c in counts.items() if c == top]
            winner = random.choice(winners)  # tie broken randomly
        else:
            winner = random.choice(self.candidates)["name"]

        tally = self.tally_text() if self.votes else "No votes cast — random pick."
        if self.message:
            try:
                await self.message.edit(embed=self.build_embed(tally, closed=True, winner=winner), view=self)
            except discord.HTTPException:
                pass


class MapVoteButton(discord.ui.Button):
    def __init__(self, map_name: str):
        super().__init__(label=map_name, style=discord.ButtonStyle.primary)
        self.map_name = map_name

    async def callback(self, interaction: discord.Interaction):
        view: MapVoteView = self.view
        await view.register_vote(interaction, self.map_name)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

@bot.event
async def on_ready():
    init_db()
    try:
        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            synced = await bot.tree.sync(guild=guild)
        else:
            synced = await bot.tree.sync()
        print(f"Synced {len(synced)} commands. Logged in as {bot.user}.")
    except Exception as e:
        print(f"Sync failed: {e}")


@bot.tree.command(name="mapvote", description="Start a 2-minute map vote, random candidates pulled from the pool.")
@app_commands.describe(count="How many maps to put up for vote (default 4)")
async def mapvote(interaction: discord.Interaction, count: int = 4):
    count = max(2, min(count, len(MAPS)))
    candidates = random.sample(MAPS, count)

    view = MapVoteView(candidates)
    view.close_timestamp = int(datetime.now(timezone.utc).timestamp()) + VOTE_DURATION_SECONDS

    embed = view.build_embed(view.tally_text())
    await interaction.response.send_message(embed=embed, view=view)
    view.message = await interaction.original_response()


@bot.tree.command(name="randommap", description="Instantly pick one random map, no vote.")
async def randommap(interaction: discord.Interaction):
    m = random.choice(MAPS)
    embed = discord.Embed(title=f"🎲 Random map: {m['name']}", color=discord.Color.orange())
    embed.set_image(url=m["image"])
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="report", description="Report a match result between two players to update ELO.")
@app_commands.describe(winner="The player who won", loser="The player who lost")
async def report(interaction: discord.Interaction, winner: discord.Member, loser: discord.Member):
    if winner.id == loser.id:
        await interaction.response.send_message("Winner and loser can't be the same person.", ephemeral=True)
        return

    (w_before, w_after), (l_before, l_after) = update_elo(
        winner.id, winner.display_name, loser.id, loser.display_name
    )

    embed = discord.Embed(title="📊 Match Reported", color=discord.Color.gold())
    embed.add_field(
        name=f"🏆 {winner.display_name}",
        value=f"{w_before} → **{w_after}** ({'+' if w_after >= w_before else ''}{w_after - w_before})",
        inline=True,
    )
    embed.add_field(
        name=f"💀 {loser.display_name}",
        value=f"{l_before} → **{l_after}** ({l_after - l_before})",
        inline=True,
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="elo", description="Check your current ELO, or someone else's.")
async def elo(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    p = get_or_create_player(member.id, member.display_name)
    embed = discord.Embed(title=f"{member.display_name}'s ELO", color=discord.Color.blue())
    embed.add_field(name="ELO", value=str(p["elo"]))
    embed.add_field(name="Wins", value=str(p["wins"]))
    embed.add_field(name="Losses", value=str(p["losses"]))
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="leaderboard", description="Show the top 10 ELO leaderboard.")
async def leaderboard(interaction: discord.Interaction):
    rows = get_leaderboard(10)
    if not rows:
        await interaction.response.send_message("No players tracked yet — report a match with /report.")
        return

    lines = []
    for i, (username, elo_val, wins, losses) in enumerate(rows, start=1):
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")
        lines.append(f"{medal} **{username}** — {elo_val} ELO ({wins}W / {losses}L)")

    embed = discord.Embed(title="🏆 ELO Leaderboard", description="\n".join(lines), color=discord.Color.purple())
    await interaction.response.send_message(embed=embed)


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN is not set. Put it in your .env file or environment variables.")
    bot.run(TOKEN)
