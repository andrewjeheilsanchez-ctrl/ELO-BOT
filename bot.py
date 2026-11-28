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
# Map pools
# ---------------------------------------------------------------------------

def load_maps():
    with open(MAPS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


MAP_POOLS = load_maps()  # { "default": [...], "wingman": [...] }
DEFAULT_POOL = "default"


def get_pool(name: str):
    if name not in MAP_POOLS:
        raise ValueError(f"No map pool named '{name}'. Available: {', '.join(MAP_POOLS.keys())}")
    return MAP_POOLS[name]


async def pool_autocomplete(interaction: discord.Interaction, current: str):
    return [
        app_commands.Choice(name=name, value=name)
        for name in MAP_POOLS.keys()
        if current.lower() in name.lower()
    ][:25]


SIZE_CHOICES = [
    app_commands.Choice(name="1v1", value=1),
    app_commands.Choice(name="2v2", value=2),
    app_commands.Choice(name="3v3", value=3),
    app_commands.Choice(name="4v4", value=4),
    app_commands.Choice(name="5v5", value=5),
]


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
    conn.execute("UPDATE players SET elo = ?, wins = wins + 1 WHERE user_id = ?", (new_w_elo, winner_id))
    conn.execute("UPDATE players SET elo = ?, losses = losses + 1 WHERE user_id = ?", (new_l_elo, loser_id))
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


def update_team_elo(team_a, team_b, team_a_won: bool):
    """team_a / team_b: list of (user_id, username). Returns [(username, before, after), ...]."""
    players_a = [get_or_create_player(uid, name) for uid, name in team_a]
    players_b = [get_or_create_player(uid, name) for uid, name in team_b]

    avg_a = sum(p["elo"] for p in players_a) / len(players_a)
    avg_b = sum(p["elo"] for p in players_b) / len(players_b)

    expected_a = 1 / (1 + 10 ** ((avg_b - avg_a) / 400))
    expected_b = 1 - expected_a

    score_a = 1 if team_a_won else 0
    score_b = 1 - score_a

    results = []
    conn = sqlite3.connect(DB_FILE)
    for p in players_a:
        new_elo = round(p["elo"] + K_FACTOR * (score_a - expected_a))
        if team_a_won:
            conn.execute("UPDATE players SET elo = ?, wins = wins + 1 WHERE user_id = ?", (new_elo, p["user_id"]))
        else:
            conn.execute("UPDATE players SET elo = ?, losses = losses + 1 WHERE user_id = ?", (new_elo, p["user_id"]))
        results.append((p["username"], p["elo"], new_elo))
    for p in players_b:
        new_elo = round(p["elo"] + K_FACTOR * (score_b - expected_b))
        if not team_a_won:
            conn.execute("UPDATE players SET elo = ?, wins = wins + 1 WHERE user_id = ?", (new_elo, p["user_id"]))
        else:
            conn.execute("UPDATE players SET elo = ?, losses = losses + 1 WHERE user_id = ?", (new_elo, p["user_id"]))
        results.append((p["username"], p["elo"], new_elo))
    conn.commit()
    conn.close()
    return results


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

        winner = resolve_vote_winner(self)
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


def resolve_vote_winner(view: "MapVoteView"):
    if view.votes:
        counts = {}
        for v in view.votes.values():
            counts[v] = counts.get(v, 0) + 1
        top = max(counts.values())
        winners = [name for name, c in counts.items() if c == top]
        return random.choice(winners)
    return random.choice(view.candidates)["name"]


# ---------------------------------------------------------------------------
# Team match lobby (1v1 up to 5v5): join teams -> map vote -> report result
# ---------------------------------------------------------------------------

class MatchLobby:
    def __init__(self, size: int, starter_id: int, pool: str):
        self.size = size
        self.starter_id = starter_id
        self.pool = pool
        self.team_a = []
        self.team_b = []
        self.message = None
        self.map_choice = None

    def embed(self):
        embed = discord.Embed(
            title=f"⚔️ {self.size}v{self.size} Match Lobby — {self.pool} pool",
            color=discord.Color.teal(),
        )
        a_names = "\n".join(f"<@{uid}>" for uid in self.team_a) or "_empty_"
        b_names = "\n".join(f"<@{uid}>" for uid in self.team_b) or "_empty_"
        embed.add_field(name=f"Team A ({len(self.team_a)}/{self.size})", value=a_names, inline=True)
        embed.add_field(name=f"Team B ({len(self.team_b)}/{self.size})", value=b_names, inline=True)
        embed.set_footer(text="Join a team below. The lobby starter can Force Start once both sides have players.")
        return embed


class MatchLobbyView(discord.ui.View):
    def __init__(self, lobby: MatchLobby):
        super().__init__(timeout=600)
        self.lobby = lobby

    async def refresh(self, interaction: discord.Interaction):
        await interaction.response.edit_message(embed=self.lobby.embed(), view=self)

    @discord.ui.button(label="Join Team A", style=discord.ButtonStyle.blurple)
    async def join_a(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if uid in self.lobby.team_a or uid in self.lobby.team_b:
            await interaction.response.send_message("You're already in this lobby.", ephemeral=True)
            return
        if len(self.lobby.team_a) >= self.lobby.size:
            await interaction.response.send_message("Team A is full.", ephemeral=True)
            return
        self.lobby.team_a.append(uid)
        await self.refresh(interaction)

    @discord.ui.button(label="Join Team B", style=discord.ButtonStyle.red)
    async def join_b(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if uid in self.lobby.team_a or uid in self.lobby.team_b:
            await interaction.response.send_message("You're already in this lobby.", ephemeral=True)
            return
        if len(self.lobby.team_b) >= self.lobby.size:
            await interaction.response.send_message("Team B is full.", ephemeral=True)
            return
        self.lobby.team_b.append(uid)
        await self.refresh(interaction)

    @discord.ui.button(label="Leave", style=discord.ButtonStyle.gray)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if uid in self.lobby.team_a:
            self.lobby.team_a.remove(uid)
        elif uid in self.lobby.team_b:
            self.lobby.team_b.remove(uid)
        else:
            await interaction.response.send_message("You're not in this lobby.", ephemeral=True)
            return
        await self.refresh(interaction)

    @discord.ui.button(label="Force Start", style=discord.ButtonStyle.green)
    async def force_start(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.lobby.starter_id:
            await interaction.response.send_message("Only the player who started this lobby can force start.", ephemeral=True)
            return
        if not self.lobby.team_a or not self.lobby.team_b:
            await interaction.response.send_message("Both teams need at least one player before starting.", ephemeral=True)
            return

        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(embed=self.lobby.embed(), view=self)
        await start_match_map_vote(interaction.channel, self.lobby)


class MatchMapVoteView(MapVoteView):
    def __init__(self, candidates, lobby: MatchLobby):
        super().__init__(candidates)
        self.lobby = lobby

    async def on_timeout(self):
        await super().on_timeout()
        winner = resolve_vote_winner(self)
        self.lobby.map_choice = winner

        a_mentions = ", ".join(f"<@{uid}>" for uid in self.lobby.team_a)
        b_mentions = ", ".join(f"<@{uid}>" for uid in self.lobby.team_b)
        embed = discord.Embed(
            title=f"Report result — {winner}",
            description=f"**Team A:** {a_mentions}\n**Team B:** {b_mentions}\n\nClick the winning team below.",
            color=discord.Color.dark_gold(),
        )
        result_view = MatchResultView(self.lobby)
        if self.message:
            await self.message.channel.send(embed=embed, view=result_view)


async def start_match_map_vote(channel: discord.TextChannel, lobby: MatchLobby):
    pool = get_pool(lobby.pool)
    count = min(4, len(pool))
    candidates = random.sample(pool, count)

    view = MatchMapVoteView(candidates, lobby)
    view.close_timestamp = int(datetime.now(timezone.utc).timestamp()) + VOTE_DURATION_SECONDS

    embed = view.build_embed(view.tally_text())
    embed.title = f"🗺️ Map Vote — {lobby.size}v{lobby.size} ({lobby.pool} pool)"
    msg = await channel.send(embed=embed, view=view)
    view.message = msg


class MatchResultView(discord.ui.View):
    def __init__(self, lobby: MatchLobby):
        super().__init__(timeout=3600)
        self.lobby = lobby
        self.reported = False

    def is_participant(self, user_id: int) -> bool:
        return user_id in self.lobby.team_a or user_id in self.lobby.team_b

    async def finalize(self, interaction: discord.Interaction, winning_team: str):
        if self.reported:
            await interaction.response.send_message("This match was already reported.", ephemeral=True)
            return
        if not self.is_participant(interaction.user.id):
            await interaction.response.send_message("Only players in this match can report the result.", ephemeral=True)
            return

        self.reported = True
        for item in self.children:
            item.disabled = True

        guild = interaction.guild
        a_team = []
        for uid in self.lobby.team_a:
            member = guild.get_member(uid) or await guild.fetch_member(uid)
            a_team.append((uid, member.display_name))
        b_team = []
        for uid in self.lobby.team_b:
            member = guild.get_member(uid) or await guild.fetch_member(uid)
            b_team.append((uid, member.display_name))

        changes = update_team_elo(a_team, b_team, team_a_won=(winning_team == "A"))

        lines = [f"**Winner: Team {winning_team}** on {self.lobby.map_choice}", ""]
        for name, before, after in changes:
            diff = after - before
            lines.append(f"{name}: {before} → **{after}** ({'+' if diff >= 0 else ''}{diff})")

        embed = discord.Embed(title="📊 Match Result", description="\n".join(lines), color=discord.Color.gold())
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Team A Won", style=discord.ButtonStyle.blurple)
    async def team_a_won(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.finalize(interaction, "A")

    @discord.ui.button(label="Team B Won", style=discord.ButtonStyle.red)
    async def team_b_won(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.finalize(interaction, "B")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

@bot.event
async def on_ready():
    init_db()
    try:
        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
        else:
            synced = await bot.tree.sync()
        print(f"Synced {len(synced)} commands. Logged in as {bot.user}.")
    except Exception as e:
        print(f"Sync failed: {e}")


@bot.tree.command(name="mapvote", description="Start a 2-minute map vote, random candidates pulled from a pool.")
@app_commands.describe(count="How many maps to put up for vote (default 4)", pool="Which map pool to draw from")
@app_commands.autocomplete(pool=pool_autocomplete)
async def mapvote(interaction: discord.Interaction, count: int = 4, pool: str = DEFAULT_POOL):
    try:
        map_list = get_pool(pool)
    except ValueError as e:
        await interaction.response.send_message(str(e), ephemeral=True)
        return

    count = max(2, min(count, len(map_list)))
    candidates = random.sample(map_list, count)

    view = MapVoteView(candidates)
    view.close_timestamp = int(datetime.now(timezone.utc).timestamp()) + VOTE_DURATION_SECONDS

    embed = view.build_embed(view.tally_text())
    embed.title = f"🗺️ Map Vote — {pool} pool"
    await interaction.response.send_message(embed=embed, view=view)
    view.message = await interaction.original_response()


@bot.tree.command(name="randommap", description="Instantly pick one random map, no vote.")
@app_commands.describe(pool="Which map pool to draw from")
@app_commands.autocomplete(pool=pool_autocomplete)
async def randommap(interaction: discord.Interaction, pool: str = DEFAULT_POOL):
    try:
        map_list = get_pool(pool)
    except ValueError as e:
        await interaction.response.send_message(str(e), ephemeral=True)
        return

    m = random.choice(map_list)
    embed = discord.Embed(title=f"🎲 Random map ({pool}): {m['name']}", color=discord.Color.orange())
    embed.set_image(url=m["image"])
    await interaction.response.send_message(embed=embed)


match_group = app_commands.Group(name="match", description="Set up a team match with map vote and ELO tracking")


@match_group.command(name="start", description="Start a team match lobby — 1v1 up to 5v5.")
@app_commands.describe(size="Players per team", pool="Which map pool this match draws from")
@app_commands.choices(size=SIZE_CHOICES)
@app_commands.autocomplete(pool=pool_autocomplete)
async def match_start(interaction: discord.Interaction, size: app_commands.Choice[int], pool: str = DEFAULT_POOL):
    if pool not in MAP_POOLS:
        await interaction.response.send_message(
            f"No map pool named '{pool}'. Available: {', '.join(MAP_POOLS.keys())}", ephemeral=True
        )
        return

    lobby = MatchLobby(size.value, interaction.user.id, pool)
    view = MatchLobbyView(lobby)
    await interaction.response.send_message(embed=lobby.embed(), view=view)
    lobby.message = await interaction.original_response()


bot.tree.add_command(match_group)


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
